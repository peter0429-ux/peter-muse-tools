import test from "node:test";
import assert from "node:assert/strict";
import path from "node:path";
import { promises as fs } from "node:fs";
import { normalizeConfig } from "../src/config.mjs";
import { resolveTaskWorkspace, WorkspaceError } from "../src/agent/workspaces.mjs";
import { cleanup, makeTempDir } from "./helpers.mjs";

async function setup(t, { defaultToProject = false, allowBridgeHome = false } = {}) {
  const root = await makeTempDir("workspace-");
  t.after(() => cleanup(root));
  const bridgeHome = path.join(root, "bridge");
  const osHome = path.join(root, "home");
  const allowedRoot = path.join(root, "projects");
  const project = path.join(allowedRoot, "project-a");
  const outside = path.join(root, "outside");
  for (const dir of [bridgeHome, osHome, allowedRoot, project, outside, path.join(osHome, ".ssh"), path.join(bridgeHome, "inside")]) {
    await fs.mkdir(dir, { recursive: true });
  }
  await fs.writeFile(path.join(project, "readme.txt"), "project");
  await fs.writeFile(path.join(outside, "secret.txt"), "outside");
  await fs.symlink(outside, path.join(allowedRoot, "outside-link"));
  const allowedRoots = [allowedRoot];
  if (allowBridgeHome) allowedRoots.push(bridgeHome);
  const raw = {
    version: 1,
    server: { token: { secret: "http" } },
    workspace: { allowedRoots },
    providers: [],
  };
  if (defaultToProject) raw.workspace.default = project;
  const config = normalizeConfig(raw, { bridgeHome, osHome });
  return { root, bridgeHome, osHome, allowedRoot, project, outside, config };
}

test("resolves explicit, relative and scratch workspaces", async (t) => {
  const { bridgeHome, allowedRoot, project, osHome, config } = await setup(t);
  const explicit = await resolveTaskWorkspace({
    config,
    bridgeHome,
    taskId: "task_abc",
    requestedWorkspace: project,
    osHome,
  });
  assert.equal(explicit.workspace, await fs.realpath(project));
  assert.equal(explicit.isScratch, false);

  const relative = await resolveTaskWorkspace({
    config,
    bridgeHome,
    taskId: "task_abc",
    requestedWorkspace: "project-a",
    osHome,
  });
  assert.equal(relative.workspace, await fs.realpath(project));

  const scratch = await resolveTaskWorkspace({
    config,
    bridgeHome,
    taskId: "task_scratch",
    osHome,
  });
  assert.equal(scratch.isScratch, true);
  assert.equal(scratch.workspace, path.join(await fs.realpath(bridgeHome), "workspaces", "task_scratch"));
  await fs.access(scratch.workspace);
  assert.equal((await fs.stat(scratch.workspace)).isDirectory(), true);
});

test("rejects workspaces outside allowed roots, missing paths and symlink escapes", async (t) => {
  const { bridgeHome, outside, allowedRoot, osHome, config } = await setup(t);
  await assert.rejects(
    resolveTaskWorkspace({ config, bridgeHome, taskId: "task_a", requestedWorkspace: outside, osHome }),
    (error) => error instanceof WorkspaceError && error.code === "WORKSPACE_NOT_ALLOWED",
  );
  await assert.rejects(
    resolveTaskWorkspace({
      config,
      bridgeHome,
      taskId: "task_a",
      requestedWorkspace: path.join(allowedRoot, "missing"),
      osHome,
    }),
    (error) => error instanceof WorkspaceError && error.code === "WORKSPACE_NOT_FOUND",
  );
  await assert.rejects(
    resolveTaskWorkspace({
      config,
      bridgeHome,
      taskId: "task_a",
      requestedWorkspace: path.join(allowedRoot, "outside-link"),
      osHome,
    }),
    (error) => error instanceof WorkspaceError && error.code === "WORKSPACE_NOT_ALLOWED",
  );
});

test("rejects protected workspaces and bridge data directories", async (t) => {
  const { bridgeHome, osHome, root, config, allowedRoot } = await setup(t);
  const ssh = path.join(osHome, ".ssh");
  const homeConfig = normalizeConfig(
    {
      version: 1,
      workspace: { allowedRoots: [osHome, allowedRoot] },
      providers: [],
    },
    { bridgeHome, osHome },
  );
  await assert.rejects(
    resolveTaskWorkspace({
      config: homeConfig,
      bridgeHome,
      taskId: "task_a",
      requestedWorkspace: ssh,
      osHome,
    }),
    (error) => error instanceof WorkspaceError && error.code === "WORKSPACE_PROTECTED",
  );

  const nested = path.join(bridgeHome, "inside");
  await assert.rejects(
    resolveTaskWorkspace({
      config: {
        ...config,
        workspace: { ...config.workspace, allowedRoots: [...config.workspace.allowedRoots, bridgeHome] },
      },
      bridgeHome,
      taskId: "task_a",
      requestedWorkspace: nested,
      osHome,
    }),
    (error) => error instanceof WorkspaceError && error.code === "WORKSPACE_NOT_ALLOWED",
  );
  assert.ok(root);
});

test("honors workspace.default when no workspace is requested", async (t) => {
  const { bridgeHome, project, osHome, config } = await setup(t, { defaultToProject: true });
  assert.equal(config.workspace.default, project);
  const resolved = await resolveTaskWorkspace({ config, bridgeHome, taskId: "task_a", osHome });
  assert.equal(resolved.workspace, await fs.realpath(project));
  assert.equal(resolved.isScratch, false);
});

test("does not trust a default workspace outside allowed roots", async (t) => {
  const { bridgeHome, outside, osHome, config } = await setup(t);
  const bad = {
    ...config,
    workspace: { ...config.workspace, default: outside },
  };
  await assert.rejects(
    resolveTaskWorkspace({ config: bad, bridgeHome, taskId: "task_a", osHome }),
    (error) => error instanceof WorkspaceError && error.code === "WORKSPACE_NOT_ALLOWED",
  );
});
