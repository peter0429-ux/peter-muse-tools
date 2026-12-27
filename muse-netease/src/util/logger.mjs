const LEVELS = { debug: 10, info: 20, warn: 30, error: 40, silent: 100 };

export function createLogger({ level = "info", sink = process.stderr } = {}) {
  const threshold = LEVELS[level] ?? LEVELS.info;
  const write = (lvl, message, fields) => {
    if (LEVELS[lvl] < threshold) return;
    const record = { time: new Date().toISOString(), level: lvl, msg: String(message) };
    if (fields && typeof fields === "object") {
      for (const [key, value] of Object.entries(fields)) {
        if (value !== undefined) record[key] = value;
      }
    }
    try {
      sink.write(`${JSON.stringify(record)}\n`);
    } catch {
      // Logging must never take down the server.
    }
  };
  return {
    debug: (message, fields) => write("debug", message, fields),
    info: (message, fields) => write("info", message, fields),
    warn: (message, fields) => write("warn", message, fields),
    error: (message, fields) => write("error", message, fields),
  };
}
