import { createHash } from "node:crypto";
import { buildSubagentSystemPrompt, buildSubagentUserPrompt } from "./prompt.mjs";
import { runAgentLoop } from "./loop.mjs";
import { ProviderError } from "./errors.mjs";
import { WorkBuddyChatSession } from "./session.mjs";
import { runWorkBuddyCli, resolveCliCommand } from "./cli-runtime.mjs";
import { AccountError } from "../workbuddy/errors.mjs";

function runtimeIdFor({ accountId, mode, model }) {
  const hash = createHash("sha1")
    .update(`${accountId}\0${mode}\0${model}`)
    .digest("hex")
    .slice(0, 12);
  return `workbuddy_${mode}_${hash}`;
}

/**
 * Small provider registry for the task manager. It creates one runtime per
 * (account, mode, model) combination on demand, so choosing a different account
 * never changes an already queued task's credentials.
 */
export class WorkBuddyRuntimeRegistry {
  constructor({
    accounts,
    client,
    config,
    logger = null,
    processEnv = process.env,
  } = {}) {
    this.accounts = accounts;
    this.client = client;
    this.config = config;
    this.logger = logger;
    this.processEnv = processEnv;
    this.providers = new Map();
    this.redact = (text) => accounts.redactor.redact(String(text ?? ""));
  }

  select(providerId) {
    if (typeof providerId !== "string" || providerId === "") {
      throw new ProviderError(
        "A WorkBuddy account and mode must be chosen before submitting a task.",
        "PROVIDER_REQUIRED",
      );
    }
    const runtime = this.providers.get(providerId);
    if (!runtime) {
      throw new ProviderError(`WorkBuddy runtime not found: ${providerId}.`, "PROVIDER_NOT_FOUND");
    }
    return runtime;
  }

  async prepare({ account = null, mode = null, model = null } = {}) {
    const accountInfo = await this.accounts.resolve(account ?? undefined);
    if (accountInfo.needs_login) {
      throw new AccountError(
        `WorkBuddy account "${accountInfo.display_name}" needs a new browser login. Use workbuddy_login_start.`,
        { code: "ACCOUNT_LOGIN_REQUIRED" },
      );
    }
    const selectedMode = String(mode ?? this.config.subagent.mode).trim().toLowerCase();
    if (!["api", "cli"].includes(selectedMode)) {
      throw new ProviderError('mode must be "api" or "cli".', "INVALID_MODE");
    }
    const selectedModel = String(model ?? this.config.subagent.model ?? "auto").trim() || "auto";
    if (selectedMode === "cli") {
      resolveCliCommand({ command: this.config.subagent.cli.command, env: this.processEnv });
    }
    const id = runtimeIdFor({ accountId: accountInfo.id, mode: selectedMode, model: selectedModel });
    const existing = this.providers.get(id);
    if (existing) return existing;

    const apiTools = selectedMode === "api" ? [...this.config.subagent.tools] : [];
    const label = `WorkBuddy (${accountInfo.display_name}) · ${
      selectedMode === "cli" ? "CLI" : "API"
    }`;
    const runtime = {
      id,
      label,
      kind: selectedMode === "cli" ? "cli" : "api",
      model: selectedModel,
      account: accountInfo.id,
      account_label: accountInfo.display_name,
      maxSteps: null,
      ready: true,
      setupIssue: null,
      summary: {
        id,
        label,
        kind: selectedMode === "cli" ? "cli" : "api",
        mode: selectedMode === "cli" ? "cli_agent" : "api_agent",
        model: selectedModel,
        ready: true,
        setup_issue: null,
        tools: apiTools,
        supports_shell: selectedMode === "api" && apiTools.includes("shell"),
        account: accountInfo.id,
        account_label: accountInfo.display_name,
        site: accountInfo.site,
        region: accountInfo.region,
      },
      run: async ({
        task,
        workspace,
        toolbox,
        maxSteps,
        signal,
        onEvent,
        limits,
        processRunner,
        processEnv,
      }) => {
        if (selectedMode === "cli") {
          return await runWorkBuddyCli({
            accounts: this.accounts,
            accountId: accountInfo.id,
            task,
            workspace,
            model: selectedModel === "auto" ? null : selectedModel,
            config: this.config.subagent.cli,
            signal,
            processRunner,
            processEnv: processEnv ?? this.processEnv,
          });
        }
        const systemPrompt = buildSubagentSystemPrompt({
          workspace,
          toolNames: toolbox.definitions.map((definition) => definition.name),
          filesEnabled: toolbox.filesEnabled,
          shellEnabled: toolbox.shellEnabled,
          providerLabel: `WorkBuddy (${accountInfo.display_name})`,
          extraInstructions: this.config.subagent.systemPrompt,
        });
        const session = new WorkBuddyChatSession({
          client: this.client,
          accountId: accountInfo.id,
          model: selectedModel,
          systemPrompt,
          userMessage: buildSubagentUserPrompt(task),
          tools: toolbox.definitions,
          signal,
          api: this.config.subagent.api,
        });
        return await runAgentLoop({
          session,
          toolbox,
          maxSteps,
          signal,
          limits,
          onEvent,
        });
      },
    };
    this.providers.set(id, runtime);
    return runtime;
  }

  async prepareAndSelect(options = {}) {
    const runtime = await this.prepare(options);
    return runtime;
  }
}

export { runtimeIdFor };
