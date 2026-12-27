import { ProviderError } from "./errors.mjs";
import { aiHeaders, requestJson } from "./http.mjs";

function geminiEndpoint(provider) {
  const url = new URL(provider.baseUrl ?? "https://generativelanguage.googleapis.com");
  let pathname = url.pathname.replace(/\/+$/, "");
  const model = provider.model.replace(/^models\//, "");
  const encodedModel = encodeURIComponent(model);
  if (/\/models$/i.test(pathname)) {
    pathname = `${pathname}/${encodedModel}:generateContent`;
  } else if (/\/v\d+(?:beta|alpha)?$/i.test(pathname)) {
    pathname = `${pathname}/models/${encodedModel}:generateContent`;
  } else {
    const version = provider.apiVersion ?? "v1beta";
    pathname = `${pathname}/${version}/models/${encodedModel}:generateContent`;
  }
  url.pathname = pathname.replace(/\/{2,}/g, "/");
  return url.toString();
}

function cleanGeminiSchema(schema) {
  if (Array.isArray(schema)) return schema.map((item) => cleanGeminiSchema(item));
  if (!schema || typeof schema !== "object") return schema;
  const output = {};
  for (const [key, value] of Object.entries(schema)) {
    if (["additionalProperties", "$schema", "$id", "$ref", "definitions", "$defs"].includes(key)) {
      continue;
    }
    if (key === "properties" && value && typeof value === "object") {
      output.properties = Object.fromEntries(
        Object.entries(value).map(([name, property]) => [name, cleanGeminiSchema(property)]),
      );
    } else if (key === "items" || key === "anyOf" || key === "oneOf" || key === "allOf") {
      output[key] = cleanGeminiSchema(value);
    } else {
      output[key] = value;
    }
  }
  return output;
}

function normalizeUsage(usageMetadata) {
  if (!usageMetadata || typeof usageMetadata !== "object") {
    return { inputTokens: 0, outputTokens: 0, totalTokens: 0 };
  }
  const input = Number(usageMetadata.promptTokenCount) || 0;
  const output = Number(usageMetadata.candidatesTokenCount) || 0;
  return {
    inputTokens: input,
    outputTokens: output,
    totalTokens: Number(usageMetadata.totalTokenCount) || input + output,
  };
}

const BLOCKED_FINISH_REASONS = new Set([
  "SAFETY",
  "RECITATION",
  "BLOCKLIST",
  "PROHIBITED_CONTENT",
  "SPII",
  "IMAGE_SAFETY",
]);

class GeminiSession {
  constructor({ provider, apiKey, headers, systemPrompt, userMessage, tools, signal, requestImpl }) {
    this.provider = provider;
    this.signal = signal;
    this.requestImpl = requestImpl ?? requestJson;
    this.url = geminiEndpoint(provider);
    this.headers = aiHeaders({
      customHeaders: headers,
      apiKey,
      apiKeyHeader: provider.apiKeyHeader ?? "x-goog-api-key",
      apiKeyPrefix: provider.apiKeyPrefix ?? "",
      baseHeaders: { Accept: "application/json" },
    });
    this.systemPrompt = systemPrompt || undefined;
    this.toolDefs = tools.map((tool) => ({
      name: tool.name,
      description: tool.description,
      parameters: cleanGeminiSchema(tool.inputSchema),
    }));
    this.contents = [{ role: "user", parts: [{ text: userMessage }] }];
    this.requestCount = 0;
  }

  async next() {
    this.requestCount += 1;
    const body = {
      ...(this.provider.extraBody ?? {}),
      contents: this.contents,
    };
    if (this.systemPrompt) body.systemInstruction = { parts: [{ text: this.systemPrompt }] };
    if (this.toolDefs.length > 0) body.tools = [{ functionDeclarations: this.toolDefs }];
    const generationConfig = {};
    if (this.provider.maxTokens !== undefined) generationConfig.maxOutputTokens = this.provider.maxTokens;
    if (this.provider.temperature !== undefined) generationConfig.temperature = this.provider.temperature;
    if (Object.keys(generationConfig).length > 0) body.generationConfig = generationConfig;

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
        `${this.provider.label} API returned an error: ${data.error.message ?? JSON.stringify(data.error)}`,
      );
    }
    if (data?.promptFeedback?.blockReason) {
      throw new ProviderError(
        `${this.provider.label} blocked the request: ${data.promptFeedback.blockReason}`,
        "PROVIDER_BLOCKED",
      );
    }
    const candidate = data?.candidates?.[0];
    if (!candidate) {
      throw new ProviderError(
        `${this.provider.label} returned no candidates${data?.promptFeedback?.blockReason ? ` (blockReason: ${data.promptFeedback.blockReason})` : ""}.`,
        "PROVIDER_BAD_RESPONSE",
      );
    }
    if (candidate.finishReason === "MAX_TOKENS") {
      throw new ProviderError(
        `${this.provider.label} stopped because the output token limit was reached. Increase maxTokens and retry.`,
        "PROVIDER_MAX_TOKENS",
      );
    }
    if (BLOCKED_FINISH_REASONS.has(candidate.finishReason)) {
      throw new ProviderError(
        `${this.provider.label} stopped the response: ${candidate.finishReason}`,
        "PROVIDER_BLOCKED",
      );
    }
    const parts = candidate.content?.parts;
    if (!Array.isArray(parts) || parts.length === 0) {
      throw new ProviderError(
        `${this.provider.label} returned no content parts (finishReason: ${candidate.finishReason ?? "unknown"}).`,
        "PROVIDER_BAD_RESPONSE",
      );
    }
    const text = parts
      .filter((part) => part && typeof part.text === "string" && part.thought !== true)
      .map((part) => part.text)
      .join("");
    const toolCalls = [];
    for (let index = 0; index < parts.length; index += 1) {
      const part = parts[index];
      if (!part?.functionCall) continue;
      const call = part.functionCall;
      if (typeof call.name !== "string" || call.name.length === 0) {
        throw new ProviderError(`${this.provider.label} returned a functionCall without a name.`);
      }
      let args = {};
      let argumentError = null;
      if (call.args === undefined) {
        args = {};
      } else if (call.args && typeof call.args === "object" && !Array.isArray(call.args)) {
        args = call.args;
      } else {
        argumentError = "Function arguments must be a JSON object.";
      }
      toolCalls.push({
        id: typeof call.id === "string" && call.id ? call.id : `gemini_call_${this.requestCount}_${index}`,
        usesId: typeof call.id === "string" && Boolean(call.id),
        name: call.name,
        args,
        argumentError,
      });
    }
    this.contents.push({ role: "model", parts });
    return {
      text,
      toolCalls,
      usage: normalizeUsage(data.usageMetadata),
      finishReason: candidate.finishReason,
    };
  }

  async addToolResults(calls, results) {
    if (!Array.isArray(calls) || !Array.isArray(results) || calls.length !== results.length) {
      throw new ProviderError("Internal error: tool call/result count mismatch.");
    }
    const parts = calls.map((call, index) => {
      const result = results[index];
      return {
        functionResponse: {
          name: call.name,
          ...(call.usesId ? { id: call.id } : {}),
          response: {
            result: String(result.content ?? ""),
            is_error: Boolean(result.isError),
          },
        },
      };
    });
    this.contents.push({ role: "user", parts });
  }
}

export function createGeminiSession(options) {
  return new GeminiSession(options);
}
