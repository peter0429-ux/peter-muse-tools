import test from "node:test";
import assert from "node:assert/strict";
import { createApp } from "../src/app.mjs";
import { createWorkBuddyTools } from "../src/mcp/tools.mjs";
import { createMcpProtocol } from "../src/mcp/protocol.mjs";
import { startHttpServer } from "../src/mcp/http.mjs";
import { cleanup, makeConfig, silentLogger, tempHome } from "./helpers.mjs";

const TOKEN = "test-token-0123456789abcdef";

async function startTestServer(t, { readOnly = false } = {}) {
  const home = tempHome();
  t.after(() => cleanup(home));
  const config = makeConfig({ home });
  const app = await createApp({ home, config, initTasks: false, logger: silentLogger });
  const tools = createWorkBuddyTools({ app, readOnly });
  const protocol = createMcpProtocol({ tools, instructions: tools.instructions });
  const started = await startHttpServer({ protocol, token: TOKEN, host: "127.0.0.1", port: 0, logger: silentLogger });
  t.after(async () => {
    await new Promise((resolve) => {
      started.server.close(resolve);
      started.server.closeAllConnections?.();
    });
  });
  return { base: `http://127.0.0.1:${started.port}`, tools, protocol };
}

async function post(base, payload, headers = {}) {
  const response = await fetch(`${base}/mcp`, {
    method: "POST",
    headers: { "Content-Type": "application/json", ...headers },
    body: JSON.stringify(payload),
  });
  const text = await response.text();
  let json;
  try {
    json = text ? JSON.parse(text) : undefined;
  } catch {
    json = text;
  }
  return { response, json };
}

test("health is public, MCP needs a bearer token, and tool discovery works", async (t) => {
  const server = await startTestServer(t);
  const health = await fetch(`${server.base}/healthz`);
  assert.equal(health.status, 200);
  assert.deepEqual(await health.json(), { ok: true, name: "muse-workbuddy", version: "0.1.0" });

  const noAuth = await post(server.base, { jsonrpc: "2.0", id: 1, method: "tools/list", params: {} });
  assert.equal(noAuth.response.status, 401);
  const auth = { Authorization: `Bearer ${TOKEN}` };
  const init = await post(
    server.base,
    {
      jsonrpc: "2.0",
      id: 1,
      method: "initialize",
      params: { protocolVersion: "2025-11-25", capabilities: {}, clientInfo: { name: "test", version: "1" } },
    },
    auth,
  );
  assert.equal(init.response.status, 200);
  assert.equal(init.json.result.serverInfo.name, "muse-workbuddy");

  const list = await post(server.base, { jsonrpc: "2.0", id: 2, method: "tools/list", params: {} }, auth);
  const names = list.json.result.tools.map((tool) => tool.name);
  for (const expected of [
    "workbuddy_info",
    "workbuddy_login_start",
    "workbuddy_accounts_list",
    "workbuddy_status",
    "workbuddy_checkin",
    "workbuddy_models",
    "workbuddy_delegate",
    "workbuddy_task_wait",
  ]) {
    assert.ok(names.includes(expected), `missing ${expected}`);
  }
});

test("workbuddy_info and accounts_list work over tools/call", async (t) => {
  const server = await startTestServer(t);
  const headers = { Authorization: `Bearer ${TOKEN}` };
  const auth = { Authorization: `Bearer ${TOKEN}`, "MCP-Protocol-Version": "2026-07-28", "MCP-Method": "tools/call", "MCP-Tool-Name": "workbuddy_info" };
  void auth;
  const info = await post(
    server.base,
    {
      jsonrpc: "2.0",
      id: 3,
      method: "tools/call",
      params: { name: "workbuddy_info", arguments: {} },
    },
    headers,
  );
  assert.equal(info.response.status, 200);
  assert.equal(info.json.result.isError, undefined);
  const infoPayload = JSON.parse(info.json.result.content[0].text);
  assert.equal(infoPayload.ok, true);
  assert.equal(infoPayload.version, "0.1.0");
  assert.equal(infoPayload.accounts.count, 0);

  const accounts = await post(
    server.base,
    {
      jsonrpc: "2.0",
      id: 4,
      method: "tools/call",
      params: { name: "workbuddy_accounts_list", arguments: {} },
    },
    headers,
  );
  const accountsPayload = JSON.parse(accounts.json.result.content[0].text);
  assert.equal(accountsPayload.ok, true);
  assert.equal(accountsPayload.count, 0);
  assert.equal(accountsPayload.active_account_id, null);
});

test("read-only mode removes the write tools and marks the instructions", async (t) => {
  const server = await startTestServer(t, { readOnly: true });
  const headers = { Authorization: `Bearer ${TOKEN}` };
  const list = await post(server.base, { jsonrpc: "2.0", id: 5, method: "tools/list", params: {} }, headers);
  const names = list.json.result.tools.map((tool) => tool.name);
  assert.equal(names.includes("workbuddy_checkin"), false);
  assert.equal(names.includes("workbuddy_delegate"), false);
  assert.equal(names.includes("workbuddy_account_remove"), false);
  assert.ok(names.includes("workbuddy_status"));
  assert.equal(server.tools.instructions.includes("当前为只读模式"), true);
});
