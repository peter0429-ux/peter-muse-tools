import { isTerminalStatus } from "../agent/task-store.mjs";
import { VERSION } from "../version.mjs";

const MAX_WAIT_SECONDS = 25;

function success(payload) {
  return {
    content: [
      {
        type: "text",
        text: JSON.stringify({ ok: true, ...payload }, null, 2),
      },
    ],
  };
}

function failure(error) {
  const message = typeof error === "string" ? error : error?.message ?? "Tool failed.";
  const code = error?.code ?? "TOOL_FAILED";
  return {
    isError: true,
    content: [
      {
        type: "text",
        text: JSON.stringify({ ok: false, error: { message, code } }, null, 2),
      },
    ],
  };
}

function requireString(args, name) {
  const value = args?.[name];
  if (typeof value !== "string" || value.trim() === "") {
    throw Object.assign(new Error(`Argument "${name}" must be a non-empty string.`), {
      code: "INVALID_ARGUMENT",
    });
  }
  return value;
}

function optionalString(args, name) {
  const value = args?.[name];
  if (value === undefined || value === null) return undefined;
  if (typeof value !== "string") {
    throw Object.assign(new Error(`Argument "${name}" must be a string.`), {
      code: "INVALID_ARGUMENT",
    });
  }
  return value;
}

function optionalBoolean(args, name) {
  const value = args?.[name];
  if (value === undefined || value === null) return undefined;
  if (typeof value !== "boolean") {
    throw Object.assign(new Error(`Argument "${name}" must be a boolean.`), {
      code: "INVALID_ARGUMENT",
    });
  }
  return value;
}

function optionalInt(args, name, { min, max, defaultValue } = {}) {
  const value = args?.[name];
  if (value === undefined || value === null) return defaultValue;
  if (typeof value !== "number" && typeof value !== "string") {
    throw Object.assign(new Error(`Argument "${name}" must be an integer.`), {
      code: "INVALID_ARGUMENT",
    });
  }
  const number = Number(value);
  if (!Number.isInteger(number)) {
    throw Object.assign(new Error(`Argument "${name}" must be an integer.`), {
      code: "INVALID_ARGUMENT",
    });
  }
  if (min !== undefined && number < min) {
    throw Object.assign(new Error(`Argument "${name}" must be >= ${min}.`), {
      code: "INVALID_ARGUMENT",
    });
  }
  if (max !== undefined && number > max) {
    throw Object.assign(new Error(`Argument "${name}" must be <= ${max}.`), {
      code: "INVALID_ARGUMENT",
    });
  }
  return number;
}

function delegateHint(task) {
  if (isTerminalStatus(task.status)) {
    if (task.status === "succeeded") return "Task finished. Use the result field; files_changed lists detected workspace changes.";
    return "Task finished with status " + task.status + ". Inspect error for details.";
  }
  return `Task is still ${task.status}. Call muse_task_wait with this task id to wait for completion.`;
}

function waitHint(task) {
  if (isTerminalStatus(task.status)) {
    return task.status === "succeeded"
      ? "Task finished successfully."
      : `Task finished with status ${task.status}.`;
  }
  return "Task is still running. Call muse_task_wait again to keep waiting.";
}

export function createMcpTools({ registry, manager, config }) {
  const maxStepsLimit = config.limits.maxSteps;

  const definitions = [
    {
      name: "muse_list_providers",
      description:
        "List the subagent providers configured on this bridge and the allowed workspace roots. Use this before delegating to choose a provider and a valid workspace path. Each provider entry reports its id, kind, model, tools and whether it is ready. API keys are never returned.",
      inputSchema: {
        type: "object",
        properties: {},
        additionalProperties: false,
      },
    },
    {
      name: "muse_delegate",
      description:
        "Delegate a self-contained task to a configured third-party agent or model and return a task record. The subagent works autonomously with workspace file tools and, when enabled, shell commands; it cannot ask follow-up questions. Put all necessary context in task. For an existing project pass an absolute workspace path; omit workspace to use the configured default or a fresh scratch directory. Then call muse_task_wait with the returned task id. Never include API keys or passwords in task. For API providers with shell configured, shell is available by default; pass shell=false for read-only work. CLI providers always use their own agent tools.",
      inputSchema: {
        type: "object",
        properties: {
          task: {
            type: "string",
            description: "Complete, self-contained task description and acceptance criteria.",
          },
          provider: {
            type: "string",
            description: "Provider id from muse_list_providers. Omit to use the bridge default.",
          },
          workspace: {
            type: "string",
            description:
              "Existing project directory under the bridge's allowed roots. Use an absolute path. Omit for the default/scratch workspace. Missing directories are rejected.",
          },
          shell: {
            type: "boolean",
            description:
              "For API providers with the shell tool: allow or suppress shell commands (default: allowed). Ignored by CLI providers.",
          },
          max_steps: {
            type: "integer",
            minimum: 1,
            maximum: maxStepsLimit,
            description: "Maximum model turns for API providers. Ignored by CLI providers.",
          },
          wait_seconds: {
            type: "integer",
            minimum: 0,
            maximum: MAX_WAIT_SECONDS,
            description:
              "Block up to this many seconds for the task to finish before returning (0 = return immediately).",
          },
        },
        required: ["task"],
        additionalProperties: false,
      },
    },
    {
      name: "muse_task_wait",
      description:
        "Wait up to 25 seconds for a delegated task to finish and return its current record. If the task is still queued or running, call again; do not busy-poll.",
      inputSchema: {
        type: "object",
        properties: {
          task_id: { type: "string", description: "Task id returned by muse_delegate." },
          timeout_seconds: {
            type: "integer",
            minimum: 0,
            maximum: MAX_WAIT_SECONDS,
            description: "Maximum seconds to wait. Defaults to 20.",
          },
        },
        required: ["task_id"],
        additionalProperties: false,
      },
    },
    {
      name: "muse_task_status",
      description:
        "Get a delegated task's current status, result, error, progress and changed files without waiting.",
      inputSchema: {
        type: "object",
        properties: {
          task_id: { type: "string", description: "Task id returned by muse_delegate." },
        },
        required: ["task_id"],
        additionalProperties: false,
      },
    },
    {
      name: "muse_task_list",
      description: "List recent delegated tasks, newest first, optionally filtered by status.",
      inputSchema: {
        type: "object",
        properties: {
          status: {
            type: "string",
            enum: ["queued", "running", "succeeded", "failed", "cancelled"],
            description: "Only show tasks with this status.",
          },
          limit: {
            type: "integer",
            minimum: 1,
            maximum: 100,
            description: "Maximum number of tasks to return. Defaults to 20.",
          },
        },
        additionalProperties: false,
      },
    },
    {
      name: "muse_task_cancel",
      description:
        "Request cancellation of a queued or running task. Cancelling a running task may leave it in running briefly while it winds down; use muse_task_wait or muse_task_status to confirm. Finished tasks are returned unchanged.",
      inputSchema: {
        type: "object",
        properties: {
          task_id: { type: "string", description: "Task id returned by muse_delegate." },
        },
        required: ["task_id"],
        additionalProperties: false,
      },
    },
  ];

  async function callTool(name, rawArgs = {}) {
    const args = rawArgs && typeof rawArgs === "object" && !Array.isArray(rawArgs) ? rawArgs : {};
    try {
      switch (name) {
        case "muse_list_providers": {
          return success({
            providers: registry.list(),
            bridge: {
              version: VERSION,
              allowed_workspace_roots: [...config.workspace.allowedRoots],
              default_workspace: config.workspace.default ?? null,
              scratch_workspace_available: true,
              max_concurrent_tasks: config.limits.maxConcurrentTasks,
              max_task_minutes: config.limits.maxTaskMinutes,
              max_steps: config.limits.maxSteps,
            },
          });
        }
        case "muse_delegate": {
          const task = requireString(args, "task");
          const provider = optionalString(args, "provider");
          const workspace = optionalString(args, "workspace");
          const shell = optionalBoolean(args, "shell");
          const maxSteps = optionalInt(args, "max_steps", { min: 1, max: maxStepsLimit });
          const waitSeconds = optionalInt(args, "wait_seconds", {
            min: 0,
            max: MAX_WAIT_SECONDS,
            defaultValue: 0,
          });
          let snapshot = await manager.submit({
            task,
            provider: provider ?? null,
            workspace: workspace ?? null,
            shell,
            maxSteps,
          });
          if (waitSeconds > 0 && !isTerminalStatus(snapshot.status)) {
            snapshot = await manager.wait(snapshot.id, waitSeconds * 1000);
          }
          return success({ task: snapshot, hint: delegateHint(snapshot) });
        }
        case "muse_task_wait": {
          const taskId = requireString(args, "task_id");
          const timeoutSeconds = optionalInt(args, "timeout_seconds", {
            min: 0,
            max: MAX_WAIT_SECONDS,
            defaultValue: 20,
          });
          const snapshot = await manager.wait(taskId, timeoutSeconds * 1000);
          return success({ task: snapshot, hint: waitHint(snapshot) });
        }
        case "muse_task_status": {
          const taskId = requireString(args, "task_id");
          const snapshot = await manager.get(taskId);
          return success({ task: snapshot });
        }
        case "muse_task_list": {
          const status = optionalString(args, "status");
          const limit = optionalInt(args, "limit", { min: 1, max: 100, defaultValue: 20 });
          const tasks = await manager.list({ status: status ?? null, limit });
          return success({ tasks });
        }
        case "muse_task_cancel": {
          const taskId = requireString(args, "task_id");
          const snapshot = await manager.cancel(taskId);
          return success({ task: snapshot, hint: waitHint(snapshot) });
        }
        default:
          throw Object.assign(new Error(`Unknown tool "${name}".`), { code: "UNKNOWN_TOOL" });
      }
    } catch (error) {
      return failure(error);
    }
  }

  return {
    definitions,
    callTool,
  };
}

export { success, failure };
