import fs from "node:fs";
import path from "node:path";
import { buildCliPrompt } from "./prompt.mjs";
import { ProviderError } from "./errors.mjs";
import { runProcess, BASE_CHILD_ENV_NAMES, pickEnv } from "../runtime/process.mjs";

const ANSI_PATTERN = /\u001B\[[0-?]*[ -/]*[@-~]/g;
const MODEL_PATTERN = /^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,127}$/;

const EXTRA_CHILD_ENV_NAMES = Object.freeze([
  "USERPROFILE",
  "APPDATA",
  "LOCALAPPDATA",
  "SystemRoot",
  "ComSpec",
  "PATHEXT",
  "ProgramFiles",
  "ProgramFiles(x86)",
  "ProgramData",
  "HOMEDRIVE",
  "HOMEPATH",
  "NODE_EXTRA_CA_CERTS",
  "TERM_PROGRAM",
]);

const CLI_CHILD_ENV_NAMES = Object.freeze([
  ...BASE_CHILD_ENV_NAMES,
  ...EXTRA_CHILD_ENV_NAMES,
]);

function stripAnsi(text) {
  return String(text ?? "").replace(ANSI_PATTERN, "");
}

function excerpt(text, limit = 2000) {
  const clean = stripAnsi(text).replace(/\r/g, "").trim();
  if (clean.length <= limit) return clean;
  return `${clean.slice(0, limit)}\n...[truncated]`;
}

function normalizeUsage(usage) {
  if (!usage || typeof usage !== "object") return null;
  const input = Number(usage.input_tokens ?? usage.prompt_tokens ?? usage.inputTokens) || 0;
  const output = Number(usage.output_tokens ?? usage.completion_tokens ?? usage.outputTokens) || 0;
  if (input === 0 && output === 0 && !usage.total_tokens && !usage.totalTokens) return null;
  return {
    inputTokens: input,
    outputTokens: output,
    totalTokens: Number(usage.total_tokens ?? usage.totalTokens) || input + output,
  };
}

function parseJsonOutput(text) {
  const cleaned = stripAnsi(text).trim();
  if (!cleaned) throw new ProviderError("CLI produced no output.", "CLI_EMPTY_OUTPUT");
  try {
    return JSON.parse(cleaned);
  } catch {
    const first = Math.min(
      ...[cleaned.indexOf("{"), cleaned.indexOf("[")].filter((value) => value >= 0),
    );
    const last = Math.max(cleaned.lastIndexOf("}"), cleaned.lastIndexOf("]"));
    if (Number.isFinite(first) && last > first) {
      try {
        return JSON.parse(cleaned.slice(first, last + 1));
      } catch {
        // Fall through to the descriptive error.
      }
    }
  }
  throw new ProviderError(`CLI output was not valid JSON: ${excerpt(text, 1200)}`, "CLI_INVALID_JSON");
}

function isExecutable(file) {
  try {
    const stat = fs.statSync(file);
    if (!stat.isFile()) return false;
    if (process.platform === "win32") return true;
    return (stat.mode & 0o111) !== 0;
  } catch {
    return false;
  }
}

function candidatesFor(name) {
  if (process.platform !== "win32") return [name];
  const lower = name.toLowerCase();
  if (/\.(cmd|exe|bat|com)$/.test(lower)) return [name];
  return [`${name}.cmd`, `${name}.exe`, `${name}.bat`, `${name}.com`, name];
}

export function findExecutable(command, env = process.env) {
  if (typeof command !== "string" || command.trim() === "") return null;
  const value = command.trim();
  if (value.includes("/") || value.includes("\\") || path.isAbsolute(value)) {
    return isExecutable(value) ? value : null;
  }
  const pathValue = env.PATH ?? env.Path ?? "";
  const dirs = pathValue.split(path.delimiter).filter(Boolean);
  for (const dir of dirs) {
    for (const candidate of candidatesFor(value)) {
      const full = path.join(dir, candidate);
      if (isExecutable(full)) return full;
    }
  }
  return null;
}

export function resolveCliCommand({ command = "auto", env = process.env } = {}) {
  const requested = typeof command === "string" ? command.trim() : "auto";
  const names = requested === "" || requested === "auto" ? ["codebuddy", "cbc"] : [requested];
  for (const name of names) {
    const resolved = findExecutable(name, env);
    if (resolved) {
      return {
        requested,
        command: resolved,
        display: name,
        shell: process.platform === "win32",
      };
    }
  }
  const target = requested === "" || requested === "auto" ? "codebuddy（或 cbc）" : requested;
  throw new ProviderError(
    `找不到 WorkBuddy Code CLI 命令：${target}。先在运行连接器的机器上安装并登录 WorkBuddy Code CLI（npm i -g @tencent-ai/codebuddy-code），或者在配置里把 subagent.cli.command 设为可执行文件的绝对路径。`,
    "CLI_NOT_INSTALLED",
  );
}

export function validateCliModel(model) {
  if (model === null || model === undefined || model === "") return null;
  if (typeof model !== "string" || !MODEL_PATTERN.test(model)) {
    throw new ProviderError(`Invalid WorkBuddy CLI model id: ${String(model)}`, "CLI_INVALID_MODEL");
  }
  return model;
}

function buildCliEnv({ processEnv, region, accessToken, extraEnv }) {
  const env = {
    ...pickEnv(processEnv, CLI_CHILD_ENV_NAMES),
    ...(extraEnv ?? {}),
    TERM: "dumb",
    NO_COLOR: "1",
    CI: "1",
  };
  if (!env.PATH && process.platform !== "win32") {
    env.PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin";
  }
  delete env.CODEBUDDY_API_KEY;
  delete env.CODEBUDDY_AUTH_TOKEN;
  delete env.CODEBUDDY_AUTH_FILE_PATH;
  env.CODEBUDDY_AUTH_TOKEN = accessToken;
  env.CODEBUDDY_API_KEY_DISABLED = "1";
  env.CODEBUDDY_INTERNET_ENVIRONMENT = region.internetEnvironment;
  return env;
}

function extractCliText(parsed) {
  if (typeof parsed === "string") return parsed;
  if (parsed === null || typeof parsed !== "object") return String(parsed ?? "");
  for (const key of ["result", "response", "text", "output", "message", "answer"]) {
    const value = parsed[key];
    if (typeof value === "string" && value.trim() !== "") return value;
  }
  if (parsed.result !== undefined) return JSON.stringify(parsed.result, null, 2);
  if (parsed.response !== undefined) return JSON.stringify(parsed.response, null, 2);
  return JSON.stringify(parsed, null, 2);
}

export function parseWorkBuddyCliOutput({ stdout, stderr = "", resultFormat = "json" } = {}) {
  if (resultFormat === "text") {
    const text = stripAnsi(stdout).trim();
    if (!text) {
      const why = excerpt(stderr, 1200);
      throw new ProviderError(
        `WorkBuddy CLI produced no final text${why ? `: ${why}` : "."}`,
        "CLI_EMPTY_OUTPUT",
      );
    }
    return { text, usage: null };
  }
  const parsed = parseJsonOutput(stdout);
  const entries = Array.isArray(parsed) ? parsed : [parsed];
  const last = entries[entries.length - 1];
  if (last && typeof last === "object") {
    if (last.is_error === true || last.type === "error" || last.subtype === "error") {
      const message =
        (typeof last.result === "string" && last.result) ||
        (typeof last.response === "string" && last.response) ||
        last.error?.message ||
        last.message ||
        "WorkBuddy CLI reported an error.";
      throw new ProviderError(`WorkBuddy CLI error: ${message}`, "CLI_AGENT_ERROR");
    }
  }
  const usage = normalizeUsage(
    last?.usage ?? last?.metadata?.usage ?? parsed?.usage ?? parsed?.metadata?.usage,
  );
  return { text: extractCliText(last ?? parsed), usage };
}

/**
 * Run the official WorkBuddy Code CLI as a delegated agent. The account token is
 * injected into the child environment only; it never becomes part of argv or the
 * task text.
 */
export async function runWorkBuddyCli({
  accounts,
  accountId,
  task,
  workspace,
  model,
  config,
  signal,
  processRunner = runProcess,
  processEnv = process.env,
} = {}) {
  // Start every CLI task with a freshly minted token: WorkBuddy retires access
  // tokens well before their JWT exp claim, and the child gets a static env token.
  const seed = await accounts.freshAccess(accountId, { force: true });
  const resolved = resolveCliCommand({ command: config.command, env: processEnv });
  const validatedModel = validateCliModel(model);
  const prompt = buildCliPrompt({ task, workspace });
  const args = ["-p"];
  if (config.skipPermissions) args.push("--dangerously-skip-permissions");
  if (config.resultFormat === "json") args.push("--output-format", "json");
  if (validatedModel) args.push("--model", validatedModel);
  args.push(...(Array.isArray(config.args) ? config.args : []));

  const env = buildCliEnv({
    processEnv,
    region: seed.region,
    accessToken: seed.accessToken,
    extraEnv: config.env,
  });

  let result;
  try {
    result = await processRunner({
      command: resolved.command,
      args,
      cwd: workspace,
      env,
      input: prompt,
      timeoutMs: config.timeoutSeconds * 1000,
      signal,
      shell: resolved.shell,
    });
  } catch (error) {
    if (signal?.aborted) throw signal.reason instanceof Error ? signal.reason : error;
    throw new ProviderError(
      `Failed to run WorkBuddy CLI "${resolved.display}": ${error.message}`,
      "CLI_SPAWN_ERROR",
    );
  }
  if (result.aborted) {
    throw signal?.reason instanceof Error ? signal.reason : new ProviderError("WorkBuddy CLI was cancelled.", "TASK_CANCELLED");
  }
  if (result.timedOut) {
    throw new ProviderError(
      `WorkBuddy CLI timed out after ${config.timeoutSeconds}s.`,
      "CLI_TIMEOUT",
    );
  }
  if (result.code !== 0) {
    const detail = [
      excerpt(result.stderr, 1800),
      excerpt(result.stdout, 1800),
    ]
      .filter(Boolean)
      .join("\n");
    throw new ProviderError(
      `WorkBuddy CLI exited with code ${result.code}${result.signal ? ` (${result.signal})` : ""}${detail ? `:\n${detail}` : "."}`,
      "CLI_EXIT_ERROR",
    );
  }
  const parsed = parseWorkBuddyCliOutput({
    stdout: result.stdout,
    stderr: result.stderr,
    resultFormat: config.resultFormat,
  });
  if (typeof parsed.text !== "string" || parsed.text.trim() === "") {
    throw new ProviderError("WorkBuddy CLI returned an empty final answer.", "CLI_EMPTY_OUTPUT");
  }
  return { text: parsed.text, usage: parsed.usage, steps: 1 };
}

export function cliAvailability({ command = "auto", env = process.env } = {}) {
  try {
    const resolved = resolveCliCommand({ command, env });
    return { installed: true, command: resolved.command, display: resolved.display };
  } catch (error) {
    return { installed: false, error: error.message };
  }
}
