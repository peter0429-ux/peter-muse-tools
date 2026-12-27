import { randomBytes } from "node:crypto";
import { promises as fs } from "node:fs";
import path from "node:path";
import { ensureDir } from "./fs.mjs";

export class LockError extends Error {
  constructor(message, code = "LOCK_TIMEOUT") {
    super(message);
    this.name = "LockError";
    this.code = code;
  }
}

function pidIsAlive(pid) {
  if (!Number.isInteger(pid) || pid <= 0) return false;
  try {
    process.kill(pid, 0);
    return true;
  } catch (error) {
    if (error.code === "ESRCH") return false;
    if (error.code === "EPERM") return true;
    return true;
  }
}

async function readLock(file) {
  try {
    const text = await fs.readFile(file, "utf8");
    const parsed = JSON.parse(text);
    return {
      pid: Number(parsed?.pid),
      token: typeof parsed?.token === "string" ? parsed.token : "",
      started_at: typeof parsed?.started_at === "string" ? parsed.started_at : "",
      host: typeof parsed?.host === "string" ? parsed.host : "",
    };
  } catch (error) {
    if (error.code === "ENOENT") return null;
    return { unreadable: true };
  }
}

const delay = (ms) => new Promise((resolve) => {
  const timer = setTimeout(resolve, ms);
  timer.unref?.();
});

/**
 * Cross-process advisory lock for one named resource in the connector home.
 * Token refresh rotates refresh tokens, so two processes must never refresh the
 * same account concurrently. The lock is best-effort and released in finally.
 */
export async function withFileLock({ home, name, timeoutMs = 60_000, staleMs = 600_000 }, fn) {
  if (typeof fn !== "function") throw new TypeError("withFileLock needs a function.");
  const locks = path.join(home, "locks");
  await ensureDir(locks, 0o700);
  const safeName = String(name).replace(/[^a-zA-Z0-9_.-]/g, "_").slice(0, 120) || "lock";
  const file = path.join(locks, `${safeName}.lock`);
  const token = randomBytes(16).toString("hex");
  const deadline = Date.now() + timeoutMs;

  for (;;) {
    try {
      const handle = await fs.open(file, "wx", 0o600);
      try {
        await handle.writeFile(
          `${JSON.stringify({
            pid: process.pid,
            token,
            started_at: new Date().toISOString(),
            host: process.env.HOSTNAME ?? "",
          })}\n`,
          "utf8",
        );
      } finally {
        await handle.close().catch(() => {});
      }
      break;
    } catch (error) {
      if (error.code !== "EEXIST") throw error;
      const current = await readLock(file);
      let remove = false;
      if (!current) {
        remove = true;
      } else if (current.unreadable) {
        remove = false;
      } else if (current.pid && current.pid !== process.pid && !pidIsAlive(current.pid)) {
        remove = true;
      } else {
        try {
          const stat = await fs.stat(file);
          if (Date.now() - stat.mtimeMs > staleMs) remove = true;
        } catch {
          remove = true;
        }
      }
      if (remove) {
        await fs.rm(file, { force: true }).catch(() => {});
        continue;
      }
      if (Date.now() >= deadline) {
        throw new LockError(
          `Another muse-workbuddy operation is holding ${safeName}.lock. Wait for it to finish, or remove the stale lock after confirming no other process is running.`,
        );
      }
      await delay(100);
    }
  }

  try {
    return await fn();
  } finally {
    const current = await readLock(file);
    if (current?.token === token) {
      await fs.rm(file, { force: true }).catch(() => {});
    }
  }
}

/**
 * Hold one service instance per connector home. Unlike withFileLock this lock is
 * held for the lifetime of the HTTP/stdio server; non-serving CLI commands do
 * not take it. The task manager and scheduler depend on being the only writer.
 */
export async function acquireServiceLock(home) {
  const file = path.join(home, "service.lock");
  await ensureDir(home, 0o700);
  const token = randomBytes(16).toString("hex");
  for (let attempt = 0; attempt < 3; attempt += 1) {
    try {
      const handle = await fs.open(file, "wx", 0o600);
      try {
        await handle.writeFile(
          `${JSON.stringify({
            pid: process.pid,
            token,
            started_at: new Date().toISOString(),
          })}\n`,
          "utf8",
        );
      } finally {
        await handle.close().catch(() => {});
      }
      let released = false;
      return async () => {
        if (released) return;
        released = true;
        const current = await readLock(file);
        if (current?.token === token) await fs.rm(file, { force: true }).catch(() => {});
      };
    } catch (error) {
      if (error.code !== "EEXIST") throw error;
      const current = await readLock(file);
      if (current?.pid && current.pid !== process.pid && pidIsAlive(current.pid)) {
        throw new LockError(
          `Another muse-workbuddy service process (pid ${current.pid}) is already using this home. Stop it first, or reuse its HTTP/MCP endpoint.`,
          "SERVICE_LOCKED",
        );
      }
      if (current?.pid === process.pid) {
        throw new LockError(
          "This process already holds the muse-workbuddy service lock.",
          "SERVICE_LOCKED",
        );
      }
      if (current?.unreadable) {
        try {
          const stat = await fs.stat(file);
          if (Date.now() - stat.mtimeMs < 10_000) {
            throw new LockError(
              "Another muse-workbuddy service is starting for this home. Wait a moment and try again.",
              "SERVICE_LOCKED",
            );
          }
        } catch (statError) {
          if (statError instanceof LockError) throw statError;
        }
      }
      await fs.rm(file, { force: true }).catch(() => {});
    }
  }
  throw new LockError("Could not acquire the muse-workbuddy service lock.", "SERVICE_LOCKED");
}
