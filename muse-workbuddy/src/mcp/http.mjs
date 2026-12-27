/**
 * Streamable HTTP transport for the MCP server.
 *
 * Both protocol eras are served from one endpoint:
 *   - legacy: initialize handshake, protocol versions 2024-11-05 ... 2025-11-25
 *   - modern: stateless 2026-07-28 requests with per-request _meta and headers
 *
 * Responses are plain JSON (no server-sent events). Authentication is a static
 * bearer token, either in the Authorization header or, when explicitly enabled,
 * in the URL path.
 */
import crypto from "node:crypto";
import http from "node:http";
import { SERVER_NAME, VERSION } from "../version.mjs";
import {
  SUPPORTED_PROTOCOL_VERSIONS,
  envelopeProtocolVersion,
  isModernVersion,
} from "./versions.mjs";

class HttpError extends Error {
  constructor(status, message) {
    super(message);
    this.status = status;
  }
}

class RequestValidationError extends Error {
  constructor(status, code, message, data, id = null) {
    super(message);
    this.status = status;
    this.code = code;
    this.data = data;
    this.id = id;
  }
}

function hashToken(token) {
  return crypto.createHash("sha256").update(token, "utf8").digest();
}

function tokensEqual(expectedHash, candidate) {
  if (typeof candidate !== "string" || candidate.length === 0) return false;
  const actual = hashToken(candidate);
  return crypto.timingSafeEqual(actual, expectedHash);
}

function sendJson(res, status, body, headers = {}) {
  if (res.writableEnded || res.destroyed) return;
  const text = JSON.stringify(body);
  res.writeHead(status, {
    "Content-Type": "application/json; charset=utf-8",
    "Content-Length": Buffer.byteLength(text),
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    ...headers,
  });
  res.end(text);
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
      if (tooLarge) reject(new HttpError(413, "Request body too large."));
      else resolve(Buffer.concat(chunks).toString("utf8"));
    });
    req.on("error", (error) => reject(error));
    req.on("aborted", () => reject(new HttpError(400, "Request was aborted.")));
  });
}

function isLoopback(host) {
  return host === "127.0.0.1" || host === "localhost" || host === "::1" || host === "[::1]";
}

function headerString(headers, name) {
  const value = headers[name];
  if (Array.isArray(value)) return value[0];
  return typeof value === "string" && value.trim() !== "" ? value.trim() : undefined;
}

function decodeMirroredHeaderValue(value) {
  if (typeof value !== "string") return undefined;
  const start = "=?base64?";
  const end = "?=";
  if (value.startsWith(start) && value.endsWith(end)) {
    try {
      return Buffer.from(value.slice(start.length, -end.length), "base64").toString("utf8");
    } catch {
      return undefined;
    }
  }
  return value;
}

function currentRequestId(payload) {
  if (payload && typeof payload === "object" && !Array.isArray(payload) && "id" in payload) {
    return payload.id ?? null;
  }
  return null;
}

function headerMismatch(payload, message) {
  return new RequestValidationError(400, -32020, message, undefined, currentRequestId(payload));
}

function unsupportedVersion(payload, requested) {
  return new RequestValidationError(
    400,
    -32022,
    "Unsupported protocol version",
    { supported: SUPPORTED_PROTOCOL_VERSIONS, requested },
    currentRequestId(payload),
  );
}

function jsonRpcErrorBody(error) {
  return {
    jsonrpc: "2.0",
    id: error.id ?? null,
    error: {
      code: error.code,
      message: error.message,
      ...(error.data === undefined ? {} : { data: error.data }),
    },
  };
}

/**
 * Validate the modern-era headers and return whether this request is a modern
 * request. The 2026-07-28 transport mirrors protocol metadata into headers;
 * checking them prevents intermediaries and the app from acting on different
 * values.
 */
function validateProtocolHeaders(req, payload) {
  const headerVersion = headerString(req.headers, "mcp-protocol-version");

  if (Array.isArray(payload)) {
    const hasModernEnvelope = payload.some((message) =>
      isModernVersion(envelopeProtocolVersion(message)),
    );
    if (isModernVersion(headerVersion) || hasModernEnvelope) {
      throw new RequestValidationError(
        400,
        -32600,
        "Modern MCP requests must not be batched.",
        undefined,
        null,
      );
    }
    if (headerVersion !== undefined && !SUPPORTED_PROTOCOL_VERSIONS.includes(headerVersion)) {
      throw unsupportedVersion(payload, headerVersion);
    }
    return { modern: false };
  }

  const message = payload && typeof payload === "object" ? payload : {};
  const bodyVersion = envelopeProtocolVersion(message);

  if (headerVersion !== undefined && !SUPPORTED_PROTOCOL_VERSIONS.includes(headerVersion)) {
    throw unsupportedVersion(payload, headerVersion);
  }

  const modern = isModernVersion(headerVersion) || isModernVersion(bodyVersion);
  if (!modern) return { modern: false };

  if (!headerVersion || !bodyVersion || headerVersion !== bodyVersion) {
    throw headerMismatch(
      payload,
      "Header mismatch: MCP-Protocol-Version header must match params._meta.protocolVersion.",
    );
  }

  const methodHeader = headerString(req.headers, "mcp-method");
  if (!methodHeader) {
    throw headerMismatch(payload, "Header mismatch: the Mcp-Method header is required.");
  }
  if (typeof message.method !== "string" || methodHeader !== message.method) {
    throw headerMismatch(payload, "Header mismatch: Mcp-Method does not match the JSON-RPC method.");
  }

  if (message.method === "tools/call") {
    const nameHeader = headerString(req.headers, "mcp-name");
    if (!nameHeader) {
      throw headerMismatch(payload, "Header mismatch: the Mcp-Name header is required for tools/call.");
    }
    const decodedName = decodeMirroredHeaderValue(nameHeader);
    const bodyName = message.params?.name;
    if (typeof bodyName !== "string" || decodedName !== bodyName) {
      throw headerMismatch(payload, "Header mismatch: Mcp-Name does not match params.name.");
    }
  }

  return { modern: true };
}

export async function startHttpServer({
  protocol,
  token,
  host = "127.0.0.1",
  port = 8788,
  allowUrlToken = false,
  maxBodyBytes = 2 * 1024 * 1024,
  logger = null,
} = {}) {
  if (typeof token !== "string" || token.length < 16) {
    throw new Error("An HTTP bearer token of at least 16 characters is required.");
  }
  const expectedTokenHash = hashToken(token);

  function authenticate(req, url) {
    const header = req.headers.authorization;
    if (typeof header === "string") {
      const match = /^Bearer\s+(.+)$/i.exec(header.trim());
      if (match && tokensEqual(expectedTokenHash, match[1].trim())) return true;
    }
    if (allowUrlToken && url.pathname.startsWith("/mcp/")) {
      let candidate;
      try {
        candidate = decodeURIComponent(url.pathname.slice(5).replace(/\/+$/, ""));
      } catch {
        candidate = "";
      }
      return tokensEqual(expectedTokenHash, candidate);
    }
    return false;
  }

  async function handleMcp(req, res, url) {
    // DNS-rebinding protection. This server has no browser UI; reject browser
    // origins unless the request is non-browser (no Origin header).
    if (req.headers.origin !== undefined) {
      sendJson(res, 403, {
        jsonrpc: "2.0",
        id: null,
        error: { code: -32001, message: "Origin is not allowed for this server." },
      });
      return;
    }

    if (!authenticate(req, url)) {
      sendJson(
        res,
        401,
        { jsonrpc: "2.0", id: null, error: { code: -32001, message: "Unauthorized" } },
        { "WWW-Authenticate": 'Bearer realm="muse-workbuddy"' },
      );
      return;
    }

    if (req.method === "GET") {
      sendJson(
        res,
        405,
        { jsonrpc: "2.0", id: null, error: { code: -32000, message: "Method not allowed" } },
        { Allow: "POST, DELETE" },
      );
      return;
    }
    if (req.method === "DELETE") {
      sendNoContent(res, 204);
      return;
    }
    if (req.method !== "POST") {
      sendJson(
        res,
        405,
        { jsonrpc: "2.0", id: null, error: { code: -32000, message: "Method not allowed" } },
        { Allow: "POST, DELETE" },
      );
      return;
    }

    let payload;
    try {
      const text = await readBody(req, maxBodyBytes);
      if (!text || text.trim() === "") throw new HttpError(400, "Request body must be JSON.");
      payload = JSON.parse(text);
    } catch (error) {
      const status = error instanceof HttpError ? error.status : 400;
      const code = error instanceof HttpError && error.status === 413 ? -32600 : -32700;
      sendJson(res, status, {
        jsonrpc: "2.0",
        id: null,
        error: { code, message: code === -32600 ? "Request body too large." : "Parse error" },
      });
      return;
    }

    let modernRequest = false;
    try {
      const validation = validateProtocolHeaders(req, payload);
      modernRequest = validation.modern;
    } catch (error) {
      if (error instanceof RequestValidationError) {
        sendJson(res, error.status, jsonRpcErrorBody(error));
        return;
      }
      throw error;
    }

    let response;
    try {
      response = await protocol.handlePayload(payload);
    } catch (error) {
      if (logger) logger.error("MCP request failed", { error: error?.message });
      const id = payload && !Array.isArray(payload) ? payload.id ?? null : null;
      sendJson(res, 200, { jsonrpc: "2.0", id, error: { code: -32603, message: "Internal error" } });
      return;
    }

    if (response === null || response === undefined) {
      sendNoContent(res, 202);
      return;
    }

    // Modern MCP maps unknown methods to HTTP 404. The payload is still a
    // regular JSON-RPC error body.
    if (
      modernRequest &&
      !Array.isArray(response) &&
      response?.error?.code === -32601
    ) {
      sendJson(res, 404, response);
      return;
    }

    sendJson(res, 200, response);
  }

  const server = http.createServer(async (req, res) => {
    const url = new URL(req.url ?? "/", "http://localhost");
    try {
      if (url.pathname === "/healthz" || url.pathname === "/healthz/") {
        if (req.method !== "GET") {
          sendJson(res, 405, { ok: false, error: "Method not allowed" }, { Allow: "GET" });
          return;
        }
        sendJson(res, 200, { ok: true, name: SERVER_NAME, version: VERSION });
        return;
      }

      const pathname = url.pathname.length > 1 ? url.pathname.replace(/\/+$/, "") : url.pathname;
      if (pathname === "/mcp") {
        await handleMcp(req, res, url);
        return;
      }
      if (allowUrlToken && pathname.startsWith("/mcp/")) {
        await handleMcp(req, res, url);
        return;
      }
      sendJson(res, 404, { ok: false, error: "Not found" });
    } catch (error) {
      if (logger) logger.error("HTTP request failed", { error: error?.message });
      if (!res.headersSent) {
        sendJson(res, 500, { jsonrpc: "2.0", id: null, error: { code: -32603, message: "Internal error" } });
      } else if (!res.writableEnded) {
        res.end();
      }
    }
  });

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
  if (!isLoopback(host)) {
    if (logger) {
      logger.warn(
        "HTTP 服务正在监听非 loopback 地址，但自身不提供 TLS。请确认前面有 HTTPS 反向代理或隧道，且不要把明文端口暴露到公网。",
      );
    }
  }
  return { server, host, port: actualPort };
}
