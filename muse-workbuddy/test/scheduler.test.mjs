import test from "node:test";
import assert from "node:assert/strict";
import { CheckinScheduler } from "../src/workbuddy/scheduler.mjs";
import { silentLogger } from "./helpers.mjs";

function makeScheduler({ now, runs = [], pending = true, config = {} } = {}) {
  const state = {
    now,
    runs: runs.map((reason) => ({ reason })),
    pending,
    calls: [],
  };
  const checkin = {
    async getDay(day) {
      return { day, accounts: {}, runs: state.runs.map((entry) => ({ ...entry })) };
    },
    async hasPending() {
      return state.pending ? [{ id: "u1" }] : [];
    },
    async run(options) {
      state.calls.push(options.reason);
      state.runs.push({ reason: options.reason });
      state.pending = false;
      return { day: "x", reason: options.reason, counts: { checked: 1 }, results: [] };
    },
  };
  const timers = [];
  const scheduler = new CheckinScheduler({
    checkin,
    config: {
      auto: true,
      time: "09:05",
      retryTime: "20:05",
      concurrency: 1,
      ...config,
    },
    logger: silentLogger,
    now: () => state.now,
    setTimer: (fn, ms) => {
      const timer = { fn, ms };
      timers.push(timer);
      return timer;
    },
    clearTimer: () => {},
  });
  return { scheduler, state, timers };
}

test("scheduler does not run before the primary time and schedules the next window", async () => {
  const now = Date.parse("2026-12-26T08:00:00+08:00");
  const { scheduler, state, timers } = makeScheduler({ now });
  await scheduler.start();
  assert.equal(state.calls.length, 0);
  assert.equal(timers.length, 1);
  assert.ok(timers[0].ms > 0);
  scheduler.stop();
});

test("scheduler catches up after the primary time when no run happened today", async () => {
  const now = Date.parse("2026-12-26T10:00:00+08:00");
  const { scheduler, state, timers } = makeScheduler({ now });
  await scheduler.start();
  assert.deepEqual(state.calls, ["startup"]);
  assert.equal(timers.length, 1);
  const next = await scheduler.nextRunAt();
  assert.equal(new Date(next.at).toISOString(), new Date(Date.parse("2026-12-26T20:05:00+08:00")).toISOString());
  scheduler.stop();
});

test("scheduler waits for the retry window after one failed attempt", async () => {
  const now = Date.parse("2026-12-26T10:00:00+08:00");
  const { scheduler, state } = makeScheduler({ now, runs: ["manual"] });
  await scheduler.start();
  assert.equal(state.calls.length, 0);
  scheduler.stop();
});

test("scheduler retries during the retry tick but stops after two attempts", async () => {
  const now = Date.parse("2026-12-26T20:05:00+08:00");
  const { scheduler, state } = makeScheduler({ now, runs: ["primary"] });
  await scheduler.tick();
  assert.deepEqual(state.calls, ["scheduled"]);
  state.pending = true;
  state.now = Date.parse("2026-12-26T20:10:00+08:00");
  // Two attempts already happened today; tick must not run again.
  const before = state.calls.length;
  await scheduler.tick();
  assert.equal(state.calls.length, before);
  scheduler.stop();
});
