import test from "node:test";
import assert from "node:assert/strict";
import { PassThrough } from "node:stream";
import { TaskManager } from "../src/agent/task-manager.mjs";
import { createMcpTools } from "../src/mcp/tools.mjs";
import { createMcpProtocol } from "../src/mcp/protocol.mjs";
import { runStdioServer } from "../src/mcp/stdio.mjs";
import { startHttpServer } from "../src/mcp/http-server.mjs";
import {
  cleanup,
  createTaskManagerEnvironment,
  fakeProviderRuntime,
  fakeRegistry,
  silentLogger,
} from "./helpers.mjs";

const TOKEN = "test-token-12345";

async function setup(t) {
  const env = await createTaskManagerEnvironment();
  let manager;
  let httpServer;
  t.after(async () => {
    await httpServer?.close().catch(() => {});
    await manager?.shutdown({ reason: "test finished" }).catch(() => {});
    await cleanup(env.root);
  });
  const provider = fakeProviderRuntime({
    run: async ({ onEvent }) => {
      onEvent({ type: "step", step: 1, message: "test work" });
      return {
        text: "subagent result",
        usage: { inputTokens: 2, outputTokens: 1, totalTokens: 3 },
        steps: 1,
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
  const tools = createMcpTools({ registry, manager, config: env.config });
  const protocol = createMcpProtocol({ tools, logger: silentLogger });
  const messages = [];
  httpServer = await startHttpServer({
    protocol,
    manager,
    registry,
    config: env.config,
    token: TOKEN,
    host: "127.0.0.1",
    port: 0,
    logger: silentLogger,
  });
  return { env, manager, registry, tools, protocol, httpServer, messages };
}

async function post(base, pathname, payload, { token = TOKEN } = {}) {
  const response = await fetch(`${base}${pathname}`, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      Accept: "application/json, text/event-stream",
      ...(token ? { Authorization: `Bearer ${token}` } : {}),
    },
    body: typeof payload === "string" ? payload : JSON.stringify(payload),
  });
  const text = await response.text();
  let body = null;
  if (text) {
    try {
      body = JSON.parse(text);
    } catch {
      body = text;
    }
  }
  return { response, body };
}

async function get(base, pathname, { token = TOKEN } = {}) {
  const response = await fetch(`${base}${pathname}`, {
    headers: token ? { Authorization: `Bearer ${token}` } : {},
  });
  const text = await response.text();
  let body = null;
  if (text) {
    try {
      body = JSON.parse(text);
    } catch {
      body = text;
    }
  }
  return { response, body };
}

async function rpc(base, method, params, id = 1) {
  return await post(base, "/mcp", { jsonrpc: "2.0", id, method, params });
}

function toolJson(response) {
  return JSON.parse(response.result.content[0].text);
}

test("HTTP API enforces bearer auth and exposes a health probe", async (t) => {
  const { httpServer, env } = await setup(t);
  const base = httpServer.url;

  const health = await get(base, "/healthz", { token: null });
  assert.equal(health.response.status, 200);
  assert.equal(health.body.ok, true);
  assert.equal(health.body.service, "muse-agent-bridge");

  const noToken = await post(base, "/mcp", { jsonrpc: "2.0", id: 1, method: "ping" }, { token: null });
  assert.equal(noToken.response.status, 401);
  assert.match(noToken.response.headers.get("www-authenticate"), /Bearer/);
  assert.equal(noToken.body.error.code, "UNAUTHORIZED");

  const wrong = await get(base, "/v1/providers", { token: "wrong-token-000" });
  assert.equal(wrong.response.status, 401);

  const providers = await get(base, "/v1/providers");
  assert.equal(providers.response.status, 200);
  assert.equal(providers.body.ok, true);
  assert.equal(providers.body.providers[0].id, "fake");
  assert.equal(providers.body.providers[0].ready, true);

  const openApiNoAuth = await get(base, "/openapi.json", { token: null });
  assert.equal(openApiNoAuth.response.status, 401);
  const openApi = await get(base, "/openapi.json");
  assert.equal(openApi.response.status, 200);
  assert.equal(openApi.body.openapi, "3.0.3");
  assert.ok(openApi.body.paths["/v1/tasks"]);

  const getMcp = await get(base, "/mcp");
  assert.equal(getMcp.response.status, 405);
  assert.match(getMcp.response.headers.get("allow"), /POST/);

  const invalidJson = await post(base, "/mcp", "{not json", {});
  assert.equal(invalidJson.response.status, 400);
  assert.equal(invalidJson.body.error.code, -32700);
  assert.ok(env.workspace);
});

test("MCP initialize, tools/list, delegate and polling tools work", async (t) => {
  const { httpServer, env } = await setup(t);
  const base = httpServer.url;

  const init = await rpc(base, "initialize", {
    protocolVersion: "2025-06-18",
    capabilities: {},
    clientInfo: { name: "test", version: "1" },
  });
  assert.equal(init.response.status, 200);
  assert.equal(init.body.jsonrpc, "2.0");
  assert.equal(init.body.id, 1);
  assert.equal(init.body.result.protocolVersion, "2025-06-18");
  assert.equal(init.body.result.serverInfo.name, "muse-agent-bridge");
  assert.ok(init.body.result.capabilities.tools);
  assert.match(init.body.result.instructions, /muse_delegate/);

  const notification = await post(base, "/mcp", {
    jsonrpc: "2.0",
    method: "notifications/initialized",
  });
  assert.equal(notification.response.status, 202);
  assert.equal(notification.body, null);

  const listed = await rpc(base, "tools/list", {});
  const names = listed.body.result.tools.map((tool) => tool.name).sort();
  assert.deepEqual(names, [
    "muse_delegate",
    "muse_list_providers",
    "muse_task_cancel",
    "muse_task_list",
    "muse_task_status",
    "muse_task_wait",
  ]);
  const delegateTool = listed.body.result.tools.find((tool) => tool.name === "muse_delegate");
  assert.equal(delegateTool.inputSchema.required[0], "task");

  const providersCall = await rpc(base, "tools/call", { name: "muse_list_providers", arguments: {} }, 2);
  assert.equal(providersCall.body.result.isError, undefined);
  const providers = toolJson(providersCall.body);
  assert.equal(providers.ok, true);
  assert.equal(providers.providers[0].id, "fake");
  assert.ok(Array.isArray(providers.bridge.allowed_workspace_roots));
  assert.equal(providers.bridge.scratch_workspace_available, true);

  const delegated = await rpc(
    base,
    "tools/call",
    { name: "muse_delegate", arguments: { task: "say hello", provider: "fake", wait_seconds: 5 } },
    3,
  );
  assert.equal(delegated.body.result.isError, undefined);
  const delegatedPayload = toolJson(delegated.body);
  assert.equal(delegatedPayload.ok, true);
  assert.equal(delegatedPayload.task.status, "succeeded");
  assert.equal(delegatedPayload.task.result, "subagent result");
  assert.equal(delegatedPayload.task.workspace_is_scratch, true);
  const taskId = delegatedPayload.task.id;

  const status = await rpc(
    base,
    "tools/call",
    { name: "muse_task_status", arguments: { task_id: taskId } },
    4,
  );
  const statusPayload = toolJson(status.body);
  assert.equal(statusPayload.task.status, "succeeded");
  assert.equal(statusPayload.task.result, "subagent result");

  const waited = await rpc(
    base,
    "tools/call",
    { name: "muse_task_wait", arguments: { task_id: taskId, timeout_seconds: 0 } },
    5,
  );
  assert.equal(toolJson(waited.body).task.id, taskId);

  const list = await rpc(
    base,
    "tools/call",
    { name: "muse_task_list", arguments: { limit: 10 } },
    6,
  );
  const listPayload = toolJson(list.body);
  assert.ok(listPayload.tasks.some((task) => task.id === taskId));

  const unknownTool = await rpc(base, "tools/call", { name: "no_such_tool", arguments: {} }, 7);
  assert.equal(unknownTool.body.error.code, -32602);

  const unknownMethod = await rpc(base, "no/such/method", {}, 8);
  assert.equal(unknownMethod.body.error.code, -32601);

  const invalidParams = await rpc(base, "tools/call", { name: "muse_task_status", arguments: [] }, 9);
  assert.equal(invalidParams.body.error.code, -32602);
  assert.ok(env.root);
});

test("REST task API can delegate, query and long-poll", async (t) => {
  const { httpServer, env } = await setup(t);
  const base = httpServer.url;

  const delegated = await post(base, "/v1/tasks", {
    task: "do rest work",
    provider: "fake",
    wait_seconds: 5,
  });
  assert.equal(delegated.response.status, 202);
  assert.equal(delegated.body.ok, true);
  assert.equal(delegated.body.task.status, "succeeded");
  assert.equal(delegated.body.task.result, "subagent result");
  const taskId = delegated.body.task.id;

  const fetched = await get(base, `/v1/tasks/${taskId}?wait_seconds=5`);
  assert.equal(fetched.response.status, 200);
  assert.equal(fetched.body.task.id, taskId);

  const list = await get(base, "/v1/tasks?limit=5&status=succeeded");
  assert.equal(list.response.status, 200);
  assert.ok(list.body.tasks.some((task) => task.id === taskId));

  const cancelled = await post(base, `/v1/tasks/${taskId}/cancel`, {});
  assert.equal(cancelled.response.status, 200);
  assert.equal(cancelled.body.task.status, "succeeded");

  const notFound = await get(base, "/v1/tasks/task_ffffffffffffffffffff");
  assert.equal(notFound.response.status, 404);
  assert.equal(notFound.body.error.code, "TASK_NOT_FOUND");

  const badBody = await post(base, "/v1/tasks", { task: "" });
  assert.equal(badBody.response.status, 400);

  const badStatus = await get(base, "/v1/tasks?status=weird");
  assert.equal(badStatus.response.status, 400);
  assert.ok(env.root);
});

test("stdio transport writes newline-delimited JSON and skips notifications", async (t) => {
  const env = await createTaskManagerEnvironment();
  let manager;
  t.after(async () => {
    await manager?.shutdown({ reason: "test finished" }).catch(() => {});
    await cleanup(env.root);
  });
  const provider = fakeProviderRuntime({
    run: async () => ({
      text: "stdio result",
      usage: { inputTokens: 1, outputTokens: 1, totalTokens: 2 },
      steps: 1,
    }),
  });
  const registry = fakeRegistry([provider]);
  manager = new TaskManager({
    config: env.config,
    bridgeHome: env.bridgeHome,
    registry,
    logger: silentLogger,
  });
  await manager.init();
  const tools = createMcpTools({ registry, manager, config: env.config });
  const protocol = createMcpProtocol({ tools, logger: silentLogger });

  const input = new PassThrough();
  const output = new PassThrough();
  const chunks = [];
  output.on("data", (chunk) => chunks.push(chunk));
  let ended = false;
  const stdio = runStdioServer({
    protocol,
    input,
    output,
    logger: silentLogger,
    onEnd: async () => {
      ended = true;
    },
  });

  const messages = [
    { jsonrpc: "2.0", id: 1, method: "initialize", params: { protocolVersion: "2024-11-05" } },
    { jsonrpc: "2.0", method: "notifications/initialized" },
    { jsonrpc: "2.0", id: 2, method: "tools/list", params: {} },
    { jsonrpc: "2.0", id: 3, method: "ping" },
  ];
  input.write(messages.map((message) => JSON.stringify(message)).join("\n") + "\n");
  input.write("not json\n");
  input.end();
  await stdio.done;

  assert.equal(ended, true);
  const responses = Buffer.concat(chunks)
    .toString("utf8")
    .trim()
    .split("\n")
    .filter(Boolean)
    .map((line) => JSON.parse(line));
  const byId = new Map(responses.filter((item) => item.id !== null).map((item) => [item.id, item]));
  assert.equal(byId.get(1).result.protocolVersion, "2024-11-05");
  assert.ok(byId.get(2).result.tools.length >= 6);
  assert.deepEqual(byId.get(3).result, {});
  assert.equal(responses.filter((item) => item.method).length, 0);
  assert.ok(responses.some((item) => item.id === null && item.error.code === -32700));
});
