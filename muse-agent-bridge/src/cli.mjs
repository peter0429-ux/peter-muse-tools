import { promises as fs } from "node:fs";
import os from "node:os";
import path from "node:path";
import { parseArgs } from "node:util";
import {
  configPermissions,
  expandUserPath,
  initializeBridge,
  loadConfig,
  normalizeProvider,
  readRawConfig,
  resolveBridgeHome,
  saveRawConfig,
} from "./config.mjs";
import { readSecrets, SecretResolver, writeSecrets } from "./secrets.mjs";
import { createProviderRegistry } from "./providers/index.mjs";
import { TaskManager } from "./agent/task-manager.mjs";
import { TaskStore, isTerminalStatus } from "./agent/task-store.mjs";
import { resolveTaskWorkspace } from "./agent/workspaces.mjs";
import { createMcpTools } from "./mcp/tools.mjs";
import { createMcpProtocol } from "./mcp/protocol.mjs";
import { runStdioServer } from "./mcp/stdio.mjs";
import { startHttpServer } from "./mcp/http-server.mjs";
import { acquireBridgeLock } from "./runtime/lock.mjs";
import { runProcess } from "./runtime/process.mjs";
import { createLogger } from "./util/logger.mjs";
import { randomToken } from "./util/id.mjs";
import { formatDuration } from "./util/fs.mjs";
import { VERSION } from "./version.mjs";

const LOG_LEVELS = ["debug", "info", "warn", "error", "silent"];
const TASK_STATUSES = ["queued", "running", "succeeded", "failed", "cancelled"];

class CliError extends Error {
  constructor(message, exitCode = 1) {
    super(message);
    this.name = "CliError";
    this.exitCode = exitCode;
  }
}

function parseArgsSafe(args, options, { allowPositionals = true } = {}) {
  try {
    return parseArgs({ args, options, allowPositionals, strict: true });
  } catch (error) {
    throw new CliError(error.message, 2);
  }
}

function printTable(headers, rows) {
  const widths = headers.map((header, index) =>
    Math.max(String(header).length, ...rows.map((row) => String(row[index] ?? "").length)),
  );
  const render = (cells) =>
    cells
      .map((cell, index) => String(cell ?? "").padEnd(widths[index]))
      .join("  ")
      .trimEnd();
  console.log(render(headers));
  console.log(widths.map((width) => "-".repeat(width)).join("  "));
  for (const row of rows) console.log(render(row));
}

function isLoopbackHost(host) {
  return host === "127.0.0.1" || host === "localhost" || host === "::1" || host === "[::1]";
}

function resolveLogLevel(value) {
  const level = value ?? process.env.MUSE_AGENTS_LOG_LEVEL ?? "info";
  if (!LOG_LEVELS.includes(level)) {
    throw new CliError(`log level must be one of: ${LOG_LEVELS.join(", ")}`, 2);
  }
  return level;
}

function parsePortFlag(value) {
  const port = Number(value);
  if (!Number.isInteger(port) || port < 0 || port > 65535) {
    throw new CliError("port must be an integer between 0 and 65535.", 2);
  }
  return port;
}

function ensureIntegerFlag(value, name, { min, max } = {}) {
  if (value === undefined) return undefined;
  const number = Number(value);
  if (!Number.isInteger(number)) throw new CliError(`${name} must be an integer.`, 2);
  if (min !== undefined && number < min) throw new CliError(`${name} must be >= ${min}.`, 2);
  if (max !== undefined && number > max) throw new CliError(`${name} must be <= ${max}.`, 2);
  return number;
}

async function readAllStdin() {
  process.stdin.setEncoding("utf8");
  let text = "";
  for await (const chunk of process.stdin) text += chunk;
  return text;
}

function finishSecretValue(value, label = "Secret") {
  const cleaned = String(value ?? "").replace(/\r?\n$/, "").trim();
  if (!cleaned) throw new CliError(`${label} must not be empty.`);
  if (cleaned.length > 64 * 1024) throw new CliError(`${label} is too large.`);
  if (cleaned.includes("\n") || cleaned.includes("\r")) {
    throw new CliError(`${label} must be a single line.`);
  }
  return cleaned;
}

function readHiddenSecret(promptText) {
  return new Promise((resolve, reject) => {
    const stdin = process.stdin;
    let value = "";
    let finished = false;
    const finish = (error, result) => {
      if (finished) return;
      finished = true;
      stdin.off("data", onData);
      stdin.off("error", onError);
      try {
        stdin.setRawMode(false);
      } catch {
        // Ignore terminals that do not support raw mode.
      }
      stdin.pause();
      process.stderr.write("\n");
      if (error) reject(error);
      else resolve(result);
    };
    const onData = (chunk) => {
      for (const char of chunk.toString("utf8")) {
        if (char === "\u0003") return finish(new CliError("Cancelled.", 130));
        if (char === "\u0004") return finish(null, value);
        if (char === "\r" || char === "\n") return finish(null, value);
        if (char === "\u007f" || char === "\b") {
          value = value.slice(0, -1);
          continue;
        }
        if (char >= " ") value += char;
      }
    };
    const onError = (error) => finish(error);
    process.stderr.write(promptText);
    stdin.setEncoding("utf8");
    stdin.setRawMode(true);
    stdin.resume();
    stdin.on("data", onData);
    stdin.on("error", onError);
  });
}

async function readSecretValue() {
  if (!process.stdin.isTTY) {
    return finishSecretValue(await readAllStdin());
  }
  const value = await readHiddenSecret("Paste the secret (input is hidden), then press Enter: ");
  return finishSecretValue(value);
}

async function loadRuntime(home, { logger = null } = {}) {
  const config = await loadConfig(home);
  const secrets = await readSecrets(home);
  const registry = createProviderRegistry({
    config,
    env: process.env,
    secrets,
    bridgeHome: home,
    osHome: os.homedir(),
    logger,
  });
  return { config, secrets, registry };
}

function validateSecretName(name) {
  if (typeof name !== "string" || !/^[A-Za-z0-9_.-]+$/.test(name)) {
    throw new CliError("Secret names may contain only letters, digits, _, . and -.", 2);
  }
}

function validateTaskId(id) {
  if (typeof id !== "string" || !/^task_[a-f0-9]{16,64}$/.test(id)) {
    throw new CliError("Invalid task id.", 2);
  }
  return id;
}

function describeApiKeySource(ref) {
  if (ref === undefined) return null;
  if (typeof ref === "string") return "literal value from config (prefer env, secret or file)";
  if (ref.env !== undefined) return `environment variable ${ref.env}`;
  if (ref.secret !== undefined) return `secret "${ref.secret}"`;
  if (ref.file !== undefined) return `file ${ref.file}`;
  return "unknown source";
}

async function cmdInit(home, args) {
  const { values } = parseArgsSafe(
    args,
    {
      force: { type: "boolean" },
      "allowed-root": { type: "string", multiple: true },
    },
    { allowPositionals: false },
  );
  const { config, paths } = await initializeBridge(home, {
    allowedRoots: values["allowed-root"],
    force: Boolean(values.force),
  });
  console.log(`Initialized Muse Agent Bridge at ${paths.home}`);
  console.log(`Config: ${paths.config}`);
  console.log(`Allowed workspace roots: ${config.workspace.allowedRoots.join(", ")}`);
  console.log("Next steps:");
  console.log("  1. Add a provider, for example:");
  console.log(
    "     muse-agents providers add openai --kind openai --model gpt-5.2 --api-key-env OPENAI_API_KEY",
  );
  console.log("  2. Provide the API key (export the env var for the service, or use a local secret):");
  console.log("     printf '%s' \"$KEY\" | muse-agents secrets set openai");
  console.log("     muse-agents providers add deepseek --kind openai --model deepseek-chat --base-url https://api.deepseek.com/v1 --api-key-secret openai --set-default");
  console.log("  3. Check configuration: muse-agents doctor");
  console.log("  4. Start the server: muse-agents serve --http");
  console.log("  5. Show the bearer token for Muse: muse-agents token show");
  if (values.force) {
    console.log("Config was replaced (provider definitions in the old config were not copied). Existing secrets and task history were preserved.");
  }
  if (!values["allowed-root"]?.length) {
    console.log(
      "Note: the default allowed root is ~/workspace. Edit workspace.allowedRoots if your projects live elsewhere.",
    );
  }
}

async function cmdProviders(home, args) {
  const [subcommand, ...rest] = args;
  switch (subcommand) {
    case "list": {
      const { values } = parseArgsSafe(
        rest,
        { json: { type: "boolean" } },
        { allowPositionals: false },
      );
      const { registry } = await loadRuntime(home);
      const providers = registry.list();
      if (values.json) {
        console.log(JSON.stringify(providers, null, 2));
        return 0;
      }
      if (providers.length === 0) {
        console.log("No providers configured.");
        console.log(
          "Add one with: muse-agents providers add <id> --kind openai --model <model> --api-key-env <ENV>",
        );
        return 0;
      }
      printTable(
        ["ID", "KIND", "MODEL", "READY", "KEY", "TOOLS"],
        providers.map((provider) => [
          provider.id,
          provider.kind,
          provider.model ?? "-",
          provider.ready ? "yes" : "no",
          provider.api_key_configured ? "yes" : "no",
          provider.kind === "cli" ? "-" : provider.tools.join(",") || "-",
        ]),
      );
      for (const provider of providers.filter((item) => !item.ready)) {
        console.log(`\nNot ready: ${provider.id}: ${provider.setup_issue}`);
      }
      return 0;
    }
    case "add": {
      const { values, positionals } = parseArgsSafe(
        rest,
        {
          kind: { type: "string" },
          label: { type: "string" },
          model: { type: "string" },
          "base-url": { type: "string" },
          "api-key-env": { type: "string" },
          "api-key-secret": { type: "string" },
          "api-key-file": { type: "string" },
          tools: { type: "string" },
          "allow-shell": { type: "boolean" },
          "max-tokens": { type: "string" },
          "max-tokens-param": { type: "string" },
          temperature: { type: "string" },
          "max-steps": { type: "string" },
          "system-prompt": { type: "string" },
          "from-json": { type: "string" },
          "set-default": { type: "boolean" },
        },
        { allowPositionals: true },
      );
      if (positionals.length > 1) {
        throw new CliError("providers add accepts at most one provider id.", 2);
      }
      let candidate;
      if (values["from-json"] !== undefined) {
        const convenience = [
          "kind",
          "label",
          "model",
          "base-url",
          "api-key-env",
          "api-key-secret",
          "api-key-file",
          "tools",
          "allow-shell",
          "max-tokens",
          "max-tokens-param",
          "temperature",
          "max-steps",
          "system-prompt",
        ].filter((name) => values[name] !== undefined);
        if (convenience.length > 0) {
          throw new CliError(
            "--from-json cannot be combined with individual provider flags.",
            2,
          );
        }
        if (values["from-json"] === "-" && process.stdin.isTTY) {
          process.stderr.write("Paste the provider JSON object, then press Ctrl-D:\n");
        }
        const text =
          values["from-json"] === "-"
            ? await readAllStdin()
            : await fs.readFile(path.resolve(values["from-json"]), "utf8");
        let parsed;
        try {
          parsed = JSON.parse(text);
        } catch (error) {
          throw new CliError(`Provider JSON is invalid: ${error.message}`, 2);
        }
        if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
          throw new CliError("Provider JSON must be an object.", 2);
        }
        candidate = parsed;
        const positionalId = positionals[0];
        if (positionalId !== undefined) {
          if (candidate.id !== undefined && candidate.id !== positionalId) {
            throw new CliError("The id in provider JSON does not match the positional id.", 2);
          }
          candidate.id = positionalId;
        }
        if (candidate.id === undefined) {
          throw new CliError("Provider JSON must include an id, or provide it as a positional argument.", 2);
        }
      } else {
        if (positionals.length !== 1) {
          throw new CliError(
            "providers add requires a provider id when --from-json is not used.",
            2,
          );
        }
        const id = positionals[0];
        const kind = (values.kind ?? "openai").toLowerCase();
        if (kind === "cli" || kind === "command") {
          throw new CliError(
            "CLI providers are configured with JSON. Example: muse-agents providers add claude --from-json claude.json",
            2,
          );
        }
        if (!values.model) throw new CliError("--model is required for API providers.", 2);
        candidate = { id, kind, model: values.model };
        if (values.label !== undefined) candidate.label = values.label;
        if (values["base-url"] !== undefined) candidate.baseUrl = values["base-url"];
        const keyFlags = [
          ["env", values["api-key-env"]],
          ["secret", values["api-key-secret"]],
          ["file", values["api-key-file"]],
        ].filter(([, value]) => value !== undefined);
        if (keyFlags.length > 1) {
          throw new CliError("Use at most one of --api-key-env, --api-key-secret and --api-key-file.", 2);
        }
        if (keyFlags.length === 1) {
          const [kindOfRef, value] = keyFlags[0];
          if (kindOfRef === "file") {
            const expanded = expandUserPath(value, os.homedir());
            candidate.apiKey = {
              file: path.isAbsolute(expanded) ? expanded : path.resolve(process.cwd(), expanded),
            };
          } else {
            candidate.apiKey = { [kindOfRef]: value };
          }
        }
        if (values.tools !== undefined && values["allow-shell"]) {
          throw new CliError("Use either --tools or --allow-shell, not both.", 2);
        }
        if (values.tools !== undefined) {
          candidate.tools = values.tools
            .split(",")
            .map((item) => item.trim())
            .filter(Boolean);
        } else if (values["allow-shell"]) {
          candidate.tools = ["files", "shell"];
        }
        if (values["max-tokens"] !== undefined) candidate.maxTokens = Number(values["max-tokens"]);
        if (values["max-tokens-param"] !== undefined) candidate.maxTokensParam = values["max-tokens-param"];
        if (values.temperature !== undefined) candidate.temperature = Number(values.temperature);
        if (values["max-steps"] !== undefined) candidate.maxSteps = Number(values["max-steps"]);
        if (values["system-prompt"] !== undefined) candidate.systemPrompt = values["system-prompt"];
      }

      const normalized = normalizeProvider(candidate);
      const raw = await readRawConfig(home);
      if (!Array.isArray(raw.providers)) raw.providers = [];
      if (raw.providers.some((provider) => provider?.id === normalized.id)) {
        throw new CliError(`Provider "${normalized.id}" already exists.`, 1);
      }
      raw.providers.push(candidate);
      if (values["set-default"]) raw.defaultProvider = normalized.id;
      await saveRawConfig(home, raw);

      console.log(
        `Added provider "${normalized.id}" (${normalized.kind}${normalized.model ? `, model ${normalized.model}` : ""}).`,
      );
      const keySource = describeApiKeySource(candidate.apiKey);
      if (keySource) console.log(`API key source: ${keySource}`);
      if (normalized.kind !== "cli" && candidate.apiKey === undefined) {
        console.log("Note: no API key reference is configured; this only works for local or authless endpoints.");
      }
      if (normalized.kind === "cli") {
        console.log("CLI agent: it runs in the task workspace and uses its own tools and authentication.");
      }
      console.log("Restart a running bridge to load the new provider. Check with: muse-agents providers list");
      return 0;
    }
    case "use": {
      const { positionals } = parseArgsSafe(rest, {}, { allowPositionals: true });
      if (positionals.length !== 1) throw new CliError("Usage: muse-agents providers use <id>", 2);
      const raw = await readRawConfig(home);
      const id = positionals[0];
      if (!Array.isArray(raw.providers) || !raw.providers.some((provider) => provider?.id === id)) {
        throw new CliError(`Provider "${id}" is not configured.`, 1);
      }
      raw.defaultProvider = id;
      await saveRawConfig(home, raw);
      console.log(`Default provider set to "${id}". Restart a running bridge to apply it.`);
      return 0;
    }
    case "remove": {
      const { positionals } = parseArgsSafe(rest, {}, { allowPositionals: true });
      if (positionals.length !== 1) throw new CliError("Usage: muse-agents providers remove <id>", 2);
      const raw = await readRawConfig(home);
      const id = positionals[0];
      if (!Array.isArray(raw.providers) || !raw.providers.some((provider) => provider?.id === id)) {
        throw new CliError(`Provider "${id}" is not configured.`, 1);
      }
      raw.providers = raw.providers.filter((provider) => provider?.id !== id);
      if (raw.defaultProvider === id) {
        raw.defaultProvider = null;
        console.log(`Provider "${id}" was the default; defaultProvider has been cleared.`);
      }
      await saveRawConfig(home, raw);
      console.log(`Removed provider "${id}". Its secret entries were left untouched.`);
      console.log("Restart a running bridge to apply the change.");
      return 0;
    }
    default:
      console.log("Usage: muse-agents providers <list|add|use|remove> [options]");
      return subcommand === undefined ? 1 : 2;
  }
}

async function cmdSecrets(home, args) {
  const [subcommand, ...rest] = args;
  switch (subcommand) {
    case "set": {
      const { positionals } = parseArgsSafe(rest, {}, { allowPositionals: true });
      if (positionals.length !== 1) throw new CliError("Usage: muse-agents secrets set <name>", 2);
      const name = positionals[0];
      validateSecretName(name);
      const value = await readSecretValue();
      const secrets = await readSecrets(home);
      secrets[name] = value;
      await writeSecrets(home, secrets);
      console.log(`Secret "${name}" stored. Restart a running bridge for the new value to take effect.`);
      return 0;
    }
    case "list": {
      parseArgsSafe(rest, {}, { allowPositionals: false });
      const secrets = await readSecrets(home);
      const names = Object.keys(secrets).sort();
      if (names.length === 0) {
        console.log("No secrets stored.");
      } else {
        console.log(names.join("\n"));
      }
      return 0;
    }
    case "remove": {
      const { positionals } = parseArgsSafe(rest, {}, { allowPositionals: true });
      if (positionals.length !== 1) throw new CliError("Usage: muse-agents secrets remove <name>", 2);
      const secrets = await readSecrets(home);
      const name = positionals[0];
      validateSecretName(name);
      if (!(name in secrets)) throw new CliError(`Secret "${name}" is not set.`, 1);
      delete secrets[name];
      await writeSecrets(home, secrets);
      console.log(`Removed secret "${name}". Restart a running bridge to apply the change.`);
      return 0;
    }
    default:
      console.log("Usage: muse-agents secrets <set|list|remove>");
      return subcommand === undefined ? 1 : 2;
  }
}

async function cmdToken(home, args) {
  const [subcommand, ...rest] = args;
  parseArgsSafe(rest, {}, { allowPositionals: false });
  if (subcommand === "show") {
    const raw = await readRawConfig(home);
    const secrets = await readSecrets(home);
    const resolver = new SecretResolver({
      env: process.env,
      secrets,
      baseDir: home,
      osHome: os.homedir(),
    });
    let token;
    try {
      token = resolver.resolveServerToken(raw.server?.token);
    } catch (error) {
      throw new CliError(`Could not read the HTTP bearer token: ${error.message}`, 1);
    }
    if (!token) {
      throw new CliError(
        "No HTTP bearer token is configured. Run muse-agents token rotate, or set MUSE_AGENTS_TOKEN.",
        1,
      );
    }
    if (process.env.MUSE_AGENTS_TOKEN) {
      console.error("Note: MUSE_AGENTS_TOKEN is set and overrides the config token.");
    }
    console.log(token);
    return 0;
  }
  if (subcommand === "rotate") {
    const raw = await readRawConfig(home);
    const secrets = await readSecrets(home);
    const oldSecrets = { ...secrets };
    const token = randomToken();
    if (raw.server === undefined || raw.server === null) raw.server = {};
    if (typeof raw.server !== "object" || Array.isArray(raw.server)) {
      throw new CliError("config.server must be an object.", 1);
    }
    raw.server.token = { secret: "http" };
    secrets.http = token;
    await writeSecrets(home, secrets);
    try {
      await saveRawConfig(home, raw);
    } catch (error) {
      await writeSecrets(home, oldSecrets).catch(() => {});
      throw error;
    }
    console.log("Rotated the HTTP bearer token. Restart the bridge to apply it.");
    if (process.env.MUSE_AGENTS_TOKEN) {
      console.log("Warning: MUSE_AGENTS_TOKEN is set and overrides the configured token.");
    } else {
      console.log("Run `muse-agents token show` to display it.");
    }
    return 0;
  }
  console.log("Usage: muse-agents token <show|rotate>");
  return subcommand === undefined ? 1 : 2;
}

async function cmdServe(home, args) {
  const { values } = parseArgsSafe(
    args,
    {
      stdio: { type: "boolean" },
      http: { type: "boolean" },
      host: { type: "string" },
      port: { type: "string" },
      "log-level": { type: "string" },
    },
    { allowPositionals: false },
  );
  if (values.stdio && values.http) {
    throw new CliError("Use either --stdio or --http, not both.", 2);
  }
  const mode = values.stdio ? "stdio" : "http";
  const logLevel = resolveLogLevel(values["log-level"]);
  const logger = createLogger({ level: logLevel });
  const { config, registry } = await loadRuntime(home, { logger });
  const release = await acquireBridgeLock(home);
  let manager = null;
  let httpServer = null;
  let stdioServer = null;

  try {
    manager = new TaskManager({
      config,
      bridgeHome: home,
      registry,
      logger,
      osHome: os.homedir(),
    });
    await manager.init();
    const tools = createMcpTools({ registry, manager, config });
    const protocol = createMcpProtocol({ tools, logger });
    const providers = registry.list();
    if (providers.length === 0) {
      console.error("Warning: no providers are configured. Add one with `muse-agents providers add`.");
    }
    for (const provider of providers.filter((item) => !item.ready)) {
      console.error(`Warning: provider "${provider.id}" is not ready: ${provider.setup_issue}`);
    }

    if (mode === "stdio") {
      stdioServer = runStdioServer({
        protocol,
        input: process.stdin,
        output: process.stdout,
        logger,
        onEnd: async () => {
          await manager.shutdown({ reason: "MCP client disconnected." });
        },
      });
      const onSignal = () => {
        stdioServer?.close();
      };
      process.on("SIGINT", onSignal);
      process.on("SIGTERM", onSignal);
      try {
        await stdioServer.done;
      } finally {
        process.off("SIGINT", onSignal);
        process.off("SIGTERM", onSignal);
      }
    } else {
      let token;
      try {
        token = registry.resolveToken();
      } catch (error) {
        throw new CliError(`Cannot resolve the HTTP bearer token: ${error.message}`, 1);
      }
      if (!token) {
        throw new CliError(
          "No HTTP bearer token is configured. Run `muse-agents token rotate` or set MUSE_AGENTS_TOKEN.",
          1,
        );
      }
      const host = values.host ?? config.server.host;
      const port = values.port !== undefined ? parsePortFlag(values.port) : config.server.port;
      if (!host || typeof host !== "string") throw new CliError("host must be a non-empty string.", 2);
      if (!isLoopbackHost(host)) {
        console.error("Warning: binding HTTP to a non-loopback address. Put TLS in front (Cloudflare Tunnel, Tailscale Funnel/Serve, or a reverse proxy) and keep the bearer token private.");
      }
      httpServer = await startHttpServer({
        protocol,
        manager,
        registry,
        config,
        token,
        host,
        port,
        logger,
      });
      console.error(`Muse Agent Bridge ${VERSION} listening on ${httpServer.url}`);
      console.error(`  MCP endpoint:   ${httpServer.url}/mcp`);
      console.error(`  REST / OpenAPI: ${httpServer.url}/v1/tasks , ${httpServer.url}/openapi.json`);
      console.error("  Bearer token:   run `muse-agents token show`");
      console.error("  Health check:   " + `${httpServer.url}/healthz`);
      const signal = await waitForTerminationSignal();
      console.error(`Received ${signal}; shutting down...`);
      const closePromise = httpServer.close({ forceAfterMs: 10_000 });
      await manager.shutdown({ reason: `Bridge is shutting down (${signal}).` });
      await closePromise;
    }
  } finally {
    if (stdioServer) {
      try {
        stdioServer.close();
      } catch {
        // The readline interface may already be closed.
      }
    }
    if (httpServer) {
      const closePromise = httpServer.close({ forceAfterMs: 10_000 });
      if (manager) {
        await manager.shutdown({ reason: "Bridge is shutting down." }).catch(() => {});
      }
      await closePromise.catch(() => {});
    } else if (manager) {
      await manager.shutdown({ reason: "Bridge is shutting down." }).catch(() => {});
    }
    await release();
  }
  return 0;
}

function waitForTerminationSignal() {
  return new Promise((resolve) => {
    const handlers = new Map();
    const cleanup = () => {
      for (const [signal, handler] of handlers) process.off(signal, handler);
    };
    for (const signal of ["SIGINT", "SIGTERM"]) {
      const handler = () => {
        cleanup();
        resolve(signal);
      };
      handlers.set(signal, handler);
      process.once(signal, handler);
    }
  });
}

async function cmdRun(home, args) {
  const { values, positionals } = parseArgsSafe(
    args,
    {
      provider: { type: "string" },
      workspace: { type: "string" },
      shell: { type: "boolean" },
      "no-shell": { type: "boolean" },
      "max-steps": { type: "string" },
      "task-file": { type: "string" },
      json: { type: "boolean" },
    },
    { allowPositionals: true },
  );
  if (values.shell && values["no-shell"]) {
    throw new CliError("Use either --shell or --no-shell, not both.", 2);
  }
  let taskText;
  if (values["task-file"] !== undefined) {
    if (positionals.length > 0) {
      throw new CliError("Do not pass task text together with --task-file.", 2);
    }
    if (values["task-file"] === "-" && process.stdin.isTTY) {
      process.stderr.write("Paste the task, then press Ctrl-D:\n");
    }
    taskText =
      values["task-file"] === "-"
        ? await readAllStdin()
        : await fs.readFile(path.resolve(values["task-file"]), "utf8");
    taskText = taskText.trim();
  } else {
    taskText = positionals.join(" ").trim();
  }
  if (!taskText) {
    throw new CliError("Provide a task, for example: muse-agents run \"Summarize the repository\"", 2);
  }
  const shell = values.shell ? true : values["no-shell"] ? false : undefined;
  const maxSteps = ensureIntegerFlag(values["max-steps"], "max-steps", { min: 1 });

  const logger = createLogger({ level: "error" });
  const { config, registry } = await loadRuntime(home, { logger });
  const release = await acquireBridgeLock(home);
  let manager = null;
  let taskId = null;
  let signalHandlers = null;
  let exitCode = 1;
  let interruptCount = 0;
  try {
    manager = new TaskManager({
      config,
      bridgeHome: home,
      registry,
      logger,
      osHome: os.homedir(),
    });
    await manager.init();
    let snapshot = await manager.submit({
      task: taskText,
      provider: values.provider ?? null,
      workspace: values.workspace ?? null,
      shell,
      maxSteps,
    });
    taskId = snapshot.id;
    console.error(`Delegated to ${snapshot.provider_label} (task ${snapshot.id}).`);
    const onSignal = () => {
      interruptCount += 1;
      if (interruptCount > 1) process.exit(130);
      console.error("\nCancelling the task... (press Ctrl-C again to exit immediately)");
      manager.cancel(snapshot.id).catch(() => {});
    };
    signalHandlers = onSignal;
    process.on("SIGINT", onSignal);
    process.on("SIGTERM", onSignal);

    while (!isTerminalStatus(snapshot.status)) {
      snapshot = await manager.wait(snapshot.id, 30_000);
    }
    process.off("SIGINT", onSignal);
    process.off("SIGTERM", onSignal);
    signalHandlers = null;

    if (values.json) {
      console.log(JSON.stringify(snapshot, null, 2));
    } else if (snapshot.status === "succeeded") {
      console.log(snapshot.result ?? "");
      const files = snapshot.files_changed?.length
        ? `, ${snapshot.files_changed.length} file(s) changed`
        : "";
      console.error(`Completed in ${formatDuration(Number(snapshot.duration_ms) || 0)}${files}.`);
    } else {
      const message = snapshot.error?.message ?? `Task ended with status ${snapshot.status}.`;
      console.error(`Task ${snapshot.status}: ${message}`);
    }
    if (snapshot.status === "succeeded") exitCode = 0;
    else if (interruptCount > 0) exitCode = 130;
    else exitCode = 1;
  } finally {
    if (signalHandlers) {
      process.off("SIGINT", signalHandlers);
      process.off("SIGTERM", signalHandlers);
    }
    if (manager) await manager.shutdown({ reason: "CLI run finished." }).catch(() => {});
    await release();
  }
  return exitCode;
}

async function cmdTasks(home, args) {
  const [subcommand, ...rest] = args;
  const store = new TaskStore({ bridgeHome: home });
  await store.init();
  if (subcommand === "list") {
    const { values } = parseArgsSafe(
      rest,
      {
        status: { type: "string" },
        limit: { type: "string" },
        json: { type: "boolean" },
      },
      { allowPositionals: false },
    );
    if (values.status !== undefined && !TASK_STATUSES.includes(values.status)) {
      throw new CliError(`status must be one of: ${TASK_STATUSES.join(", ")}`, 2);
    }
    const limit = ensureIntegerFlag(values.limit, "limit", { min: 1, max: 200 }) ?? 20;
    const tasks = await store.listAll({ status: values.status ?? null, limit });
    if (values.json) {
      console.log(JSON.stringify(tasks, null, 2));
      return 0;
    }
    if (tasks.length === 0) {
      console.log("No tasks found.");
      return 0;
    }
    printTable(
      ["ID", "STATUS", "PROVIDER", "MODEL", "CREATED", "DURATION", "PREVIEW"],
      tasks.map((task) => [
        task.id,
        task.status,
        task.provider_label ?? task.provider,
        task.model ?? "-",
        task.created_at ?? "-",
        task.duration_ms !== undefined && task.duration_ms !== null
          ? formatDuration(task.duration_ms)
          : "-",
        String(task.task ?? "").replace(/\s+/g, " ").slice(0, 80),
      ]),
    );
    return 0;
  }
  if (subcommand === "show") {
    const { positionals } = parseArgsSafe(rest, {}, { allowPositionals: true });
    if (positionals.length !== 1) throw new CliError("Usage: muse-agents tasks show <task-id>", 2);
    const id = validateTaskId(positionals[0]);
    const task = await store.read(id);
    if (!task) throw new CliError(`Task not found: ${id}`, 1);
    console.log(JSON.stringify(task, null, 2));
    return 0;
  }
  console.log("Usage: muse-agents tasks <list|show>");
  return subcommand === undefined ? 1 : 2;
}

async function cmdDoctor(home) {
  const checks = [];
  const add = (level, label, detail) => checks.push({ level, label, detail });
  let failed = false;
  const finish = () => {
    console.log("Muse Agent Bridge doctor");
    for (const check of checks) {
      console.log(`${check.level.padEnd(4)}  ${check.label}${check.detail ? ` — ${check.detail}` : ""}`);
    }
    if (failed) console.log("\nOne or more checks failed.");
    return failed ? 1 : 0;
  };

  const nodeMajor = Number(process.versions.node.split(".")[0]);
  if (nodeMajor >= 22) add("OK", "Node.js", process.versions.node);
  else {
    add("FAIL", "Node.js", `${process.versions.node} is too old; Node 22 or newer is required.`);
    failed = true;
  }

  let config;
  let secrets;
  try {
    config = await loadConfig(home);
    secrets = await readSecrets(home);
  } catch (error) {
    add("FAIL", "Configuration", error.message);
    failed = true;
    return finish();
  }
  add("OK", "Config", `${home}/config.json`);

  if (process.platform !== "win32") {
    const perms = await configPermissions(home);
    for (const item of perms) {
      if (item.missing) {
        if (item.name === "secrets.json") add("WARN", "secrets.json", "not present yet");
      } else if (!item.private) {
        add("FAIL", item.name, `permissions ${item.mode} are too open; run chmod 600 ${item.file}`);
        failed = true;
      } else {
        add("OK", item.name, `mode ${item.mode}`);
      }
    }
    try {
      const stat = await fs.stat(home);
      if ((stat.mode & 0o077) !== 0) {
        add("WARN", "Bridge home", `permissions ${(stat.mode & 0o777).toString(8)} are too open; chmod 700 ${home}`);
      }
    } catch {
      // The directory check is informational only.
    }
  }

  for (const root of config.workspace.allowedRoots) {
    try {
      const stat = await fs.stat(root);
      if (stat.isDirectory()) add("OK", "Allowed workspace root", root);
      else {
        add("FAIL", "Allowed workspace root", `${root} is not a directory`);
        failed = true;
      }
    } catch {
      add("WARN", "Allowed workspace root", `${root} does not exist yet`);
    }
  }
  if (config.workspace.default) {
    try {
      await resolveTaskWorkspace({
        config,
        bridgeHome: home,
        taskId: "doctor",
        requestedWorkspace: config.workspace.default,
        osHome: os.homedir(),
      });
      add("OK", "Default workspace", config.workspace.default);
    } catch (error) {
      add("FAIL", "Default workspace", error.message);
      failed = true;
    }
  }

  let registry;
  try {
    registry = createProviderRegistry({
      config,
      env: process.env,
      secrets,
      bridgeHome: home,
      osHome: os.homedir(),
      logger: null,
    });
  } catch (error) {
    add("FAIL", "Providers", error.message);
    failed = true;
    return finish();
  }
  const providers = registry.list();
  if (providers.length === 0) {
    add("WARN", "Providers", "no providers configured yet");
  }
  for (const provider of providers) {
    if (!provider.ready) {
      add("FAIL", `Provider ${provider.id}`, provider.setup_issue);
      failed = true;
    } else {
      add("OK", `Provider ${provider.id}`, `${provider.kind}${provider.model ? ` / ${provider.model}` : ""}`);
    }
  }

  try {
    const token = registry.resolveToken();
    if (!token) {
      add("FAIL", "HTTP bearer token", "not configured; run muse-agents token rotate");
      failed = true;
    } else if (token.length < 8) {
      add("FAIL", "HTTP bearer token", "must be at least 8 characters");
      failed = true;
    } else if (process.env.MUSE_AGENTS_TOKEN) {
      add("OK", "HTTP bearer token", "MUSE_AGENTS_TOKEN override is set");
    } else {
      add("OK", "HTTP bearer token", "configured");
    }
  } catch (error) {
    add("FAIL", "HTTP bearer token", error.message);
    failed = true;
  }

  if (!isLoopbackHost(config.server.host)) {
    add("WARN", "HTTP bind address", `${config.server.host} is not loopback; use TLS in front`);
  }

  const needsSubprocess = providers.some(
    (provider) => provider.mode === "cli_agent" || provider.supports_shell,
  );
  if (needsSubprocess) {
    try {
      const env = {
        PATH: process.env.PATH,
        SystemRoot: process.env.SystemRoot,
        SystemDrive: process.env.SystemDrive,
        ComSpec: process.env.ComSpec,
      };
      const result = await runProcess({
        command: process.execPath,
        args: ["-e", "process.exit(0)"],
        env,
        timeoutMs: 10_000,
        maxOutputBytes: 2048,
      });
      if (result.code === 0 && !result.timedOut) {
        add("OK", "Subprocess support", "CLI agents and shell tools can start processes");
      } else {
        add("FAIL", "Subprocess support", `probe exited with code ${result.code}`);
        failed = true;
      }
    } catch (error) {
      add("FAIL", "Subprocess support", error.message);
      failed = true;
    }
  }

  return finish();
}

function helpText() {
  return `Muse Agent Bridge ${VERSION}
MCP/REST bridge that lets Muse delegate self-contained tasks to third-party agents and model APIs.

Usage:
  muse-agents <command> [options]
  muse-agents run [options] <task...>

Commands:
  init [--force] [--allowed-root DIR]...
      Create config.json, generate the HTTP token and prepare directories.
  providers list [--json]
  providers add <id> --kind openai --model MODEL [--base-url URL]
      [--api-key-env ENV | --api-key-secret NAME | --api-key-file FILE]
      [--label TEXT] [--tools files,shell] [--allow-shell] [--set-default]
  providers add <id> --from-json FILE|-
      Add any provider (including CLI agents) from a provider JSON object.
  providers use <id>
  providers remove <id>
  secrets set <name>          Read a secret from stdin (hidden when interactive).
  secrets list                Show secret names only.
  secrets remove <name>
  token show                  Show the current HTTP bearer token.
  token rotate                Generate a new bearer token (restart required).
  serve [--http | --stdio] [--host HOST] [--port PORT] [--log-level LEVEL]
      Default mode is --http. Run one serve/run process per MUSE_AGENTS_HOME.
  run [--provider ID] [--workspace DIR] [--shell|--no-shell] [--max-steps N]
      [--task-file FILE|-] [--json] <task...>
      Run a task synchronously for local debugging (HTTP/stdio server must be stopped).
  tasks list [--status STATUS] [--limit N] [--json]
  tasks show <task-id>
  doctor                      Check config, keys, token, workspace and subprocess support.
  version

Environment:
  MUSE_AGENTS_HOME            Data/config directory (default: ~/.muse-agent-bridge).
  MUSE_AGENTS_TOKEN           If set, overrides the configured HTTP bearer token.
  MUSE_AGENTS_LOG_LEVEL       debug, info, warn, error or silent.

Examples:
  muse-agents init
  muse-agents providers add openai --kind openai --model gpt-5.2 --api-key-env OPENAI_API_KEY
  printf '%s' "$DEEPSEEK_KEY" | muse-agents secrets set deepseek
  muse-agents providers add deepseek --kind openai --model deepseek-chat --base-url https://api.deepseek.com/v1 --api-key-secret deepseek --set-default
  muse-agents providers add claude --from-json ./claude.json
  muse-agents serve --http
  muse-agents token show

Config field reference and Muse connection instructions are in README.md.
`;
}

async function dispatch(home, argv) {
  const [command, ...rest] = argv;
  switch (command) {
    case "init":
      await cmdInit(home, rest);
      return 0;
    case "providers":
    case "provider":
      return await cmdProviders(home, rest);
    case "secrets":
    case "secret":
      return await cmdSecrets(home, rest);
    case "token":
      return await cmdToken(home, rest);
    case "serve":
      return await cmdServe(home, rest);
    case "run":
      return await cmdRun(home, rest);
    case "tasks":
      return await cmdTasks(home, rest);
    case "doctor":
      return await cmdDoctor(home, rest);
    default:
      throw new CliError(`Unknown command "${command}". Run "muse-agents help".`, 2);
  }
}

export async function main(argv = process.argv.slice(2)) {
  const home = resolveBridgeHome(process.env);
  try {
    if (argv.includes("--help") || argv.includes("-h")) {
      console.log(helpText());
      return 0;
    }
    const [command] = argv;
    if (!command) {
      console.log(helpText());
      return 1;
    }
    if (command === "help") {
      console.log(helpText());
      return 0;
    }
    if (command === "version" || command === "--version" || command === "-v") {
      console.log(`muse-agent-bridge ${VERSION}`);
      return 0;
    }
    return await dispatch(home, argv);
  } catch (error) {
    console.error(`error: ${error.message}`);
    if (process.env.MUSE_AGENTS_DEBUG && error.stack) console.error(error.stack);
    return error instanceof CliError ? error.exitCode : 1;
  }
}
