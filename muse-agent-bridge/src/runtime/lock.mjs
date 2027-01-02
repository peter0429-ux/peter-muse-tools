import { promises as fs, readFileSync } from "node:fs";
import { bridgePaths } from "../config.mjs";
import { ensureDir, pathExists } from "../util/fs.mjs";

export class LockError extends Error {
  constructor(message) {
    super(message);
    this.name = "LockError";
    this.code = "BRIDGE_LOCKED";
  }
}

function pidIsAlive(pid) {
  if (!Number.isInteger(pid) || pid <= 0) return false;
  try {
    process.kill(pid, 0);
  } catch (error) {
    if (error.code === "ESRCH") return false;
    // EPERM only means the pid exists but is not ours to signal; it may be
    // an unrelated process that reused the pid after a reboot. Fall through
    // to the cmdline check below instead of treating the lock as held.
    if (error.code !== "EPERM") return true;
  }
  // The pid may have been reused by an unrelated process after the bridge
  // died without releasing its lock. On Linux, verify the process really is
  // the bridge before treating the lock as held; if the cmdline cannot be
  // read, stay conservative and treat it as alive.
  if (pid === process.pid) return true;
  try {
    const cmdline = readFileSync(`/proc/${pid}/cmdline`, "utf8");
    if (cmdline && !cmdline.includes("muse-agents")) return false;
  } catch {
    // No /proc (non-Linux) or process vanished mid-check: keep alive verdict.
  }
  return true;
}

async function readLock(file) {
  try {
    const text = await fs.readFile(file, "utf8");
    const parsed = JSON.parse(text);
    return { pid: parsed?.pid, started_at: parsed?.started_at };
  } catch (error) {
    if (error.code === "ENOENT") return null;
    return { unreadable: true };
  }
}

/**
 * Only one process may manage jobs for a bridge home. Serve and `run` take
 * this lock; read-only commands and provider/key configuration do not.
 */
export async function acquireBridgeLock(home) {
  const path = bridgePaths(home).lock;
  await ensureDir(bridgePaths(home).home, 0o700);
  for (let attempt = 0; attempt < 3; attempt += 1) {
    try {
      const handle = await fs.open(path, "wx", 0o600);
      try {
        await handle.writeFile(
          `${JSON.stringify({ pid: process.pid, started_at: new Date().toISOString() })}\n`,
          "utf8",
        );
      } finally {
        await handle.close().catch(() => {});
      }
      let released = false;
      return async () => {
        if (released) return;
        released = true;
        const current = await readLock(path);
        if (current?.pid === process.pid) {
          await fs.rm(path, { force: true }).catch(() => {});
        }
      };
    } catch (error) {
      if (error.code !== "EEXIST") throw error;
      const current = await readLock(path);
      if (!current) continue;
      if (current.pid && pidIsAlive(current.pid)) {
        throw new LockError(
          `Another bridge process (pid ${current.pid}) is already managing this home. Stop it first, or use its HTTP/MCP endpoint.`,
        );
      }
      if (!current.pid) {
        if (await pathExists(path)) {
          let fresh = false;
          try {
            const stat = await fs.stat(path);
            fresh = Date.now() - stat.mtimeMs < 10_000;
          } catch {
            fresh = false;
          }
          if (fresh) {
            throw new LockError(
              "Another bridge process is starting for this home. Wait a moment and try again.",
            );
          }
        }
      }
      await fs.rm(path, { force: true }).catch(() => {});
    }
  }
  throw new LockError("Could not acquire the bridge lock after several attempts.");
}
