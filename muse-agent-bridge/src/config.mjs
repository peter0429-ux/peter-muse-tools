import os from "node:os";
import path from "node:path";
import { promises as fs } from "node:fs";
import {
  ensureDir,
  ensurePrivateFile,
  pathExists,
  readJsonFile,
  writeJsonAtomic,
} from "./util/fs.mjs";

export const CONFIG_VERSION = 1;
export const BRIDGE_DIR_NAME = ".muse-agent-bridge";

export const LIMIT_DEFAULTS = Object.freeze({
  maxConcurrentTasks: 3,
  maxSteps: 24,
  maxTaskMinutes: 30,
  maxToolOutputChars: 12000,
  maxResultChars: 60000,
  shellTimeoutSeconds: 120,
  snapshotMaxFiles: 5000,
  maxStoredTasks: 300,
  maxReadBytes: 5 * 1024 * 1024,
  maxWriteBytes: 2 * 1024 * 1024,
  maxSearchFiles: 5000,
  maxSearchBytes: 64 * 1024 * 1024,
  maxSearchResults: 100,
  maxListEntries: 1000,
  maxProgressEvents: 200,
  maxTaskChars: 200_000,
});

export const DEFAULT_IGNORED_DIRS = Object.freeze([
  ".git",
  "node_modules",
  ".venv",
  "venv",
  "__pycache__",
  ".mypy_cache",
  ".pytest_cache",
  ".ruff_cache",
  ".cache",
  ".next",
  ".nuxt",
  ".turbo",
  ".idea",
  ".vscode",
]);

/**
 * Directories that must never be exposed through the file tools. They are not
 * a sandbox: an opted-in shell command can still reach the host filesystem.
 */
export const DEFAULT_DENY_RELATIVE = Object.freeze([
  ".ssh",
  ".aws",
  ".gnupg",
  ".kube",
  ".docker",
  ".config/gcloud",
  ".netrc",
  ".npmrc",
  ".pypirc",
  ".git-credentials",
]);

export const PROVIDER_KINDS = Object.freeze(["openai", "anthropic", "gemini", "cli"]);
const KIND_ALIASES = Object.freeze({
  openai: "openai",
  "openai-compatible": "openai",
  openai_compatible: "openai",
  anthropic: "anthropic",
  claude: "anthropic",
  gemini: "gemini",
  google: "gemini",
  cli: "cli",
  command: "cli",
});

const CONFIG_KEYS = new Set(["version", "server", "limits", "workspace", "providers", "defaultProvider"]);
const SERVER_KEYS = new Set(["host", "port", "token"]);
const WORKSPACE_KEYS = new Set(["allowedRoots", "denyPaths", "default", "snapshot", "ignoreDirs"]);
const LIMIT_KEYS = new Set(Object.keys(LIMIT_DEFAULTS));

const API_PROVIDER_KEYS = new Set([
  "id",
  "label",
  "kind",
  "model",
  "baseUrl",
  "apiKey",
  "headers",
  "extraBody",
  "maxTokens",
  "temperature",
  "systemPrompt",
  "tools",
  "maxSteps",
  "requestTimeoutMs",
  "maxRetries",
  "apiKeyHeader",
  "apiKeyPrefix",
]);
const ANTHROPIC_EXTRA_KEYS = new Set(["anthropicVersion", "anthropicBeta"]);
const GEMINI_EXTRA_KEYS = new Set(["apiVersion"]);
const OPENAI_EXTRA_KEYS = new Set(["maxTokensParam"]);
const CLI_PROVIDER_KEYS = new Set([
  "id",
  "label",
  "kind",
  "model",
  "apiKey",
  "command",
  "args",
  "promptMode",
  "resultFormat",
  "resultPath",
  "env",
  "inheritEnv",
  "timeoutSeconds",
  "maxOutputBytes",
]);

export class ConfigError extends Error {
  constructor(message, code = "CONFIG_ERROR") {
    super(message);
    this.name = "ConfigError";
    this.code = code;
  }
}

export function resolveBridgeHome(env = process.env) {
  const configured = env.MUSE_AGENTS_HOME?.trim();
  if (configured) return path.resolve(configured);
  return path.join(os.homedir(), BRIDGE_DIR_NAME);
}

export function bridgePaths(home) {
  return {
    home,
    config: path.join(home, "config.json"),
    secrets: path.join(home, "secrets.json"),
    tasks: path.join(home, "tasks"),
    workspaces: path.join(home, "workspaces"),
    lock: path.join(home, "bridge.lock"),
  };
}

export function expandUserPath(value, osHome = os.homedir()) {
  if (typeof value !== "string" || value.length === 0) return value;
  if (value === "~") return osHome;
  if (value.startsWith("~/") || value.startsWith("~\\")) {
    return path.join(osHome, value.slice(2));
  }
  return value;
}

export function resolveUserPath(value, { osHome = os.homedir(), base = osHome } = {}) {
  if (typeof value !== "string" || value.trim() === "") {
    throw new ConfigError("Path must be a non-empty string.");
  }
  const expanded = expandUserPath(value, osHome);
  return path.isAbsolute(expanded) ? path.normalize(expanded) : path.resolve(base, expanded);
}

function isPlainObject(value) {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function assertPlainObject(value, label) {
  if (!isPlainObject(value)) throw new ConfigError(`${label} must be a JSON object.`);
}

function assertKnownKeys(object, allowed, label) {
  for (const key of Object.keys(object)) {
    if (key.startsWith("_") || key.startsWith("$")) continue;
    if (!allowed.has(key)) {
      throw new ConfigError(`${label}: unknown field "${key}".`);
    }
  }
}

function nonEmptyString(value, label) {
  if (typeof value !== "string" || value.trim() === "") {
    throw new ConfigError(`${label} must be a non-empty string.`);
  }
  return value;
}

function validateApiKeyRef(value, label) {
  if (value === undefined) return undefined;
  if (typeof value === "string") {
    if (value.length === 0) throw new ConfigError(`${label} must not be empty.`);
    return value;
  }
  if (!isPlainObject(value)) {
    throw new ConfigError(`${label} must be a string or {env|secret|file: "..."}.`);
  }
  const keys = Object.keys(value);
  if (keys.length !== 1) {
    throw new ConfigError(`${label} must have exactly one of env, secret or file.`);
  }
  const [key] = keys;
  if (!["env", "secret", "file"].includes(key)) {
    throw new ConfigError(`${label} supports only env, secret or file.`);
  }
  nonEmptyString(value[key], `${label}.${key}`);
  return value;
}

function validateHeaderMap(value, label) {
  if (value === undefined) return undefined;
  if (!isPlainObject(value)) throw new ConfigError(`${label} must be an object.`);
  const out = {};
  for (const [name, raw] of Object.entries(value)) {
    if (!/^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$/.test(name)) {
      throw new ConfigError(`${label}: invalid header name "${name}".`);
    }
    if (typeof raw !== "string") {
      throw new ConfigError(`${label}.${name} must be a string.`);
    }
    if (raw.includes("\r") || raw.includes("\n")) {
      throw new ConfigError(`${label}.${name} must not contain CR/LF.`);
    }
    out[name] = raw;
  }
  return out;
}

function validateStringMap(value, label) {
  if (value === undefined) return undefined;
  if (!isPlainObject(value)) throw new ConfigError(`${label} must be an object.`);
  for (const [key, raw] of Object.entries(value)) {
    if (!/^[A-Za-z_][A-Za-z0-9_]*$/.test(key)) {
      throw new ConfigError(`${label}: invalid environment variable name "${key}".`);
    }
    if (typeof raw !== "string") throw new ConfigError(`${label}.${key} must be a string.`);
  }
  return { ...value };
}

function validateStringArray(value, label) {
  if (value === undefined) return undefined;
  if (!Array.isArray(value) || value.some((item) => typeof item !== "string" || item.length === 0)) {
    throw new ConfigError(`${label} must be an array of non-empty strings.`);
  }
  return [...value];
}

export function normalizeProvider(raw, { index = 0 } = {}) {
  const prefix = `providers[${index}]`;
  assertPlainObject(raw, prefix);
  const id = nonEmptyString(raw.id, `${prefix}.id`).trim();
  if (!/^[a-z0-9][a-z0-9_-]{0,63}$/.test(id)) {
    throw new ConfigError(
      `${prefix}.id must match [a-z0-9][a-z0-9_-]{0,63} (lowercase letters, digits, _ and -).`,
    );
  }
  const kindKey = nonEmptyString(raw.kind ?? (raw.command ? "cli" : "openai"), `${prefix}.kind`);
  const kind = KIND_ALIASES[kindKey.toLowerCase()];
  if (!kind) {
    throw new ConfigError(
      `${prefix}.kind must be one of: ${PROVIDER_KINDS.join(", ")} (openai means OpenAI-compatible).`,
    );
  }

  const label = raw.label === undefined ? id : nonEmptyString(raw.label, `${prefix}.label`);
  const apiKey = validateApiKeyRef(raw.apiKey, `${prefix}.apiKey`);

  if (kind === "cli") {
    assertKnownKeys(raw, CLI_PROVIDER_KEYS, prefix);
    const command = nonEmptyString(raw.command, `${prefix}.command`);
    if (command.includes("\0")) throw new ConfigError(`${prefix}.command is invalid.`);
    const args = validateStringArray(raw.args, `${prefix}.args`) ?? [];
    for (const arg of args) {
      if (arg.includes("\0")) throw new ConfigError(`${prefix}.args must not contain NUL.`);
    }
    const env = validateStringMap(raw.env, `${prefix}.env`) ?? {};
    const inheritEnv = validateStringArray(raw.inheritEnv, `${prefix}.inheritEnv`);
    for (const name of inheritEnv ?? []) {
      if (!/^[A-Za-z_][A-Za-z0-9_]*$/.test(name)) {
        throw new ConfigError(`${prefix}.inheritEnv: invalid variable name "${name}".`);
      }
    }
    const promptMode = raw.promptMode ?? "stdin";
    if (!["stdin", "arg"].includes(promptMode)) {
      throw new ConfigError(`${prefix}.promptMode must be "stdin" or "arg".`);
    }
    const resultFormat = raw.resultFormat ?? "text";
    if (!["text", "json", "claude-json", "codex-jsonl"].includes(resultFormat)) {
      throw new ConfigError(
        `${prefix}.resultFormat must be text, json, claude-json or codex-jsonl.`,
      );
    }
    if (raw.resultPath !== undefined) nonEmptyString(raw.resultPath, `${prefix}.resultPath`);
    const timeoutSeconds = raw.timeoutSeconds === undefined ? 900 : Number(raw.timeoutSeconds);
    if (!Number.isFinite(timeoutSeconds) || timeoutSeconds < 1 || timeoutSeconds > 86400) {
      throw new ConfigError(`${prefix}.timeoutSeconds must be between 1 and 86400.`);
    }
    const maxOutputBytes =
      raw.maxOutputBytes === undefined ? 4_000_000 : Number(raw.maxOutputBytes);
    if (!Number.isFinite(maxOutputBytes) || maxOutputBytes < 1024) {
      throw new ConfigError(`${prefix}.maxOutputBytes must be at least 1024.`);
    }
    return {
      id,
      label,
      kind,
      model: raw.model === undefined ? null : String(raw.model),
      apiKey,
      command,
      args,
      promptMode,
      resultFormat,
      resultPath: raw.resultPath,
      env,
      inheritEnv: inheritEnv ?? [],
      timeoutSeconds,
      maxOutputBytes,
    };
  }

  let allowed = API_PROVIDER_KEYS;
  if (kind === "openai") allowed = new Set([...allowed, ...OPENAI_EXTRA_KEYS]);
  if (kind === "anthropic") allowed = new Set([...allowed, ...ANTHROPIC_EXTRA_KEYS]);
  if (kind === "gemini") allowed = new Set([...allowed, ...GEMINI_EXTRA_KEYS]);
  assertKnownKeys(raw, allowed, prefix);

  const model = nonEmptyString(raw.model, `${prefix}.model`);
  const baseUrl = raw.baseUrl === undefined ? undefined : nonEmptyString(raw.baseUrl, `${prefix}.baseUrl`);
  if (baseUrl !== undefined) {
    let parsed;
    try {
      parsed = new URL(baseUrl);
    } catch {
      throw new ConfigError(`${prefix}.baseUrl must be a valid URL.`);
    }
    if (!["http:", "https:"].includes(parsed.protocol)) {
      throw new ConfigError(`${prefix}.baseUrl must use http or https.`);
    }
  }
  const tools = raw.tools === undefined ? ["files"] : validateStringArray(raw.tools, `${prefix}.tools`);
  const seenTools = new Set();
  for (const tool of tools) {
    if (!["files", "shell"].includes(tool)) {
      throw new ConfigError(`${prefix}.tools supports only "files" and "shell".`);
    }
    if (seenTools.has(tool)) throw new ConfigError(`${prefix}.tools contains duplicate "${tool}".`);
    seenTools.add(tool);
  }
  const headers = validateHeaderMap(raw.headers, `${prefix}.headers`) ?? {};
  const extraBody = raw.extraBody;
  if (extraBody !== undefined) {
    assertPlainObject(extraBody, `${prefix}.extraBody`);
    try {
      JSON.stringify(extraBody);
    } catch {
      throw new ConfigError(`${prefix}.extraBody must be JSON-serializable.`);
    }
  }
  let maxTokens;
  if (raw.maxTokens !== undefined) {
    maxTokens = Number(raw.maxTokens);
    if (!Number.isInteger(maxTokens) || maxTokens < 1) {
      throw new ConfigError(`${prefix}.maxTokens must be a positive integer.`);
    }
  } else if (kind === "anthropic") {
    maxTokens = 8192;
  }
  let temperature;
  if (raw.temperature !== undefined) {
    temperature = Number(raw.temperature);
    if (!Number.isFinite(temperature) || temperature < 0 || temperature > 2) {
      throw new ConfigError(`${prefix}.temperature must be between 0 and 2.`);
    }
  }
  if (raw.systemPrompt !== undefined) nonEmptyString(raw.systemPrompt, `${prefix}.systemPrompt`);
  let maxSteps;
  if (raw.maxSteps !== undefined) {
    maxSteps = Number(raw.maxSteps);
    if (!Number.isInteger(maxSteps) || maxSteps < 1 || maxSteps > 200) {
      throw new ConfigError(`${prefix}.maxSteps must be an integer between 1 and 200.`);
    }
  }
  const requestTimeoutMs =
    raw.requestTimeoutMs === undefined ? 120_000 : Number(raw.requestTimeoutMs);
  if (!Number.isFinite(requestTimeoutMs) || requestTimeoutMs < 1000) {
    throw new ConfigError(`${prefix}.requestTimeoutMs must be at least 1000.`);
  }
  const maxRetries = raw.maxRetries === undefined ? 2 : Number(raw.maxRetries);
  if (!Number.isInteger(maxRetries) || maxRetries < 0 || maxRetries > 5) {
    throw new ConfigError(`${prefix}.maxRetries must be an integer between 0 and 5.`);
  }
  if (raw.apiKeyHeader !== undefined) nonEmptyString(raw.apiKeyHeader, `${prefix}.apiKeyHeader`);
  if (raw.apiKeyPrefix !== undefined && typeof raw.apiKeyPrefix !== "string") {
    throw new ConfigError(`${prefix}.apiKeyPrefix must be a string.`);
  }

  const result = {
    id,
    label,
    kind,
    model,
    baseUrl,
    apiKey,
    headers,
    extraBody: extraBody === undefined ? {} : { ...extraBody },
    maxTokens,
    temperature,
    systemPrompt: raw.systemPrompt,
    tools,
    maxSteps,
    requestTimeoutMs,
    maxRetries,
    apiKeyHeader: raw.apiKeyHeader,
    apiKeyPrefix: raw.apiKeyPrefix,
  };
  if (kind === "openai") {
    const param = raw.maxTokensParam ?? "max_tokens";
    if (!["max_tokens", "max_completion_tokens"].includes(param)) {
      throw new ConfigError(
        `${prefix}.maxTokensParam must be "max_tokens" or "max_completion_tokens".`,
      );
    }
    result.maxTokensParam = param;
  }
  if (kind === "anthropic") {
    result.anthropicVersion =
      raw.anthropicVersion === undefined
        ? "2023-06-01"
        : nonEmptyString(raw.anthropicVersion, `${prefix}.anthropicVersion`);
    if (raw.anthropicBeta !== undefined) {
      nonEmptyString(raw.anthropicBeta, `${prefix}.anthropicBeta`);
      result.anthropicBeta = raw.anthropicBeta;
    }
  }
  if (kind === "gemini") {
    result.apiVersion =
      raw.apiVersion === undefined
        ? "v1beta"
        : nonEmptyString(raw.apiVersion, `${prefix}.apiVersion`);
  }
  return result;
}

function normalizeLimits(raw) {
  if (raw === undefined) raw = {};
  assertPlainObject(raw, "limits");
  assertKnownKeys(raw, LIMIT_KEYS, "limits");
  const out = { ...LIMIT_DEFAULTS };
  for (const [key, value] of Object.entries(raw)) {
    const numeric = Number(value);
    if (!Number.isFinite(numeric)) throw new ConfigError(`limits.${key} must be a number.`);
    if (key === "maxConcurrentTasks" || key === "maxSteps" || key === "maxStoredTasks" ||
        key === "snapshotMaxFiles" || key === "maxSearchFiles") {
      if (!Number.isInteger(numeric) || numeric < 1 || numeric > 100000) {
        throw new ConfigError(`limits.${key} must be a positive integer.`);
      }
    } else if (key === "maxTaskMinutes") {
      if (numeric < 1 || numeric > 24 * 60) {
        throw new ConfigError("limits.maxTaskMinutes must be between 1 and 1440.");
      }
    } else if (key === "maxTaskChars") {
      if (!Number.isInteger(numeric) || numeric < 100 || numeric > 5_000_000) {
        throw new ConfigError("limits.maxTaskChars must be an integer between 100 and 5000000.");
      }
    } else {
      if (numeric < 1) throw new ConfigError(`limits.${key} must be positive.`);
    }
    out[key] = numeric;
  }
  if (out.maxSteps > 200) throw new ConfigError("limits.maxSteps must be <= 200.");
  if (out.maxConcurrentTasks > 50) {
    throw new ConfigError("limits.maxConcurrentTasks must be <= 50.");
  }
  if (out.maxReadBytes < 1024 || out.maxWriteBytes < 1024) {
    throw new ConfigError("limits.maxReadBytes and maxWriteBytes must be at least 1024.");
  }
  return out;
}

function normalizeWorkspace(raw, { osHome = os.homedir(), bridgeHome }) {
  if (raw === undefined) raw = {};
  assertPlainObject(raw, "workspace");
  assertKnownKeys(raw, WORKSPACE_KEYS, "workspace");
  let allowedRoots;
  if (raw.allowedRoots === undefined) {
    allowedRoots = [path.join(osHome, "workspace")];
  } else if (!Array.isArray(raw.allowedRoots) || raw.allowedRoots.length === 0) {
    throw new ConfigError("workspace.allowedRoots must be a non-empty array.");
  } else {
    allowedRoots = raw.allowedRoots.map((item) =>
      resolveUserPath(item, { osHome, base: osHome }),
    );
  }
  let denyPaths = [];
  if (raw.denyPaths !== undefined) {
    if (!Array.isArray(raw.denyPaths)) {
      throw new ConfigError("workspace.denyPaths must be an array.");
    }
    denyPaths = raw.denyPaths.map((item) => resolveUserPath(item, { osHome, base: osHome }));
  }
  let defaultWorkspace;
  if (raw.default !== undefined) {
    defaultWorkspace = resolveUserPath(raw.default, { osHome, base: osHome });
  }
  if (raw.snapshot !== undefined && typeof raw.snapshot !== "boolean") {
    throw new ConfigError("workspace.snapshot must be a boolean.");
  }
  let ignoreDirs = [];
  if (raw.ignoreDirs !== undefined) {
    ignoreDirs = validateStringArray(raw.ignoreDirs, "workspace.ignoreDirs");
    for (const name of ignoreDirs) {
      if (name.includes("/") || name.includes("\\") || name === "." || name === "..") {
        throw new ConfigError("workspace.ignoreDirs entries must be plain directory names.");
      }
    }
  }
  return {
    allowedRoots: [...new Set(allowedRoots.map((value) => path.normalize(value)))],
    denyPaths,
    default: defaultWorkspace,
    snapshot: raw.snapshot ?? true,
    ignoreDirs: [...new Set([...DEFAULT_IGNORED_DIRS, ...ignoreDirs])],
    bridgeHome,
  };
}

export function defaultDenyPaths({ bridgeHome, osHome = os.homedir() }) {
  const osDeny = DEFAULT_DENY_RELATIVE.map((relative) =>
    path.join(osHome, ...relative.split("/")),
  );
  return [
    ...osDeny,
    path.join(bridgeHome, "config.json"),
    path.join(bridgeHome, "secrets.json"),
    path.join(bridgeHome, "tasks"),
    path.join(bridgeHome, "bridge.lock"),
  ].map((item) => path.normalize(item));
}

/**
 * Normalize and validate a raw config object without touching disk or resolving
 * API key values. Resolved secret values never enter the normalized config.
 */
export function normalizeConfig(raw, { bridgeHome, osHome = os.homedir() }) {
  assertPlainObject(raw, "config");
  assertKnownKeys(raw, CONFIG_KEYS, "config");
  if (raw.version !== CONFIG_VERSION) {
    throw new ConfigError(
      `config.version must be ${CONFIG_VERSION}; run "muse-agents init" for a new config.`,
    );
  }
  let server = { host: "127.0.0.1", port: 8787 };
  if (raw.server !== undefined) {
    assertPlainObject(raw.server, "server");
    assertKnownKeys(raw.server, SERVER_KEYS, "server");
    if (raw.server.host !== undefined) {
      server.host = nonEmptyString(raw.server.host, "server.host");
    }
    if (raw.server.port !== undefined) {
      const port = Number(raw.server.port);
      if (!Number.isInteger(port) || port < 1 || port > 65535) {
        throw new ConfigError("server.port must be an integer between 1 and 65535.");
      }
      server.port = port;
    }
    if (raw.server.token !== undefined) {
      server.token = validateApiKeyRef(raw.server.token, "server.token");
    }
  }
  const limits = normalizeLimits(raw.limits);
  const workspace = normalizeWorkspace(raw.workspace, { osHome, bridgeHome });
  if (raw.providers === undefined) raw.providers = [];
  if (!Array.isArray(raw.providers)) throw new ConfigError("providers must be an array.");
  const providers = raw.providers.map((provider, index) => normalizeProvider(provider, { index }));
  const ids = new Set();
  for (const provider of providers) {
    if (ids.has(provider.id)) {
      throw new ConfigError(`Duplicate provider id "${provider.id}".`);
    }
    ids.add(provider.id);
  }
  let defaultProvider = raw.defaultProvider ?? null;
  if (defaultProvider !== null) {
    nonEmptyString(defaultProvider, "defaultProvider");
    if (!ids.has(defaultProvider)) {
      throw new ConfigError(`defaultProvider "${defaultProvider}" is not a configured provider.`);
    }
  }
  return {
    version: CONFIG_VERSION,
    server,
    limits,
    workspace,
    providers,
    defaultProvider,
  };
}

export function createStarterConfig({
  bridgeHome,
  osHome = os.homedir(),
  allowedRoots,
} = {}) {
  const roots =
    allowedRoots && allowedRoots.length > 0
      ? allowedRoots
      : ["~/workspace"];
  return {
    version: CONFIG_VERSION,
    server: {
      host: "127.0.0.1",
      port: 8787,
      token: { secret: "http" },
    },
    limits: {},
    workspace: {
      allowedRoots: roots,
      denyPaths: [],
      snapshot: true,
    },
    providers: [],
    defaultProvider: null,
  };
}

export async function rawConfigExists(home) {
  return pathExists(bridgePaths(home).config);
}

export async function readRawConfig(home) {
  const file = bridgePaths(home).config;
  if (!(await pathExists(file))) {
    throw new ConfigError(
      `No config found at ${file}. Run "muse-agents init" first.`,
      "CONFIG_MISSING",
    );
  }
  return readJsonFile(file);
}

export async function loadConfig(home, { env = process.env, osHome = os.homedir() } = {}) {
  const raw = await readRawConfig(home);
  return normalizeConfig(raw, { bridgeHome: home, osHome, env });
}

export async function saveRawConfig(home, raw, { osHome = os.homedir(), env = process.env } = {}) {
  ensureNormalizedValid(raw, { bridgeHome: home, osHome, env });
  const paths = bridgePaths(home);
  await ensureDir(paths.home, 0o700);
  await writeJsonAtomic(paths.config, raw, 0o600);
}

function ensureNormalizedValid(raw, { bridgeHome, osHome, env }) {
  // env is accepted for symmetry with runtime loading; normalization never resolves secrets.
  void env;
  normalizeConfig(raw, { bridgeHome, osHome });
}

export async function initializeBridge(home, { allowedRoots, osHome = os.homedir(), force = false } = {}) {
  const paths = bridgePaths(home);
  if (!force && (await pathExists(paths.config))) {
    throw new ConfigError(
      `Config already exists at ${paths.config}. Pass --force to replace it (existing secrets and tasks are preserved).`,
      "ALREADY_INITIALIZED",
    );
  }
  await ensureDir(paths.home, 0o700);
  await ensureDir(paths.tasks, 0o700);
  await ensureDir(paths.workspaces, 0o700);
  const raw = createStarterConfig({ bridgeHome: home, osHome, allowedRoots });
  await saveRawConfig(home, raw, { osHome });
  await ensurePrivateFile(paths.config, 0o600);
  let secrets = {};
  if (await pathExists(paths.secrets)) {
    secrets = await readJsonFile(paths.secrets);
    if (!isPlainObject(secrets)) {
      throw new ConfigError("secrets.json must be a JSON object.");
    }
  }
  const { randomToken } = await import("./util/id.mjs");
  if (!secrets.http) secrets.http = randomToken();
  await writeJsonAtomic(paths.secrets, secrets, 0o600);
  await ensurePrivateFile(paths.secrets, 0o600);
  return { config: raw, paths };
}

export function formatRedactedConfig(config) {
  const copy = structuredClone(config);
  if (copy.server?.token) {
    copy.server.token = typeof copy.server.token === "string" ? "[redacted]" : { [keyOf(copy.server.token)]: "[redacted]" };
  }
  copy.providers = (copy.providers ?? []).map(redactProviderForDisplay);
  return copy;
}

function keyOf(object) {
  return Object.keys(object)[0];
}

export function redactProviderForDisplay(provider) {
  const copy = { ...provider };
  if (copy.apiKey !== undefined) {
    copy.apiKey = typeof copy.apiKey === "string" ? "[redacted]" : { [keyOf(copy.apiKey)]: "[redacted]" };
  }
  if (copy.env) {
    copy.env = Object.fromEntries(
      Object.entries(copy.env).map(([name, value]) => [
        name,
        /\$\{apiKey\}|\$\{secret:|\$\{env:/.test(value) ? "[redacted]" : value,
      ]),
    );
  }
  if (copy.headers) {
    copy.headers = Object.fromEntries(
      Object.entries(copy.headers).map(([name, value]) => [
        name,
        /\$\{apiKey\}|\$\{secret:|\$\{env:/.test(value) ? "[redacted]" : value,
      ]),
    );
  }
  return copy;
}

export async function configPermissions(home) {
  const paths = bridgePaths(home);
  const result = [];
  for (const [name, file] of [
    ["config.json", paths.config],
    ["secrets.json", paths.secrets],
  ]) {
    try {
      const stat = await fs.stat(file);
      const mode = stat.mode & 0o777;
      result.push({ name, file, mode: mode.toString(8).padStart(4, "0"), private: (mode & 0o077) === 0 });
    } catch (error) {
      if (error.code === "ENOENT") result.push({ name, file, missing: true });
      else throw error;
    }
  }
  return result;
}

export async function readRawSecretsIfPresent(home) {
  const paths = bridgePaths(home);
  if (!(await pathExists(paths.secrets))) return {};
  return readJsonFile(paths.secrets);
}

export { ensurePrivateFile, ensureDir };
