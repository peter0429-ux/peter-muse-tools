import { constants as fsConstants, promises as fs } from "node:fs";
import os from "node:os";
import path from "node:path";
import { bridgePaths, defaultDenyPaths } from "../config.mjs";
import { pickEnv, runProcess, SHELL_ENV_NAMES } from "../runtime/process.mjs";
import { isWithin, relativeInside, toPosixPath } from "../util/path.mjs";

export class ToolError extends Error {
  constructor(message, code = "TOOL_ERROR") {
    super(message);
    this.name = "ToolError";
    this.code = code;
  }
}

async function realpathOrSelf(target) {
  try {
    return await fs.realpath(target);
  } catch (error) {
    if (error.code === "ENOENT" || error.code === "ENOTDIR") return path.resolve(target);
    return path.resolve(target);
  }
}

async function lstatOrNull(target) {
  try {
    return await fs.lstat(target);
  } catch (error) {
    if (error.code === "ENOENT" || error.code === "ENOTDIR") return null;
    throw error;
  }
}

async function canonicalForCandidate(absPath) {
  const missing = [];
  let current = absPath;
  while (true) {
    try {
      const real = await fs.realpath(current);
      if (missing.length > 0) {
        const stat = await fs.stat(real);
        if (!stat.isDirectory()) {
          throw new ToolError("A parent path is not a directory.");
        }
      }
      return path.join(real, ...missing);
    } catch (error) {
      if (error instanceof ToolError) throw error;
      if (error.code !== "ENOENT" && error.code !== "ENOTDIR") throw error;
      const parent = path.dirname(current);
      if (parent === current) throw error;
      missing.unshift(path.basename(current));
      current = parent;
    }
  }
}

function isIgnoredSegment(relativePath) {
  return relativePath
    .split(path.sep)
    .some((segment) => segment.toLowerCase() === ".git");
}

function stringArg(args, name, { required = true, defaultValue, maxLength = 10000 } = {}) {
  const value = args[name];
  if (value === undefined || value === null) {
    if (defaultValue !== undefined) return defaultValue;
    if (required) throw new ToolError(`Missing required argument "${name}".`, "INVALID_ARGUMENT");
    return undefined;
  }
  if (typeof value !== "string") {
    throw new ToolError(`Argument "${name}" must be a string.`, "INVALID_ARGUMENT");
  }
  if (value.length > maxLength) {
    throw new ToolError(`Argument "${name}" is too long (max ${maxLength} characters).`, "INVALID_ARGUMENT");
  }
  return value;
}

function integerArg(args, name, { defaultValue, min, max, required = false } = {}) {
  const value = args[name];
  if (value === undefined || value === null) {
    if (defaultValue !== undefined) return defaultValue;
    if (required) throw new ToolError(`Missing required argument "${name}".`, "INVALID_ARGUMENT");
    return undefined;
  }
  const number = typeof value === "string" && value.trim() !== "" ? Number(value) : value;
  if (!Number.isFinite(number) || !Number.isInteger(number)) {
    throw new ToolError(`Argument "${name}" must be an integer.`, "INVALID_ARGUMENT");
  }
  if (min !== undefined && number < min) {
    throw new ToolError(`Argument "${name}" must be >= ${min}.`, "INVALID_ARGUMENT");
  }
  if (max !== undefined && number > max) {
    throw new ToolError(`Argument "${name}" must be <= ${max}.`, "INVALID_ARGUMENT");
  }
  return number;
}

function booleanArg(args, name, defaultValue = false) {
  const value = args[name];
  if (value === undefined || value === null) return defaultValue;
  if (typeof value !== "boolean") {
    throw new ToolError(`Argument "${name}" must be a boolean.`, "INVALID_ARGUMENT");
  }
  return value;
}

function toolJson(value) {
  return JSON.stringify(value, null, 2);
}

function countOccurrences(haystack, needle) {
  let count = 0;
  let index = 0;
  while (true) {
    const found = haystack.indexOf(needle, index);
    if (found === -1) break;
    count += 1;
    index = found + needle.length;
  }
  return count;
}

function isBinaryBuffer(buffer) {
  return buffer.includes(0);
}

export async function createToolBox({
  workspace,
  limits,
  ignoreDirs = [],
  denyPaths = [],
  bridgeHome,
  osHome = os.homedir(),
  filesEnabled = true,
  shellEnabled = false,
  processRunner = runProcess,
  processEnv = process.env,
} = {}) {
  const root = await fs.realpath(workspace);
  const rootStat = await fs.stat(root);
  if (!rootStat.isDirectory()) throw new ToolError("Workspace is not a directory.");

  const paths = bridgePaths(bridgeHome);
  const bridgeHomeResolved = await realpathOrSelf(bridgeHome);
  const dataWorkspacesResolved = await realpathOrSelf(paths.workspaces);
  const workspaceInData =
    root !== dataWorkspacesResolved && isWithin(dataWorkspacesResolved, root);
  if (isWithin(bridgeHomeResolved, root) && !workspaceInData) {
    throw new ToolError(
      "Workspace cannot be inside the connector data directory (except its own scratch workspace).",
    );
  }

  const denyList = [...defaultDenyPaths({ bridgeHome, osHome }), ...denyPaths];
  const compiledDenies = [];
  for (const target of denyList) {
    const lexical = path.resolve(target);
    compiledDenies.push({ lexical, real: await realpathOrSelf(lexical) });
  }
  const ignoreSet = new Set(ignoreDirs.map((name) => name.toLowerCase()));

  function isBridgeProtected(candidate) {
    if (!isWithin(bridgeHomeResolved, candidate) && !isWithin(bridgeHome, candidate)) {
      return false;
    }
    if (workspaceInData && isWithin(root, candidate)) return false;
    return true;
  }

  function isDeniedPair(candidate, canonical) {
    for (const candidatePath of [candidate, canonical]) {
      if (!candidatePath) continue;
      for (const deny of compiledDenies) {
        if (isWithin(deny.lexical, candidatePath) || isWithin(deny.real, candidatePath)) {
          return true;
        }
      }
      if (isBridgeProtected(candidatePath)) return true;
    }
    return false;
  }

  function isDeniedLexical(candidate) {
    for (const deny of compiledDenies) {
      if (isWithin(deny.lexical, candidate)) return true;
    }
    if (isBridgeProtected(candidate)) return true;
    return false;
  }

  if (isDeniedPair(root, root)) {
    throw new ToolError(
      "Workspace resolves to a protected path. Choose a project directory outside protected credential directories.",
    );
  }

  async function resolveInputPath(input, { allowMissing = false } = {}) {
    if (typeof input !== "string" || input.length === 0) {
      throw new ToolError("Path must be a non-empty string.", "INVALID_ARGUMENT");
    }
    if (input.includes("\0")) throw new ToolError("Path must not contain NUL.", "INVALID_ARGUMENT");
    if (input.startsWith("~")) {
      throw new ToolError(
        "Paths starting with ~ are not expanded. Use a path relative to the workspace or an absolute path inside it.",
        "INVALID_ARGUMENT",
      );
    }
    const lexical = path.isAbsolute(input)
      ? path.normalize(input)
      : path.resolve(root, input);
    if (!isWithin(root, lexical)) {
      throw new ToolError("Path escapes the task workspace.", "PATH_ESCAPE");
    }
    const existing = await lstatOrNull(lexical);
    if (existing?.isSymbolicLink()) {
      throw new ToolError("File tools do not follow symlinks.", "SYMLINK_NOT_ALLOWED");
    }
    if (isDeniedPair(lexical)) {
      throw new ToolError("Path is protected and cannot be accessed by file tools.", "PATH_PROTECTED");
    }
    const canonical = await canonicalForCandidate(lexical);
    if (!isWithin(root, canonical)) {
      throw new ToolError("Path resolves outside the task workspace.", "PATH_ESCAPE");
    }
    if (isDeniedPair(lexical, canonical)) {
      throw new ToolError("Path is protected and cannot be accessed by file tools.", "PATH_PROTECTED");
    }
    if (!existing && !allowMissing) {
      throw new ToolError("File or directory does not exist.", "NOT_FOUND");
    }
    return { lexical, canonical, existing };
  }

  function ensureNotGitMetadata(pathInfo) {
    const relative = relativeInside(root, pathInfo.lexical) ?? relativeInside(root, pathInfo.canonical);
    if (relative === null) return;
    if (isIgnoredSegment(relative)) {
      throw new ToolError("File tools refuse to modify .git metadata.", "GIT_PROTECTED");
    }
  }

  function relativeDisplay(pathInfo) {
    const relative = relativeInside(root, pathInfo.lexical);
    return relative === null ? "." : toPosixPath(relative || ".");
  }

  const changedFiles = new Map();
  const recordChange = (relativePath, change) => {
    if (!relativePath || relativePath === ".") return;
    changedFiles.set(relativePath, change);
  };

  async function writeExistingOrNew(pathInfo, content) {
    ensureNotGitMetadata(pathInfo);
    if (pathInfo.existing?.isDirectory()) {
      throw new ToolError("Path is a directory; cannot write a file there.", "IS_DIRECTORY");
    }
    if (pathInfo.existing && !pathInfo.existing.isFile()) {
      throw new ToolError("Path is not a regular file.", "NOT_A_FILE");
    }
    const bytes = Buffer.byteLength(content, "utf8");
    if (bytes > limits.maxWriteBytes) {
      throw new ToolError(
        `Content is too large (${bytes} bytes; limit ${limits.maxWriteBytes}).`,
        "CONTENT_TOO_LARGE",
      );
    }
    const parent = path.dirname(pathInfo.lexical);
    if (!pathInfo.existing) {
      const parentCanonical = await canonicalForCandidate(parent);
      if (!isWithin(root, parentCanonical)) {
        throw new ToolError("Parent path escapes the task workspace.", "PATH_ESCAPE");
      }
      if (isDeniedPair(parent, parentCanonical)) {
        throw new ToolError("Parent path is protected.", "PATH_PROTECTED");
      }
      await fs.mkdir(parent, { recursive: true });
      const parentReal = await fs.realpath(parent);
      if (!isWithin(root, parentReal) || isDeniedPair(parent, parentReal)) {
        throw new ToolError("Parent path resolves outside the task workspace or is protected.");
      }
      const appeared = await lstatOrNull(pathInfo.lexical);
      if (appeared) {
        if (appeared.isSymbolicLink()) {
          throw new ToolError("File tools do not follow symlinks.", "SYMLINK_NOT_ALLOWED");
        }
        if (appeared.isDirectory()) {
          throw new ToolError("Path is a directory; cannot write a file there.", "IS_DIRECTORY");
        }
      }
    }
    const relative = relativeDisplay(pathInfo);
    const isNew = !pathInfo.existing;
    const flags =
      fsConstants.O_WRONLY |
      fsConstants.O_CREAT |
      fsConstants.O_TRUNC |
      (fsConstants.O_NOFOLLOW ?? 0);
    const mode = pathInfo.existing?.isFile()
      ? pathInfo.existing.mode & 0o777
      : 0o644;
    const handle = await fs.open(pathInfo.lexical, flags, mode);
    try {
      await handle.writeFile(content, "utf8");
      await handle.chmod(mode).catch(() => {});
    } finally {
      await handle.close().catch(() => {});
    }
    recordChange(relative, isNew ? "added" : "modified");
    return { path: relative, bytes, action: isNew ? "created" : "modified" };
  }

  const fileMethods = {
    async list_files(args = {}) {
      const requested = stringArg(args, "path", { required: false, defaultValue: "." });
      const depth = integerArg(args, "depth", { min: 1, max: 5, defaultValue: 2 });
      const maxEntries = integerArg(args, "max_entries", {
        min: 1,
        max: 5000,
        defaultValue: Math.min(limits.maxListEntries, 2000),
      });
      const pathInfo = await resolveInputPath(requested);
      if (!pathInfo.existing?.isDirectory()) {
        throw new ToolError("list_files requires a directory path.", "NOT_A_DIRECTORY");
      }
      const entries = [];
      let truncated = false;
      let skipped = 0;
      const queue = [{ dir: pathInfo.lexical, depth: 1 }];
      let cursor = 0;
      while (cursor < queue.length) {
        const { dir, depth: level } = queue[cursor++];
        let dirents;
        try {
          dirents = await fs.readdir(dir, { withFileTypes: true });
        } catch (error) {
          if (level === 1) throw error;
          skipped += 1;
          continue;
        }
        dirents.sort((a, b) => a.name.localeCompare(b.name));
        for (const dirent of dirents) {
          const absolute = path.join(dir, dirent.name);
          if (isDeniedLexical(absolute)) continue;
          if (dirent.isDirectory() && ignoreSet.has(dirent.name.toLowerCase())) continue;
          if (entries.length >= maxEntries) {
            truncated = true;
            break;
          }
          const relative = toPosixPath(path.relative(root, absolute));
          if (dirent.isDirectory()) {
            entries.push(`${relative}/`);
            if (level < depth) queue.push({ dir: absolute, depth: level + 1 });
          } else if (dirent.isSymbolicLink()) {
            entries.push(`${relative}@`);
          } else if (dirent.isFile()) {
            entries.push(relative);
          }
        }
        if (truncated) break;
      }
      return toolJson({
        path: relativeDisplay(pathInfo),
        entries,
        truncated,
        ...(skipped > 0 ? { skipped_directories: skipped } : {}),
      });
    },

    async read_file(args = {}) {
      const requested = stringArg(args, "path");
      const startLine = integerArg(args, "start_line", { min: 1, defaultValue: 1 });
      const endLineArg = integerArg(args, "end_line", { min: 1, required: false });
      const pathInfo = await resolveInputPath(requested);
      if (!pathInfo.existing?.isFile()) {
        throw new ToolError("read_file requires a regular file.", "NOT_A_FILE");
      }
      if (pathInfo.existing.size > limits.maxReadBytes) {
        throw new ToolError(
          `File is too large (${pathInfo.existing.size} bytes; limit ${limits.maxReadBytes}). Use search_files or read a smaller file.`,
          "FILE_TOO_LARGE",
        );
      }
      const buffer = await fs.readFile(pathInfo.lexical);
      if (isBinaryBuffer(buffer)) {
        throw new ToolError("File appears to be binary and cannot be read as text.", "BINARY_FILE");
      }
      const text = buffer.toString("utf8");
      let lines = text === "" ? [] : text.split("\n");
      if (lines.length > 0 && text.endsWith("\n")) lines.pop();
      const totalLines = lines.length;
      if (totalLines === 0) {
        if (startLine > 1) {
          throw new ToolError(`start_line is beyond EOF (file has 0 lines).`, "OUT_OF_RANGE");
        }
        return toolJson({
          path: relativeDisplay(pathInfo),
          start_line: 1,
          end_line: 0,
          total_lines: 0,
          content: "",
          truncated: false,
        });
      }
      if (startLine > totalLines) {
        throw new ToolError(
          `start_line is beyond EOF (file has ${totalLines} lines).`,
          "OUT_OF_RANGE",
        );
      }
      const endLine = Math.min(endLineArg ?? Math.min(totalLines, startLine + 399), totalLines);
      if (endLine < startLine) {
        throw new ToolError("end_line must be >= start_line.", "INVALID_ARGUMENT");
      }
      const budget = Math.max(1000, limits.maxToolOutputChars - 500);
      const width = String(totalLines).length;
      const output = [];
      let used = 0;
      let stoppedAt = startLine - 1;
      let lineWasTruncated = false;
      for (let lineNumber = startLine; lineNumber <= endLine; lineNumber += 1) {
        const prefix = `${String(lineNumber).padStart(width)} | `;
        const rawLine = lines[lineNumber - 1];
        const separator = output.length > 0 ? 1 : 0;
        const remaining = budget - used - separator;
        if (remaining <= prefix.length) {
          lineWasTruncated = true;
          break;
        }
        const availableForLine = remaining - prefix.length;
        if (rawLine.length > availableForLine) {
          output.push(`${prefix}${rawLine.slice(0, Math.max(0, availableForLine - 1))}…`);
          used += prefix.length + Math.max(0, availableForLine - 1) + 1 + separator;
          stoppedAt = lineNumber;
          lineWasTruncated = true;
          break;
        }
        output.push(`${prefix}${rawLine}`);
        used += prefix.length + rawLine.length + separator;
        stoppedAt = lineNumber;
      }
      const reachedEndOfFile = stoppedAt >= totalLines;
      const requestedEnd = Math.min(endLineArg ?? totalLines, totalLines);
      const truncated = lineWasTruncated || !reachedEndOfFile || stoppedAt < requestedEnd;
      return toolJson({
        path: relativeDisplay(pathInfo),
        start_line: startLine,
        end_line: stoppedAt,
        total_lines: totalLines,
        content: output.join("\n"),
        truncated,
        ...(stoppedAt < totalLines ? { next_start_line: stoppedAt + 1 } : {}),
      });
    },

    async search_files(args = {}) {
      const query = stringArg(args, "query", { maxLength: 1000 });
      if (query.length === 0) throw new ToolError("query must be non-empty.", "INVALID_ARGUMENT");
      const requested = stringArg(args, "path", { required: false, defaultValue: "." });
      const caseSensitive = booleanArg(args, "case_sensitive", false);
      const maxResults = integerArg(args, "max_results", {
        min: 1,
        max: 1000,
        defaultValue: limits.maxSearchResults,
      });
      const pathInfo = await resolveInputPath(requested);
      if (!pathInfo.existing?.isDirectory()) {
        throw new ToolError("search_files requires a directory path.", "NOT_A_DIRECTORY");
      }
      const needle = caseSensitive ? query : query.toLowerCase();
      const maxFileBytes = Math.min(limits.maxReadBytes, 2 * 1024 * 1024);
      const stack = [pathInfo.lexical];
      const matches = [];
      let filesScanned = 0;
      let bytesSearched = 0;
      let truncated = false;
      while (stack.length > 0) {
        if (truncated) break;
        const current = stack.pop();
        let dirents;
        try {
          dirents = await fs.readdir(current, { withFileTypes: true });
        } catch {
          continue;
        }
        dirents.sort((a, b) => a.name.localeCompare(b.name));
        for (const dirent of dirents) {
          const absolute = path.join(current, dirent.name);
          if (isDeniedLexical(absolute)) continue;
          if (dirent.isSymbolicLink()) continue;
          if (dirent.isDirectory()) {
            if (!ignoreSet.has(dirent.name.toLowerCase())) stack.push(absolute);
            continue;
          }
          if (!dirent.isFile()) continue;
          if (filesScanned >= limits.maxSearchFiles || bytesSearched >= limits.maxSearchBytes) {
            truncated = true;
            break;
          }
          let stat;
          try {
            stat = await fs.stat(absolute);
          } catch {
            continue;
          }
          if (stat.size > maxFileBytes) continue;
          let buffer;
          try {
            buffer = await fs.readFile(absolute);
          } catch {
            continue;
          }
          filesScanned += 1;
          bytesSearched += buffer.length;
          if (isBinaryBuffer(buffer)) continue;
          const lines = buffer.toString("utf8").split("\n");
          const relative = toPosixPath(path.relative(root, absolute));
          for (let index = 0; index < lines.length; index += 1) {
            const rawLine = lines[index];
            const comparison = caseSensitive ? rawLine : rawLine.toLowerCase();
            if (comparison.includes(needle)) {
              matches.push({
                path: relative,
                line: index + 1,
                text: rawLine.replace(/\r$/, "").slice(0, 500),
              });
              if (matches.length >= maxResults) {
                truncated = true;
                break;
              }
            }
          }
          if (truncated) break;
        }
      }
      return toolJson({
        path: relativeDisplay(pathInfo),
        query,
        case_sensitive: caseSensitive,
        matches,
        files_scanned: filesScanned,
        truncated,
      });
    },

    async write_file(args = {}) {
      const requested = stringArg(args, "path");
      const content = stringArg(args, "content", { maxLength: limits.maxWriteBytes + 1 });
      const pathInfo = await resolveInputPath(requested, { allowMissing: true });
      const result = await writeExistingOrNew(pathInfo, content);
      return toolJson(result);
    },

    async replace_in_file(args = {}) {
      const requested = stringArg(args, "path");
      const oldText = stringArg(args, "old_text", { maxLength: limits.maxReadBytes + 1 });
      const newText = stringArg(args, "new_text", { maxLength: limits.maxWriteBytes + 1 });
      const replaceAll = booleanArg(args, "replace_all", false);
      if (oldText.length === 0) {
        throw new ToolError("old_text must be non-empty.", "INVALID_ARGUMENT");
      }
      const pathInfo = await resolveInputPath(requested);
      ensureNotGitMetadata(pathInfo);
      if (!pathInfo.existing?.isFile()) {
        throw new ToolError("replace_in_file requires an existing regular file.", "NOT_A_FILE");
      }
      if (pathInfo.existing.size > limits.maxReadBytes) {
        throw new ToolError("File is too large for replace_in_file.", "FILE_TOO_LARGE");
      }
      const originalBuffer = await fs.readFile(pathInfo.lexical);
      if (isBinaryBuffer(originalBuffer)) {
        throw new ToolError("File appears to be binary and cannot be edited as text.", "BINARY_FILE");
      }
      const original = originalBuffer.toString("utf8");
      const count = countOccurrences(original, oldText);
      if (count === 0) {
        throw new ToolError("old_text was not found in the file.", "TEXT_NOT_FOUND");
      }
      if (count > 1 && !replaceAll) {
        throw new ToolError(
          `old_text occurs ${count} times. Provide more context or set replace_all=true.`,
          "AMBIGUOUS_REPLACEMENT",
        );
      }
      const updated = replaceAll ? original.split(oldText).join(newText) : original.replace(oldText, newText);
      const updatedBytes = Buffer.byteLength(updated, "utf8");
      if (updatedBytes > limits.maxWriteBytes) {
        throw new ToolError(
          `Resulting file is too large (${updatedBytes} bytes; limit ${limits.maxWriteBytes}).`,
          "CONTENT_TOO_LARGE",
        );
      }
      const flags =
        fsConstants.O_WRONLY |
        fsConstants.O_TRUNC |
        (fsConstants.O_NOFOLLOW ?? 0);
      const handle = await fs.open(pathInfo.lexical, flags, pathInfo.existing.mode & 0o777);
      try {
        await handle.writeFile(updated, "utf8");
      } finally {
        await handle.close().catch(() => {});
      }
      recordChange(relativeDisplay(pathInfo), "modified");
      return toolJson({
        path: relativeDisplay(pathInfo),
        replacements: replaceAll ? count : 1,
        bytes: updatedBytes,
        action: "modified",
      });
    },

    async delete_file(args = {}) {
      const requested = stringArg(args, "path");
      const pathInfo = await resolveInputPath(requested);
      ensureNotGitMetadata(pathInfo);
      if (!pathInfo.existing?.isFile()) {
        throw new ToolError("delete_file only deletes regular files.", "NOT_A_FILE");
      }
      await fs.unlink(pathInfo.lexical);
      const relative = relativeDisplay(pathInfo);
      recordChange(relative, "deleted");
      return toolJson({ path: relative, action: "deleted" });
    },
  };

  const shellMethods = {
    async run_command(args = {}, { signal } = {}) {
      const command = stringArg(args, "command", { maxLength: 8000 });
      const timeoutSeconds = integerArg(args, "timeout_seconds", {
        min: 1,
        max: limits.shellTimeoutSeconds,
        defaultValue: limits.shellTimeoutSeconds,
      });
      const shellEnv = pickEnv(processEnv, SHELL_ENV_NAMES);
      if (!shellEnv.PATH) {
        shellEnv.PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin";
      }
      shellEnv.HOME = root;
      shellEnv.PWD = root;
      shellEnv.TERM = "dumb";
      shellEnv.NO_COLOR = "1";
      shellEnv.CI = "1";
      let executable;
      let shellArgs;
      if (process.platform === "win32") {
        executable = processEnv.ComSpec || "cmd.exe";
        shellArgs = ["/d", "/s", "/c", command];
      } else {
        executable = "/bin/sh";
        try {
          await fs.access("/bin/bash", fsConstants.X_OK);
          executable = "/bin/bash";
        } catch {
          // /bin/sh is the portable fallback.
        }
        shellArgs = ["-lc", command];
      }
      let result;
      try {
        result = await processRunner({
          command: executable,
          args: shellArgs,
          cwd: root,
          env: shellEnv,
          signal,
          timeoutMs: timeoutSeconds * 1000,
          maxOutputBytes: Math.max(limits.maxToolOutputChars * 8, 131072),
        });
      } catch (error) {
        throw new ToolError(`Failed to run command: ${error.message}`, error.code ?? "COMMAND_FAILED");
      }
      if (result.aborted) {
        throw new ToolError("Command was cancelled.", "CANCELLED");
      }
      return toolJson({
        command,
        exit_code: result.code,
        timed_out: result.timedOut,
        duration_ms: result.durationMs,
        stdout: result.stdout,
        stderr: result.stderr,
        output_truncated: Boolean(result.stdoutTruncated || result.stderrTruncated),
      });
    },
  };

  const definitions = [];
  if (filesEnabled) {
    definitions.push(
      {
        name: "list_files",
        description:
          "List files and directories under the task workspace. Paths are relative to the workspace. Hidden files are included; .git and dependency/cache directories are skipped. Directories end with '/', symlinks end with '@' and are not followed.",
        inputSchema: {
          type: "object",
          properties: {
            path: { type: "string", description: "Directory relative to the workspace, or an absolute path inside it. Defaults to '.'." },
            depth: { type: "integer", minimum: 1, maximum: 5, description: "How many directory levels to show. Defaults to 2." },
            max_entries: { type: "integer", minimum: 1, maximum: 5000, description: "Maximum number of entries to return." },
          },
          additionalProperties: false,
        },
      },
      {
        name: "read_file",
        description:
          "Read a UTF-8 text file inside the task workspace. Returns line-numbered content. Use start_line and end_line for large files. Binary files and files above the configured read limit are rejected.",
        inputSchema: {
          type: "object",
          properties: {
            path: { type: "string", description: "File path relative to the workspace, or an absolute path inside it." },
            start_line: { type: "integer", minimum: 1, description: "First line to read (1-based)." },
            end_line: { type: "integer", minimum: 1, description: "Last line to read (inclusive)." },
          },
          required: ["path"],
          additionalProperties: false,
        },
      },
      {
        name: "search_files",
        description:
          "Search text files in the task workspace for a literal string. Returns matching file, line number and line text. Use this before reading whole files.",
        inputSchema: {
          type: "object",
          properties: {
            query: { type: "string", description: "Literal text to search for." },
            path: { type: "string", description: "Directory to search, relative to the workspace. Defaults to '.'." },
            case_sensitive: { type: "boolean", description: "Match case when true. Defaults to false." },
            max_results: { type: "integer", minimum: 1, maximum: 1000, description: "Maximum matches to return." },
          },
          required: ["query"],
          additionalProperties: false,
        },
      },
      {
        name: "write_file",
        description:
          "Create or overwrite a UTF-8 text file inside the task workspace. Parent directories are created automatically. Prefer replace_in_file for small edits to existing files.",
        inputSchema: {
          type: "object",
          properties: {
            path: { type: "string", description: "File path relative to the workspace." },
            content: { type: "string", description: "Complete new file content." },
          },
          required: ["path", "content"],
          additionalProperties: false,
        },
      },
      {
        name: "replace_in_file",
        description:
          "Replace an exact text fragment in one file inside the workspace. By default old_text must occur exactly once; set replace_all=true to replace every occurrence.",
        inputSchema: {
          type: "object",
          properties: {
            path: { type: "string", description: "File path relative to the workspace." },
            old_text: { type: "string", description: "Exact text to find, including whitespace and indentation." },
            new_text: { type: "string", description: "Replacement text." },
            replace_all: { type: "boolean", description: "Replace every occurrence when true." },
          },
          required: ["path", "old_text", "new_text"],
          additionalProperties: false,
        },
      },
      {
        name: "delete_file",
        description:
          "Delete one regular file inside the task workspace. Directories, symlinks and .git metadata cannot be deleted.",
        inputSchema: {
          type: "object",
          properties: {
            path: { type: "string", description: "File path relative to the workspace." },
          },
          required: ["path"],
          additionalProperties: false,
        },
      },
    );
  }
  if (shellEnabled) {
    definitions.push({
      name: "run_command",
      description:
        "Run a non-interactive shell command in the task workspace. Use only when needed (installing dependencies, running tests, builds). The command inherits a restricted environment but the OS is not sandboxed: it can reach files outside the workspace.",
      inputSchema: {
        type: "object",
        properties: {
          command: { type: "string", description: "Shell command line to execute." },
          timeout_seconds: { type: "integer", minimum: 1, description: "Command timeout in seconds." },
        },
        required: ["command"],
        additionalProperties: false,
      },
    });
  }

  async function execute(name, args = {}, { signal } = {}) {
    if (args === null || typeof args !== "object" || Array.isArray(args)) {
      throw new ToolError("Tool arguments must be a JSON object.", "INVALID_ARGUMENT");
    }
    try {
      if (!filesEnabled && name in fileMethods) {
        throw new ToolError("File tools are not enabled for this provider.", "TOOL_NOT_AVAILABLE");
      }
      if (name === "run_command") {
        if (!shellEnabled) {
          throw new ToolError("Shell commands are not enabled for this task/provider.", "TOOL_NOT_AVAILABLE");
        }
        return await shellMethods.run_command(args, { signal });
      }
      if (!(name in fileMethods)) {
        throw new ToolError(`Unknown tool "${name}".`, "UNKNOWN_TOOL");
      }
      return await fileMethods[name](args, { signal });
    } catch (error) {
      if (error instanceof ToolError) throw error;
      throw new ToolError(error.message, error.code ?? "TOOL_FAILED");
    }
  }

  function getChangedFiles() {
    return [...changedFiles.entries()]
      .map(([relativePath, change]) => ({ path: relativePath, change }))
      .sort((a, b) => a.path.localeCompare(b.path));
  }

  return {
    root,
    definitions,
    execute,
    getChangedFiles,
    isPathDenied: isDeniedPair,
    limits,
    filesEnabled,
    shellEnabled,
  };
}
