import test from "node:test";
import assert from "node:assert/strict";
import path from "node:path";
import { promises as fs } from "node:fs";
import { diffSnapshots, mergeFileChanges, snapshotWorkspace } from "../src/agent/snapshot.mjs";
import { acquireBridgeLock, LockError } from "../src/runtime/lock.mjs";
import { makeTempDir, cleanup } from "./helpers.mjs";

test("snapshot diff detects added, modified and deleted files while skipping symlinks and ignored dirs", async (t) => {
  const root = await makeTempDir("snapshot-");
  t.after(() => cleanup(root));
  const workspace = path.join(root, "workspace");
  await fs.mkdir(path.join(workspace, "node_modules", "pkg"), { recursive: true });
  await fs.mkdir(path.join(workspace, ".git"), { recursive: true });
  await fs.writeFile(path.join(workspace, "a.txt"), "one");
  await fs.writeFile(path.join(workspace, "b.txt"), "two");
  await fs.writeFile(path.join(workspace, "keep.txt"), "keep");
  await fs.writeFile(path.join(workspace, "node_modules", "pkg", "index.js"), "ignored");
  await fs.writeFile(path.join(workspace, ".git", "config"), "ignored");
  await fs.symlink(path.join(root, "outside.txt"), path.join(workspace, "link.txt"));
  await fs.writeFile(path.join(root, "outside.txt"), "outside");

  const before = await snapshotWorkspace({
    workspace,
    ignoreDirs: ["node_modules", ".git"],
    maxFiles: 100,
  });
  await fs.writeFile(path.join(workspace, "a.txt"), "one changed");
  await fs.writeFile(path.join(workspace, "c.txt"), "three");
  await fs.rm(path.join(workspace, "b.txt"));
  const after = await snapshotWorkspace({
    workspace,
    ignoreDirs: ["node_modules", ".git"],
    maxFiles: 100,
  });
  const diff = diffSnapshots(before, after);
  assert.deepEqual(diff.changes, [
    { path: "a.txt", change: "modified" },
    { path: "b.txt", change: "deleted" },
    { path: "c.txt", change: "added" },
  ]);
  assert.equal(diff.truncated, false);
  assert.equal(after.entries.has("link.txt"), false);
  assert.equal(after.entries.has("node_modules/pkg/index.js"), false);
  assert.equal(after.entries.has(".git/config"), false);

  const merged = mergeFileChanges(diff.changes, [{ path: "c.txt", change: "added" }]);
  assert.equal(merged.changes.length, 3);
});

test("snapshot respects maxFiles and marks truncation", async (t) => {
  const root = await makeTempDir("snapshot-truncate-");
  t.after(() => cleanup(root));
  const workspace = path.join(root, "workspace");
  await fs.mkdir(workspace, { recursive: true });
  for (const name of ["a.txt", "b.txt", "c.txt"]) {
    await fs.writeFile(path.join(workspace, name), name);
  }
  const snapshot = await snapshotWorkspace({ workspace, maxFiles: 2 });
  assert.equal(snapshot.entries.size, 2);
  assert.equal(snapshot.truncated, true);
});

test("bridge lock serializes managers and recovers stale locks", async (t) => {
  const root = await makeTempDir("lock-");
  t.after(() => cleanup(root));
  const home = path.join(root, "home");
  await fs.mkdir(home, { recursive: true });

  const release = await acquireBridgeLock(home);
  assert.ok(await fs.stat(path.join(home, "bridge.lock")));
  await assert.rejects(acquireBridgeLock(home), (error) => error instanceof LockError);
  await release();
  await assert.rejects(fs.stat(path.join(home, "bridge.lock")));

  const again = await acquireBridgeLock(home);
  await again();

  // Simulate a crashed process that left an empty lock file long ago.
  await fs.writeFile(path.join(home, "bridge.lock"), "");
  const old = new Date(Date.now() - 30_000);
  await fs.utimes(path.join(home, "bridge.lock"), old, old);
  const recovered = await acquireBridgeLock(home);
  await recovered();
});
