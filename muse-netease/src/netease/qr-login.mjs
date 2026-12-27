/**
 * QR-code login flow. No browser is involved: the user scans the QR with the
 * NetEase Cloud Music app. The resulting cookies are persisted locally.
 */
import { NeteaseError, NETWORK_ERROR_CODE } from "./client.mjs";
import { parseCookieString } from "./cookies.mjs";

const QR_LOGIN_URL = "https://music.163.com/login?codekey=";
const CHECK_CODES = [800, 801, 802, 803, 8821];

function sleep(milliseconds) {
  return new Promise((resolve) => setTimeout(resolve, milliseconds));
}

async function createKey(client, type) {
  const options = type === 3 ? { crypto: "eapi" } : { crypto: "weapi" };
  const params = type === 3 ? { type: 3 } : { type: 1, noCheckToken: true };
  const { body } = await client.request("/api/login/qrcode/unikey", params, options);
  if (!body?.unikey) throw new NeteaseError("网易云没有返回二维码 key。", 500, body);
  return { unikey: body.unikey, mode: type === 3 ? "pc" : "web" };
}

export async function startQrLogin(client) {
  let firstError;
  try {
    const result = await createKey(client, 1);
    return {
      ...result,
      loginKey: `w:${result.unikey}`,
      qrUrl: `${QR_LOGIN_URL}${result.unikey}`,
    };
  } catch (error) {
    firstError = error;
    if (error instanceof NeteaseError && error.code === NETWORK_ERROR_CODE) throw error;
  }

  try {
    const result = await createKey(client, 3);
    return {
      ...result,
      loginKey: `e:${result.unikey}`,
      qrUrl: `${QR_LOGIN_URL}${result.unikey}`,
    };
  } catch (secondError) {
    if (firstError instanceof NeteaseError && secondError instanceof NeteaseError) {
      throw new NeteaseError(
        `无法生成登录二维码：${firstError.message}；PC 接口回退也失败：${secondError.message}`,
        secondError.code,
      );
    }
    throw secondError;
  }
}

/**
 * Poll the QR status. When the phone confirms, save the new cookie and return
 * a success result. `waitSeconds` can be 0 for a single non-blocking check.
 */
export async function waitForQrLogin(
  client,
  loginKey,
  { waitSeconds = 25, pollMs = 2000, onStatus = undefined } = {},
) {
  if (typeof loginKey !== "string" || loginKey.length < 3) {
    throw new Error("login_key is invalid.");
  }

  const prefixed = loginKey.startsWith("e:") || loginKey.startsWith("w:");
  const mode = prefixed ? loginKey[0] : "w";
  const unikey = prefixed ? loginKey.slice(2) : loginKey;
  const crypto = mode === "e" ? "eapi" : "weapi";
  const params =
    mode === "e"
      ? { key: unikey, type: 3 }
      : { key: unikey, type: 1, noCheckToken: true };
  const deadline = Date.now() + Math.max(0, waitSeconds) * 1000;
  let lastState;

  for (;;) {
    const { body, setCookies } = await client.request(
      "/api/login/qrcode/client/login",
      params,
      { crypto, okCodes: CHECK_CODES },
    );

    const code = Number(body?.code);
    if (code === 803) {
      const cookies = { ...setCookies };
      if (typeof body.cookie === "string") Object.assign(cookies, parseCookieString(body.cookie));
      if (!cookies.MUSIC_U) {
        throw new NeteaseError(
          "扫码成功，但服务器没有返回 MUSIC_U 登录 Cookie。请改用 cookie 导入方式登录。",
          803,
          body,
        );
      }

      const savedTo = client.setLoginCookie(cookies);
      let nickname;
      let userId;
      try {
        const account = await client.requestAccount();
        nickname = account?.profile?.nickname;
        userId = account?.account?.id ?? account?.profile?.userId;
      } catch {
        // Saving the login is what matters; profile lookup is only a convenience.
      }
      return {
        status: "success",
        message: `登录成功${nickname ? `：${nickname}` : ""}`,
        nickname,
        user_id: userId,
        saved_to: savedTo,
      };
    }

    if (code === 800) {
      return {
        status: "expired",
        message: "二维码已过期，请重新调用 netease_login_qr_start。",
      };
    }

    if (code === 8821) {
      return {
        status: "blocked",
        message:
          "网易云触发了风控验证，无法通过接口扫码登录。可改用 cookie 导入（见 README 的“Cookie 登录”），或稍后在云电脑上重试。",
      };
    }

    if (code === 802) {
      const state = {
        status: "scanned",
        message: `已扫码${body.nickname ? `（${body.nickname}）` : ""}，等待用户在手机上确认。请稍后再次调用 netease_login_qr_check。`,
      };
      if (lastState !== "scanned") onStatus?.(state);
      lastState = "scanned";
      if (Date.now() >= deadline) return state;
    } else if (code === 801) {
      if (lastState !== "waiting") {
        onStatus?.({ status: "waiting", message: "等待用户扫码。" });
        lastState = "waiting";
      }
      if (Date.now() >= deadline) {
        return {
          status: "waiting",
          message: "等待用户扫码。请稍后再次调用 netease_login_qr_check。",
        };
      }
    } else {
      if (Date.now() >= deadline) {
        throw new NeteaseError(`无法识别二维码登录状态 (code ${body?.code ?? "unknown"})。`, 500, body);
      }
    }

    await sleep(Math.min(pollMs, Math.max(0, deadline - Date.now())));
  }
}
