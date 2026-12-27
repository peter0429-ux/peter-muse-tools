import { SERVER_NAME, VERSION } from "../version.mjs";
import {
  LATEST_LEGACY_PROTOCOL_VERSION,
  LEGACY_PROTOCOL_VERSIONS,
  SERVER_INFO_META_KEY,
  MODERN_PROTOCOL_VERSIONS,
  SUPPORTED_PROTOCOL_VERSIONS,
  envelopeProtocolVersion,
  isModernVersion,
} from "./versions.mjs";

export { SUPPORTED_PROTOCOL_VERSIONS, LEGACY_PROTOCOL_VERSIONS };

export class ProtocolError extends Error {
  constructor(code, message, data) {
    super(message);
    this.name = "ProtocolError";
    this.code = code;
    this.data = data;
  }
}

function jsonRpcError(id, code, message, data) {
  return {
    jsonrpc: "2.0",
    id: id ?? null,
    error: {
      code,
      message,
      ...(data === undefined ? {} : { data }),
    },
  };
}

function isPlainObject(value) {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function isValidId(id) {
  return id === null || typeof id === "string" || typeof id === "number";
}

function isModernMessage(message) {
  return message?.method === "server/discover" || isModernVersion(envelopeProtocolVersion(message));
}

export function createMcpProtocol({
  tools,
  instructions = "",
  logger = null,
  serverName = SERVER_NAME,
  serverVersion = VERSION,
} = {}) {
  const toolMap = new Map(tools.definitions.map((definition) => [definition.name, definition]));
  const serverInfo = { name: serverName, version: serverVersion };
  const capabilities = { tools: { listChanged: false } };

  function addServerInfo(result) {
    if (!isPlainObject(result)) return result;
    return {
      ...result,
      _meta: {
        ...(isPlainObject(result._meta) ? result._meta : {}),
        [SERVER_INFO_META_KEY]: serverInfo,
      },
    };
  }

  function discoverResult() {
    return {
      resultType: "complete",
      supportedVersions: MODERN_PROTOCOL_VERSIONS,
      capabilities: { tools: {} },
      _meta: { [SERVER_INFO_META_KEY]: serverInfo },
      instructions,
      ttlMs: 300000,
      cacheScope: "private",
    };
  }

  async function dispatch(message, { modern }) {
    const { method, params } = message;
    switch (method) {
      case "server/discover":
        return discoverResult();

      case "initialize": {
        if (modern) throw new ProtocolError(-32601, "Method not found: initialize");
        const requested = typeof params?.protocolVersion === "string" ? params.protocolVersion : null;
        const protocolVersion =
          requested && LEGACY_PROTOCOL_VERSIONS.includes(requested)
            ? requested
            : LATEST_LEGACY_PROTOCOL_VERSION;
        return {
          protocolVersion,
          capabilities,
          serverInfo,
          instructions,
        };
      }

      case "ping": {
        if (modern) throw new ProtocolError(-32601, "Method not found: ping");
        return {};
      }

      case "tools/list": {
        if (modern) {
          return {
            resultType: "complete",
            tools: tools.definitions,
            ttlMs: 300000,
            cacheScope: "private",
            _meta: { [SERVER_INFO_META_KEY]: serverInfo },
          };
        }
        return { tools: tools.definitions };
      }

      case "tools/call": {
        if (!isPlainObject(params)) {
          throw new ProtocolError(-32602, "tools/call params must be an object.");
        }
        const name = params.name;
        if (typeof name !== "string" || name.length === 0) {
          throw new ProtocolError(-32602, 'tools/call requires a string "name".');
        }
        if (!toolMap.has(name)) {
          throw new ProtocolError(-32602, `Unknown tool: ${name}`);
        }
        let args = params.arguments;
        if (args === undefined || args === null) args = {};
        if (!isPlainObject(args)) {
          throw new ProtocolError(-32602, "tool arguments must be an object.");
        }
        const result = await tools.callTool(name, args);
        if (modern) {
          const withMeta = addServerInfo(result);
          return { ...withMeta, resultType: "complete" };
        }
        return result;
      }

      case "notifications/initialized":
      case "notifications/cancelled":
      case "notifications/progress":
        return undefined;

      default:
        if (typeof method === "string" && method.startsWith("notifications/")) return undefined;
        throw new ProtocolError(-32601, `Method not found: ${method}`);
    }
  }

  async function handleOne(message) {
    const hasId = isPlainObject(message) && Object.prototype.hasOwnProperty.call(message, "id");
    if (!isPlainObject(message)) return jsonRpcError(null, -32600, "Invalid Request");
    if (message.jsonrpc !== "2.0" || typeof message.method !== "string") {
      return jsonRpcError(message.id ?? null, -32600, "Invalid Request");
    }
    if (hasId && !isValidId(message.id)) {
      return jsonRpcError(null, -32600, "Invalid Request: id must be a string, number or null.");
    }
    const isNotification = !hasId;
    const modern = isModernMessage(message);
    try {
      const result = await dispatch(message, { modern });
      if (isNotification) return null;
      return { jsonrpc: "2.0", id: message.id, result };
    } catch (error) {
      if (isNotification) return null;
      if (error instanceof ProtocolError) {
        return jsonRpcError(message.id, error.code, error.message, error.data);
      }
      if (logger) logger.error("unhandled MCP request error", { error: error?.message });
      return jsonRpcError(message.id, -32603, "Internal error");
    }
  }

  async function handlePayload(payload) {
    if (Array.isArray(payload)) {
      if (payload.length === 0) return jsonRpcError(null, -32600, "Invalid Request");
      const responses = [];
      for (const message of payload) {
        const response = await handleOne(message);
        if (response) responses.push(response);
      }
      return responses.length > 0 ? responses : null;
    }
    return await handleOne(payload);
  }

  return {
    handlePayload,
    handleMessage: handleOne,
    get definitions() {
      return tools.definitions;
    },
    instructions,
    supportedProtocolVersions: SUPPORTED_PROTOCOL_VERSIONS,
    legacyProtocolVersions: LEGACY_PROTOCOL_VERSIONS,
  };
}
