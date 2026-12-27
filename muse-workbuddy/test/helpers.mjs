import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { normalizeConfig } from "../src/config.mjs";
import { createLogger } from "../src/util/logger.mjs";
import { createRedactor } from "../src/util/redact.mjs";

export const silentLogger = createLogger({ level: "silent" });
export const projectRoot = path.resolve(fileURLToPath(new URL("..", import.meta.url)));

export function tempHome(prefix = "case-") {
  const base = path.join(projectRoot, ".test-home");
  fs.mkdirSync(base, { recursive: true });
  return fs.mkdtempSync(path.join(base, prefix));
}

export function cleanup(target) {
  fs.rmSync(target, { recursive: true, force: true });
}

export function makeConfig({ home, workspace, overrides = {} } = {}) {
  const raw = {
    version: 1,
    server: { host: "127.0.0.1", port: 0 },
    limits: {},
    workspace: {
      allowedRoots: workspace ? [workspace] : [],
      snapshot: true,
    },
    checkin: { auto: true, time: "09:05", retryTime: "20:05", concurrency: 2 },
    subagent: {
      mode: "api",
      model: "auto",
      tools: ["files"],
      cli: { command: "auto", args: [], env: {}, timeoutSeconds: 1800, skipPermissions: true, resultFormat: "json" },
      api: {},
    },
    ...overrides,
  };
  if (!workspace) {
    raw.workspace.allowedRoots = [path.join(home, "workspace")];
    fs.mkdirSync(path.join(home, "workspace"), { recursive: true });
  }
  return normalizeConfig(raw, { bridgeHome: home, osHome: os.tmpdir() });
}

export function jsonResponse(body, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  });
}

export function sseResponse(events, { done = true, status = 200 } = {}) {
  const encoder = new TextEncoder();
  return new Response(
    new ReadableStream({
      start(controller) {
        for (const event of events) {
          controller.enqueue(encoder.encode(event));
        }
        if (done) controller.enqueue(encoder.encode("data: [DONE]\n\n"));
        controller.close();
      },
    }),
    { status, headers: { "content-type": "text/event-stream" } },
  );
}

export function fakeFetch(routes = {}) {
  const calls = [];
  const fetchImpl = async (url, init = {}) => {
    const target = new URL(String(url));
    const method = String(init.method ?? "GET").toUpperCase();
    const body = typeof init.body === "string" ? init.body : init.body ? String(init.body) : "";
    const call = {
      url: target.toString(),
      host: target.host,
      path: target.pathname,
      search: target.search,
      method,
      headers: init.headers ?? {},
      body,
    };
    calls.push(call);
    const route = routes[`${method} ${target.pathname}`] ?? routes[`* ${target.pathname}`] ?? routes[target.pathname];
    if (route === undefined) {
      return jsonResponse({ code: 404, msg: `no route ${method} ${target.pathname}` }, 404);
    }
    const result = typeof route === "function" ? await route(call, calls.length) : route;
    if (result instanceof Response) return result;
    return jsonResponse(result.body ?? result, result.status ?? 200);
  };
  return { fetchImpl, calls };
}

export function makeAccountManager({ home, fetchImpl, now, tokenMaxAgeMs = 0 } = {}) {
  const existing = [];
  return {
    home,
    fetchImpl,
    now,
    existing,
  };
}

export function sequence(values) {
  let index = 0;
  return () => values[Math.min(index++, values.length - 1)];
}

export { createRedactor };
