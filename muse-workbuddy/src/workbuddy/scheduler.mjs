import { beijingClockMs, beijingDayKey, nextBeijingRun } from "./http.mjs";

/**
 * Daily check-in automation. The HTTP service is expected to stay alive; the
 * timer wakes at the configured Beijing times and only acts on accounts that
 * have not confirmed a check-in for the day.
 */
export class CheckinScheduler {
  constructor({
    checkin,
    config,
    logger = null,
    now = () => Date.now(),
    setTimer = (fn, ms) => {
      const timer = setTimeout(fn, ms);
      timer.unref?.();
      return timer;
    },
    clearTimer = (timer) => clearTimeout(timer),
    maxAttemptsPerDay = 2,
  } = {}) {
    this.checkin = checkin;
    this.config = config;
    this.logger = logger;
    this.now = now;
    this.setTimer = setTimer;
    this.clearTimer = clearTimer;
    this.maxAttemptsPerDay = maxAttemptsPerDay;
    this.timer = null;
    this.stopped = false;
    this.starting = false;
    this.running = false;
  }

  get enabled() {
    return this.config?.auto === true;
  }

  start() {
    if (!this.enabled || this.stopped || this.timer || this.starting) return Promise.resolve();
    this.starting = true;
    const task = this.#startup()
      .catch((error) => {
        if (this.logger) this.logger.error("check-in scheduler startup failed", { error: error.message });
      })
      .finally(() => {
        this.starting = false;
      });
    return task;
  }

  stop() {
    this.stopped = true;
    if (this.timer) {
      this.clearTimer(this.timer);
      this.timer = null;
    }
  }

  #events() {
    const events = [this.config.time];
    if (this.config.retryTime) events.push(this.config.retryTime);
    return [...new Set(events)];
  }

  async #attemptsToday(day) {
    const ledger = await this.checkin.getDay(day);
    return Array.isArray(ledger.runs) ? ledger.runs.length : 0;
  }

  #maxAttempts() {
    return this.config.retryTime ? this.maxAttemptsPerDay : 1;
  }

  async #run(reason) {
    if (this.running) return;
    this.running = true;
    try {
      const summary = await this.checkin.run({
        all: true,
        reason,
        includeCredits: false,
        skipConfirmed: true,
      });
      if (this.logger) {
        this.logger.info("daily WorkBuddy check-in finished", {
          reason,
          day: summary.day,
          counts: summary.counts,
        });
      }
    } finally {
      this.running = false;
    }
  }

  async #startup() {
    const now = this.now();
    if (this.stopped || !this.enabled) return;
    try {
      const day = beijingDayKey(new Date(now));
      const attempts = await this.#attemptsToday(day);
      const primaryAt = beijingClockMs(day, this.config.time);
      const retryAt = this.config.retryTime ? beijingClockMs(day, this.config.retryTime) : null;
      // A restart before the retry window with one attempt already made waits
      // for the scheduled retry instead of hammering the API on every restart.
      const lateEnough =
        attempts === 0 ||
        retryAt === null ||
        now >= retryAt;
      if (now >= primaryAt && attempts < this.#maxAttempts() && lateEnough) {
        const pending = await this.checkin.hasPending(day);
        if (pending.length > 0) {
          await this.#run("startup");
        }
      }
    } catch (error) {
      if (this.logger) this.logger.error("startup check-in failed", { error: error.message });
    } finally {
      this.#scheduleNext();
    }
  }

  #scheduleNext() {
    if (this.stopped || !this.enabled) return;
    const now = this.now();
    let next = null;
    for (const event of this.#events()) {
      const candidate = nextBeijingRun(now, event);
      if (next === null || candidate.at < next.at) next = candidate;
    }
    if (next === null) return;
    const delay = Math.max(1000, next.at - now);
    this.timer = this.setTimer(() => {
      this.timer = null;
      void this.#fire().catch((error) => {
        if (this.logger) this.logger.error("scheduled check-in failed", { error: error.message });
      });
    }, delay);
    if (this.logger) {
      this.logger.info("next automatic WorkBuddy check-in scheduled", {
        at: new Date(next.at).toISOString(),
        day: next.day,
      });
    }
  }

  async #fire() {
    if (this.stopped) return;
    try {
      const now = this.now();
      const day = beijingDayKey(new Date(now));
      const attempts = await this.#attemptsToday(day);
      if (attempts < this.#maxAttempts()) {
        const pending = await this.checkin.hasPending(day);
        if (pending.length > 0) await this.#run("scheduled");
      }
    } finally {
      this.#scheduleNext();
    }
  }

  async nextRunAt() {
    const now = this.now();
    if (!this.enabled || this.#events().length === 0) return null;
    let next = null;
    for (const event of this.#events()) {
      const candidate = nextBeijingRun(now, event);
      if (next === null || candidate.at < next.at) next = candidate;
    }
    return next;
  }

  /** One scheduler pass, exposed for diagnostics and tests. */
  async tick() {
    await this.#fire();
  }
}
