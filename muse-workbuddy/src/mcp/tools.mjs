import { VERSION } from "../version.mjs";
import { filesFor } from "../config.mjs";
import { errorInfo } from "../workbuddy/errors.mjs";
import { beijingDayKey } from "../workbuddy/http.mjs";
import { isTerminalStatus } from "../agent/task-store.mjs";
import { cliAvailability } from "../agent/cli-runtime.mjs";
import { buildLiveStatus, compactCheckinResult, automationInfo } from "../status.mjs";

const MAX_WAIT_SECONDS = 25;
const WRITE_TOOL_NAMES = new Set(["workbuddy_checkin", "workbuddy_delegate", "workbuddy_account_remove"]);

const BASE_INSTRUCTIONS = [
  "这是 WorkBuddy（腾讯全场景 AI 工作台）的 MCP 连接器，工具名都以 workbuddy_ 开头。",
  "账号相关：先调用 workbuddy_accounts_list。需要添加账号时，调用 workbuddy_login_start 生成浏览器授权链接，把这个链接原样展示给用户本人，由用户在浏览器里完成登录；随后调用 workbuddy_login_check 等待结果。不要向用户索要密码、验证码、access token 或 refresh token，也不要把它们写进聊天或文件。",
  "账号切换：不传 account 时使用当前活跃账号；调用 workbuddy_account_use 会改变默认账号，只在用户明确要求时才做。一次性指定账号请给对应工具传 account（账号 id）。",
  "签到：国内版支持每日签到，国际版没有签到接口。服务端会在北京时间自动签到并在每次签到后查询状态确认；手动检查和补签使用 workbuddy_status / workbuddy_checkin。不要在未确认的情况下声称签到成功。",
  "子代理：先调用 workbuddy_info 查看可用工作区、当前模式和 shell/CLI 是否可用。调用 workbuddy_delegate 提交自包含任务，然后用 workbuddy_task_wait 等待直到 succeeded / failed / cancelled；不要紧轮询，也不要在没有终态时汇报结果。任务会消耗所选 WorkBuddy 账号的额度。",
  "工作区：修改已有项目时传已存在、位于 allowed_workspace_roots 内的绝对路径；不传则使用默认或临时 scratch 工作区。model 可传 workbuddy_models 返回的 id，或使用 auto。",
  "安全：不要在 task 中放入密码、验证码或任何 token。删除账号凭据前必须传 confirm=true。登录链接只给用户本人。工具返回 JSON；失败时读取 error.message，不要编造完成结果。",
].join("\n");

const READ_ONLY_INSTRUCTIONS =
  "\n当前为只读模式：workbuddy_checkin、workbuddy_delegate 与 workbuddy_account_remove 已禁用，自动签到调度也不会运行；其余工具只读取或管理本连接器保存的账号状态。";

function success(payload) {
  return {
    content: [
      {
        type: "text",
        text: JSON.stringify({ ok: true, ...payload }, null, 2),
      },
    ],
  };
}

function failure(error, redactor) {
  const info = errorInfo(error);
  const out = { ok: false, error: { ...info } };
  const text = JSON.stringify(out, null, 2);
  return {
    isError: true,
    content: [{ type: "text", text: redactor ? redactor.redact(text) : text }],
  };
}

class ToolArgumentError extends Error {
  constructor(message, code = "INVALID_ARGUMENT") {
    super(message);
    this.name = "ToolArgumentError";
    this.code = code;
  }
}

function asArgs(raw) {
  if (raw === undefined || raw === null) return {};
  if (typeof raw !== "object" || Array.isArray(raw)) {
    throw new ToolArgumentError("工具参数必须是一个 JSON 对象。");
  }
  return raw;
}

function readString(args, name, { required = false, defaultValue, max } = {}) {
  const value = args[name];
  if (value === undefined || value === null) {
    if (required) throw new ToolArgumentError(`缺少必填参数 "${name}"。`);
    return defaultValue;
  }
  if (typeof value !== "string") throw new ToolArgumentError(`参数 "${name}" 必须是字符串。`);
  const trimmed = value.trim();
  if (required && trimmed === "") throw new ToolArgumentError(`参数 "${name}" 不能为空。`);
  if (max !== undefined && value.length > max) {
    throw new ToolArgumentError(`参数 "${name}" 最长 ${max} 个字符。`);
  }
  if (!required && trimmed === "") return undefined;
  return trimmed;
}

function readBoolean(args, name, { defaultValue = false } = {}) {
  const value = args[name];
  if (value === undefined || value === null) return defaultValue;
  if (typeof value !== "boolean") throw new ToolArgumentError(`参数 "${name}" 必须是布尔值。`);
  return value;
}

function readInteger(args, name, { defaultValue, min, max } = {}) {
  const value = args[name];
  if (value === undefined || value === null) return defaultValue;
  if (typeof value !== "number" && typeof value !== "string") {
    throw new ToolArgumentError(`参数 "${name}" 必须是整数。`);
  }
  const number = Number(value);
  if (!Number.isInteger(number)) throw new ToolArgumentError(`参数 "${name}" 必须是整数。`);
  if (min !== undefined && number < min) {
    throw new ToolArgumentError(`参数 "${name}" 必须大于等于 ${min}。`);
  }
  if (max !== undefined && number > max) {
    throw new ToolArgumentError(`参数 "${name}" 必须小于等于 ${max}。`);
  }
  return number;
}

function readEnum(args, name, values, { defaultValue, required = false } = {}) {
  const value = readString(args, name, { required });
  if (value === undefined) return defaultValue;
  if (!values.includes(value)) {
    throw new ToolArgumentError(`参数 "${name}" 只能是：${values.join(" / ")}。`);
  }
  return value;
}

function delegateHint(task) {
  if (isTerminalStatus(task.status)) {
    if (task.status === "succeeded") {
      return "任务已完成。读取 result；files_changed 列出检测到的工作区文件变化。";
    }
    return `任务已结束，状态为 ${task.status}。查看 error 与 progress。`;
  }
  return `任务仍在 ${task.status}。用 workbuddy_task_wait 传入 task_id 继续等待；不要紧轮询。`;
}

function waitHint(task) {
  if (isTerminalStatus(task.status)) {
    return task.status === "succeeded"
      ? "任务成功完成。"
      : `任务结束，状态为 ${task.status}。`;
  }
  return "任务仍在运行，继续调用 workbuddy_task_wait。";
}

export function createWorkBuddyTools({ app, readOnly = false } = {}) {
  if (!app) throw new TypeError("createWorkBuddyTools needs the app context.");
  const definitions = [];
  const handlers = new Map();

  function register(definition, handler) {
    definitions.push(definition);
    handlers.set(definition.name, handler);
  }

  async function resolveTarget(accountArg) {
    return await app.accounts.resolve(accountArg);
  }

    register(
    {
      name: "workbuddy_info",
      title: "WorkBuddy 连接器能力",
      description:
        "查看连接器版本、工作区根目录、当前账号、签到调度、子代理模式、shell 是否可用，以及本机是否安装了 WorkBuddy Code CLI。只读，不访问 WorkBuddy 账号接口。委派任务前先调用这个工具确认工作区和可用模式。",
      inputSchema: { type: "object", properties: {}, additionalProperties: false },
      annotations: { title: "连接器能力", readOnlyHint: true, openWorldHint: false },
    },
    async () => {
      const accounts = await app.accounts.listPublic();
      const active = accounts.find((account) => account.active);
      const cli = cliAvailability({
        command: app.config.subagent.cli.command,
        env: app.processEnv ?? process.env,
      });
      return {
        version: VERSION,
        read_only: readOnly,
        accounts: {
          count: accounts.length,
          active_account_id: active?.id ?? null,
          active_account: active ? { id: active.id, name: active.display_name, site: active.site } : null,
        },
        checkin: await automationInfo(app, { readOnly }),
        subagent: {
          default_mode: app.config.subagent.mode,
          default_model: app.config.subagent.model,
          api_tools: app.config.subagent.tools,
          shell_allowed: app.config.subagent.tools.includes("shell"),
          cli_available: cli.installed,
          cli_command: cli.installed ? cli.command : null,
          cli_error: cli.installed ? undefined : cli.error,
          max_concurrent_tasks: app.config.limits.maxConcurrentTasks,
          max_steps: app.config.limits.maxSteps,
          max_task_minutes: app.config.limits.maxTaskMinutes,
        },
        workspace: {
          allowed_roots: [...app.config.workspace.allowedRoots],
          default_workspace: app.config.workspace.default ?? null,
          scratch_workspace: filesFor(app.home).workspaces,
        },
        security: {
          tokens: "WorkBuddy access/refresh tokens are stored only in the connector home (mode 0600).",
          login_links: "Only show login links to the account owner; they are not credentials for this connector.",
        },
      };
    },
  );

  register(
    {
      name: "workbuddy_accounts_list",
      title: "WorkBuddy 账号列表",
      description:
        "列出连接器保存的所有 WorkBuddy 账号及其 id、昵称、站点（国内版 / 国际版）、是否活跃、是否需要重新登录。不访问 WorkBuddy 接口，也不返回 token。",
      inputSchema: { type: "object", properties: {}, additionalProperties: false },
      annotations: { title: "账号列表", readOnlyHint: true, openWorldHint: false },
    },
    async () => {
      const accounts = await app.accounts.listPublic();
      return {
        accounts,
        active_account_id: accounts.find((account) => account.active)?.id ?? null,
        count: accounts.length,
        message:
          accounts.length === 0
            ? "还没有账号。调用 workbuddy_login_start，把返回的 auth_url 展示给用户，在浏览器完成登录。"
            : undefined,
      };
    },
  );

  register(
    {
      name: "workbuddy_login_start",
      title: "开始 WorkBuddy 登录",
      description:
        "生成 WorkBuddy 浏览器授权链接，用来添加一个账号。返回 login_id 和 auth_url；把 auth_url 原样展示给用户本人，请用户在浏览器中登录，然后调用 workbuddy_login_check。可以多次添加不同账号。不要向用户索取密码或 token。",
      inputSchema: {
        type: "object",
        properties: {
          region: {
            type: "string",
            enum: ["cn", "intl"],
            default: "cn",
            description: "cn 国内版（默认）或 intl 国际版。国际版没有每日签到接口。",
          },
          label: {
            type: "string",
            maxLength: 80,
            description: "可选昵称标签，例如“工作号”。不填则使用 WorkBuddy 返回的昵称或账号 id。",
          },
          activate: {
            type: "boolean",
            default: true,
            description: "登录成功后是否设为当前活跃账号，默认 true。",
          },
        },
        additionalProperties: false,
      },
      annotations: { title: "开始登录", readOnlyHint: false, destructiveHint: false, openWorldHint: false },
    },
    async (args) => {
      const region = readEnum(args, "region", ["cn", "intl"], { defaultValue: "cn" });
      const label = readString(args, "label", { defaultValue: undefined, max: 80 });
      const activate = readBoolean(args, "activate", { defaultValue: true });
      const login = await app.login.start({ regionId: region, label: label ?? "", activate });
      return {
        ...login,
        instructions: [
          "把 auth_url 原样展示给用户，让用户在浏览器中完成 WorkBuddy 登录。",
          "登录完成后调用 workbuddy_login_check（传 login_id）等待结果。",
          "如果用户没有收到链接，可重新调用 workbuddy_login_start。",
        ],
      };
    },
  );

  register(
    {
      name: "workbuddy_login_check",
      title: "检查 WorkBuddy 登录",
      description:
        "检查一个正在进行的 WorkBuddy 浏览器登录。传 login_id；可等待最多 50 秒。成功后会保存账号并返回账号 id，不会返回 token。",
      inputSchema: {
        type: "object",
        properties: {
          login_id: {
            type: "string",
            description: "workbuddy_login_start 返回的 login_id。",
          },
          wait_seconds: {
            type: "integer",
            minimum: 0,
            maximum: 50,
            default: 20,
            description: "最多等待多少秒，默认 20；0 表示立即返回当前状态。",
          },
        },
        required: ["login_id"],
        additionalProperties: false,
      },
      annotations: { title: "检查登录", readOnlyHint: false, openWorldHint: false },
    },
    async (args) => {
      const loginId = readString(args, "login_id", { required: true });
      const waitSeconds = readInteger(args, "wait_seconds", {
        defaultValue: 20,
        min: 0,
        max: 50,
      });
      const result = await app.login.check({ loginId, waitSeconds });
      let message;
      if (result.status === "ready") {
        message = "登录成功，账号已保存。可以调用 workbuddy_status 确认状态，或用 workbuddy_account_use 设为活跃账号。";
      } else if (result.status === "waiting") {
        message = "用户还没有完成浏览器登录。继续等待后再次调用 workbuddy_login_check。";
      } else if (result.status === "expired") {
        message = "登录链接已过期，重新调用 workbuddy_login_start。";
      } else if (result.status === "failed") {
        message = "登录失败。把 error 中的原因告诉用户；必要时重新开始登录。";
      }
      return { ...result, message };
    },
  );

  register(
    {
      name: "workbuddy_account_use",
      title: "切换活跃 WorkBuddy 账号",
      description:
        "把连接器当前活跃账号切换为指定账号。之后所有不传 account 的工具调用都会使用它。只在用户明确要求切换时调用；一次性任务也可以直接用 account 参数。",
      inputSchema: {
        type: "object",
        properties: {
          account: {
            type: "string",
            minLength: 1,
            description: "账号 id；也可以传唯一的 label 或昵称。",
          },
        },
        required: ["account"],
        additionalProperties: false,
      },
      annotations: { title: "切换活跃账号", readOnlyHint: false, destructiveHint: false, openWorldHint: false },
    },
    async (args) => {
      const accountRef = readString(args, "account", { required: true });
      const active = await app.accounts.setActive(accountRef);
      return {
        active_account: active,
        message: `当前活跃账号已切换为 ${active.display_name}。`,
      };
    },
  );

  register(
    {
      name: "workbuddy_account_remove",
      title: "删除已保存的 WorkBuddy 账号",
      description:
        "从本连接器删除一个账号的凭据。必须传 confirm=true。不会使 WorkBuddy 远端的登录会话失效，也不会撤销其他设备上的登录；删除后该账号不再参与自动签到和委派。",
      inputSchema: {
        type: "object",
        properties: {
          account: {
            type: "string",
            minLength: 1,
            description: "要删除的账号 id（或唯一的 label / 昵称）。",
          },
          confirm: {
            type: "boolean",
            description: "必须为 true 才会执行删除。",
          },
        },
        required: ["account", "confirm"],
        additionalProperties: false,
      },
      annotations: { title: "删除账号", readOnlyHint: false, destructiveHint: true, openWorldHint: false },
    },
    async (args) => {
      const accountRef = readString(args, "account", { required: true });
      const confirm = readBoolean(args, "confirm", { defaultValue: false });
      if (!confirm) {
        throw new ToolArgumentError(
          "删除账号需要用户明确同意，并传入 confirm=true；请先向用户确认。",
          "CONFIRMATION_REQUIRED",
        );
      }
      const result = await app.accounts.remove(accountRef);
      return {
        removed: result.removed,
        active_account_id: result.active,
        message: "已删除本连接器保存的账号凭据；WorkBuddy 远端会话不受影响。",
      };
    },
  );

  register(
    {
      name: "workbuddy_status",
      title: "WorkBuddy 账号状态",
      description:
        "查询一个或全部账号的实时状态：登录是否有效、剩余积分、今天的签到状态，以及本连接器自动签到账本。只读，不执行签到。默认查询当前活跃账号；传 all=true 查询全部。",
      inputSchema: {
        type: "object",
        properties: {
          account: {
            type: "string",
            description: "账号 id（或唯一的 label / 昵称）；不传且 all 不为 true 时使用当前活跃账号。",
          },
          all: {
            type: "boolean",
            default: false,
            description: "查询全部账号。",
          },
        },
        additionalProperties: false,
      },
      annotations: { title: "账号状态", readOnlyHint: true, openWorldHint: true },
    },
    async (args) => {
      const all = readBoolean(args, "all", { defaultValue: false });
      const accountRef = readString(args, "account", { defaultValue: undefined });
      const today = beijingDayKey(new Date(app.now()));
      let dayLedger = null;
      try {
        dayLedger = await app.checkin.getDay(today);
      } catch (error) {
        dayLedger = { error: errorInfo(error) };
      }
      const targets = all
        ? await app.accounts.listPublic()
        : [await resolveTarget(accountRef)];
      if (targets.length === 0) {
        return {
          checked_at: new Date(app.now()).toISOString(),
          accounts: [],
          automation: await automationInfo(app, { readOnly }),
          message: "没有 WorkBuddy 账号。",
        };
      }
      const results = await Promise.all(
        targets.map(async (account) => {
          const ledgerEntry = dayLedger?.accounts?.[account.id] ?? null;
          return await buildLiveStatus(app, account, ledgerEntry);
        }),
      );
      return {
        checked_at: new Date(app.now()).toISOString(),
        active_account_id: targets.find((account) => account.active)?.id ?? (await app.accounts.activeId()),
        accounts: results,
        automation: await automationInfo(app, { readOnly }),
        today: {
          day: today,
          runs: Array.isArray(dayLedger?.runs) ? dayLedger.runs.length : 0,
        },
      };
    },
  );

  register(
    {
      name: "workbuddy_checkin",
      title: "WorkBuddy 每日签到",
      description:
        "执行国内版 WorkBuddy 的每日签到并查询签到状态进行确认。不传 account 且 all 不为 true 时签到当前活跃账号；all=true 签到全部账号。该工具会修改账号状态，只应在用户要求或自动任务中使用。国际版账号会返回不支持。",
      inputSchema: {
        type: "object",
        properties: {
          account: {
            type: "string",
            description: "账号 id（或唯一的 label / 昵称）；不传时使用当前活跃账号。",
          },
          all: {
            type: "boolean",
            default: false,
            description: "签到全部已保存账号。",
          },
        },
        additionalProperties: false,
      },
      annotations: { title: "每日签到", readOnlyHint: false, destructiveHint: false, openWorldHint: true },
    },
    async (args) => {
      const all = readBoolean(args, "all", { defaultValue: false });
      const accountRef = readString(args, "account", { defaultValue: undefined });
      if (all && accountRef) {
        throw new ToolArgumentError("account 与 all 不能同时指定。");
      }
      let refs = null;
      if (!all) {
        const target = await resolveTarget(accountRef);
        refs = [target.id];
      }
      const summary = await app.checkin.run({
        refs,
        all,
        reason: "manual",
        includeCredits: true,
        skipConfirmed: false,
      });
      return {
        ...summary,
        results: Array.isArray(summary.results)
          ? summary.results.map(compactCheckinResult)
          : summary.results,
      };
    },
  );

  register(
    {
      name: "workbuddy_models",
      title: "WorkBuddy 模型列表",
      description:
        "列出所选 WorkBuddy 账号可用的对话模型（含上下文、输出上限、是否支持图片/工具/思考、积分倍率）。委派任务时可以把返回的模型 id 传给 workbuddy_delegate；也可以用 auto 让 WorkBuddy 自动选择。",
      inputSchema: {
        type: "object",
        properties: {
          account: {
            type: "string",
            description: "账号 id；不传时使用当前活跃账号。",
          },
          refresh: {
            type: "boolean",
            default: false,
            description: "忽略缓存，重新从 WorkBuddy 拉取目录。",
          },
        },
        additionalProperties: false,
      },
      annotations: { title: "模型列表", readOnlyHint: true, openWorldHint: true },
    },
    async (args) => {
      const accountRef = readString(args, "account", { defaultValue: undefined });
      const refresh = readBoolean(args, "refresh", { defaultValue: false });
      const info = await resolveTarget(accountRef);
      const result = await app.client.listModels(info.id, { refresh });
      return {
        ...result,
        account: { id: info.id, name: info.display_name, site: info.site },
        count: Array.isArray(result.models) ? result.models.length : 0,
      };
    },
  );

  register(
    {
      name: "workbuddy_delegate",
      title: "把任务委派给 WorkBuddy",
      description:
        "把自包含任务交给 WorkBuddy 子代理并返回任务 id。默认 api 模式会让 WorkBuddy 模型使用工作区文件工具（配置允许时可选 shell）；mode=cli 会调用本机 WorkBuddy Code CLI，让它使用自己的工具与技能。任务不能反问调用方，必须在 task 里写清目标、输入、验收标准和约束。可用 account 选账号、workspace 选已存在的工作区、model 选模型。任务会消耗所选账号的额度。拿到 task id 后用 workbuddy_task_wait 等待终态。",
      inputSchema: {
        type: "object",
        properties: {
          task: {
            type: "string",
            minLength: 1,
            description: "完整、自包含的任务描述和验收标准。不要包含密码、验证码或 token。",
          },
          account: {
            type: "string",
            description: "账号 id；不传时使用当前活跃账号。",
          },
          mode: {
            type: "string",
            enum: ["api", "cli"],
            description:
              "api = WorkBuddy 模型 + 连接器文件工具；cli = 本机 WorkBuddy Code CLI 真代理。不传使用连接器配置的默认模式。",
          },
          model: {
            type: "string",
            description: "WorkBuddy 模型 id，或 auto。不传使用连接器默认模型。CLI 模式下会传给 --model。",
          },
          workspace: {
            type: "string",
            description:
              "已存在的绝对目录，且在 workbuddy_info 返回的 allowed_workspace_roots 下。不传则使用默认 / scratch 工作区。",
          },
          shell: {
            type: "boolean",
            default: false,
            description:
              "仅 api 模式有效：是否允许这个任务使用 shell。连接器配置 subagent.tools 必须包含 shell，且默认不启用。",
          },
          max_steps: {
            type: "integer",
            minimum: 1,
            description: "api 模式下最大的模型轮数；受连接器 limits.maxSteps 限制。",
          },
          wait_seconds: {
            type: "integer",
            minimum: 0,
            maximum: MAX_WAIT_SECONDS,
            default: 0,
            description: "提交后最多阻塞等待多少秒；0 表示立即返回任务 id。",
          },
        },
        required: ["task"],
        additionalProperties: false,
      },
      annotations: { title: "委派任务", readOnlyHint: false, destructiveHint: false, openWorldHint: true },
    },
    async (args) => {
      if (readOnly) {
        throw new ToolArgumentError("当前为只读模式，不能委派任务。", "READ_ONLY");
      }
      const task = readString(args, "task", { required: true });
      const accountRef = readString(args, "account", { defaultValue: undefined });
      const mode = args.mode === undefined ? undefined : readEnum(args, "mode", ["api", "cli"]);
      const model = readString(args, "model", { defaultValue: undefined });
      const workspace = readString(args, "workspace", { defaultValue: undefined });
      const shell = readBoolean(args, "shell", { defaultValue: false });
      const maxSteps = readInteger(args, "max_steps", {
        defaultValue: undefined,
        min: 1,
        max: app.config.limits.maxSteps,
      });
      const waitSeconds = readInteger(args, "wait_seconds", {
        defaultValue: 0,
        min: 0,
        max: MAX_WAIT_SECONDS,
      });
      const runtime = await app.registry.prepare({ account: accountRef, mode, model });
      if (runtime.kind === "cli" && shell) {
        throw new ToolArgumentError(
          "shell=true 只适用于 api 模式；CLI 模式使用 WorkBuddy Code CLI 自己的工具。",
          "INVALID_ARGUMENT",
        );
      }
      if (runtime.kind === "api" && shell && !runtime.summary.supports_shell) {
        throw new ToolArgumentError(
          "这个连接器没有启用 api 模式的 shell 工具。请在配置的 subagent.tools 中加入 \"shell\" 并重启服务。",
          "SHELL_NOT_AVAILABLE",
        );
      }
      const effectiveShell = runtime.kind === "api" && runtime.summary.supports_shell && shell;
      let snapshot = await app.tasks.submit({
        task,
        provider: runtime.id,
        workspace: workspace ?? null,
        shell: effectiveShell,
        maxSteps,
      });
      if (waitSeconds > 0 && !isTerminalStatus(snapshot.status)) {
        snapshot = await app.tasks.wait(snapshot.id, waitSeconds * 1000);
      }
      return {
        task: snapshot,
        runtime: {
          account_id: runtime.account,
          account_label: runtime.account_label,
          mode: runtime.kind,
          model: runtime.model,
          label: runtime.label,
        },
        hint: delegateHint(snapshot),
      };
    },
  );

  register(
    {
      name: "workbuddy_task_wait",
      title: "等待子代理任务",
      description:
        "最多等待 25 秒，返回子代理任务的当前状态、结果、错误和文件变化。如果仍是 queued 或 running，继续调用，不要紧轮询。",
      inputSchema: {
        type: "object",
        properties: {
          task_id: { type: "string", description: "workbuddy_delegate 返回的 task id。" },
          timeout_seconds: {
            type: "integer",
            minimum: 0,
            maximum: MAX_WAIT_SECONDS,
            default: 20,
            description: "最多等待的秒数，默认 20。",
          },
        },
        required: ["task_id"],
        additionalProperties: false,
      },
      annotations: { title: "等待任务", readOnlyHint: true, openWorldHint: false },
    },
    async (args) => {
      const taskId = readString(args, "task_id", { required: true });
      const timeoutSeconds = readInteger(args, "timeout_seconds", {
        defaultValue: 20,
        min: 0,
        max: MAX_WAIT_SECONDS,
      });
      const snapshot = await app.tasks.wait(taskId, timeoutSeconds * 1000);
      return { task: snapshot, hint: waitHint(snapshot) };
    },
  );

  register(
    {
      name: "workbuddy_task_status",
      title: "子代理任务状态",
      description: "读取一个子代理任务的当前状态、结果、错误、进度和变化文件，不等待。",
      inputSchema: {
        type: "object",
        properties: {
          task_id: { type: "string", description: "workbuddy_delegate 返回的 task id。" },
        },
        required: ["task_id"],
        additionalProperties: false,
      },
      annotations: { title: "任务状态", readOnlyHint: true, openWorldHint: false },
    },
    async (args) => {
      const taskId = readString(args, "task_id", { required: true });
      const snapshot = await app.tasks.get(taskId);
      return { task: snapshot };
    },
  );

  register(
    {
      name: "workbuddy_task_list",
      title: "子代理任务列表",
      description: "列出最近的子代理任务，最新的在前；可以按状态过滤。",
      inputSchema: {
        type: "object",
        properties: {
          status: {
            type: "string",
            enum: ["queued", "running", "succeeded", "failed", "cancelled"],
            description: "只显示该状态的任务。",
          },
          limit: {
            type: "integer",
            minimum: 1,
            maximum: 100,
            default: 20,
            description: "最多返回多少条。",
          },
        },
        additionalProperties: false,
      },
      annotations: { title: "任务列表", readOnlyHint: true, openWorldHint: false },
    },
    async (args) => {
      const status = readString(args, "status", { defaultValue: undefined });
      const limit = readInteger(args, "limit", { defaultValue: 20, min: 1, max: 100 });
      const tasks = await app.tasks.list({ status: status ?? null, limit });
      return { tasks };
    },
  );

  register(
    {
      name: "workbuddy_task_cancel",
      title: "取消子代理任务",
      description:
        "请求取消一个排队中或运行中的子代理任务。运行中的任务可能需要一点时间收尾；之后用 workbuddy_task_wait 或 workbuddy_task_status 确认。已经结束的任务会原样返回。",
      inputSchema: {
        type: "object",
        properties: {
          task_id: { type: "string", description: "workbuddy_delegate 返回的 task id。" },
        },
        required: ["task_id"],
        additionalProperties: false,
      },
      annotations: { title: "取消任务", readOnlyHint: false, destructiveHint: true, openWorldHint: false },
    },
    async (args) => {
      const taskId = readString(args, "task_id", { required: true });
      const snapshot = await app.tasks.cancel(taskId);
      return { task: snapshot, hint: waitHint(snapshot) };
    },
  );

  const activeDefinitions = readOnly
    ? definitions.filter((definition) => !WRITE_TOOL_NAMES.has(definition.name))
    : definitions;
  if (readOnly) {
    for (const name of WRITE_TOOL_NAMES) handlers.delete(name);
  }

  async function callTool(name, rawArgs = {}) {
    const handler = handlers.get(name);
    if (!handler) {
      return failure(
        new ToolArgumentError(`未知或已禁用的工具：${name}`),
        app.redactor,
      );
    }
    try {
      const args = asArgs(rawArgs);
      const output = await handler(args);
      const result = output && Array.isArray(output.content) ? output : success(output);
      if (app.redactor && Array.isArray(result.content)) {
        result.content = result.content.map((block) =>
          block?.type === "text" ? { ...block, text: app.redactor.redact(block.text) } : block,
        );
      }
      return result;
    } catch (error) {
      return failure(error, app.redactor);
    }
  }

  return {
    definitions: activeDefinitions,
    callTool,
    instructions: BASE_INSTRUCTIONS + (readOnly ? READ_ONLY_INSTRUCTIONS : ""),
  };
}

export { success, failure };
