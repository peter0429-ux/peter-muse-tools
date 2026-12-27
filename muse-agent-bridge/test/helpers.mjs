import http from "node:http";
import path from "node:path";
import os from "node:os";
import { promises as fs } from "node:fs";
import { fileURLToPath } from "node:url";
import { normalizeConfig } from "../src/config.mjs";
import { createLogger } from "../src/util/logger.mjs";

export const projectRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
export const tmpBase = path.join(projectRoot, ".tmp-tests");

export const silentLogger = createLogger({ level: "silent" });

export async function makeTempDir(prefix = "case-") {
  await fs.mkdir(tmpBase, { recursive: true });
  return await fs.mkdtemp(path.join(tmpBase, prefix));
}

export async function cleanup(dir) {
  await fs.rm(dir, { recursive: true, force: true });
}

export async function startJsonServer(handler) {
  const requests = [];
  const server = http.createServer(async (req, res) => {
    const chunks = [];
    for await (const chunk of req) chunks.push(chunk);
    const raw = Buffer.concat(chunks).toString("utf8");
    let body = null;
    try {
      body = raw ? JSON.parse(raw) : null;
    } catch {
      body = raw;
    }
    const entry = { method: req.method, url: req.url, headers: req.headers, body };
    requests.push(entry);
    try {
      await handler(entry, res, requests.length);
    } catch (error) {
      if (!res.headersSent) {
        res.writeHead(500, { "Content-Type": "application/json" });
        res.end(JSON.stringify({ error: { message: error.message } }));
      } else {
        res.end();
      }
    }
  });
  await new Promise((resolve, reject) => {
    server.once("error", reject);
    server.listen(0, "127.0.0.1", resolve);
  });
  const address = server.address();
  return {
    server,
    url: `http://127.0.0.1:${address.port}`,
    requests,
    async close() {
      await new Promise((resolve) => server.close(() => resolve()));
    },
  };
}

export function allowCors(res) {
  res.setHeader("Access-Control-Allow-Origin", "*");
}

export function respondJson(res, status, value) {
  res.writeHead(status, { "Content-Type": "application/json" });
  res.end(JSON.stringify(value));
}

export async function waitFor(predicate, { timeoutMs = 5000, intervalMs = 10 } = {}) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    const value = await predicate();
    if (value) return value;
    await new Promise((resolve) => setTimeout(resolve, intervalMs));
  }
  throw new Error("Timed out waiting for condition.");
}

export function makeConfig({ bridgeHome, workspace, providers = [], limits = {}, defaultProvider = null } = {}) {
  return normalizeConfig(
    {
      version: 1,
      server: { host: "127.0.0.1", port: 8787, token: { secret: "http" } },
      limits,
      workspace: { allowedRoots: [workspace], snapshot: true },
      providers,
      defaultProvider,
    },
    { bridgeHome, osHome: os.homedir() },
  );
}

export function fakeProviderRuntime({
  id = "fake",
  label = "Fake",
  kind = "openai",
  model = "fake-1",
  tools = [],
  supportsShell = false,
  run,
} = {}) {
  const summary = {
    id,
    label,
    kind,
    mode: kind === "cli" ? "cli_agent" : "api_agent",
    model,
    ready: true,
    setup_issue: null,
    tools,
    supports_shell: supportsShell,
    api_key_configured: false,
  };
  return {
    id,
    label,
    kind,
    model,
    ready: true,
    setupIssue: null,
    maxSteps: undefined,
    summary,
    run:
      run ??
      (async () => ({ text: "done", usage: { inputTokens: 1, outputTokens: 1, totalTokens: 2 }, steps: 1 })),
  };
}

export function fakeRegistry(providers = [], { secret = "http", token = "test-token-12345", secrets = {} } = {}) {
  const map = new Map(providers.map((provider) => [provider.id, provider]));
  const list = () => providers.map((provider) => provider.summary);
  return {
    providers: map,
    list,
    select(providerId) {
      const id = providerId ?? providers[0]?.id;
      const provider = map.get(id);
      if (!provider) throw new Error(`Unknown provider "${id}".`);
      return provider;
    },
    redact: (input) => input,
    resolveToken: () => token,
    secrets,
  };
}

export async function createTaskManagerEnvironment({
  providers,
  limits = {},
  registry,
  workspaceFiles,
  setup,
} = {}) {
  const root = await makeTempDir("bridge-");
  const bridgeHome = path.join(root, "bridge");
  const workspace = path.join(root, "workspace");
  await fs.mkdir(bridgeHome, { recursive: true });
  await fs.mkdir(workspace, { recursive: true });
  if (workspaceFiles) {
    for (const [relative, content] of Object.entries(workspaceFiles)) {
      const file = path.join(workspace, relative);
      await fs.mkdir(path.dirname(file), { recursive: true });
      await fs.writeFile(file, content);
    }
  }
  if (setup) await setup({ root, bridgeHome, workspace });
  const config = makeConfig({
    bridgeHome,
    workspace,
    providers: providers ?? [],
    limits,
  });
  return { root, bridgeHome, workspace, config, registry };
}

export { os };
