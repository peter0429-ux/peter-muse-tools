export const DEFAULT_REQUEST_TIMEOUT_MS = 60_000;

/**
 * JSON request that never throws for a non-JSON body. WorkBuddy answers errors
 * with a JSON envelope, but a proxy or captcha can still return HTML.
 */
export async function requestJson({
  fetchImpl = fetch,
  method,
  url,
  headers,
  body,
  timeoutMs = DEFAULT_REQUEST_TIMEOUT_MS,
  signal,
} = {}) {
  const timeoutSignal = AbortSignal.timeout(timeoutMs);
  const combined = signal ? AbortSignal.any([signal, timeoutSignal]) : timeoutSignal;
  let response;
  try {
    response = await fetchImpl(url, {
      method,
      headers,
      signal: combined,
      ...(body === undefined ? {} : { body }),
    });
  } catch (error) {
    const reason = error instanceof Error ? error.message : String(error);
    throw new Error(`${method} ${url} failed: ${reason}`);
  }
  let json = null;
  const text = await response.text().catch(() => "");
  if (text.trim() !== "") {
    try {
      json = JSON.parse(text);
    } catch {
      json = null;
    }
  }
  return { status: response.status, json, text, headers: response.headers };
}

export function responseData(json) {
  if (typeof json !== "object" || json === null) return undefined;
  const data = json.data;
  return typeof data === "object" && data !== null ? data : undefined;
}

export function responseCode(json) {
  if (typeof json !== "object" || json === null) return undefined;
  return typeof json.code === "number" ? json.code : undefined;
}

export function responseMessage(json) {
  if (typeof json !== "object" || json === null) return "";
  if (typeof json.message === "string" && json.message.length > 0) return json.message;
  if (typeof json.msg === "string" && json.msg.length > 0) return json.msg;
  const display = json.displayMsg;
  if (typeof display === "object" && display !== null && typeof display.zh === "string") {
    return display.zh;
  }
  if (typeof json.error === "string") return json.error;
  if (json.error && typeof json.error.message === "string") return json.error.message;
  return "";
}

export function readString(source, key) {
  const value = source?.[key];
  if (typeof value === "string") return value;
  if (typeof value === "number" && Number.isFinite(value)) return String(value);
  return "";
}

export function decodeJwt(token) {
  if (typeof token !== "string" || token.length === 0) return undefined;
  const parts = token.split(".");
  if (parts.length < 2) return undefined;
  try {
    const payload = JSON.parse(Buffer.from(parts[1], "base64url").toString("utf8"));
    return typeof payload === "object" && payload !== null ? payload : undefined;
  } catch {
    return undefined;
  }
}

export function tokenExpiryMs(token) {
  const payload = decodeJwt(token);
  return typeof payload?.exp === "number" && Number.isFinite(payload.exp)
    ? payload.exp * 1000
    : undefined;
}

export function tokenNickname(token) {
  const payload = decodeJwt(token);
  for (const key of ["nickname", "name", "preferred_username", "email"]) {
    const value = payload?.[key];
    if (typeof value === "string" && value.length > 0) return value;
  }
  return "";
}

export function tokenSubject(token) {
  const payload = decodeJwt(token);
  for (const key of ["sub", "account", "uid", "oneid_account_id"]) {
    const value = payload?.[key];
    if (typeof value === "string" && value.length > 0) return value;
  }
  return "";
}

export function maskIdentifier(value, visible = 8) {
  if (typeof value !== "string" || value.length === 0) return "";
  if (value.length <= visible) return value;
  return `${value.slice(0, visible)}…`;
}

export function safeErrorText(value, max = 2000) {
  let text;
  if (value instanceof Error) text = value.message;
  else if (typeof value === "string") text = value;
  else {
    try {
      text = JSON.stringify(value);
    } catch {
      text = String(value);
    }
  }
  text = String(text ?? "").replace(/\s+/g, " ").trim();
  if (text.length <= max) return text;
  return `${text.slice(0, max - 1)}…`;
}

export function sleep(ms, signal) {
  if (signal?.aborted) {
    return Promise.reject(signal.reason ?? new Error("Aborted"));
  }
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => {
      signal?.removeEventListener("abort", onAbort);
      resolve();
    }, ms);
    timer.unref?.();
    const onAbort = () => {
      clearTimeout(timer);
      reject(signal.reason ?? new Error("Aborted"));
    };
    signal?.addEventListener("abort", onAbort, { once: true });
  });
}

export function formatWhen(ms) {
  if (typeof ms !== "number" || !Number.isFinite(ms) || ms <= 0) return "未知";
  try {
    return new Date(ms).toLocaleString("zh-CN", { timeZone: "Asia/Shanghai" });
  } catch {
    return new Date(ms).toISOString();
  }
}

/** Beijing calendar day (UTC+8, no daylight saving). */
export function beijingDayKey(now = new Date()) {
  const shifted = new Date(now.getTime() + 8 * 3600_000);
  const pad = (value) => String(value).padStart(2, "0");
  return `${shifted.getUTCFullYear()}-${pad(shifted.getUTCMonth() + 1)}-${pad(shifted.getUTCDate())}`;
}

/** Epoch milliseconds for a Beijing wall-clock time on a Beijing date. */
export function beijingClockMs(dayKey, clock) {
  const [year, month, day] = dayKey.split("-").map(Number);
  const [hour, minute] = clock.split(":").map(Number);
  return Date.UTC(year, month - 1, day, hour - 8, minute, 0, 0);
}

export function nextBeijingRun(nowMs, clock) {
  let day = beijingDayKey(new Date(nowMs));
  let at = beijingClockMs(day, clock);
  if (at <= nowMs) {
    const shifted = new Date(nowMs + 8 * 3600_000);
    shifted.setUTCDate(shifted.getUTCDate() + 1);
    day = `${shifted.getUTCFullYear()}-${String(shifted.getUTCMonth() + 1).padStart(2, "0")}-${String(
      shifted.getUTCDate(),
    ).padStart(2, "0")}`;
    at = beijingClockMs(day, clock);
  }
  return { at, day };
}
