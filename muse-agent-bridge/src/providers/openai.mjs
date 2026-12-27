import { ProviderError } from "./errors.mjs";
import { aiHeaders, requestJson } from "./http.mjs";

function chatEndpoint(provider) {
  const base = (provider.baseUrl ?? "https://api.openai.com/v1").replace(/\/+$/, "");
  return /\/chat\/completions$/i.test(base) ? base : `${base}/chat/completions`;
}

function normalizeTextContent(content) {
  if (typeof content === "string") return content;
  if (Array.isArray(content)) {
    return content
      .map((part) => {
        if (typeof part === "string") return part;
        if (part && typeof part.text === "string") return part.text;
        return "";
      })
      .join("");
  }
  if (content && typeof content === "object") return JSON.stringify(content);
  return "";
}

function parseArguments(rawArguments) {
  if (rawArguments === undefined || rawArguments === null) return { args: {}, error: null };
  if (typeof rawArguments === "object") {
    if (Array.isArray(rawArguments)) {
      return { args: {}, error: "Tool arguments must be a JSON object, not an array." };
    }
    return { args: rawArguments, error: null };
  }
  if (typeof rawArguments !== "string") {
    return { args: {}, error: "Tool arguments must be a JSON object." };
  }
  const trimmed = rawArguments.trim();
  if (!trimmed) return { args: {}, error: null };
  try {
    const parsed = JSON.parse(trimmed);
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
      return { args: {}, error: "Tool arguments must be a JSON object." };
    }
    return { args: parsed, error: null };
  } catch (error) {
    return { args: {}, error: `Invalid JSON in tool arguments: ${error.message}` };
  }
}

function normalizeUsage(usage) {
  if (!usage || typeof usage !== "object") return { inputTokens: 0, outputTokens: 0, totalTokens: 0 };
  const input = Number(usage.prompt_tokens ?? usage.input_tokens) || 0;
  const output = Number(usage.completion_tokens ?? usage.output_tokens) || 0;
  return {
    inputTokens: input,
    outputTokens: output,
    totalTokens: Number(usage.total_tokens) || input + output,
  };
}

class OpenAISession {
  constructor({ provider, apiKey, headers, systemPrompt, userMessage, tools, signal, requestImpl }) {
    this.provider = provider;
    this.signal = signal;
    this.requestImpl = requestImpl ?? requestJson;
    this.url = chatEndpoint(provider);
    this.headers = aiHeaders({
      customHeaders: headers,
      apiKey,
      apiKeyHeader: provider.apiKeyHeader ?? "Authorization",
      apiKeyPrefix: provider.apiKeyPrefix ?? "Bearer ",
      baseHeaders: { Accept: "application/json" },
    });
    this.toolDefs = tools.map((tool) => ({
      type: "function",
      function: {
        name: tool.name,
        description: tool.description,
        parameters: tool.inputSchema,
      },
    }));
    this.messages = [];
    if (systemPrompt) this.messages.push({ role: "system", content: systemPrompt });
    this.messages.push({ role: "user", content: userMessage });
    this.requestCount = 0;
  }

  async next() {
    this.requestCount += 1;
    const body = {
      ...(this.provider.extraBody ?? {}),
      model: this.provider.model,
      messages: this.messages,
      stream: false,
    };
    if (this.provider.maxTokens !== undefined) {
      body[this.provider.maxTokensParam ?? "max_tokens"] = this.provider.maxTokens;
    }
    if (this.provider.temperature !== undefined) body.temperature = this.provider.temperature;
    if (this.toolDefs.length > 0) body.tools = this.toolDefs;

    const data = await this.requestImpl({
      url: this.url,
      headers: this.headers,
      body,
      signal: this.signal,
      timeoutMs: this.provider.requestTimeoutMs,
      maxRetries: this.provider.maxRetries,
      provider: this.provider.label,
    });

    if (data?.error) {
      throw new ProviderError(
        `${this.provider.label} API returned an error: ${
          typeof data.error === "string" ? data.error : data.error.message ?? JSON.stringify(data.error)
        }`,
      );
    }
    const choice = data?.choices?.[0];
    const message = choice?.message;
    if (!message || typeof message !== "object") {
      throw new ProviderError(`${this.provider.label} returned a response without choices[0].message.`);
    }

    const content = normalizeTextContent(message.content);
    const calls = [];
    let legacy = false;
    const rawToolCalls = Array.isArray(message.tool_calls) ? message.tool_calls : [];
    if (rawToolCalls.length > 0) {
      for (let index = 0; index < rawToolCalls.length; index += 1) {
        const raw = rawToolCalls[index];
        const fn = raw?.function;
        const name = fn?.name;
        if (typeof name !== "string" || name.length === 0) {
          throw new ProviderError(`${this.provider.label} returned a tool call without a function name.`);
        }
        const parsed = parseArguments(fn?.arguments);
        calls.push({
          id: raw.id || `call_${this.requestCount}_${index}`,
          name,
          args: parsed.args,
          argumentError: parsed.error,
          legacy: false,
        });
      }
    } else if (message.function_call && typeof message.function_call === "object") {
      legacy = true;
      const fn = message.function_call;
      const name = fn.name;
      if (typeof name !== "string" || name.length === 0) {
        throw new ProviderError(`${this.provider.label} returned a function call without a name.`);
      }
      const parsed = parseArguments(fn.arguments);
      calls.push({
        id: `call_legacy_${this.requestCount}`,
        name,
        args: parsed.args,
        argumentError: parsed.error,
        legacy: true,
      });
    }

    const assistantMessage = {
      role: "assistant",
      content,
    };
    if (typeof message.reasoning_content === "string") {
      assistantMessage.reasoning_content = message.reasoning_content;
    }
    if (calls.length > 0) {
      if (legacy) {
        assistantMessage.function_call = {
          name: message.function_call.name,
          arguments:
            typeof message.function_call.arguments === "string"
              ? message.function_call.arguments
              : JSON.stringify(message.function_call.arguments ?? {}),
        };
      } else {
        assistantMessage.tool_calls = calls.map((call, index) => ({
          id: call.id,
          type: "function",
          function: {
            name: call.name,
            arguments:
              typeof rawToolCalls[index]?.function?.arguments === "string"
                ? rawToolCalls[index].function.arguments
                : JSON.stringify(rawToolCalls[index]?.function?.arguments ?? {}),
          },
        }));
      }
    }
    this.messages.push(assistantMessage);
    return {
      text: content,
      toolCalls: calls,
      usage: normalizeUsage(data.usage),
    };
  }

  async addToolResults(calls, results) {
    if (!Array.isArray(calls) || !Array.isArray(results) || calls.length !== results.length) {
      throw new ProviderError("Internal error: tool call/result count mismatch.");
    }
    for (let index = 0; index < calls.length; index += 1) {
      const call = calls[index];
      const result = results[index];
      const content = result.isError
        ? `Error: ${result.content}`
        : String(result.content ?? "");
      if (call.legacy) {
        this.messages.push({
          role: "function",
          name: call.name,
          content,
        });
      } else {
        this.messages.push({
          role: "tool",
          tool_call_id: call.id,
          content,
        });
      }
    }
  }
}

export function createOpenAISession(options) {
  return new OpenAISession(options);
}
