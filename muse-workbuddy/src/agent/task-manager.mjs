import { runProcess } from "../runtime/process.mjs";
import { randomId, isTaskId } from "../util/id.mjs";
import { createToolBox } from "./files.mjs";
import { diffSnapshots, mergeFileChanges, snapshotWorkspace } from "./snapshot.mjs";
import { isTerminalStatus, TaskStore } from "./task-store.mjs";
import { resolveTaskWorkspace } from "./workspaces.mjs";

const STATUS_VALUES = new Set(["queued", "running", "succeeded", "failed", "cancelled"]);
const TERMINAL_REASON_CODES = new Set(["TASK_CANCELLED", "TASK_TIMEOUT", "TASK_SHUTDOWN"]);
const MAX_REPORTED_CHANGES = 200;
const PROGRESS_TAIL = 20;

export class TaskInputError extends Error {
  constructor(message, code = "TASK_INPUT_ERROR") {
    super(message);
    this.name = "TaskInputError";
    this.code = code;
  }
}

export class TaskNotFoundError extends Error {
  constructor(id) {
    super(`Task not found: ${id}`);
    this.name = "TaskNotFoundError";
    this.code = "TASK_NOT_FOUND";
  }
}

export class TaskTimeoutError extends Error {
  constructor(message = "Task timed out.") {
    super(message);
    this.name = "TaskTimeoutError";
    this.code = "TASK_TIMEOUT";
  }
}

export class TaskShutdownError extends Error {
  constructor(message = "Connector is shutting down.") {
    super(message);
    this.name = "TaskShutdownError";
    this.code = "TASK_SHUTDOWN";
  }
}

export class TaskCancelledError extends Error {
  constructor(message = "Task cancelled.") {
    super(message);
    this.name = "TaskCancelledError";
    this.code = "TASK_CANCELLED";
  }
}

function timestamp() {
  return new Date().toISOString();
}

function truncateText(text, max, marker = "\n...[truncated]") {
  if (typeof text !== "string") text = String(text ?? "");
  if (text.length <= max) return text;
  const tail = marker.length < max ? marker : "";
  return `${text.slice(0, max - tail.length)}${tail}`;
}

function preview(text, limit) {
  if (typeof text !== "string") return null;
  const clean = text.replace(/\s+/g, " ").trim();
  return clean.length <= limit ? clean : `${clean.slice(0, limit - 1)}…`;
}

function normalizeUsage(usage) {
  return {
    input_tokens: Number(usage?.inputTokens ?? usage?.input_tokens) || 0,
    output_tokens: Number(usage?.outputTokens ?? usage?.output_tokens) || 0,
    total_tokens: Number(usage?.totalTokens ?? usage?.total_tokens) || 0,
  };
}

function zeroUsage() {
  return { input_tokens: 0, output_tokens: 0, total_tokens: 0 };
}

function errorInfo(message, code = "TASK_FAILED") {
  return { message, code };
}

function setTerminalFields(task, { status, error = null, result = null, usage = null, steps, finishedAt = timestamp() }) {
  task.status = status;
  task.error = error;
  task.result = result;
  task.usage = usage ? normalizeUsage(usage) : task.usage ?? zeroUsage();
  if (steps !== undefined) task.steps = steps;
  task.finished_at = finishedAt;
  task.updated_at = finishedAt;
  task.duration_ms = task.started_at
    ? Math.max(0, Date.parse(finishedAt) - Date.parse(task.started_at))
    : 0;
}

function cloneForResponse(task) {
  const copy = structuredClone(task);
  const progress = Array.isArray(copy.progress) ? copy.progress : [];
  copy.progress_count = progress.length;
  copy.progress = progress.slice(-PROGRESS_TAIL);
  return copy;
}

function summarizeTask(task) {
  return {
    id: task.id,
    status: task.status,
    provider: task.provider,
    provider_label: task.provider_label,
    kind: task.kind,
    model: task.model,
    account: task.account ?? null,
    account_label: task.account_label ?? null,
    mode: task.mode ?? null,
    workspace: task.workspace,
    workspace_is_scratch: Boolean(task.workspace_is_scratch),
    created_at: task.created_at,
    started_at: task.started_at ?? null,
    finished_at: task.finished_at ?? null,
    duration_ms: task.duration_ms ?? null,
    steps: task.steps ?? 0,
    task_preview: preview(task.task, 300),
    result_preview: preview(task.result, 300),
    error: task.error
      ? { message: preview(task.error.message, 300), code: task.error.code ?? null }
      : null,
    latest_progress: task.progress?.length
      ? preview(task.progress[task.progress.length - 1].message, 300)
      : null,
    cancel_requested: Boolean(task.cancel_requested),
  };
}

export class TaskManager {
  constructor({
    config,
    bridgeHome,
    registry,
    store = null,
    logger = null,
    processRunner = runProcess,
    processEnv = process.env,
    osHome,
  } = {}) {
    this.config = config;
    this.bridgeHome = bridgeHome;
    this.registry = registry;
    this.logger = logger;
    this.processRunner = processRunner;
    this.processEnv = processEnv;
    this.osHome = osHome;
    this.limits = config.limits;
    this.store = store ?? new TaskStore({ bridgeHome, logger });
    this.tasks = new Map();
    this.queue = [];
    this.running = new Map();
    this.runningPromises = new Set();
    this.waiters = new Map();
    this.privateTaskInputs = new Map();
    this.initialized = false;
    this.stopping = false;
    this.completedCount = 0;
    this.prunePromise = null;
    this.shutdownPromise = null;
  }

  async init() {
    await this.store.init();
    try {
      const removed = await this.store.prune({ maxTasks: this.limits.maxStoredTasks });
      for (const id of removed) this.tasks.delete(id);
    } catch (error) {
      if (this.logger) this.logger.warn("failed to prune old tasks", { error: error.message });
    }
    const loaded = await this.store.listAll();
    for (const task of loaded) {
      if (!Array.isArray(task.progress)) task.progress = [];
      this.tasks.set(task.id, task);
    }
    let recovered = 0;
    for (const task of this.tasks.values()) {
      if (task.status !== "queued" && task.status !== "running") continue;
      const when = timestamp();
      setTerminalFields(task, {
        status: "failed",
        error: errorInfo("Connector restarted before this task completed.", "TASK_INTERRUPTED"),
        finishedAt: when,
      });
      task.cancel_requested = false;
      task.progress.push({
        time: when,
        type: "status",
        message: "Connector restarted; marking the interrupted task as failed.",
      });
      recovered += 1;
      await this.#safeSave(task);
    }
    if (recovered > 0 && this.logger) {
      this.logger.warn("recovered interrupted tasks", { count: recovered });
    }
    await this.#pruneNow();
    this.initialized = true;
    return this;
  }

  #nowTaskOrThrow(id) {
    if (!isTaskId(id)) throw new TaskNotFoundError(id);
    const task = this.tasks.get(id);
    if (!task) throw new TaskNotFoundError(id);
    return task;
  }

  #ensureOpen() {
    if (!this.initialized) throw new Error("TaskManager.init() has not completed.");
    if (this.stopping) throw new TaskInputError("The connector is shutting down.", "TASK_SHUTDOWN");
  }

  async #safeSave(task) {
    try {
      await this.store.save(task);
    } catch (error) {
      if (this.logger) {
        this.logger.error("failed to persist task", { task: task.id, error: error.message });
      }
    }
  }

  #appendProgress(task, event) {
    const message = truncateText(
      this.registry.redact(String(event?.message ?? "")).replace(/\s+/g, " ").trim(),
      600,
    );
    if (!message) return;
    const entry = {
      time: timestamp(),
      type: typeof event?.type === "string" ? event.type : "event",
      message,
    };
    task.progress.push(entry);
    if (task.progress.length > this.limits.maxProgressEvents) {
      task.progress.splice(0, task.progress.length - this.limits.maxProgressEvents);
    }
    task.updated_at = entry.time;
  }

  #onProgress(task, event) {
    if (task.status !== "running") return;
    if (Number.isInteger(event?.step) && event.step > 0) {
      task.steps = Math.max(Number(task.steps) || 0, event.step);
    }
    this.#appendProgress(task, event);
  }

  async submit({ task, provider = null, workspace = null, shell, maxSteps } = {}) {
    this.#ensureOpen();
    if (typeof task !== "string" || task.trim() === "") {
      throw new TaskInputError("task must be a non-empty string.", "INVALID_TASK");
    }
    if (task.includes("\0")) throw new TaskInputError("task must not contain NUL characters.", "INVALID_TASK");
    if (task.length > this.limits.maxTaskChars) {
      throw new TaskInputError(
        `task is too long (${task.length} characters; limit ${this.limits.maxTaskChars}).`,
        "TASK_TOO_LONG",
      );
    }
    if (provider !== null && provider !== undefined && typeof provider !== "string") {
      throw new TaskInputError("provider must be a provider id string.", "INVALID_PROVIDER");
    }
    if (shell !== null && shell !== undefined && typeof shell !== "boolean") {
      throw new TaskInputError("shell must be a boolean.", "INVALID_SHELL");
    }
    let requestedMaxSteps = null;
    if (maxSteps !== null && maxSteps !== undefined) {
      if (typeof maxSteps !== "number" && typeof maxSteps !== "string") {
        throw new TaskInputError("max_steps must be an integer.", "INVALID_MAX_STEPS");
      }
      const numeric = Number(maxSteps);
      if (!Number.isInteger(numeric) || numeric < 1 || numeric > this.limits.maxSteps) {
        throw new TaskInputError(
          `max_steps must be an integer between 1 and ${this.limits.maxSteps}.`,
          "INVALID_MAX_STEPS",
        );
      }
      requestedMaxSteps = numeric;
    }

    const runtime = this.registry.select(provider ?? undefined);
    const taskId = randomId("task");
    const workspaceInfo = await resolveTaskWorkspace({
      config: this.config,
      bridgeHome: this.bridgeHome,
      taskId,
      requestedWorkspace: workspace ?? undefined,
      osHome: this.osHome,
    });
    const isCli = runtime.kind === "cli";
    const supportsShell = !isCli && runtime.summary.tools.includes("shell");
    if (shell === true && !isCli && !supportsShell) {
      throw new TaskInputError(
        `Provider "${runtime.id}" does not have the shell tool enabled. Add "shell" to its tools in config and restart, or omit shell.`,
        "SHELL_NOT_AVAILABLE",
      );
    }
    const effectiveShell = isCli ? false : supportsShell ? shell !== false : false;
    const effectiveMaxSteps = isCli
      ? null
      : Math.min(
          this.limits.maxSteps,
          runtime.maxSteps ?? Number.POSITIVE_INFINITY,
          requestedMaxSteps ?? Number.POSITIVE_INFINITY,
        );

    const now = timestamp();
    const record = {
      id: taskId,
      status: "queued",
      provider: runtime.id,
      provider_label: runtime.label,
      kind: runtime.kind,
      model: runtime.model,
      account: runtime.account ?? null,
      account_label: runtime.account_label ?? null,
      mode: runtime.summary?.mode ?? null,
      task: this.registry.redact(task),
      workspace: workspaceInfo.workspace,
      workspace_is_scratch: workspaceInfo.isScratch,
      options: {
        shell: effectiveShell,
        max_steps: effectiveMaxSteps,
      },
      created_at: now,
      started_at: null,
      finished_at: null,
      updated_at: now,
      duration_ms: null,
      result: null,
      error: null,
      usage: zeroUsage(),
      steps: 0,
      progress: [],
      progress_count: 0,
      files_changed: [],
      files_changed_truncated: false,
      cancel_requested: false,
    };

    try {
      await this.store.save(record);
    } catch (error) {
      throw new TaskInputError(`Could not persist the task: ${error.message}`, "TASK_PERSISTENCE_ERROR");
    }
    this.tasks.set(taskId, record);
    this.privateTaskInputs.set(taskId, task);
    this.queue.push(taskId);
    queueMicrotask(() => this.#schedule());
    return cloneForResponse(record);
  }

  #schedule() {
    if (this.stopping) return;
    while (
      this.running.size < this.limits.maxConcurrentTasks &&
      this.queue.length > 0
    ) {
      const id = this.queue.shift();
      const task = this.tasks.get(id);
      if (!task || task.status !== "queued") continue;
      this.#launch(task);
    }
  }

  #launch(task) {
    const startedAt = timestamp();
    task.status = "running";
    task.started_at = startedAt;
    task.updated_at = startedAt;
    this.#appendProgress(task, { type: "status", message: "Task started." });
    const controller = new AbortController();
    const timer = setTimeout(() => {
      controller.abort(
        new TaskTimeoutError(`Task exceeded ${this.limits.maxTaskMinutes} minutes.`),
      );
    }, this.limits.maxTaskMinutes * 60_000);
    timer.unref?.();
    this.running.set(task.id, { controller, timer, task });

    const work = this.#runManaged(task, controller).finally(() => {
      clearTimeout(timer);
      this.running.delete(task.id);
      this.runningPromises.delete(work);
      this.#schedule();
    });
    this.runningPromises.add(work);
    work.catch((error) => {
      if (this.logger) {
        this.logger.error("task runner crashed", { task: task.id, error: error.message });
      }
    });
  }

  async #runManaged(task, controller) {
    try {
      await this.#execute(task, controller);
    } catch (error) {
      if (this.logger) {
        this.logger.error("task execution failed unexpectedly", {
          task: task.id,
          error: error.message,
        });
      }
      await this.#forceFail(task, error);
    }
  }

  async #forceFail(task, error) {
    if (task.status !== "running") return;
    const message = truncateText(
      this.registry.redact(error?.message ?? "Task execution failed."),
      4000,
    );
    this.#appendProgress(task, { type: "status", message: "Task failed unexpectedly." });
    setTerminalFields(task, {
      status: "failed",
      error: errorInfo(message, "TASK_FAILED"),
      result: null,
    });
    task.cancel_requested = false;
    await this.#safeSave(task);
    this.#notifyWaiters(task);
    this.privateTaskInputs.delete(task.id);
    this.#recordCompletion();
  }

  #recordCompletion() {
    this.completedCount += 1;
    this.#maybePrune();
  }

  #maybePrune() {
    if (this.completedCount === 0 || this.completedCount % 10 !== 0) return;
    this.#pruneNow();
  }

  async #pruneNow() {
    if (this.prunePromise) return this.prunePromise;
    this.prunePromise = (async () => {
      try {
        const removed = await this.store.prune({ maxTasks: this.limits.maxStoredTasks });
        for (const id of removed) this.tasks.delete(id);
      } catch (error) {
        if (this.logger) this.logger.warn("task pruning failed", { error: error.message });
      } finally {
        this.prunePromise = null;
      }
    })();
    return this.prunePromise;
  }

  #notifyWaiters(task) {
    const set = this.waiters.get(task.id);
    if (!set) return;
    this.waiters.delete(task.id);
    for (const waiter of [...set]) {
      waiter.settleResolve(cloneForResponse(task));
    }
  }

  async #execute(task, controller) {
    const signal = controller.signal;
    const runtime = this.registry.providers.get(task.provider);
    const isCli = runtime?.kind === "cli";
    let toolbox = null;
    let beforeSnapshot = null;
    let afterSnapshot = null;
    let result = null;
    let failure = null;

    try {
      await this.#safeSave(task);
      if (task.status !== "running") {
        this.privateTaskInputs.delete(task.id);
        return;
      }
      if (!runtime) throw new Error(`Provider "${task.provider}" is no longer configured.`);
      const taskInput = this.privateTaskInputs.get(task.id);
      if (taskInput === undefined) throw new Error("Task input was unavailable.");

      const filesEnabled = !isCli && runtime.summary.tools.includes("files");
      const shellEnabled =
        !isCli && runtime.summary.tools.includes("shell") && task.options.shell === true;
      toolbox = await createToolBox({
        workspace: task.workspace,
        limits: this.limits,
        ignoreDirs: this.config.workspace.ignoreDirs,
        denyPaths: this.config.workspace.denyPaths,
        bridgeHome: this.bridgeHome,
        osHome: this.osHome,
        filesEnabled,
        shellEnabled,
        processRunner: this.processRunner,
        processEnv: this.processEnv,
      });
      if (task.status !== "running") {
        this.privateTaskInputs.delete(task.id);
        return;
      }
      if (signal.aborted) throw signal.reason;

      if (this.config.workspace.snapshot !== false) {
        try {
          beforeSnapshot = await snapshotWorkspace({
            workspace: task.workspace,
            ignoreDirs: this.config.workspace.ignoreDirs,
            maxFiles: this.limits.snapshotMaxFiles,
            isDenied: (absolute) => toolbox.isPathDenied(absolute, absolute),
          });
        } catch (error) {
          if (this.logger) {
            this.logger.warn("could not snapshot workspace before task", {
              task: task.id,
              error: error.message,
            });
          }
          beforeSnapshot = null;
        }
      }
      if (task.status !== "running") {
        this.privateTaskInputs.delete(task.id);
        return;
      }
      if (signal.aborted) throw signal.reason;

      const maxSteps = task.options.max_steps ?? (isCli ? 1 : this.limits.maxSteps);
      result = await runtime.run({
        task: taskInput,
        workspace: task.workspace,
        toolbox,
        maxSteps,
        signal,
        onEvent: (event) => this.#onProgress(task, event),
        limits: this.limits,
        processRunner: this.processRunner,
        processEnv: this.processEnv,
      });
    } catch (error) {
      failure = error;
    }

    if (task.status !== "running") {
      this.privateTaskInputs.delete(task.id);
      return;
    }
    if (task.cancel_requested && !failure) {
      failure = new TaskCancelledError("Cancelled by caller.");
    }

    const aborted = signal.aborted;
    const abortCode = signal.reason?.code;
    const skipAfterSnapshot = Boolean(
      failure && aborted && TERMINAL_REASON_CODES.has(abortCode),
    );
    if (beforeSnapshot && toolbox && !skipAfterSnapshot) {
      try {
        afterSnapshot = await snapshotWorkspace({
          workspace: task.workspace,
          ignoreDirs: this.config.workspace.ignoreDirs,
          maxFiles: this.limits.snapshotMaxFiles,
          isDenied: (absolute) => toolbox.isPathDenied(absolute, absolute),
        });
      } catch (error) {
        if (this.logger) {
          this.logger.warn("could not snapshot workspace after task", {
            task: task.id,
            error: error.message,
          });
        }
      }
    }

    if (task.status !== "running") {
      this.privateTaskInputs.delete(task.id);
      return;
    }

    if (!task.cancel_requested && !failure && signal.aborted) {
      failure =
        signal.reason instanceof Error ? signal.reason : new TaskTimeoutError("Task aborted.");
    }

    let status = "succeeded";
    let error = null;
    let finalResult = null;
    let usage = zeroUsage();
    let steps = Number(task.steps) || 0;

    if (!task.cancel_requested && !failure) {
      if (!result || typeof result.text !== "string" || result.text.trim() === "") {
        status = "failed";
        error = errorInfo("Provider returned no final text.", "EMPTY_FINAL_MESSAGE");
      } else {
        finalResult = truncateText(
          this.registry.redact(result.text),
          this.limits.maxResultChars,
          "\n...[result truncated]",
        );
        usage = normalizeUsage(result.usage);
        steps = Number.isFinite(Number(result.steps)) ? Number(result.steps) : steps;
      }
    } else {
      const code = task.cancel_requested
        ? "TASK_CANCELLED"
        : abortCode ?? failure?.code ?? "TASK_FAILED";
      const message = task.cancel_requested
        ? "Cancelled by caller."
        : failure?.message ?? signal.reason?.message ?? "Task failed.";
      if (code === "TASK_CANCELLED") {
        status = "cancelled";
      } else {
        status = "failed";
      }
      error = errorInfo(
        truncateText(this.registry.redact(String(message)), 4000),
        String(code),
      );
    }

    const snapshotDiff =
      beforeSnapshot && afterSnapshot
        ? diffSnapshots(beforeSnapshot, afterSnapshot, { maxChanges: MAX_REPORTED_CHANGES })
        : null;
    const toolChanges = toolbox?.getChangedFiles() ?? [];
    const merged = mergeFileChanges(snapshotDiff?.changes ?? [], toolChanges, {
      maxChanges: MAX_REPORTED_CHANGES,
    });
    const filesTruncated = Boolean(
      snapshotDiff?.truncated ||
        merged.truncated ||
        beforeSnapshot?.truncated ||
        afterSnapshot?.truncated,
    );

    if (task.status !== "running") {
      this.privateTaskInputs.delete(task.id);
      return;
    }

    if (status === "cancelled") {
      this.#appendProgress(task, { type: "status", message: "Task cancelled." });
    } else if (status === "succeeded") {
      this.#appendProgress(task, { type: "status", message: "Task succeeded." });
    } else {
      this.#appendProgress(task, { type: "status", message: "Task failed." });
    }

    setTerminalFields(task, {
      status,
      error,
      result: finalResult,
      usage,
      steps,
    });
    task.cancel_requested = task.cancel_requested && status === "cancelled";
    task.files_changed = merged.changes;
    task.files_changed_truncated = filesTruncated;
    await this.#safeSave(task);
    this.privateTaskInputs.delete(task.id);
    this.#notifyWaiters(task);
    this.#recordCompletion();
  }

  async get(id) {
    return cloneForResponse(this.#nowTaskOrThrow(id));
  }

  async list({ status = null, limit = 50 } = {}) {
    if (status !== null && status !== undefined) {
      if (!STATUS_VALUES.has(status)) {
        throw new TaskInputError(`Unknown status filter "${status}".`, "INVALID_STATUS");
      }
    }
    const numeric = Number(limit);
    if (!Number.isInteger(numeric) || numeric < 1 || numeric > 2000) {
      throw new TaskInputError("limit must be an integer between 1 and 2000.", "INVALID_LIMIT");
    }
    const tasks = [...this.tasks.values()]
      .filter((task) => !status || task.status === status)
      .sort((a, b) => String(b.created_at ?? "").localeCompare(String(a.created_at ?? "")))
      .slice(0, numeric);
    return tasks.map(summarizeTask);
  }

  async wait(id, timeoutMs = 20_000, signal) {
    const task = this.#nowTaskOrThrow(id);
    const numeric = Number(timeoutMs);
    if (!Number.isFinite(numeric) || numeric < 0) {
      throw new TaskInputError("timeoutMs must be a non-negative number.", "INVALID_TIMEOUT");
    }
    if (numeric > 2_147_483_647) {
      throw new TaskInputError("timeoutMs is too large.", "INVALID_TIMEOUT");
    }
    if (isTerminalStatus(task.status) || numeric === 0) return cloneForResponse(task);
    if (signal?.aborted) {
      throw signal.reason instanceof Error ? signal.reason : new Error("Aborted.");
    }
    return await new Promise((resolve, reject) => {
      const waiter = {
        resolve,
        reject,
        timer: null,
        onAbort: null,
      };
      const cleanup = () => {
        const set = this.waiters.get(task.id);
        if (set) {
          set.delete(waiter);
          if (set.size === 0) this.waiters.delete(task.id);
        }
        if (waiter.timer) clearTimeout(waiter.timer);
        if (signal && waiter.onAbort) signal.removeEventListener("abort", waiter.onAbort);
      };
      waiter.settleResolve = (snapshot) => {
        cleanup();
        resolve(snapshot);
      };
      waiter.settleReject = (error) => {
        cleanup();
        reject(error);
      };
      let set = this.waiters.get(task.id);
      if (!set) {
        set = new Set();
        this.waiters.set(task.id, set);
      }
      set.add(waiter);
      waiter.timer = setTimeout(() => {
        const current = this.tasks.get(task.id);
        if (!current) {
          waiter.settleReject(new TaskNotFoundError(task.id));
          return;
        }
        waiter.settleResolve(cloneForResponse(current));
      }, numeric);
      if (signal) {
        waiter.onAbort = () => {
          waiter.settleReject(
            signal.reason instanceof Error ? signal.reason : new Error("Aborted."),
          );
        };
        signal.addEventListener("abort", waiter.onAbort, { once: true });
      }
      // There is no await between the terminal check above and adding the
      // waiter, so a task cannot finish in between on the event loop.
      if (isTerminalStatus(task.status)) waiter.settleResolve(cloneForResponse(task));
    });
  }

  async cancel(id) {
    const task = this.#nowTaskOrThrow(id);
    if (isTerminalStatus(task.status)) return cloneForResponse(task);
    if (task.status === "queued") {
      this.queue = this.queue.filter((queuedId) => queuedId !== id);
      this.#appendProgress(task, { type: "status", message: "Cancelled before start." });
      setTerminalFields(task, {
        status: "cancelled",
        error: errorInfo("Cancelled by caller.", "TASK_CANCELLED"),
      });
      task.cancel_requested = true;
      await this.#safeSave(task);
      this.privateTaskInputs.delete(task.id);
      this.#notifyWaiters(task);
      this.#recordCompletion();
      return cloneForResponse(task);
    }
    task.cancel_requested = true;
    task.updated_at = timestamp();
    const run = this.running.get(task.id);
    if (run) {
      run.controller.abort(new TaskCancelledError("Cancelled by caller."));
    }
    return cloneForResponse(task);
  }

  shutdown({ reason = "Connector is shutting down.", graceMs = 5000 } = {}) {
    if (this.shutdownPromise) return this.shutdownPromise;
    this.shutdownPromise = this.#shutdown({ reason, graceMs });
    return this.shutdownPromise;
  }

  async #shutdown({ reason, graceMs }) {
    this.stopping = true;
    const queued = this.queue;
    this.queue = [];
    for (const id of queued) {
      const task = this.tasks.get(id);
      if (!task || task.status !== "queued") continue;
      this.#appendProgress(task, { type: "status", message: reason });
      setTerminalFields(task, {
        status: "failed",
        error: errorInfo(reason, "TASK_SHUTDOWN"),
      });
      await this.#safeSave(task);
      this.privateTaskInputs.delete(task.id);
      this.#notifyWaiters(task);
    }

    for (const info of this.running.values()) {
      info.controller.abort(new TaskShutdownError(reason));
    }
    const promises = [...this.runningPromises];
    if (promises.length > 0) {
      let timeoutHandle;
      await Promise.race([
        Promise.allSettled(promises),
        new Promise((resolve) => {
          timeoutHandle = setTimeout(resolve, Math.max(0, graceMs));
          timeoutHandle.unref?.();
        }),
      ]);
      clearTimeout(timeoutHandle);
    }

    for (const [id, info] of [...this.running]) {
      const task = info.task;
      clearTimeout(info.timer);
      if (task.status === "running") {
        this.#appendProgress(task, { type: "status", message: reason });
        setTerminalFields(task, {
          status: "failed",
          error: errorInfo(reason, "TASK_SHUTDOWN"),
          result: null,
        });
        await this.#safeSave(task);
        this.#notifyWaiters(task);
        this.privateTaskInputs.delete(task.id);
      }
      this.running.delete(id);
    }
  }
}

export { cloneForResponse, summarizeTask };
