# Codex CLI hook contract (probed 2026-07-28, codex-cli 0.145.0)

The reporter is written against payload shapes recorded from the codex-cli
0.145.0 binary's embedded hook-input JSON Schemas (extracted with a brace
matcher over the strings in the release binary) plus the hooks reference at
developers.openai.com/codex/hooks, cross-checked against real session
rollout files under `~/.codex/sessions`. Codex's hooks are deliberately
payload-compatible with Claude Code's, so this file mostly records the
deltas that matter to a reporter.

## Events and payloads

Schemas embedded in the binary (fields marked * are required):

| Event | Fields |
|---|---|
| SessionStart | cwd*, hook_event_name*, model*, permission_mode*, session_id*, source*, transcript_path* |
| UserPromptSubmit | agent_id?, agent_type?, cwd*, model*, permission_mode*, prompt*, session_id*, transcript_path*, turn_id* |
| PreToolUse / PostToolUse | agent_id?, agent_type?, cwd*, model*, permission_mode*, session_id*, tool_input*, tool_name*, tool_response* (Post only), tool_use_id*, transcript_path*, turn_id* |
| PermissionRequest | agent_id?, agent_type?, cwd*, model*, permission_mode*, session_id*, tool_input*, tool_name*, transcript_path*, turn_id* |
| Stop | cwd*, last_assistant_message*, model*, permission_mode*, session_id*, stop_hook_active*, transcript_path*, turn_id* |
| SubagentStart | agent_id*, agent_type*, cwd*, model*, permission_mode*, session_id*, transcript_path*, turn_id* |
| SubagentStop | agent_id*, agent_transcript_path*, agent_type*, cwd*, model*, ... , stop_hook_active* |
| SessionEnd | cwd*, hook_event_name*, reason*, session_id*, transcript_path* |
| PreCompact / PostCompact | agent_id?, agent_type?, cwd*, model*, session_id*, transcript_path*, trigger*, turn_id* (unused by the reporter) |

Payload arrives as one JSON object on stdin, exactly like Claude Code.

## Deltas from Claude Code that shape this reporter

1. **`model` is required in every payload.** No transcript scanning, no
   model cache — `session_meta` reads it straight off the hook. A
   mid-session model switch reaches the server through the ordinary
   meta-drift refresh.
2. **File edits arrive as `apply_patch`** (docs also accept `Edit`/`Write`
   as matcher aliases). `tool_input` carries the patch text; hunks are
   context-anchored with no line numbers, so edit attention is path-only.
   Paths come from `*** Update|Add|Delete File:` lines.
3. **Reads and searches are shell commands** (`sed -n`, `cat`, `rg`, ...),
   not a Read/Grep tool. cxtools.shell_touches() classifies read/search
   shaped commands and extracts a `sed -n 'A,Bp'` range when there is one.
   Attention.read coverage is inherently thinner than under Claude Code.
4. **`PermissionRequest` replaces `Notification`** as the waiting-on-human
   signal driving task.status "blocked".
5. **Shell `tool_input.command` may be a string or an argv list**; both are
   normalized by cxtools.command_text(). Code-mode sessions wrap commands
   in JS (`tools.exec_command({"cmd": ...})`) inside `custom_tool_call`
   items in the rollout; how they surface to PostToolUse hooks is pending
   live confirmation (see below).
6. **No live content deltas.** GITMAP_LIVE_CONTENT is unsupported: the
   patch text has no anchor line numbers, and content.delta needs them.

## Plugin packaging (differs from the docs' first impression)

- The plugin manifest is `.codex-plugin/plugin.json` and MUST declare
  `"hooks": "./hooks.json"` — a hooks.json at the plugin root is NOT
  auto-discovered (probed: hooks silently don't load without the key).
- A repo doubles as its own marketplace via `.agents/plugins/
  marketplace.json` or `.claude-plugin/marketplace.json` (codex reads
  Claude and Cursor marketplace manifest locations; a bare
  `marketplace.json` at the root is rejected). This repo ships both.
- **Installing a plugin does not trust its hooks.** Until the user runs
  `/hooks` in the Codex TUI and trusts the definitions, Codex silently
  skips them. This is the number-one support answer for "the roster is
  empty": install, then trust.

## Live verification status

Recorded 2026-07-28: `codex exec` runs with the plugin installed confirm
plugin sync and the CodexHooks feature active; hook *execution* requires
the one-time interactive trust step above, which a headless probe cannot
perform (`--dangerously-bypass-hook-trust` exists but the reporter's
install docs must not depend on it). After trusting, re-run
`scripts/probe.py` wired into hooks.json to capture live payloads and
update this file if reality disagrees with the embedded schemas.
