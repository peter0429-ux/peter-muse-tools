import fs from "node:fs";
import path from "node:path";
import { parseArgs } from "node:util";
import {
  DEFAULT_HOST,
  DEFAULT_PORT,
  READ_ONLY_ENV,
  TOKEN_ENV,
  ensureConfig,
  ensureHome,
  ensureToken,
  filesFor,
  generateToken,
  isTruthy,
  loadConfig,
  rawConfigExists,
  readRawConfig,
  readToken,
  resolveHome,
  writeConfig,
  writeToken,
} from "./config.mjs";
import { createApp } from "./app.mjs";
import { createWorkBuddyTools } from "./mcp/tools.mjs";
import { createMcpProtocol } from "./mcp/protocol.mjs";
import { startHttpServer } from "./mcp/http.mjs";
import { runStdioServer } from "./mcp/stdio.mjs";
import { acquireServiceLock } from "./util/lock.mjs";
import { createLogger } from "./util/logger.mjs";
import { VERSION } from "./version.mjs";
import { cliAvailability } from "./agent/cli-runtime.mjs";
import { parseAuthImportText } from "./workbuddy/auth-import.mjs";
import { beijingDayKey } from "./workbuddy/http.mjs";
import {
  automationInfo,
  buildLiveStatus,
  compactCheckinResult,
} from "./status.mjs";
import { errorInfo } from "./workbuddy/errors.mjs";

const HELP = `Muse WorkBuddy 连接器 ${VERSION}

用法:
  muse-workbuddy init                    初始化配置目录和访问令牌
  muse-workbuddy login                   用浏览器授权链接登录一个 WorkBuddy 账号
  muse-workbuddy accounts list           列出账号
  muse-workbuddy accounts use <账号>     切换当前活跃账号
  muse-workbuddy accounts remove <账号> --yes
                                         从连接器删除账号凭据
  muse-workbuddy accounts import --file <json> [--region cn|intl] [--label 名称] [--no-activate] [--verify]
                                         导入 accessToken/refreshToken JSON
  muse-workbuddy status [--all]          查询登录、积分和签到状态
  muse-workbuddy checkin [--all]         立即签到并确认状态
  muse-workbuddy token show              显示 Muse 要用的 Bearer token
  muse-workbuddy token rotate            轮换访问令牌（需要重启 HTTP 服务）
  muse-workbuddy serve [选项]            启动 MCP 服务（默认 HTTP）
  muse-workbuddy doctor                  检查环境、账号与 WorkBuddy 连通性
  muse-workbuddy version                 显示版本

常用选项:
  --account <id|label>                   指定账号（status/checkin）
  --all                                  对全部账号操作
  --region cn|intl                       登录 / 导入时选择站点（默认 cn）
  --label <名称>                         给账号起一个本地标签
  --json                                 输出 JSON（accounts list / status / checkin）
  --yes                                  确认删除账号

serve 选项:
  --http                                 启动 Streamable HTTP MCP（默认）
  --stdio                                启动 stdio MCP（给 Muse Code 或本地客户端）
  --host HOST                            HTTP 监听地址，默认 ${DEFAULT_HOST}
  --port PORT                            HTTP 监听端口，默认 ${DEFAULT_PORT}
  --read-only                            禁用签到、委派与自动签到
  --log-level LEVEL                      debug / info / warn / error / silent

环境变量:
  MUSE_WORKBUDDY_HOME                    配置目录，默认 ~/.muse-workbuddy
  ${TOKEN_ENV}                           访问令牌，优先于 token 文件
  MUSE_WORKBUDDY_READ_ONLY               =1 时禁用签到、委派和自动签到
  MUSE_WORKBUDDY_ALLOW_URL_TOKEN         =1 时额外允许 /mcp/<token> 认证（默认关闭）
  MUSE_WORKBUDDY_AUTO_CHECKIN            =0 时关闭自动签到
  MUSE_WORKBUDDY_CHECKIN_TIME            自动签到时间（北京时间，默认 09:05）
  MUSE_WORKBUDDY_SUBAGENT_MODE           默认子代理模式 api|cli
  MUSE_WORKBUDDY_MODEL                   默认模型
  MUSE_WORKBUDDY_CLI_COMMAND             WorkBuddy Code CLI 命令或 auto
  MUSE_WORKBUDDY_CLI_SKIP_PERMISSIONS    =0 时不传 --dangerously-skip-permissions
  MUSE_WORKBUDDY_LOG_LEVEL               日志级别
  MUSE_WORKBUDDY_DEBUG                   =1 时打印错误堆栈
`;

const HTTP_READ_ME = `把 token 填进 Muse 的自定义连接器（Custom Connector）安全凭据输入框；不要发到聊天里。`;

class CliError extends Error {
  constructor(message, exitCode = 1) {
    super(message);
    this.name = "CliError";
    this.exitCode = exitCode;
  }
}

function parseArgsSafe(args, options = {}, { allowPositionals = false } = {}) {
  try {
    return parseArgs({ args, options, allowPositionals, strict: true });
  } catch (error) {
    throw new CliError(error.message, 2);
  }
}

function readLogLevel(value) {
  const level = value ?? process.env.MUSE_WORKBUDDY_LOG_LEVEL ?? "info";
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

async function makeApp(home, { initTasks = false } = {}) {
  const loaded = await ensureConfig(home);
  const app = await createApp({ home, config: loaded.config, initTasks });
  return { app, config: loaded.config, configCreated: loaded.created };
}

async function resolveTarget(app, accountRef) {
  return await app.accounts.resolve(accountRef);
}

function printCheckinHuman(summary) {
  const counts = summary.counts ?? {};
  console.log(
    `签到日期（北京时间）: ${summary.day}；已签 ${counts.checked ?? 0}，已签过 ${counts.already ?? 0}，失败 ${counts.failed ?? 0}，不支持 ${counts.unsupported ?? 0}，跳过 ${counts.skipped ?? 0}`,
  );
  if (summary.message) console.log(summary.message);
  for (const result of summary.results ?? []) {
    const label = `${result.name || result.account_id}${result.site ? `（${result.site}）` : ""}`;
    let line = `- ${label}: ${result.status}`;
    if (result.confirmed) line += "（已确认）";
    if (result.credit !== undefined && result.credit !== null) line += `，+${result.credit} 积分`;
    if (result.streak_days !== undefined && result.streak_days !== null) {
      line += `，连签 ${result.streak_days} 天`;
    }
    if (result.message) line += ` — ${result.message}`;
    if (result.error?.message) line += ` — ${result.error.message}`;
    console.log(line);
  }
}

function printStatusHuman(status) {
  if (status.accounts.length === 0) {
    console.log(status.message || "没有账号。");
    return;
  }
  for (const entry of status.accounts) {
    const account = entry.account;
    console.log(
      `${account.active ? "*" : " "} ${account.display_name} [${account.site}] id=${account.id}${
        account.needs_login ? "（需要重新登录）" : ""
      }`,
    );
    console.log(`  登录: ${entry.login?.ok ? "已确认" : `失败 — ${entry.login?.error?.message ?? "未知错误"}`}`);
    if (entry.credits?.ok) {
      console.log(`  积分: 可用 ${entry.credits.total}，签到来源 ${entry.credits.daily}`);
    } else if (entry.credits?.error) {
      console.log(`  积分: 查询失败 — ${entry.credits.error.message}`);
    }
    if (entry.checkin?.supported === false) {
      console.log(`  今日签到: ${entry.checkin.reason}`);
    } else if (entry.checkin?.supported === true) {
      console.log(
        `  今日签到: ${entry.checkin.today_checked_in ? "已签到" : "未签到"}，连签 ${entry.checkin.streak_days} 天`,
      );
    } else if (entry.checkin?.error) {
      console.log(`  今日签到: 查询失败 — ${entry.checkin.error.message}`);
    }
    if (entry.checkin_ledger) {
      console.log(
        `  今日账本: ${entry.checkin_ledger.status}${entry.checkin_ledger.confirmed ? "（已确认）" : ""}${
          entry.checkin_ledger.error?.message ? ` — ${entry.checkin_ledger.error.message}` : ""
        }`,
      );
    }
  }
  if (status.automation) {
    const automation = status.automation;
    console.log(
      `自动签到: ${automation.enabled ? "开启" : "关闭"}，时间 ${automation.time}（北京时间）${
        automation.retry_time ? `，补签 ${automation.retry_time}` : ""
      }${automation.next_run_at ? `，下一次 ${automation.next_run_at}` : ""}`,
    );
  }
}

async function cmdInit(home, args) {
  const { values } = parseArgsSafe(args, {
    "allowed-root": { type: "string", multiple: true },
    "show-token": { type: "boolean" },
  });
  ensureHome(home);
  let loaded = await ensureConfig(home, { allowedRoots: values["allowed-root"] });
  if (!loaded.created && Array.isArray(values["allowed-root"]) && values["allowed-root"].length > 0) {
    const raw = await readRawConfig(home);
    raw.workspace = raw.workspace && typeof raw.workspace === "object" ? raw.workspace : {};
    const existing = Array.isArray(raw.workspace.allowedRoots) ? raw.workspace.allowedRoots : [];
    raw.workspace.allowedRoots = [...new Set([...existing, ...values["allowed-root"]])];
    await writeConfig(home, raw);
    loaded = { config: await loadConfig(home), created: false };
  }
  const tokenInfo = ensureToken({ home });
  console.log("Muse WorkBuddy 连接器已初始化");
  console.log(`  配置目录: ${home}`);
  console.log(`  配置文件: ${filesFor(home).config}${loaded.created ? "（已创建）" : "（已存在）"}`);
  console.log(`  账号目录: ${filesFor(home).accounts}（登录后生成）`);
  console.log(
    `  访问令牌: ${tokenInfo.path}${tokenInfo.source === "env" ? `（当前由 ${TOKEN_ENV} 覆盖）` : tokenInfo.created ? "（已生成）" : "（已存在）"}`,
  );
  if (values["show-token"]) {
    console.log(`\nBearer token:\n${tokenInfo.token}`);
  } else {
    console.log("\n用 muse-workbuddy token show 显示访问令牌。");
  }
  console.log("\n下一步:");
  console.log("  1. muse-workbuddy login");
  console.log("  2. muse-workbuddy doctor");
  console.log("  3. muse-workbuddy serve --http");
  console.log("  4. 把 token 和 MCP 地址接入 Muse 的自定义连接器");
  return 0;
}

async function cmdLogin(home, args) {
  const { values } = parseArgsSafe(args, {
    region: { type: "string" },
    label: { type: "string" },
    "no-activate": { type: "boolean" },
  });
  ensureHome(home);
  const { app, configCreated } = await makeApp(home, { initTasks: false });
  if (configCreated) console.error("已创建默认配置文件。");
  const login = await app.login.start({
    regionId: values.region ?? "cn",
    label: values.label ?? "",
    activate: !values["no-activate"],
  });
  console.log("请在浏览器中打开下面的 WorkBuddy 登录链接，登录完成后等待 CLI 自动确认：");
  console.log(login.auth_url);
  console.error(`login_id: ${login.login_id}`);
  console.error("不要把链接转发给其他人。链接约 5 分钟过期。");
  // The login poller uses unref'd timers (right for the long-lived server). A
  // terminal CLI would otherwise exit between polls, so keep the event loop
  // alive explicitly while the user is in the browser.
  const keepAlive = setInterval(() => {}, 30_000);
  try {
    for (;;) {
      const result = await app.login.check({ loginId: login.login_id, waitSeconds: 25 });
      if (result.status === "waiting") {
        console.error("等待浏览器登录...");
        continue;
      }
      if (result.status === "ready") {
        console.log(`登录成功：${result.account?.display_name ?? result.account?.id}`);
        console.log(`账号 id: ${result.account?.id}`);
        console.log(`当前活跃账号: ${result.active ?? "未设置"}`);
        return 0;
      }
      if (result.status === "expired") {
        throw new CliError("登录链接已过期。请重新运行 muse-workbuddy login。", 1);
      }
      throw new CliError(result.error || "WorkBuddy 登录失败。", 1);
    }
  } finally {
    clearInterval(keepAlive);
  }
}

async function cmdAccounts(home, args) {
  const { values, positionals } = parseArgsSafe(
    args,
    {
      json: { type: "boolean" },
      file: { type: "string" },
      region: { type: "string" },
      label: { type: "string" },
      activate: { type: "boolean" },
      "no-activate": { type: "boolean" },
      yes: { type: "boolean" },
      verify: { type: "boolean" },
    },
    { allowPositionals: true },
  );
  const action = positionals[0] ?? "list";
  if (!["list", "use", "remove", "import"].includes(action)) {
    throw new CliError("用法: muse-workbuddy accounts <list|use|remove|import>", 2);
  }
  if (values.activate && values["no-activate"]) {
    throw new CliError("--activate 与 --no-activate 不能同时使用。", 2);
  }
  ensureHome(home);
  const { app, configCreated } = await makeApp(home, { initTasks: false });
  if (configCreated) console.error("已创建默认配置文件。");

  if (action === "list") {
    const accounts = await app.accounts.listPublic();
    const active = accounts.find((account) => account.active)?.id ?? null;
    if (values.json) {
      console.log(JSON.stringify({ accounts, active_account_id: active }, null, 2));
      return 0;
    }
    if (accounts.length === 0) {
      console.log("没有保存的 WorkBuddy 账号。运行 muse-workbuddy login 添加。");
      return 0;
    }
    for (const account of accounts) {
      console.log(
        `${account.active ? "*" : " "} ${account.id}  ${account.display_name}  [${account.site}]${
          account.needs_login ? "  需要重新登录" : ""
        }`,
      );
    }
    return 0;
  }

  if (action === "use") {
    const ref = positionals[1];
    if (!ref) throw new CliError("用法: muse-workbuddy accounts use <账号>", 2);
    const active = await app.accounts.setActive(ref);
    console.log(`当前活跃账号已切换为 ${active.display_name} (${active.id})。`);
    return 0;
  }

  if (action === "remove") {
    const ref = positionals[1];
    if (!ref) throw new CliError("用法: muse-workbuddy accounts remove <账号> --yes", 2);
    if (!values.yes) {
      throw new CliError("删除账号需要显式传 --yes。", 2);
    }
    const result = await app.accounts.remove(ref);
    console.log(`已删除 ${result.removed.display_name} (${result.removed.id}) 的本机凭据。`);
    console.log("WorkBuddy 远端登录会话没有被撤销。");
    if (result.active) console.log(`当前活跃账号: ${result.active}`);
    return 0;
  }

  if (!values.file) throw new CliError("用法: muse-workbuddy accounts import --file <json>", 2);
  const raw =
    values.file === "-" ? await readAllStdin() : fs.readFileSync(values.file, "utf8");
  const imported = parseAuthImportText(raw, { region: values.region ?? null });
  const label = values.label ?? "";
  const activate = values["no-activate"] ? false : values.activate !== false;
  const stored = await app.accounts.upsertLogin({
    token: imported.token,
    account: imported.account,
    regionId: imported.regionId,
    label,
    activate,
  });
  console.log(
    `已导入账号 ${stored.account.display_name} (${stored.account.id})，站点 ${stored.account.site}。${
      stored.account.active ? "当前为活跃账号。" : ""
    }`,
  );
  if (values.verify) {
    try {
      const credits = await app.client.credits(stored.account.id);
      console.log(`验证成功：可用积分 ${credits.total}。`);
    } catch (error) {
      console.error(`验证失败：${error.message}`);
      return 1;
    }
  }
  return 0;
}

async function cmdStatus(home, args) {
  const { values } = parseArgsSafe(args, {
    account: { type: "string" },
    all: { type: "boolean" },
    json: { type: "boolean" },
  });
  if (values.all && values.account) {
    throw new CliError("--account 与 --all 不能同时使用。", 2);
  }
  ensureHome(home);
  const { app, configCreated } = await makeApp(home, { initTasks: false });
  if (configCreated) console.error("已创建默认配置文件。");
  const day = beijingDayKey(new Date(app.now()));
  let ledger = null;
  try {
    ledger = await app.checkin.getDay(day);
  } catch (error) {
    ledger = { accounts: {}, runs: [], error: errorInfo(error) };
  }
  const targets = values.all ? await app.accounts.listPublic() : [await resolveTarget(app, values.account)];
  const accounts = await Promise.all(
    targets.map((account) => buildLiveStatus(app, account, ledger.accounts?.[account.id] ?? null)),
  );
  const status = {
    checked_at: new Date(app.now()).toISOString(),
    accounts,
    automation: await automationInfo(app, { readOnly: false }),
    today: { day, runs: Array.isArray(ledger.runs) ? ledger.runs.length : 0 },
  };
  if (values.json) {
    console.log(JSON.stringify(status, null, 2));
    return 0;
  }
  printStatusHuman(status);
  return 0;
}

async function cmdCheckin(home, args) {
  const { values } = parseArgsSafe(args, {
    account: { type: "string" },
    all: { type: "boolean" },
    json: { type: "boolean" },
  });
  if (values.all && values.account) {
    throw new CliError("--account 与 --all 不能同时使用。", 2);
  }
  ensureHome(home);
  const { app, configCreated } = await makeApp(home, { initTasks: false });
  if (configCreated) console.error("已创建默认配置文件。");
  let refs = null;
  if (!values.all) {
    const target = await resolveTarget(app, values.account);
    refs = [target.id];
  }
  const summary = await app.checkin.run({
    refs,
    all: Boolean(values.all),
    reason: "cli",
    includeCredits: true,
    skipConfirmed: false,
  });
  const compact = {
    ...summary,
    results: (summary.results ?? []).map(compactCheckinResult),
  };
  if (values.json) console.log(JSON.stringify(compact, null, 2));
  else printCheckinHuman(compact);
  return (summary.counts?.failed ?? 0) > 0 ? 1 : 0;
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
  const logger = createLogger({ level: readLogLevel(values["log-level"]) });
  const readOnly = Boolean(values["read-only"] || isTruthy(process.env[READ_ONLY_ENV]));
  ensureHome(home);
  const releaseLock = await acquireServiceLock(home);
  let app = null;
  let schedulerStarted = false;
  try {
    const loaded = await ensureConfig(home);
    if (loaded.created) logger.info("created default config", { path: filesFor(home).config });
    const tokenInfo = mode === "http" ? ensureToken({ home }) : null;
    if (tokenInfo?.created) {
      console.error("已自动生成访问令牌；用 muse-workbuddy token show 查看。");
    }
    app = await createApp({
      home,
      config: loaded.config,
      initTasks: true,
      httpToken: tokenInfo?.token ?? null,
      logger,
    });
    const tools = createWorkBuddyTools({ app, readOnly });
    const protocol = createMcpProtocol({ tools, instructions: tools.instructions, logger });
    if (loaded.config.checkin.auto && !readOnly) {
      app.scheduler.start();
      schedulerStarted = true;
    }

    if (mode === "stdio") {
      console.error(`Muse WorkBuddy 连接器 ${VERSION} 已通过 stdio 启动${readOnly ? "；只读模式" : ""}`);
      await runStdioServer({ protocol, logger });
      return 0;
    }

    if (!tokenInfo) throw new CliError("HTTP 模式需要访问令牌。", 1);
    const host = values.host ?? process.env.MUSE_WORKBUDDY_HOST ?? DEFAULT_HOST;
    const port = parsePort(values.port ?? process.env.MUSE_WORKBUDDY_PORT);
    if (typeof host !== "string" || host.trim() === "") {
      throw new CliError("host must be a non-empty string.", 2);
    }
    const allowUrlToken = isTruthy(process.env.MUSE_WORKBUDDY_ALLOW_URL_TOKEN);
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
    console.error(`Muse WorkBuddy 连接器 ${VERSION} 已启动`);
    console.error(`  MCP endpoint: ${endpoint}`);
    console.error(`  健康检查:     http://${displayHost}:${serverInfo.port}/healthz`);
    console.error(`  认证:         Authorization: Bearer <token>（muse-workbuddy token show）`);
    console.error(`  ${HTTP_READ_ME}`);
    const accounts = await app.accounts.listPublic();
    const activeAccount = accounts.find((account) => account.active);
    console.error(`  账号数:       ${accounts.length}${activeAccount ? `（活跃：${activeAccount.display_name}）` : ""}`);
    console.error(
      `  自动签到:     ${
        readOnly
          ? "只读模式已禁用"
          : loaded.config.checkin.auto
            ? `${loaded.config.checkin.time}（北京时间）`
            : "已关闭"
      }`,
    );
    console.error(`  子代理模式:   ${loaded.config.subagent.mode}（可用 mode 参数覆盖）`);
    const signal = await waitForSignal();
    console.error(`收到 ${signal}，正在关闭 HTTP 服务…`);
    await closeServer(serverInfo.server);
    return 0;
  } finally {
    if (app?.scheduler) {
      app.scheduler.stop();
    } else if (schedulerStarted) {
      // Nothing to stop if initialization did not finish.
    }
    if (app?.tasks) {
      await app.tasks.shutdown({ reason: "Service stopped." }).catch(() => {});
    }
    await releaseLock().catch(() => {});
  }
}

function checkFilePermissions(home, add) {
  if (process.platform === "win32") return;
  const checks = [
    [home, "配置目录"],
    [filesFor(home).config, "配置文件"],
    [filesFor(home).token, "访问令牌文件"],
    [filesFor(home).accounts, "账号文件"],
  ];
  for (const [target, label] of checks) {
    try {
      const stat = fs.statSync(target);
      const mode = stat.mode & 0o777;
      if ((mode & 0o077) !== 0) add("WARN", `${label}权限过宽`, `${target} mode 0${mode.toString(8)}`);
    } catch {
      // Missing files are reported by other checks.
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
    add("FAIL", "配置目录", `${home} 不存在；运行 muse-workbuddy init`);
    failed = true;
  }

  let loaded = null;
  try {
    if (await rawConfigExists(home)) {
      loaded = await ensureConfig(home);
      add("OK", "配置文件", filesFor(home).config);
    } else {
      add("WARN", "配置文件", "不存在；运行 muse-workbuddy init");
    }
  } catch (error) {
    add("FAIL", "配置文件", error.message);
    failed = true;
  }

  try {
    const info = readToken({ home });
    if (info.source === "env") add("OK", "访问令牌", `${TOKEN_ENV} 已设置（${info.token.length} 字符）`);
    else add("OK", "访问令牌", `${info.path}（${info.token.length} 字符）`);
  } catch (error) {
    add("WARN", "访问令牌", error.message);
  }

  checkFilePermissions(home, add);

  if (loaded) {
    try {
      const app = await createApp({ home, config: loaded.config, initTasks: false });
      const accounts = await app.accounts.listPublic();
      if (accounts.length === 0) {
        add("WARN", "WorkBuddy 账号", "还没有账号；运行 muse-workbuddy login");
      } else {
        add("INFO", "WorkBuddy 账号", `${accounts.length} 个，活跃 ${accounts.find((a) => a.active)?.display_name ?? "未设置"}`);
        for (const account of accounts) {
          if (account.needs_login) {
            add("FAIL", `账号 ${account.display_name}`, "需要重新登录");
            failed = true;
            continue;
          }
          const status = await buildLiveStatus(app, account, null);
          if (status.login?.ok) {
            const total = status.credits?.ok ? `，可用积分 ${status.credits.total}` : "";
            const checkin = status.checkin?.supported
              ? `，今日签到 ${status.checkin.today_checked_in ? "已签" : "未签"}`
              : status.checkin?.supported === false
                ? "，不支持签到"
                : "";
            add("OK", `账号 ${account.display_name}`, `登录有效${total}${checkin}`);
          } else {
            add("FAIL", `账号 ${account.display_name}`, status.login?.error?.message ?? "登录检查失败");
            failed = true;
          }
        }
      }
      const cli = cliAvailability({
        command: loaded.config.subagent.cli.command,
        env: app.processEnv,
      });
      if (cli.installed) add("OK", "WorkBuddy CLI", cli.command);
      else add(loaded.config.subagent.mode === "cli" ? "FAIL" : "WARN", "WorkBuddy CLI", cli.error);
      const roots = loaded.config.workspace.allowedRoots;
      for (const root of roots) {
        try {
          const stat = fs.statSync(root);
          if (stat.isDirectory()) add("OK", "工作区", root);
          else add("WARN", "工作区", `${root} 不是目录`);
        } catch {
          add("WARN", "工作区", `${root} 不存在（仍可使用 scratch 工作区）`);
        }
      }
      if (!loaded.config.checkin.auto) add("INFO", "自动签到", "已关闭");
      else add("OK", "自动签到", `${loaded.config.checkin.time}（北京时间）`);
      add("INFO", "子代理默认", `${loaded.config.subagent.mode} / ${loaded.config.subagent.model}`);
    } catch (error) {
      add("FAIL", "连接器", error.message);
      failed = true;
    }
  }

  console.log(`Muse WorkBuddy 连接器 doctor (${VERSION})`);
  for (const row of rows) {
    console.log(`${row.level.padEnd(4)}  ${row.label}${row.detail ? ` — ${row.detail}` : ""}`);
  }
  if (failed) console.log("\n有检查项失败。");
  return failed ? 1 : 0;
}

async function cmdToken(home, args) {
  const { positionals } = parseArgsSafe(args, {}, { allowPositionals: true });
  const action = positionals[0] ?? "show";
  if (positionals.length > 1 || !["show", "rotate"].includes(action)) {
    throw new CliError("用法: muse-workbuddy token <show|rotate>", 2);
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
  console.error(`新令牌已写入 ${file}。旧的 Muse 凭据需要更新；重启服务后生效。`);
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
    console.log(`muse-workbuddy ${VERSION}`);
    return 0;
  }
  const home = resolveHome();
  try {
    switch (command) {
      case "init":
        return await cmdInit(home, argv.slice(1));
      case "login":
        return await cmdLogin(home, argv.slice(1));
      case "accounts":
        return await cmdAccounts(home, argv.slice(1));
      case "status":
        return await cmdStatus(home, argv.slice(1));
      case "checkin":
        return await cmdCheckin(home, argv.slice(1));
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
    if (process.env.MUSE_WORKBUDDY_DEBUG === "1" && error instanceof Error && error.stack) {
      console.error(error.stack);
    }
    if (error instanceof CliError && Number.isInteger(error.exitCode)) return error.exitCode;
    return 1;
  }
}

export { runCli, HELP };
