import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { eapiDecrypt, weapiDecrypt } from "../src/netease/crypto.mjs";
import { NeteaseClient } from "../src/netease/client.mjs";
import { createNeteaseTools } from "../src/mcp/tools.mjs";

export const TEST_KEY = "testKey123456789";

export function tempHome(prefix = "muse-netease-test-") {
  return fs.mkdtempSync(path.join(os.tmpdir(), prefix));
}

/** A small fake NetEase endpoint. Handlers receive decrypted form data. */
export function fakeNetease(routes = {}, { secretKey = TEST_KEY } = {}) {
  const calls = [];
  const fetch = async (url, init) => {
    const target = new URL(url);
    const form = new URLSearchParams(init.body);
    let crypto;
    let data;
    if (target.pathname.startsWith("/weapi/")) {
      crypto = "weapi";
      assert.match(form.get("encSecKey"), /^[0-9a-f]{256}$/);
      data = weapiDecrypt(form.get("params"), secretKey);
    } else if (target.pathname.startsWith("/eapi/")) {
      crypto = "eapi";
      const decoded = eapiDecrypt(form.get("params"));
      assert.equal(decoded.uri, `/api/${target.pathname.slice(6)}`);
      data = decoded.data;
    } else {
      throw new Error(`Unexpected fake NetEase URL: ${url}`);
    }

    const call = {
      path: target.pathname,
      crypto,
      data,
      headers: init.headers,
      cookieHeader: init.headers?.Cookie ?? init.headers?.cookie,
      body: form,
    };
    calls.push(call);
    const handler = routes[target.pathname];
    if (!handler) {
      return new Response(JSON.stringify({ code: 404, msg: `no route ${target.pathname}` }), {
        status: 200,
        headers: { "content-type": "application/json" },
      });
    }
    const result = await handler(data, call, calls);
    const raw = result && Object.prototype.hasOwnProperty.call(result, "body") && result.body !== undefined;
    const body = raw ? result.body : result;
    const headers = new Headers({ "content-type": "application/json" });
    for (const cookie of result?.setCookie ?? []) headers.append("set-cookie", cookie);
    return new Response(JSON.stringify(body ?? {}), {
      status: result?.status ?? 200,
      headers,
    });
  };
  return { fetch, calls };
}

export function makeClient({
  routes = {},
  jar = {},
  cookieFile,
  cookieSource,
  fetch,
} = {}) {
  const fake = fakeNetease(routes);
  const client = new NeteaseClient({
    jar,
    cookieFile,
    cookieSource,
    fetch: fetch ?? fake.fetch,
    secretKey: () => TEST_KEY,
  });
  return { client, fake, calls: fake.calls };
}

export function makeTools(options = {}) {
  const { client, fake } = makeClient(options);
  const home = options.home;
  const tools = createNeteaseTools({
    client,
    home,
    qrImagePath: home ? path.join(home, "login-qr.png") : undefined,
    readOnly: options.readOnly ?? false,
  });
  return { client, fake, calls: fake.calls, tools };
}

export async function callTool(tools, name, args = {}) {
  const result = await tools.callTool(name, args);
  const text = result.content.find((item) => item.type === "text")?.text;
  let data;
  try {
    data = JSON.parse(text);
  } catch {
    data = text;
  }
  return { result, data };
}

export function setAccountResponse(uid = 42, nickname = "测试用户") {
  return {
    code: 200,
    account: { id: uid, vipType: 11 },
    profile: { userId: uid, nickname, vipType: 11, followeds: 3, follows: 4, playlistCount: 2 },
  };
}
