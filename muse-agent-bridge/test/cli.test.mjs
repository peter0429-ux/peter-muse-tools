import test from "node:test";
import assert from "node:assert/strict";
import path from "node:path";
import { promises as fs } from "node:fs";
import { main } from "../src/cli.mjs";
import { loadConfig } from "../src/config.mjs";
import { readSecrets } from "../src/secrets.mjs";
import { cleanup, makeTempDir } from "./helpers.mjs";

async function capture(fn) {
  const out = [];
  const err = [];
  const originalLog = console.log;
  const originalError = console.error;
  console.log = (...args) => out.push(args.join(" "));
  console.error = (...args) => err.push(args.join(" "));
  try {
    const code = await fn();
    return { code, out: out.join("\n"), err: err.join("\n") };
  } finally {
    console.log = originalLog;
    console.error = originalError;
  }
}

test("CLI init, providers, token and list commands work end-to-end", async (t) => {
  const root = await makeTempDir("cli-main-");
  const home = path.join(root, "home");
  const workspace = path.join(root, "workspace");
  await fs.mkdir(workspace, { recursive: true });
  const previousHome = process.env.MUSE_AGENTS_HOME;
  process.env.MUSE_AGENTS_HOME = home;
  t.after(async () => {
    if (previousHome === undefined) delete process.env.MUSE_AGENTS_HOME;
    else process.env.MUSE_AGENTS_HOME = previousHome;
    await cleanup(root);
  });

  const init = await capture(() => main(["init", "--allowed-root", workspace]));
  assert.equal(init.code, 0, init.err);
  assert.match(init.out, /Initialized Muse Agent Bridge/);
  const config = await loadConfig(home);
  assert.equal(config.workspace.allowedRoots[0], workspace);

  const added = await capture(() =>
    main([
      "providers",
      "add",
      "openai",
      "--kind",
      "openai",
      "--model",
      "test-model",
      "--api-key-env",
      "MUSE_AGENTS_TEST_MISSING_KEY",
    ]),
  );
  assert.equal(added.code, 0, added.err);
  assert.match(added.out, /Added provider "openai"/);

  const listed = await capture(() => main(["providers", "list", "--json"]));
  assert.equal(listed.code, 0, listed.err);
  const providers = JSON.parse(listed.out);
  assert.equal(providers.length, 1);
  assert.equal(providers[0].id, "openai");
  assert.equal(providers[0].ready, false);
  assert.match(providers[0].setup_issue, /MUSE_AGENTS_TEST_MISSING_KEY/);

  const token = await capture(() => main(["token", "show"]));
  assert.equal(token.code, 0, token.err);
  const secrets = await readSecrets(home);
  assert.equal(token.out.trim(), secrets.http);
  assert.ok(token.out.trim().length > 20);

  const removal = await capture(() => main(["providers", "remove", "openai"]));
  assert.equal(removal.code, 0, removal.err);
  assert.match(removal.out, /Removed provider "openai"/);
  const finalConfig = await loadConfig(home);
  assert.equal(finalConfig.providers.length, 0);
});
