/** MCP over stdio: newline-delimited JSON-RPC on stdin/stdout. */
import { createInterface } from "node:readline";

function writeMessage(message) {
  process.stdout.write(`${JSON.stringify(message)}\n`);
}

export function runStdioServer({ protocol, logger = null } = {}) {
  const input = createInterface({ input: process.stdin, crlfDelay: Infinity });

  async function handleLine(line) {
    const trimmed = line.trim();
    if (trimmed === "") return;
    let payload;
    try {
      payload = JSON.parse(trimmed);
    } catch {
      writeMessage({
        jsonrpc: "2.0",
        id: null,
        error: { code: -32700, message: "Parse error" },
      });
      return;
    }

    let response;
    try {
      response = await protocol.handlePayload(payload);
    } catch (error) {
      if (logger) logger.error("MCP stdio request failed", { error: error?.message });
      response = {
        jsonrpc: "2.0",
        id: payload && !Array.isArray(payload) ? payload.id ?? null : null,
        error: { code: -32603, message: "Internal error" },
      };
    }
    if (response !== null && response !== undefined) writeMessage(response);
  }

  input.on("line", (line) => {
    void handleLine(line);
  });

  return new Promise((resolve) => {
    input.on("close", () => {
      // Let the event loop drain any in-flight request before exiting naturally.
      resolve();
    });
  });
}
