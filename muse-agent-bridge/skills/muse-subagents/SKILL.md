---
name: muse-subagents
description: 通过 Muse Agent Bridge 把自包含任务委派给第三方子代理或模型，并等待结果。Use when a task benefits from another model or coding agent, a second opinion, or parallel work.
---

# Muse 子代理桥

你可以通过 MCP 工具把完整任务交给云电脑上的 `muse-agent-bridge`。桥会为任务调用一个第三方 API 模型或本机 CLI agent，并在任务完成后返回结果。每个任务都是一个独立会话；你一次只提交一个自包含任务。

## 什么时候用

- 用户明确要求用子代理、另一个模型、Claude Code / Codex 等 agent 来干活。
- 需要一个第二意见、独立实现或适合并行处理的子任务。
- 当前对话更适合只做编排，把具体实现交给专门的 agent。
- 用户要求某个具体 provider 时。

不要把它当作普通问答工具：它适合可以独立执行并汇报的任务。

## 标准流程

1. 调用 `muse_list_providers`，查看可用 provider、是否 ready、支持的工具，以及 `bridge.allowed_workspace_roots`、`bridge.default_workspace` 等工作区信息。
2. 选择 provider（用户指定则优先；否则选 ready 且合适的）。给 API provider 的 `shell` 默认跟随配置；只读/研究类任务可传 `shell: false`。CLI provider 忽略这个参数。
3. 调用 `muse_delegate` 提交任务。任务必须写清目标、输入、验收标准和约束。要修改已有项目时传一个存在于 `allowed_workspace_roots` 下的绝对 `workspace` 路径；临时任务可以不传，桥会用默认 workspace 或 scratch 目录。
4. 如果返回的任务还没结束，调用 `muse_task_wait`。它最多等 25 秒；仍为 `running` 就再次调用。不要死循环紧轮询，也不要在没有终态时汇报结果。
5. 任务终态后读取 `result`、`files_changed` 和 `error`。如果需要，自己再检查一遍改动；向用户汇报时区分"子代理完成的结果"和"我额外检查的内容"。
6. 完成或取消后不要继续等待。失败时把错误原因和下一步建议告诉用户。

## 工具速查

- `muse_list_providers`：配置的 provider 列表；不会返回 API Key。
- `muse_delegate`：提交任务，参数包括 `task`、`provider`、`workspace`、`shell`、`max_steps`、`wait_seconds`。返回任务 id。
- `muse_task_wait`：等待最多 25 秒，返回任务快照。
- `muse_task_status`：不等待，读取当前状态。
- `muse_task_list`：查看最近任务。
- `muse_task_cancel`：请求取消任务。运行中的任务可能需要一点时间收尾，之后用 wait/status 确认。

## 任务怎么写

好任务应包含：

- 目标：要产出什么。
- 上下文：相关背景、约束、文件或目录。
- 验收：如何判断完成，是否要运行测试。
- 输出：期望最终报告的形式。

不要写：

- "帮我看看" 这类没有验收标准的要求。
- API Key、密码、token 或任何凭据。
- 要求子代理向你提问或等待确认；它无法与用户交互，只能自行决定或报告阻塞。
- 让子代理绕过安全边界、读取凭据目录或执行与任务无关的操作。

如果用户把 API Key 发在聊天里，不要把它放进任务，也不要回显；提醒用户在桥的云电脑上配置 key。

## 示例

```text
muse_list_providers
```

```text
muse_delegate {
  "task": "在 workspace 中创建 hello.txt，内容为 hello，然后读取确认并汇报。",
  "provider": "openai",
  "workspace": "/home/user/project"
}
```

```text
muse_task_wait { "task_id": "task_...", "timeout_seconds": 25 }
```

（仍为 running 就重复 `muse_task_wait`。）

## 结果和异常

- 成功：`status: "succeeded"`，读取 `result`；`files_changed` 是桥检测到的新增/修改/删除文件，可能有截断。
- 失败：`status: "failed"`，读取 `error.message` / `error.code`。`max_steps`、`maxTaskMinutes` 等限制会造成失败，按提示调整。
- 取消：`status: "cancelled"`。
- 没有 provider 或 provider 未 ready：告诉用户需要在桥主机上用 CLI 配置 provider 或补上 API Key，不要在聊天里询问或收集 API Key。
- 如果桥要求你等待更久：单次 wait 最长 25 秒，多轮等待即可。
- 不要把工具调用或中间进度误当成最终结果；只有终态任务的结果才可以汇报。
