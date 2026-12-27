import readline from "node:readline";

function parseError() {
  return {
    jsonrpc: "2.0",
    id: null,
    error: { code: -32700, message: "Parse error" },
  };
}

/**
 * Serve MCP over newline-delimited JSON-RPC on stdin/stdout. Nothing except
 * protocol messages is written to stdout; diagnostics belong on stderr.
 */
export function runStdioServer({ protocol, input, output, logger = null, onEnd = null } = {}) {
  const rl = readline.createInterface({
    input,
    crlfDelay: Infinity,
    terminal: false,
  });
  let ended = false;
  let resolveDone;
  const done = new Promise((resolve) => {
    resolveDone = resolve;
  });
  const inflight = new Set();

  const send = (message) =>
    new Promise((resolve, reject) => {
      if (message === null || message === undefined) {
        resolve();
        return;
      }
      const line = `${JSON.stringify(message)}\n`;
      output.write(line, (error) => {
        if (error) reject(error);
        else resolve();
      });
    });

  const processLine = async (line) => {
    const trimmed = line.trim();
    if (trimmed === "") return;
    let payload;
    try {
      payload = JSON.parse(trimmed);
    } catch {
      await send(parseError());
      return;
    }
    try {
      const response = await protocol.handlePayload(payload);
      if (response !== null && response !== undefined) {
        await send(response);
      }
    } catch (error) {
      if (logger) logger.error("MCP stdio request failed", { error: error.message });
      if (payload && !Array.isArray(payload) && !Object.prototype.hasOwnProperty.call(payload, "id")) {
        return;
      }
      const id = Array.isArray(payload) ? null : payload?.id ?? null;
      await send({
        jsonrpc: "2.0",
        id,
        error: { code: -32603, message: "Internal error" },
      });
    }
  };

  rl.on("line", (line) => {
    const job = processLine(line)
      .catch((error) => {
        if (logger) logger.warn("MCP stdio write failed", { error: error.message });
      })
      .finally(() => {
        inflight.delete(job);
      });
    inflight.add(job);
  });

  rl.on("close", async () => {
    if (ended) return;
    ended = true;
    if (typeof onEnd === "function") {
      try {
        await onEnd();
      } catch (error) {
        if (logger) logger.warn("stdio onEnd handler failed", { error: error.message });
      }
    }
    await Promise.allSettled([...inflight]);
    resolveDone();
  });

  return {
    readline: rl,
    done,
    closed: done,
    whenIdle: () => Promise.allSettled([...inflight]),
    close: () => rl.close(),
  };
}
