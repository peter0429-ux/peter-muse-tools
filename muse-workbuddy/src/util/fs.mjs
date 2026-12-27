import { randomBytes } from "node:crypto";
import { promises as fs, constants as fsConstants } from "node:fs";
import path from "node:path";

export async function ensureDir(dir, mode = 0o700) {
  await fs.mkdir(dir, { recursive: true, mode });
  try {
    await fs.chmod(dir, mode);
  } catch (error) {
    if (process.platform !== "win32") throw error;
  }
}

export async function ensurePrivateFile(file, mode = 0o600) {
  try {
    await fs.chmod(file, mode);
  } catch (error) {
    if (error.code !== "ENOENT" && process.platform !== "win32") throw error;
  }
}

export async function pathExists(file) {
  try {
    await fs.access(file, fsConstants.F_OK);
    return true;
  } catch {
    return false;
  }
}

export async function readJsonFile(file) {
  const text = await fs.readFile(file, "utf8");
  try {
    return JSON.parse(text);
  } catch (error) {
    error.message = `${file}: invalid JSON (${error.message})`;
    throw error;
  }
}

/**
 * Write JSON atomically. The temporary file is created with the same restrictive
 * mode as the destination so secrets are never briefly world-readable.
 */
export async function writeJsonAtomic(file, value, mode = 0o600) {
  const dir = path.dirname(file);
  await ensureDir(dir);
  const tmp = path.join(
    dir,
    `.${path.basename(file)}.${process.pid}.${randomBytes(6).toString("hex")}.tmp`,
  );
  const text = `${JSON.stringify(value, null, 2)}\n`;
  let handle;
  try {
    handle = await fs.open(tmp, "wx", mode);
    await handle.writeFile(text, "utf8");
    await handle.chmod(mode).catch(() => {});
    await handle.close();
    handle = undefined;
    await fs.rename(tmp, file);
    await ensurePrivateFile(file, mode);
  } catch (error) {
    if (handle) await handle.close().catch(() => {});
    await fs.rm(tmp, { force: true }).catch(() => {});
    throw error;
  }
}

export async function removeFileQuietly(file) {
  await fs.rm(file, { force: true }).catch(() => {});
}

export function sleep(ms, signal) {
  if (signal?.aborted) {
    return Promise.reject(signal.reason ?? new Error("Aborted"));
  }
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => {
      signal?.removeEventListener("abort", onAbort);
      resolve();
    }, ms);
    const onAbort = () => {
      clearTimeout(timer);
      reject(signal.reason ?? new Error("Aborted"));
    };
    signal?.addEventListener("abort", onAbort, { once: true });
  });
}

export function formatDuration(ms) {
  if (!Number.isFinite(ms)) return "unknown";
  if (ms < 1000) return `${Math.round(ms)}ms`;
  const seconds = ms / 1000;
  if (seconds < 60) return `${seconds.toFixed(1)}s`;
  const minutes = Math.floor(seconds / 60);
  const rest = Math.round(seconds % 60);
  return `${minutes}m ${rest}s`;
}
