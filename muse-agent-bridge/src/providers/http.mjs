import { sleep } from "../util/fs.mjs";
import { ProviderError, ProviderHttpError } from "./errors.mjs";

const RETRYABLE_STATUS = new Set([408, 425, 429, 500, 502, 503, 504, 529]);

function retryAfterMs(response) {
  const header = response.headers.get("retry-after");
  if (!header) return undefined;
  const seconds = Number(header);
  if (Number.isFinite(seconds) && seconds >= 0) return Math.min(seconds * 1000, 30_000);
  const date = Date.parse(header);
  if (Number.isFinite(date)) return Math.max(0, Math.min(date - Date.now(), 30_000));
  return undefined;
}

function extractErrorMessage(text) {
  if (!text) return "";
  try {
    const parsed = JSON.parse(text);
    const candidates = [
      parsed?.error?.message,
      parsed?.error?.error?.message,
      typeof parsed?.error === "string" ? parsed.error : undefined,
      parsed?.message,
      parsed?.detail,
      parsed?.detail?.message,
    ];
    for (const candidate of candidates) {
      if (typeof candidate === "string" && candidate.trim()) {
        return candidate.trim().slice(0, 2000);
      }
    }
    if (parsed?.error !== undefined) return JSON.stringify(parsed.error).slice(0, 2000);
    return JSON.stringify(parsed).slice(0, 2000);
  } catch {
    return text.replace(/\s+/g, " ").trim().slice(0, 2000);
  }
}

function errorWithAbortSignal(error, signal) {
  if (signal?.aborted) {
    return signal.reason instanceof Error ? signal.reason : new ProviderError("Request aborted.");
  }
  return error;
}

export async function requestJson({
  url,
  headers = {},
  body,
  signal,
  timeoutMs = 120_000,
  maxRetries = 2,
  provider = "Provider",
  fetchImpl = globalThis.fetch,
} = {}) {
  if (typeof fetchImpl !== "function") {
    throw new ProviderError("This Node runtime does not provide fetch(). Node 22 or newer is required.");
  }
  let attempt = 0;
  while (true) {
    const timeoutSignal = AbortSignal.timeout(timeoutMs);
    const combinedSignal = signal ? AbortSignal.any([signal, timeoutSignal]) : timeoutSignal;
    let response;
    try {
      response = await fetchImpl(url, {
        method: "POST",
        headers,
        body: JSON.stringify(body ?? {}),
        signal: combinedSignal,
        redirect: "follow",
      });
    } catch (error) {
      if (signal?.aborted || error?.name === "TimeoutError") {
        if (error?.name === "TimeoutError" && !signal?.aborted) {
          throw new ProviderError(`${provider} request timed out after ${timeoutMs}ms.`, "PROVIDER_TIMEOUT");
        }
        throw errorWithAbortSignal(error, signal);
      }
      if (attempt < maxRetries) {
        attempt += 1;
        const delay = Math.min(800 * 2 ** (attempt - 1), 8000);
        await sleep(delay, signal);
        continue;
      }
      throw new ProviderError(`${provider} request failed: ${error.message}`, "PROVIDER_NETWORK_ERROR");
    }

    let text;
    try {
      text = await response.text();
    } catch (error) {
      if (signal?.aborted) throw errorWithAbortSignal(error, signal);
      throw new ProviderError(`${provider} response was interrupted: ${error.message}`, "PROVIDER_NETWORK_ERROR");
    }
    if (response.ok) {
      if (!text) {
        throw new ProviderError(`${provider} returned an empty response.`, "PROVIDER_BAD_RESPONSE");
      }
      try {
        return JSON.parse(text);
      } catch {
        throw new ProviderError(
          `${provider} returned non-JSON response (HTTP ${response.status}).`,
          "PROVIDER_BAD_RESPONSE",
        );
      }
    }
    if (RETRYABLE_STATUS.has(response.status) && attempt < maxRetries) {
      attempt += 1;
      const retryDelay = retryAfterMs(response) ?? Math.min(800 * 2 ** (attempt - 1), 8000);
      await sleep(retryDelay, signal);
      continue;
    }
    const requestId =
      response.headers.get("x-request-id") ||
      response.headers.get("request-id") ||
      response.headers.get("x-amzn-requestid");
    const detail = extractErrorMessage(text) || `HTTP ${response.status}`;
    throw new ProviderHttpError(
      `${provider} API error (HTTP ${response.status}): ${detail}${requestId ? ` [request id: ${requestId}]` : ""}`,
      { status: response.status, requestId },
    );
  }
}

export function aiHeaders({ customHeaders = {}, apiKey, apiKeyHeader, apiKeyPrefix, baseHeaders = {} } = {}) {
  const headers = { "Content-Type": "application/json", ...baseHeaders };
  if (apiKey) {
    headers[apiKeyHeader] = `${apiKeyPrefix ?? ""}${apiKey}`;
  }
  for (const [name, value] of Object.entries(customHeaders)) {
    if (value.includes("\r") || value.includes("\n")) {
      throw new ProviderError(`Header ${name} contains a line break.`, "PROVIDER_HEADER_INVALID");
    }
    headers[name] = value;
  }
  return headers;
}
