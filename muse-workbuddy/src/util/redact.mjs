const JWT_PATTERN = /eyJ[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}/g;
const BEARER_PATTERN = /\bBearer\s+[A-Za-z0-9._~+/=-]{8,}/gi;

export function createRedactor({ initial = [], extraPatterns = [] } = {}) {
  const secrets = new Set();
  const literalPatterns = [];
  for (const pattern of extraPatterns) {
    if (pattern instanceof RegExp) literalPatterns.push(pattern);
  }
  const add = (value) => {
    if (typeof value !== "string") return;
    const trimmed = value.trim();
    if (trimmed.length >= 8) secrets.add(trimmed);
  };
  for (const value of initial) add(value);

  const escape = (value) => value.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  let sortedLiteralPattern;
  let compiledFor = 0;
  const rebuild = () => {
    if (secrets.size === compiledFor) return;
    compiledFor = secrets.size;
    if (secrets.size === 0) {
      sortedLiteralPattern = null;
      return;
    }
    const values = [...secrets].sort((a, b) => b.length - a.length).map(escape);
    sortedLiteralPattern = new RegExp(values.join("|"), "g");
  };

  const redact = (value) => {
    if (typeof value !== "string" || value.length === 0) return value;
    rebuild();
    let text = value;
    if (sortedLiteralPattern) text = text.replace(sortedLiteralPattern, "[REDACTED]");
    text = text.replace(JWT_PATTERN, "[REDACTED_JWT]");
    text = text.replace(BEARER_PATTERN, "Bearer [REDACTED]");
    for (const pattern of literalPatterns) text = text.replace(pattern, "[REDACTED]");
    return text;
  };

  return { add, redact, get size() { return secrets.size; } };
}
