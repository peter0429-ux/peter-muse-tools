import test from "node:test";
import assert from "node:assert/strict";
import path from "node:path";
import { promises as fs } from "node:fs";
import { createToolBox, ToolError } from "../src/agent/files.mjs";
import { cleanup, makeConfig, makeTempDir, silentLogger } from "./helpers.mjs";

async function makeBox(t, { limits = {}, osHome, bridgeHome, setup, filesEnabled = true, shellEnabled = false, processRunner, processEnv } = {}) {
  const root = await makeTempDir("files-");
  t.after(async () => {
    await cleanup(root);
  });
  const workspace = path.join(root, "workspace");
  await fs.mkdir(workspace, { recursive: true });
  const home = osHome ?? path.join(root, "home");
  const dataHome = bridgeHome ?? path.join(root, "bridge");
  await fs.mkdir(home, { recursive: true });
  await fs.mkdir(dataHome, { recursive: true });
  if (setup) await setup({ root, workspace, home, dataHome });
  const config = makeConfig({ bridgeHome: dataHome, workspace, limits });
  const box = await createToolBox({
    workspace,
    limits: config.limits,
    ignoreDirs: config.workspace.ignoreDirs,
    denyPaths: config.workspace.denyPaths,
    bridgeHome: dataHome,
    osHome: home,
    filesEnabled,
    shellEnabled,
    processRunner,
    processEnv,
  });
  return { root, workspace, home, dataHome, box, config };
}

function expectToolError(code) {
  return (error) => {
    assert.ok(error instanceof ToolError, `expected ToolError, got ${error?.name}: ${error?.message}`);
    assert.equal(error.code, code);
    return true;
  };
}

test("write, read, search, replace, list and delete files", async (t) => {
  const { workspace, box } = await makeBox(t);
  const write = await box.execute("write_file", {
    path: "src/hello.txt",
    content: "alpha\nbeta\nbeta\n",
  });
  assert.equal(JSON.parse(write).action, "created");
  assert.equal(await fs.readFile(path.join(workspace, "src/hello.txt"), "utf8"), "alpha\nbeta\nbeta\n");

  const read = JSON.parse(await box.execute("read_file", { path: "src/hello.txt", start_line: 2, end_line: 3 }));
  assert.equal(read.start_line, 2);
  assert.equal(read.end_line, 3);
  assert.equal(read.total_lines, 3);
  assert.match(read.content, /2 \| beta/);

  const search = JSON.parse(await box.execute("search_files", { query: "ALPHA" }));
  assert.equal(search.matches.length, 1);
  assert.equal(search.matches[0].path, "src/hello.txt");
  assert.equal(search.matches[0].line, 1);

  await assert.rejects(
    box.execute("replace_in_file", { path: "src/hello.txt", old_text: "beta", new_text: "gamma" }),
    expectToolError("AMBIGUOUS_REPLACEMENT"),
  );
  await box.execute("replace_in_file", {
    path: "src/hello.txt",
    old_text: "beta",
    new_text: "gamma",
    replace_all: true,
  });
  const afterReplace = JSON.parse(await box.execute("read_file", { path: "src/hello.txt" }));
  assert.match(afterReplace.content, /gamma/);
  assert.doesNotMatch(afterReplace.content, /beta/);

  await box.execute("write_file", { path: "src/nested/deep.txt", content: "deep" });
  const listing = JSON.parse(await box.execute("list_files", { path: ".", depth: 3 }));
  assert.ok(listing.entries.includes("src/"));
  assert.ok(listing.entries.includes("src/hello.txt"));
  assert.ok(listing.entries.includes("src/nested/deep.txt"));

  await box.execute("delete_file", { path: "src/nested/deep.txt" });
  await assert.rejects(fs.access(path.join(workspace, "src/nested/deep.txt")));
  const changes = new Map(box.getChangedFiles().map((item) => [item.path, item.change]));
  assert.equal(changes.get("src/hello.txt"), "modified");
  assert.equal(changes.get("src/nested/deep.txt"), "deleted");
});

test("blocks traversal, escaping symlinks and .git metadata", async (t) => {
  const { root, workspace, box } = await makeBox(t, {
    setup: async ({ root: tempRoot, workspace: ws }) => {
      await fs.writeFile(path.join(tempRoot, "outside.txt"), "outside");
      await fs.mkdir(path.join(tempRoot, "outside-dir"), { recursive: true });
      await fs.writeFile(path.join(tempRoot, "outside-dir", "secret.txt"), "secret");
      await fs.symlink(path.join(tempRoot, "outside.txt"), path.join(ws, "escape.txt"));
      await fs.symlink(path.join(tempRoot, "outside-dir"), path.join(ws, "escape-dir"));
      await fs.writeFile(path.join(ws, ".gitignore"), "node_modules\n");
      await fs.mkdir(path.join(ws, ".git"), { recursive: true });
      await fs.writeFile(path.join(ws, ".git", "config"), "[core]\n");
    },
  });

  await assert.rejects(
    box.execute("write_file", { path: "../outside2.txt", content: "nope" }),
    expectToolError("PATH_ESCAPE"),
  );
  await assert.rejects(
    box.execute("write_file", { path: path.join(root, "outside2.txt"), content: "nope" }),
    expectToolError("PATH_ESCAPE"),
  );
  await assert.rejects(box.execute("read_file", { path: "escape.txt" }), expectToolError("SYMLINK_NOT_ALLOWED"));
  await assert.rejects(
    box.execute("write_file", { path: "escape-dir/created.txt", content: "nope" }),
    expectToolError("PATH_ESCAPE"),
  );
  await assert.rejects(
    box.execute("write_file", { path: ".git/hooks/pre-commit", content: "echo hi" }),
    expectToolError("GIT_PROTECTED"),
  );
  await assert.rejects(
    box.execute("delete_file", { path: ".git/config" }),
    expectToolError("GIT_PROTECTED"),
  );
  await assert.rejects(fs.access(path.join(root, "outside2.txt")));
  await assert.rejects(fs.access(path.join(root, "outside-dir", "created.txt")));
});

test("protects credential paths and bridge data even under a broad workspace", async (t) => {
  const { home, box } = await makeBox(t, {
    setup: async ({ home: osHome }) => {
      await fs.mkdir(path.join(osHome, ".ssh"), { recursive: true });
      await fs.writeFile(path.join(osHome, ".ssh", "id_rsa"), "private key");
      await fs.writeFile(path.join(osHome, "ok.txt"), "ok");
    },
  });
  const nestedBridgeHome = path.join(home, ".bridge-data");
  await fs.mkdir(nestedBridgeHome, { recursive: true });
  await fs.writeFile(path.join(nestedBridgeHome, "secrets.json"), "{}");
  // The workspace is the OS home here, so ordinary files work while sensitive
  // locations and the bridge's own data remain blocked.
  const boxForHome = await createToolBox({
    workspace: home,
    limits: box.limits,
    ignoreDirs: [],
    denyPaths: [],
    bridgeHome: nestedBridgeHome,
    osHome: home,
    filesEnabled: true,
    shellEnabled: false,
  });
  assert.match(JSON.parse(await boxForHome.execute("read_file", { path: "ok.txt" })).content, /ok/);
  await assert.rejects(
    boxForHome.execute("read_file", { path: ".ssh/id_rsa" }),
    expectToolError("PATH_PROTECTED"),
  );
  await assert.rejects(
    boxForHome.execute("read_file", { path: ".bridge-data/secrets.json" }),
    expectToolError("PATH_PROTECTED"),
  );
});

test("rejects binary files and enforces read/write limits", async (t) => {
  const { workspace, box, config } = await makeBox(t, { limits: { maxReadBytes: 1024, maxWriteBytes: 1024 } });
  await fs.writeFile(path.join(workspace, "binary.bin"), Buffer.from([0, 1, 2, 255]));
  await fs.writeFile(path.join(workspace, "large.txt"), "x".repeat(2048));
  await assert.rejects(box.execute("read_file", { path: "binary.bin" }), expectToolError("BINARY_FILE"));
  await assert.rejects(box.execute("read_file", { path: "large.txt" }), expectToolError("FILE_TOO_LARGE"));
  await assert.rejects(
    box.execute("write_file", { path: "too-big.txt", content: "y".repeat(config.limits.maxWriteBytes + 1) }),
    expectToolError("CONTENT_TOO_LARGE"),
  );
});

test("shell tool is opt-in and receives a filtered environment", async (t) => {
  const calls = [];
  const { workspace, box, config } = await makeBox(t, {
    shellEnabled: true,
    processEnv: {
      PATH: "/usr/bin:/bin",
      HOME: "/home/service",
      MUSE_AGENTS_TOKEN: "mab_should_not_leak",
      OPENAI_API_KEY: "sk-should-not-leak",
      LANG: "en_US.UTF-8",
    },
    processRunner: async (options) => {
      calls.push(options);
      return {
        code: 0,
        signal: null,
        stdout: "ok",
        stderr: "",
        stdoutTruncated: false,
        stderrTruncated: false,
        timedOut: false,
        aborted: false,
        durationMs: 5,
      };
    },
  });
  const result = JSON.parse(await box.execute("run_command", { command: "printf ok" }));
  assert.equal(result.exit_code, 0);
  assert.equal(calls.length, 1);
  assert.equal(calls[0].cwd, workspace);
  assert.notEqual(calls[0].env.HOME, "/home/service");
  assert.equal(calls[0].env.MUSE_AGENTS_TOKEN, undefined);
  assert.equal(calls[0].env.OPENAI_API_KEY, undefined);
  assert.equal(calls[0].env.TERM, "dumb");
  assert.equal(calls[0].env.PATH, "/usr/bin:/bin");

  const noShell = await createToolBox({
    workspace,
    limits: config.limits,
    ignoreDirs: [],
    denyPaths: [],
    bridgeHome: path.join(workspace, "..", "bridge"),
    osHome: path.join(workspace, "..", "home"),
    filesEnabled: true,
    shellEnabled: false,
    processRunner: async () => {
      throw new Error("must not run");
    },
    processEnv: {},
  });
  assert.ok(noShell.definitions.some((definition) => definition.name === "read_file"));
  assert.ok(!noShell.definitions.some((definition) => definition.name === "run_command"));
});
