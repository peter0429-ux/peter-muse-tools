import { randomBytes } from "node:crypto";

export function randomId(prefix, bytes = 10) {
  return `${prefix}_${randomBytes(bytes).toString("hex")}`;
}

export function randomToken(bytes = 32) {
  return `mab_${randomBytes(bytes).toString("base64url")}`;
}

export function isTaskId(value) {
  return typeof value === "string" && /^task_[a-f0-9]{16,64}$/.test(value);
}
