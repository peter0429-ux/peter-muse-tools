import { randomBytes, randomUUID } from "node:crypto";
import {
  requestJson,
  responseCode,
  responseData,
  responseMessage,
  readString,
  sleep,
  formatWhen,
} from "./http.mjs";
import { AccountError, UpstreamError } from "./errors.mjs";

const LOGIN_TIMEOUT_MS = 5 * 60_000;
const POLL_INTERVAL_MS = 1500;
const TOKEN_NOT_READY = 11217;
const STATE_TIMEOUT_MS = 15_000;
const RESULT_RETENTION_MS = 15 * 60_000;

function decorateAuthUrl(authUrl, region) {
  try {
    const url = new URL(authUrl);
    url.searchParams.set("version", region.version);
    url.searchParams.set("loginSessionId", randomUUID());
    return url.toString();
  } catch {
    return authUrl;
  }
}

function loginPublic(entry, now = Date.now()) {
  return {
    login_id: entry.id,
    status: entry.status,
    region: entry.regionId,
    site: entry.regionId === "intl" ? "国际版" : "国内版",
    label: entry.label || "",
    auth_url: entry.authUrl,
    expires_in_seconds: Math.max(0, Math.ceil((entry.expiresAt - now) / 1000)),
    expires_at: formatWhen(entry.expiresAt),
    account: entry.account ?? null,
    active: entry.active ?? null,
    error: entry.error ?? null,
  };
}

export class LoginManager {
  constructor({ accounts, env = process.env, fetchImpl = fetch, logger = null, now = () => Date.now(), pollIntervalMs = POLL_INTERVAL_MS, timeoutMs = LOGIN_TIMEOUT_MS, resultRetentionMs = RESULT_RETENTION_MS }) {
    this.accounts = accounts;
    this.regions = accounts.regions;
    this.fetchImpl = fetchImpl;
    this.logger = logger;
    this.now = now;
    this.pollIntervalMs = pollIntervalMs;
    this.timeoutMs = timeoutMs;
    this.resultRetentionMs = resultRetentionMs;
    this.pending = new Map();
  }

  #region(regionId) {
    const region = this.regions[String(regionId ?? "cn").toLowerCase()];
    if (!region) {
      throw new AccountError(`Unknown WorkBuddy region: ${regionId}. Use "cn" or "intl".`, {
        code: "INVALID_REGION",
      });
    }
    return region;
  }

  #headers(region, extra = {}) {
    return {
      "X-Domain": region.apiDomain,
      "User-Agent": region.userAgent,
      ...extra,
    };
  }

  async start({ regionId = "cn", label = "", activate = true } = {}) {
    const region = this.#region(regionId);
    const startedAt = this.now();
    let state;
    let authUrl;
    try {
      const response = await requestJson({
        fetchImpl: this.fetchImpl,
        method: "POST",
        url: `${region.endpoint}/v2/plugin/auth/state?platform=${encodeURIComponent(region.platform)}`,
        headers: this.#headers(region, {
          "X-No-Authorization": "true",
          "X-No-User-Id": "true",
          "X-No-Enterprise-Id": "true",
          "X-No-Department-Info": "true",
          Accept: "application/json",
        }),
        timeoutMs: STATE_TIMEOUT_MS,
      });
      const data = responseData(response.json);
      state = readString(data, "state");
      authUrl = readString(data, "authUrl");
      if (response.status !== 200 || !state || !authUrl) {
        throw new UpstreamError(
          `WorkBuddy login start failed (HTTP ${response.status}): ${
            responseMessage(response.json) || "missing state/authUrl"
          }`,
          { code: "LOGIN_START_FAILED" },
        );
      }
    } catch (error) {
      if (error instanceof AccountError || error instanceof UpstreamError) throw error;
      throw new UpstreamError(`WorkBuddy login start failed: ${error.message}`, {
        code: "LOGIN_START_FAILED",
      });
    }

    const id = `login_${randomBytes(10).toString("hex")}`;
    const entry = {
      id,
      regionId: region.id,
      label: typeof label === "string" ? label.trim().slice(0, 80) : "",
      activate: activate !== false,
      state,
      authUrl: decorateAuthUrl(authUrl, region),
      status: "waiting",
      createdAt: startedAt,
      expiresAt: startedAt + this.timeoutMs,
      account: null,
      active: null,
      error: null,
      done: null,
    };
    entry.done = this.#poll(entry, region).catch((error) => {
      entry.status = "failed";
      entry.error = this.accounts.redactor.redact(error.message ?? String(error));
      if (this.logger) this.logger.warn("WorkBuddy login flow failed", { login_id: id, error: entry.error });
      return entry;
    });
    this.pending.set(id, entry);
    this.#scheduleCleanup(entry);
    return loginPublic(entry, startedAt);
  }

  async #poll(entry, region) {
    const deadline = entry.createdAt + this.timeoutMs;
    let networkFailures = 0;
    for (;;) {
      if (this.now() >= deadline) {
        entry.status = "expired";
        entry.error = "登录授权超时（5 分钟）。请重新调用 workbuddy_login_start。";
        return entry;
      }
      await sleep(this.pollIntervalMs);
      let response;
      try {
        response = await requestJson({
          fetchImpl: this.fetchImpl,
          method: "GET",
          url: `${region.endpoint}/v2/plugin/auth/token?state=${encodeURIComponent(entry.state)}`,
          headers: this.#headers(region, {
            "X-No-Authorization": "true",
            Accept: "application/json",
          }),
          timeoutMs: STATE_TIMEOUT_MS,
        });
        networkFailures = 0;
      } catch (error) {
        networkFailures += 1;
        entry.error = `等待登录时网络异常：${error.message}`;
        if (networkFailures >= 5) {
          entry.status = "failed";
          entry.error = `WorkBuddy 登录接口暂时不可用：${error.message}`;
          return entry;
        }
        if (this.now() >= deadline) {
          entry.status = "expired";
          return entry;
        }
        continue;
      }
      const code = responseCode(response.json);
      const data = responseData(response.json);
      const accessToken = readString(data, "accessToken");
      if (response.status === 200 && accessToken) {
        const token = {
          accessToken,
          refreshToken: readString(data, "refreshToken"),
          expiresIn: typeof data.expiresIn === "number" ? data.expiresIn : 0,
          refreshExpiresIn: typeof data.refreshExpiresIn === "number" ? data.refreshExpiresIn : 0,
          domain: readString(data, "domain"),
        };
        let accountInfo = {};
        try {
          const info = await requestJson({
            fetchImpl: this.fetchImpl,
            method: "GET",
            url: `${region.endpoint}/v2/plugin/login/account?state=${encodeURIComponent(entry.state)}`,
            headers: this.#headers(region, {
              "X-Domain": token.domain || region.apiDomain,
              Authorization: `Bearer ${token.accessToken}`,
              "X-No-User-Id": "true",
              "X-No-Enterprise-Id": "true",
              Accept: "application/json",
            }),
            timeoutMs: STATE_TIMEOUT_MS,
          });
          const infoData = responseData(info.json);
          if (info.status === 200 && infoData) {
            accountInfo = {
              uid: readString(infoData, "uid"),
              nickname: readString(infoData, "nickname"),
              enterpriseId: readString(infoData, "enterpriseId"),
              accountType: readString(infoData, "type") || readString(infoData, "accountType"),
            };
          }
        } catch {
          // The uid can still be derived from the access token.
        }
        try {
          const stored = await this.accounts.upsertLogin({
            token,
            account: accountInfo,
            regionId: region.id,
            label: entry.label,
            activate: entry.activate,
          });
          entry.account = stored.account;
          entry.active = stored.active;
          entry.status = "ready";
          entry.error = null;
          if (this.logger) {
            this.logger.info("WorkBuddy account logged in", {
              account_id: stored.account.id,
              region: region.id,
              active: stored.account.active,
            });
          }
          return entry;
        } catch (error) {
          entry.status = "failed";
          entry.error = this.accounts.redactor.redact(error.message ?? String(error));
          if (this.logger) this.logger.warn("Could not save WorkBuddy login", { login_id: entry.id, error: entry.error });
          return entry;
        }
      }
      if (code === TOKEN_NOT_READY) {
        entry.error = null;
        continue;
      }
      if (response.status >= 500) {
        entry.error = `WorkBuddy 登录接口暂时不可用（HTTP ${response.status}），正在重试。`;
        continue;
      }
      entry.status = "failed";
      entry.error =
        responseMessage(response.json) ||
        `WorkBuddy 登录失败（HTTP ${response.status}${code !== undefined ? `, code ${code}` : ""}）`;
      return entry;
    }
  }

  #scheduleCleanup(entry) {
    const delay = Math.max(0, entry.expiresAt + this.resultRetentionMs - this.now());
    const timer = setTimeout(() => {
      if (this.pending.get(entry.id) === entry) this.pending.delete(entry.id);
    }, Math.min(delay, 24 * 3600_000));
    timer.unref?.();
  }

  async check({ loginId, waitSeconds = 20 } = {}) {
    const entry = this.pending.get(String(loginId ?? ""));
    if (!entry) {
      throw new AccountError(
        `Login session not found or already expired: ${loginId}. Start a new login with workbuddy_login_start.`,
        { code: "LOGIN_NOT_FOUND" },
      );
    }
    const wait = Math.max(0, Math.min(Number(waitSeconds) || 0, 50));
    if (wait > 0 && (entry.status === "waiting" || entry.status === "expired")) {
      await Promise.race([entry.done, sleep(wait * 1000)]);
    }
    return loginPublic(entry, this.now());
  }

  cleanupExpired() {
    const now = this.now();
    for (const [id, entry] of this.pending) {
      if (entry.expiresAt + this.resultRetentionMs <= now) this.pending.delete(id);
    }
  }
}
