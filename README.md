# gitmap-pro Codex reporter

Reports Codex CLI agent activity to your [gitmap](https://gitmap.pro) server — the second reference implementation of the gitmap events contract (`docs/EVENTS.md` in the gitmap repo), proving the contract outside Claude Code:

- **Presence** — a live "who is working where" signal (session + subagents, branch, worktree) rendered on your codebase map.
- **Attention** — which files the agent edited (from `apply_patch` calls) and read or searched (derived from read-shaped shell commands), posted as `attention.edit` / `attention.read` / `attention.search` events.
- **Intent & outcomes** — the session's one-line goal from its first real prompt, automatic `task.status` transitions (started / blocked / review / done), test verdicts parsed from test-runner output (`sweep.completed`), and landed commits with diff stats (`vcs.commit`).

Self-contained: Python 3 stdlib only, no pip installs. Hooks never block your session — network happens in a detached fire-and-forget child process, and a local spool absorbs server downtime.

## Install

```bash
codex plugin marketplace add gitmap-pro/gitmap-pro-codex-reporter
codex plugin add gitmap-reporter@gitmap-pro
```

Then the step that trips everyone up: **trust the hooks**. Installing a plugin does not trust its hooks; Codex silently skips them until you review them once. Open the Codex TUI, run `/hooks`, and trust the gitmap-reporter entries. An empty roster after install almost always means this step was skipped.

Configure the server and an `events:write` token (Pro plan) in the environment Codex runs in, for example in your shell profile:

```bash
export GITMAP_SERVER=https://<your-server>
export GITMAP_TOKEN=gm_...
```

Mint a token:

```bash
curl -X POST https://<your-server>/api/account/tokens \
  -H "Cookie: <session>" -d '{"scopes": ["events:write"]}'
```

### Who shows up as "you"

Sessions are labeled with your git identity (`git config user.name` / `user.email`) plus the machine hostname. Set `GITMAP_NAME` to override the display name.

## Privacy

Events carry repo-relative file paths, line numbers, search pattern text, your git name/email, and your machine's hostname — **never file contents**. Free-text capture is limited to search patterns, commit subject lines, and the goal line: the first line of your session's first real prompt, capped at 140 characters. Set `GITMAP_INTENT=0` to keep prompt text off the map entirely (lifecycle statuses still flow, without the goal text).

Commit detection compares `HEAD` against a per-session stamp after commit-shaped shell commands, so only commits made during the session and authored with your git identity are reported. Test verdicts post only when command output has a recognizable summary (pytest, jest/vitest, cargo, go test).

## How it works

Hook processes spool one line per file touch to `~/.cache/gitmap/cx-attention/<session>.jsonl` (a single `O_APPEND` write). On `Stop` (throttled to every 5 min), `SubagentStop`, and `SessionEnd`, a detached child aggregates the spool into per-file rollups and posts them in at most 5 requests. Presence heartbeats ride the first batch. Server down? The spool keeps absorbing; the next flush drains it.

Differences from the Claude Code reporter, forced by the harness (recorded in `docs/probes.md`): edits are path-only (the `apply_patch` format carries no line numbers), reads come from shell-command classification rather than a Read tool, `model` arrives in every hook payload (no transcript scanning), and `PermissionRequest` drives the "blocked" status.

Env overrides (mainly for testing): `GITMAP_SERVER`, `GITMAP_TOKEN`, `GITMAP_NAME`, `GITMAP_MAP` (skip repo→map resolution), `GITMAP_INTENT=0`, `GITMAP_HOOK_DEBUG=1` (log to `~/.cache/gitmap/codex-hook.log`).
