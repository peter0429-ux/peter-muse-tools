import { VERSION, PRODUCT } from "../version.mjs";

const SUPPORTED_PROTOCOL_VERSIONS = ["2025-06-18", "2025-03-26", "2024-11-05"];
const LATEST_PROTOCOL_VERSION = SUPPORTED_PROTOCOL_VERSIONS[0];

const SERVER_INSTRUCTIONS = [
  "This bridge delegates self-contained tasks to third-party agents and model APIs.",
  "Workflow: call muse_list_providers, then muse_delegate with a complete task, then call muse_task_wait (up to 25 seconds at a time) until the task reaches a terminal status.",
  "muse_list_providers also returns the allowed workspace roots and default workspace. When a task needs to modify an existing project, pass an existing absolute path under those roots as workspace.",
  "Delegation is asynchronous: muse_delegate returns a task id and does not finish the work itself. Do not claim a result without waiting for the terminal status.",
  "For tasks touching an existing project, pass its absolute workspace path. Omit workspace to use a scratch directory. Never put API keys or passwords in task text; the bridge uses credentials configured by the operator.",
  "A subagent's final report is returned in the task's result field. files_changed lists workspace files detected as added, modified or deleted.",
].join(" ");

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

export function createMcpProtocol({
  tools,
  logger = null,
  serverName = PRODUCT,
  serverVersion = VERSION,
  instructions = SERVER_INSTRUCTIONS,
} = {}) {
  const toolMap = new Map(tools.definitions.map((definition) => [definition.name, definition]));
  let initialized = false;

  async function dispatch(message) {
    const { method, params, id } = message;
    switch (method) {
      case "initialize": {
        initialized = true;
        const requested =
          typeof params?.protocolVersion === "string" ? params.protocolVersion : null;
        const protocolVersion =
          requested && SUPPORTED_PROTOCOL_VERSIONS.includes(requested)
            ? requested
            : LATEST_PROTOCOL_VERSION;
        return {
          protocolVersion,
          capabilities: { tools: { listChanged: false } },
          serverInfo: { name: serverName, version: serverVersion },
          instructions,
        };
      }
      case "ping":
        return {};
      case "tools/list":
        return { tools: tools.definitions };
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
        return await tools.callTool(name, args);
      }
      case "notifications/initialized":
        initialized = true;
        return undefined;
      default:
        if (method.startsWith("notifications/")) {
          return undefined;
        }
        throw new ProtocolError(-32601, `Method not found: ${method}`);
    }
    void initialized;
    void id;
  }

  async function handleOne(message) {
    const hasId = isPlainObject(message) && Object.prototype.hasOwnProperty.call(message, "id");
    if (!isPlainObject(message)) {
      return jsonRpcError(null, -32600, "Invalid Request");
    }
    if (message.jsonrpc !== "2.0" || typeof message.method !== "string") {
      return jsonRpcError(message.id ?? null, -32600, "Invalid Request");
    }
    if (hasId && !isValidId(message.id)) {
      return jsonRpcError(null, -32600, "Invalid Request: id must be a string, number or null.");
    }
    const isNotification = !hasId;
    try {
      const result = await dispatch(message);
      if (isNotification) return null;
      return { jsonrpc: "2.0", id: message.id, result };
    } catch (error) {
      if (isNotification) return null;
      if (error instanceof ProtocolError) {
        return jsonRpcError(message.id, error.code, error.message, error.data);
      }
      if (logger) logger.error("unhandled MCP request error", { error: error.message });
      return jsonRpcError(message.id, -32603, "Internal error");
    }
  }

  async function handlePayload(payload) {
    if (Array.isArray(payload)) {
      if (payload.length === 0) {
        return jsonRpcError(null, -32600, "Invalid Request");
      }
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
    definitions: tools.definitions,
    get initialized() {
      return initialized;
    },
    instructions,
  };
}

export { SERVER_INSTRUCTIONS, SUPPORTED_PROTOCOL_VERSIONS };
