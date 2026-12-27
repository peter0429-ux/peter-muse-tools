import { createHash, randomUUID } from "node:crypto";
import { ProviderError } from "./errors.mjs";

function lastUserText(messages) {
  for (let index = messages.length - 1; index >= 0; index -= 1) {
    const message = messages[index];
    if (message?.role !== "user") continue;
    const content = message.content;
    if (typeof content === "string") return { index, text: content };
    if (Array.isArray(content)) {
      return {
        index,
        text: content.map((part) => (typeof part?.text === "string" ? part.text : "")).join(""),
      };
    }
    return { index, text: "" };
  }
  return { index: -1, text: "" };
}

export class WorkBuddyChatSession {
  constructor({
    client,
    accountId,
    model,
    systemPrompt,
    userMessage,
    tools = [],
    signal,
    api = {},
    conversationId = randomUUID(),
  } = {}) {
    if (!client) throw new TypeError("WorkBuddyChatSession needs a client.");
    if (typeof accountId !== "string" || accountId === "") {
      throw new ProviderError("WorkBuddyChatSession needs an account id.", "SESSION_ACCOUNT_MISSING");
    }
    this.client = client;
    this.accountId = accountId;
    this.model = model;
    this.signal = signal;
    this.api = api;
    this.conversationId = conversationId;
    this.toolDefs = (tools ?? []).map((tool) => ({
      type: "function",
      function: {
        name: tool.name,
        description: tool.description,
        parameters: tool.inputSchema,
      },
    }));
    this.messages = [];
    if (systemPrompt) this.messages.push({ role: "system", content: systemPrompt });
    if (userMessage) this.messages.push({ role: "user", content: userMessage });
  }

  #messageId() {
    const { index, text } = lastUserText(this.messages);
    return createHash("sha1")
      .update(`${this.conversationId}:${index}:${this.messages.length}:${text}`)
      .digest("hex")
      .slice(0, 32);
  }

  async next() {
    const turn = await this.client.chat({
      ref: this.accountId,
      model: this.model,
      messages: this.messages,
      tools: this.toolDefs,
      conversationId: this.conversationId,
      messageId: this.#messageId(),
      signal: this.signal,
      idleTimeoutMs: this.api.idleTimeoutMs,
      maxOutputTokens: this.api.maxOutputTokens,
      reasoningEffort: this.api.reasoningEffort,
    });

    const toolCalls = Array.isArray(turn.toolCalls) ? turn.toolCalls : [];
    const assistant = {
      role: "assistant",
      content: typeof turn.text === "string" && turn.text.length > 0 ? turn.text : null,
    };
    if (typeof turn.reasoning === "string" && turn.reasoning.length > 0) {
      assistant.reasoning_content = turn.reasoning;
    }
    if (toolCalls.length > 0) {
      assistant.tool_calls = toolCalls.map((call, index) => ({
        id: call.id || `call_${index}`,
        type: "function",
        function: {
          name: call.name,
          arguments:
            typeof call.rawArguments === "string" && call.rawArguments.trim() !== ""
              ? call.rawArguments
              : JSON.stringify(call.args ?? {}),
        },
      }));
    }
    if (assistant.content === null && !assistant.tool_calls) assistant.content = "";
    this.messages.push(assistant);
    return {
      text: typeof turn.text === "string" ? turn.text : "",
      toolCalls,
      usage: turn.usage,
    };
  }

  async addToolResults(calls, results) {
    if (!Array.isArray(calls) || !Array.isArray(results) || calls.length !== results.length) {
      throw new ProviderError("Internal error: tool call/result count mismatch.", "TOOL_RESULT_MISMATCH");
    }
    for (let index = 0; index < calls.length; index += 1) {
      const call = calls[index];
      const result = results[index];
      const content = result.isError
        ? `Error: ${String(result.content ?? "")}`
        : String(result.content ?? "");
      this.messages.push({
        role: "tool",
        tool_call_id: call.id,
        content,
      });
    }
  }
}
