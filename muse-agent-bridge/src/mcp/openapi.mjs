import { VERSION } from "../version.mjs";

const taskSummary = {
  type: "object",
  properties: {
    id: { type: "string" },
    status: { type: "string", enum: ["queued", "running", "succeeded", "failed", "cancelled"] },
    provider: { type: "string" },
    provider_label: { type: "string" },
    kind: { type: "string" },
    model: { type: "string", nullable: true },
    workspace: { type: "string" },
    workspace_is_scratch: { type: "boolean" },
    created_at: { type: "string", format: "date-time" },
    started_at: { type: "string", format: "date-time", nullable: true },
    finished_at: { type: "string", format: "date-time", nullable: true },
    duration_ms: { type: "integer", nullable: true },
    steps: { type: "integer" },
    task_preview: { type: "string", nullable: true },
    result_preview: { type: "string", nullable: true },
    error: {
      type: "object",
      nullable: true,
      properties: {
        message: { type: "string" },
        code: { type: "string", nullable: true },
      },
    },
    latest_progress: { type: "string", nullable: true },
    cancel_requested: { type: "boolean" },
  },
  additionalProperties: true,
};

const task = {
  type: "object",
  properties: {
    id: { type: "string" },
    status: { type: "string", enum: ["queued", "running", "succeeded", "failed", "cancelled"] },
    provider: { type: "string" },
    provider_label: { type: "string" },
    kind: { type: "string" },
    model: { type: "string", nullable: true },
    task: { type: "string", description: "The delegated task text (known bridge secrets redacted)." },
    workspace: { type: "string" },
    workspace_is_scratch: { type: "boolean" },
    options: {
      type: "object",
      properties: {
        shell: { type: "boolean" },
        max_steps: { type: "integer", nullable: true },
      },
      additionalProperties: true,
    },
    created_at: { type: "string", format: "date-time" },
    started_at: { type: "string", format: "date-time", nullable: true },
    finished_at: { type: "string", format: "date-time", nullable: true },
    duration_ms: { type: "integer", nullable: true },
    result: { type: "string", nullable: true },
    error: {
      type: "object",
      nullable: true,
      properties: {
        message: { type: "string" },
        code: { type: "string", nullable: true },
      },
    },
    usage: {
      type: "object",
      properties: {
        input_tokens: { type: "integer" },
        output_tokens: { type: "integer" },
        total_tokens: { type: "integer" },
      },
    },
    steps: { type: "integer" },
    progress: {
      type: "array",
      items: {
        type: "object",
        properties: {
          time: { type: "string", format: "date-time" },
          type: { type: "string" },
          message: { type: "string" },
        },
      },
    },
    progress_count: { type: "integer" },
    files_changed: {
      type: "array",
      items: {
        type: "object",
        properties: {
          path: { type: "string" },
          change: { type: "string", enum: ["added", "modified", "deleted"] },
        },
      },
    },
    files_changed_truncated: { type: "boolean" },
    cancel_requested: { type: "boolean" },
  },
  additionalProperties: true,
};

const provider = {
  type: "object",
  properties: {
    id: { type: "string" },
    label: { type: "string" },
    kind: { type: "string" },
    mode: { type: "string" },
    model: { type: "string", nullable: true },
    ready: { type: "boolean" },
    setup_issue: { type: "string", nullable: true },
    tools: { type: "array", items: { type: "string" } },
    supports_shell: { type: "boolean" },
    api_key_configured: { type: "boolean" },
  },
  additionalProperties: true,
};

const errorEnvelope = {
  type: "object",
  properties: {
    ok: { type: "boolean", enum: [false] },
    error: {
      type: "object",
      properties: {
        message: { type: "string" },
        code: { type: "string" },
      },
      required: ["message"],
    },
  },
  required: ["ok", "error"],
};

const okTask = {
  type: "object",
  properties: {
    ok: { type: "boolean", enum: [true] },
    task: { $ref: "#/components/schemas/Task" },
    hint: { type: "string" },
  },
  required: ["ok", "task"],
};

const waitSeconds = {
  name: "wait_seconds",
  in: "query",
  required: false,
  schema: { type: "integer", minimum: 0, maximum: 25, default: 0 },
  description: "Block up to this many seconds for a terminal task before returning.",
};

export function buildOpenApiSpec() {
  return {
    openapi: "3.0.3",
    info: {
      title: "Muse Agent Bridge",
      version: VERSION,
      description:
        "Self-hosted HTTP API for delegating self-contained tasks to third-party agents and model APIs. MCP clients should use POST /mcp (Streamable HTTP). All endpoints except /healthz require the bridge bearer token.",
    },
    servers: [{ url: "/" }],
    security: [{ bearerAuth: [] }],
    tags: [
      { name: "meta", description: "Service metadata" },
      { name: "providers", description: "Configured subagent providers" },
      { name: "tasks", description: "Delegated subagent tasks" },
    ],
    components: {
      securitySchemes: {
        bearerAuth: {
          type: "http",
          scheme: "bearer",
          description: "The bridge token configured on the server (muse-agents token show).",
        },
      },
      schemas: {
        Task: task,
        TaskSummary: taskSummary,
        Provider: provider,
        Error: errorEnvelope,
      },
    },
    paths: {
      "/healthz": {
        get: {
          tags: ["meta"],
          summary: "Unauthenticated health probe",
          security: [],
          responses: {
            200: {
              description: "Service is alive",
              content: {
                "application/json": {
                  schema: {
                    type: "object",
                    properties: { ok: { type: "boolean" }, service: { type: "string" }, version: { type: "string" } },
                  },
                },
              },
            },
          },
        },
      },
      "/openapi.json": {
        get: {
          tags: ["meta"],
          summary: "This OpenAPI document",
          responses: { 200: { description: "OpenAPI 3 document" }, 401: { description: "Unauthorized" } },
        },
      },
      "/mcp": {
        post: {
          tags: ["meta"],
          summary: "MCP Streamable HTTP endpoint",
          description:
            "JSON-RPC 2.0 over Streamable HTTP. Use this URL with an MCP client and a Bearer token. For example, send initialize, notifications/initialized, tools/list and tools/call.",
          requestBody: {
            required: true,
            content: {
              "application/json": {
                schema: {
                  type: "object",
                  properties: {
                    jsonrpc: { type: "string", enum: ["2.0"] },
                    id: { oneOf: [{ type: "string" }, { type: "number" }, { type: "null" }] },
                    method: { type: "string" },
                    params: { type: "object" },
                  },
                  required: ["jsonrpc", "method"],
                },
              },
            },
          },
          responses: {
            200: { description: "JSON-RPC response" },
            202: { description: "Notification accepted" },
            400: { description: "Invalid JSON" },
            401: { description: "Unauthorized" },
            405: { description: "Only POST is supported for MCP requests" },
          },
        },
      },
      "/v1/providers": {
        get: {
          tags: ["providers"],
          summary: "List configured providers",
          responses: {
            200: {
              description: "Provider summaries",
              content: {
                "application/json": {
                  schema: {
                    type: "object",
                    properties: {
                      ok: { type: "boolean", enum: [true] },
                      providers: { type: "array", items: { $ref: "#/components/schemas/Provider" } },
                    },
                  },
                },
              },
            },
            401: { description: "Unauthorized" },
          },
        },
      },
      "/v1/tasks": {
        get: {
          tags: ["tasks"],
          summary: "List recent tasks",
          parameters: [
            {
              name: "status",
              in: "query",
              schema: { type: "string", enum: ["queued", "running", "succeeded", "failed", "cancelled"] },
            },
            { name: "limit", in: "query", schema: { type: "integer", minimum: 1, maximum: 200, default: 50 } },
          ],
          responses: {
            200: {
              description: "Task summaries",
              content: {
                "application/json": {
                  schema: {
                    type: "object",
                    properties: {
                      ok: { type: "boolean", enum: [true] },
                      tasks: { type: "array", items: { $ref: "#/components/schemas/TaskSummary" } },
                    },
                  },
                },
              },
            },
            400: { description: "Invalid query", content: { "application/json": { schema: errorEnvelope } } },
            401: { description: "Unauthorized" },
          },
        },
        post: {
          tags: ["tasks"],
          summary: "Delegate a new task",
          requestBody: {
            required: true,
            content: {
              "application/json": {
                schema: {
                  type: "object",
                  required: ["task"],
                  properties: {
                    task: { type: "string" },
                    provider: { type: "string" },
                    workspace: { type: "string" },
                    shell: { type: "boolean" },
                    max_steps: { type: "integer", minimum: 1 },
                    wait_seconds: { type: "integer", minimum: 0, maximum: 25, default: 0 },
                  },
                },
              },
            },
          },
          responses: {
            202: {
              description: "Task accepted",
              content: { "application/json": { schema: okTask } },
            },
            400: { description: "Invalid request", content: { "application/json": { schema: errorEnvelope } } },
            401: { description: "Unauthorized" },
          },
        },
      },
      "/v1/tasks/{id}": {
        get: {
          tags: ["tasks"],
          summary: "Get a task (optionally long-poll)",
          parameters: [{ name: "id", in: "path", required: true, schema: { type: "string" } }, waitSeconds],
          responses: {
            200: { description: "Task", content: { "application/json": { schema: okTask } } },
            401: { description: "Unauthorized" },
            404: { description: "Not found", content: { "application/json": { schema: errorEnvelope } } },
          },
        },
      },
      "/v1/tasks/{id}/cancel": {
        post: {
          tags: ["tasks"],
          summary: "Request cancellation",
          parameters: [{ name: "id", in: "path", required: true, schema: { type: "string" } }],
          responses: {
            200: { description: "Task", content: { "application/json": { schema: okTask } } },
            401: { description: "Unauthorized" },
            404: { description: "Not found", content: { "application/json": { schema: errorEnvelope } } },
          },
        },
      },
    },
  };
}
