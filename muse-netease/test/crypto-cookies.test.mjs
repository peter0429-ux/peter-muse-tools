import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { eapi, eapiDecrypt, randomSecretKey, weapi, weapiDecrypt } from "../src/netease/crypto.mjs";
import {
  deleteSavedCookie,
  loadInitialCookie,
  parseCookieString,
  parseSetCookie,
  saveCookie,
  serializeCookie,
} from "../src/netease/cookies.mjs";
import { ConfigError, ensureToken, generateToken, readToken, resolveHome, writeToken } from "../src/config.mjs";
import { qrMatrix, qrToAnsi, qrToPng, qrToText } from "../src/netease/qr.mjs";
import { tempHome } from "./helpers.mjs";

test("weapi: round trip and RSA key shape", () => {
  const data = { s: "晴天", type: 1, arr: [1, 2, 3] };
  const key = randomSecretKey();
  const encrypted = weapi(data, key);
  assert.match(encrypted.encSecKey, /^[0-9a-f]{256}$/);
  assert.deepEqual(weapiDecrypt(encrypted.params, key), data);
});

test("eapi: round trip and signature", () => {
  const data = { id: 123, nested: { ok: true } };
  const encrypted = eapi("/api/song/detail", data);
  assert.match(encrypted.params, /^[0-9A-F]+$/);
  const decoded = eapiDecrypt(encrypted.params);
  assert.equal(decoded.uri, "/api/song/detail");
  assert.deepEqual(decoded.data, data);
});

test("cookie parsing and serialization", () => {
  assert.deepEqual(parseCookieString("abc123"), { MUSIC_U: "abc123" });
  assert.deepEqual(parseCookieString("MUSIC_U=a=b; __csrf=c"), { MUSIC_U: "a=b", __csrf: "c" });
  assert.deepEqual(
    parseSetCookie([
      "MUSIC_U=xyz; Max-Age=1296000; Path=/",
      "__csrf=tok; Path=/",
      "MUSIC_R_T=; Max-Age=0",
    ]),
    { MUSIC_U: "xyz", __csrf: "tok" },
  );
  assert.equal(serializeCookie({ MUSIC_U: "x", __csrf: "y" }), "MUSIC_U=x; __csrf=y");
});

test("cookie file persistence, environment precedence, and deletion", (t) => {
  const home = tempHome();
  t.after(() => fs.rmSync(home, { recursive: true, force: true }));
  const file = path.join(home, "cookie.json");

  saveCookie({ MUSIC_U: "file-cookie" }, { file });
  const fromFile = loadInitialCookie({ file, env: {} });
  assert.equal(fromFile.source, "file");
  assert.equal(fromFile.jar.MUSIC_U, "file-cookie");

  const fromEnv = loadInitialCookie({
    file,
    env: { MUSE_NETEASE_COOKIE: "MUSIC_U=env-cookie", NETEASE_COOKIE: "MUSIC_U=other" },
  });
  assert.equal(fromEnv.source, "env");
  assert.equal(fromEnv.envName, "MUSE_NETEASE_COOKIE");
  assert.equal(fromEnv.jar.MUSIC_U, "env-cookie");

  deleteSavedCookie({ file });
  assert.equal(fs.existsSync(file), false);
  assert.equal(loadInitialCookie({ file, env: {} }).source, "none");
});

test("token config: init, env override and rotate validation", (t) => {
  const home = tempHome();
  t.after(() => fs.rmSync(home, { recursive: true, force: true }));

  const created = ensureToken({ home, env: {} });
  assert.equal(created.created, true);
  assert.ok(created.token.length >= 32);
  assert.equal(fs.readFileSync(path.join(home, "token"), "utf8").trim(), created.token);

  const again = ensureToken({ home, env: {} });
  assert.equal(again.created, false);
  assert.equal(again.token, created.token);

  const fromEnv = readToken({ home, env: { MUSE_NETEASE_TOKEN: "x".repeat(24) } });
  assert.equal(fromEnv.source, "env");
  assert.equal(fromEnv.token, "x".repeat(24));

  assert.throws(() => readToken({ home, env: { MUSE_NETEASE_TOKEN: "short" } }), ConfigError);
  const replacement = generateToken();
  writeToken(home, replacement);
  assert.equal(readToken({ home, env: {} }).token, replacement);
});

test("resolveHome supports tilde and environment override", () => {
  assert.equal(resolveHome({ HOME: "/home/test", MUSE_NETEASE_HOME: "~/custom" }), "/home/test/custom");
  assert.equal(resolveHome({ HOME: "/home/test" }), "/home/test/.muse-netease");
});

test("QR rendering produces a PNG and terminal output", (t) => {
  const home = tempHome();
  t.after(() => fs.rmSync(home, { recursive: true, force: true }));
  const text = "https://music.163.com/login?codekey=00000000-0000-0000-0000-000000000000";
  const matrix = qrMatrix(text);
  assert.ok(matrix.length >= 21);
  assert.ok(matrix.every((row) => row.length === matrix.length));
  assert.equal(matrix[0][0], true);
  assert.equal(matrix[0][1], true);

  const png = qrToPng(text);
  assert.deepEqual([...png.subarray(0, 8)], [137, 80, 78, 71, 13, 10, 26, 10]);
  assert.equal(png.subarray(12, 16).toString("ascii"), "IHDR");
  const width = png.readUInt32BE(16);
  const height = png.readUInt32BE(20);
  assert.equal(width, height);
  assert.ok(width > 200);

  const ascii = qrToText(text);
  assert.match(ascii, /[█▀▄]/);
  const ansi = qrToAnsi(text);
  assert.match(ansi, /\x1b\[30;107m/);
  fs.writeFileSync(path.join(home, "qr.png"), png);
});
