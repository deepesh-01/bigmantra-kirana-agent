# Claude Agent SDK — verified API surface

Everything here was read off the **installed package**, not from memory or docs:
`claude-agent-sdk==0.2.128`, Python 3.12, via `inspect` / `dataclasses.fields`.
Re-verify before trusting after any dependency bump.

## Authentication

The Python SDK drives the `claude` CLI (v2.1.220 on this machine) as a subprocess, so it
inherits the CLI's credentials. This machine is logged in via the macOS keychain
(`Claude Code-credentials`), so **`ANTHROPIC_API_KEY` is not required locally**. For a headless
deploy there is no keychain and no interactive login — set `ANTHROPIC_API_KEY` there.

## In-process tools — no MCP subprocess

```python
from claude_agent_sdk import tool, create_sdk_mcp_server

@tool("record_stock_receipt", "Receive stock into inventory", {"sku": str, "qty": int})
async def record_stock_receipt(args: dict) -> dict:
    ...
    return {"content": [{"type": "text", "text": json.dumps(result)}]}

kirana_server = create_sdk_mcp_server(name="kirana", version="1.0.0", tools=[record_stock_receipt, ...])
```

Signatures (exact):

- `tool(name: str, description: str, input_schema: type | dict, annotations=None)` — decorator over an
  `async def (args: Any) -> dict`.
- `create_sdk_mcp_server(name: str, version: str = "1.0.0", tools: list[SdkMcpTool] | None = None) -> McpSdkServerConfig`

The server runs **in the same Python process** — tools share the SQLite connection factory and
transaction helpers directly. That is what makes "business rules enforced where the data changes"
literally true: the guard and the `UPDATE` are in the same transaction, in the same process.

Tools registered this way are addressed by the model as `mcp__<server_name>__<tool_name>`, e.g.
`mcp__kirana__record_stock_receipt`. That is the string that goes in `allowed_tools`.

## ClaudeAgentOptions — the fields that matter here

Verified field names (there are ~50; these are the load-bearing ones):

| Field | Use |
|---|---|
| `mcp_servers: dict[str, McpSdkServerConfig \| ...]` | `{"kirana": kirana_server}` |
| `allowed_tools: list[str]` | explicit allow-list of `mcp__kirana__*`; keeps the model off the filesystem |
| `disallowed_tools: list[str]` | belt-and-braces against built-ins |
| `system_prompt: str \| SystemPromptPreset \| SystemPromptFile \| None` | plain `str` — do **not** use the `claude_code` preset; this is a shopkeeper agent, not a coding agent |
| `setting_sources: list[Literal["user","project","local"]] \| None` | **`None`** — otherwise the developer's own `~/.claude` settings and this repo's `CLAUDE.md` leak into the store agent |
| `model: str \| None` | `claude-sonnet-5` (see `KIRANA_AGENT_MODEL`) |
| `max_turns: int \| None` | tool-call iteration ceiling per owner message |
| `can_use_tool: Callable[[str, dict, ToolPermissionContext], Awaitable[PermissionResultAllow \| PermissionResultDeny]]` | programmatic gate; returns `PermissionResultDeny(behavior, message, interrupt)` |
| `permission_mode` | `"default" \| "acceptEdits" \| "plan" \| "bypassPermissions" \| "dontAsk" \| "auto"` |
| `hooks: dict[HookEvent, list[HookMatcher]]` | events include `PreToolUse`, `PostToolUse`, `PostToolUseFailure`, `UserPromptSubmit`, `Stop`, `PreCompact`, `PermissionRequest` |
| `resume: str \| None`, `session_id`, `fork_session`, `session_store` | conversation continuity and `/new` |
| `agents: dict[str, AgentDefinition] \| None` | in-process subagents if we want a reporting specialist |
| `effort: "low"\|"medium"\|"high"\|"xhigh"\|"max"` | per-run reasoning depth |
| `thinking`, `max_thinking_tokens`, `task_budget`, `max_budget_usd` | cost control |
| `cwd`, `env`, `add_dirs`, `sandbox` | process scoping |

`AgentDefinition` fields (camelCase, not snake): `description`, `prompt`, `tools`,
`disallowedTools`, `model`, `skills`, `memory`, `mcpServers`, `initialPrompt`, `maxTurns`,
`background`, `effort`, `permissionMode`.

## The control loop

`ClaudeSDKClient(options=..., transport=None)` is the stateful client. Methods:

```
connect · disconnect · query · receive_messages · receive_response · interrupt · stop_task
set_model · set_permission_mode · get_context_usage · get_mcp_status · get_server_info
reconnect_mcp_server · toggle_mcp_server · rewind_files
```

Per Telegram message: `await client.query(text)` then iterate `client.receive_response()`.
The SDK runs observe → reason → call tool → feed result back → continue internally, chaining as
many tool calls as the turn needs. **We do not write that loop, and we must not fake one** — the
brief's "real control loop" requirement is satisfied by handing orchestration to the model.

`ResultMessage` (terminal message of a turn) carries: `subtype`, `duration_ms`, `duration_api_ms`,
`is_error`, `num_turns`, `session_id`, `stop_reason`, `total_cost_usd`, `usage`, `result`,
`structured_output`, `model_usage`, `permission_denials`, `deferred_tool_use`, `errors`,
`api_error_status`, `uuid`, `terminal_reason`. `session_id` is what we persist per Telegram chat to
resume a conversation; `permission_denials` and `errors` are what we log when a guard fires.

## Consequences for the design

1. **Durable state never lives in the SDK session.** The session is conversation only. Stock, khata,
   bills, prefs are in SQLite. `/new` drops the `session_id`, and nothing else.
2. **Owner preferences are injected per turn**, read from `owner_prefs` at the top of each message —
   not carried in the context window. That is what makes them survive `/new`.
3. **`setting_sources=None` is not optional.** Leaving it unset lets the harness inherit this repo's
   own `CLAUDE.md` and the developer's global instructions, which would be an invisible and
   embarrassing source of behaviour in a graded take-home.
