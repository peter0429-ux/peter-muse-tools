export class WorkBuddyError extends Error {
  constructor(message, { code = "WORKBUDDY_ERROR", status, businessCode, retryable = false, details } = {}) {
    super(message);
    this.name = "WorkBuddyError";
    this.code = code;
    if (status !== undefined) this.status = status;
    if (businessCode !== undefined) this.businessCode = businessCode;
    this.retryable = Boolean(retryable);
    if (details !== undefined) this.details = details;
  }
}

export class AccountError extends WorkBuddyError {
  constructor(message, options = {}) {
    super(message, { code: "ACCOUNT_ERROR", ...options });
    this.name = "AccountError";
  }
}

export class UpstreamError extends WorkBuddyError {
  constructor(message, options = {}) {
    super(message, { code: "UPSTREAM_ERROR", ...options });
    this.name = "UpstreamError";
  }
}

export function errorInfo(error) {
  const message = error instanceof Error ? error.message : String(error);
  const info = {
    message,
    code: typeof error?.code === "string" ? error.code : "TOOL_FAILED",
  };
  if (typeof error?.status === "number") info.status = error.status;
  if (typeof error?.businessCode === "number") info.business_code = error.businessCode;
  if (error?.retryable === true) info.retryable = true;
  if (error?.details !== undefined) info.details = error.details;
  return info;
}
