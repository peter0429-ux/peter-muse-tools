import { errorInfo } from "./workbuddy/errors.mjs";

export async function settle(promise) {
  try {
    return { ok: true, value: await promise };
  } catch (error) {
    return { ok: false, error };
  }
}

export function compactCredits(result) {
  if (!result || result.ok !== true) return result;
  return {
    ok: true,
    total: result.total,
    daily: result.daily,
    granted: result.granted,
    used: result.used,
    packages: Array.isArray(result.packages)
      ? result.packages.slice(0, 12).map((entry) => ({
          name: entry.name,
          remaining: entry.remaining,
          size: entry.size,
          expires_at: entry.expires_at,
          grant_source: entry.grant_source,
        }))
      : [],
    checked_at: result.checked_at,
  };
}

export function compactCheckinStatus(result) {
  if (!result) return result;
  if (result.supported === false) {
    return { supported: false, reason: result.reason };
  }
  return {
    supported: true,
    active: result.active,
    today_checked_in: result.today_checked_in,
    streak_days: result.streak_days,
    daily_credit: result.daily_credit,
    today_credit: result.today_credit,
    week_checkin_days: result.week_checkin_days,
    week_progress: result.week_progress,
    activity_name: result.activity_name,
    checked_at: result.checked_at,
  };
}

export function compactCheckinResult(result) {
  if (!result) return result;
  const out = {
    account_id: result.account_id,
    name: result.name,
    region: result.region,
    site: result.site,
    status: result.status,
    confirmed: Boolean(result.confirmed),
    confirmed_by: result.confirmed_by ?? [],
    message: result.message ?? null,
    error: result.error ?? null,
    credit: result.credit,
    streak_days: result.streak_days,
    risk: result.risk === true ? true : undefined,
    inactive: result.inactive === true ? true : undefined,
    checkin_status: compactCheckinStatus(result.checkin_status),
  };
  if (result.credits) {
    out.credits = {
      total: result.credits.total,
      daily: result.credits.daily,
    };
  }
  if (result.credits_error) out.credits_error = result.credits_error;
  return out;
}

export async function buildLiveStatus(app, account, ledgerEntry) {
  const out = {
    account,
    checkin_ledger: ledgerEntry ?? null,
  };
  if (account.needs_login) {
    out.login = {
      ok: false,
      needs_login: true,
      error: account.last_error || "账号需要重新登录。",
    };
    return out;
  }
  const creditsResult = await settle(app.client.credits(account.id));
  if (creditsResult.ok) {
    out.login = { ok: true };
    out.credits = compactCredits(creditsResult.value);
  } else {
    out.credits = { ok: false, error: errorInfo(creditsResult.error) };
  }
  const checkinResult = await settle(app.client.checkinStatus(account.id));
  if (checkinResult.ok) {
    out.checkin = compactCheckinStatus(checkinResult.value);
  } else {
    out.checkin = { ok: false, error: errorInfo(checkinResult.error) };
  }
  if (!out.login) {
    if (checkinResult.ok && checkinResult.value?.supported === true) {
      out.login = {
        ok: true,
        note: creditsResult.error ? "积分接口暂时失败，但签到状态接口已证明登录有效。" : undefined,
      };
    } else {
      const loginError = creditsResult.error ?? checkinResult.error;
      out.login = {
        ok: false,
        error: loginError ? errorInfo(loginError) : { message: "状态查询失败。", code: "STATUS_UNKNOWN" },
      };
    }
  }
  return out;
}

export async function automationInfo(app, { readOnly = false } = {}) {
  let nextRunAt = null;
  if (app.config.checkin.auto && !readOnly && app.scheduler) {
    try {
      const next = await app.scheduler.nextRunAt();
      nextRunAt = next ? new Date(next.at).toISOString() : null;
    } catch {
      nextRunAt = null;
    }
  }
  return {
    enabled: app.config.checkin.auto && !readOnly,
    configured_auto: app.config.checkin.auto,
    time: app.config.checkin.time,
    retry_time: app.config.checkin.retryTime,
    timezone: "Asia/Shanghai",
    next_run_at: nextRunAt,
    read_only: readOnly,
  };
}
