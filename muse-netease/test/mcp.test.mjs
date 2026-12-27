import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { createMcpProtocol } from "../src/mcp/protocol.mjs";
import { startHttpServer } from "../src/mcp/http.mjs";
import { makeTools, tempHome } from "./helpers.mjs";

const TOKEN = "test-token-0123456789abcdef";

async function startTestServer(t, { allowUrlToken = false, routes = {} } = {}) {
  const home = tempHome();
  t.after(() => fs.rmSync(home, { recursive: true, force: true }));
  const { tools } = makeTools({
    jar: {},
    home,
    cookieFile: path.join(home, "cookie.json"),
    routes,
  });
  const protocol = createMcpProtocol({ tools, instructions: tools.instructions });
  const started = await startHttpServer({
    protocol,
    token: TOKEN,
    host: "127.0.0.1",
    port: 0,
    allowUrlToken,
    logger: null,
  });
  t.after(async () => {
    await new Promise((resolve) => {
      started.server.close(resolve);
      started.server.closeAllConnections?.();
    });
  });
  return { ...started, tools, base: `http://127.0.0.1:${started.port}` };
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

test("health check is public; MCP requires a bearer token", async (t) => {
  const server = await startTestServer(t);
  const health = await fetch(`${server.base}/healthz`);
  assert.equal(health.status, 200);
  assert.deepEqual(await health.json(), { ok: true, name: "muse-netease", version: "0.1.0" });

  const noAuth = await post(server.base, { jsonrpc: "2.0", id: 1, method: "tools/list", params: {} });
  assert.equal(noAuth.response.status, 401);
  const wrongAuth = await post(
    server.base,
    { jsonrpc: "2.0", id: 1, method: "tools/list", params: {} },
    { Authorization: "Bearer wrong-token-0123456789" },
  );
  assert.equal(wrongAuth.response.status, 401);

  const init = await post(
    server.base,
    {
      jsonrpc: "2.0",
      id: 1,
      method: "initialize",
      params: { protocolVersion: "2025-11-25", capabilities: {}, clientInfo: { name: "test", version: "1" } },
    },
    { Authorization: `Bearer ${TOKEN}` },
  );
  assert.equal(init.response.status, 200);
  assert.equal(init.json.result.protocolVersion, "2025-11-25");
  assert.equal(init.json.result.serverInfo.name, "muse-netease");
});

test("initialize echoes supported versions and falls back to the latest", async (t) => {
  const server = await startTestServer(t);
  const headers = { Authorization: `Bearer ${TOKEN}` };
  for (const version of ["2025-06-18", "2025-03-26", "2024-11-05"]) {
    const { json } = await post(
      server.base,
      {
        jsonrpc: "2.0",
        id: version,
        method: "initialize",
        params: { protocolVersion: version, capabilities: {}, clientInfo: { name: "test", version: "1" } },
      },
      headers,
    );
    assert.equal(json.result.protocolVersion, version);
  }
  const latest = await post(
    server.base,
    {
      jsonrpc: "2.0",
      id: "unknown",
      method: "initialize",
      params: { protocolVersion: "1999-01-01", capabilities: {}, clientInfo: { name: "test", version: "1" } },
    },
    headers,
  );
  assert.equal(latest.json.result.protocolVersion, "2025-11-25");
});

test("tools/list and tools/call work over HTTP", async (t) => {
  const server = await startTestServer(t, {
    routes: {
      "/eapi/cloudsearch/pc": () => ({
        code: 200,
        result: {
          songCount: 1,
          songs: [{ id: 1, name: "歌", ar: [{ id: 2, name: "歌手" }], al: { id: 3, name: "专辑" }, dt: 1000 }],
        },
      }),
    },
  });
  const headers = { Authorization: `Bearer ${TOKEN}` };
  const list = await post(server.base, { jsonrpc: "2.0", id: 2, method: "tools/list", params: {} }, headers);
  assert.equal(list.response.status, 200);
  assert.equal(list.json.result.tools.length, 29);

  const search = await post(
    server.base,
    {
      jsonrpc: "2.0",
      id: 3,
      method: "tools/call",
      params: { name: "netease_search", arguments: { keywords: "歌" } },
    },
    headers,
  );
  assert.equal(search.response.status, 200);
  assert.equal(search.json.result.isError, undefined);
  const payload = JSON.parse(search.json.result.content[0].text);
  assert.equal(payload.ok, true);
  assert.equal(payload.songs[0].name, "歌");

  const notLogged = await post(
    server.base,
    {
      jsonrpc: "2.0",
      id: 4,
      method: "tools/call",
      params: { name: "netease_like_song", arguments: { id: 1 } },
    },
    headers,
  );
  assert.equal(notLogged.response.status, 200);
  assert.equal(notLogged.json.result.isError, true);

  const unknownTool = await post(
    server.base,
    {
      jsonrpc: "2.0",
      id: 5,
      method: "tools/call",
      params: { name: "no_such_tool", arguments: {} },
    },
    headers,
  );
  assert.equal(unknownTool.json.error.code, -32602);
});

test("notifications, batches, method errors and transport methods", async (t) => {
  const server = await startTestServer(t);
  const headers = { Authorization: `Bearer ${TOKEN}`, "Content-Type": "application/json" };

  const notification = await fetch(`${server.base}/mcp`, {
    method: "POST",
    headers,
    body: JSON.stringify({ jsonrpc: "2.0", method: "notifications/initialized" }),
  });
  assert.equal(notification.status, 202);
  assert.equal(await notification.text(), "");

  const batch = await post(
    server.base,
    [
      { jsonrpc: "2.0", id: 1, method: "ping", params: {} },
      { jsonrpc: "2.0", id: 2, method: "ping", params: {} },
    ],
    { Authorization: `Bearer ${TOKEN}` },
  );
  assert.equal(batch.json.length, 2);

  const unknown = await post(
    server.base,
    { jsonrpc: "2.0", id: 2, method: "unknown/method", params: {} },
    { Authorization: `Bearer ${TOKEN}` },
  );
  assert.equal(unknown.json.error.code, -32601);

  const get = await fetch(`${server.base}/mcp`, { headers: { Authorization: `Bearer ${TOKEN}` } });
  assert.equal(get.status, 405);
  const del = await fetch(`${server.base}/mcp`, {
    method: "DELETE",
    headers: { Authorization: `Bearer ${TOKEN}` },
  });
  assert.equal(del.status, 204);

  const malformed = await fetch(`${server.base}/mcp`, {
    method: "POST",
    headers,
    body: "{not json",
  });
  assert.equal(malformed.status, 400);
  assert.equal((await malformed.json()).error.code, -32700);
});

test("URL token auth is disabled by default and can be enabled explicitly", async (t) => {
  const disabled = await startTestServer(t);
  const disabledResponse = await fetch(`${disabled.base}/mcp/${TOKEN}`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ jsonrpc: "2.0", id: 1, method: "ping" }),
  });
  assert.equal(disabledResponse.status, 404);

  const enabled = await startTestServer(t, { allowUrlToken: true });
  const enabledResponse = await fetch(`${enabled.base}/mcp/${TOKEN}`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ jsonrpc: "2.0", id: 1, method: "ping" }),
  });
  assert.equal(enabledResponse.status, 200);
  assert.deepEqual((await enabledResponse.json()).result, {});
});

test("unknown paths and methods do not bypass MCP handling", async (t) => {
  const server = await startTestServer(t);
  assert.equal((await fetch(`${server.base}/` )).status, 404);
  assert.equal((await fetch(`${server.base}/healthz`, { method: "POST" })).status, 405);
  assert.equal((await fetch(`${server.base}/mcp/anything`)).status, 404);
});

const MODERN = "2026-07-28";
let modernId = 100;

function modernRequest(method, params = {}, { headers = {}, name, version = MODERN } = {}) {
  const id = modernId++;
  const body = {
    jsonrpc: "2.0",
    id,
    method,
    params: {
      ...params,
      _meta: {
        "io.modelcontextprotocol/protocolVersion": version,
        "io.modelcontextprotocol/clientInfo": { name: "test-client", version: "1.0.0" },
        "io.modelcontextprotocol/clientCapabilities": {},
      },
    },
  };
  return {
    body,
    headers: {
      "MCP-Protocol-Version": version,
      "Mcp-Method": method,
      ...(name ? { "Mcp-Name": name } : {}),
      ...headers,
    },
  };
}

test("modern era: discover, tools/list, and tools/call", async (t) => {
  const server = await startTestServer(t, {
    routes: {
      "/eapi/cloudsearch/pc": () => ({
        code: 200,
        result: { songCount: 0, songs: [] },
      }),
    },
  });
  const auth = { Authorization: `Bearer ${TOKEN}` };

  const discover = modernRequest("server/discover");
  const discoverResponse = await post(server.base, discover.body, { ...auth, ...discover.headers });
  assert.equal(discoverResponse.response.status, 200);
  const discovered = discoverResponse.json.result;
  assert.equal(discovered.resultType, "complete");
  assert.deepEqual(discovered.supportedVersions, [MODERN]);
  assert.equal(discovered.capabilities.tools !== undefined, true);
  assert.equal(discovered.ttlMs, 300000);
  assert.equal(discovered.cacheScope, "private");
  assert.equal(discovered._meta["io.modelcontextprotocol/serverInfo"].name, "muse-netease");
  assert.match(discovered.instructions, /网易云/);

  const list = modernRequest("tools/list");
  const listResponse = await post(server.base, list.body, { ...auth, ...list.headers });
  assert.equal(listResponse.response.status, 200);
  assert.equal(listResponse.json.result.resultType, "complete");
  assert.equal(listResponse.json.result.ttlMs, 300000);
  assert.equal(listResponse.json.result.cacheScope, "private");
  assert.equal(listResponse.json.result.tools.length, 29);
  assert.equal(listResponse.json.result._meta["io.modelcontextprotocol/serverInfo"].name, "muse-netease");

  const status = modernRequest("tools/call", { name: "netease_login_status", arguments: {} }, { name: "netease_login_status" });
  const statusResponse = await post(server.base, status.body, { ...auth, ...status.headers });
  assert.equal(statusResponse.response.status, 200);
  assert.equal(statusResponse.json.result.resultType, "complete");
  assert.equal(statusResponse.json.result._meta["io.modelcontextprotocol/serverInfo"].version, "0.1.0");
  const payload = JSON.parse(statusResponse.json.result.content[0].text);
  assert.equal(payload.logged_in, false);

  const search = modernRequest(
    "tools/call",
    { name: "netease_search", arguments: { keywords: "歌" } },
    { name: "netease_search" },
  );
  const searchResponse = await post(server.base, search.body, { ...auth, ...search.headers });
  assert.equal(searchResponse.json.result.resultType, "complete");
  const searchPayload = JSON.parse(searchResponse.json.result.content[0].text);
  assert.equal(searchPayload.ok, true);
  assert.equal(searchPayload.total, 0);
});

test("modern era: header and version validation", async (t) => {
  const server = await startTestServer(t);
  const auth = { Authorization: `Bearer ${TOKEN}` };

  const missingHeader = modernRequest("tools/list");
  const { ["MCP-Protocol-Version"]: _omitted, ...headersWithoutVersion } = missingHeader.headers;
  const missingResponse = await post(server.base, missingHeader.body, {
    ...auth,
    ...headersWithoutVersion,
  });
  assert.equal(missingResponse.response.status, 400);
  assert.equal(missingResponse.json.error.code, -32020);

  const mismatch = modernRequest("tools/list", {}, { headers: { "Mcp-Method": "tools/call" } });
  const mismatchResponse = await post(server.base, mismatch.body, { ...auth, ...mismatch.headers });
  assert.equal(mismatchResponse.response.status, 400);
  assert.equal(mismatchResponse.json.error.code, -32020);

  const missingName = modernRequest("tools/call", { name: "netease_login_status", arguments: {} });
  const missingNameResponse = await post(server.base, missingName.body, { ...auth, ...missingName.headers });
  assert.equal(missingNameResponse.response.status, 400);
  assert.equal(missingNameResponse.json.error.code, -32020);

  const unsupported = modernRequest("tools/list", {}, { version: "2099-01-01" });
  const unsupportedResponse = await post(server.base, unsupported.body, {
    ...auth,
    ...unsupported.headers,
  });
  assert.equal(unsupportedResponse.response.status, 400);
  assert.equal(unsupportedResponse.json.error.code, -32022);
  assert.ok(unsupportedResponse.json.error.data.supported.includes(MODERN));
});

test("modern era: origin, batching, and unknown methods", async (t) => {
  const server = await startTestServer(t);
  const auth = { Authorization: `Bearer ${TOKEN}` };

  const origin = modernRequest("tools/list");
  const originResponse = await post(server.base, origin.body, {
    ...auth,
    ...origin.headers,
    Origin: "https://evil.example",
  });
  assert.equal(originResponse.response.status, 403);

  const batch = [modernRequest("tools/list").body, modernRequest("tools/list").body];
  const batchResponse = await post(server.base, batch, {
    ...auth,
    "MCP-Protocol-Version": MODERN,
    "Mcp-Method": "tools/list",
  });
  assert.equal(batchResponse.response.status, 400);
  assert.equal(batchResponse.json.error.code, -32600);

  const unknown = modernRequest("unknown/method", {}, { headers: { "Mcp-Method": "unknown/method" } });
  const unknownResponse = await post(server.base, unknown.body, { ...auth, ...unknown.headers });
  assert.equal(unknownResponse.response.status, 404);
  assert.equal(unknownResponse.json.error.code, -32601);

  const ping = modernRequest("ping");
  const pingResponse = await post(server.base, ping.body, { ...auth, ...ping.headers });
  assert.equal(pingResponse.response.status, 404);
  assert.equal(pingResponse.json.error.code, -32601);
});
