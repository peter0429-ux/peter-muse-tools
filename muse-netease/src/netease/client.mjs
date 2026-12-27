/**
 * NetEase Cloud Music HTTP client.
 *
 * Most operations use the web/weapi endpoints. Some newer or region-sensitive
 * endpoints are available through the desktop eapi endpoint, so a request can
 * opt into an automatic retry with the other encryption scheme.
 */
import { randomBytes } from "node:crypto";
import fs from "node:fs";
import { eapi, randomSecretKey, weapi } from "./crypto.mjs";
import { filesFor, resolveHome } from "../config.mjs";
import {
  deleteSavedCookie,
  loadInitialCookie,
  parseCookieString,
  parseSetCookie,
  saveCookie,
} from "./cookies.mjs";

const DEFAULT_WEB_DOMAIN = "https://music.163.com";
const DEFAULT_EAPI_DOMAIN = "https://interfacepc.music.163.com";
const WEB_UA =
  "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36 Edg/124.0.0.0";
const EAPI_UA = "NeteaseMusic 9.0.90/5038 (iPhone; iOS 16.2; zh_CN)";
const PC_CLIENT = {
  os: "pc",
  appver: "3.1.17.204416",
  osver: "Microsoft-Windows-10-Professional-build-19045-64bit",
  channel: "netease",
};

export const NETWORK_ERROR_CODE = -1;
/** NetEase returns an encrypted string for some endpoints when it detects an overseas IP. */
export const ABROAD_ERROR_CODE = -2;
export const LOGIN_REQUIRED_CODE = 301;

export class NeteaseError extends Error {
  constructor(message, code, body) {
    super(message);
    this.name = "NeteaseError";
    this.code = code;
    this.body = body;
  }
}

export function loginRequiredError(message = "需要登录网易云音乐。请先调用 netease_login_qr_start 扫码登录，或在服务主机设置 MUSE_NETEASE_COOKIE。") {
  return new NeteaseError(message, LOGIN_REQUIRED_CODE);
}

function randomHex(bytes) {
  return randomBytes(bytes).toString("hex");
}

function makeDevice() {
  const nuid = randomHex(16);
  const now = Date.now();
  return {
    _ntes_nuid: nuid,
    _ntes_nnid: `${nuid},${now}`,
    NMTID: `00O${randomHex(19)}`,
    WNMCID: `${randomHex(3)}.${now}.01.0`,
    WEVNSM: "1.0.0",
    deviceId: randomHex(16).toUpperCase(),
    ...PC_CLIENT,
  };
}

export class NeteaseClient {
  /**
   * @param {object} options
   * @param {Function} [options.fetch] Fetch implementation (tests inject a fake).
   * @param {Record<string,string>} [options.jar] Initial cookie jar.
   * @param {string} [options.cookieFile] Cookie file to read/write.
   * @param {string} [options.home] Home directory; cookie.json is used from here.
   * @param {NodeJS.ProcessEnv} [options.env]
   * @param {number} [options.timeoutMs]
   * @param {() => string} [options.secretKey]
   * @param {string} [options.webDomain]
   * @param {string} [options.eapiDomain]
   */
  constructor(options = {}) {
    const env = options.env ?? process.env;
    const home = options.home ?? resolveHome(env);
    const defaultCookieFile = filesFor(home).cookie;

    if (options.jar) {
      this.jar = { ...options.jar };
      this.cookieSource = options.cookieSource ?? "cookie";
      this.cookieEnvName = null;
      this.cookieFile = options.cookieFile ?? null;
    } else {
      this.cookieFile = options.cookieFile ?? defaultCookieFile;
      const initial = loadInitialCookie({
        file: this.cookieFile,
        env,
      });
      this.jar = initial.jar;
      this.cookieSource = initial.source;
      this.cookieEnvName = initial.envName ?? null;
      this.cookieFile = initial.file ?? this.cookieFile;
    }

    this.fetchImpl = options.fetch ?? globalThis.fetch.bind(globalThis);
    this.timeoutMs = options.timeoutMs ?? 15_000;
    this.secretKey = options.secretKey ?? randomSecretKey;
    this.webDomain = (options.webDomain ?? DEFAULT_WEB_DOMAIN).replace(/\/+$/, "");
    this.eapiDomain = (options.eapiDomain ?? DEFAULT_EAPI_DOMAIN).replace(/\/+$/, "");
    this.device = { ...makeDevice(), ...(options.device ?? {}) };
    this.cookieMtimeMs = this.readCookieMtime();
  }

  readCookieMtime() {
    if (!this.cookieFile) return null;
    try {
      return fs.statSync(this.cookieFile).mtimeMs;
    } catch {
      return null;
    }
  }

  /**
   * Pick up cookie changes made by other processes (for example, a QR login
   * or logout performed with the CLI while the HTTP server is running).
   */
  refreshCookieFromDisk() {
    if (this.cookieSource === "env" || !this.cookieFile) return;
    let stat;
    try {
      stat = fs.statSync(this.cookieFile);
    } catch {
      if (this.cookieSource === "file" || this.cookieSource === "qr") {
        this.jar = {};
        this.cookieSource = "none";
        this.cookieEnvName = null;
        this.cookieMtimeMs = null;
      }
      return;
    }
    if (this.cookieMtimeMs === stat.mtimeMs) return;
    try {
      const saved = JSON.parse(fs.readFileSync(this.cookieFile, "utf8"));
      if (!saved || typeof saved !== "object" || typeof saved.cookie !== "string") return;
      this.jar = parseCookieString(saved.cookie);
      this.cookieSource = "file";
      this.cookieEnvName = null;
      this.cookieMtimeMs = stat.mtimeMs;
    } catch {
      // Ignore a partially written or malformed file; the next change retries.
    }
  }

  get loggedIn() {
    this.refreshCookieFromDisk();
    return Boolean(this.jar.MUSIC_U);
  }

  /** Save a cookie received after a successful login. */
  setLoginCookie(cookies) {
    if (!cookies || !cookies.MUSIC_U) {
      throw new NeteaseError("登录成功，但服务器没有返回 MUSIC_U Cookie。", 803);
    }
    this.jar = { ...cookies };
    this.cookieSource = "qr";
    this.cookieEnvName = null;
    if (!this.cookieFile) throw new Error("No cookie file configured.");
    const saved = saveCookie(this.jar, { file: this.cookieFile });
    this.cookieMtimeMs = this.readCookieMtime();
    return saved;
  }

  logout() {
    this.jar = {};
    this.cookieSource = "none";
    this.cookieEnvName = null;
    if (this.cookieFile) deleteSavedCookie({ file: this.cookieFile });
    this.cookieMtimeMs = null;
  }

  async requestAccount() {
    if (!this.loggedIn) throw loginRequiredError();
    const { body } = await this.request("/api/w/nuser/account/get", {}, { fallback: "eapi" });
    return body;
  }

  /** Return the uid of the currently logged-in account, or throw. */
  async myUid() {
    const body = await this.requestAccount();
    const uid = body?.account?.id ?? body?.profile?.userId;
    if (!uid) {
      throw new NeteaseError(
        "登录已失效，请重新扫码登录（netease_login_qr_start）。",
        LOGIN_REQUIRED_CODE,
        body,
      );
    }
    return Number(uid);
  }

  /**
   * Call an API path. `fallback` selects a second crypto scheme to try when the
   * first scheme returns a non-auth business error.
   */
  async request(uri, data = {}, options = {}) {
    this.refreshCookieFromDisk();
    try {
      return await this.requestOnce(uri, data, options);
    } catch (error) {
      const retryable =
        error instanceof NeteaseError &&
        error.code !== NETWORK_ERROR_CODE &&
        error.code !== 301 &&
        error.code !== 302;
      if (!options.fallback || options.fallback === (options.crypto ?? "weapi") || !retryable) {
        throw error;
      }
      return await this.requestOnce(uri, data, { ...options, crypto: options.fallback });
    }
  }

  async requestOnce(uri, data, options = {}) {
    if (!uri.startsWith("/api/")) throw new Error(`API path must start with /api/: ${uri}`);

    const crypto = options.crypto ?? "weapi";
    const csrf = this.jar.__csrf ?? "";
    const headers = {
      "Content-Type": "application/x-www-form-urlencoded",
      Accept: "*/*",
    };

    let url;
    let form;

    if (crypto === "weapi") {
      const cookie = { ...this.device, ...this.jar };
      headers.Cookie = Object.entries(cookie)
        .map(([key, value]) => `${key}=${value}`)
        .join("; ");
      headers.Referer = `${this.webDomain}/`;
      headers.Origin = this.webDomain;
      headers["User-Agent"] = WEB_UA;
      url = `${this.webDomain}/weapi/${uri.slice(5)}?csrf_token=${encodeURIComponent(csrf)}`;
      form = weapi({ ...data, csrf_token: csrf }, this.secretKey());
    } else if (crypto === "eapi") {
      const header = {
        osver: PC_CLIENT.osver,
        deviceId: this.device.deviceId,
        os: PC_CLIENT.os,
        appver: PC_CLIENT.appver,
        versioncode: "140",
        mobilename: "",
        buildver: String(Math.floor(Date.now() / 1000)),
        resolution: "1920x1080",
        __csrf: csrf,
        channel: PC_CLIENT.channel,
        requestId: `${Date.now()}_${String(Math.floor(Math.random() * 1000)).padStart(4, "0")}`,
      };
      if (this.jar.MUSIC_U) header.MUSIC_U = this.jar.MUSIC_U;
      if (this.jar.MUSIC_A) header.MUSIC_A = this.jar.MUSIC_A;
      header.NMTID = this.jar.NMTID ?? this.device.NMTID;
      headers.Cookie = Object.entries(header)
        .map(([key, value]) => `${encodeURIComponent(key)}=${encodeURIComponent(value)}`)
        .join("; ");
      headers["User-Agent"] = EAPI_UA;
      url = `${this.eapiDomain}/eapi/${uri.slice(5)}`;
      form = eapi(uri, { ...data, header, e_r: false });
    } else {
      throw new Error(`Unsupported crypto scheme: ${crypto}`);
    }

    let response;
    try {
      response = await this.fetchImpl(url, {
        method: "POST",
        headers,
        body: new URLSearchParams(form).toString(),
        signal: AbortSignal.timeout(this.timeoutMs),
      });
    } catch (error) {
      const reason = error instanceof Error ? error.message : String(error);
      throw new NeteaseError(`无法连接网易云音乐服务器 (${new URL(url).host})：${reason}`, NETWORK_ERROR_CODE);
    }

    const text = await response.text();
    let body;
    try {
      body = text ? JSON.parse(text) : {};
    } catch {
      throw new NeteaseError(
        `网易云返回了无法解析的内容 (HTTP ${response.status})：${text.slice(0, 200)}`,
        response.status,
      );
    }

    const setCookieHeaders =
      typeof response.headers.getSetCookie === "function"
        ? response.headers.getSetCookie()
        : (response.headers.get("set-cookie")?.split(/,(?=\s*[A-Za-z0-9_]+=)/) ?? []);
    const setCookies = parseSetCookie(setCookieHeaders);

    if (body?.abroad === true && typeof body?.result === "string") {
      throw new NeteaseError(
        "网易云把当前网络识别为境外，返回了加密数据。请在中国大陆网络环境下使用，或稍后重试。",
        ABROAD_ERROR_CODE,
        body,
      );
    }

    const code = Number(body?.code ?? response.status);
    if (code === 200 || options.okCodes?.includes(code)) {
      return { body, setCookies };
    }
    if (code === 301 || code === 302) {
      throw loginRequiredError();
    }
    const message =
      body?.message ||
      body?.msg ||
      body?.data?.blockText ||
      body?.data?.message ||
      `HTTP ${response.status}`;
    throw new NeteaseError(`网易云接口返回错误 (code ${code})：${message}`, code, body);
  }
}
