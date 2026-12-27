import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { NeteaseClient, NeteaseError } from "../src/netease/client.mjs";
import { startQrLogin, waitForQrLogin } from "../src/netease/qr-login.mjs";
import { fakeNetease, TEST_KEY, tempHome, setAccountResponse } from "./helpers.mjs";

test("QR start prefers web key and falls back to PC key", async () => {
  const web = fakeNetease({
    "/weapi/login/qrcode/unikey": (data) => {
      assert.equal(data.type, 1);
      return { code: 200, unikey: "web-key" };
    },
  });
  const webClient = new NeteaseClient({
    jar: {},
    fetch: web.fetch,
    secretKey: () => TEST_KEY,
  });
  const started = await startQrLogin(webClient);
  assert.equal(started.loginKey, "w:web-key");
  assert.equal(started.mode, "web");
  assert.equal(started.qrUrl, "https://music.163.com/login?codekey=web-key");

  const both = fakeNetease({
    "/weapi/login/qrcode/unikey": () => ({ code: 8821, msg: "risk control" }),
    "/eapi/login/qrcode/unikey": (data) => {
      assert.equal(data.type, 3);
      return { code: 200, unikey: "pc-key" };
    },
  });
  const pcClient = new NeteaseClient({
    jar: {},
    fetch: both.fetch,
    secretKey: () => TEST_KEY,
  });
  const fallback = await startQrLogin(pcClient);
  assert.equal(fallback.loginKey, "e:pc-key");
  assert.equal(fallback.mode, "pc");
  assert.deepEqual(
    both.calls.map((call) => call.crypto),
    ["weapi", "eapi"],
  );
});

test("QR check saves the cookie and returns the account nickname", async (t) => {
  const home = tempHome();
  t.after(() => fs.rmSync(home, { recursive: true, force: true }));
  const cookieFile = path.join(home, "cookie.json");
  const fake = fakeNetease({
    "/weapi/login/qrcode/client/login": (data) => {
      assert.equal(data.key, "key-1");
      return {
        code: 803,
        cookie: "MUSIC_U=qr-login; __csrf=csrf-new",
        setCookie: ["MUSIC_U=qr-login; Path=/", "__csrf=csrf-new; Path=/"],
      };
    },
    "/weapi/w/nuser/account/get": () => setAccountResponse(88, "扫码用户"),
  });
  const client = new NeteaseClient({
    jar: {},
    cookieFile,
    fetch: fake.fetch,
    secretKey: () => TEST_KEY,
  });

  const result = await waitForQrLogin(client, "w:key-1", { waitSeconds: 0 });
  assert.equal(result.status, "success");
  assert.equal(result.nickname, "扫码用户");
  assert.equal(result.user_id, 88);
  assert.equal(result.saved_to, cookieFile);
  assert.equal(client.cookieSource, "qr");
  assert.match(fs.readFileSync(cookieFile, "utf8"), /MUSIC_U=qr-login/);
});

test("QR check reports risk-control, expiry, and waiting states", async () => {
  for (const [code, expected] of [
    [8821, "blocked"],
    [800, "expired"],
    [801, "waiting"],
    [802, "scanned"],
  ]) {
    const fake = fakeNetease({
      "/weapi/login/qrcode/client/login": () => ({ code, msg: "state" }),
    });
    const client = new NeteaseClient({
      jar: {},
      fetch: fake.fetch,
      secretKey: () => TEST_KEY,
    });
    const result = await waitForQrLogin(client, "w:key", { waitSeconds: 0 });
    assert.equal(result.status, expected, `code ${code}`);
  }
});

test("QR check polls until the phone confirms", async (t) => {
  const home = tempHome();
  t.after(() => fs.rmSync(home, { recursive: true, force: true }));
  let polls = 0;
  const seen = [];
  const fake = fakeNetease({
    "/weapi/login/qrcode/client/login": () => {
      polls += 1;
      if (polls === 1) return { code: 802, nickname: "测试" };
      return {
        code: 803,
        setCookie: ["MUSIC_U=after-poll; Path=/"],
      };
    },
    "/weapi/w/nuser/account/get": () => setAccountResponse(9, "轮询成功"),
  });
  const client = new NeteaseClient({
    jar: {},
    cookieFile: path.join(home, "cookie.json"),
    fetch: fake.fetch,
    secretKey: () => TEST_KEY,
  });
  const result = await waitForQrLogin(client, "w:key", {
    waitSeconds: 1,
    pollMs: 5,
    onStatus: (state) => seen.push(state.status),
  });
  assert.equal(result.status, "success");
  assert.equal(result.nickname, "轮询成功");
  assert.ok(polls >= 2);
  assert.deepEqual(seen, ["scanned"]);
});

test("QR success without MUSIC_U is rejected", async () => {
  const fake = fakeNetease({
    "/weapi/login/qrcode/client/login": () => ({ code: 803, cookie: "__csrf=only" }),
  });
  const client = new NeteaseClient({
    jar: {},
    fetch: fake.fetch,
    secretKey: () => TEST_KEY,
  });
  await assert.rejects(
    () => waitForQrLogin(client, "w:key", { waitSeconds: 0 }),
    (error) => error instanceof NeteaseError && error.code === 803,
  );
});
