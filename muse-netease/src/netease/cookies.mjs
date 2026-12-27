/**
 * Login cookie parsing and persistence.
 *
 * Priority:
 *   1. Environment variables MUSE_NETEASE_COOKIE or NETEASE_COOKIE
 *      (full cookie string, or a bare MUSIC_U value)
 *   2. Cookie file written by the QR login flow (default ~/.muse-netease/cookie.json)
 */
import fs from "node:fs";
import path from "node:path";

const COOKIE_ENV_NAMES = ["MUSE_NETEASE_COOKIE", "NETEASE_COOKIE"];

export function parseCookieString(raw) {
  const jar = {};
  const text = String(raw ?? "").trim();
  if (!text) return jar;

  // A bare value without "=" is treated as MUSIC_U.
  if (!text.includes("=")) {
    jar.MUSIC_U = text;
    return jar;
  }

  for (const part of text.split(/;\s*/)) {
    const index = part.indexOf("=");
    if (index <= 0) continue;
    const key = part.slice(0, index).trim();
    const value = part.slice(index + 1).trim();
    if (key) jar[key] = value;
  }
  return jar;
}

/** Parse Set-Cookie headers, ignoring attributes and deleted cookies. */
export function parseSetCookie(headers) {
  const jar = {};
  for (const header of Array.isArray(headers) ? headers : [headers]) {
    if (typeof header !== "string") continue;
    const first = header.split(";")[0];
    const index = first.indexOf("=");
    if (index <= 0) continue;
    const key = first.slice(0, index).trim();
    const value = first.slice(index + 1).trim();
    if (/max-age=0\b/i.test(header) || value === "" || value === "deleted") continue;
    if (!key) continue;
    jar[key] = value;
  }
  return jar;
}

export function serializeCookie(jar) {
  return Object.entries(jar)
    .filter(([key, value]) => key && value !== undefined && value !== null && value !== "")
    .map(([key, value]) => `${key}=${value}`)
    .join("; ");
}

function cookiePathFrom(options = {}) {
  if (options.file) return options.file;
  if (options.home) return path.join(options.home, "cookie.json");
  throw new Error("cookie path not provided");
}

export function loadInitialCookie({ file, home, env = process.env } = {}) {
  for (const name of COOKIE_ENV_NAMES) {
    const raw = env[name]?.trim();
    // Some MCP clients forward unset template values verbatim. Ignore those.
    if (raw && !raw.startsWith("${")) {
      return { jar: parseCookieString(raw), source: "env", envName: name };
    }
  }

  const cookieFile = file || cookiePathFrom({ home });
  try {
    const saved = JSON.parse(fs.readFileSync(cookieFile, "utf8"));
    if (saved && typeof saved === "object" && typeof saved.cookie === "string") {
      const jar = parseCookieString(saved.cookie);
      if (Object.keys(jar).length > 0) return { jar, source: "file", file: cookieFile };
    }
  } catch {
    // No cookie file, unreadable file, or invalid JSON: treat as logged out.
  }
  return { jar: {}, source: "none", file: cookieFile };
}

export function saveCookie(jar, { file, home } = {}) {
  const target = file || cookiePathFrom({ home });
  const directory = path.dirname(target);
  fs.mkdirSync(directory, { recursive: true, mode: 0o700 });
  const temporary = `${target}.${process.pid}.tmp`;
  const payload = JSON.stringify(
    {
      cookie: serializeCookie(jar),
      savedAt: new Date().toISOString(),
    },
    null,
    2,
  );
  fs.writeFileSync(temporary, `${payload}\n`, { mode: 0o600 });
  fs.renameSync(temporary, target);
  try {
    fs.chmodSync(directory, 0o700);
    fs.chmodSync(target, 0o600);
  } catch {
    // Best-effort on filesystems without POSIX permissions.
  }
  return target;
}

export function deleteSavedCookie({ file, home } = {}) {
  const target = file || cookiePathFrom({ home });
  try {
    fs.rmSync(target, { force: true });
  } catch {
    // Best-effort.
  }
}

export function cookieEnvironmentName(env = process.env) {
  for (const name of COOKIE_ENV_NAMES) {
    if (env[name]?.trim()) return name;
  }
  return null;
}

export { COOKIE_ENV_NAMES };
