import { CLIENT_VERSION_ENV } from "../config.mjs";

export const DEFAULT_CLIENT_VERSION = "5.5.2";

export function resolveClientVersion(env = process.env) {
  const value = env[CLIENT_VERSION_ENV];
  return typeof value === "string" && value.trim() !== "" ? value.trim() : DEFAULT_CLIENT_VERSION;
}

function userAgentFor(kind, version) {
  return kind === "intl"
    ? `WorkBuddy/${version} WorkBuddy AI/${version} CLI/${version}`
    : `WorkBuddy/${version} WorkBuddy/${version} CLI/${version}`;
}

export function buildRegions(env = process.env) {
  const version = resolveClientVersion(env);
  const shared = {
    version,
    autoCheckin: false,
  };
  return {
    cn: {
      ...shared,
      id: "cn",
      label: "国内版",
      kind: "cn",
      endpoint: "https://www.workbuddy.cn",
      apiDomain: "www.workbuddy.cn",
      platform: "workbuddy",
      userAgent: userAgentFor("cn", version),
      internetEnvironment: "internal",
      hasCheckin: true,
      chatRoutes: [
        { endpoint: "https://www.workbuddy.cn", apiDomain: "www.workbuddy.cn" },
        { endpoint: "https://copilot.tencent.com", apiDomain: "copilot.tencent.com" },
      ],
    },
    intl: {
      ...shared,
      id: "intl",
      label: "国际版",
      kind: "intl",
      endpoint: "https://www.workbuddy.ai",
      apiDomain: "www.workbuddy.ai",
      platform: "workbuddy-ai",
      userAgent: userAgentFor("intl", version),
      internetEnvironment: "external",
      hasCheckin: false,
      chatRoutes: [{ endpoint: "https://www.workbuddy.ai", apiDomain: "www.workbuddy.ai" }],
    },
  };
}

export function regionForSite(site, env = process.env) {
  const value = String(site ?? "cn").trim().toLowerCase();
  const regions = buildRegions(env);
  if (value === "cn" || value === "china" || value === "workbuddy" || value === "workbuddy-cn") {
    return regions.cn;
  }
  if (value === "intl" || value === "international" || value === "global" || value === "workbuddy-ai") {
    return regions.intl;
  }
  return undefined;
}

export function detectRegionByDomain(domain) {
  const value = String(domain ?? "").toLowerCase();
  if (value.includes("workbuddy.ai") || value.includes("codebuddy.ai")) return "intl";
  return "cn";
}

export function regionLabelFor(id) {
  return id === "intl" ? "国际版" : "国内版";
}
