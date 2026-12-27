import test from "node:test";
import assert from "node:assert/strict";
import path from "node:path";
import { promises as fs } from "node:fs";
import {
  ConfigError,
  createStarterConfig,
  initializeBridge,
  loadConfig,
  normalizeConfig,
  normalizeProvider,
} from "../src/config.mjs";
import {
  makeRedactor,
  readSecrets,
  SecretError,
  SecretResolver,
  writeSecrets,
} from "../src/secrets.mjs";
import { cleanup, makeConfig, makeTempDir } from "./helpers.mjs";

test("normalizes defaults and expands paths", async (t) => {
  const root = await makeTempDir("config-");
  t.after(() => cleanup(root));
  const bridgeHome = path.join(root, "bridge");
  const workspace = path.join(root, "workspace");
  await fs.mkdir(workspace, { recursive: true });
  const config = normalizeConfig(
    {
      version: 1,
      workspace: { allowedRoots: [workspace] },
      providers: [],
    },
    { bridgeHome, osHome: root },
  );
  assert.equal(config.server.host, "127.0.0.1");
  assert.equal(config.server.port, 8787);
  assert.equal(config.workspace.allowedRoots[0], workspace);
  assert.equal(config.limits.maxConcurrentTasks, 3);
  assert.equal(config.limits.maxSteps, 24);
  assert.equal(config.workspace.snapshot, true);
});

test("rejects unknown config and provider fields", async (t) => {
  const root = await makeTempDir("config-invalid-");
  t.after(() => cleanup(root));
  const bridgeHome = path.join(root, "bridge");
  assert.throws(
    () =>
      normalizeConfig(
        { version: 1, server: { port: 70000 }, workspace: { allowedRoots: ["/tmp"] } },
        { bridgeHome, osHome: root },
      ),
    ConfigError,
  );
  assert.throws(
    () => normalizeProvider({ id: "x", kind: "openai", model: "m", unknown: true }),
    ConfigError,
  );
  assert.throws(
    () => normalizeProvider({ id: "Bad ID", kind: "openai", model: "m" }),
    ConfigError,
  );
  assert.throws(
    () => normalizeProvider({ id: "x", kind: "openai", model: "m", tools: ["network"] }),
    ConfigError,
  );
  assert.throws(
    () =>
      normalizeConfig(
        {
          version: 1,
          workspace: { allowedRoots: ["/tmp"] },
          providers: [
            { id: "a", kind: "openai", model: "m" },
            { id: "a", kind: "openai", model: "m" },
          ],
        },
        { bridgeHome, osHome: root },
      ),
    ConfigError,
  );
});

test("provider kind aliases and API key references normalize", () => {
  const provider = normalizeProvider({
    id: "p",
    kind: "openai-compatible",
    model: "m",
    apiKey: { env: "MY_API_KEY" },
    tools: ["files", "shell"],
    maxTokensParam: "max_completion_tokens",
  });
  assert.equal(provider.kind, "openai");
  assert.deepEqual(provider.tools, ["files", "shell"]);
  assert.equal(provider.maxTokensParam, "max_completion_tokens");
  assert.deepEqual(provider.apiKey, { env: "MY_API_KEY" });

  const cli = normalizeProvider({
    id: "cli",
    kind: "cli",
    command: "claude",
    args: ["-p"],
    resultFormat: "claude-json",
    apiKey: { secret: "anthropic" },
    env: { ANTHROPIC_API_KEY: "${apiKey}" },
  });
  assert.equal(cli.kind, "cli");
  assert.equal(cli.promptMode, "stdin");
  assert.equal(cli.timeoutSeconds, 900);
});

test("secret references and templates resolve without leaking values", async () => {
  const resolver = new SecretResolver({
    env: { ENV_KEY: "env-value", CUSTOM: "custom-value" },
    secrets: { stored: "secret-value", missing: "" },
  });
  assert.equal(resolver.resolveRef({ env: "ENV_KEY" }), "env-value");
  assert.equal(resolver.resolveRef({ secret: "stored" }), "secret-value");
  assert.equal(resolver.resolveRef("literal"), "literal");
  assert.equal(resolver.resolveTemplate("Bearer ${apiKey}", { apiKey: "abc" }), "Bearer abc");
  assert.equal(resolver.resolveTemplate("${secret:stored}-${env:CUSTOM}"), "secret-value-custom-value");
  assert.equal(resolver.resolveTemplate("leave ${other}"), "leave ${other}");
  assert.throws(() => resolver.resolveRef({ env: "NOPE" }), SecretError);
  assert.throws(() => resolver.resolveRef({ secret: "missing" }), SecretError);
  assert.throws(() => resolver.resolveTemplate("${secret:nope}"), SecretError);
  const envResolver = new SecretResolver({
    env: { MUSE_AGENTS_TOKEN: "  override-token  " },
    secrets: { http: "configured-token" },
  });
  assert.equal(envResolver.resolveServerToken({ secret: "http" }), "override-token");

  const redact = makeRedactor(["secret-value"]);
  assert.equal(redact("a secret-value and abcd stay x"), "a [REDACTED] and abcd stay x");
});

test("initialization writes private files and preserves secrets across force", async (t) => {
  const root = await makeTempDir("init-");
  t.after(() => cleanup(root));
  const home = path.join(root, "home");
  const workspace = path.join(root, "workspace");
  await fs.mkdir(workspace, { recursive: true });
  const { paths } = await initializeBridge(home, { allowedRoots: [workspace] });
  const config = await loadConfig(home);
  assert.equal(config.workspace.allowedRoots[0], workspace);
  const secrets = await readSecrets(home);
  assert.ok(secrets.http.length > 20);
  if (process.platform !== "win32") {
    assert.equal((await fs.stat(paths.config)).mode & 0o077, 0);
    assert.equal((await fs.stat(paths.secrets)).mode & 0o077, 0);
  }

  const raw = JSON.parse(await fs.readFile(paths.config, "utf8"));
  raw.providers = [
    { id: "x", kind: "openai", model: "m", apiKey: { secret: "key" } },
  ];
  await fs.writeFile(paths.config, JSON.stringify(raw, null, 2));
  await writeSecrets(home, { ...secrets, key: "super-secret" });

  await initializeBridge(home, { allowedRoots: [workspace], force: true });
  const recreated = JSON.parse(await fs.readFile(paths.config, "utf8"));
  assert.deepEqual(recreated.providers, []);
  const keptSecrets = await readSecrets(home);
  assert.equal(keptSecrets.key, "super-secret");
  assert.equal(keptSecrets.http, secrets.http);
});

test("starter config uses a secret reference for the HTTP token", () => {
  const starter = createStarterConfig({ bridgeHome: "/tmp/bridge", osHome: "/home/u", allowedRoots: ["/workspace"] });
  assert.deepEqual(starter.server.token, { secret: "http" });
  assert.deepEqual(starter.workspace.allowedRoots, ["/workspace"]);
  const config = makeConfig({
    bridgeHome: "/tmp/bridge",
    workspace: "/workspace",
  });
  assert.equal(config.providers.length, 0);
  assert.ok(config.limits.maxResultChars > 0);
});
