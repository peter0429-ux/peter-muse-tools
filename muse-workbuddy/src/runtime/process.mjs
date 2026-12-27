export class ProcessError extends Error {
  constructor(message, code = "PROCESS_ERROR") {
    super(message);
    this.name = "ProcessError";
    this.code = code;
  }
}

/**
 * Run a child process without a shell. The caller is responsible for choosing
 * argv, environment, and working directory. On POSIX the child is started in
 * its own process group so cancellation can terminate the whole tree.
 *
 * child_process is imported lazily because some embedded Node runtimes
 * (including the DSH iOS runtime) make that module unavailable. The bridge
 * itself still works there for file-tool-only API providers; CLI providers and
 * the shell tool require a normal Node/Linux/Windows/macOS host.
 */
export async function runProcess({
  command,
  args = [],
  cwd,
  env = process.env,
  input,
  timeoutMs = 120_000,
  signal,
  maxOutputBytes = 4_000_000,
  detached = process.platform !== "win32",
  shell = false,
} = {}) {
  if (signal?.aborted) {
    throw signal.reason instanceof Error ? signal.reason : new ProcessError("Aborted", "ABORTED");
  }
  if (typeof command !== "string" || command.length === 0) {
    throw new ProcessError("command must be a non-empty string", "INVALID_COMMAND");
  }
  if (!Array.isArray(args) || args.some((arg) => typeof arg !== "string")) {
    throw new ProcessError("args must be an array of strings", "INVALID_ARGS");
  }
  let childProcess;
  try {
    childProcess = await import("node:child_process");
  } catch (error) {
    throw new ProcessError(
      `child_process is unavailable in this runtime: ${error.code ?? error.message}`,
      "CHILD_PROCESS_UNAVAILABLE",
    );
  }

  const startedAt = Date.now();
  let child;
  try {
    child = childProcess.spawn(command, args, {
      cwd,
      env,
      stdio: ["pipe", "pipe", "pipe"],
      detached,
      windowsHide: true,
      shell,
    });
  } catch (error) {
    throw new ProcessError(
      `Failed to start ${command}: ${error.code ?? error.message}`,
      error.code ?? "SPAWN_FAILED",
    );
  }

  return await new Promise((resolve, reject) => {
    const stdoutChunks = [];
    const stderrChunks = [];
    let stdoutBytes = 0;
    let stderrBytes = 0;
    let stdoutTruncated = false;
    let stderrTruncated = false;
    let timedOut = false;
    let aborted = false;
    let settled = false;
    let closeTimer;
    let killTimer;
    let settleTimer;

    const collect = (chunks, chunk, currentBytes, limit, markTruncated) => {
      const buffer = Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk);
      if (currentBytes >= limit) {
        markTruncated();
        return currentBytes;
      }
      const remaining = limit - currentBytes;
      if (buffer.length > remaining) {
        chunks.push(buffer.subarray(0, remaining));
        markTruncated();
        return limit;
      }
      chunks.push(buffer);
      return currentBytes + buffer.length;
    };

    const finish = (code, exitSignal, extra = {}) => {
      if (settled) return;
      settled = true;
      clearTimeout(closeTimer);
      clearTimeout(killTimer);
      clearTimeout(settleTimer);
      signal?.removeEventListener("abort", onAbort);
      resolve({
        code,
        signal: exitSignal,
        stdout: Buffer.concat(stdoutChunks).toString("utf8"),
        stderr: Buffer.concat(stderrChunks).toString("utf8"),
        stdoutTruncated,
        stderrTruncated,
        timedOut,
        aborted,
        ...extra,
        durationMs: Date.now() - startedAt,
      });
    };

    const terminate = () => {
      if (settled) return;
      const send = (sig) => {
        if (!child.pid) return;
        if (detached && process.platform !== "win32") {
          try {
            process.kill(-child.pid, sig);
            return;
          } catch (error) {
            if (error.code !== "ESRCH") {
              // Fall through to killing the direct child.
            }
          }
        }
        try {
          child.kill(sig);
        } catch {
          // The process may have already exited.
        }
      };
      send("SIGTERM");
      killTimer = setTimeout(() => {
        send("SIGKILL");
        // If a grandchild escaped the process group and holds pipes open, do
        // not let the bridge wait forever.
        settleTimer = setTimeout(() => {
          child.stdout?.destroy();
          child.stderr?.destroy();
          finish(null, "SIGKILL", { forced: true });
        }, 1_000);
      }, 2_000);
      settleTimer = undefined;
    };

    const onAbort = () => {
      aborted = true;
      terminate();
    };

    child.once("error", (error) => {
      if (settled) return;
      settled = true;
      clearTimeout(closeTimer);
      clearTimeout(killTimer);
      clearTimeout(settleTimer);
      signal?.removeEventListener("abort", onAbort);
      reject(
        new ProcessError(
          `Failed to start ${command}: ${error.code ?? error.message}`,
          error.code ?? "SPAWN_FAILED",
        ),
      );
    });
    child.stdout?.on("data", (chunk) => {
      stdoutBytes = collect(
        stdoutChunks,
        chunk,
        stdoutBytes,
        maxOutputBytes,
        () => (stdoutTruncated = true),
      );
    });
    child.stderr?.on("data", (chunk) => {
      stderrBytes = collect(
        stderrChunks,
        chunk,
        stderrBytes,
        Math.min(maxOutputBytes, 1_000_000),
        () => (stderrTruncated = true),
      );
    });
    child.once("close", (code, exitSignal) => finish(code, exitSignal));

    child.stdin?.on("error", () => {
      // EPIPE is expected when a CLI exits before consuming all input.
    });
    if (input !== undefined && input !== null) {
      child.stdin.end(String(input));
    } else {
      child.stdin.end();
    }

    if (timeoutMs > 0) {
      closeTimer = setTimeout(() => {
        timedOut = true;
        terminate();
      }, timeoutMs);
    }
    signal?.addEventListener("abort", onAbort, { once: true });
    if (signal?.aborted) onAbort();
  });
}

export function pickEnv(sourceEnv, names) {
  const out = {};
  for (const name of names) {
    const value = sourceEnv[name];
    if (typeof value === "string") out[name] = value;
  }
  return out;
}

export const BASE_CHILD_ENV_NAMES = Object.freeze([
  "PATH",
  "HOME",
  "USER",
  "LOGNAME",
  "SHELL",
  "LANG",
  "LC_ALL",
  "LC_CTYPE",
  "TZ",
  "TMPDIR",
  "SSL_CERT_FILE",
  "SSL_CERT_DIR",
  "HTTP_PROXY",
  "HTTPS_PROXY",
  "NO_PROXY",
  "ALL_PROXY",
  "http_proxy",
  "https_proxy",
  "no_proxy",
  "all_proxy",
  "XDG_CONFIG_HOME",
  "XDG_CACHE_HOME",
  "XDG_DATA_HOME",
]);

export const SHELL_ENV_NAMES = Object.freeze([
  "PATH",
  "SystemRoot",
  "ComSpec",
  "PATHEXT",
  "USERPROFILE",
  "APPDATA",
  "LOCALAPPDATA",
  "ProgramFiles",
  "ProgramFiles(x86)",
  "ProgramData",
  "HOMEDRIVE",
  "HOMEPATH",
  "USER",
  "LOGNAME",
  "LANG",
  "LC_ALL",
  "LC_CTYPE",
  "TZ",
  "TMPDIR",
  "SSL_CERT_FILE",
  "SSL_CERT_DIR",
  "HTTP_PROXY",
  "HTTPS_PROXY",
  "NO_PROXY",
  "ALL_PROXY",
  "http_proxy",
  "https_proxy",
  "no_proxy",
  "all_proxy",
]);
