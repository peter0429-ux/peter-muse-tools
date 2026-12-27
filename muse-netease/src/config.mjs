import { randomBytes } from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

export const MIN_TOKEN_LENGTH = 16;
export const DEFAULT_HOST = "127.0.0.1";
export const DEFAULT_PORT = 8788;
export const TOKEN_ENV = "MUSE_NETEASE_TOKEN";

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
  const override = env.MUSE_NETEASE_HOME;
  if (override && override.trim() !== "") return path.resolve(expandHome(override, env));
  return path.join(env.HOME || os.homedir(), ".muse-netease");
}

export function filesFor(home) {
  return {
    home,
    token: path.join(home, "token"),
    cookie: path.join(home, "cookie.json"),
    qrImage: path.join(home, "login-qr.png"),
  };
}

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

export function validateToken(token, label = "MUSE_NETEASE_TOKEN") {
  if (typeof token !== "string" || token.length < MIN_TOKEN_LENGTH) {
    throw new ConfigError(`${label} must be at least ${MIN_TOKEN_LENGTH} characters long.`, "INVALID_TOKEN");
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

/**
 * Read the HTTP access token. Environment variables win over the stored token,
 * matching the behavior of the existing Muse bridge.
 */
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
      `No access token found at ${file}. Run "muse-netease init" first, or set ${TOKEN_ENV}.`,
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
