import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { runCli } from "../src/cli.mjs";
import { cleanup, fakeFetch, tempHome } from "./helpers.mjs";

test("CLI login waits for browser authorization and stores the account", async () => {
  const originalFetch = globalThis.fetch;
  const originalHome = process.env.MUSE_WORKBUDDY_HOME;
  const originalLog = console.log;
  const originalError = console.error;
  const home = tempHome("cli-login-");
  process.env.MUSE_WORKBUDDY_HOME = home;
  const fake = fakeFetch({
    "POST /v2/plugin/auth/state": () => ({
      code: 0,
      data: { state: "state", authUrl: "https://www.workbuddy.cn/login?platform=workbuddy&state=state" },
    }),
    "GET /v2/plugin/auth/token": () => ({
      code: 0,
      data: {
        accessToken: "access-token",
        refreshToken: "refresh-token",
        expiresIn: 3600,
        domain: "www.workbuddy.cn",
      },
    }),
    "GET /v2/plugin/login/account": () => ({
      code: 0,
      data: { uid: "cli-user", nickname: "CLI 账号", type: "personal" },
    }),
  });
  globalThis.fetch = fake.fetchImpl;
  console.log = () => {};
  console.error = () => {};
  try {
    const code = await runCli(["login", "--label", "CLI 标签"]);
    assert.equal(code, 0);
    const stored = JSON.parse(fs.readFileSync(path.join(home, "accounts.json"), "utf8"));
    assert.equal(stored.accounts[0].id, "cli-user");
    assert.equal(stored.accounts[0].label, "CLI 标签");
    assert.equal(stored.active, "cli-user");
  } finally {
    console.log = originalLog;
    console.error = originalError;
    globalThis.fetch = originalFetch;
    if (originalHome === undefined) delete process.env.MUSE_WORKBUDDY_HOME;
    else process.env.MUSE_WORKBUDDY_HOME = originalHome;
    cleanup(home);
  }
});
