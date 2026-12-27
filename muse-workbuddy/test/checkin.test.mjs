import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { AccountManager } from "../src/workbuddy/accounts.mjs";
import { WorkBuddyClient } from "../src/workbuddy/client.mjs";
import { CheckinManager } from "../src/workbuddy/checkin.mjs";
import { filesFor } from "../src/config.mjs";
import { createRedactor } from "../src/util/redact.mjs";
import { cleanup, fakeFetch, makeConfig, silentLogger, tempHome } from "./helpers.mjs";

const DAY_MS = 24 * 3600 * 1000;

function creditBody() {
  return {
    code: 0,
    data: {
      Response: {
        Data: {
          Accounts: [
            {
              PackageName: "每日签到包",
              CapacityUnit: "credits",
              CapacitySize: 100,
              CapacityRemain: 80,
              CycleCapacitySize: 100,
              CycleCapacityRemain: 100,
              CycleCapacityRemainPrecise: "100",
              CycleCapacityUsed: 20,
              Status: 1,
              ExpiredTime: "2099-01-01 00:00:00",
              AccountAttributes: [{ Key: "grantSource", Value: "daily_checkin" }],
            },
            {
              PackageName: "套餐包",
              CapacityUnit: "credits",
              CapacitySize: 1000,
              CapacityRemain: 500,
              CycleCapacitySize: 1000,
              CycleCapacityRemain: 500,
              CycleCapacityUsed: 500,
              Status: 1,
              AccountAttributes: [{ Key: "grantSource", Value: "plan" }],
            },
          ],
        },
      },
    },
  };
}

async function makeFixture({ home, checked = false } = {}) {
  const workspace = path.join(home, "workspace");
  fs.mkdirSync(workspace, { recursive: true });
  const config = makeConfig({ home, workspace });
  const state = { checked };
  const fake = fakeFetch({
    "POST /v2/billing/meter/get-user-resource": creditBody,
    "POST /v2/billing/meter/checkin-status": () => ({
      code: 0,
      data: {
        active: true,
        today_checked_in: state.checked,
        streak_days: 3,
        daily_credit: 100,
        today_credit: 0,
        week_checkin_days: 2,
        week_progress: [true, true, false, false, false, false, false],
      },
    }),
    "POST /v2/billing/meter/daily-checkin": () => {
      state.checked = true;
      return { code: 0, data: { credit: 100, streak_days: 4, is_streak_day: true } };
    },
  });
  const accounts = new AccountManager({
    home,
    env: {},
    fetchImpl: fake.fetchImpl,
    logger: silentLogger,
    redactor: createRedactor(),
    tokenMaxAgeMs: 3600_000,
  });
  await accounts.upsertLogin({
    token: { accessToken: "access-1", refreshToken: "refresh-1", expiresIn: 3600, domain: "www.workbuddy.cn" },
    account: { uid: "u1", nickname: "签到号" },
    regionId: "cn",
    label: "工作号",
    activate: true,
  });
  const client = new WorkBuddyClient({ accounts, fetchImpl: fake.fetchImpl, logger: silentLogger });
  const checkin = new CheckinManager({ home, accounts, client, config, logger: silentLogger });
  return { config, fake, accounts, client, checkin, state };
}

test("check-in claims, verifies status, records credits, and writes a ledger", async (t) => {
  const home = tempHome();
  t.after(() => cleanup(home));
  const fixture = await makeFixture({ home });
  const summary = await fixture.checkin.run({ refs: ["u1"], reason: "manual", includeCredits: true });
  assert.equal(summary.counts.checked, 1);
  const result = summary.results[0];
  assert.equal(result.status, "checked");
  assert.equal(result.confirmed, true);
  assert.ok(result.confirmed_by.includes("checkin-response"));
  assert.ok(result.confirmed_by.includes("status-after"));
  assert.equal(result.credit, 100);
  assert.equal(result.streak_days, 4);
  assert.equal(result.credits.total, 600);
  assert.equal(result.credits.daily, 100);
  const ledger = JSON.parse(fs.readFileSync(filesFor(home).checkinLedger, "utf8"));
  const day = Object.keys(ledger.days)[0];
  assert.equal(ledger.days[day].accounts.u1.status, "checked");
  assert.equal(ledger.days[day].accounts.u1.confirmed, true);
  assert.equal(ledger.days[day].runs.length, 1);

  const second = await fixture.checkin.run({ all: true, reason: "manual", skipConfirmed: true });
  assert.equal(second.counts.skipped, 1);
  assert.equal(second.results[0].status, "skipped");
  assert.equal(second.results[0].confirmed, true);
});

test("an already-claimed response confirms without a second claim", async (t) => {
  const home = tempHome();
  t.after(() => cleanup(home));
  const fake = fakeFetch({
    "POST /v2/billing/meter/checkin-status": () => ({
      code: 0,
      data: { active: true, today_checked_in: false, streak_days: 5, daily_credit: 50 },
    }),
    "POST /v2/billing/meter/daily-checkin": () => ({
      status: 400,
      body: { code: 10001, msg: "今天已签到，请明天再来" },
    }),
    "POST /v2/billing/meter/get-user-resource": creditBody,
  });
  const config = makeConfig({ home, workspace: path.join(home, "workspace") });
  fs.mkdirSync(path.join(home, "workspace"), { recursive: true });
  const accounts = new AccountManager({ home, env: {}, fetchImpl: fake.fetchImpl, logger: silentLogger, tokenMaxAgeMs: 3600_000 });
  await accounts.upsertLogin({
    token: { accessToken: "access-1", refreshToken: "refresh-1", expiresIn: 3600, domain: "www.workbuddy.cn" },
    account: { uid: "u2", nickname: "已签号" },
    regionId: "cn",
  });
  const client = new WorkBuddyClient({ accounts, fetchImpl: fake.fetchImpl, logger: silentLogger });
  const checkin = new CheckinManager({ home, accounts, client, config, logger: silentLogger });
  const summary = await checkin.run({ refs: ["u2"], includeCredits: false });
  assert.equal(summary.results[0].status, "already");
  assert.equal(summary.results[0].confirmed, true);
  assert.equal(summary.results[0].claim.already, true);
  assert.equal(fake.calls.filter((call) => call.path.endsWith("/daily-checkin")).length, 1);
});

test("international accounts are reported as unsupported without touching the check-in API", async (t) => {
  const home = tempHome();
  t.after(() => cleanup(home));
  const config = makeConfig({ home, workspace: path.join(home, "workspace") });
  fs.mkdirSync(path.join(home, "workspace"), { recursive: true });
  const fake = fakeFetch({});
  const accounts = new AccountManager({ home, env: {}, fetchImpl: fake.fetchImpl, logger: silentLogger, tokenMaxAgeMs: 3600_000 });
  await accounts.upsertLogin({
    token: { accessToken: "access-intl", refreshToken: "refresh-intl", expiresIn: 3600, domain: "www.workbuddy.ai" },
    account: { uid: "u3", nickname: "海外号" },
    regionId: "intl",
  });
  const client = new WorkBuddyClient({ accounts, fetchImpl: fake.fetchImpl, logger: silentLogger });
  const checkin = new CheckinManager({ home, accounts, client, config, logger: silentLogger });
  const summary = await checkin.run({ refs: ["u3"], includeCredits: false });
  assert.equal(summary.results[0].status, "unsupported");
  assert.equal(fake.calls.length, 0);
});
