import crypto from "node:crypto";
import http from "node:http";
import { VERSION } from "../version.mjs";
import { buildOpenApiSpec } from "./openapi.mjs";

class HttpError extends Error {
  constructor(status, code, message) {
    super(message);
    this.status = status;
    this.code = code;
  }
}

function hashToken(token) {
  return crypto.createHash("sha256").update(token, "utf8").digest();
}

function sendJson(res, status, payload, headers = {}) {
  if (res.writableEnded || res.destroyed) return;
  const body = JSON.stringify(payload);
  res.writeHead(status, {
    "Content-Type": "application/json; charset=utf-8",
    "Content-Length": Buffer.byteLength(body),
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    ...headers,
  });
  res.end(body);
}

function sendError(res, status, message, code = "HTTP_ERROR", headers = {}) {
  sendJson(
    res,
    status,
    { ok: false, error: { message, code } },
    headers,
  );
}

function sendNoContent(res, status = 204) {
  if (res.writableEnded || res.destroyed) return;
  res.writeHead(status, { "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff" });
  res.end();
}

function readBody(req, limitBytes) {
  return new Promise((resolve, reject) => {
    const chunks = [];
    let size = 0;
    let tooLarge = false;
    req.on("data", (chunk) => {
      size += chunk.length;
      if (size > limitBytes) {
        tooLarge = true;
        chunks.length = 0;
        return;
      }
      if (!tooLarge) chunks.push(chunk);
    });
    req.on("end", () => {
      if (tooLarge) {
        reject(new HttpError(413, "BODY_TOO_LARGE", `Request body exceeds ${limitBytes} bytes.`));
      } else {
        resolve(Buffer.concat(chunks).toString("utf8"));
      }
    });
    req.on("error", (error) => reject(error));
    req.on("aborted", () => reject(new HttpError(400, "REQUEST_ABORTED", "Request was aborted.")));
  });
}

function parseJsonBody(text) {
  if (!text || text.trim() === "") {
    throw new HttpError(400, "INVALID_JSON", "Request body must be valid JSON.");
  }
  try {
    return JSON.parse(text);
  } catch {
    throw new HttpError(400, "INVALID_JSON", "Request body must be valid JSON.");
  }
}

function optionalInteger(value, { label, min, max, defaultValue }) {
  if (value === undefined || value === null || value === "") return defaultValue;
  if (typeof value !== "number" && typeof value !== "string") {
    throw new HttpError(400, "INVALID_ARGUMENT", `${label} must be an integer.`);
  }
  const number = typeof value === "string" ? Number(value) : value;
  if (!Number.isInteger(number)) {
    throw new HttpError(400, "INVALID_ARGUMENT", `${label} must be an integer.`);
  }
  if (number < min) throw new HttpError(400, "INVALID_ARGUMENT", `${label} must be >= ${min}.`);
  if (number > max) throw new HttpError(400, "INVALID_ARGUMENT", `${label} must be <= ${max}.`);
  return number;
}

function optionalBoolean(value, label) {
  if (value === undefined || value === null) return undefined;
  if (typeof value !== "boolean") {
    throw new HttpError(400, "INVALID_ARGUMENT", `${label} must be a boolean.`);
  }
  return value;
}

function optionalStringField(value, label) {
  if (value === undefined || value === null) return null;
  if (typeof value !== "string") {
    throw new HttpError(400, "INVALID_ARGUMENT", `${label} must be a string.`);
  }
  return value;
}

function statusForError(error) {
  if (!error) return 500;
  if (error instanceof HttpError) return error.status;
  if (error.code === "TASK_NOT_FOUND") return 404;
  if (error.code === "TASK_SHUTDOWN") return 503;
  if (
    error.name === "TaskInputError" ||
    error.name === "WorkspaceError" ||
    error.name === "ProviderError" ||
    error.name === "ProviderSetupError"
  ) {
    return 400;
  }
  if (
    typeof error.code === "string" &&
    (error.code.startsWith("INVALID_") ||
      error.code.startsWith("TASK_") ||
      error.code.startsWith("PROVIDER_") ||
      error.code.startsWith("WORKSPACE_") ||
      error.code.startsWith("SHELL_"))
  ) {
    return 400;
  }
  return 500;
}

function errorCodeFor(error) {
  return typeof error?.code === "string" ? error.code : "INTERNAL_ERROR";
}

/**
 * Start the MCP Streamable HTTP endpoint (/mcp) and a small REST API (/v1/*).
 * Authentication is a static bearer token; TLS is expected to be terminated by
 * a reverse proxy or tunnel in front of this server.
 */
export async function startHttpServer({
  protocol,
  manager,
  registry,
  config,
  token,
  host = "127.0.0.1",
  port = 8787,
  logger = null,
  maxBodyBytes = 2 * 1024 * 1024,
} = {}) {
  if (typeof token !== "string" || token.length < 8) {
    throw new Error("An HTTP bearer token of at least 8 characters is required.");
  }
  const expectedTokenHash = hashToken(token);
  const openApi = buildOpenApiSpec();

  function authorized(req) {
    const header = req.headers.authorization;
    if (typeof header !== "string") return false;
    const match = /^Bearer\s+(.+)$/i.exec(header.trim());
    if (!match) return false;
    const candidate = hashToken(match[1].trim());
    return crypto.timingSafeEqual(candidate, expectedTokenHash);
  }

  async function handleMcp(req, res) {
    if (req.method === "GET") {
      sendError(res, 405, "This server uses JSON responses and does not expose an SSE stream.", "METHOD_NOT_ALLOWED", {
        Allow: "POST, DELETE",
      });
      return;
    }
    if (req.method === "DELETE") {
      sendNoContent(res, 204);
      return;
    }
    if (req.method !== "POST") {
      sendError(res, 405, "Method not allowed.", "METHOD_NOT_ALLOWED", { Allow: "POST, DELETE" });
      return;
    }
    let payload;
    try {
      payload = parseJsonBody(await readBody(req, maxBodyBytes));
    } catch (error) {
      if (error instanceof HttpError && error.status === 413) {
        sendJson(
          res,
          413,
          { jsonrpc: "2.0", id: null, error: { code: -32600, message: "Request body too large." } },
        );
        return;
      }
      sendJson(
        res,
        400,
        { jsonrpc: "2.0", id: null, error: { code: -32700, message: "Parse error" } },
      );
      return;
    }
    let response;
    try {
      response = await protocol.handlePayload(payload);
    } catch (error) {
      if (logger) logger.error("MCP HTTP request failed", { error: error.message });
      const id = payload && !Array.isArray(payload) ? payload.id ?? null : null;
      sendJson(res, 200, {
        jsonrpc: "2.0",
        id,
        error: { code: -32603, message: "Internal error" },
      });
      return;
    }
    if (response === null || response === undefined) {
      sendNoContent(res, 202);
      return;
    }
    sendJson(res, 200, response);
  }

  async function handleRest(req, res, url) {
    let pathname = url.pathname;
    if (pathname.length > 1 && pathname.endsWith("/")) pathname = pathname.slice(0, -1);

    if (pathname === "/openapi.json") {
      if (req.method !== "GET") {
        sendError(res, 405, "Method not allowed.", "METHOD_NOT_ALLOWED", { Allow: "GET" });
        return;
      }
      sendJson(res, 200, openApi);
      return;
    }
    if (pathname === "/v1/providers") {
      if (req.method !== "GET") {
        sendError(res, 405, "Method not allowed.", "METHOD_NOT_ALLOWED", { Allow: "GET" });
        return;
      }
      sendJson(res, 200, { ok: true, providers: registry.list() });
      return;
    }
    if (pathname === "/v1/tasks") {
      if (req.method === "GET") {
        const status = url.searchParams.get("status") || null;
        const limit = optionalInteger(url.searchParams.get("limit"), {
          label: "limit",
          min: 1,
          max: 200,
          defaultValue: 50,
        });
        const tasks = await manager.list({ status, limit });
        sendJson(res, 200, { ok: true, tasks });
        return;
      }
      if (req.method === "POST") {
        let body;
        try {
          body = parseJsonBody(await readBody(req, maxBodyBytes));
        } catch (error) {
          if (error instanceof HttpError) {
            sendError(res, error.status, error.message, error.code);
          } else {
            sendError(res, 400, "Request body could not be read.", "INVALID_BODY");
          }
          return;
        }
        if (!body || typeof body !== "object" || Array.isArray(body)) {
          sendError(res, 400, "Request body must be a JSON object.", "INVALID_BODY");
          return;
        }
        if (typeof body.task !== "string" || body.task.trim() === "") {
          sendError(res, 400, 'Field "task" must be a non-empty string.', "INVALID_TASK");
          return;
        }
        const provider = optionalStringField(body.provider, "provider");
        const workspace = optionalStringField(body.workspace, "workspace");
        const shell = optionalBoolean(body.shell, "shell");
        const maxSteps = optionalInteger(body.max_steps, {
          label: "max_steps",
          min: 1,
          max: config.limits.maxSteps,
          defaultValue: undefined,
        });
        const waitSeconds = optionalInteger(body.wait_seconds, {
          label: "wait_seconds",
          min: 0,
          max: 25,
          defaultValue: 0,
        });
        let snapshot = await manager.submit({
          task: body.task,
          provider,
          workspace,
          shell,
          maxSteps,
        });
        if (waitSeconds > 0) {
          snapshot = await manager.wait(snapshot.id, waitSeconds * 1000);
        }
        sendJson(res, 202, { ok: true, task: snapshot });
        return;
      }
      sendError(res, 405, "Method not allowed.", "METHOD_NOT_ALLOWED", { Allow: "GET, POST" });
      return;
    }

    const cancelMatch = /^\/v1\/tasks\/([^/]+)\/cancel$/.exec(pathname);
    if (cancelMatch) {
      if (req.method !== "POST") {
        sendError(res, 405, "Method not allowed.", "METHOD_NOT_ALLOWED", { Allow: "POST" });
        return;
      }
      let taskId;
      try {
        taskId = decodeURIComponent(cancelMatch[1]);
      } catch {
        sendError(res, 400, "Invalid task id.", "INVALID_TASK");
        return;
      }
      const snapshot = await manager.cancel(taskId);
      sendJson(res, 200, { ok: true, task: snapshot });
      return;
    }

    const taskMatch = /^\/v1\/tasks\/([^/]+)$/.exec(pathname);
    if (taskMatch) {
      if (req.method !== "GET") {
        sendError(res, 405, "Method not allowed.", "METHOD_NOT_ALLOWED", { Allow: "GET" });
        return;
      }
      let taskId;
      try {
        taskId = decodeURIComponent(taskMatch[1]);
      } catch {
        sendError(res, 400, "Invalid task id.", "INVALID_TASK");
        return;
      }
      const waitSeconds = optionalInteger(url.searchParams.get("wait_seconds"), {
        label: "wait_seconds",
        min: 0,
        max: 25,
        defaultValue: 0,
      });
      let snapshot = await manager.get(taskId);
      if (waitSeconds > 0) {
        snapshot = await manager.wait(taskId, waitSeconds * 1000);
      }
      sendJson(res, 200, { ok: true, task: snapshot });
      return;
    }

    sendError(res, 404, "Not found.", "NOT_FOUND");
  }

  async function handle(req, res) {
    res.setHeader("X-Content-Type-Options", "nosniff");
    const url = new URL(req.url ?? "/", "http://localhost");
    let pathname = url.pathname;
    if (pathname.length > 1 && pathname.endsWith("/")) pathname = pathname.slice(0, -1);

    if (pathname === "/healthz") {
      if (req.method !== "GET") {
        sendError(res, 405, "Method not allowed.", "METHOD_NOT_ALLOWED", { Allow: "GET" });
        return;
      }
      sendJson(res, 200, { ok: true, service: "muse-agent-bridge", version: VERSION });
      return;
    }

    if (!authorized(req)) {
      sendJson(
        res,
        401,
        { ok: false, error: { message: "A valid bearer token is required.", code: "UNAUTHORIZED" } },
        { "WWW-Authenticate": 'Bearer realm="muse-agent-bridge"' },
      );
      return;
    }

    try {
      if (pathname === "/mcp") {
        await handleMcp(req, res);
      } else {
        await handleRest(req, res, url);
      }
    } catch (error) {
      const status = statusForError(error);
      const code = errorCodeFor(error);
      if (status >= 500 && logger) {
        logger.error("HTTP request failed", {
          method: req.method,
          path: pathname,
          error: error.message,
        });
      }
      const message =
        status >= 500
          ? "Internal server error."
          : registry.redact(error.message);
      if (res.headersSent) {
        res.end();
      } else {
        sendError(res, status, message, code);
      }
    }
  }

  const server = http.createServer((req, res) => {
    handle(req, res).catch((error) => {
      if (logger) logger.error("unhandled HTTP failure", { error: error.message });
      if (!res.headersSent) {
        sendError(res, 500, "Internal server error.", "INTERNAL_ERROR");
      } else {
        res.end();
      }
    });
  });
  server.keepAliveTimeout = 65_000;
  server.headersTimeout = 66_000;
  server.requestTimeout = 60_000;

  await new Promise((resolve, reject) => {
    const onError = (error) => {
      server.off("listening", onListening);
      reject(error);
    };
    const onListening = () => {
      server.off("error", onError);
      resolve();
    };
    server.once("error", onError);
    server.once("listening", onListening);
    server.listen(port, host);
  });
  const address = server.address();
  const actualPort = typeof address === "object" && address ? address.port : port;

  let closePromise = null;
  function close({ forceAfterMs = 2000 } = {}) {
    if (closePromise) return closePromise;
    closePromise = new Promise((resolve) => {
      let settled = false;
      const finish = () => {
        if (settled) return;
        settled = true;
        clearTimeout(forceTimer);
        resolve();
      };
      const forceTimer = setTimeout(() => {
        server.closeAllConnections?.();
        server.closeIdleConnections?.();
        finish();
      }, forceAfterMs);
      forceTimer.unref?.();
      server.close(() => finish());
    });
    return closePromise;
  }

  const urlHost = host.includes(":") && !host.startsWith("[") ? `[${host}]` : host;

  return {
    server,
    host,
    port: actualPort,
    url: `http://${urlHost}:${actualPort}`,
    close,
    handle,
  };
}
