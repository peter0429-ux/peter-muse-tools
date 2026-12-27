import { ToolError } from "./files.mjs";

function callSummary(call) {
  const args = call.args && typeof call.args === "object" ? call.args : {};
  let detail = "";
  if (typeof args.path === "string") detail = args.path;
  else if (typeof args.query === "string") detail = args.query;
  else if (typeof args.command === "string") detail = args.command;
  const flat = detail.replace(/\s+/g, " ").trim().slice(0, 180);
  return flat ? `${call.name}(${flat})` : call.name;
}

function truncateToolContent(content, maxChars) {
  if (typeof content !== "string") content = String(content ?? "");
  if (content.length <= maxChars) return content;
  const marker = `\n...[tool result truncated; ${content.length} chars total]`;
  return `${content.slice(0, Math.max(0, maxChars - marker.length))}${marker}`;
}

function throwIfAborted(signal) {
  if (signal?.aborted) {
    throw signal.reason instanceof Error ? signal.reason : new Error("Task cancelled.");
  }
}

/**
 * Generic tool-calling loop shared by API providers. The provider session owns
 * the wire format; this function owns tool execution and progress semantics.
 */
export async function runAgentLoop({
  session,
  toolbox,
  maxSteps,
  signal,
  limits,
  onEvent = () => {},
  addUsage = () => {},
} = {}) {
  const usage = { inputTokens: 0, outputTokens: 0, totalTokens: 0 };
  let lastText = "";
  let steps = 0;
  const emit = (event) => {
    try {
      onEvent(event);
    } catch {
      // Event consumers must not be able to abort a task.
    }
  };

  for (let step = 1; step <= maxSteps; step += 1) {
    throwIfAborted(signal);
    steps = step;
    emit({ type: "step", step, message: `Requesting the model (step ${step}/${maxSteps})` });
    const turn = await session.next();
    throwIfAborted(signal);

    if (turn.usage) {
      const input = Number(turn.usage.inputTokens) || 0;
      const output = Number(turn.usage.outputTokens) || 0;
      const total = Number(turn.usage.totalTokens) || input + output;
      usage.inputTokens += input;
      usage.outputTokens += output;
      usage.totalTokens += total;
      addUsage({ inputTokens: input, outputTokens: output, totalTokens: total });
    }
    if (typeof turn.text === "string" && turn.text.trim() !== "") {
      lastText = turn.text;
      emit({ type: "assistant", message: turn.text.replace(/\s+/g, " ").slice(0, 600) });
    }

    const toolCalls = Array.isArray(turn.toolCalls) ? turn.toolCalls : [];
    if (toolCalls.length === 0) {
      if (typeof turn.text !== "string" || turn.text.trim() === "") {
        throw new Error("Provider returned an empty final message.", "EMPTY_FINAL_MESSAGE");
      }
      return { text: turn.text, usage, steps };
    }

    const results = [];
    let abortedDuringTool = false;
    for (const call of toolCalls) {
      throwIfAborted(signal);
      emit({ type: "tool_call", message: callSummary(call) });
      let content;
      let isError = false;
      if (call.argumentError) {
        content = `Error: ${call.argumentError}`;
        isError = true;
      } else {
        try {
          content = await toolbox.execute(call.name, call.args ?? {}, { signal });
        } catch (error) {
          if (error instanceof ToolError && error.code === "CANCELLED" && signal?.aborted) {
            abortedDuringTool = true;
            break;
          }
          content = `Error: ${error.message}`;
          isError = true;
        }
      }
      const limited = truncateToolContent(String(content ?? ""), limits.maxToolOutputChars);
      results.push({ content: limited, isError });
      emit({
        type: "tool_result",
        message: isError
          ? `Error: ${limited.replace(/\s+/g, " ").slice(0, 400)}`
          : `${call.name} returned ${limited.length} characters`,
      });
    }
    if (abortedDuringTool) {
      throw signal?.reason instanceof Error ? signal.reason : new Error("Task cancelled.");
    }
    throwIfAborted(signal);
    await session.addToolResults(toolCalls, results);
    emit({ type: "step_complete", message: `Completed step ${step}/${maxSteps}` });
  }

  const excerpt = lastText ? ` Last model message: ${lastText.slice(0, 800)}` : "";
  throw new Error(
    `Subagent exceeded the maximum of ${maxSteps} model steps without finishing.${excerpt}`,
    "MAX_STEPS_EXCEEDED",
  );
}
