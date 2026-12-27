import { promises as fs } from "node:fs";
import path from "node:path";
import { toPosixPath } from "../util/path.mjs";

/**
 * Build a bounded metadata snapshot of files in a workspace. Directory
 * symlinks are not followed. This is used only to report changed files back to
 * the caller; it is not a security boundary.
 */
export async function snapshotWorkspace({
  workspace,
  ignoreDirs = [],
  maxFiles = 5000,
  isDenied = () => false,
}) {
  const root = await fs.realpath(workspace);
  const ignore = new Set(ignoreDirs.map((name) => name.toLowerCase()));
  const entries = new Map();
  const stack = [root];
  let truncated = false;
  let unreadableDirectories = 0;

  while (stack.length > 0) {
    if (entries.size >= maxFiles) {
      truncated = true;
      break;
    }
    const dir = stack.pop();
    let dirents;
    try {
      dirents = await fs.readdir(dir, { withFileTypes: true });
    } catch {
      unreadableDirectories += 1;
      continue;
    }
    dirents.sort((a, b) => a.name.localeCompare(b.name));
    for (const dirent of dirents) {
      if (entries.size >= maxFiles) {
        truncated = true;
        break;
      }
      const absolute = path.join(dir, dirent.name);
      if (dirent.isSymbolicLink()) continue;
      if (dirent.isDirectory()) {
        if (!ignore.has(dirent.name.toLowerCase()) && !isDenied(absolute)) {
          stack.push(absolute);
        }
        continue;
      }
      if (!dirent.isFile()) continue;
      if (isDenied(absolute)) continue;
      let stat;
      try {
        stat = await fs.stat(absolute);
      } catch {
        continue;
      }
      const relative = toPosixPath(path.relative(root, absolute));
      entries.set(relative, { size: stat.size, mtimeMs: stat.mtimeMs });
    }
  }
  return { entries, truncated, unreadableDirectories };
}

export function diffSnapshots(before, after, { maxChanges = 200 } = {}) {
  const changes = [];
  let more = false;
  for (const [relative, meta] of after.entries) {
    if (!before.entries.has(relative)) {
      changes.push({ path: relative, change: "added" });
    } else {
      const old = before.entries.get(relative);
      if (old.size !== meta.size || old.mtimeMs !== meta.mtimeMs) {
        changes.push({ path: relative, change: "modified" });
      }
    }
    if (changes.length > maxChanges) {
      more = true;
      changes.pop();
      break;
    }
  }
  if (!more) {
    for (const relative of before.entries.keys()) {
      if (!after.entries.has(relative)) {
        changes.push({ path: relative, change: "deleted" });
        if (changes.length > maxChanges) {
          more = true;
          changes.pop();
          break;
        }
      }
    }
  }
  changes.sort((a, b) => a.path.localeCompare(b.path));
  return { changes, truncated: more };
}

export function mergeFileChanges(snapshotChanges = [], toolChanges = [], { maxChanges = 200 } = {}) {
  const merged = new Map();
  for (const item of toolChanges) {
    if (item && item.path) merged.set(item.path, { path: item.path, change: item.change });
  }
  for (const item of snapshotChanges) {
    if (item && item.path) merged.set(item.path, { path: item.path, change: item.change });
  }
  const all = [...merged.values()].sort((a, b) => a.path.localeCompare(b.path));
  if (all.length > maxChanges) {
    return { changes: all.slice(0, maxChanges), truncated: true };
  }
  return { changes: all, truncated: false };
}

