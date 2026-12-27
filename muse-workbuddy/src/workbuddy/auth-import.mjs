import { decodeJwt, readString, tokenSubject, tokenNickname } from "./http.mjs";
import { detectRegionByDomain } from "./regions.mjs";
import { WorkBuddyError } from "./errors.mjs";

function isPlainObject(value) {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function firstString(values) {
  for (const value of values) {
    if (typeof value === "string" && value.trim() !== "") return value.trim();
  }
  return "";
}

function unwrapToken(value, label) {
  if (typeof value === "string") return value;
  if (value === undefined || value === null) return "";
  if (isPlainObject(value)) {
    if ("$wbEncrypted" in value || "envelope" in value) {
      throw new WorkBuddyError(
        `${label} 是 WorkBuddy 桌面端加密后的信封（$wbEncrypted），本连接器无法解密。请改用浏览器登录：muse-workbuddy login。`,
        { code: "AUTH_ENCRYPTED" },
      );
    }
    if (typeof value.token === "string") return value.token;
  }
  throw new WorkBuddyError(`${label} 不是字符串 token。`, { code: "AUTH_IMPORT_INVALID" });
}

function regionFromToken(token) {
  const payload = decodeJwt(token);
  const issuer = typeof payload?.iss === "string" ? payload.iss : "";
  if (issuer.includes("workbuddy.ai") || issuer.includes("codebuddy.ai")) return "intl";
  if (issuer.includes("workbuddy.cn") || issuer.includes("codebuddy.cn")) return "cn";
  return "";
}

export function parseAuthImportText(text, { region = null } = {}) {
  let parsed;
  try {
    parsed = JSON.parse(String(text ?? "").replace(/^\ufeff/, "").trim());
  } catch (error) {
    throw new WorkBuddyError(`凭据文件不是有效的 JSON：${error.message}`, {
      code: "AUTH_IMPORT_INVALID",
    });
  }
  if (!isPlainObject(parsed)) {
    throw new WorkBuddyError("凭据文件必须是一个 JSON 对象。", { code: "AUTH_IMPORT_INVALID" });
  }
  const auth = isPlainObject(parsed.auth) ? parsed.auth : parsed;
  const account = isPlainObject(parsed.account)
    ? parsed.account
    : Array.isArray(parsed.accounts) && isPlainObject(parsed.accounts[0])
      ? parsed.accounts[0]
      : {};
  const accessToken = unwrapToken(
    auth.accessToken ?? auth.token ?? parsed.accessToken ?? parsed.token,
    "accessToken",
  );
  const refreshToken = unwrapToken(
    auth.refreshToken ?? parsed.refreshToken,
    "refreshToken",
  );
  if (!accessToken) {
    throw new WorkBuddyError(
      "凭据里没有 accessToken。请用包含 accessToken 的 JSON 文件，或改用浏览器登录。",
      { code: "AUTH_IMPORT_MISSING_TOKEN" },
    );
  }
  const domain = firstString([auth.domain, parsed.domain]);
  const explicitRegion = typeof region === "string" ? region.trim().toLowerCase() : "";
  let regionId = explicitRegion || "";
  if (!regionId && domain) regionId = detectRegionByDomain(domain);
  if (!regionId) regionId = regionFromToken(accessToken);
  if (!regionId) regionId = "cn";
  if (!["cn", "intl"].includes(regionId)) {
    throw new WorkBuddyError('region 只能是 "cn" 或 "intl"。', { code: "AUTH_IMPORT_INVALID" });
  }
  return {
    regionId,
    token: {
      accessToken,
      refreshToken,
      domain,
    },
    account: {
      uid: firstString([account.uid, parsed.uid]) || tokenSubject(accessToken),
      nickname: firstString([account.nickname, parsed.nickname]) || tokenNickname(accessToken),
      enterpriseId: firstString([account.enterpriseId, parsed.enterpriseId]),
      accountType: firstString([account.type, account.accountType, parsed.type, parsed.accountType]),
    },
  };
}
