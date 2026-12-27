import { AccountManager } from "./workbuddy/accounts.mjs";
import { LoginManager } from "./workbuddy/login.mjs";
import { WorkBuddyClient } from "./workbuddy/client.mjs";
import { CheckinManager } from "./workbuddy/checkin.mjs";
import { CheckinScheduler } from "./workbuddy/scheduler.mjs";
import { WorkBuddyRuntimeRegistry } from "./agent/runtime-registry.mjs";
import { TaskManager } from "./agent/task-manager.mjs";
import { createRedactor } from "./util/redact.mjs";
import { runProcess } from "./runtime/process.mjs";

export async function createApp({
  home,
  config,
  env = process.env,
  logger = null,
  fetchImpl = fetch,
  now = () => Date.now(),
  processEnv = process.env,
  processRunner = runProcess,
  redactor = createRedactor(),
  httpToken = null,
  initTasks = true,
} = {}) {
  if (httpToken) redactor.add(httpToken);
  const accounts = new AccountManager({ home, env, logger, fetchImpl, now, redactor });
  const login = new LoginManager({ accounts, env, fetchImpl, logger, now });
  const client = new WorkBuddyClient({ accounts, fetchImpl, logger, now, redactor });
  const checkin = new CheckinManager({ home, accounts, client, config, now, logger });
  const registry = new WorkBuddyRuntimeRegistry({
    accounts,
    client,
    config,
    logger,
    processEnv,
  });
  let tasks = null;
  if (initTasks) {
    tasks = new TaskManager({
      config,
      bridgeHome: home,
      registry,
      logger,
      processRunner,
      processEnv,
    });
    await tasks.init();
  }
  const scheduler = new CheckinScheduler({ checkin, config: config.checkin, logger, now });
  return {
    home,
    config,
    env,
    processEnv,
    now,
    logger,
    accounts,
    login,
    client,
    checkin,
    scheduler,
    registry,
    tasks,
    redactor,
  };
}
