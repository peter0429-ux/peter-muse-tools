import test from "node:test";
import assert from "node:assert/strict";
import { promises as fs } from "node:fs";
import path from "node:path";
import { TaskManager } from "../src/agent/task-manager.mjs";
import { createProviderRegistry } from "../src/providers/index.mjs";
import {
  cleanup,
  createTaskManagerEnvironment,
  respondJson,
  silentLogger,
  startJsonServer,
} from "./helpers.mjs";

async function setupProviderTest(t, { providerFactory, handler }) {
  const mock = await startJsonServer(handler);
  const provider = providerFactory(mock.url);
  const env = await createTaskManagerEnvironment({ providers: [provider] });
  let manager;
  t.after(async () => {
    await manager?.shutdown({ reason: "test finished" }).catch(() => {});
    await mock.close();
    await cleanup(env.root);
  });
  const registry = createProviderRegistry({
    config: env.config,
    env: {},
    secrets: { key: "test-key-123" },
    bridgeHome: env.bridgeHome,
    logger: silentLogger,
  });
  assert.equal(registry.list()[0].ready, true, registry.list()[0].setup_issue);
  manager = new TaskManager({
    config: env.config,
    bridgeHome: env.bridgeHome,
    registry,
    logger: silentLogger,
  });
  await manager.init();
  return { mock, env, registry, manager };
}

test("OpenAI-compatible adapter runs a tool loop and returns the final answer", async (t) => {
  let count = 0;
  const { mock, env, manager } = await setupProviderTest(t, {
    providerFactory: (url) => ({
      id: "openai-test",
      label: "OpenAI Test",
      kind: "openai",
      model: "mock-model",
      baseUrl: url,
      apiKey: { secret: "key" },
      tools: ["files"],
      headers: { "X-Custom": "prefix-${apiKey}" },
      maxTokens: 123,
      maxTokensParam: "max_completion_tokens",
      maxRetries: 0,
    }),
    handler: (request, res) => {
      count += 1;
      if (count === 1) {
        respondJson(res, 200, {
          id: "chatcmpl-1",
          choices: [
            {
              index: 0,
              finish_reason: "tool_calls",
              message: {
                role: "assistant",
                content: null,
                tool_calls: [
                  {
                    id: "call_1",
                    type: "function",
                    function: {
                      name: "write_file",
                      arguments: JSON.stringify({ path: "hello.txt", content: "hello from openai" }),
                    },
                  },
                ],
              },
            },
          ],
          usage: { prompt_tokens: 10, completion_tokens: 5, total_tokens: 15 },
        });
      } else {
        respondJson(res, 200, {
          id: "chatcmpl-2",
          choices: [
            {
              index: 0,
              finish_reason: "stop",
              message: { role: "assistant", content: "Wrote hello.txt." },
            },
          ],
          usage: { prompt_tokens: 20, completion_tokens: 4, total_tokens: 24 },
        });
      }
    },
  });

  const submitted = await manager.submit({
    task: "Create hello.txt with a greeting.",
    provider: "openai-test",
    workspace: env.workspace,
  });
  const final = await manager.wait(submitted.id, 3000);
  assert.equal(final.status, "succeeded", final.error?.message);
  assert.equal(final.result, "Wrote hello.txt.");
  assert.equal(final.steps, 2);
  assert.equal(final.model, "mock-model");
  assert.equal(final.provider_label, "OpenAI Test");
  assert.deepEqual(final.usage, { input_tokens: 30, output_tokens: 9, total_tokens: 39 });
  assert.deepEqual(final.files_changed, [{ path: "hello.txt", change: "added" }]);
  assert.equal(await fs.readFile(path.join(env.workspace, "hello.txt"), "utf8"), "hello from openai");

  assert.equal(mock.requests.length, 2);
  const [first, second] = mock.requests;
  assert.match(first.url, /\/chat\/completions$/);
  assert.equal(first.headers.authorization, "Bearer test-key-123");
  assert.equal(first.headers["x-custom"], "prefix-test-key-123");
  assert.equal(first.body.model, "mock-model");
  assert.equal(first.body.stream, false);
  assert.equal(first.body.max_completion_tokens, 123);
  assert.equal(first.body.max_tokens, undefined);
  assert.equal(first.body.messages[0].role, "system");
  assert.match(first.body.messages[0].content, /delegated subagent/i);
  assert.ok(first.body.tools.some((tool) => tool.function.name === "write_file"));
  assert.ok(
    second.body.messages.some(
      (message) => message.role === "tool" && message.tool_call_id === "call_1",
    ),
  );
  assert.ok(
    second.body.messages.some(
      (message) => message.role === "assistant" && Array.isArray(message.tool_calls),
    ),
  );
  assert.ok(final.progress.some((event) => event.type === "tool_call"));
});

test("Anthropic adapter handles tool_use and tool_result blocks", async (t) => {
  let count = 0;
  const { mock, env, manager } = await setupProviderTest(t, {
    providerFactory: (url) => ({
      id: "anthropic-test",
      kind: "anthropic",
      model: "claude-mock",
      baseUrl: url,
      apiKey: { secret: "key" },
      tools: ["files"],
      maxTokens: 1000,
      maxRetries: 0,
    }),
    handler: (request, res) => {
      count += 1;
      if (count === 1) {
        respondJson(res, 200, {
          type: "message",
          role: "assistant",
          content: [
            { type: "text", text: "I'll write it." },
            {
              type: "tool_use",
              id: "toolu_1",
              name: "write_file",
              input: { path: "note.txt", content: "hello from anthropic" },
            },
          ],
          stop_reason: "tool_use",
          usage: { input_tokens: 12, output_tokens: 5 },
        });
      } else {
        respondJson(res, 200, {
          type: "message",
          role: "assistant",
          content: [{ type: "text", text: "Wrote note.txt." }],
          stop_reason: "end_turn",
          usage: { input_tokens: 20, output_tokens: 3 },
        });
      }
    },
  });

  const submitted = await manager.submit({
    task: "Create note.txt.",
    provider: "anthropic-test",
    workspace: env.workspace,
  });
  const final = await manager.wait(submitted.id, 3000);
  assert.equal(final.status, "succeeded", final.error?.message);
  assert.equal(final.result, "Wrote note.txt.");
  assert.deepEqual(final.usage, { input_tokens: 32, output_tokens: 8, total_tokens: 40 });
  assert.equal(await fs.readFile(path.join(env.workspace, "note.txt"), "utf8"), "hello from anthropic");

  assert.equal(mock.requests.length, 2);
  const [first, second] = mock.requests;
  assert.match(first.url, /\/v1\/messages$/);
  assert.equal(first.headers["x-api-key"], "test-key-123");
  assert.equal(first.headers["anthropic-version"], "2023-06-01");
  assert.equal(first.body.max_tokens, 1000);
  const writeTool = first.body.tools.find((tool) => tool.name === "write_file");
  assert.ok(writeTool);
  assert.ok(writeTool.input_schema);
  const secondMessages = second.body.messages;
  assert.equal(secondMessages.at(-2).role, "assistant");
  const resultMessage = secondMessages.at(-1);
  assert.equal(resultMessage.role, "user");
  assert.equal(resultMessage.content[0].type, "tool_result");
  assert.equal(resultMessage.content[0].tool_use_id, "toolu_1");
});

test("Gemini adapter preserves thought signatures and sends function responses", async (t) => {
  let count = 0;
  const { mock, env, manager } = await setupProviderTest(t, {
    providerFactory: (url) => ({
      id: "gemini-test",
      kind: "gemini",
      model: "gemini-mock",
      baseUrl: url,
      apiKey: { secret: "key" },
      tools: ["files"],
      maxRetries: 0,
    }),
    handler: (request, res) => {
      count += 1;
      if (count === 1) {
        respondJson(res, 200, {
          candidates: [
            {
              content: {
                role: "model",
                parts: [
                  { text: "Writing now." },
                  {
                    functionCall: {
                      name: "write_file",
                      args: { path: "gem.txt", content: "hello from gemini" },
                    },
                    thoughtSignature: "thought-sig-123",
                  },
                ],
              },
              finishReason: "STOP",
            },
          ],
          usageMetadata: { promptTokenCount: 5, candidatesTokenCount: 2, totalTokenCount: 7 },
        });
      } else {
        respondJson(res, 200, {
          candidates: [
            {
              content: { role: "model", parts: [{ text: "Wrote gem.txt." }] },
              finishReason: "STOP",
            },
          ],
          usageMetadata: { promptTokenCount: 7, candidatesTokenCount: 3, totalTokenCount: 10 },
        });
      }
    },
  });

  const submitted = await manager.submit({
    task: "Create gem.txt.",
    provider: "gemini-test",
    workspace: env.workspace,
  });
  const final = await manager.wait(submitted.id, 3000);
  assert.equal(final.status, "succeeded", final.error?.message);
  assert.equal(final.result, "Wrote gem.txt.");
  assert.deepEqual(final.usage, { input_tokens: 12, output_tokens: 5, total_tokens: 17 });
  assert.equal(await fs.readFile(path.join(env.workspace, "gem.txt"), "utf8"), "hello from gemini");

  assert.equal(mock.requests.length, 2);
  const [first, second] = mock.requests;
  assert.match(first.url, /\/v1beta\/models\/gemini-mock:generateContent$/);
  assert.equal(first.headers["x-goog-api-key"], "test-key-123");
  assert.equal(first.body.systemInstruction.parts[0].text.includes(env.workspace), true);
  assert.ok(first.body.tools[0].functionDeclarations.some((tool) => tool.name === "write_file"));
  assert.equal(JSON.stringify(first.body.tools).includes("additionalProperties"), false);

  const contents = second.body.contents;
  assert.equal(contents.length, 3);
  const modelMessage = contents[1];
  assert.equal(modelMessage.role, "model");
  const callPart = modelMessage.parts.find((part) => part.functionCall);
  assert.equal(callPart.thoughtSignature, "thought-sig-123");
  const responseMessage = contents[2];
  assert.equal(responseMessage.role, "user");
  assert.equal(responseMessage.parts[0].functionResponse.name, "write_file");
  assert.equal(responseMessage.parts[0].functionResponse.response.is_error, false);
});
