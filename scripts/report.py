#!/usr/bin/env python3
"""gitmap agent reporter for Codex CLI: hook entrypoint.

A port of gitmap-pro-claude-plugin's report.py to Codex CLI's hooks (which
are payload-compatible with Claude Code's — see docs/probes.md for the
recorded differences). Same architecture:

Parent mode (no argv flag): read the hook payload from stdin, append an
attention touch and/or decide presence, then — only when there is network
work — write a job file and spawn a detached child (`--child <jobfile>`)
before exiting 0. The parent never touches the network; hook latency stays
in single-digit milliseconds for spool-only events.

Child mode (--child): owns all HTTP. Resolves the repo to a map, registers
actors, posts presence, flushed attention batches, and outcome events.
Short timeouts, swallows every error; the Codex session must never feel
the server.

Codex-specific deltas from the Claude Code reporter:
- Actor ids use the `cx-` prefix (EVENTS.md session-tree convention).
- `model` arrives in every hook payload, so there is no transcript
  scanning and no model cache.
- File edits arrive as `apply_patch` (path-only attention; the patch
  format carries no line numbers). Reads/searches are derived from
  read-shaped shell commands (see cxtools.py).
- `PermissionRequest` (not `Notification`) drives task.status "blocked".

Config: GITMAP_SERVER / GITMAP_TOKEN (required), optional GITMAP_MAP,
GITMAP_NAME, GITMAP_INTENT=0, GITMAP_LIVE_CONTENT is not supported (no
edit text in apply_patch hunks' hook payloads yet).
Debug: GITMAP_HOOK_DEBUG=1 logs to ~/.cache/gitmap/codex-hook.log.
"""
import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import attention  # noqa: E402
import cxtools  # noqa: E402
import outcomes  # noqa: E402

CACHE_DIR = os.path.expanduser(os.environ.get("GITMAP_HOOK_CACHE",
                                              "~/.cache/gitmap"))
SPOOL_DIR = os.path.join(CACHE_DIR, "cx-attention")
RESOLVE_TTL_OK = 3600
RESOLVE_TTL_NEG = 900
CONNECT_TIMEOUT = 3.0
PRESENCE_TTL = 300
PRESENCE_TTL_STOP = 120
BEAT_MIN_INTERVAL = 120     # shell-work heartbeat throttle: Codex turns
                            # are shell-heavy, and a long build with no
                            # apply_patch would otherwise lapse the TTL

HARNESS = "codex"
PREFIX = "cx-"

# tool_name values that mean "a shell command ran" / "files were patched".
# Codex documents Bash and apply_patch (with Edit/Write matcher aliases);
# the extra spellings cover the unified-exec and code-mode flavors seen in
# rollouts. Unknown tools simply produce no touches.
SHELL_TOOLS = ("Bash", "shell", "local_shell", "exec", "exec_command",
               "unified_exec")
PATCH_TOOLS = ("apply_patch", "Edit", "Write")


def dlog(msg):
    if os.environ.get("GITMAP_HOOK_DEBUG") != "1":
        return
    try:
        with open(os.path.join(CACHE_DIR, "codex-hook.log"), "a") as f:
            f.write("%.3f %d %s\n" % (time.time(), os.getpid(), msg))
    except OSError:
        pass


def config():
    server = os.environ.get("GITMAP_SERVER", "")
    token = os.environ.get("GITMAP_TOKEN", "")
    return server.rstrip("/"), token


# ---------------------------------------------------------------- git ctx

def _git(cwd, *args):
    try:
        out = subprocess.run(["git", *args], cwd=cwd, capture_output=True,
                             timeout=3, text=True)
        return out.stdout.strip() if out.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def git_ctx(cwd):
    """Cached per-cwd: {toplevel, branch, origin, git_name, git_email}.
    Branch is refreshed when stale (>60s) since it changes mid-session;
    toplevel/origin/identity don't."""
    cache_file = os.path.join(CACHE_DIR, "cx-gitctx.json")
    try:
        cache = json.load(open(cache_file))
    except (OSError, ValueError):
        cache = {}
    ent = cache.get(cwd)
    now = time.time()
    if not ent or now - ent.get("at", 0) > 60:
        toplevel = (ent or {}).get("toplevel") or _git(
            cwd, "rev-parse", "--show-toplevel")
        if not toplevel:
            cache[cwd] = {"toplevel": "", "at": now}
            _write_json(cache_file, cache)
            return cache[cwd]
        ent = {
            "toplevel": toplevel,
            "origin": (ent or {}).get("origin") or _git(
                cwd, "remote", "get-url", "origin"),
            "branch": _git(cwd, "branch", "--show-current"),
            "git_name": (ent or {}).get("git_name") or _git(
                cwd, "config", "user.name"),
            "git_email": (ent or {}).get("git_email") or _git(
                cwd, "config", "user.email"),
            "at": now,
        }
        cache[cwd] = ent
        _write_json(cache_file, cache)
    return ent


def _write_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = "%s.%d" % (path, os.getpid())
    try:
        with open(tmp, "w") as f:
            json.dump(obj, f)
        os.replace(tmp, path)
    except OSError:
        pass


def rel_path(file_path, toplevel):
    """Repo-relative path, or None when outside the repo (skip rule)."""
    if not file_path or not toplevel:
        return None
    fp = os.path.abspath(file_path)
    top = os.path.abspath(toplevel)
    if fp == top:
        return ""
    if not fp.startswith(top + os.sep):
        return None
    return fp[len(top) + 1:].replace(os.sep, "/")


# ------------------------------------------------------------- resolution

def resolve_map(server, token, origin):
    """origin url -> map name via cache, then GET /api/resolve-repo.
    Returns map name, "" (known-negative), or None (can't resolve now)."""
    if os.environ.get("GITMAP_MAP"):
        return os.environ["GITMAP_MAP"]
    if not origin:
        return None
    cache_file = os.path.join(CACHE_DIR, "cx-resolve.json")
    try:
        cache = json.load(open(cache_file))
    except (OSError, ValueError):
        cache = {}
    ent = cache.get(origin)
    now = time.time()
    if ent:
        ttl = RESOLVE_TTL_OK if ent.get("map") else RESOLVE_TTL_NEG
        if now - ent.get("at", 0) < ttl:
            return ent.get("map") or ""
    body = http(server, token, "GET",
                "/api/resolve-repo?url=" + urllib.parse.quote(origin, ""))
    if body is None:
        return None                    # network trouble: don't cache
    mapname = body.get("map") or ""
    cache[origin] = {"map": mapname, "at": now}
    _write_json(cache_file, cache)
    return mapname


def cached_negative(origin):
    """Parent-side fast check: is this repo known-unmapped? (skip spooling)"""
    try:
        ent = json.load(open(os.path.join(CACHE_DIR, "cx-resolve.json"))
                        ).get(origin)
    except (OSError, ValueError, AttributeError):
        return False
    return bool(ent) and not ent.get("map") and (
        time.time() - ent.get("at", 0) < RESOLVE_TTL_NEG)


# ------------------------------------------------------------------ http

def http(server, token, method, path, payload=None):
    """One request. dict on 2xx, {} on empty 2xx, None on any failure.
    401/402/403 negative-cache the whole config (auth_bad stamp)."""
    if not server:
        return None
    if auth_bad():
        return None
    req = urllib.request.Request(
        server + path, method=method,
        data=json.dumps(payload).encode() if payload is not None else None,
        headers={"Content-Type": "application/json",
                 "Authorization": "Bearer " + token} if token else
                {"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=CONNECT_TIMEOUT) as resp:
            body = resp.read()
            return json.loads(body) if body.strip() else {}
    except urllib.error.HTTPError as e:
        dlog("HTTP %s %s -> %d" % (method, path, e.code))
        if e.code in (401, 402, 403):
            _write_json(os.path.join(CACHE_DIR, "cx-auth-bad.json"),
                        {"at": time.time(), "code": e.code})
        return None
    except Exception as e:  # noqa: BLE001 — fire-and-forget by design
        dlog("HTTP %s %s -> %r" % (method, path, e))
        return None


def auth_bad():
    try:
        ent = json.load(open(os.path.join(CACHE_DIR, "cx-auth-bad.json")))
        return time.time() - ent.get("at", 0) < RESOLVE_TTL_NEG
    except (OSError, ValueError):
        return False


# ------------------------------------------------------------ hook parent

def sess8(payload):
    return (payload.get("session_id") or "unknown")[:8]


def actor_id(payload):
    s = PREFIX + sess8(payload)
    if payload.get("agent_id"):
        s += "-sub-" + payload["agent_id"][:8]
    return s


def spool_touch(payload, ctx):
    """Attention touches for one PostToolUse: apply_patch paths become
    edits, read/search-shaped shell commands become reads/searches."""
    name = payload.get("tool_name") or ""
    ti = payload.get("tool_input")
    agent = payload.get("agent_id") or ""
    if name in PATCH_TOOLS:
        for raw in cxtools.patch_paths(cxtools.patch_text(ti)):
            p = rel_path(os.path.join(payload.get("cwd") or "", raw)
                         if not os.path.isabs(raw) else raw,
                         ctx["toplevel"])
            if p is None:
                continue
            attention.append_touch(SPOOL_DIR, sess8(payload),
                                   attention.encode_touch(
                                       "edit", p, None, name, agent))
    elif name in SHELL_TOOLS:
        cwd = payload.get("cwd") or ""
        for kind, raw, lines, pattern in cxtools.shell_touches(
                cxtools.command_text(ti)):
            if raw is None:
                p = rel_path(cwd, ctx["toplevel"])   # repo-wide search
            else:
                p = rel_path(os.path.join(cwd, raw)
                             if not os.path.isabs(raw) else raw,
                             ctx["toplevel"])
            if p is None:
                continue
            attention.append_touch(SPOOL_DIR, sess8(payload),
                                   attention.encode_touch(
                                       kind, p, lines, name, agent,
                                       pattern=pattern))


IDENT_MAX = 120     # cap identity meta fields: an oversized value would
                    # push meta past the server's 2KB limit


def contributor_name(ctx):
    """Display name for the human behind this session; config beats git."""
    return (os.environ.get("GITMAP_NAME") or ctx.get("git_name", ""))[:IDENT_MAX]


def hostname():
    try:
        return socket.gethostname()[:IDENT_MAX]
    except OSError:
        return ""


def worktree_of(ctx):
    return os.path.basename(ctx["toplevel"]) if ctx["toplevel"] else ""


def session_meta(payload, ctx):
    """Full root-actor meta. Unlike Claude Code, every Codex hook payload
    carries `model`, so it goes straight into meta — no transcript scan,
    no model cache. Always sent whole: the server replaces meta wholesale,
    so a partial send would drop worktree/branch/identity."""
    meta = {"harness": HARNESS,
            "branch": ctx.get("branch", ""),
            "worktree": worktree_of(ctx),
            "git_name": contributor_name(ctx),
            "git_email": ctx.get("git_email", "")[:IDENT_MAX],
            "host": hostname(),
            "source": (payload.get("source") or "")[:IDENT_MAX]}
    model = str(payload.get("model") or "")[:IDENT_MAX]
    if model:
        meta["model"] = model
    return meta


# --------------------------------------------------------- meta refresh
# SessionStart registers the root actor, but branch (git checkout) and
# model (mid-session switch) both drift. The child keeps a stamp of the
# last meta it delivered and re-POSTs /actors when either drifts — always
# the whole meta object, never a patch.

def _meta_stamp_path(sess8_):
    return os.path.join(CACHE_DIR, "cx-actor-meta.%s.json" % sess8_)


DRIFT_KEYS = ("branch", "model")


def stamp_meta(sess8_, meta, ok=True):
    _write_json(_meta_stamp_path(sess8_),
                {"meta": meta, "at": time.time(), "ok": bool(ok)})


def refresh_actor_meta(server, token, base, sess8_, actor_name, meta):
    """Re-register the root actor when {branch, model} drifted. No-op (one
    small file read) in the common case."""
    if not meta:
        return
    try:
        last = json.load(open(_meta_stamp_path(sess8_)))
    except (OSError, ValueError):
        last = {}
    if not isinstance(last, dict):
        last = {}
    prev = last.get("meta") if isinstance(last.get("meta"), dict) else {}
    # `source` is only in the SessionStart payload; meta is replaced
    # wholesale, so keep the last value sent for anything the current
    # hook can't see. Never for the drift keys: those are authoritative.
    for k, v in prev.items():
        if k not in DRIFT_KEYS and not meta.get(k):
            meta[k] = v
    if last.get("ok") and all((prev.get(k) or "") == (meta.get(k) or "")
                              for k in DRIFT_KEYS):
        return
    if not last.get("ok", True) and \
            time.time() - last.get("at", 0) < 60:
        return                     # a server that won't take meta: back off
    ok = http(server, token, "POST", base + "/actors",
              {"id": PREFIX + sess8_, "name": actor_name, "kind": "agent",
               "emoji": "🤖", "meta": meta}) is not None
    stamp_meta(sess8_, meta, ok)
    dlog("meta refresh %s ok=%s" % (sess8_, ok))


# ------------------------------------------------------------- outcomes
# Same contract as the Claude Code reporter (codemap#267): goal line +
# task.status transitions + test verdicts + landed commits. State lives in
# small per-session stamp files so each hook process knows what earlier
# ones posted.

FOCUS_TYPE_DEF = {"name": "attention.focus", "kind": "durable",
                  "value_type": "string",
                  "descr": "an agent's stated focus: what it is working on "
                           "at the anchor and why (the value is the note "
                           "text)"}


def _stamp(name, sess8_):
    return os.path.join(CACHE_DIR, "cx-%s.%s.json" % (name, sess8_))


def _load_stamp(name, sess8_):
    try:
        d = json.load(open(_stamp(name, sess8_)))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def intent_enabled():
    """Prompt-derived goal lines are on by default; GITMAP_INTENT=0 keeps
    prompt text off the map entirely (lifecycle statuses still flow)."""
    return os.environ.get("GITMAP_INTENT") != "0"


def _transition(payload, kind):
    """task.status event for this lifecycle moment, or None. Dedupe rides
    the status stamp so repeated hooks post each transition once."""
    s8 = sess8(payload)
    nxt = outcomes.next_status(_load_stamp("status", s8).get("value"), kind)
    if not nxt:
        return None
    _write_json(_stamp("status", s8), {"value": nxt, "at": time.time()})
    ev = {"type": "task.status", "actor": PREFIX + s8, "anchor": {},
          "value": nxt, "corr": (payload.get("session_id") or "")[:120]}
    goal = _load_stamp("intent", s8).get("line", "")
    if goal:
        ev["payload"] = {"subtype": goal}
    return ev


def seed_head(cwd, ctx, sess8_):
    """Remember HEAD per worktree so commit checks only ever report what
    moved during this session."""
    if not ctx.get("toplevel"):
        return
    heads = _load_stamp("head", sess8_)
    if ctx["toplevel"] not in heads:
        heads[ctx["toplevel"]] = _git(cwd, "rev-parse", "HEAD")
        _write_json(_stamp("head", sess8_), heads)


def prompt_events(payload):
    """First real prompt of the session: the goal line + started."""
    evs = []
    s8 = sess8(payload)
    if intent_enabled() and not _load_stamp("intent", s8):
        line = outcomes.intent_line(payload.get("prompt"))
        if line:
            _write_json(_stamp("intent", s8),
                        {"line": line, "at": time.time()})
            evs.append({"type": "attention.focus", "actor": PREFIX + s8,
                        "anchor": {}, "value": line,
                        "corr": (payload.get("session_id") or "")[:120]})
    tr = _transition(payload, "prompt")
    if tr:
        evs.append(tr)
    return evs


def bash_events(payload, ctx):
    """Outcomes visible in one shell call: a PR opened, a test run's
    verdict, a commit that landed. Returns (events, commit_events) —
    vcs.commit rides its own request (an unknown type 400s its whole
    batch on a server that predates it)."""
    cmd = cxtools.command_text(payload.get("tool_input"))
    if not cmd:
        return [], []
    evs, commits = [], []
    corr = (payload.get("session_id") or "")[:120]
    s8 = sess8(payload)
    # gh prints the PR url on success; `--web` finishes in the browser and
    # prints none, a chosen miss — the session->PR join still catches it
    if outcomes.PR_CREATE_RX.search(cmd) and "/pull/" in \
            outcomes.response_text(payload.get("tool_response")):
        tr = _transition(payload, "pr")
        if tr:
            evs.append(tr)
    if outcomes.TEST_CMD_RX.search(cmd):
        verdict = outcomes.parse_test_output(
            outcomes.response_text(payload.get("tool_response")))
        if verdict:
            evs.append({"type": "sweep.completed",
                        "actor": actor_id(payload), "anchor": {},
                        "value": verdict["value"], "corr": corr,
                        "payload": {"subtype": "tests",
                                    "passed": verdict["passed"],
                                    "failed": verdict["failed"],
                                    "command": cmd[:200]}})
    if outcomes.COMMIT_CMD_RX.search(cmd) and ctx.get("toplevel"):
        cwd = payload.get("cwd") or os.getcwd()
        heads = _load_stamp("head", s8)
        prev = heads.get(ctx["toplevel"])
        sha = _git(cwd, "rev-parse", "HEAD")
        if sha and sha != prev:
            # re-read right before writing: two hooks racing both saw the
            # old HEAD, and only the first to stamp may post the commit
            heads = _load_stamp("head", s8)
            if heads.get(ctx["toplevel"]) == sha:
                return evs, commits
            heads[ctx["toplevel"]] = sha
            _write_json(_stamp("head", s8), heads)
            email, subject, files, adds, dels = outcomes.parse_commit_show(
                _git(cwd, "show", "--shortstat", "--format=%ae%x1f%s",
                     "HEAD"))
            # a HEAD that moved to someone else's commit is not this
            # session's outcome
            if prev is not None and (not ctx.get("git_email")
                                     or email == ctx["git_email"]):
                pay = {"sha": sha, "branch": ctx.get("branch", "")}
                if files is not None:
                    pay.update(files=files, adds=adds, dels=dels)
                commits.append({"type": "vcs.commit",
                                "actor": actor_id(payload), "anchor": {},
                                "value": (subject or sha[:8])[:500],
                                "corr": corr, "payload": pay})
    return evs, commits


def presence_job(payload, ctx, event):
    """Build the presence part of a child job, or None. `branch` rides
    every presence event as payload.branch: that drives the server's trail
    branch-transition rows."""
    aid = actor_id(payload)
    base = {"actor": aid, "session": sess8(payload),
            "corr": (payload.get("session_id") or "")[:120],
            "branch": ctx.get("branch", "")}
    worktree = worktree_of(ctx)
    if event == "SessionStart":
        return dict(base, kind="start", ttl=PRESENCE_TTL, path="",
                    vstr="session started",
                    actor_name=worktree or HARNESS)
    if event == "SubagentStart":
        meta = {"harness": HARNESS,
                "subagent_type": payload.get("agent_type") or "",
                "host": hostname()}
        model = str(payload.get("model") or "")[:IDENT_MAX]
        if model:
            meta["model"] = model
        return dict(base, kind="start", ttl=PRESENCE_TTL, path="",
                    vstr="subagent: " + (payload.get("agent_type") or "?"),
                    actor_name=payload.get("agent_type") or "subagent",
                    parent=PREFIX + sess8(payload), meta=meta)
    if event == "PostToolUse":
        name = payload.get("tool_name")
        if name in SHELL_TOOLS:
            # throttled liveness beat for shell-only stretches: fork a
            # child at most every BEAT_MIN_INTERVAL, so the common case
            # (busy shell work between beats) stays spool-only
            last = _load_stamp("beat", sess8(payload)).get("at", 0)
            if time.time() - last < BEAT_MIN_INTERVAL:
                return None
            verb = (cxtools.command_text(payload.get("tool_input")).split()
                    or ["shell"])[0].rsplit("/", 1)[-1]
            return dict(base, kind="beat", ttl=PRESENCE_TTL, path="",
                        vstr="running " + verb[:40])
        if name not in PATCH_TOOLS:
            return None
        paths = cxtools.patch_paths(
            cxtools.patch_text(payload.get("tool_input")))
        p = None
        if paths:
            raw = paths[0]
            p = rel_path(os.path.join(payload.get("cwd") or "", raw)
                         if not os.path.isabs(raw) else raw,
                         ctx["toplevel"])
        if p is None:
            return None
        return dict(base, kind="beat", ttl=PRESENCE_TTL, path=p,
                    vstr="editing " + p)
    if event == "Stop":
        return dict(base, kind="beat", ttl=PRESENCE_TTL_STOP, path="",
                    vstr="idle")
    if event == "SessionEnd":
        reason = payload.get("reason") or ""
        return dict(base, kind="clear", ttl=0, path="",
                    vstr=("ended: " + reason) if reason else "")
    if event == "SubagentStop":
        return dict(base, kind="clear", ttl=0, path="", vstr="")
    return None


def spawn_child(job):
    """Detached fire-and-forget child; parent returns immediately."""
    os.makedirs(SPOOL_DIR, exist_ok=True)
    jobfile = os.path.join(SPOOL_DIR, "job.%d.%d.json"
                           % (os.getpid(), int(time.time() * 1000)))
    with open(jobfile, "w") as f:
        json.dump(job, f)
    subprocess.Popen(
        [sys.executable, os.path.abspath(__file__), "--child", jobfile],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, start_new_session=True,
        env=os.environ.copy())


def parent():
    raw = sys.stdin.read()
    try:
        payload = json.loads(raw) if raw.strip() else {}
    except ValueError:
        return
    event = payload.get("hook_event_name") or ""
    server, token = config()
    if not server:
        return
    cwd = payload.get("cwd") or os.getcwd()
    ctx = git_ctx(cwd)
    if not ctx.get("toplevel"):
        return                                   # not a git repo: skip
    if not os.environ.get("GITMAP_MAP") and cached_negative(
            ctx.get("origin", "")):
        return                                   # known-unmapped repo
    s8 = sess8(payload)

    if event == "PostToolUse":
        spool_touch(payload, ctx)

    outs, commits = [], []
    if event == "UserPromptSubmit":
        outs = prompt_events(payload)
    elif event == "PermissionRequest":
        tr = _transition(payload, "waiting")
        outs = [tr] if tr else []
    elif event == "SessionStart":
        seed_head(cwd, ctx, s8)
    elif event == "SessionEnd":
        tr = _transition(payload, "end")
        outs = [tr] if tr else []
    elif event == "PostToolUse" and \
            payload.get("tool_name") in SHELL_TOOLS:
        outs, commits = bash_events(payload, ctx)

    pres = presence_job(payload, ctx, event)
    if pres and pres.get("kind") in ("start", "beat"):
        # any beat resets the shell-work throttle, whatever triggered it
        _write_json(_stamp("beat", s8), {"at": time.time()})
    do_flush = attention.flush_due(SPOOL_DIR, s8, event)
    if not pres and not do_flush and not outs and not commits:
        return                                   # spool-only: no fork
    spawn_child({"origin": ctx.get("origin", ""), "sess8": s8,
                 "corr": (payload.get("session_id") or "")[:120],
                 "event": event, "presence": pres,
                 "flush": bool(do_flush),
                 "outcomes": outs, "commits": commits,
                 "final": event == "SessionEnd",
                 "meta": session_meta(payload, ctx),
                 "actor_name": worktree_of(ctx) or HARNESS})


# ------------------------------------------------------------- hook child

def purge_session_files(spool, sess8_):
    """Session over: drop its spool and its per-session caches."""
    for p in (spool, spool + ".last-flush", _meta_stamp_path(sess8_),
              _stamp("intent", sess8_), _stamp("status", sess8_),
              _stamp("head", sess8_), _stamp("beat", sess8_)):
        try:
            os.remove(p)
        except OSError:
            pass


def ensure_focus_type(server, token, base, mapname):
    """attention.focus is a per-map custom type; register it before it
    rides a batch (an unknown type 400s the whole batch)."""
    reg_file = os.path.join(CACHE_DIR, "cx-focus-types.json")
    try:
        reg = json.load(open(reg_file))
    except (OSError, ValueError):
        reg = {}
    if not isinstance(reg, dict):
        reg = {}
    if reg.get(mapname):
        return True
    if http(server, token, "POST", base + "/event-types",
            FOCUS_TYPE_DEF) is None:
        return False
    reg[mapname] = time.time()
    _write_json(reg_file, reg)
    return True


def child(jobfile):
    try:
        job = json.load(open(jobfile))
    except (OSError, ValueError):
        return
    finally:
        try:
            os.remove(jobfile)
        except OSError:
            pass
    server, token = config()
    mapname = resolve_map(server, token, job.get("origin", ""))
    s8 = job.get("sess8", "unknown")
    spool = attention.spool_path(SPOOL_DIR, s8)
    if not mapname:
        if mapname == "" and job.get("final"):
            purge_session_files(spool, s8)
        dlog("no map for %s" % job.get("origin", ""))
        return
    base = "/maps/%s" % mapname

    meta = dict(job.get("meta") or {})
    pres = job.get("presence")
    events = []
    root_sent = False
    if pres:
        if pres.get("kind") == "start":
            actor = {"id": pres["actor"], "name": pres.get("actor_name", ""),
                     "kind": "agent", "emoji": "🤖"}
            if pres.get("parent"):
                actor["parent"] = pres["parent"]
            amet = dict(pres.get("meta") or meta)
            if amet:
                actor["meta"] = amet
            if http(server, token, "POST", base + "/actors",
                    actor) is not None and not pres.get("parent"):
                root_sent = True
                stamp_meta(s8, meta)
        ev = {"type": "presence.working", "actor": pres["actor"],
              "anchor": {"path": pres["path"]} if pres["path"] else {},
              "value": pres.get("vstr", ""), "corr": pres.get("corr", ""),
              "ttl": pres["ttl"]}
        if pres.get("branch"):
            ev["payload"] = {"branch": pres["branch"]}
        events.append(ev)
    if not root_sent:
        refresh_actor_meta(server, token, base, s8,
                           job.get("actor_name", ""), meta)

    # intent + status outcomes ride the main batch (original builtins);
    # attention.focus is per-map custom — drop it if registration can't be
    # confirmed rather than 400 the whole batch.
    outs = list(job.get("outcomes") or [])
    if any(e.get("type") == "attention.focus" for e in outs) \
            and not ensure_focus_type(server, token, base, mapname):
        outs = [e for e in outs if e.get("type") != "attention.focus"]
    events.extend(outs)

    leftover = []
    claim_path = None
    agg = []
    touches = []
    if job.get("flush"):
        claim_path = attention.claim(spool)
    if claim_path:
        try:
            with open(claim_path) as f:
                touches = attention.decode_lines(f.read())
        except OSError:
            touches = []
        agg = attention.aggregate(touches, corr=job.get("corr") or s8)
        for e in agg:
            e["actor"] = PREFIX + s8

    batches, dropped = attention.split_batches(events + agg)
    if dropped:
        dropped_keys = {(e["type"], e["anchor"].get("path", ""))
                        for e in dropped}
        leftover = [t for t in touches
                    if (attention.KIND_TO_TYPE[t["k"]], t["p"])
                    in dropped_keys]
        dlog("flush overflow: %d events re-spooled" % len(dropped))
    ok = True
    for body in batches:
        if http(server, token, "POST", base + "/events",
                {"events": body}) is None:
            ok = False
            break

    # vcs.commit is a newer builtin: isolated so a server that predates it
    # rejects only the commit events, never the attention flush.
    commit_evs = job.get("commits") or []
    if commit_evs and ok:
        for body in attention.split_batches(commit_evs, post_max=1)[0]:
            if http(server, token, "POST", base + "/events",
                    {"events": body}) is None:
                dlog("vcs.commit batch rejected: %d dropped" % len(body))
                break

    if claim_path:
        if ok:
            attention.unclaim(claim_path, leftover)
            attention.touch_stamp(SPOOL_DIR, s8)
        else:
            try:
                with open(claim_path) as f:
                    all_lines = attention.decode_lines(f.read())
            except OSError:
                all_lines = []
            if auth_bad():
                attention.unclaim(claim_path, None)   # rejected: drop
                dlog("flush dropped (auth/plan)")
            else:
                attention.unclaim(claim_path, all_lines)  # retry later

    if job.get("final"):
        purge_session_files(spool, s8)
    else:
        attention.enforce_bounds(spool)
        for orphan in attention.sweep(SPOOL_DIR, s8):
            oc = attention.claim(attention.spool_path(SPOOL_DIR, orphan))
            if not oc:
                continue
            with open(oc) as f:
                agg = attention.aggregate(attention.decode_lines(f.read()),
                                          corr=orphan)
            batches, _ = attention.split_batches(agg)
            o_ok = all(http(server, token, "POST", base + "/events",
                            {"events": b}) is not None for b in batches)
            attention.unclaim(oc, None)
            if o_ok:
                try:
                    os.remove(attention.spool_path(SPOOL_DIR, orphan))
                except OSError:
                    pass


def main():
    if len(sys.argv) >= 3 and sys.argv[1] == "--child":
        child(sys.argv[2])
    else:
        parent()


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # noqa: BLE001 — never break the Codex session
        dlog("fatal: %r" % e)
    sys.exit(0)
