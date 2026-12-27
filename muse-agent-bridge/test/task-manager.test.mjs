import test from "node:test";
import assert from "node:assert/strict";
import path from "node:path";
import { TaskManager, TaskInputError } from "../src/agent/task-manager.mjs";
import { TaskStore } from "../src/agent/task-store.mjs";
import { randomId } from "../src/util/id.mjs";
import {
  cleanup,
  createTaskManagerEnvironment,
  fakeProviderRuntime,
  fakeRegistry,
  silentLogger,
  waitFor,
} from "./helpers.mjs";

test("runs a delegated task, records progress, usage and result", async (t) => {
  const env = await createTaskManagerEnvironment();
  let manager;
  t.after(async () => {
    await manager?.shutdown({ reason: "test finished" }).catch(() => {});
    await cleanup(env.root);
  });
  const provider = fakeProviderRuntime({
    run: async ({ onEvent }) => {
      onEvent({ type: "step", step: 1, message: "working" });
      onEvent({ type: "tool_call", message: "read_file(src/a.js)" });
      return {
        text: "All done.",
        usage: { inputTokens: 3, outputTokens: 2, totalTokens: 5 },
        steps: 2,
      };
    },
  });
  const registry = fakeRegistry([provider]);
  manager = new TaskManager({
    config: env.config,
    bridgeHome: env.bridgeHome,
    registry,
    logger: silentLogger,
  });
  await manager.init();

  const submitted = await manager.submit({
    task: "summarize the project",
    provider: "fake",
    workspace: env.workspace,
  });
  assert.equal(submitted.status, "queued");
  assert.equal(submitted.options.shell, false);
  assert.equal(submitted.workspace_is_scratch, false);

  const final = await manager.wait(submitted.id, 2000);
  assert.equal(final.status, "succeeded");
  assert.equal(final.result, "All done.");
  assert.deepEqual(final.usage, { input_tokens: 3, output_tokens: 2, total_tokens: 5 });
  assert.equal(final.steps, 2);
  assert.equal(final.provider_label, "Fake");
  assert.ok(final.progress.some((event) => event.type === "tool_call"));
  assert.equal(final.error, null);
  assert.ok(final.finished_at);

  const stored = await new TaskStore({ bridgeHome: env.bridgeHome }).read(submitted.id);
  assert.equal(stored.status, "succeeded");
  assert.equal(stored.result, "All done.");

  const summaries = await manager.list({ limit: 10 });
  assert.equal(summaries.length, 1);
  assert.equal(summaries[0].id, submitted.id);
  assert.equal(summaries[0].result_preview, "All done.");
});

test("can cancel a running task", async (t) => {
  const env = await createTaskManagerEnvironment();
  let manager;
  t.after(async () => {
    await manager?.shutdown({ reason: "test finished" }).catch(() => {});
    await cleanup(env.root);
  });
  const provider = fakeProviderRuntime({
    run: async ({ signal, onEvent }) => {
      onEvent({ type: "step", step: 1, message: "waiting" });
      return await new Promise((resolve, reject) => {
        signal.addEventListener("abort", () => reject(signal.reason), { once: true });
      });
    },
  });
  manager = new TaskManager({
    config: env.config,
    bridgeHome: env.bridgeHome,
    registry: fakeRegistry([provider]),
    logger: silentLogger,
  });
  await manager.init();
  const submitted = await manager.submit({
    task: "wait forever",
    provider: "fake",
    workspace: env.workspace,
  });
  await waitFor(async () => (await manager.get(submitted.id)).status === "running");

  const cancelling = await manager.cancel(submitted.id);
  assert.equal(cancelling.cancel_requested, true);
  const final = await manager.wait(submitted.id, 2000);
  assert.equal(final.status, "cancelled");
  assert.equal(final.error.code, "TASK_CANCELLED");
});

test("respects maxConcurrentTasks and can cancel a queued task", async (t) => {
  const env = await createTaskManagerEnvironment({ limits: { maxConcurrentTasks: 1 } });
  let manager;
  t.after(async () => {
    await manager?.shutdown({ reason: "test finished" }).catch(() => {});
    await cleanup(env.root);
  });
  let releaseFirst;
  const gate = new Promise((resolve) => {
    releaseFirst = resolve;
  });
  let secondRan = false;
  const provider = fakeProviderRuntime({
    run: async ({ task, onEvent }) => {
      if (task === "first") {
        onEvent({ type: "step", step: 1, message: "first is running" });
        await gate;
        return { text: "first result", usage: null, steps: 1 };
      }
      secondRan = true;
      return { text: "second result", usage: null, steps: 1 };
    },
  });
  manager = new TaskManager({
    config: env.config,
    bridgeHome: env.bridgeHome,
    registry: fakeRegistry([provider]),
    logger: silentLogger,
  });
  await manager.init();

  const first = await manager.submit({ task: "first", provider: "fake", workspace: env.workspace });
  await waitFor(async () => (await manager.get(first.id)).status === "running");
  const second = await manager.submit({ task: "second", provider: "fake", workspace: env.workspace });
  const queued = await manager.get(second.id);
  assert.equal(queued.status, "queued");

  const cancelled = await manager.cancel(second.id);
  assert.equal(cancelled.status, "cancelled");
  assert.equal(cancelled.error.code, "TASK_CANCELLED");

  releaseFirst();
  const firstResult = await manager.wait(first.id, 2000);
  assert.equal(firstResult.status, "succeeded");
  assert.equal(firstResult.result, "first result");
  const secondResult = await manager.wait(second.id, 100);
  assert.equal(secondResult.status, "cancelled");
  assert.equal(secondRan, false);
});

test("rejects shell requests for a provider without the shell tool", async (t) => {
  const env = await createTaskManagerEnvironment();
  let manager;
  t.after(async () => {
    await manager?.shutdown({ reason: "test finished" }).catch(() => {});
    await cleanup(env.root);
  });
  manager = new TaskManager({
    config: env.config,
    bridgeHome: env.bridgeHome,
    registry: fakeRegistry([fakeProviderRuntime()]),
    logger: silentLogger,
  });
  await manager.init();
  await assert.rejects(
    manager.submit({ task: "run something", provider: "fake", workspace: env.workspace, shell: true }),
    (error) => error instanceof TaskInputError && error.code === "SHELL_NOT_AVAILABLE",
  );
});

test("marks tasks left running after a restart as failed", async (t) => {
  const env = await createTaskManagerEnvironment();
  let manager;
  t.after(async () => {
    await manager?.shutdown({ reason: "test finished" }).catch(() => {});
    await cleanup(env.root);
  });
  const id = randomId("task");
  const task = {
    id,
    status: "running",
    provider: "fake",
    provider_label: "Fake",
    kind: "openai",
    model: "fake-1",
    task: "interrupted work",
    workspace: env.workspace,
    workspace_is_scratch: false,
    options: { shell: false, max_steps: 2 },
    created_at: new Date().toISOString(),
    started_at: new Date().toISOString(),
    finished_at: null,
    updated_at: new Date().toISOString(),
    duration_ms: null,
    result: null,
    error: null,
    usage: { input_tokens: 0, output_tokens: 0, total_tokens: 0 },
    steps: 0,
    progress: [],
    files_changed: [],
    files_changed_truncated: false,
    cancel_requested: false,
  };
  await new TaskStore({ bridgeHome: env.bridgeHome }).save(task);
  manager = new TaskManager({
    config: env.config,
    bridgeHome: env.bridgeHome,
    registry: fakeRegistry([fakeProviderRuntime()]),
    logger: silentLogger,
  });
  await manager.init();
  const recovered = await manager.get(id);
  assert.equal(recovered.status, "failed");
  assert.equal(recovered.error.code, "TASK_INTERRUPTED");
  assert.match(recovered.error.message, /restarted/i);
  assert.ok(recovered.progress.some((event) => /restarted/i.test(event.message)));
});

test("shell is allowed by default when the provider includes the shell tool", async (t) => {
  const env = await createTaskManagerEnvironment();
  let manager;
  t.after(async () => {
    await manager?.shutdown({ reason: "test finished" }).catch(() => {});
    await cleanup(env.root);
  });
  const provider = fakeProviderRuntime({
    tools: ["files", "shell"],
    supportsShell: true,
    run: async () => ({ text: "shell allowed", usage: null, steps: 1 }),
  });
  manager = new TaskManager({
    config: env.config,
    bridgeHome: env.bridgeHome,
    registry: fakeRegistry([provider]),
    logger: silentLogger,
  });
  await manager.init();
  const defaultShell = await manager.submit({ task: "default shell", provider: "fake", workspace: env.workspace });
  assert.equal(defaultShell.options.shell, true);
  const withoutShell = await manager.submit({ task: "no shell", provider: "fake", workspace: env.workspace, shell: false });
  assert.equal(withoutShell.options.shell, false);
  assert.equal((await manager.wait(defaultShell.id, 2000)).status, "succeeded");
  assert.equal((await manager.wait(withoutShell.id, 2000)).status, "succeeded");
});

test("scratch workspace is created when workspace is omitted", async (t) => {
  const env = await createTaskManagerEnvironment();
  let manager;
  t.after(async () => {
    await manager?.shutdown({ reason: "test finished" }).catch(() => {});
    await cleanup(env.root);
  });
  manager = new TaskManager({
    config: env.config,
    bridgeHome: env.bridgeHome,
    registry: fakeRegistry([fakeProviderRuntime()]),
    logger: silentLogger,
  });
  await manager.init();
  const submitted = await manager.submit({ task: "use scratch", provider: "fake" });
  assert.equal(submitted.workspace_is_scratch, true);
  assert.ok(submitted.workspace.startsWith(path.join(env.bridgeHome, "workspaces")));
  const final = await manager.wait(submitted.id, 2000);
  assert.equal(final.status, "succeeded");
});
