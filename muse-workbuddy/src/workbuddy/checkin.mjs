import { filesFor } from "../config.mjs";
import { ensureDir, readJsonFile, writeJsonAtomic } from "../util/fs.mjs";
import { withFileLock } from "../util/lock.mjs";
import { beijingDayKey } from "./http.mjs";
import { AccountError, UpstreamError, errorInfo } from "./errors.mjs";

const LEDGER_VERSION = 1;
const LEDGER_RETENTION_DAYS = 90;
const CHECKIN_RUN_LOCK = "checkin-run";

function emptyLedger() {
  return { version: LEDGER_VERSION, days: {} };
}

function normalizeLedger(raw, file) {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) {
    throw new UpstreamError(`Check-in ledger is invalid: ${file}`, { code: "CHECKIN_LEDGER_INVALID" });
  }
  const days = raw.days && typeof raw.days === "object" && !Array.isArray(raw.days) ? raw.days : {};
  return { version: LEDGER_VERSION, days: { ...days } };
}

function errorSummary(error) {
  if (error instanceof AccountError) {
    return { message: error.message, code: error.code, login_required: error.code === "ACCOUNT_LOGIN_REQUIRED" };
  }
  if (error instanceof UpstreamError) {
    return {
      message: error.message,
      code: error.code,
      retryable: error.retryable === true,
      status: error.status,
      business_code: error.businessCode,
    };
  }
  return { message: error instanceof Error ? error.message : String(error), code: "CHECKIN_FAILED" };
}

function isSuccessEntry(entry) {
  return Boolean(entry && entry.confirmed && (entry.status === "checked" || entry.status === "already"));
}

class Semaphore {
  constructor(limit) {
    this.limit = Math.max(1, Number(limit) || 1);
    this.active = 0;
    this.waiters = [];
  }

  async run(fn) {
    if (this.active >= this.limit) {
      await new Promise((resolve) => this.waiters.push(resolve));
    }
    this.active += 1;
    try {
      return await fn();
    } finally {
      this.active -= 1;
      const next = this.waiters.shift();
      if (next) next();
    }
  }
}

export class CheckinManager {
  constructor({
    home,
    accounts,
    client,
    config,
    ledgerFile = filesFor(home).checkinLedger,
    now = () => Date.now(),
    logger = null,
  }) {
    this.home = home;
    this.accounts = accounts;
    this.client = client;
    this.config = config.checkin;
    this.ledgerFile = ledgerFile;
    this.now = now;
    this.logger = logger;
    this.regions = accounts.regions;
  }

  #day(now = this.now()) {
    return beijingDayKey(new Date(now));
  }

  async readLedger() {
    try {
      return normalizeLedger(await readJsonFile(this.ledgerFile), this.ledgerFile);
    } catch (error) {
      if (error?.code === "ENOENT") return emptyLedger();
      if (error instanceof UpstreamError) throw error;
      if (error instanceof SyntaxError) {
        throw new UpstreamError(`Check-in ledger is not valid JSON: ${this.ledgerFile}`, {
          code: "CHECKIN_LEDGER_INVALID",
        });
      }
      throw new UpstreamError(`Could not read check-in ledger: ${error.message}`, {
        code: "CHECKIN_LEDGER_INVALID",
      });
    }
  }

  async #writeLedger(ledger) {
    await ensureDir(this.home, 0o700);
    const days = Object.keys(ledger.days).sort();
    while (days.length > LEDGER_RETENTION_DAYS) {
      const oldest = days.shift();
      delete ledger.days[oldest];
    }
    await writeJsonAtomic(this.ledgerFile, ledger, 0o600);
  }

  async #updateLedger(day, accountId, entry) {
    const ledger = await this.readLedger();
    if (!ledger.days[day]) ledger.days[day] = { accounts: {}, runs: [] };
    if (!ledger.days[day].accounts) ledger.days[day].accounts = {};
    const previous = ledger.days[day].accounts[accountId] ?? {};
    ledger.days[day].accounts[accountId] = {
      ...previous,
      ...entry,
      attempts: (Number(previous.attempts) || 0) + 1,
      last_attempt_at: new Date(this.now()).toISOString(),
    };
    await this.#writeLedger(ledger);
  }

  async #addRun(day, summary) {
    const ledger = await this.readLedger();
    if (!ledger.days[day]) ledger.days[day] = { accounts: {}, runs: [] };
    if (!Array.isArray(ledger.days[day].runs)) ledger.days[day].runs = [];
    ledger.days[day].runs.push(summary);
    if (ledger.days[day].runs.length > 20) {
      ledger.days[day].runs = ledger.days[day].runs.slice(-20);
    }
    await this.#writeLedger(ledger);
  }

  async getDay(day = this.#day()) {
    const ledger = await this.readLedger();
    return ledger.days[day] ?? { accounts: {}, runs: [] };
  }

  async lastDays(limit = 7) {
    const ledger = await this.readLedger();
    return Object.entries(ledger.days)
      .sort(([a], [b]) => b.localeCompare(a))
      .slice(0, limit)
      .map(([day, value]) => ({ day, ...value }));
  }

  async #safeStatus(ref) {
    try {
      return { ok: true, status: await this.client.checkinStatus(ref) };
    } catch (error) {
      return { ok: false, error };
    }
  }

  async #safeCredits(ref) {
    try {
      return { ok: true, credits: await this.client.credits(ref) };
    } catch (error) {
      return { ok: false, error };
    }
  }

  async #runOne(account, { includeCredits }) {
    const region = this.regions[account.region] ?? this.regions.cn;
    const base = {
      account_id: account.id,
      name: account.display_name,
      region: account.region,
      site: account.site,
    };
    if (region.hasCheckin !== true) {
      return {
        ...base,
        status: "unsupported",
        confirmed: false,
        message: "该部署没有每日签到接口（仅国内版支持）。",
      };
    }
    if (account.needs_login) {
      return {
        ...base,
        status: "failed",
        confirmed: false,
        error: {
          message: `账号需要重新登录：${account.last_error || account.display_name}`,
          code: "ACCOUNT_LOGIN_REQUIRED",
          login_required: true,
        },
      };
    }

    let initial = null;
    let claim = null;
    let claimError = null;
    let final = null;
    let credits = null;
    let creditsError = null;

    const before = await this.#safeStatus(account.id);
    if (before.ok) initial = before.status;
    else if (before.error instanceof AccountError) {
      return {
        ...base,
        status: "failed",
        confirmed: false,
        error: errorSummary(before.error),
      };
    }

    const alreadyFromStatus = initial?.supported === true && initial.today_checked_in === true;
    if (!alreadyFromStatus) {
      try {
        claim = await this.client.claimCheckin(account.id);
      } catch (error) {
        claimError = error;
      }
    }

    const credentialFailure =
      claimError instanceof AccountError && claimError.code === "ACCOUNT_LOGIN_REQUIRED";
    if (!credentialFailure) {
      const after = await this.#safeStatus(account.id);
      if (after.ok) final = after.status;
    }
    if (includeCredits && !credentialFailure) {
      const creditResult = await this.#safeCredits(account.id);
      if (creditResult.ok) credits = creditResult.credits;
      else creditsError = errorSummary(creditResult.error);
    }

    const finalChecked = final?.supported === true && final.today_checked_in === true;
    const claimSuccess =
      claim?.supported === true && claim?.ok === true && (claim.claimed === true || claim.already === true);
    const claimAlready = claim?.already === true;
    const confirmed = alreadyFromStatus || claimSuccess || finalChecked;
    const confirmedBy = [];
    if (alreadyFromStatus) confirmedBy.push("status-before");
    if (claimSuccess) confirmedBy.push("checkin-response");
    if (finalChecked) confirmedBy.push("status-after");

    let result;
    if (alreadyFromStatus || (claimAlready && confirmed)) {
      result = {
        ...base,
        status: "already",
        confirmed,
        confirmed_by: confirmedBy,
        claim: claim ?? null,
        checkin_status: final ?? initial,
        credits: credits ?? null,
        message: claim?.message || "今天已签到。",
      };
    } else if (claimSuccess) {
      result = {
        ...base,
        status: "checked",
        confirmed,
        confirmed_by: confirmedBy,
        credit: claim.credit ?? 0,
        streak_days: claim.streak_days ?? final?.streak_days ?? initial?.streak_days ?? 0,
        claim,
        checkin_status: final ?? initial,
        credits: credits ?? null,
        message: claim.message || "签到成功。",
      };
    } else if (finalChecked) {
      result = {
        ...base,
        status: "already",
        confirmed: true,
        confirmed_by: confirmedBy,
        claim: claim ?? null,
        checkin_status: final ?? initial,
        credits: credits ?? null,
        message: "状态查询确认今天已签到。",
        ...(claimError ? { note: errorSummary(claimError).message } : {}),
      };
    } else if (claim?.ok === false && claim?.risk === true) {
      result = {
        ...base,
        status: "failed",
        confirmed: finalChecked,
        confirmed_by: confirmedBy,
        risk: true,
        claim,
        checkin_status: final ?? initial,
        error: {
          message: claim.message || "WorkBuddy 返回了账号风控信号，请停止自动重试。",
          code: "CHECKIN_RISK_SIGNAL",
        },
      };
    } else if (claim?.ok === false && claim?.inactive === true) {
      result = {
        ...base,
        status: "failed",
        confirmed: finalChecked,
        confirmed_by: confirmedBy,
        inactive: true,
        claim,
        checkin_status: final ?? initial,
        error: {
          message: claim.message || "当前没有可领取的签到活动。",
          code: "CHECKIN_INACTIVE",
        },
      };
    } else if (claimError) {
      result = {
        ...base,
        status: "failed",
        confirmed,
        confirmed_by: confirmedBy,
        checkin_status: final ?? initial,
        credits: credits ?? null,
        error: errorSummary(claimError),
      };
    } else {
      result = {
        ...base,
        status: finalChecked ? "checked" : "failed",
        confirmed,
        confirmed_by: confirmedBy,
        claim,
        checkin_status: final ?? initial,
        credits: credits ?? null,
        error: confirmed
          ? undefined
          : {
              message: "签到接口没有确认今天已领取。",
              code: "CHECKIN_UNCONFIRMED",
            },
      };
    }
    if (!result.confirmed && creditsError) result.credits_error = creditsError;
    if (result.confirmed && creditsError && !result.credits_error) result.credits_error = creditsError;
    if (initial?.supported === false) result.supported = false;
    return result;
  }

  async #selectAccounts(refs) {
    const all = await this.accounts.listPublic();
    if (!refs || refs.length === 0) return all;
    const wanted = [];
    const seen = new Set();
    for (const ref of refs) {
      const account = await this.accounts.resolve(ref);
      if (seen.has(account.id)) continue;
      seen.add(account.id);
      wanted.push(account);
    }
    return wanted;
  }

  async run({
    refs = null,
    all = false,
    reason = "manual",
    includeCredits = true,
    skipConfirmed = false,
  } = {}) {
    const selected = all || (!refs || refs.length === 0)
      ? await this.accounts.listPublic()
      : await this.#selectAccounts(refs);
    const targets = selected.map((account) => account);
    if (selected.length === 0) {
      return {
        day: this.#day(),
        reason,
        started_at: new Date(this.now()).toISOString(),
        finished_at: new Date(this.now()).toISOString(),
        counts: { checked: 0, already: 0, failed: 0, unsupported: 0, skipped: 0 },
        results: [],
        message: "没有 WorkBuddy 账号。先调用 workbuddy_login_start 添加账号。",
      };
    }

    return withFileLock(
      { home: this.home, name: CHECKIN_RUN_LOCK, timeoutMs: 5 * 60_000, staleMs: 20 * 60_000 },
      async () => {
        const day = this.#day();
        const ledger = await this.readLedger();
        const today = ledger.days[day]?.accounts ?? {};
        const queue = [];
        const results = [];
        for (const account of targets) {
          const previous = today[account.id];
          const region = this.regions[account.region] ?? this.regions.cn;
          if (skipConfirmed && region.hasCheckin && isSuccessEntry(previous)) {
            results.push({
              account_id: account.id,
              name: account.display_name,
              region: account.region,
              site: account.site,
              status: "skipped",
              confirmed: true,
              confirmed_by: previous.confirmed_by ?? [],
              message: "今天已经签过，跳过重复请求。",
              credit: previous.credit,
            });
            continue;
          }
          queue.push(account);
        }

        const semaphore = new Semaphore(this.config.concurrency);
        const startedAt = new Date(this.now()).toISOString();
        await Promise.all(
          queue.map((account) =>
            semaphore.run(async () => {
              let result;
              try {
                result = await this.#runOne(account, { includeCredits });
              } catch (error) {
                result = {
                  account_id: account.id,
                  name: account.display_name,
                  region: account.region,
                  site: account.site,
                  status: "failed",
                  confirmed: false,
                  error: errorSummary(error),
                };
              }
              results.push(result);
              const ledgerEntry = {
                status: result.status,
                confirmed: Boolean(result.confirmed),
                confirmed_by: result.confirmed_by ?? [],
                credit: result.credit ?? null,
                streak_days: result.streak_days ?? null,
                message: result.message ?? null,
                error: result.error ?? null,
                reason,
              };
              try {
                await this.#updateLedger(day, account.id, ledgerEntry);
              } catch (error) {
                if (this.logger) {
                  this.logger.error("failed to update check-in ledger", {
                    account_id: account.id,
                    error: error.message,
                  });
                }
              }
            }),
          ),
        );
        results.sort((a, b) => String(a.name).localeCompare(String(b.name)));
        const counts = { checked: 0, already: 0, failed: 0, unsupported: 0, skipped: 0 };
        for (const result of results) {
          if (result.status in counts) counts[result.status] += 1;
        }
        const summary = {
          day,
          reason,
          started_at: startedAt,
          finished_at: new Date(this.now()).toISOString(),
          counts,
          results,
        };
        try {
          await this.#addRun(day, {
            reason,
            started_at: summary.started_at,
            finished_at: summary.finished_at,
            counts,
          });
        } catch (error) {
          if (this.logger) this.logger.warn("failed to record check-in run", { error: error.message });
        }
        return summary;
      },
    );
  }

  async hasPending(day = this.#day()) {
    const all = await this.accounts.listPublic();
    const ledger = await this.readLedger();
    const today = ledger.days[day]?.accounts ?? {};
    const pending = [];
    for (const account of all) {
      const region = this.regions[account.region] ?? this.regions.cn;
      if (region.hasCheckin !== true) continue;
      if (!isSuccessEntry(today[account.id])) pending.push(account);
    }
    return pending;
  }
}
