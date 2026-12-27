# Connect Muse to the bridge

This page describes how to let Meta's Muse agent call the bridge as an MCP server. It is written for the **consumer Muse** experience and notes Muse Code separately.

> Status note (2026-12): Meta's public help describes Custom Connectors as something you create by asking Muse in chat; credentials live in Muse's Secure Credentials Store. A separate "Add custom connector" menu entry is not consistently documented or available across accounts. Meta does not review custom connectors, and this project is not affiliated with Meta.
>
> References:
> - [Meta Help Center: How Muse works with Connectors](https://www.meta.com/help/artificial-intelligence/1687253048996149/)
> - [Parallel: How to create custom integrations with Meta Muse](https://parallel.ai/ai/articles/meta-muse-custom-integrations)

## What Muse needs

1. A reachable MCP endpoint: `https://<your-bridge-host>/mcp` (use TLS).
2. The bridge bearer token, entered through Muse's secure credential flow—not pasted into the conversation.
3. Permission from your Muse account to create custom connectors. If your account does not have that capability, the same bridge can still be used from Muse Code or any other MCP client.

If the bridge happens to run inside the same Muse cloud computer as Muse and that runtime can reach loopback, `http://127.0.0.1:8787/mcp` may work there. Otherwise expose it over HTTPS (see the README deployment section).

## Ask Muse to create the connector

Open a Muse chat and send a message like this. Replace the URL, and do not include the token:

```text
请为我把一个 MCP 服务接入为 Muse 的自定义连接器（Custom Connector），成功后保存成可复用技能。

名称：muse-subagents
传输：Streamable HTTP
MCP URL：https://bridge.example.com/mcp
认证：Bearer token（静态 token）。需要凭据时请弹出安全凭据输入卡片，我会在卡片里填写。
请在对话中不要向我索要 token，也不要把 token 写进聊天、文件或日志。

连接后请先调用 tools/list，再调用 muse_list_providers 验证连通性。
如果连接成功，请把以下使用方法保存为技能：
- 需要子代理时，先调用 muse_list_providers；
- 然后 muse_delegate 提交完整任务，再用 muse_task_wait 循环等待直到终态；
- 只把终态任务结果当作结果，不要编造；
- 不要在任务文本里放 API Key、密码等机密；
- 需要修改已有项目时，使用 muse_list_providers 返回的 allowed_workspace_roots 里的绝对路径作为 workspace；临时任务可以不传。
```

Muse may ask a few questions:

- **Transport?** Choose Streamable HTTP (not stdio).
- **Auth?** Bearer token or an API-key header named `Authorization`. Our server accepts `Authorization: Bearer <token>`.
- **HTTP server URL?** `https://<host>/mcp`.

When Muse shows its own secure credential input, run `muse-agents token show` on the bridge host and paste the output **only into that secure input**. This token is the bridge's key, not an OpenAI/Anthropic/Google key. Provider API keys never leave the bridge host.

After connecting, a first test prompt can be:

```text
请用子代理在临时工作区创建一个 hello-muse.txt，内容为“hello from muse”，完成后把最终结果和变更文件列给我。
```

This will make a provider call and may consume your provider's quota. A cheaper check is simply "请调用 muse_list_providers 并告诉我有哪些可用 provider".

If Muse asks for OpenAPI rather than an MCP URL, the bridge also serves an OpenAPI document at `https://<host>/openapi.json` (Bearer protected) and a REST API under `/v1`. The MCP endpoint is still the preferred path.

### If the UI or account refuses static-token connectors

- Use the chat-based Custom Connector flow above. It is designed to let the service define its own auth.
- If Muse insists on OAuth sign-in, this bridge's static bearer auth is not compatible with that particular entry point. The bridge does not currently implement OAuth. Use the chat flow, Muse Code, or another MCP client that supports bearer headers.
- The connector menu itself may be rolled out differently by account; absence of a menu entry does not mean custom connectors are unavailable—try the chat flow.

## Using it afterwards

Once the connector is connected and Muse has saved the workflow, ask for delegation in normal language, for example:

- "这个任务请先让子代理查资料，再给我结论。"
- "让 claude-code 子代理在这个项目里修复测试失败。"
- "用便宜的模型做一个初稿，把结果摘要给我。"

Muse calls tools such as `muse_list_providers`, `muse_delegate`, `muse_task_wait`. Long tasks are asynchronous: `muse_delegate` returns a task id, and `muse_task_wait` waits up to 25 seconds per call. Muse should keep calling it until the status is `succeeded`, `failed`, or `cancelled`.

### Skill file

A ready-to-use skill body is in [`skills/muse-subagents/SKILL.md`](../skills/muse-subagents/SKILL.md). If your Muse client lets you install skills from instructions, give it this file's content or tell it to save the equivalent workflow after the connector test.

## Muse Code

Muse Code is the terminal coding agent. It supports Streamable HTTP MCP with explicit headers, which fits this bridge's bearer auth. The settings file is normally at `~/.config/muse/settings.json`. Field names have changed between community reports and versions, so check `muse --help` / your installed docs before editing.

A community-style entry to adapt (verify the current schema and field name, `mcp_servers` vs `mcpServers`, for your version):

```json
{
  "schema_version": 1,
  "mcp_servers": {
    "muse-subagents": {
      "transport": "streamable_http",
      "url": "https://bridge.example.com/mcp",
      "headers": {
        "Authorization": "Bearer REPLACE_WITH_BRIDGE_TOKEN"
      },
      "enabled": true,
      "mode": "optional"
    }
  }
}
```

If a local bridge is running on the same machine, `http://127.0.0.1:8787/mcp` is enough for Muse Code.

## Other MCP clients

Any MCP client that supports Streamable HTTP with a custom Authorization header can use the same endpoint. For subprocess-based clients on the bridge host, run `muse-agents serve --stdio` and configure a stdio command of:

```text
muse-agents serve --stdio
```

Use only one manager per bridge home. Stop `serve --http` before running `serve --stdio` (the lock file enforces this).

## Troubleshooting the Muse connection

- **Muse shows 401/403:** The token may be wrong or truncated. Compare with `muse-agents token show`, and remember that `MUSE_AGENTS_TOKEN` in the bridge's environment overrides the stored token.
- **Muse cannot reach the URL:** Test from outside the host: `curl https://<host>/healthz` should return JSON. Check Cloudflare/Tailscale/Caddy logs and make sure the tunnel targets `http://127.0.0.1:8787`.
- **`tools/list` works but no tools?** The bridge should always list its six MCP tools. If it lists none, check that you connected to `/mcp` and not `/`.
- **`muse_list_providers` shows none:** Add at least one provider on the bridge host, then restart the bridge.
- **Provider shows not ready:** A key env var, secret or file is missing in the **bridge process's** environment. Set it there and restart.
- **Muse's test task fails:** Call `muse_task_status` (or inspect the task) for the provider error. Common causes are an invalid model ID, a base URL that the bridge host cannot reach, insufficient provider quota, or a missing permission for a CLI agent.
- **Long task still running:** Ask Muse to wait again. `muse_task_wait` intentionally returns running status at its timeout. A task can run for up to `limits.maxTaskMinutes` (30 minutes by default).
