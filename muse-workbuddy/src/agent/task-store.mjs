import { promises as fs } from "node:fs";
import path from "node:path";
import { bridgePaths } from "../config.mjs";
import { ensureDir, pathExists, readJsonFile, writeJsonAtomic } from "../util/fs.mjs";
import { isTaskId } from "../util/id.mjs";

export const TERMINAL_STATUSES = new Set(["succeeded", "failed", "cancelled"]);

export function isTerminalStatus(status) {
  return TERMINAL_STATUSES.has(status);
}

export class TaskStore {
  constructor({ bridgeHome, logger = null } = {}) {
    this.home = bridgeHome;
    this.dir = bridgePaths(bridgeHome).tasks;
    this.logger = logger;
  }

  async init() {
    await ensureDir(this.dir, 0o700);
  }

  fileFor(id) {
    return path.join(this.dir, `${id}.json`);
  }

  async save(task) {
    if (!task || !isTaskId(task.id)) throw new Error("Task has an invalid id.");
    await this.init();
    await writeJsonAtomic(this.fileFor(task.id), task, 0o600);
  }

  async read(id) {
    if (!isTaskId(id)) return null;
    const file = this.fileFor(id);
    if (!(await pathExists(file))) return null;
    return await readJsonFile(file);
  }

  async listAll({ status = null, limit = Infinity } = {}) {
    await this.init();
    let names;
    try {
      names = await fs.readdir(this.dir);
    } catch (error) {
      if (error.code === "ENOENT") return [];
      throw error;
    }
    const ids = names
      .filter((name) => name.endsWith(".json"))
      .map((name) => name.slice(0, -".json".length))
      .filter((id) => isTaskId(id));
    const tasks = [];
    for (const id of ids) {
      try {
        const task = await readJsonFile(path.join(this.dir, `${id}.json`));
        if (!task || !isTaskId(task.id) || typeof task.status !== "string") {
          throw new Error("missing task fields");
        }
        if (status && task.status !== status) continue;
        tasks.push(task);
      } catch (error) {
        if (this.logger) {
          this.logger.warn("failed to read task file", {
            file: path.join(this.dir, `${id}.json`),
            error: error.message,
          });
        }
      }
    }
    tasks.sort((a, b) => String(b.created_at ?? "").localeCompare(String(a.created_at ?? "")));
    if (Number.isFinite(limit)) return tasks.slice(0, Math.max(0, limit));
    return tasks;
  }

  async prune({ maxTasks }) {
    if (!Number.isFinite(maxTasks) || maxTasks < 1) return [];
    const tasks = await this.listAll();
    const terminal = tasks
      .filter((task) => isTerminalStatus(task.status))
      .sort((a, b) => String(a.created_at ?? "").localeCompare(String(b.created_at ?? "")));
    const excess = terminal.length - maxTasks;
    if (excess <= 0) return [];
    const removed = [];
    for (const task of terminal.slice(0, excess)) {
      await fs.rm(this.fileFor(task.id), { force: true });
      removed.push(task.id);
    }
    if (this.logger && removed.length > 0) {
      this.logger.info("pruned old task records", { removed: removed.length });
    }
    return removed;
  }

  async remove(id) {
    if (!isTaskId(id)) return;
    await fs.rm(this.fileFor(id), { force: true });
  }
}
