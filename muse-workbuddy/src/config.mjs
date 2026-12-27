import { randomBytes } from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import {
  ensureDir,
  pathExists,
  readJsonFile,
  writeJsonAtomic,
} from "./util/fs.mjs";

export const CONFIG_VERSION = 1;
export const HOME_DIR_NAME = ".muse-workbuddy";
export const MIN_TOKEN_LENGTH = 16;
export const DEFAULT_HOST = "127.0.0.1";
export const DEFAULT_PORT = 8789;
export const TOKEN_ENV = "MUSE_WORKBUDDY_TOKEN";
export const READ_ONLY_ENV = "MUSE_WORKBUDDY_READ_ONLY";
export const AUTO_CHECKIN_ENV = "MUSE_WORKBUDDY_AUTO_CHECKIN";
export const CLI_COMMAND_ENV = "MUSE_WORKBUDDY_CLI_COMMAND";
export const CLI_SKIP_PERMISSIONS_ENV = "MUSE_WORKBUDDY_CLI_SKIP_PERMISSIONS";
export const SUBAGENT_MODE_ENV = "MUSE_WORKBUDDY_SUBAGENT_MODE";
export const SUBAGENT_MODEL_ENV = "MUSE_WORKBUDDY_MODEL";
export const CHECKIN_TIME_ENV = "MUSE_WORKBUDDY_CHECKIN_TIME";
export const CLIENT_VERSION_ENV = "MUSE_WORKBUDDY_CLIENT_VERSION";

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
 * Directories and files that the workspace file tools must never touch. The
 * file tools are not an OS sandbox (an opted-in shell command can still reach
 * the host), but they must not expose credentials by accident.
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
  ".workbuddy",
  ".workbuddy-ai",
  ".codebuddy",
  ".codebuddy-ai",
  ".codebuddy-mas",
]);

export class ConfigError extends Error {
  constructor(message, code = "CONFIG_ERROR") {
    super(message);
    this.name = "ConfigError";
    this.code = code;
  }
}

export function expandHome(raw, env = process.env) {
  if (typeof raw !== "string" || raw.trim() === "") return raw;
  const home = env.HOME || os.homedir();
  const value = raw.trim();
  if (value === "~") return home;
  if (value.startsWith("~/") || value.startsWith("~\\")) return path.join(home, value.slice(2));
  return value;
}

export function resolveHome(env = process.env) {
  const override = env.MUSE_WORKBUDDY_HOME;
  if (override && override.trim() !== "") return path.resolve(expandHome(override, env));
  return path.join(env.HOME || os.homedir(), HOME_DIR_NAME);
}

export function filesFor(home) {
  return {
    home,
    config: path.join(home, "config.json"),
    token: path.join(home, "token"),
    accounts: path.join(home, "accounts.json"),
    checkinLedger: path.join(home, "checkin-ledger.json"),
    tasks: path.join(home, "tasks"),
    workspaces: path.join(home, "workspaces"),
    locks: path.join(home, "locks"),
    lock: path.join(home, "service.lock"),
  };
}

/** Alias kept for the task-runtime modules adapted from muse-agent-bridge. */
export const bridgePaths = filesFor;

export function ensureHome(home) {
  fs.mkdirSync(home, { recursive: true, mode: 0o700 });
  try {
    fs.chmodSync(home, 0o700);
  } catch {
    // chmod is best-effort on filesystems that do not support POSIX modes.
  }
  return home;
}

export function generateToken() {
  return randomBytes(32).toString("base64url");
}

export function validateToken(token, label = TOKEN_ENV) {
  if (typeof token !== "string" || token.length < MIN_TOKEN_LENGTH) {
    throw new ConfigError(
      `${label} must be at least ${MIN_TOKEN_LENGTH} characters long.`,
      "INVALID_TOKEN",
    );
  }
  if (/\s/.test(token)) {
    throw new ConfigError(`${label} must not contain whitespace.`, "INVALID_TOKEN");
  }
  return token;
}

export function writeToken(home, token = generateToken()) {
  validateToken(token);
  const file = filesFor(home).token;
  ensureHome(home);
  fs.writeFileSync(file, `${token}\n`, { mode: 0o600 });
  try {
    fs.chmodSync(file, 0o600);
  } catch {
    // Best-effort.
  }
  return file;
}

/** Read the HTTP access token. MUSE_WORKBUDDY_TOKEN wins over the stored token. */
export function readToken({ home, env = process.env } = {}) {
  const resolvedHome = home || resolveHome(env);
  const fromEnv = env[TOKEN_ENV]?.trim();
  if (fromEnv) {
    return {
      token: validateToken(fromEnv, TOKEN_ENV),
      source: "env",
      path: filesFor(resolvedHome).token,
    };
  }
  const file = filesFor(resolvedHome).token;
  let raw;
  try {
    raw = fs.readFileSync(file, "utf8");
  } catch {
    throw new ConfigError(
      `No access token found at ${file}. Run "muse-workbuddy init" first, or set ${TOKEN_ENV}.`,
      "TOKEN_MISSING",
    );
  }
  return { token: validateToken(raw.trim(), file), source: "file", path: file };
}

export function ensureToken({ home, env = process.env } = {}) {
  const resolvedHome = home || resolveHome(env);
  let current;
  try {
    current = readToken({ home: resolvedHome, env });
  } catch (error) {
    if (error?.code !== "TOKEN_MISSING") throw error;
    const file = writeToken(resolvedHome);
    return { token: fs.readFileSync(file, "utf8").trim(), source: "file", path: file, created: true };
  }
  return { ...current, created: false };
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
    if (!allowed.has(key)) throw new ConfigError(`${label}: unknown field "${key}".`);
  }
}

function nonEmptyString(value, label) {
  if (typeof value !== "string" || value.trim() === "") {
    throw new ConfigError(`${label} must be a non-empty string.`);
  }
  return value;
}

function validateStringArray(value, label) {
  if (value === undefined) return undefined;
  if (!Array.isArray(value) || value.some((item) => typeof item !== "string" || item.length === 0)) {
    throw new ConfigError(`${label} must be an array of non-empty strings.`);
  }
  return [...value];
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

export function parseClock(value, label) {
  if (typeof value !== "string") throw new ConfigError(`${label} must be a HH:MM string.`);
  const match = /^([01]?\d|2[0-3]):([0-5]\d)$/.exec(value.trim());
  if (!match) throw new ConfigError(`${label} must be a 24-hour time like "09:05".`);
  return `${String(Number(match[1])).padStart(2, "0")}:${match[2]}`;
}

const CONFIG_KEYS = new Set(["version", "server", "limits", "workspace", "checkin", "subagent"]);
const SERVER_KEYS = new Set(["host", "port"]);
const WORKSPACE_KEYS = new Set(["allowedRoots", "denyPaths", "default", "snapshot", "ignoreDirs"]);
const LIMIT_KEYS = new Set(Object.keys(LIMIT_DEFAULTS));
const CHECKIN_KEYS = new Set(["auto", "time", "retryTime", "concurrency"]);
const SUBAGENT_KEYS = new Set(["mode", "model", "tools", "systemPrompt", "cli", "api"]);
const CLI_KEYS = new Set([
  "command",
  "args",
  "env",
  "timeoutSeconds",
  "skipPermissions",
  "resultFormat",
]);
const API_KEYS = new Set(["idleTimeoutMs", "maxOutputTokens", "reasoningEffort"]);

export function normalizeLimits(raw) {
  if (raw === undefined) raw = {};
  assertPlainObject(raw, "limits");
  assertKnownKeys(raw, LIMIT_KEYS, "limits");
  const out = { ...LIMIT_DEFAULTS };
  for (const [key, value] of Object.entries(raw)) {
    const numeric = Number(value);
    if (!Number.isFinite(numeric)) throw new ConfigError(`limits.${key} must be a number.`);
    if (
      key === "maxConcurrentTasks" ||
      key === "maxSteps" ||
      key === "maxStoredTasks" ||
      key === "snapshotMaxFiles" ||
      key === "maxSearchFiles"
    ) {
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
    } else if (numeric < 1) {
      throw new ConfigError(`limits.${key} must be positive.`);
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

function normalizeWorkspace(raw, { osHome = os.homedir(), bridgeHome } = {}) {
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
  };
}

export function defaultDenyPaths({ bridgeHome, osHome = os.homedir() }) {
  const paths = filesFor(bridgeHome);
  const osDeny = DEFAULT_DENY_RELATIVE.map((relative) =>
    path.join(osHome, ...relative.split("/")),
  );
  return [
    ...osDeny,
    paths.config,
    paths.token,
    paths.accounts,
    paths.checkinLedger,
    paths.tasks,
    paths.locks,
    paths.lock,
  ].map((item) => path.normalize(item));
}

function normalizeCheckin(raw, env = process.env) {
  if (raw === undefined) raw = {};
  assertPlainObject(raw, "checkin");
  assertKnownKeys(raw, CHECKIN_KEYS, "checkin");
  let auto = raw.auto ?? true;
  if (typeof auto !== "boolean") throw new ConfigError("checkin.auto must be a boolean.");
  if (typeof env[AUTO_CHECKIN_ENV] === "string") {
    const value = env[AUTO_CHECKIN_ENV].trim().toLowerCase();
    if (["0", "false", "off", "no"].includes(value)) auto = false;
    if (["1", "true", "on", "yes"].includes(value)) auto = true;
  }
  let time = parseClock(raw.time ?? "09:05", "checkin.time");
  if (typeof env[CHECKIN_TIME_ENV] === "string" && env[CHECKIN_TIME_ENV].trim() !== "") {
    time = parseClock(env[CHECKIN_TIME_ENV], "checkin.time");
  }
  let retryTime = null;
  if (raw.retryTime !== undefined && raw.retryTime !== null) {
    retryTime = parseClock(raw.retryTime, "checkin.retryTime");
  } else if (raw.retryTime === undefined) {
    retryTime = "20:05";
  }
  const concurrency = raw.concurrency === undefined ? 2 : Number(raw.concurrency);
  if (!Number.isInteger(concurrency) || concurrency < 1 || concurrency > 10) {
    throw new ConfigError("checkin.concurrency must be an integer between 1 and 10.");
  }
  return { auto, time, retryTime, concurrency };
}

function normalizeSubagent(raw, env = process.env) {
  if (raw === undefined) raw = {};
  assertPlainObject(raw, "subagent");
  assertKnownKeys(raw, SUBAGENT_KEYS, "subagent");
  let mode = raw.mode ?? "api";
  if (typeof env[SUBAGENT_MODE_ENV] === "string" && env[SUBAGENT_MODE_ENV].trim() !== "") mode = env[SUBAGENT_MODE_ENV];
  if (typeof mode !== "string") throw new ConfigError("subagent.mode must be a string.");
  mode = mode.trim().toLowerCase();
  if (!["api", "cli"].includes(mode)) {
    throw new ConfigError('subagent.mode must be "api" or "cli".');
  }
  let model = raw.model ?? "auto";
  if (typeof env[SUBAGENT_MODEL_ENV] === "string" && env[SUBAGENT_MODEL_ENV].trim() !== "") model = env[SUBAGENT_MODEL_ENV];
  if (model === null || model === "") model = "auto";
  if (typeof model !== "string" || model.trim() === "") {
    throw new ConfigError("subagent.model must be a non-empty string or null.");
  }
  model = model.trim();
  let tools = raw.tools === undefined ? ["files"] : validateStringArray(raw.tools, "subagent.tools");
  tools = [...new Set(tools)];
  for (const tool of tools) {
    if (!["files", "shell"].includes(tool)) {
      throw new ConfigError('subagent.tools supports only "files" and "shell".');
    }
  }
  let systemPrompt = raw.systemPrompt ?? "";
  if (typeof systemPrompt !== "string") throw new ConfigError("subagent.systemPrompt must be a string.");

  const cliRaw = raw.cli === undefined ? {} : raw.cli;
  assertPlainObject(cliRaw, "subagent.cli");
  assertKnownKeys(cliRaw, CLI_KEYS, "subagent.cli");
  let command = cliRaw.command ?? "auto";
  if (typeof env[CLI_COMMAND_ENV] === "string" && env[CLI_COMMAND_ENV].trim() !== "") command = env[CLI_COMMAND_ENV];
  if (typeof command !== "string" || command.trim() === "") {
    throw new ConfigError("subagent.cli.command must be a non-empty string or \"auto\".");
  }
  command = command.trim();
  const args = validateStringArray(cliRaw.args, "subagent.cli.args") ?? [];
  const envMap = validateStringMap(cliRaw.env, "subagent.cli.env") ?? {};
  let timeoutSeconds = cliRaw.timeoutSeconds === undefined ? 1200 : Number(cliRaw.timeoutSeconds);
  if (!Number.isFinite(timeoutSeconds) || timeoutSeconds < 1 || timeoutSeconds > 86400) {
    throw new ConfigError("subagent.cli.timeoutSeconds must be between 1 and 86400.");
  }
  let skipPermissions = cliRaw.skipPermissions ?? true;
  if (typeof skipPermissions !== "boolean") {
    throw new ConfigError("subagent.cli.skipPermissions must be a boolean.");
  }
  if (typeof env[CLI_SKIP_PERMISSIONS_ENV] === "string") {
    const value = env[CLI_SKIP_PERMISSIONS_ENV].trim().toLowerCase();
    if (["0", "false", "off", "no"].includes(value)) skipPermissions = false;
    if (["1", "true", "on", "yes"].includes(value)) skipPermissions = true;
  }
  const resultFormat = cliRaw.resultFormat ?? "json";
  if (!["json", "text"].includes(resultFormat)) {
    throw new ConfigError('subagent.cli.resultFormat must be "json" or "text".');
  }

  const apiRaw = raw.api === undefined ? {} : raw.api;
  assertPlainObject(apiRaw, "subagent.api");
  assertKnownKeys(apiRaw, API_KEYS, "subagent.api");
  const idleTimeoutMs = apiRaw.idleTimeoutMs === undefined ? 120000 : Number(apiRaw.idleTimeoutMs);
  if (!Number.isFinite(idleTimeoutMs) || idleTimeoutMs < 5000 || idleTimeoutMs > 30 * 60_000) {
    throw new ConfigError("subagent.api.idleTimeoutMs must be between 5000 and 1800000.");
  }
  let maxOutputTokens = null;
  if (apiRaw.maxOutputTokens !== undefined && apiRaw.maxOutputTokens !== null) {
    maxOutputTokens = Number(apiRaw.maxOutputTokens);
    if (!Number.isInteger(maxOutputTokens) || maxOutputTokens < 1 || maxOutputTokens > 1_000_000) {
      throw new ConfigError("subagent.api.maxOutputTokens must be a positive integer or null.");
    }
  }
  let reasoningEffort = null;
  if (apiRaw.reasoningEffort !== undefined && apiRaw.reasoningEffort !== null) {
    if (typeof apiRaw.reasoningEffort !== "string" || apiRaw.reasoningEffort.trim() === "") {
      throw new ConfigError("subagent.api.reasoningEffort must be a non-empty string or null.");
    }
    reasoningEffort = apiRaw.reasoningEffort.trim();
  }

  return {
    mode,
    model,
    tools,
    systemPrompt,
    cli: {
      command,
      args,
      env: envMap,
      timeoutSeconds,
      skipPermissions,
      resultFormat,
    },
    api: {
      idleTimeoutMs,
      maxOutputTokens,
      reasoningEffort,
    },
  };
}

export function normalizeConfig(raw, { bridgeHome, osHome = os.homedir(), env = process.env } = {}) {
  assertPlainObject(raw, "config");
  assertKnownKeys(raw, CONFIG_KEYS, "config");
  if (raw.version !== CONFIG_VERSION) {
    throw new ConfigError(
      `config.version must be ${CONFIG_VERSION}; run "muse-workbuddy init" for a new config.`,
    );
  }
  let server = { host: DEFAULT_HOST, port: DEFAULT_PORT };
  if (raw.server !== undefined) {
    assertPlainObject(raw.server, "server");
    assertKnownKeys(raw.server, SERVER_KEYS, "server");
    if (raw.server.host !== undefined) {
      server.host = nonEmptyString(raw.server.host, "server.host");
    }
    if (raw.server.port !== undefined) {
      const port = Number(raw.server.port);
      if (!Number.isInteger(port) || port < 0 || port > 65535) {
        throw new ConfigError("server.port must be an integer between 0 and 65535.");
      }
      server.port = port;
    }
  }
  return {
    version: CONFIG_VERSION,
    server,
    limits: normalizeLimits(raw.limits),
    workspace: normalizeWorkspace(raw.workspace, { osHome, bridgeHome }),
    checkin: normalizeCheckin(raw.checkin, env),
    subagent: normalizeSubagent(raw.subagent, env),
  };
}

export function createStarterConfig({
  bridgeHome,
  osHome = os.homedir(),
  allowedRoots,
  env = process.env,
} = {}) {
  const roots = allowedRoots && allowedRoots.length > 0 ? allowedRoots : ["~/workspace"];
  return {
    version: CONFIG_VERSION,
    server: {
      host: DEFAULT_HOST,
      port: DEFAULT_PORT,
    },
    limits: {},
    workspace: {
      allowedRoots: roots,
      denyPaths: [],
      snapshot: true,
    },
    checkin: {
      auto: true,
      time: "09:05",
      retryTime: "20:05",
      concurrency: 2,
    },
    subagent: {
      mode: "api",
      model: "auto",
      tools: ["files"],
      cli: {
        command: "auto",
        args: [],
        env: {},
        timeoutSeconds: 1200,
        skipPermissions: true,
        resultFormat: "json",
      },
      api: {},
    },
  };
}

export async function rawConfigExists(home) {
  return pathExists(filesFor(home).config);
}

export async function readRawConfig(home) {
  const file = filesFor(home).config;
  if (!(await pathExists(file))) {
    throw new ConfigError(
      `No config found at ${file}. Run "muse-workbuddy init" first.`,
      "CONFIG_MISSING",
    );
  }
  return readJsonFile(file);
}

export async function loadConfig(home, { env = process.env, osHome = os.homedir() } = {}) {
  const raw = await readRawConfig(home);
  return normalizeConfig(raw, { bridgeHome: home, osHome, env });
}

export async function writeConfig(home, raw, { env = process.env, osHome = os.homedir() } = {}) {
  normalizeConfig(raw, { bridgeHome: home, osHome, env });
  await ensureDir(home, 0o700);
  await writeJsonAtomic(filesFor(home).config, raw, 0o600);
}

export async function ensureConfig(home, { env = process.env, osHome = os.homedir(), allowedRoots } = {}) {
  if (await rawConfigExists(home)) {
    return { config: await loadConfig(home, { env, osHome }), created: false };
  }
  const raw = createStarterConfig({ bridgeHome: home, osHome, allowedRoots, env });
  await writeConfig(home, raw, { env, osHome });
  return { config: normalizeConfig(raw, { bridgeHome: home, osHome, env }), created: true };
}

export function isTruthy(value) {
  if (typeof value !== "string") return false;
  return ["1", "true", "yes", "on"].includes(value.trim().toLowerCase());
}

export function readTimeout(value, fallback, label = "port") {
  const numeric = Number(value ?? fallback);
  if (!Number.isInteger(numeric) || numeric < 1 || numeric > 65535) {
    throw new ConfigError(`${label} must be an integer between 1 and 65535.`);
  }
  return numeric;
}
