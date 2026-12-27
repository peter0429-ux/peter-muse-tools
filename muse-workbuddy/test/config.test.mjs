import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import {
  ConfigError,
  createStarterConfig,
  ensureConfig,
  ensureToken,
  filesFor,
  generateToken,
  normalizeConfig,
  parseClock,
  readToken,
  resolveHome,
  writeToken,
} from "../src/config.mjs";
import { cleanup, tempHome } from "./helpers.mjs";

test("default config has the expected automation and subagent defaults", () => {
  const home = tempHome();
  try {
    const config = normalizeConfig(createStarterConfig({ bridgeHome: home }), {
      bridgeHome: home,
      osHome: home,
    });
    assert.equal(config.server.port, 8789);
    assert.equal(config.checkin.auto, true);
    assert.equal(config.checkin.time, "09:05");
    assert.equal(config.checkin.retryTime, "20:05");
    assert.equal(config.subagent.mode, "api");
    assert.equal(config.subagent.model, "auto");
    assert.deepEqual(config.subagent.tools, ["files"]);
    assert.equal(config.subagent.cli.skipPermissions, true);
    assert.equal(config.workspace.snapshot, true);
    assert.deepEqual(config.workspace.allowedRoots, [path.join(home, "workspace")]);
  } finally {
    cleanup(home);
  }
});

test("config validation rejects unknown fields and unsafe values", () => {
  const home = tempHome();
  try {
    const good = createStarterConfig({ bridgeHome: home });
    assert.throws(
      () => normalizeConfig({ ...good, unknown: true }, { bridgeHome: home, osHome: home }),
      ConfigError,
    );
    assert.throws(
      () => normalizeConfig({ ...good, checkin: { ...good.checkin, time: "25:00" } }, { bridgeHome: home, osHome: home }),
      ConfigError,
    );
    assert.throws(
      () => normalizeConfig({ ...good, checkin: { ...good.checkin, concurrency: 0 } }, { bridgeHome: home, osHome: home }),
      ConfigError,
    );
    assert.throws(
      () => normalizeConfig({ ...good, subagent: { ...good.subagent, mode: "bogus" } }, { bridgeHome: home, osHome: home }),
      ConfigError,
    );
    assert.throws(
      () => normalizeConfig({ ...good, subagent: { ...good.subagent, tools: ["files", "exec"] } }, { bridgeHome: home, osHome: home }),
      ConfigError,
    );
    assert.equal(parseClock("9:05", "test"), "09:05");
  } finally {
    cleanup(home);
  }
});

test("environment variables override check-in and subagent settings", () => {
  const home = tempHome();
  try {
    const config = normalizeConfig(createStarterConfig({ bridgeHome: home }), {
      bridgeHome: home,
      osHome: home,
      env: {
        MUSE_WORKBUDDY_AUTO_CHECKIN: "0",
        MUSE_WORKBUDDY_CHECKIN_TIME: "08:30",
        MUSE_WORKBUDDY_SUBAGENT_MODE: "cli",
        MUSE_WORKBUDDY_MODEL: "deepseek-v4.1-flash",
      },
    });
    assert.equal(config.checkin.auto, false);
    assert.equal(config.checkin.time, "08:30");
    assert.equal(config.subagent.mode, "cli");
    assert.equal(config.subagent.model, "deepseek-v4.1-flash");
  } finally {
    cleanup(home);
  }
});

test("tokens are generated, stored with restrictive mode, and environment overrides win", () => {
  const home = tempHome();
  try {
    const info = ensureToken({ home, env: {} });
    assert.equal(info.created, true);
    assert.ok(info.token.length >= 16);
    assert.equal(fs.statSync(filesFor(home).token).mode & 0o077, 0);
    assert.equal(readToken({ home, env: {} }).token, info.token);
    const overridden = readToken({ home, env: { MUSE_WORKBUDDY_TOKEN: "env-token-123456789" } });
    assert.equal(overridden.source, "env");
    assert.equal(overridden.token, "env-token-123456789");
    const token = generateToken();
    writeToken(home, token);
    assert.equal(readToken({ home, env: {} }).token, token);
  } finally {
    cleanup(home);
  }
});

test("ensureConfig creates once and then reuses the existing file", async () => {
  const home = tempHome();
  try {
    const first = await ensureConfig(home, { env: {}, osHome: home });
    assert.equal(first.created, true);
    assert.ok(fs.existsSync(filesFor(home).config));
    fs.writeFileSync(filesFor(home).config, JSON.stringify({ ...first.config, version: 1, checkin: { auto: false, time: "10:00", retryTime: null, concurrency: 1 } }));
    const second = await ensureConfig(home, { env: {}, osHome: home });
    assert.equal(second.created, false);
    assert.equal(second.config.checkin.auto, false);
    assert.equal(second.config.checkin.time, "10:00");
  } finally {
    cleanup(home);
  }
});

test("resolveHome honors MUSE_WORKBUDDY_HOME", () => {
  assert.equal(resolveHome({ MUSE_WORKBUDDY_HOME: "/x/y" }), "/x/y");
  assert.match(resolveHome({}), /\.muse-workbuddy$/);
});
