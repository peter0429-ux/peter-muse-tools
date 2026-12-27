/**
 * Server-sent-events framing. Only bytes -> `data:` payloads (plus the [DONE]
 * sentinel); interpreting chat chunks belongs to the client.
 */
export const SSE_DONE = Symbol("sse-done");

export class SseIdleTimeoutError extends Error {
  constructor(message = "The SSE stream went idle.") {
    super(message);
    this.name = "SseIdleTimeoutError";
    this.code = "SSE_IDLE_TIMEOUT";
  }
}

export async function* readSse(response, {
  signal,
  idleTimeoutMs = 120_000,
  abort = null,
} = {}) {
  if (!response.body) throw new Error("SSE response has no body.");
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  let dataLines = [];
  let idleTimer = null;
  let idleTriggered = false;

  const armIdle = () => {
    if (!Number.isFinite(idleTimeoutMs) || idleTimeoutMs <= 0) return;
    clearTimeout(idleTimer);
    idleTimer = setTimeout(() => {
      idleTriggered = true;
      if (typeof abort === "function") abort(new SseIdleTimeoutError());
    }, idleTimeoutMs);
    idleTimer.unref?.();
  };
  const clearIdle = () => {
    if (idleTimer) clearTimeout(idleTimer);
    idleTimer = null;
  };
  const dispatchEvent = () => {
    if (dataLines.length === 0) return null;
    const payload = dataLines.join("\n");
    dataLines = [];
    return payload;
  };

  try {
    for (;;) {
      if (signal?.aborted) {
        throw signal.reason instanceof Error ? signal.reason : new Error("Aborted");
      }
      armIdle();
      let result;
      try {
        result = await reader.read();
      } catch (error) {
        if (idleTriggered) throw new SseIdleTimeoutError();
        throw error;
      } finally {
        clearIdle();
      }
      if (result.done) {
        buffer += decoder.decode();
        break;
      }
      buffer += decoder.decode(result.value, { stream: true });
      let newline;
      while ((newline = buffer.indexOf("\n")) !== -1) {
        let line = buffer.slice(0, newline);
        buffer = buffer.slice(newline + 1);
        if (line.endsWith("\r")) line = line.slice(0, -1);
        if (line === "") {
          const payload = dispatchEvent();
          if (payload === "[DONE]") {
            yield SSE_DONE;
            return;
          }
          if (payload !== null) yield payload;
          continue;
        }
        if (line.startsWith(":")) continue;
        const colon = line.indexOf(":");
        const field = colon === -1 ? line : line.slice(0, colon);
        let value = colon === -1 ? "" : line.slice(colon + 1);
        if (value.startsWith(" ")) value = value.slice(1);
        if (field === "data") dataLines.push(value);
      }
    }
    // A final event without a trailing blank line is still data if the body
    // ended after it. [DONE] without the blank line counts as completion.
    if (buffer.endsWith("\r")) buffer = buffer.slice(0, -1);
    if (buffer !== "") {
      const line = buffer;
      if (!line.startsWith(":")) {
        const colon = line.indexOf(":");
        const field = colon === -1 ? line : line.slice(0, colon);
        let value = colon === -1 ? "" : line.slice(colon + 1);
        if (value.startsWith(" ")) value = value.slice(1);
        if (field === "data") dataLines.push(value);
      }
    }
    const payload = dispatchEvent();
    if (payload === "[DONE]") {
      yield SSE_DONE;
      return;
    }
    if (payload !== null) yield payload;
  } finally {
    clearIdle();
    await reader.cancel().catch(() => undefined);
    try {
      reader.releaseLock();
    } catch {
      // Already released.
    }
  }
}
