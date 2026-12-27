import os from "node:os";
import { runAgentLoop } from "../agent/loop.mjs";
import { buildSubagentSystemPrompt, buildSubagentUserPrompt } from "../agent/prompt.mjs";
import { SecretResolver, makeRedactor } from "../secrets.mjs";
import { ProviderError, ProviderSetupError } from "./errors.mjs";
import { runCliProvider } from "./cli.mjs";
import { createAnthropicSession } from "./anthropic.mjs";
import { createGeminiSession } from "./gemini.mjs";
import { createOpenAISession } from "./openai.mjs";

const SESSION_FACTORIES = {
  openai: createOpenAISession,
  anthropic: createAnthropicSession,
  gemini: createGeminiSession,
};

const TEMPLATE_PATTERN = /\$\{(?:apiKey|secret:|env:)/;

function checkNoControl(value, label, allowNewline = false) {
  if (value.includes("\0")) throw new ProviderError(`${label} contains a NUL character.`);
  if (!allowNewline && (value.includes("\r") || value.includes("\n"))) {
    throw new ProviderError(`${label} contains a line break.`);
  }
}

/**
 * Build provider runtimes and resolve API keys once at startup. A provider with
 * a missing key is marked "not ready" instead of taking the whole bridge down.
 */
export function createProviderRegistry({
  config,
  env = process.env,
  secrets = {},
  bridgeHome,
  osHome = os.homedir(),
  logger = null,
} = {}) {
  const resolver = new SecretResolver({
    env,
    secrets,
    baseDir: bridgeHome,
    osHome,
  });
  const providers = new Map();
  const secretValues = new Set(Object.values(secrets).filter((value) => typeof value === "string"));
  try {
    const serverToken = resolver.resolveServerToken(config.server?.token);
    if (serverToken) secretValues.add(serverToken);
  } catch {
    // A missing HTTP token only blocks HTTP serving; it should not prevent
    // provider setup from being inspected or used in stdio mode.
  }

  for (const raw of config.providers) {
    let apiKey;
    let issue = null;
    const headers = {};
    const envValues = {};
    const templateValues = [];
    try {
      if (raw.apiKey !== undefined) {
        apiKey = resolver.resolveRef(raw.apiKey);
        if (apiKey) {
          checkNoControl(apiKey, `Provider "${raw.id}" API key`, false);
          secretValues.add(apiKey);
        }
      }
      if (raw.kind === "cli") {
        for (const [name, template] of Object.entries(raw.env ?? {})) {
          const value = resolver.resolveTemplate(template, {
            apiKey,
            label: `provider "${raw.id}" env ${name}`,
          });
          checkNoControl(value, `Provider "${raw.id}" env ${name}`, false);
          envValues[name] = value;
          if (TEMPLATE_PATTERN.test(template) && value.length >= 6) {
            templateValues.push(value);
          }
        }
      } else {
        for (const [name, template] of Object.entries(raw.headers ?? {})) {
          const value = resolver.resolveTemplate(template, {
            apiKey,
            label: `provider "${raw.id}" header ${name}`,
          });
          checkNoControl(value, `Provider "${raw.id}" header ${name}`, false);
          headers[name] = value;
          if (TEMPLATE_PATTERN.test(template) && value.length >= 6) {
            templateValues.push(value);
          }
        }
      }
    } catch (error) {
      issue = error.message;
    }

    for (const value of templateValues) secretValues.add(value);

    const ready = issue === null;
    const runtime = {
      id: raw.id,
      label: raw.label,
      kind: raw.kind,
      model: raw.model,
      ready,
      setupIssue: issue,
      maxSteps: raw.maxSteps,
      summary: {
        id: raw.id,
        label: raw.label,
        kind: raw.kind,
        mode: raw.kind === "cli" ? "cli_agent" : "api_agent",
        model: raw.model,
        ready,
        setup_issue: issue,
        tools: raw.kind === "cli" ? [] : [...raw.tools],
        supports_shell: raw.kind !== "cli" && raw.tools.includes("shell"),
        api_key_configured: raw.apiKey !== undefined,
      },
      async run({ task, workspace, toolbox, maxSteps, signal, onEvent, limits, processRunner, processEnv }) {
        if (!ready) {
          throw new ProviderSetupError(`Provider "${raw.id}" is not ready: ${issue}`);
        }
        if (raw.kind === "cli") {
          return await runCliProvider({
            provider: raw,
            task,
            workspace,
            signal,
            processRunner,
            processEnv,
            extraEnv: envValues,
            limits,
          });
        }
        const factory = SESSION_FACTORIES[raw.kind];
        if (!factory) throw new ProviderError(`Unsupported provider kind "${raw.kind}".`);
        const systemPrompt = buildSubagentSystemPrompt({
          workspace,
          toolNames: toolbox.definitions.map((definition) => definition.name),
          filesEnabled: toolbox.filesEnabled,
          shellEnabled: toolbox.shellEnabled,
          providerLabel: raw.label,
          extraInstructions: raw.systemPrompt,
        });
        const session = factory({
          provider: raw,
          apiKey,
          headers,
          systemPrompt,
          userMessage: buildSubagentUserPrompt(task),
          tools: toolbox.definitions,
          signal,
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
    providers.set(raw.id, runtime);
    if (!ready && logger) {
      logger.warn("provider is not ready", { provider: raw.id, issue });
    }
  }

  function select(providerId) {
    let selectedId = providerId;
    if (selectedId === undefined || selectedId === null || selectedId === "") {
      if (config.defaultProvider) {
        selectedId = config.defaultProvider;
      } else if (config.providers.length === 1) {
        selectedId = config.providers[0].id;
      } else {
        const ids = config.providers.map((provider) => provider.id);
        throw new ProviderError(
          ids.length === 0
            ? "No providers are configured. Configure one with the muse-agents CLI first."
            : `A provider must be specified. Configured providers: ${ids.join(", ")}.`,
          "PROVIDER_SELECTION_REQUIRED",
        );
      }
    }
    if (!providers.has(selectedId)) {
      throw new ProviderError(
        `Unknown provider "${selectedId}". Configured providers: ${
          config.providers.map((provider) => provider.id).join(", ") || "(none)"
        }.`,
        "PROVIDER_NOT_FOUND",
      );
    }
    const provider = providers.get(selectedId);
    if (!provider.ready) {
      throw new ProviderSetupError(`Provider "${selectedId}" is not ready: ${provider.setupIssue}`);
    }
    return provider;
  }

  function list() {
    return config.providers.map((provider) => providers.get(provider.id).summary);
  }

  function resolveToken() {
    return resolver.resolveServerToken(config.server?.token);
  }

  const redact = makeRedactor([...secretValues]);

  return {
    providers,
    list,
    select,
    resolveToken,
    redact,
    resolver,
    secretValues: [...secretValues],
  };
}

export { ProviderError, ProviderSetupError };
