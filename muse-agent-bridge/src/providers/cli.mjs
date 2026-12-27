import { buildCliPrompt } from "../agent/prompt.mjs";
import { runProcess, BASE_CHILD_ENV_NAMES, pickEnv } from "../runtime/process.mjs";
import { ProviderError } from "./errors.mjs";

const ANSI_PATTERN = /\u001B\[[0-?]*[ -/]*[@-~]/g;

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

export function getByJsonPath(value, dottedPath) {
  if (!dottedPath) return value;
  const tokens = [];
  const pattern = /([^.[\]]+)|\[(\d+)\]/g;
  let match;
  while ((match = pattern.exec(dottedPath)) !== null) {
    if (match[1] !== undefined) tokens.push(match[1]);
    else tokens.push(Number(match[2]));
  }
  let current = value;
  for (const token of tokens) {
    if (current === null || current === undefined) return undefined;
    current = current[token];
  }
  return current;
}

function parseJsonOutput(text) {
  const cleaned = stripAnsi(text).trim();
  if (!cleaned) throw new Error("CLI produced no output.");
  const diagnostic = { cleaned };
  try {
    diagnostic.parsed = JSON.parse(cleaned);
    return diagnostic;
  } catch {
    // Some CLIs print a startup line before their JSON payload.
    const firstObject = cleaned.indexOf("{");
    const firstArray = cleaned.indexOf("[");
    const starts = [firstObject, firstArray].filter((index) => index >= 0);
    if (starts.length > 0) {
      const start = Math.min(...starts);
      const endObject = cleaned.lastIndexOf("}");
      const endArray = cleaned.lastIndexOf("]");
      const end = Math.max(endObject, endArray);
      if (end > start) {
        try {
          diagnostic.parsed = JSON.parse(cleaned.slice(start, end + 1));
          return diagnostic;
        } catch {
          // Fall through to the descriptive error below.
        }
      }
    }
  }
  throw new ProviderError(
    `CLI output was not valid JSON: ${excerpt(text, 1200)}`,
    "CLI_INVALID_JSON",
  );
}

function jsonResult(parsed) {
  if (typeof parsed === "string") return parsed;
  if (!parsed || typeof parsed !== "object") return String(parsed ?? "");
  for (const key of ["result", "text", "output", "message", "answer", "response"]) {
    const value = parsed[key];
    if (typeof value === "string" && value.trim()) return value;
  }
  return JSON.stringify(parsed, null, 2);
}

function parseClaudeJson(parsed) {
  if (Array.isArray(parsed)) {
    const messages = parsed
      .map((entry) => entry?.result ?? entry?.message?.content ?? entry?.text)
      .filter((entry) => typeof entry === "string" && entry.trim());
    if (messages.length > 0) return { text: messages.join("\n\n"), usage: null };
    throw new ProviderError("Claude JSON output did not contain a result.", "CLI_INVALID_JSON");
  }
  if (parsed && typeof parsed === "object") {
    if (parsed.is_error === true || parsed.type === "error") {
      const message =
        (typeof parsed.result === "string" && parsed.result) ||
        parsed.error?.message ||
        parsed.message ||
        "Claude reported an error.";
      throw new ProviderError(`CLI reported an error: ${message}`, "CLI_AGENT_ERROR");
    }
    const text = parsed.result ?? parsed.text ?? parsed.message;
    if (typeof text === "string") {
      return { text, usage: normalizeUsage(parsed.usage) };
    }
    if (parsed.result !== undefined) {
      return { text: jsonResult({ result: parsed.result }), usage: normalizeUsage(parsed.usage) };
    }
  }
  throw new ProviderError("Claude JSON output did not contain a result.", "CLI_INVALID_JSON");
}

function parseCodexJsonl(stdout) {
  const messages = [];
  const errors = [];
  let usage = null;
  for (const line of stripAnsi(stdout).split(/\r?\n/)) {
    const trimmed = line.trim();
    if (!trimmed.startsWith("{")) continue;
    let event;
    try {
      event = JSON.parse(trimmed);
    } catch {
      continue;
    }
    if (event?.type === "item.completed" && event.item?.type === "agent_message" && typeof event.item.text === "string") {
      messages.push(event.item.text);
    } else if (event?.type === "agent_message" && typeof event.text === "string") {
      messages.push(event.text);
    } else if (event?.type === "turn.completed" && event.usage) {
      usage = normalizeUsage(event.usage);
    } else if (event?.type === "error" || event?.type === "turn.failed") {
      const message = event.message ?? event.error?.message ?? event.error;
      if (typeof message === "string") errors.push(message);
      else if (message) errors.push(JSON.stringify(message));
    }
  }
  if (messages.length === 0) {
    throw new ProviderError(
      `CLI produced no agent message${errors.length ? `: ${excerpt(errors.join("; "))}` : "."}`,
      "CLI_AGENT_ERROR",
    );
  }
  return { text: messages.join("\n\n"), usage };
}

/**
 * Parse the stdout of a configured CLI agent. Kept as a pure function so CLI
 * adapters can be tested without spawning processes.
 */
export function parseCliOutput(provider, stdout, stderr = "") {
  const format = provider.resultFormat ?? "text";
  if (format === "text") {
    const text = stripAnsi(stdout).trim();
    if (!text) {
      const why = excerpt(stderr, 1200);
      throw new ProviderError(
        `CLI produced no final text${why ? `: ${why}` : "."}`,
        "CLI_EMPTY_OUTPUT",
      );
    }
    return { text, usage: null };
  }
  if (format === "json") {
    const { parsed } = parseJsonOutput(stdout);
    let result = parsed;
    if (provider.resultPath) {
      result = getByJsonPath(parsed, provider.resultPath);
      if (result === undefined) {
        throw new ProviderError(
          `CLI JSON output did not contain the configured resultPath "${provider.resultPath}".`,
          "CLI_RESULT_PATH",
        );
      }
    }
    return {
      text: jsonResult(result),
      usage: normalizeUsage(parsed?.usage),
    };
  }
  if (format === "claude-json") {
    const { parsed } = parseJsonOutput(stdout);
    return parseClaudeJson(parsed);
  }
  if (format === "codex-jsonl") {
    return parseCodexJsonl(stdout);
  }
  throw new ProviderError(`Unsupported resultFormat "${format}".`, "CLI_CONFIG_ERROR");
}

function mapPromptArgument(args, prompt) {
  let replaced = false;
  const mapped = args.map((arg) => {
    if (!arg.includes("{prompt}")) return arg;
    replaced = true;
    return arg.split("{prompt}").join(prompt);
  });
  return { args: mapped, replaced };
}

export async function runCliProvider({
  provider,
  task,
  workspace,
  signal,
  processRunner = runProcess,
  processEnv = process.env,
  extraEnv = {},
  limits,
} = {}) {
  void limits;
  const prompt = buildCliPrompt({ task, workspace });
  const baseArgs = Array.isArray(provider.args) ? provider.args : [];
  const mapped = mapPromptArgument(baseArgs, prompt);
  const args = mapped.args.slice();
  if (provider.promptMode === "arg" && !mapped.replaced) {
    if (prompt.length > 100_000) {
      throw new ProviderError(
        "The task is too large to pass as a command-line argument. Use promptMode=stdin for this CLI provider.",
        "CLI_PROMPT_TOO_LARGE",
      );
    }
    args.push(prompt);
  }
  const allowedEnv = [...BASE_CHILD_ENV_NAMES, ...(provider.inheritEnv ?? [])];
  const env = {
    ...pickEnv(processEnv, allowedEnv),
    ...extraEnv,
    TERM: "dumb",
    NO_COLOR: "1",
    CI: "1",
  };
  if (!env.PATH) env.PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin";

  let result;
  try {
    result = await processRunner({
      command: provider.command,
      args,
      cwd: workspace,
      env,
      input: provider.promptMode === "stdin" ? prompt : undefined,
      timeoutMs: provider.timeoutSeconds * 1000,
      signal,
      maxOutputBytes: provider.maxOutputBytes,
    });
  } catch (error) {
    if (signal?.aborted) throw error;
    throw new ProviderError(
      `Failed to run CLI agent "${provider.command}": ${error.message}`,
      "CLI_SPAWN_ERROR",
    );
  }
  if (result.aborted) {
    throw signal?.reason instanceof Error ? signal.reason : new ProviderError("CLI agent was cancelled.");
  }
  if (result.timedOut) {
    throw new ProviderError(
      `CLI agent timed out after ${provider.timeoutSeconds}s.`,
      "CLI_TIMEOUT",
    );
  }
  if (result.code !== 0) {
    const stderrText = excerpt(result.stderr, 1500);
    const stdoutText = excerpt(result.stdout, 1500);
    const detail = [stderrText, stdoutText].filter(Boolean).join("\n");
    throw new ProviderError(
      `CLI agent exited with code ${result.code}${result.signal ? ` (${result.signal})` : ""}${detail ? `:\n${detail}` : "."}`,
      "CLI_EXIT_ERROR",
    );
  }
  const parsed = parseCliOutput(provider, result.stdout, result.stderr);
  return {
    text: parsed.text,
    usage: parsed.usage,
    steps: 1,
  };
}
