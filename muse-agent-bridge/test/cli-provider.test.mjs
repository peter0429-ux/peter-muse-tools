import test from "node:test";
import assert from "node:assert/strict";
import path from "node:path";
import { promises as fs } from "node:fs";
import { normalizeProvider } from "../src/config.mjs";
import {
  getByJsonPath,
  parseCliOutput,
  runCliProvider,
} from "../src/providers/cli.mjs";
import { ProviderError } from "../src/providers/errors.mjs";
import { createProviderRegistry } from "../src/providers/index.mjs";
import { TaskManager } from "../src/agent/task-manager.mjs";
import {
  cleanup,
  createTaskManagerEnvironment,
  makeTempDir,
  silentLogger,
} from "./helpers.mjs";

function fakeProcessResult(overrides = {}) {
  return {
    code: 0,
    signal: null,
    stdout: "done",
    stderr: "",
    stdoutTruncated: false,
    stderrTruncated: false,
    timedOut: false,
    aborted: false,
    durationMs: 3,
    ...overrides,
  };
}

test("parses text, JSON, Claude JSON and Codex JSONL outputs", () => {
  assert.equal(parseCliOutput({ resultFormat: "text" }, "  hello  \n", "").text, "hello");
  assert.equal(
    parseCliOutput({ resultFormat: "json", resultPath: "data.answer" }, '{"data":{"answer":42}}', "").text,
    "42",
  );
  assert.equal(getByJsonPath({ data: { items: [{ text: "x" }] } }, "data.items[0].text"), "x");

  const claude = parseCliOutput(
    { resultFormat: "claude-json" },
    JSON.stringify({
      type: "result",
      subtype: "success",
      is_error: false,
      result: "claude result",
      usage: { input_tokens: 4, output_tokens: 2 },
    }),
    "",
  );
  assert.equal(claude.text, "claude result");
  assert.deepEqual(claude.usage, { inputTokens: 4, outputTokens: 2, totalTokens: 6 });
  assert.throws(
    () =>
      parseCliOutput(
        { resultFormat: "claude-json" },
        JSON.stringify({ type: "result", is_error: true, result: "not logged in" }),
        "",
      ),
    (error) => error instanceof ProviderError && error.code === "CLI_AGENT_ERROR",
  );

  const codex = parseCliOutput(
    { resultFormat: "codex-jsonl" },
    [
      JSON.stringify({ type: "thread.started" }),
      JSON.stringify({ type: "item.updated", item: { type: "agent_message", text: "partial" } }),
      JSON.stringify({ type: "item.completed", item: { type: "agent_message", text: "final answer" } }),
      JSON.stringify({ type: "turn.completed", usage: { input_tokens: 7, output_tokens: 3 } }),
    ].join("\n"),
    "",
  );
  assert.equal(codex.text, "final answer");
  assert.deepEqual(codex.usage, { inputTokens: 7, outputTokens: 3, totalTokens: 10 });

  assert.throws(
    () => parseCliOutput({ resultFormat: "json" }, "not-json", ""),
    (error) => error instanceof ProviderError && error.code === "CLI_INVALID_JSON",
  );
});

test("runCliProvider passes stdin, argv and a filtered environment", async (t) => {
  const root = await makeTempDir("cli-");
  t.after(() => cleanup(root));
  const workspace = path.join(root, "workspace");
  await fs.mkdir(workspace, { recursive: true });
  const provider = normalizeProvider({
    id: "cli-test",
    kind: "cli",
    command: "/opt/fake-cli",
    args: ["-p", "--output-format", "json"],
    promptMode: "stdin",
    resultFormat: "claude-json",
    timeoutSeconds: 30,
    apiKey: { secret: "key" },
    env: { ANTHROPIC_API_KEY: "${apiKey}", CUSTOM: "from-config" },
  });

  let captured;
  const outcome = await runCliProvider({
    provider,
    task: "Do the thing.",
    workspace,
    processEnv: {
      PATH: "/usr/bin:/bin",
      HOME: "/home/service",
      MUSE_AGENTS_TOKEN: "must-not-leak",
      LANG: "en_US.UTF-8",
    },
    extraEnv: { ANTHROPIC_API_KEY: "cli-key", CUSTOM: "from-config" },
    processRunner: async (options) => {
      captured = options;
      return fakeProcessResult({
        stdout: JSON.stringify({
          type: "result",
          is_error: false,
          result: "CLI finished",
          usage: { input_tokens: 1, output_tokens: 2 },
        }),
      });
    },
  });

  assert.equal(outcome.text, "CLI finished");
  assert.deepEqual(outcome.usage, { inputTokens: 1, outputTokens: 2, totalTokens: 3 });
  assert.equal(captured.command, "/opt/fake-cli");
  assert.deepEqual(captured.args, ["-p", "--output-format", "json"]);
  assert.equal(captured.cwd, workspace);
  assert.equal(captured.env.ANTHROPIC_API_KEY, "cli-key");
  assert.equal(captured.env.CUSTOM, "from-config");
  assert.equal(captured.env.MUSE_AGENTS_TOKEN, undefined);
  assert.equal(captured.env.TERM, "dumb");
  assert.equal(captured.env.PATH, "/usr/bin:/bin");
  assert.match(captured.input, /Do the thing\./);
  assert.match(captured.input, new RegExp(workspace.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")));
});

test("runCliProvider supports prompt-as-argument mode", async (t) => {
  const root = await makeTempDir("cli-arg-");
  t.after(() => cleanup(root));
  const provider = normalizeProvider({
    id: "cli-arg",
    kind: "cli",
    command: "fake-cli",
    args: ["run", "{prompt}"],
    promptMode: "arg",
    resultFormat: "text",
  });
  let captured;
  const outcome = await runCliProvider({
    provider,
    task: "Arg task",
    workspace: root,
    processEnv: { PATH: "/usr/bin" },
    processRunner: async (options) => {
      captured = options;
      return fakeProcessResult({ stdout: "arg result\n" });
    },
  });
  assert.equal(outcome.text, "arg result");
  assert.equal(captured.input, undefined);
  assert.match(captured.args[1], /Arg task/);
  assert.equal(captured.args[0], "run");
});

test("runCliProvider surfaces non-zero exits and timeouts", async (t) => {
  const root = await makeTempDir("cli-error-");
  t.after(() => cleanup(root));
  const provider = normalizeProvider({
    id: "cli-error",
    kind: "cli",
    command: "fake-cli",
    resultFormat: "text",
  });
  await assert.rejects(
    runCliProvider({
      provider,
      task: "fail",
      workspace: root,
      processEnv: { PATH: "/usr/bin" },
      processRunner: async () => fakeProcessResult({ code: 2, stderr: "boom" }),
    }),
    (error) => error instanceof ProviderError && error.code === "CLI_EXIT_ERROR",
  );
  await assert.rejects(
    runCliProvider({
      provider,
      task: "timeout",
      workspace: root,
      processEnv: { PATH: "/usr/bin" },
      processRunner: async () => fakeProcessResult({ timedOut: true, code: null }),
    }),
    (error) => error instanceof ProviderError && error.code === "CLI_TIMEOUT",
  );
});

test("CLI provider works through the registry and task manager", async (t) => {
  let captured;
  const env = await createTaskManagerEnvironment({
    providers: [
      {
        id: "fake-cli",
        label: "Fake CLI",
        kind: "cli",
        command: "fake-cli",
        args: ["-p"],
        promptMode: "stdin",
        resultFormat: "claude-json",
        apiKey: { secret: "key" },
        env: { ANTHROPIC_API_KEY: "${apiKey}" },
      },
    ],
  });
  let manager;
  t.after(async () => {
    await manager?.shutdown({ reason: "test finished" }).catch(() => {});
    await cleanup(env.root);
  });
  const processEnv = {
    PATH: "/usr/bin:/bin",
    HOME: "/home/service",
    MUSE_AGENTS_TOKEN: "must-not-leak",
  };
  const registry = createProviderRegistry({
    config: env.config,
    env: processEnv,
    secrets: { key: "cli-key" },
    bridgeHome: env.bridgeHome,
    logger: silentLogger,
  });
  assert.equal(registry.list()[0].ready, true);
  manager = new TaskManager({
    config: env.config,
    bridgeHome: env.bridgeHome,
    registry,
    logger: silentLogger,
    processEnv,
    processRunner: async (options) => {
      captured = options;
      await fs.writeFile(path.join(options.cwd, "cli-output.txt"), "written by cli");
      return fakeProcessResult({
        stdout: JSON.stringify({
          type: "result",
          is_error: false,
          result: "CLI agent completed the task.",
          usage: { input_tokens: 5, output_tokens: 2 },
        }),
      });
    },
  });
  await manager.init();
  const submitted = await manager.submit({
    task: "Create cli-output.txt.",
    provider: "fake-cli",
    workspace: env.workspace,
  });
  const final = await manager.wait(submitted.id, 3000);
  assert.equal(final.status, "succeeded", final.error?.message);
  assert.equal(final.result, "CLI agent completed the task.");
  assert.deepEqual(final.usage, { input_tokens: 5, output_tokens: 2, total_tokens: 7 });
  assert.deepEqual(final.files_changed, [{ path: "cli-output.txt", change: "added" }]);
  assert.equal(captured.env.ANTHROPIC_API_KEY, "cli-key");
  assert.equal(captured.env.MUSE_AGENTS_TOKEN, undefined);
  assert.equal(final.kind, "cli");
  assert.equal(await fs.readFile(path.join(env.workspace, "cli-output.txt"), "utf8"), "written by cli");
});
