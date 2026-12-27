import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { AccountManager } from "../src/workbuddy/accounts.mjs";
import { LoginManager } from "../src/workbuddy/login.mjs";
import { filesFor } from "../src/config.mjs";
import { createRedactor } from "../src/util/redact.mjs";
import { cleanup, fakeFetch, silentLogger, tempHome } from "./helpers.mjs";

function loginRoutes({ tokenCalls = 0, refresh = null } = {}) {
  const state = { tokenCalls };
  return {
    state,
    routes: {
      "POST /v2/plugin/auth/state": () => ({
        code: 0,
        data: {
          state: "state-1",
          authUrl: "https://www.workbuddy.cn/login?platform=workbuddy&state=state-1",
        },
      }),
      "GET /v2/plugin/auth/token": () => {
        state.tokenCalls += 1;
        if (state.tokenCalls < 2) return { status: 400, body: { code: 11217, msg: "token not ready" } };
        return {
          code: 0,
          data: {
            accessToken: "access-1",
            refreshToken: "refresh-1",
            expiresIn: 3600,
            refreshExpiresIn: 7200,
            domain: "www.workbuddy.cn",
          },
        };
      },
      "GET /v2/plugin/login/account": () => ({
        code: 0,
        data: { uid: "user-1", nickname: "工作号", type: "personal" },
      }),
      "POST /v2/plugin/auth/token/refresh":
        refresh ??
        (() => ({
          code: 0,
          data: {
            accessToken: "access-2",
            refreshToken: "refresh-2",
            expiresIn: 3600,
            refreshExpiresIn: 7200,
            domain: "www.workbuddy.cn",
          },
        })),
    },
  };
}

test("browser login polling stores an account and hides tokens", async (t) => {
  const home = tempHome();
  t.after(() => cleanup(home));
  const { routes } = loginRoutes();
  const fake = fakeFetch(routes);
  const redactor = createRedactor();
  const accounts = new AccountManager({ home, env: {}, fetchImpl: fake.fetchImpl, logger: silentLogger, now: () => Date.now(), redactor, tokenMaxAgeMs: 3600_000 });
  const login = new LoginManager({ accounts, env: {}, fetchImpl: fake.fetchImpl, logger: silentLogger, pollIntervalMs: 1, timeoutMs: 1000 });
  const started = await login.start({ regionId: "cn", label: "账号 A", activate: true });
  assert.match(started.login_id, /^login_/);
  assert.match(started.auth_url, /loginSessionId=/);
  assert.match(started.auth_url, /version=/);
  assert.equal(started.status, "waiting");

  const result = await login.check({ loginId: started.login_id, waitSeconds: 3 });
  assert.equal(result.status, "ready");
  assert.equal(result.account.id, "user-1");
  assert.equal(result.account.nickname, "工作号");
  assert.equal(result.account.label, "账号 A");
  assert.equal(result.account.active, true);
  assert.equal(result.active, "user-1");

  const list = await accounts.listPublic();
  assert.equal(list.length, 1);
  assert.equal(list[0].id, "user-1");
  assert.equal(list[0].needs_login, false);
  assert.equal("accessToken" in list[0], false);
  assert.equal("refreshToken" in list[0], false);

  const stored = JSON.parse(fs.readFileSync(filesFor(home).accounts, "utf8"));
  assert.equal(stored.active, "user-1");
  assert.equal(stored.accounts[0].accessToken, "access-1");
  assert.equal(stored.accounts[0].refreshToken, "refresh-1");
  assert.equal(fs.statSync(filesFor(home).accounts).mode & 0o077, 0);

  const stateCall = fake.calls.find((call) => call.path === "/v2/plugin/auth/state");
  assert.equal(stateCall.headers["X-No-Authorization"], "true");
  assert.equal(stateCall.headers["X-Domain"], "www.workbuddy.cn");
  const accountCall = fake.calls.find((call) => call.path === "/v2/plugin/login/account");
  assert.equal(accountCall.headers.Authorization, "Bearer access-1");
});

test("refresh rotates tokens and redacts them from diagnostics", async (t) => {
  const home = tempHome();
  t.after(() => cleanup(home));
  const { routes } = loginRoutes();
  const fake = fakeFetch(routes);
  const redactor = createRedactor();
  const accounts = new AccountManager({ home, env: {}, fetchImpl: fake.fetchImpl, logger: silentLogger, redactor, tokenMaxAgeMs: 1 });
  await accounts.upsertLogin({
    token: {
      accessToken: "access-1",
      refreshToken: "refresh-1",
      expiresIn: 3600,
      refreshExpiresIn: 7200,
      domain: "www.workbuddy.cn",
    },
    account: { uid: "user-1", nickname: "工作号" },
    regionId: "cn",
    activate: true,
  });
  const fresh = await accounts.freshAccess("user-1", { force: true });
  assert.equal(fresh.accessToken, "access-2");
  assert.equal(fresh.region.id, "cn");
  const stored = JSON.parse(fs.readFileSync(filesFor(home).accounts, "utf8"));
  assert.equal(stored.accounts[0].accessToken, "access-2");
  assert.equal(stored.accounts[0].refreshToken, "refresh-2");
  assert.match(redactor.redact("token=access-2"), /\[REDACTED\]/);
  const refreshCall = fake.calls.find((call) => call.path === "/v2/plugin/auth/token/refresh");
  assert.equal(refreshCall.headers["X-Refresh-Token"], "refresh-1");
  assert.equal(refreshCall.headers["X-Auth-Refresh-Source"], "ide-main");
});

test("a refresh failure marks the account as needing a new login", async (t) => {
  const home = tempHome();
  t.after(() => cleanup(home));
  const fake = fakeFetch({
    "POST /v2/plugin/auth/token/refresh": () => ({
      status: 401,
      body: { code: 401, msg: "refresh token invalid" },
    }),
  });
  const accounts = new AccountManager({ home, env: {}, fetchImpl: fake.fetchImpl, logger: silentLogger });
  await accounts.upsertLogin({
    token: { accessToken: "access-1", refreshToken: "refresh-1", expiresIn: 3600, domain: "www.workbuddy.cn" },
    account: { uid: "user-2", nickname: "失效账号" },
    regionId: "cn",
  });
  await assert.rejects(
    () => accounts.freshAccess("user-2", { force: true }),
    (error) => error.code === "ACCOUNT_LOGIN_REQUIRED",
  );
  const list = await accounts.listPublic();
  assert.equal(list[0].needs_login, true);
  assert.equal(list[0].active, true);
  await assert.rejects(() => accounts.freshAccess("user-2"), (error) => error.code === "ACCOUNT_LOGIN_REQUIRED");
});

test("accounts can be switched, resolved by label, and removed", async (t) => {
  const home = tempHome();
  t.after(() => cleanup(home));
  const accounts = new AccountManager({ home, env: {}, fetchImpl: async () => { throw new Error("no network"); }, logger: silentLogger });
  await accounts.upsertLogin({
    token: { accessToken: "a1", refreshToken: "r1", expiresIn: 3600 },
    account: { uid: "u1", nickname: "一号" },
    regionId: "cn",
    label: "工作号",
    activate: true,
  });
  await accounts.upsertLogin({
    token: { accessToken: "a2", refreshToken: "r2", expiresIn: 3600 },
    account: { uid: "u2", nickname: "二号" },
    regionId: "intl",
    label: "海外号",
    activate: false,
  });
  let list = await accounts.listPublic();
  assert.equal(list.length, 2);
  assert.equal(list.find((account) => account.id === "u1").active, true);
  assert.equal(list.find((account) => account.id === "u2").active, false);

  const resolved = await accounts.resolve("工作号");
  assert.equal(resolved.id, "u1");
  const activated = await accounts.setActive("海外号");
  assert.equal(activated.id, "u2");
  assert.equal(await accounts.activeId(), "u2");

  const removed = await accounts.remove("u1");
  assert.equal(removed.removed.id, "u1");
  assert.equal(removed.active, "u2");
  list = await accounts.listPublic();
  assert.deepEqual(list.map((account) => account.id), ["u2"]);
});
