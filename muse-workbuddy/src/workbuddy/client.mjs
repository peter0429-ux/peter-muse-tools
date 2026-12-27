import { AccountError, UpstreamError, errorInfo } from "./errors.mjs";
import {
  readString,
  responseCode,
  responseData,
  responseMessage,
  safeErrorText,
} from "./http.mjs";
import { SSE_DONE, SseIdleTimeoutError, readSse } from "./sse.mjs";

const BILLING_TIMEOUT_MS = 60_000;
const CATALOG_TTL_MS = 10 * 60_000;
const CHAT_HEADER_TIMEOUT_MS = 180_000;
const CHECKIN_PATHS = [
  "/v2/billing/meter/checkin-status",
  "/v2/billing/meter/checkin-activity-status",
];

function isPlainObject(value) {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function combineSignals(signal, timeoutMs) {
  const timeout = AbortSignal.timeout(timeoutMs);
  return signal ? AbortSignal.any([signal, timeout]) : timeout;
}

function timeoutOrNetworkError(error, context, signal) {
  if (signal?.aborted) {
    return signal.reason instanceof Error ? signal.reason : new Error("Aborted");
  }
  const name = error?.name ?? error?.cause?.name;
  if (name === "TimeoutError" || error?.code === "ABORT_ERR" || error?.code === "ETIMEDOUT") {
    return new UpstreamError(`${context} timed out.`, {
      code: "UPSTREAM_TIMEOUT",
      retryable: true,
    });
  }
  return new UpstreamError(`${context} failed: ${error?.message ?? String(error)}`, {
    code: "UPSTREAM_NETWORK",
    retryable: true,
  });
}

function businessError(context, { status, json, text }, { retryable = false } = {}) {
  const code = responseCode(json);
  const message =
    responseMessage(json) ||
    (text ? safeErrorText(text, 400) : "") ||
    `HTTP ${status}`;
  const retry = retryable || status === 429 || status >= 500;
  return new UpstreamError(`${context}: ${message}`, {
    code: code === undefined ? `UPSTREAM_HTTP_${status}` : `UPSTREAM_${code}`,
    status,
    businessCode: code,
    retryable: retry,
  });
}

function failureFromResponse(context, result) {
  if (result.status === 429) {
    return businessError(context, result, { retryable: true });
  }
  if (result.status >= 500) {
    return businessError(context, result, { retryable: true });
  }
  return businessError(context, result);
}

function parseJsonText(text) {
  if (!text) return null;
  try {
    return JSON.parse(text);
  } catch {
    return null;
  }
}

function firstValue(sources, keys) {
  for (const source of sources) {
    if (!isPlainObject(source)) continue;
    for (const key of keys) {
      if (source[key] !== undefined && source[key] !== null) return source[key];
    }
  }
  return undefined;
}

function checkinSources(data) {
  const sources = [data];
  if (isPlainObject(data)) {
    for (const key of ["activity", "checkin", "check_in", "result", "status"]) {
      if (isPlainObject(data[key])) sources.push(data[key]);
    }
  }
  return sources;
}

function asBool(value) {
  if (value === true || value === false) return value;
  if (typeof value === "number") return value !== 0;
  if (typeof value === "string") {
    const lower = value.trim().toLowerCase();
    if (["true", "1", "yes", "on"].includes(lower)) return true;
    if (["false", "0", "no", "off", ""].includes(lower)) return false;
  }
  return false;
}

function asNumber(value, fallback = 0) {
  const number = typeof value === "string" ? Number(value) : value;
  return typeof number === "number" && Number.isFinite(number) ? number : fallback;
}

function parseCheckinStatus(data) {
  const sources = checkinSources(data);
  const weekProgress = firstValue(sources, ["week_progress", "weekProgress", "weekProgressList"]);
  return {
    supported: true,
    active: asBool(firstValue(sources, ["active", "isActive", "activityActive", "is_active"])),
    today_checked_in: asBool(
      firstValue(sources, [
        "today_checked_in",
        "todayCheckedIn",
        "checked_in_today",
        "checkedInToday",
        "today_checkin",
        "todayCheckin",
        "has_checked_in",
      ]),
    ),
    streak_days: asNumber(
      firstValue(sources, [
        "streak_days",
        "streakDays",
        "continuousDays",
        "continuous_days",
        "streak",
        "checkin_days",
      ]),
    ),
    daily_credit: asNumber(firstValue(sources, ["daily_credit", "dailyCredit", "daily_credits", "dailyCredits"])),
    today_credit: asNumber(firstValue(sources, ["today_credit", "todayCredit", "today_credits", "todayCredits"])),
    week_checkin_days: asNumber(
      firstValue(sources, ["week_checkin_days", "weekCheckinDays", "week_days", "weekDays"]),
    ),
    week_progress: Array.isArray(weekProgress) ? weekProgress.filter((item) => typeof item === "boolean") : [],
    activity_name: readString(
      { value: firstValue(sources, ["activity_name", "activityName", "theme_name", "themeName"]) },
      "value",
    ),
  };
}

function isMissingRoute(result) {
  if ([404, 405, 501].includes(result.status)) return true;
  if (!isPlainObject(result.json)) return false;
  const message = responseMessage(result.json).toLowerCase();
  return /not found|no route|404|不存在/.test(message);
}

function preciseNumber(source, key) {
  const precise = source?.[`${key}Precise`];
  if (typeof precise === "string") {
    const parsed = Number.parseFloat(precise);
    if (Number.isFinite(parsed)) return parsed;
  }
  if (typeof precise === "number" && Number.isFinite(precise)) return precise;
  const raw = source?.[key];
  return typeof raw === "number" && Number.isFinite(raw) ? raw : 0;
}

function stringField(source, key) {
  return typeof source?.[key] === "string" ? source[key] : "";
}

function attributeOf(entry, key) {
  const attributes = entry?.AccountAttributes;
  if (!Array.isArray(attributes)) return "";
  for (const attribute of attributes) {
    if (attribute?.Key === key && typeof attribute.Value === "string") return attribute.Value;
    if (attribute?.Key === key && (typeof attribute.Value === "number" || typeof attribute.Value === "boolean")) {
      return String(attribute.Value);
    }
  }
  return "";
}

function packageActive(entry, now) {
  if (entry?.Status === 3) return false;
  const expired = Date.parse(stringField(entry, "ExpiredTime").replace(" ", "T"));
  if (Number.isFinite(expired) && now >= expired) return false;
  const deductionEnd = typeof entry?.DeductionEndTime === "number" ? entry.DeductionEndTime : 0;
  if (deductionEnd > 0 && now >= deductionEnd) return false;
  return true;
}

function parseCredits(data, now) {
  const accounts = data?.Response?.Data?.Accounts ?? data?.accounts ?? data?.credits?.accounts;
  if (!Array.isArray(accounts)) throw new Error("余额响应无法解析（缺少 Accounts）");
  const packages = [];
  let total = 0;
  let daily = 0;
  let used = 0;
  let granted = 0;
  for (const entry of accounts) {
    if (!isPlainObject(entry)) continue;
    if (!packageActive(entry, now)) continue;
    const remaining = preciseNumber(entry, "CycleCapacityRemain") || preciseNumber(entry, "CapacityRemain") || 0;
    const size = preciseNumber(entry, "CycleCapacitySize") || preciseNumber(entry, "CapacitySize") || 0;
    const usedInPackage = preciseNumber(entry, "CycleCapacityUsed") || preciseNumber(entry, "CapacityUsed") || 0;
    const grantSource = attributeOf(entry, "grantSource");
    total += remaining;
    used += usedInPackage;
    granted += size;
    if (grantSource.startsWith("daily")) daily += remaining;
    packages.push({
      name:
        stringField(entry, "PackageName") ||
        stringField(entry, "SubProductName") ||
        stringField(entry, "PackageCode"),
      unit: stringField(entry, "CapacityUnit") || stringField(entry, "OriginUnit") || "credits",
      remaining,
      size,
      grant_source: grantSource,
      expires_at: stringField(entry, "CycleEndTime") || stringField(entry, "ExpiredTime") || null,
    });
  }
  const round = (value) => Math.round(value * 100) / 100;
  return { total: round(total), daily: round(daily), granted: round(granted), used: round(used), packages };
}

function mergeUsage(current, incoming) {
  if (!incoming || typeof incoming !== "object") return current;
  const next = current ?? { inputTokens: 0, outputTokens: 0, totalTokens: 0 };
  next.inputTokens += Number(incoming.inputTokens ?? incoming.prompt_tokens) || 0;
  next.outputTokens += Number(incoming.outputTokens ?? incoming.completion_tokens) || 0;
  next.totalTokens += Number(incoming.totalTokens ?? incoming.total_tokens) || 0;
  return next;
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

function sanitizeSystem(text) {
  if (typeof text !== "string") return text;
  return text
    .replace(/DeepSeek Harness/g, "this harness")
    .replace(/(explicitly referenced\.) (Relative paths resolve from the workspace root)/g, "$1\n$2");
}

function buildBaseHeaders(creds) {
  return {
    Authorization: `Bearer ${creds.accessToken}`,
    Accept: "application/json",
    "Content-Type": "application/json",
    "X-Domain": creds.region.apiDomain,
    "X-Product": "SaaS",
    "X-Product-Code": "workbuddy",
    "User-Agent": creds.region.userAgent,
  };
}

function buildChatHeaders({ region, route, token, model, conversationId, messageId }) {
  return {
    Authorization: `Bearer ${token}`,
    Accept: "text/event-stream",
    "Content-Type": "application/json",
    "X-Domain": route.apiDomain,
    "X-Product": "SaaS",
    "X-Product-Code": "workbuddy",
    "X-Agent-Purpose": "conversation",
    "X-Agent-Intent": "craft",
    "X-Agent-Runtime": "local-agent",
    "X-IDE-Name": "WorkBuddy",
    "X-IDE-Type": "WorkBuddy",
    "X-IDE-Version": region.version,
    "User-Agent": region.userAgent,
    "X-Session-ID": conversationId,
    "X-Model-ID": model,
    "X-Conversation-ID": conversationId,
    "X-Conversation-Message-ID": messageId,
    "X-Conversation-Request-ID": messageId,
    "X-Request-ID": messageId,
  };
}

function buildChatBody({ model, messages, tools, conversationId, maxOutputTokens, reasoningEffort }) {
  const wireMessages = [];
  for (const message of messages ?? []) {
    if (!message || typeof message !== "object") continue;
    if (message.role === "system" || message.role === "developer") {
      wireMessages.push({ role: "system", content: sanitizeSystem(String(message.content ?? "")) });
    } else if (message.role === "assistant") {
      const assistant = { role: "assistant", content: message.content ?? null };
      if (message.reasoning_content) assistant.reasoning_content = message.reasoning_content;
      if (Array.isArray(message.tool_calls) && message.tool_calls.length > 0) {
        assistant.tool_calls = message.tool_calls;
      }
      wireMessages.push(assistant);
    } else if (message.role === "tool") {
      wireMessages.push({
        role: "tool",
        tool_call_id: message.tool_call_id,
        content: String(message.content ?? ""),
      });
    } else {
      wireMessages.push({ role: "user", content: String(message.content ?? "") });
    }
  }
  if (wireMessages.length === 0 || wireMessages[0].role !== "system") {
    wireMessages.unshift({ role: "system", content: "You are a helpful assistant." });
  }
  const body = {
    model,
    messages: wireMessages,
    stream: true,
    stream_options: { include_usage: true },
    prompt_cache_key: conversationId,
  };
  if (typeof maxOutputTokens === "number" && maxOutputTokens > 0) {
    body.max_tokens = maxOutputTokens;
  }
  if (typeof reasoningEffort === "string" && reasoningEffort.length > 0) {
    body.reasoning_effort = reasoningEffort;
  }
  if (Array.isArray(tools) && tools.length > 0) body.tools = tools;
  return body;
}

function normalizeModel(meta) {
  const id = readString(meta, "id");
  if (!id) return null;
  const tags = Array.isArray(meta?.tags) ? meta.tags.filter((tag) => typeof tag === "string") : [];
  const contextLengths = Array.isArray(meta?.contextWindow?.supportedLengths)
    ? meta.contextWindow.supportedLengths.filter((value) => typeof value === "number")
    : [];
  const efforts = Array.isArray(meta?.reasoning?.supportedEfforts)
    ? meta.reasoning.supportedEfforts.filter((value) => typeof value === "string")
    : [];
  return {
    id,
    name: readString(meta, "name") || id,
    vendor: readString(meta, "vendor"),
    max_input_tokens: asNumber(meta?.maxInputTokens, 0),
    max_output_tokens: asNumber(meta?.maxOutputTokens, 0),
    context_lengths: contextLengths,
    supports_images: meta?.supportsImages === true,
    supports_tools: meta?.supportsToolCall === true,
    supports_reasoning: meta?.supportsReasoning === true,
    reasoning_efforts: efforts,
    credits: readString(meta, "credits"),
    tags,
    description: readString(meta, "descriptionZh") || readString(meta, "descriptionEn") || "",
  };
}

function shouldKeepModel(meta) {
  const id = readString(meta, "id");
  if (!id) return false;
  if (/^(nes-|completion-|codewise-)/.test(id)) return false;
  if (meta?.supportsExtra === true) return false;
  if (typeof meta?.maxOutputTokens === "number" && meta.maxOutputTokens <= 256) return false;
  if (Array.isArray(meta?.tags) && meta.tags.includes("text-to-image")) return false;
  return true;
}

export class WorkBuddyClient {
  constructor({
    accounts,
    fetchImpl = fetch,
    logger = null,
    catalogTtlMs = CATALOG_TTL_MS,
    now = () => Date.now(),
    redactor = accounts?.redactor,
  } = {}) {
    if (!accounts) throw new TypeError("WorkBuddyClient needs an AccountManager.");
    this.accounts = accounts;
    this.fetchImpl = fetchImpl;
    this.logger = logger;
    this.regions = accounts.regions;
    this.catalogTtlMs = catalogTtlMs;
    this.now = now;
    this.redactor = redactor;
    this.catalogCache = new Map();
  }

  #region(info) {
    return this.regions[info.region] ?? this.regions.cn;
  }

  #redact(value) {
    return this.redactor ? this.redactor.redact(String(value ?? "")) : String(value ?? "");
  }

  async #authedResponse(ref, buildRequest, { signal } = {}) {
    if (signal?.aborted) throw signal.reason instanceof Error ? signal.reason : new Error("Aborted");
    let creds = await this.accounts.freshAccess(ref);
    if (signal?.aborted) throw signal.reason instanceof Error ? signal.reason : new Error("Aborted");
    let response = await buildRequest(creds);
    if (![401, 403].includes(response.status)) return { response, creds };

    await response.body?.cancel?.().catch(() => undefined);
    if (signal?.aborted) throw signal.reason instanceof Error ? signal.reason : new Error("Aborted");
    const accountId = creds.account.id;
    creds = await this.accounts.freshAccess(accountId, { force: true });
    if (signal?.aborted) throw signal.reason instanceof Error ? signal.reason : new Error("Aborted");
    response = await buildRequest(creds);
    if (![401, 403].includes(response.status)) return { response, creds };

    const text = await response.text().catch(() => "");
    const json = parseJsonText(text);
    const message =
      responseMessage(json) || (text ? safeErrorText(text, 300) : "") || `HTTP ${response.status}`;
    await this.accounts.markAuthFailure(accountId, this.#redact(message)).catch(() => undefined);
    throw new AccountError(
      `WorkBuddy account "${creds.account.display_name}" needs a new browser login: ${message}`,
      { code: "ACCOUNT_LOGIN_REQUIRED", status: response.status },
    );
  }

  async #apiJson(ref, { path, method = "POST", body, timeoutMs = BILLING_TIMEOUT_MS, signal } = {}) {
    try {
      const { response, creds } = await this.#authedResponse(
        ref,
        (credentials) =>
          this.fetchImpl(`${credentials.region.endpoint}${path}`, {
            method,
            headers: buildBaseHeaders(credentials),
            ...(body === undefined ? {} : { body }),
            signal: combineSignals(signal, timeoutMs),
          }),
        { signal },
      );
      let text = "";
      try {
        text = await response.text();
      } catch (error) {
        throw timeoutOrNetworkError(error, `WorkBuddy ${path} response read`, signal);
      }
      const json = parseJsonText(text);
      return { status: response.status, json, text, creds, response };
    } catch (error) {
      if (error instanceof AccountError || error instanceof UpstreamError) throw error;
      throw timeoutOrNetworkError(error, `WorkBuddy ${path} request`, signal);
    }
  }

  async credits(ref) {
    const info = await this.accounts.resolve(ref);
    const result = await this.#apiJson(info.id, {
      path: "/v2/billing/meter/get-user-resource",
      body: "{}",
    });
    const code = responseCode(result.json);
    const data = responseData(result.json);
    if (result.status !== 200 || (code !== undefined && code !== 0) || !data) {
      throw failureFromResponse("WorkBuddy credits query", result);
    }
    try {
      const parsed = parseCredits(data, this.now());
      return {
        supported: true,
        ok: true,
        ...parsed,
        account_id: info.id,
        checked_at: new Date(this.now()).toISOString(),
      };
    } catch (error) {
      throw new UpstreamError(`WorkBuddy credits query: ${error.message}`, {
        code: "CREDITS_PARSE_ERROR",
        status: result.status,
      });
    }
  }

  async checkinStatus(ref) {
    const info = await this.accounts.resolve(ref);
    const region = this.#region(info);
    if (region.hasCheckin !== true) {
      return {
        supported: false,
        reason: `${region.label}没有每日签到接口（仅国内版支持）。`,
        account_id: info.id,
      };
    }
    let lastError;
    for (const path of CHECKIN_PATHS) {
      let result;
      try {
        result = await this.#apiJson(info.id, { path, body: "{}" });
      } catch (error) {
        if (error instanceof AccountError) throw error;
        lastError = error;
        continue;
      }
      if (isMissingRoute(result) || result.status === 404 || result.status === 405) {
        lastError = failureFromResponse("WorkBuddy check-in status", result);
        continue;
      }
      const code = responseCode(result.json);
      const data = responseData(result.json);
      if (result.status === 200 && data && (code === undefined || code === 0)) {
        return {
          ...parseCheckinStatus(data),
          account_id: info.id,
          endpoint: path,
          checked_at: new Date(this.now()).toISOString(),
        };
      }
      lastError = failureFromResponse("WorkBuddy check-in status", result);
      throw lastError;
    }
    throw lastError ?? new UpstreamError("WorkBuddy check-in status is unavailable.", {
      code: "CHECKIN_STATUS_FAILED",
    });
  }

  async claimCheckin(ref) {
    const info = await this.accounts.resolve(ref);
    const region = this.#region(info);
    if (region.hasCheckin !== true) {
      return {
        supported: false,
        reason: `${region.label}没有每日签到接口（仅国内版支持）。`,
        account_id: info.id,
      };
    }
    const result = await this.#apiJson(info.id, {
      path: "/v2/billing/meter/daily-checkin",
      body: "{}",
    });
    const code = responseCode(result.json);
    const data = responseData(result.json);
    const message = responseMessage(result.json) || result.text || "";
    const combined = `${message} ${result.text ?? ""}`.toLowerCase();
    if (
      code === 11140 ||
      /11140|request illegal|账号受限|风控|封禁|abnormal behavior/.test(combined)
    ) {
      return {
        supported: true,
        ok: false,
        risk: true,
        code,
        message: message || "WorkBuddy reported an account-risk signal.",
        account_id: info.id,
        status: result.status,
      };
    }
    if (code === 10001 || code === 1001) {
      return {
        supported: true,
        ok: true,
        already: true,
        claimed: false,
        inactive: false,
        code,
        message: message || "今天已签到。",
        account_id: info.id,
        status: result.status,
      };
    }
    if (code === 1002 || code === 1003) {
      return {
        supported: true,
        ok: false,
        inactive: true,
        code,
        message: message || "当前没有可领取的签到活动。",
        account_id: info.id,
        status: result.status,
      };
    }
    const success = result.status === 200 && (code === undefined || code === 0 || code === 200);
    if (!success) {
      throw failureFromResponse("WorkBuddy daily check-in", result);
    }
    const sources = checkinSources(data);
    return {
      supported: true,
      ok: true,
      claimed: true,
      already: false,
      inactive: false,
      code,
      credit: asNumber(firstValue(sources, ["credit", "daily_credit", "dailyCredit", "reward", "score", "points", "credits"])),
      streak_days: asNumber(
        firstValue(sources, [
          "streak_days",
          "streakDays",
          "continuousDays",
          "continuous_days",
          "streak",
          "checkin_days",
        ]),
      ),
      is_streak_day: asBool(firstValue(sources, ["is_streak_day", "isStreakDay"])),
      message: message || "签到成功。",
      account_id: info.id,
      status: result.status,
    };
  }

  #catalogCacheKey(info) {
    return `${info.id}`;
  }

  async #fetchCatalogSource(ref, path) {
    return this.#apiJson(ref, { path, method: "GET", timeoutMs: BILLING_TIMEOUT_MS });
  }

  async listModels(ref, { refresh = false } = {}) {
    const info = await this.accounts.resolve(ref);
    const cacheKey = this.#catalogCacheKey(info);
    const cached = this.catalogCache.get(cacheKey);
    if (!refresh && cached && this.now() - cached.at < this.catalogTtlMs) {
      return { ...cached.value, cached: true };
    }
    const [scoped, config] = await Promise.all([
      this.#fetchCatalogSource(info.id, "/console/enterprises/personal/models").catch((error) => ({
        error,
      })),
      this.#fetchCatalogSource(info.id, "/v3/config").catch((error) => ({ error })),
    ]);
    const reasons = [];
    const lists = [];
    for (const [name, result] of [
      ["scoped", scoped],
      ["config", config],
    ]) {
      if (result.error) {
        if (result.error instanceof AccountError) throw result.error;
        reasons.push(`${name}: ${result.error.message}`);
        continue;
      }
      const code = responseCode(result.json);
      const data = responseData(result.json);
      if (result.status !== 200 || (code !== undefined && code !== 0) || !data) {
        reasons.push(
          `${name}: ${responseMessage(result.json) || `HTTP ${result.status}`}`,
        );
        continue;
      }
      const models = Array.isArray(data.models) ? data.models : [];
      lists.push({ name, models });
    }
    if (lists.length === 0) {
      throw new UpstreamError(
        `Could not load the WorkBuddy model catalog${reasons.length ? `: ${reasons.join("; ")}` : ""}`,
        { code: "MODEL_CATALOG_FAILED" },
      );
    }
    const byId = new Map();
    for (const { models } of lists) {
      for (const meta of models) {
        if (!isPlainObject(meta)) continue;
        if (!shouldKeepModel(meta)) continue;
        const normalized = normalizeModel(meta);
        if (!normalized) continue;
        const existing = byId.get(normalized.id);
        if (!existing) {
          byId.set(normalized.id, normalized);
        } else {
          const merged = { ...existing };
          for (const [key, value] of Object.entries(normalized)) {
            if (value === "" || value === null || value === undefined) continue;
            if (["supports_images", "supports_tools", "supports_reasoning"].includes(key)) {
              merged[key] = Boolean(existing[key] || value);
            } else if (Array.isArray(value)) {
              if (value.length > 0 && (!Array.isArray(existing[key]) || existing[key].length === 0)) {
                merged[key] = value;
              } else if (Array.isArray(existing[key]) && value.length > 0 && key !== "context_lengths") {
                merged[key] = [...new Set([...existing[key], ...value])];
              }
            } else if (existing[key] === undefined || existing[key] === null || existing[key] === "" || existing[key] === 0) {
              merged[key] = value;
            }
          }
          byId.set(normalized.id, merged);
        }
      }
    }
    const value = {
      supported: true,
      models: [...byId.values()],
      source: lists[0].name,
      reasons,
      fetched_at: new Date(this.now()).toISOString(),
    };
    this.catalogCache.set(cacheKey, { at: this.now(), value });
    return { ...value, cached: false };
  }

  async chat({
    ref,
    model,
    messages,
    tools = [],
    conversationId,
    messageId,
    signal,
    idleTimeoutMs = 120_000,
    maxOutputTokens,
    reasoningEffort,
  }) {
    if (typeof model !== "string" || model.trim() === "") {
      throw new UpstreamError("A WorkBuddy model id is required.", { code: "INVALID_MODEL" });
    }
    if (!Array.isArray(messages) || messages.length === 0) {
      throw new UpstreamError("Chat messages must be a non-empty array.", {
        code: "INVALID_MESSAGES",
      });
    }
    const info = await this.accounts.resolve(ref);
    const region = this.#region(info);
    const body = buildChatBody({
      model,
      messages,
      tools,
      conversationId,
      maxOutputTokens,
      reasoningEffort,
    });
    const encoded = JSON.stringify(body);
    let lastError = null;

    for (const route of region.chatRoutes) {
      const controller = new AbortController();
      let timedOut = false;
      const externalAbort = () => {
        controller.abort(signal?.reason instanceof Error ? signal.reason : new Error("Aborted"));
      };
      if (signal?.aborted) externalAbort();
      else signal?.addEventListener("abort", externalAbort, { once: true });
      const headerTimer = setTimeout(() => {
        timedOut = true;
        controller.abort(new Error("WorkBuddy chat request timed out waiting for headers."));
      }, CHAT_HEADER_TIMEOUT_MS);
      headerTimer.unref?.();

      let response;
      try {
        const authed = await this.#authedResponse(
          info.id,
          (credentials) =>
            this.fetchImpl(`${route.endpoint}/v2/chat/completions`, {
              method: "POST",
              headers: buildChatHeaders({
                region,
                route,
                token: credentials.accessToken,
                model,
                conversationId,
                messageId,
              }),
              body: encoded,
              signal: controller.signal,
            }),
          { signal: controller.signal },
        );
        response = authed.response;
      } catch (error) {
        clearTimeout(headerTimer);
        signal?.removeEventListener("abort", externalAbort);
        if (error instanceof AccountError) throw error;
        if (signal?.aborted) throw signal.reason instanceof Error ? signal.reason : new Error("Aborted");
        if (timedOut) {
          lastError = new UpstreamError("WorkBuddy chat request timed out before headers.", {
            code: "CHAT_HEADER_TIMEOUT",
            retryable: true,
          });
        } else if (error instanceof UpstreamError) {
          lastError = error;
        } else {
          lastError = timeoutOrNetworkError(error, "WorkBuddy chat request", signal);
        }
        continue;
      } finally {
        clearTimeout(headerTimer);
      }

      if (!response.ok) {
        let text = "";
        try {
          text = await response.text();
        } catch {
          text = "";
        }
        signal?.removeEventListener("abort", externalAbort);
        const json = parseJsonText(text);
        const code = responseCode(json);
        const fallbackWorthy =
          response.status === 404 ||
          response.status === 408 ||
          response.status >= 500 ||
          code === 11128;
        lastError = failureFromResponse("WorkBuddy chat request", {
          status: response.status,
          json,
          text,
        });
        if (fallbackWorthy) continue;
        throw lastError;
      }

      const contentType = response.headers?.get?.("content-type") ?? "";
      if (contentType && !contentType.toLowerCase().includes("text/event-stream")) {
        const text = await response.text().catch(() => "");
        signal?.removeEventListener("abort", externalAbort);
        const json = parseJsonText(text);
        throw failureFromResponse("WorkBuddy chat request", {
          status: response.status,
          json,
          text,
        });
      }

      try {
        const parsed = await this.#consumeChatStream(response, {
          signal,
          idleTimeoutMs,
          abort: (error) => {
            timedOut = true;
            controller.abort(error);
          },
        });
        if (signal?.aborted) throw signal.reason instanceof Error ? signal.reason : new Error("Aborted");
        if (parsed.finishReason === "error") {
          throw new UpstreamError("WorkBuddy ended the response with finish_reason=error.", {
            code: "CHAT_STREAM_ERROR",
            retryable: true,
          });
        }
        if (parsed.finishReason === "refusal" || parsed.finishReason === "content_filter") {
          throw new UpstreamError(
            `WorkBuddy refused the response (finish_reason=${parsed.finishReason}).`,
            { code: "CONTENT_REFUSED" },
          );
        }
        if (!parsed.streamDone && parsed.finishReason === undefined) {
          throw new UpstreamError("WorkBuddy closed the stream before finish_reason/[DONE].", {
            code: "STREAM_INCOMPLETE",
            retryable: true,
          });
        }
        if (parsed.toolCalls.length === 0 && parsed.text.trim() === "") {
          throw new UpstreamError("WorkBuddy returned an empty response.", {
            code: "EMPTY_RESPONSE",
            retryable: true,
          });
        }
        if (
          parsed.toolCalls.length === 0 &&
          (parsed.finishReason === "length" || parsed.finishReason === "max_tokens")
        ) {
          throw new UpstreamError(
            "WorkBuddy stopped at the output limit before completing the reply. Raise subagent.api.maxOutputTokens or use a shorter task.",
            { code: "OUTPUT_TRUNCATED" },
          );
        }
        return { ...parsed, route: route.endpoint, model };
      } catch (error) {
        signal?.removeEventListener("abort", externalAbort);
        if (error instanceof SseIdleTimeoutError || timedOut) {
          throw new UpstreamError("WorkBuddy chat stream timed out.", {
            code: "CHAT_STREAM_TIMEOUT",
            retryable: true,
          });
        }
        if (error instanceof AccountError) throw error;
        throw error;
      } finally {
        signal?.removeEventListener("abort", externalAbort);
      }
    }
    throw lastError ?? new UpstreamError("All WorkBuddy chat routes failed.", {
      code: "CHAT_ROUTES_FAILED",
      retryable: true,
    });
  }

  async #consumeChatStream(response, { signal, idleTimeoutMs, abort }) {
    const toolCalls = new Map();
    let text = "";
    let reasoning = "";
    let finishReason;
    let responseId;
    let usage = null;
    let usageRaw = null;
    let streamDone = false;
    let sawNonEmpty = false;

    for await (const payload of readSse(response, { signal, idleTimeoutMs, abort })) {
      if (payload === SSE_DONE) {
        streamDone = true;
        break;
      }
      let data;
      try {
        data = JSON.parse(payload);
      } catch {
        continue;
      }
      if (data === null || typeof data !== "object") continue;
      if (data.code !== undefined && typeof data.code === "number" && data.code !== 0) {
        throw new UpstreamError(`WorkBuddy stream error code ${data.code}: ${responseMessage(data)}`, {
          code: `UPSTREAM_${data.code}`,
          businessCode: data.code,
        });
      }
      if (data.error !== undefined) {
        const message =
          typeof data.error === "string"
            ? data.error
            : data.error?.message ?? JSON.stringify(data.error);
        throw new UpstreamError(`WorkBuddy stream error: ${message}`, {
          code: "CHAT_STREAM_ERROR",
          retryable: true,
        });
      }
      if (typeof data.id === "string" && data.id.length > 0) responseId = data.id;
      if (data.usage && typeof data.usage === "object") {
        usage = mergeUsage(usage, normalizeUsage(data.usage));
        usageRaw = data.usage;
      }
      const choice = data.choices?.[0];
      if (typeof choice?.finish_reason === "string" && choice.finish_reason.length > 0) {
        finishReason = choice.finish_reason;
      }
      const delta = choice?.delta ?? choice?.message;
      if (!delta) continue;
      if (typeof delta.content === "string" && delta.content.length > 0) {
        text += delta.content;
        sawNonEmpty = true;
      }
      if (typeof delta.reasoning_content === "string" && delta.reasoning_content.length > 0) {
        reasoning += delta.reasoning_content;
        sawNonEmpty = true;
      }
      const rawCalls = Array.isArray(delta.tool_calls) ? delta.tool_calls : [];
      for (const call of rawCalls) {
        if (call === null || typeof call !== "object") continue;
        const index = Number.isInteger(call.index) ? call.index : 0;
        let entry = toolCalls.get(index);
        if (!entry) {
          entry = { id: undefined, name: "", arguments: "" };
          toolCalls.set(index, entry);
        }
        if (typeof call.id === "string" && call.id.length > 0) entry.id = call.id;
        if (typeof call.function?.name === "string" && call.function.name.length > 0) {
          entry.name = call.function.name;
        }
        if (typeof call.function?.arguments === "string") entry.arguments += call.function.arguments;
        else if (call.function?.arguments && typeof call.function.arguments === "object") {
          entry.arguments += JSON.stringify(call.function.arguments);
        }
        sawNonEmpty = true;
      }
    }

    const ordered = [...toolCalls.entries()]
      .sort(([a], [b]) => a - b)
      .map(([index, entry]) => {
        const parsed = parseArguments(entry.arguments);
        return {
          id: entry.id || `call_${index}`,
          name: entry.name,
          args: parsed.args,
          rawArguments: entry.arguments,
          argumentError: entry.name ? parsed.error : "Tool call did not include a function name.",
        };
      })
      .filter((call) => call.name);

    if (!sawNonEmpty && ordered.length === 0) {
      return {
        text: "",
        reasoning: "",
        toolCalls: [],
        usage: usage ?? { inputTokens: 0, outputTokens: 0, totalTokens: 0 },
        finishReason,
        responseId,
        streamDone,
      };
    }

    return {
      text,
      reasoning,
      toolCalls: ordered,
      usage: usage ?? { inputTokens: 0, outputTokens: 0, totalTokens: 0 },
      finishReason,
      responseId,
      streamDone,
      usageRaw,
    };
  }
}

export {
  sanitizeSystem,
  buildChatBody,
  parseCheckinStatus,
  parseCredits,
  errorInfo,
};
