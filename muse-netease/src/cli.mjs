import fs from "node:fs";
import path from "node:path";
import { parseArgs } from "node:util";
import {
  DEFAULT_HOST,
  DEFAULT_PORT,
  TOKEN_ENV,
  ensureHome,
  ensureToken,
  filesFor,
  readToken,
  resolveHome,
  writeToken,
  generateToken,
} from "./config.mjs";
import { NeteaseClient, NeteaseError } from "./netease/client.mjs";
import { cookieEnvironmentName, parseCookieString, saveCookie } from "./netease/cookies.mjs";
import { qrToAnsi, qrToPng, qrToText } from "./netease/qr.mjs";
import { startQrLogin, waitForQrLogin } from "./netease/qr-login.mjs";
import { createNeteaseTools } from "./mcp/tools.mjs";
import { createMcpProtocol } from "./mcp/protocol.mjs";
import { startHttpServer } from "./mcp/http.mjs";
import { runStdioServer } from "./mcp/stdio.mjs";
import { createLogger } from "./util/logger.mjs";
import { VERSION } from "./version.mjs";

const HELP = `Muse 网易云连接器 ${VERSION}

用法:
  muse-netease init              初始化配置目录和访问令牌
  muse-netease login             用网易云音乐 App 扫码登录（不需要浏览器）
  muse-netease import-cookie     从标准输入或 --file 导入已有登录 Cookie
  muse-netease status            查看当前登录账号
  muse-netease logout            清除本机保存的登录状态
  muse-netease token show        显示 Muse 连接器要用的 Bearer token
  muse-netease token rotate      轮换访问令牌（需要重启 HTTP 服务）
  muse-netease serve [选项]      启动 MCP 服务（默认 HTTP）
  muse-netease doctor            检查 Node、配置、登录和网易云连通性
  muse-netease version           显示版本

serve 选项:
  --http                         启动 Streamable HTTP MCP（默认）
  --stdio                        启动 stdio MCP（给 Muse Code 或本地客户端）
  --host HOST                    HTTP 监听地址，默认 ${DEFAULT_HOST}
  --port PORT                    HTTP 监听端口，默认 ${DEFAULT_PORT}
  --read-only                    禁用所有会修改网易云账号的工具
  --log-level LEVEL              debug / info / warn / error / silent

环境变量:
  MUSE_NETEASE_HOME              配置目录，默认 ~/.muse-netease
  ${TOKEN_ENV}              访问令牌，优先于 token 文件
  MUSE_NETEASE_COOKIE            网易云 Cookie（优先于 cookie 文件）
  NETEASE_COOKIE                 网易云 Cookie 的兼容别名
  MUSE_NETEASE_READ_ONLY         =1 时禁用账号写工具
  MUSE_NETEASE_ALLOW_URL_TOKEN   =1 时额外允许 /mcp/<token> 认证（默认关闭）
`;

class CliError extends Error {
  constructor(message, exitCode = 1) {
    super(message);
    this.name = "CliError";
    this.exitCode = exitCode;
  }
}

function parseArgsSafe(args, options, { allowPositionals = false } = {}) {
  try {
    return parseArgs({ args, options, allowPositionals, strict: true });
  } catch (error) {
    throw new CliError(error.message, 2);
  }
}

function isTruthy(value) {
  return ["1", "true", "yes", "on"].includes(String(value ?? "").trim().toLowerCase());
}

function readLogLevel(value) {
  const level = value ?? process.env.MUSE_NETEASE_LOG_LEVEL ?? "info";
  if (!["debug", "info", "warn", "error", "silent"].includes(level)) {
    throw new CliError("log level must be one of debug, info, warn, error or silent.", 2);
  }
  return level;
}

function parsePort(value) {
  if (value === undefined || value === null || value === "") return DEFAULT_PORT;
  const port = Number(value);
  if (!Number.isInteger(port) || port < 0 || port > 65535) {
    throw new CliError("port must be an integer between 0 and 65535.", 2);
  }
  return port;
}

function parseTimeout(value) {
  const seconds = Number(value ?? 300);
  if (!Number.isInteger(seconds) || seconds < 10 || seconds > 600) {
    throw new CliError("timeout must be an integer between 10 and 600 seconds.", 2);
  }
  return seconds;
}

function readAllStdin() {
  return new Promise((resolve, reject) => {
    let text = "";
    process.stdin.setEncoding("utf8");
    process.stdin.on("data", (chunk) => {
      text += chunk;
    });
    process.stdin.on("end", () => resolve(text));
    process.stdin.on("error", reject);
  });
}

function readHiddenSecret(promptText) {
  return new Promise((resolve, reject) => {
    const stdin = process.stdin;
    let value = "";
    let finished = false;
    const finish = (error, result) => {
      if (finished) return;
      finished = true;
      stdin.off("data", onData);
      stdin.off("error", onError);
      try {
        stdin.setRawMode(false);
      } catch {
        // Ignore terminals without raw mode.
      }
      stdin.pause();
      process.stderr.write("\n");
      if (error) reject(error);
      else resolve(result);
    };
    const onData = (chunk) => {
      for (const char of chunk.toString("utf8")) {
        if (char === "\u0003") return finish(new CliError("Cancelled.", 130));
        if (char === "\u0004") return finish(null, value);
        if (char === "\r" || char === "\n") return finish(null, value);
        if (char === "\u007f" || char === "\b") {
          value = value.slice(0, -1);
          continue;
        }
        if (char >= " ") value += char;
      }
    };
    const onError = (error) => finish(error);
    process.stderr.write(promptText);
    stdin.setEncoding("utf8");
    stdin.setRawMode(true);
    stdin.resume();
    stdin.on("data", onData);
    stdin.on("error", onError);
  });
}

function safeSourceLabel(source) {
  switch (source) {
    case "env":
      return "环境变量";
    case "file":
      return "cookie 文件";
    case "qr":
      return "本次扫码";
    case "cookie":
      return "内存";
    default:
      return "未登录";
  }
}

function describeAccount(body) {
  return {
    uid: body?.account?.id ?? body?.profile?.userId,
    nickname: body?.profile?.nickname,
    vip: Boolean(body?.account?.vipType || body?.profile?.vipType),
  };
}

async function tryAccount(client) {
  if (!client.loggedIn) return { loggedIn: false, reason: "not_logged_in" };
  try {
    const body = await client.requestAccount();
    if (!body?.profile) return { loggedIn: false, reason: "expired", body };
    return { loggedIn: true, body };
  } catch (error) {
    if (error instanceof NeteaseError && (error.code === 301 || error.code === 302)) {
      return { loggedIn: false, reason: "expired" };
    }
    throw error;
  }
}

function modeLabel(source) {
  return source === "env" ? `环境变量 ${cookieEnvironmentName() || "MUSE_NETEASE_COOKIE"}` : safeSourceLabel(source);
}

function makeClient(home) {
  return new NeteaseClient({ cookieFile: filesFor(home).cookie });
}

async function cmdInit(home, args) {
  const { values } = parseArgsSafe(args, {
    "show-token": { type: "boolean" },
  });
  ensureHome(home);
  const tokenInfo = ensureToken({ home });
  console.log("Muse 网易云连接器已初始化");
  console.log(`  配置目录: ${home}`);
  console.log(`  访问令牌: ${tokenInfo.path}${tokenInfo.source === "env" ? `（当前由 ${TOKEN_ENV} 覆盖）` : tokenInfo.created ? "（已生成）" : "（已存在）"}`);
  console.log(`  Cookie 文件: ${filesFor(home).cookie}（登录后生成）`);
  console.log("下一步:");
  console.log("  1. muse-netease login");
  console.log("  2. muse-netease serve --http");
  console.log("  3. 在云电脑上用 muse-netease token show 取令牌，填进 Muse 的安全凭据输入框");
  if (values["show-token"]) {
    console.log(`\nBearer token:\n${tokenInfo.token}`);
  } else {
    console.log("\n用 muse-netease token show 显示访问令牌。");
  }
  return 0;
}

async function cmdLogin(home, args) {
  const { values } = parseArgsSafe(args, {
    timeout: { type: "string" },
    "no-image": { type: "boolean" },
  });
  const timeout = parseTimeout(values.timeout);
  ensureHome(home);
  const files = filesFor(home);
  const client = makeClient(home);
  const existing = client.loggedIn;
  if (existing) {
    console.error("当前已经有一个保存的登录状态；继续扫码会替换它。");
  }
  if (cookieEnvironmentName()) {
    console.error(
      `注意：环境变量 ${cookieEnvironmentName()} 优先于 cookie 文件。扫码成功后，环境变量仍会在重启时覆盖本次登录。`,
    );
  }

  const qr = await startQrLogin(client);
  const png = qrToPng(qr.qrUrl);
  if (!values["no-image"]) {
    try {
      fs.mkdirSync(path.dirname(files.qrImage), { recursive: true, mode: 0o700 });
      fs.writeFileSync(files.qrImage, png, { mode: 0o600 });
      console.error(`二维码图片: ${files.qrImage}`);
    } catch {
      // Terminal rendering below is enough if the file cannot be written.
    }
  }
  console.error("请用网易云音乐 App → 扫一扫扫描下面的二维码，并在手机上确认登录：");
  console.error(process.stderr.isTTY ? qrToAnsi(qr.qrUrl) : qrToText(qr.qrUrl));
  console.error(`二维码约 5 分钟过期；登录 key: ${qr.loginKey}`);

  const result = await waitForQrLogin(client, qr.loginKey, {
    waitSeconds: timeout,
    onStatus: (state) => {
      if (state.status === "scanned") console.error("已扫码，请在手机上确认。");
      else if (state.status === "waiting") console.error("等待扫码…");
    },
  });
  if (result.status === "success") {
    console.error(`${result.message}`);
    if (result.saved_to) console.error(`登录状态已保存到 ${result.saved_to}`);
    return 0;
  }
  if (result.status === "scanned" || result.status === "waiting") {
    throw new CliError("等待登录超时。请重新运行 muse-netease login。", 1);
  }
  throw new CliError(result.message, 1);
}

async function cmdImportCookie(home, args) {
  const { values } = parseArgsSafe(args, {
    file: { type: "string" },
  });
  ensureHome(home);
  let raw;
  if (values.file) {
    if (values.file === "-") {
      raw = await readAllStdin();
    } else {
      try {
        raw = fs.readFileSync(values.file, "utf8");
      } catch (error) {
        throw new CliError(`无法读取 Cookie 文件：${error.message}`, 1);
      }
    }
  } else if (process.stdin.isTTY) {
    raw = await readHiddenSecret(
      "粘贴 MUSIC_U 或完整 Cookie（输入不回显），然后按 Enter：",
    );
  } else {
    raw = await readAllStdin();
  }

  const text = String(raw ?? "").replace(/^\ufeff/, "").trim();
  if (!text) throw new CliError("没有收到 Cookie。", 2);
  if (text.length > 64 * 1024) throw new CliError("Cookie 过长。", 2);
  if (text.includes("\n") || text.includes("\r")) {
    throw new CliError("Cookie 必须是单行文本；请检查是否有换行或粘贴了多行内容。", 2);
  }
  const jar = parseCookieString(text);
  if (!jar.MUSIC_U) throw new CliError("Cookie 中缺少 MUSIC_U。也可以只粘贴 MUSIC_U 的值。", 2);

  const candidate = new NeteaseClient({ jar });
  let body;
  try {
    body = await candidate.requestAccount();
  } catch (error) {
    if (error instanceof NeteaseError && (error.code === 301 || error.code === 302)) {
      throw new CliError("Cookie 无效或已过期，登录校验失败。", 1);
    }
    throw error;
  }
  if (!body?.profile) throw new CliError("Cookie 无效或已过期，登录校验失败。", 1);
  saveCookie(candidate.jar, { file: filesFor(home).cookie });
  const account = describeAccount(body);
  console.log(`登录成功：${account.nickname || "(未知昵称)"} (UID ${account.uid ?? "unknown"})`);
  console.log(`登录状态已保存到 ${filesFor(home).cookie}`);
  if (cookieEnvironmentName()) {
    console.error(
      `注意：环境变量 ${cookieEnvironmentName()} 仍然优先于 cookie 文件。需要让本次导入生效时，请移除该环境变量或重新设置它。`,
    );
  }
  return 0;
}

async function cmdStatus(home, args) {
  const { values } = parseArgsSafe(args, {
    json: { type: "boolean" },
  });
  const client = makeClient(home);
  const status = await tryAccount(client);
  const cookieFile = filesFor(home).cookie;
  if (values.json) {
    if (!status.loggedIn) {
      console.log(
        JSON.stringify(
          {
            logged_in: false,
            reason: status.reason,
            cookie_source: client.cookieSource,
            cookie_file: cookieFile,
          },
          null,
          2,
        ),
      );
      return 0;
    }
    const account = describeAccount(status.body);
    console.log(
      JSON.stringify(
        {
          logged_in: true,
          ...account,
          cookie_source: client.cookieSource,
          cookie_file: cookieFile,
        },
        null,
        2,
      ),
    );
    return 0;
  }
  if (!status.loggedIn) {
    if (status.reason === "not_logged_in") {
      console.log("未登录。运行 muse-netease login 扫码登录。");
    } else {
      console.log("保存的登录状态已失效。运行 muse-netease login 重新扫码登录。");
    }
    console.log(`Cookie 文件: ${cookieFile}`);
    return 0;
  }
  const account = describeAccount(status.body);
  console.log(`已登录: ${account.nickname || "(未知昵称)"} (UID ${account.uid ?? "unknown"})`);
  console.log(`VIP: ${account.vip ? "是" : "否"}`);
  console.log(`登录来源: ${modeLabel(client.cookieSource)}`);
  console.log(`Cookie 文件: ${cookieFile}`);
  return 0;
}

async function cmdLogout(home, args) {
  parseArgsSafe(args, {});
  const client = makeClient(home);
  const source = client.cookieSource;
  const envName = client.cookieEnvName;
  client.logout();
  console.log("已清除本连接器保存的网易云登录状态。");
  if (source === "env") {
    console.error(`注意：Cookie 来自环境变量 ${envName || "MUSE_NETEASE_COOKIE"}，本次进程和重启后仍会使用它。`);
  }
  return 0;
}

async function cmdToken(home, args) {
  const { positionals } = parseArgsSafe(args, {}, { allowPositionals: true });
  const action = positionals[0] ?? "show";
  if (positionals.length > 1 || !["show", "rotate"].includes(action)) {
    throw new CliError("用法: muse-netease token <show|rotate>", 2);
  }
  if (action === "show") {
    const info = readToken({ home });
    if (info.source === "env") console.error(`令牌来源：环境变量 ${TOKEN_ENV}`);
    else console.error(`令牌文件：${info.path}`);
    console.log(info.token);
    return 0;
  }
  if (process.env[TOKEN_ENV]) {
    throw new CliError(`${TOKEN_ENV} 已设置，会覆盖 token 文件；请先移除该环境变量再轮换。`, 2);
  }
  const file = writeToken(home, generateToken());
  const token = fs.readFileSync(file, "utf8").trim();
  console.log(token);
  console.error(`新令牌已写入 ${file}。旧的 Muse 凭据需要更新；重启 HTTP 服务后生效。`);
  return 0;
}

function checkFilePermissions(home, logger) {
  if (process.platform === "win32") return;
  const checks = [
    [home, "配置目录"],
    [filesFor(home).token, "访问令牌文件"],
    [filesFor(home).cookie, "登录 Cookie 文件"],
  ];
  for (const [target, label] of checks) {
    try {
      const stat = fs.statSync(target);
      const mode = stat.mode & 0o777;
      if ((mode & 0o077) !== 0) {
        logger.warn(`${label}权限过宽`, { path: target, mode: mode.toString(8) });
      }
    } catch {
      // Missing files and the directory check are reported elsewhere.
    }
  }
}

async function cmdDoctor(home, args) {
  parseArgsSafe(args, {});
  const rows = [];
  let failed = false;
  const add = (level, label, detail = "") => rows.push({ level, label, detail });
  const nodeMajor = Number(process.versions.node.split(".")[0]);
  if (nodeMajor >= 22) add("OK", "Node.js", process.version);
  else {
    add("FAIL", "Node.js", `${process.version} 太旧，需要 Node.js 22+`);
    failed = true;
  }

  try {
    const stat = fs.statSync(home);
    if (stat.isDirectory()) add("OK", "配置目录", home);
    else {
      add("FAIL", "配置目录", `${home} 不是目录`);
      failed = true;
    }
  } catch {
    add("FAIL", "配置目录", `${home} 不存在；运行 muse-netease init`);
    failed = true;
  }

  try {
    const info = readToken({ home });
    if (info.source === "env") add("OK", "访问令牌", `${TOKEN_ENV} 已设置（${info.token.length} 字符）`);
    else add("OK", "访问令牌", `${info.path}（${info.token.length} 字符）`);
  } catch (error) {
    add("FAIL", "访问令牌", error.message);
    failed = true;
  }

  checkFilePermissions(home, {
    warn: (message, fields) => add("WARN", message, fields?.path ?? ""),
    info: () => {},
    error: (message) => add("FAIL", message),
    debug: () => {},
  });

  const client = makeClient(home);
  const status = await tryAccount(client);
  if (status.loggedIn) {
    const account = describeAccount(status.body);
    add("OK", "网易云登录", `${account.nickname || "(未知昵称)"} (UID ${account.uid ?? "unknown"})，来源 ${safeSourceLabel(client.cookieSource)}`);
  } else if (status.reason === "not_logged_in") {
    add("WARN", "网易云登录", "未登录；运行 muse-netease login");
  } else {
    add("FAIL", "网易云登录", "登录已失效；运行 muse-netease login 重新扫码");
    failed = true;
  }

  try {
    if (status.loggedIn) {
      add("OK", "网易云 API", "已通过账号接口连通");
    } else {
      const { body } = await client.request("/api/toplist", {}, { fallback: "eapi" });
      if (Array.isArray(body?.list)) add("OK", "网易云 API", "公开排行榜接口连通");
      else add("WARN", "网易云 API", "返回了非预期结果");
    }
  } catch (error) {
    add("FAIL", "网易云 API", error.message);
    failed = true;
  }

  console.log(`Muse 网易云连接器 doctor (${VERSION})`);
  for (const row of rows) {
    console.log(`${row.level.padEnd(4)}  ${row.label}${row.detail ? ` — ${row.detail}` : ""}`);
  }
  if (failed) console.log("\n有检查项失败。");
  return failed ? 1 : 0;
}

function waitForSignal() {
  return new Promise((resolve) => {
    const onSignal = (signal) => {
      process.off("SIGINT", onSignal);
      process.off("SIGTERM", onSignal);
      resolve(signal ?? "SIGTERM");
    };
    process.on("SIGINT", onSignal);
    process.on("SIGTERM", onSignal);
  });
}

function closeServer(server) {
  return new Promise((resolve) => {
    if (!server) return resolve();
    let settled = false;
    const finish = () => {
      if (settled) return;
      settled = true;
      resolve();
    };
    server.close(finish);
    const timer = setTimeout(() => {
      try {
        server.closeAllConnections?.();
      } catch {
        // Ignore.
      }
      finish();
    }, 10_000);
    timer.unref?.();
  });
}

async function cmdServe(home, args) {
  const { values } = parseArgsSafe(args, {
    http: { type: "boolean" },
    stdio: { type: "boolean" },
    host: { type: "string" },
    port: { type: "string" },
    "read-only": { type: "boolean" },
    "log-level": { type: "string" },
  });
  if (values.http && values.stdio) throw new CliError("Use either --http or --stdio, not both.", 2);
  const mode = values.stdio ? "stdio" : "http";
  const logLevel = readLogLevel(values["log-level"]);
  const logger = createLogger({ level: logLevel });
  const readOnly = Boolean(values["read-only"] || isTruthy(process.env.MUSE_NETEASE_READ_ONLY));
  ensureHome(home);
  const files = filesFor(home);
  const client = makeClient(home);
  const tools = createNeteaseTools({
    client,
    home,
    qrImagePath: files.qrImage,
    readOnly,
  });
  const protocol = createMcpProtocol({
    tools,
    instructions: tools.instructions,
    logger,
  });

  if (mode === "stdio") {
    console.error(
      `Muse 网易云连接器 ${VERSION} 已通过 stdio 启动；登录状态：${client.loggedIn ? modeLabel(client.cookieSource) : "未登录"}${readOnly ? "；只读模式" : ""}`,
    );
    runStdioServer({ protocol, logger });
    return 0;
  }

  const tokenInfo = ensureToken({ home });
  if (tokenInfo.created) {
    console.error("已自动生成访问令牌；用 muse-netease token show 查看。");
  }
  const host = values.host ?? process.env.MUSE_NETEASE_HOST ?? DEFAULT_HOST;
  const port = parsePort(values.port ?? process.env.MUSE_NETEASE_PORT);
  if (typeof host !== "string" || host.trim() === "") {
    throw new CliError("host must be a non-empty string.", 2);
  }
  const allowUrlToken = isTruthy(process.env.MUSE_NETEASE_ALLOW_URL_TOKEN);
  const serverInfo = await startHttpServer({
    protocol,
    token: tokenInfo.token,
    host,
    port,
    allowUrlToken,
    logger,
  });
  const displayHost = host.includes(":") && !host.startsWith("[") ? `[${host}]` : host;
  const endpoint = `http://${displayHost}:${serverInfo.port}/mcp`;
  console.error(`Muse 网易云连接器 ${VERSION} 已启动`);
  console.error(`  MCP endpoint: ${endpoint}`);
  console.error(`  健康检查:     http://${displayHost}:${serverInfo.port}/healthz`);
  console.error(
    `  认证:         Authorization: Bearer <token>（用 muse-netease token show 查看${allowUrlToken ? "；已额外启用 /mcp/<token>" : ""}）`,
  );
  console.error(
    `  登录状态:     ${client.loggedIn ? modeLabel(client.cookieSource) : "未登录（可调用 netease_login_qr_start 扫码）"}${readOnly ? "；只读模式" : ""}`,
  );
  const signal = await waitForSignal();
  console.error(`收到 ${signal}，正在关闭 HTTP 服务…`);
  await closeServer(serverInfo.server);
  return 0;
}

async function runCli(argv = process.argv.slice(2)) {
  const major = Number(process.versions.node.split(".")[0]);
  if (major < 22) {
    console.error("错误：需要 Node.js 22 或更新版本。");
    return 1;
  }
  const command = argv[0];
  if (!command || command === "help" || command === "--help" || command === "-h") {
    console.log(HELP);
    return 0;
  }
  if (command === "version" || command === "--version" || command === "-v") {
    console.log(`muse-netease ${VERSION}`);
    return 0;
  }

  const home = resolveHome();
  try {
    switch (command) {
      case "init":
        return await cmdInit(home, argv.slice(1));
      case "login":
        return await cmdLogin(home, argv.slice(1));
      case "import-cookie":
        return await cmdImportCookie(home, argv.slice(1));
      case "status":
        return await cmdStatus(home, argv.slice(1));
      case "logout":
        return await cmdLogout(home, argv.slice(1));
      case "token":
        return await cmdToken(home, argv.slice(1));
      case "serve":
        return await cmdServe(home, argv.slice(1));
      case "doctor":
        return await cmdDoctor(home, argv.slice(1));
      default:
        throw new CliError(`未知命令：${command}\n\n${HELP}`, 2);
    }
  } catch (error) {
    const message =
      error instanceof Error ? error.message : typeof error === "string" ? error : String(error);
    console.error(`错误：${message}`);
    if (process.env.MUSE_NETEASE_DEBUG === "1" && error instanceof Error && error.stack) {
      console.error(error.stack);
    }
    if (error instanceof CliError && Number.isInteger(error.exitCode)) return error.exitCode;
    return 1;
  }
}

export { runCli, HELP };
