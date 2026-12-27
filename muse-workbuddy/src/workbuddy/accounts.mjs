import { createHash } from "node:crypto";
import { promises as fs } from "node:fs";
import path from "node:path";
import { filesFor } from "../config.mjs";
import { ensureDir, readJsonFile, writeJsonAtomic } from "../util/fs.mjs";
import { withFileLock } from "../util/lock.mjs";
import { buildRegions, regionLabelFor } from "./regions.mjs";
import {
  requestJson,
  responseCode,
  responseData,
  responseMessage,
  readString,
  tokenExpiryMs,
  tokenNickname,
  tokenSubject,
  maskIdentifier,
  formatWhen,
} from "./http.mjs";
import { AccountError, UpstreamError } from "./errors.mjs";
import { createRedactor } from "../util/redact.mjs";

export const ACCOUNT_STORE_VERSION = 1;
export const ACCOUNT_TOKEN_MAX_AGE_MS = 120_000;
export const ACCOUNT_REFRESH_LOCK = "accounts";
const REFRESH_TIMEOUT_MS = 30_000;

function stamp(now) {
  return new Date(now).toISOString();
}

function normalizeLabel(value) {
  if (typeof value !== "string") return "";
  const text = value.replace(/[\u0000-\u001f\u007f]/g, " ").trim();
  return text.slice(0, 80);
}

function isPlainObject(value) {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function emptyStore() {
  return { version: ACCOUNT_STORE_VERSION, active: null, accounts: [] };
}

function validateStore(raw, file) {
  if (!isPlainObject(raw) || !Array.isArray(raw.accounts)) {
    throw new AccountError(`Account store is invalid: ${file}. Restore it from a backup or remove it and add accounts again.`, {
      code: "ACCOUNT_STORE_INVALID",
    });
  }
  for (const record of raw.accounts) {
    if (!isPlainObject(record) || typeof record.id !== "string" || record.id === "") {
      throw new AccountError(`Account store contains an invalid account record: ${file}.`, {
        code: "ACCOUNT_STORE_INVALID",
      });
    }
  }
  return {
    version: typeof raw.version === "number" ? raw.version : ACCOUNT_STORE_VERSION,
    active: typeof raw.active === "string" && raw.active !== "" ? raw.active : null,
    accounts: raw.accounts,
  };
}

function publicAccount(record, { active = false } = {}) {
  const nickname = record.nickname || tokenNickname(record.accessToken) || "";
  const label = record.label || "";
  const site = regionLabelFor(record.region);
  const displayName = label || nickname || `${site}账号 ${maskIdentifier(record.id, 6)}`;
  return {
    id: record.id,
    uid: record.uid || record.id,
    label,
    nickname,
    display_name: displayName,
    region: record.region || "cn",
    site: site,
    domain: record.domain || "",
    account_type: record.accountType || "",
    active,
    needs_login: record.needsLogin === true,
    has_refresh_token: typeof record.refreshToken === "string" && record.refreshToken.length > 0,
    access_expires_at: record.accessExpiresAt ? formatWhen(record.accessExpiresAt) : null,
    refresh_expires_at: record.refreshExpiresAt ? formatWhen(record.refreshExpiresAt) : null,
    token_updated_at: record.tokenUpdatedAt ? formatWhen(record.tokenUpdatedAt) : null,
    created_at: record.createdAt ? formatWhen(record.createdAt) : null,
    updated_at: record.updatedAt ? formatWhen(record.updatedAt) : null,
    last_refresh_at: record.lastRefreshAt ? formatWhen(record.lastRefreshAt) : null,
    last_error: record.lastError || null,
  };
}

function deriveId(token, account) {
  const uid = readString(account, "uid");
  if (uid) return uid;
  const subject = tokenSubject(token);
  if (subject) return subject;
  return `tok_${createHash("sha256").update(token).digest("hex").slice(0, 20)}`;
}

function sameName(record, ref) {
  const value = String(ref ?? "").trim().toLowerCase();
  if (!value) return false;
  return (
    String(record.id).toLowerCase() === value ||
    String(record.label ?? "").trim().toLowerCase() === value ||
    String(record.nickname ?? "").trim().toLowerCase() === value
  );
}

export class AccountManager {
  constructor({
    home,
    env = process.env,
    logger = null,
    fetchImpl = fetch,
    now = () => Date.now(),
    redactor = createRedactor(),
    tokenMaxAgeMs = ACCOUNT_TOKEN_MAX_AGE_MS,
  } = {}) {
    this.home = home;
    this.env = env;
    this.logger = logger;
    this.fetchImpl = fetchImpl;
    this.now = now;
    this.redactor = redactor;
    this.tokenMaxAgeMs = tokenMaxAgeMs;
    this.regions = buildRegions(env);
    this.file = filesFor(home).accounts;
  }

  #registerSecrets(record) {
    if (record?.accessToken) this.redactor.add(record.accessToken);
    if (record?.refreshToken) this.redactor.add(record.refreshToken);
  }

  async #readStoreUnlocked() {
    try {
      const raw = await readJsonFile(this.file);
      const store = validateStore(raw, this.file);
      for (const record of store.accounts) this.#registerSecrets(record);
      return store;
    } catch (error) {
      if (error?.code === "ENOENT") return emptyStore();
      if (error instanceof AccountError) throw error;
      throw new AccountError(`Could not read the account store at ${this.file}: ${error.message}`, {
        code: "ACCOUNT_STORE_INVALID",
      });
    }
  }

  async #saveUnlocked(store) {
    await ensureDir(this.home, 0o700);
    await writeJsonAtomic(this.file, { ...store, version: ACCOUNT_STORE_VERSION }, 0o600);
  }

  #activeId(store) {
    if (store.active && store.accounts.some((record) => record.id === store.active)) return store.active;
    return store.accounts[0]?.id ?? null;
  }

  #select(store, ref) {
    if (ref !== undefined && ref !== null && String(ref).trim() !== "") {
      const value = String(ref).trim();
      const exact = store.accounts.find((record) => record.id === value);
      if (exact) return exact;
      const byName = store.accounts.filter((record) => sameName(record, value));
      if (byName.length === 1) return byName[0];
      if (byName.length > 1) {
        throw new AccountError(
          `"${value}" matches more than one account. Use the account id from workbuddy_accounts_list.`,
          { code: "ACCOUNT_AMBIGUOUS" },
        );
      }
      throw new AccountError(`Account not found: ${value}. Use workbuddy_accounts_list to see ids.`, {
        code: "ACCOUNT_NOT_FOUND",
      });
    }
    const active = this.#activeId(store);
    if (!active) {
      throw new AccountError(
        "No WorkBuddy account is stored. Open a browser login with workbuddy_login_start first.",
        { code: "ACCOUNT_REQUIRED" },
      );
    }
    const record = store.accounts.find((item) => item.id === active);
    if (!record) {
      throw new AccountError("The active WorkBuddy account is missing. Choose another account.", {
        code: "ACCOUNT_NOT_FOUND",
      });
    }
    return record;
  }

  async listPublic() {
    const store = await this.#readStoreUnlocked();
    const active = this.#activeId(store);
    return store.accounts.map((record) => publicAccount(record, { active: record.id === active }));
  }

  async getPublic(ref) {
    const store = await this.#readStoreUnlocked();
    return publicAccount(this.#select(store, ref), {
      active: this.#select(store, ref).id === this.#activeId(store),
    });
  }

  async activeId() {
    const store = await this.#readStoreUnlocked();
    return this.#activeId(store);
  }

  async activePublic() {
    const store = await this.#readStoreUnlocked();
    const active = this.#activeId(store);
    if (!active) return null;
    return publicAccount(this.#select(store, active), { active: true });
  }

  async count() {
    return (await this.#readStoreUnlocked()).accounts.length;
  }

  async setActive(ref) {
    return withFileLock({ home: this.home, name: ACCOUNT_REFRESH_LOCK }, async () => {
      const store = await this.#readStoreUnlocked();
      const record = this.#select(store, ref);
      store.active = record.id;
      await this.#saveUnlocked(store);
      return publicAccount(record, { active: true });
    });
  }

  async remove(ref) {
    return withFileLock({ home: this.home, name: ACCOUNT_REFRESH_LOCK }, async () => {
      const store = await this.#readStoreUnlocked();
      const record = this.#select(store, ref);
      store.accounts = store.accounts.filter((item) => item.id !== record.id);
      if (store.active === record.id) store.active = store.accounts[0]?.id ?? null;
      await this.#saveUnlocked(store);
      return {
        removed: publicAccount(record, { active: false }),
        active: store.active,
      };
    });
  }

  #applyToken(record, token, region, now) {
    const expiresAt =
      typeof token.expiresIn === "number" && token.expiresIn > 0
        ? now + token.expiresIn * 1000
        : tokenExpiryMs(token.accessToken) ?? 0;
    const refreshExpiresAt =
      typeof token.refreshExpiresIn === "number" && token.refreshExpiresIn > 0
        ? now + token.refreshExpiresIn * 1000
        : 0;
    record.accessToken = token.accessToken;
    if (typeof token.refreshToken === "string" && token.refreshToken.length > 0) {
      record.refreshToken = token.refreshToken;
    }
    record.accessExpiresAt = expiresAt;
    record.refreshExpiresAt = refreshExpiresAt;
    record.tokenUpdatedAt = now;
    record.needsLogin = false;
    record.lastError = null;
    record.domain = token.domain || record.domain || region.apiDomain;
    record.updatedAt = now;
    this.#registerSecrets(record);
  }

  /**
   * Store the result of a browser login (or an explicit token import). Keyed by
   * WorkBuddy uid so signing in again updates the same pool entry.
   */
  async upsertLogin({ token, account = {}, regionId, label, activate = true } = {}) {
    if (!token || typeof token.accessToken !== "string" || token.accessToken.length === 0) {
      throw new AccountError("Login response did not contain an access token.", {
        code: "LOGIN_NO_TOKEN",
      });
    }
    const region = this.regions[regionId];
    if (!region) {
      throw new AccountError(`Unknown WorkBuddy region: ${regionId}`, {
        code: "INVALID_REGION",
      });
    }
    return withFileLock({ home: this.home, name: ACCOUNT_REFRESH_LOCK }, async () => {
      const store = await this.#readStoreUnlocked();
      const now = this.now();
      const id = deriveId(token.accessToken, account);
      let record = store.accounts.find((item) => item.id === id);
      const created = !record;
      if (!record) {
        record = {
          id,
          uid: id,
          label: "",
          nickname: "",
          region: region.id,
          domain: token.domain || region.apiDomain,
          accountType: "",
          enterpriseId: "",
          createdAt: now,
          updatedAt: now,
        };
        store.accounts.push(record);
      }
      const providedLabel = normalizeLabel(label);
      if (providedLabel) record.label = providedLabel;
      const nickname = readString(account, "nickname");
      if (nickname) record.nickname = nickname;
      else if (!record.nickname) record.nickname = tokenNickname(token.accessToken);
      record.region = region.id;
      record.accountType = readString(account, "accountType") || readString(account, "type") || record.accountType || "";
      record.enterpriseId = readString(account, "enterpriseId") || record.enterpriseId || "";
      this.#applyToken(record, token, region, now);
      if (activate || !store.active) store.active = id;
      await this.#saveUnlocked(store);
      return {
        created,
        account: publicAccount(record, { active: store.active === record.id }),
        active: store.active,
      };
    });
  }

  /**
   * Rotate the access token if it is older than the conservative safe window.
   * Returns a token ready to put in Authorization. Refresh happens under the
   * cross-process account lock because WorkBuddy rotates the refresh token.
   */
  async freshAccess(ref, { force = false } = {}) {
    return withFileLock({ home: this.home, name: ACCOUNT_REFRESH_LOCK }, async () => {
      const store = await this.#readStoreUnlocked();
      const record = this.#select(store, ref);
      const now = this.now();
      const age = record.tokenUpdatedAt ? now - record.tokenUpdatedAt : Number.POSITIVE_INFINITY;
      const expiresSoon = record.accessExpiresAt > 0 && record.accessExpiresAt <= now + 60_000;
      if (record.needsLogin) {
        throw new AccountError(
          `Account "${publicAccount(record).display_name}" needs a new browser login.`,
          { code: "ACCOUNT_LOGIN_REQUIRED" },
        );
      }
      const needsRefresh = force || !record.accessToken || age >= this.tokenMaxAgeMs || expiresSoon;
      if (!needsRefresh) {
        return {
          accessToken: record.accessToken,
          account: publicAccount(record, { active: record.id === this.#activeId(store) }),
          region: this.regions[record.region] ?? this.regions.cn,
          domain: record.domain || this.regions[record.region]?.apiDomain || "",
        };
      }
      if (!record.refreshToken) {
        if (record.accessToken && record.accessExpiresAt > now + 60_000) {
          return {
            accessToken: record.accessToken,
            account: publicAccount(record, { active: record.id === this.#activeId(store) }),
            region: this.regions[record.region] ?? this.regions.cn,
            domain: record.domain || this.regions[record.region]?.apiDomain || "",
          };
        }
        record.needsLogin = true;
        record.lastError = "没有可用的 refresh token，需要重新登录。";
        record.updatedAt = now;
        await this.#saveUnlocked(store);
        throw new AccountError(
          `Account "${publicAccount(record).display_name}" needs a new browser login: no refresh token is stored.`,
          { code: "ACCOUNT_LOGIN_REQUIRED" },
        );
      }
      const region = this.regions[record.region] ?? this.regions.cn;
      if (record.refreshExpiresAt > 0 && record.refreshExpiresAt <= now) {
        record.needsLogin = true;
        record.lastError = "refresh token 已过期，需要重新登录。";
        record.updatedAt = now;
        await this.#saveUnlocked(store);
        throw new AccountError(
          `Account "${publicAccount(record).display_name}" refresh token has expired; sign in again.`,
          { code: "ACCOUNT_LOGIN_REQUIRED" },
        );
      }
      const result = await this.#performRefresh(record, region, now);
      if (result.authFailure) {
        record.needsLogin = true;
        record.lastError = result.message;
        record.updatedAt = now;
        await this.#saveUnlocked(store);
        throw new AccountError(
          `Account "${publicAccount(record).display_name}" needs a new browser login: ${result.message}`,
          { code: "ACCOUNT_LOGIN_REQUIRED" },
        );
      }
      if (!result.ok) {
        record.lastError = result.message;
        record.updatedAt = now;
        await this.#saveUnlocked(store);
        throw new UpstreamError(`Token refresh failed for ${publicAccount(record).display_name}: ${result.message}`, {
          code: result.code ?? "TOKEN_REFRESH_FAILED",
          retryable: true,
        });
      }
      this.#applyToken(record, result.token, region, now);
      record.lastRefreshAt = now;
      await this.#saveUnlocked(store);
      return {
        accessToken: record.accessToken,
        account: publicAccount(record, { active: record.id === this.#activeId(store) }),
        region,
        domain: record.domain || region.apiDomain,
      };
    });
  }

  async #performRefresh(record, region, now) {
    const headers = {
      ...(record.accessToken ? { Authorization: `Bearer ${record.accessToken}` } : {}),
      "X-Refresh-Token": record.refreshToken,
      "X-Auth-Refresh-Source": "ide-main",
      "X-Domain": record.domain || region.apiDomain,
      "User-Agent": region.userAgent,
      Accept: "application/json",
    };
    let response;
    try {
      response = await requestJson({
        fetchImpl: this.fetchImpl,
        method: "POST",
        url: `${region.endpoint}/v2/plugin/auth/token/refresh`,
        headers,
        timeoutMs: REFRESH_TIMEOUT_MS,
      });
    } catch (error) {
      return { ok: false, code: "TOKEN_REFRESH_NETWORK", message: error.message };
    }
    const businessCode = responseCode(response.json);
    const message = responseMessage(response.json) || `HTTP ${response.status}`;
    const data = responseData(response.json);
    const accessToken = readString(data, "accessToken");
    if (response.status === 401 || response.status === 403) {
      return { authFailure: true, message };
    }
    if (response.status !== 200 || !accessToken) {
      const lower = message.toLowerCase();
      const looksExpired = /expired|invalid|过期|失效|revoke|unauthorized/.test(lower);
      if (looksExpired && (businessCode === 401 || businessCode === 403 || response.status === 400)) {
        return { authFailure: true, message };
      }
      return {
        ok: false,
        message,
        code: businessCode !== undefined ? `TOKEN_REFRESH_${businessCode}` : "TOKEN_REFRESH_FAILED",
      };
    }
    return {
      ok: true,
      token: {
        accessToken,
        refreshToken: readString(data, "refreshToken"),
        expiresIn: typeof data.expiresIn === "number" ? data.expiresIn : 0,
        refreshExpiresIn: typeof data.refreshExpiresIn === "number" ? data.refreshExpiresIn : 0,
        domain: readString(data, "domain"),
      },
    };
  }

  async markAuthFailure(ref, message = "Account authentication failed.") {
    return withFileLock({ home: this.home, name: ACCOUNT_REFRESH_LOCK }, async () => {
      const store = await this.#readStoreUnlocked();
      const record = this.#select(store, ref);
      record.needsLogin = true;
      record.lastError = String(message);
      record.updatedAt = this.now();
      await this.#saveUnlocked(store);
      return publicAccount(record, { active: record.id === this.#activeId(store) });
    });
  }

  async clearAuthFailure(ref) {
    return withFileLock({ home: this.home, name: ACCOUNT_REFRESH_LOCK }, async () => {
      const store = await this.#readStoreUnlocked();
      const record = this.#select(store, ref);
      record.needsLogin = false;
      record.lastError = null;
      record.updatedAt = this.now();
      await this.#saveUnlocked(store);
      return publicAccount(record, { active: record.id === this.#activeId(store) });
    });
  }

  async resolve(ref) {
    const store = await this.#readStoreUnlocked();
    return publicAccount(this.#select(store, ref), {
      active: this.#select(store, ref).id === this.#activeId(store),
    });
  }

  /** Full records are only for internal callers (never returned over MCP). */
  async internalList() {
    return (await this.#readStoreUnlocked()).accounts.map((record) => ({ ...record }));
  }
}

export { publicAccount };
