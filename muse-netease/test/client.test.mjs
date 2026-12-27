import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { NeteaseClient, NeteaseError, ABROAD_ERROR_CODE } from "../src/netease/client.mjs";
import { saveCookie } from "../src/netease/cookies.mjs";
import { fakeNetease, TEST_KEY, tempHome } from "./helpers.mjs";

test("weapi request: signed body, cookie header, and device fields", async () => {
  const fake = fakeNetease({
    "/weapi/test/echo": (data, call) => {
      assert.equal(data.value, "你好");
      assert.equal(data.csrf_token, "csrf-value");
      assert.match(call.cookieHeader, /MUSIC_U=user-cookie/);
      assert.match(call.cookieHeader, /deviceId=/);
      return { code: 200, echo: data.value };
    },
  });
  const client = new NeteaseClient({
    jar: { MUSIC_U: "user-cookie", __csrf: "csrf-value" },
    fetch: fake.fetch,
    secretKey: () => TEST_KEY,
  });
  const { body } = await client.request("/api/test/echo", { value: "你好" });
  assert.equal(body.echo, "你好");
  assert.equal(fake.calls[0].crypto, "weapi");
});

test("fallback: retry with eapi after a non-auth business error", async () => {
  const fake = fakeNetease({
    "/weapi/fallback/test": () => ({ code: 400, msg: "try eapi" }),
    "/eapi/fallback/test": (data) => {
      assert.equal(data.header.os, "pc");
      return { code: 200, value: 7 };
    },
  });
  const client = new NeteaseClient({ jar: {}, fetch: fake.fetch, secretKey: () => TEST_KEY });
  const { body } = await client.request("/api/fallback/test", {}, { fallback: "eapi" });
  assert.equal(body.value, 7);
  assert.deepEqual(
    fake.calls.map((call) => call.crypto),
    ["weapi", "eapi"],
  );
});

test("login-required error is not hidden by fallback", async () => {
  const fake = fakeNetease({
    "/weapi/needs/login": () => ({ code: 301, msg: "需要登录" }),
    "/eapi/needs/login": () => ({ code: 200 }),
  });
  const client = new NeteaseClient({ jar: {}, fetch: fake.fetch, secretKey: () => TEST_KEY });
  await assert.rejects(
    () => client.request("/api/needs/login", {}, { fallback: "eapi" }),
    (error) => error instanceof NeteaseError && error.code === 301,
  );
  assert.equal(fake.calls.length, 1);
});

test("overseas encrypted response becomes a recoverable NeteaseError", async () => {
  const fake = fakeNetease({
    "/weapi/toplist": () => ({ code: 200, abroad: true, result: "31bb..." }),
  });
  const client = new NeteaseClient({ jar: {}, fetch: fake.fetch, secretKey: () => TEST_KEY });
  await assert.rejects(
    () => client.request("/api/toplist", {}),
    (error) => error instanceof NeteaseError && error.code === ABROAD_ERROR_CODE && /境外/.test(error.message),
  );
});

test("network failure has a useful message and no fallback", async () => {
  const client = new NeteaseClient({
    jar: {},
    fetch: async () => {
      throw new TypeError("fetch failed");
    },
    secretKey: () => TEST_KEY,
  });
  await assert.rejects(
    () => client.request("/api/toplist", {}, { fallback: "eapi" }),
    (error) =>
      error instanceof NeteaseError &&
      error.code === -1 &&
      /无法连接网易云音乐服务器/.test(error.message),
  );
});

test("myUid and login state", async () => {
  const fake = fakeNetease({
    "/weapi/w/nuser/account/get": () => ({
      code: 200,
      account: { id: 42, vipType: 0 },
      profile: { userId: 42, nickname: "tester" },
    }),
  });
  const loggedOut = new NeteaseClient({ jar: {}, fetch: fake.fetch, secretKey: () => TEST_KEY });
  assert.equal(loggedOut.loggedIn, false);
  await assert.rejects(() => loggedOut.myUid(), (error) => error.code === 301);

  const loggedIn = new NeteaseClient({
    jar: { MUSIC_U: "u" },
    fetch: fake.fetch,
    secretKey: () => TEST_KEY,
  });
  assert.equal(loggedIn.loggedIn, true);
  assert.equal(await loggedIn.myUid(), 42);
});

test("cookie file changes are picked up while the client is running", (t) => {
  const home = tempHome();
  t.after(() => fs.rmSync(home, { recursive: true, force: true }));
  const file = path.join(home, "cookie.json");
  const client = new NeteaseClient({ cookieFile: file, env: {}, fetch: async () => ({}) });
  assert.equal(client.loggedIn, false);

  saveCookie({ MUSIC_U: "new-session", __csrf: "c" }, { file });
  assert.equal(client.loggedIn, true);
  assert.equal(client.jar.MUSIC_U, "new-session");

  fs.rmSync(file);
  assert.equal(client.loggedIn, false);
});

test("setLoginCookie persists and logout clears it", (t) => {
  const home = tempHome();
  t.after(() => fs.rmSync(home, { recursive: true, force: true }));
  const file = path.join(home, "cookie.json");
  const client = new NeteaseClient({ cookieFile: file, env: {}, fetch: async () => ({}) });
  const saved = client.setLoginCookie({ MUSIC_U: "qr-cookie", __csrf: "x" });
  assert.equal(saved, file);
  assert.equal(JSON.parse(fs.readFileSync(file, "utf8")).cookie, "MUSIC_U=qr-cookie; __csrf=x");
  assert.equal(client.loggedIn, true);
  assert.equal(client.cookieSource, "qr");

  client.logout();
  assert.equal(fs.existsSync(file), false);
  assert.equal(client.loggedIn, false);
  assert.equal(client.cookieSource, "none");
});
