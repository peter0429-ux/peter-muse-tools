import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { AccountManager } from "../src/workbuddy/accounts.mjs";
import { WorkBuddyClient } from "../src/workbuddy/client.mjs";
import { WorkBuddyRuntimeRegistry } from "../src/agent/runtime-registry.mjs";
import { TaskManager } from "../src/agent/task-manager.mjs";
import { runWorkBuddyCli, parseWorkBuddyCliOutput } from "../src/agent/cli-runtime.mjs";
import { createRedactor } from "../src/util/redact.mjs";
import { cleanup, fakeFetch, makeConfig, silentLogger, sseResponse, tempHome } from "./helpers.mjs";

function chunk(value) {
  return `data: ${JSON.stringify(value)}\n\n`;
}

async function makeAccount({ home, fetchImpl, now } = {}) {
  const accounts = new AccountManager({
    home,
    env: {},
    fetchImpl: fetchImpl ?? (async () => { throw new Error("network should not be used"); }),
    logger: silentLogger,
    redactor: createRedactor(),
    now,
    tokenMaxAgeMs: 3600_000,
  });
  await accounts.upsertLogin({
    token: { accessToken: "access-1", refreshToken: "refresh-1", expiresIn: 3600, domain: "www.workbuddy.cn" },
    account: { uid: "u1", nickname: "工作号" },
    regionId: "cn",
  });
  return accounts;
}

test("chat consumes WorkBuddy SSE and sends the required conversation headers", async (t) => {
  const home = tempHome();
  t.after(() => cleanup(home));
  const fake = fakeFetch({
    "POST /v2/chat/completions": () =>
      sseResponse([
        chunk({ id: "chatcmpl-1", choices: [{ delta: { role: "assistant", content: "你好" } }] }),
        chunk({
          choices: [{ delta: { content: "，世界" }, finish_reason: "stop" }],
          usage: { prompt_tokens: 10, completion_tokens: 5, total_tokens: 15 },
        }),
      ]),
  });
  const accounts = await makeAccount({ home, fetchImpl: fake.fetchImpl });
  const client = new WorkBuddyClient({ accounts, fetchImpl: fake.fetchImpl, logger: silentLogger });
  const result = await client.chat({
    ref: "u1",
    model: "test-model",
    messages: [
      { role: "system", content: "You are a helpful assistant." },
      { role: "user", content: "你好" },
    ],
    conversationId: "conv-1",
    messageId: "msg-1",
  });
  assert.equal(result.text, "你好，世界");
  assert.equal(result.finishReason, "stop");
  assert.equal(result.usage.totalTokens, 15);
  const call = fake.calls.find((entry) => entry.path === "/v2/chat/completions");
  assert.equal(call.headers.Authorization, "Bearer access-1");
  assert.equal(call.headers.Accept, "text/event-stream");
  assert.equal(call.headers["X-Agent-Purpose"], "conversation");
  assert.equal(call.headers["X-Conversation-ID"], "conv-1");
  assert.equal(call.headers["X-Model-ID"], "test-model");
  const body = JSON.parse(call.body);
  assert.equal(body.stream, true);
  assert.equal(body.prompt_cache_key, "conv-1");
  assert.equal(body.messages[0].role, "system");
});

test("chat assembles streamed tool call arguments", async (t) => {
  const home = tempHome();
  t.after(() => cleanup(home));
  const fake = fakeFetch({
    "POST /v2/chat/completions": () =>
      sseResponse([
        chunk({ choices: [{ delta: { tool_calls: [{ index: 0, id: "call_1", function: { name: "write_file", arguments: "{\"pa" } }] } }] }),
        chunk({ choices: [{ delta: { tool_calls: [{ index: 0, function: { arguments: "th\":\"a.txt\"}" } }] } }] }),
        chunk({ choices: [{ delta: {}, finish_reason: "tool_calls" }] }),
      ]),
  });
  const accounts = await makeAccount({ home, fetchImpl: fake.fetchImpl });
  const client = new WorkBuddyClient({ accounts, fetchImpl: fake.fetchImpl, logger: silentLogger });
  const result = await client.chat({
    ref: "u1",
    model: "test-model",
    messages: [
      { role: "system", content: "system" },
      { role: "user", content: "write" },
    ],
    conversationId: "conv-2",
    messageId: "msg-2",
  });
  assert.equal(result.toolCalls.length, 1);
  assert.equal(result.toolCalls[0].name, "write_file");
  assert.deepEqual(result.toolCalls[0].args, { path: "a.txt" });
  assert.equal(result.toolCalls[0].argumentError, null);
});

test("API subagent uses file tools and returns a verified task result", async (t) => {
  const home = tempHome();
  const workspace = tempHome("workspace-");
  const config = makeConfig({ home, workspace });
  const accounts = await makeAccount({ home });
  const calls = [];
  const fakeClient = {
    async chat(options) {
      calls.push(structuredClone({ messages: options.messages, tools: options.tools, model: options.model }));
      if (calls.length === 1) {
        const args = { path: "hello.txt", content: "hello from workbuddy" };
        return {
          text: "",
          reasoning: "",
          toolCalls: [
            {
              id: "call_1",
              name: "write_file",
              args,
              rawArguments: JSON.stringify(args),
              argumentError: null,
            },
          ],
          usage: { inputTokens: 5, outputTokens: 2, totalTokens: 7 },
          finishReason: "tool_calls",
        };
      }
      return {
        text: "任务完成了。",
        reasoning: "",
        toolCalls: [],
        usage: { inputTokens: 6, outputTokens: 3, totalTokens: 9 },
        finishReason: "stop",
      };
    },
  };
  const registry = new WorkBuddyRuntimeRegistry({ accounts, client: fakeClient, config, logger: silentLogger });
  const manager = new TaskManager({ config, bridgeHome: home, registry, logger: silentLogger });
  await manager.init();
  t.after(async () => {
    await manager.shutdown({ reason: "test finished" }).catch(() => {});
    cleanup(home);
    cleanup(workspace);
  });
  const runtime = await registry.prepare({ account: "u1", mode: "api", model: "test-model" });
  const submitted = await manager.submit({
    task: "在工作区创建一个 hello.txt。",
    provider: runtime.id,
    workspace,
    shell: false,
  });
  const final = await manager.wait(submitted.id, 3000);
  assert.equal(final.status, "succeeded");
  assert.equal(final.result, "任务完成了。");
  assert.equal(final.account, "u1");
  assert.equal(final.mode, "api_agent");
  assert.ok(final.files_changed.some((change) => change.path === "hello.txt"));
  assert.equal(fs.readFileSync(path.join(workspace, "hello.txt"), "utf8"), "hello from workbuddy");
  assert.equal(calls.length, 2);
  assert.equal(calls[0].messages[0].role, "system");
  assert.ok(calls[0].tools.some((tool) => tool.function?.name === "write_file"));
  const roles = calls[1].messages.map((message) => message.role);
  assert.deepEqual(roles, ["system", "user", "assistant", "tool"]);
  assert.equal(calls[1].messages[2].tool_calls[0].function.name, "write_file");
  assert.match(calls[1].messages[3].content, /hello\.txt/);
});

test("CLI subagent injects the selected account token into the child environment", async () => {
  const home = tempHome();
  try {
    const fake = fakeFetch({
      "POST /v2/plugin/auth/token/refresh": () => ({
        code: 0,
        data: { accessToken: "access-cli", refreshToken: "refresh-cli", expiresIn: 3600, domain: "www.workbuddy.cn" },
      }),
    });
    const accounts = await makeAccount({ home, fetchImpl: fake.fetchImpl });
    const workspace = path.join(home, "cli-workspace");
    fs.mkdirSync(workspace, { recursive: true });
    const fakeCli = path.join(home, "fake-codebuddy");
    fs.writeFileSync(fakeCli, "#!/bin/sh\nexit 0\n", { mode: 0o755 });
    try {
      fs.chmodSync(fakeCli, 0o755);
    } catch {
      // Best-effort on filesystems without POSIX modes.
    }
    const calls = [];
    const result = await runWorkBuddyCli({
      accounts,
      accountId: "u1",
      task: "say hello",
      workspace,
      model: "test-model",
      config: {
        command: fakeCli,
        args: [],
        env: {},
        timeoutSeconds: 30,
        skipPermissions: true,
        resultFormat: "json",
      },
      processRunner: async (options) => {
        calls.push(options);
        return {
          code: 0,
          stdout: JSON.stringify({ response: "cli done" }),
          stderr: "",
          aborted: false,
          timedOut: false,
          durationMs: 1,
        };
      },
      processEnv: { PATH: process.env.PATH ?? "", HOME: process.env.HOME ?? "", USER: process.env.USER ?? "" },
    });
    assert.equal(result.text, "cli done");
    assert.equal(calls.length, 1);
    const call = calls[0];
    assert.equal(call.command, fakeCli);
    assert.ok(call.args.includes("-p"));
    assert.ok(call.args.includes("--dangerously-skip-permissions"));
    assert.ok(call.args.includes("--output-format"));
    assert.ok(call.args.includes("--model"));
    assert.ok(call.input.includes("say hello"));
    assert.equal(call.env.CODEBUDDY_AUTH_TOKEN, "access-cli");
    assert.equal(call.env.CODEBUDDY_API_KEY_DISABLED, "1");
    assert.equal(call.env.CODEBUDDY_INTERNET_ENVIRONMENT, "internal");
    assert.equal("CODEBUDDY_API_KEY" in call.env, false);
  } finally {
    cleanup(home);
  }
});

test("CLI JSON errors are classified as errors", () => {
  assert.throws(
    () =>
      parseWorkBuddyCliOutput({
        stdout: JSON.stringify({ is_error: true, result: "not allowed" }),
        resultFormat: "json",
      }),
    (error) => error.code === "CLI_AGENT_ERROR",
  );
});
