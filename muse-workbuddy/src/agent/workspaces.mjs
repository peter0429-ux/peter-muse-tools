import { promises as fs } from "node:fs";
import os from "node:os";
import path from "node:path";
import { bridgePaths, defaultDenyPaths, expandUserPath } from "../config.mjs";
import { ensureDir } from "../util/fs.mjs";
import { isWithin } from "../util/path.mjs";

export class WorkspaceError extends Error {
  constructor(message, code = "WORKSPACE_ERROR") {
    super(message);
    this.name = "WorkspaceError";
    this.code = code;
  }
}

async function realpathOrNull(target) {
  try {
    return await fs.realpath(target);
  } catch {
    // Missing and unreadable paths are handled as "not available". Denial
    // checks fall back to the lexical path so they fail closed.
    return null;
  }
}

async function realpathForCheck(target) {
  try {
    return await fs.realpath(target);
  } catch {
    return path.resolve(target);
  }
}

async function resolveAllowedRoots(allowedRoots) {
  const resolved = [];
  for (const allowed of allowedRoots) {
    const real = await realpathOrNull(allowed);
    if (!real) continue;
    try {
      const stat = await fs.stat(real);
      if (!stat.isDirectory()) continue;
    } catch {
      continue;
    }
    resolved.push(real);
  }
  return [...new Set(resolved)];
}

/**
 * Resolve the workspace for one task. Explicit paths must already exist and
 * live under an allowed root. With no explicit path (and no configured
 * workspace.default), a private scratch directory is created.
 */
export async function resolveTaskWorkspace({
  config,
  bridgeHome,
  taskId,
  requestedWorkspace,
  osHome = os.homedir(),
} = {}) {
  const paths = bridgePaths(bridgeHome);
  const bridgeHomeReal = (await realpathOrNull(bridgeHome)) ?? path.resolve(bridgeHome);
  const dataWorkspacesReal = (await realpathOrNull(paths.workspaces)) ?? path.resolve(paths.workspaces);

  if (taskId !== undefined && !/^[a-zA-Z0-9_-]+$/.test(taskId)) {
    throw new WorkspaceError("Invalid task id for workspace creation.");
  }

  let target;
  let isScratch = false;
  const explicit = requestedWorkspace ?? config.workspace.default ?? null;
  if (explicit === null || explicit === undefined) {
    isScratch = true;
    target = path.join(paths.workspaces, taskId);
    await ensureDir(target, 0o700);
  } else {
    if (typeof explicit !== "string" || explicit.trim() === "") {
      throw new WorkspaceError("workspace must be a non-empty path string.", "INVALID_WORKSPACE");
    }
    if (explicit.includes("\0")) {
      throw new WorkspaceError("workspace must not contain NUL.", "INVALID_WORKSPACE");
    }
    const expanded = expandUserPath(explicit, osHome);
    let candidate;
    if (path.isAbsolute(expanded)) {
      candidate = path.normalize(expanded);
    } else {
      const firstRoot = config.workspace.allowedRoots[0] ?? path.join(osHome, "workspace");
      candidate = path.resolve(firstRoot, expanded);
    }
    const real = await realpathOrNull(candidate);
    if (!real) {
      throw new WorkspaceError(
        `Workspace does not exist: ${candidate}. Create it first or omit workspace to use a scratch directory.`,
        "WORKSPACE_NOT_FOUND",
      );
    }
    let stat;
    try {
      stat = await fs.stat(real);
    } catch {
      throw new WorkspaceError(`Workspace is not accessible: ${candidate}.`, "WORKSPACE_NOT_FOUND");
    }
    if (!stat.isDirectory()) {
      throw new WorkspaceError(`Workspace is not a directory: ${candidate}.`, "NOT_A_DIRECTORY");
    }
    const allowedRoots = await resolveAllowedRoots(config.workspace.allowedRoots);
    if (!allowedRoots.some((allowed) => isWithin(allowed, real))) {
      throw new WorkspaceError(
        `Workspace is outside the allowed roots. Allowed roots: ${
          config.workspace.allowedRoots.join(", ") || "(none)"
        }.`,
        "WORKSPACE_NOT_ALLOWED",
      );
    }
    target = real;
    if (isWithin(bridgeHomeReal, real) || isWithin(path.resolve(bridgeHome), real)) {
      throw new WorkspaceError(
        "Workspace cannot be inside the connector data directory. Use an allowed project directory or omit workspace for a scratch workspace.",
        "WORKSPACE_NOT_ALLOWED",
      );
    }
  }

  const root = await fs.realpath(target);
  const rootStat = await fs.stat(root);
  if (!rootStat.isDirectory()) {
    throw new WorkspaceError("Workspace is not a directory.", "NOT_A_DIRECTORY");
  }
  if (isScratch) {
    if (!isWithin(dataWorkspacesReal, root) || root === dataWorkspacesReal) {
      throw new WorkspaceError("Scratch workspace escaped the connector data directory.");
    }
  } else {
    if (isWithin(bridgeHomeReal, root)) {
      throw new WorkspaceError(
        "Workspace cannot be inside the connector data directory.",
        "WORKSPACE_NOT_ALLOWED",
      );
    }
    const denyTargets = [
      ...defaultDenyPaths({ bridgeHome, osHome }),
      ...config.workspace.denyPaths,
    ];
    for (const deny of denyTargets) {
      const denyReal = await realpathForCheck(deny);
      if (isWithin(denyReal, root) || isWithin(path.resolve(deny), root)) {
        throw new WorkspaceError(
          `Workspace resolves to a protected location (${deny}). Choose a project directory instead.`,
          "WORKSPACE_PROTECTED",
        );
      }
    }
  }

  return {
    workspace: root,
    isScratch,
    requested: explicit ?? null,
  };
}
