import { ProviderError } from "./errors.mjs";
import { aiHeaders, requestJson } from "./http.mjs";

function messagesEndpoint(provider) {
  const base = (provider.baseUrl ?? "https://api.anthropic.com").replace(/\/+$/, "");
  if (/\/v1\/messages$/i.test(base)) return base;
  if (/\/v1$/i.test(base)) return `${base}/messages`;
  return `${base}/v1/messages`;
}

function normalizeUsage(usage) {
  if (!usage || typeof usage !== "object") return { inputTokens: 0, outputTokens: 0, totalTokens: 0 };
  const input =
    (Number(usage.input_tokens) || 0) +
    (Number(usage.cache_creation_input_tokens) || 0) +
    (Number(usage.cache_read_input_tokens) || 0);
  const output = Number(usage.output_tokens) || 0;
  return { inputTokens: input, outputTokens: output, totalTokens: input + output };
}

class AnthropicSession {
  constructor({ provider, apiKey, headers, systemPrompt, userMessage, tools, signal, requestImpl }) {
    this.provider = provider;
    this.signal = signal;
    this.requestImpl = requestImpl ?? requestJson;
    this.url = messagesEndpoint(provider);
    this.baseHeaders = {
      "anthropic-version": provider.anthropicVersion ?? "2023-06-01",
      Accept: "application/json",
    };
    if (provider.anthropicBeta) this.baseHeaders["anthropic-beta"] = provider.anthropicBeta;
    this.headers = aiHeaders({
      customHeaders: headers,
      apiKey,
      apiKeyHeader: provider.apiKeyHeader ?? "x-api-key",
      apiKeyPrefix: provider.apiKeyPrefix ?? "",
      baseHeaders: this.baseHeaders,
    });
    this.system = systemPrompt || undefined;
    this.toolDefs = tools.map((tool) => ({
      name: tool.name,
      description: tool.description,
      input_schema: tool.inputSchema,
    }));
    this.messages = [{ role: "user", content: userMessage }];
    this.requestCount = 0;
  }

  async next() {
    this.requestCount += 1;
    const body = {
      ...(this.provider.extraBody ?? {}),
      model: this.provider.model,
      max_tokens: this.provider.maxTokens ?? 8192,
      messages: this.messages,
    };
    if (this.system) body.system = this.system;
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
    if (data?.type === "error" || data?.error) {
      throw new ProviderError(
        `${this.provider.label} API returned an error: ${data?.error?.message ?? JSON.stringify(data?.error)}`,
      );
    }
    if (!Array.isArray(data?.content)) {
      throw new ProviderError(`${this.provider.label} returned a response without a content array.`);
    }
    const text = data.content
      .filter((block) => block?.type === "text" && typeof block.text === "string")
      .map((block) => block.text)
      .join("");
    const toolCalls = [];
    for (let index = 0; index < data.content.length; index += 1) {
      const block = data.content[index];
      if (!block || block.type !== "tool_use") continue;
      if (typeof block.name !== "string" || block.name.length === 0) {
        throw new ProviderError(`${this.provider.label} returned a tool_use block without a name.`);
      }
      let args = {};
      let argumentError = null;
      if (block.input && typeof block.input === "object" && !Array.isArray(block.input)) {
        args = block.input;
      } else if (block.input === undefined) {
        args = {};
      } else {
        argumentError = "Tool input must be a JSON object.";
      }
      toolCalls.push({
        id: block.id || `toolu_${this.requestCount}_${index}`,
        name: block.name,
        args,
        argumentError,
      });
    }
    this.messages.push({ role: "assistant", content: data.content });
    if (data.stop_reason === "max_tokens") {
      throw new ProviderError(
        `${this.provider.label} stopped because max_tokens was reached. Increase the provider's maxTokens and retry.`,
        "PROVIDER_MAX_TOKENS",
      );
    }
    return {
      text,
      toolCalls,
      usage: normalizeUsage(data.usage),
      stopReason: data.stop_reason,
    };
  }

  async addToolResults(calls, results) {
    if (!Array.isArray(calls) || !Array.isArray(results) || calls.length !== results.length) {
      throw new ProviderError("Internal error: tool call/result count mismatch.");
    }
    const blocks = calls.map((call, index) => {
      const result = results[index];
      return {
        type: "tool_result",
        tool_use_id: call.id,
        content: result.isError ? `Error: ${result.content}` : String(result.content ?? ""),
        ...(result.isError ? { is_error: true } : {}),
      };
    });
    this.messages.push({ role: "user", content: blocks });
  }
}

export function createAnthropicSession(options) {
  return new AnthropicSession(options);
}
