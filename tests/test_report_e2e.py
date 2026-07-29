"""End-to-end: Codex hook payloads (shapes per docs/probes.md) through
report.py as a real subprocess, exact requests at the stub events API."""
import json
import subprocess
import time

import attention
from conftest import posted_events, run_hook, wait_for

SESS = "cxsess42-full-session-id"


def hook(event, repo, extra=None, agent=None):
    d = {"hook_event_name": event, "session_id": SESS, "cwd": str(repo),
         "model": "gpt-5.6-sol", "permission_mode": "on-request",
         "transcript_path": ""}
    if agent:
        d["agent_id"] = agent
        d["agent_type"] = "reviewer"
    d.update(extra or {})
    return d


def by_type(stub, type_):
    return [e for e in posted_events(stub) if e["type"] == type_]


def shell(repo, command, stdout="", stderr=""):
    return hook("PostToolUse", repo, {
        "tool_name": "Bash", "tool_use_id": "t1", "turn_id": "u1",
        "tool_input": {"command": command},
        "tool_response": {"stdout": stdout, "stderr": stderr}})


def _git(repo, *args):
    subprocess.run(["git", *args], cwd=repo, check=True,
                   capture_output=True)


def spool_of(cache):
    return attention.spool_path(str(cache / "cx-attention"), SESS[:8])


def _stamp_beat(cache, ago=0):
    """Arm (or age) the shell-beat throttle stamp for the test session."""
    cache.mkdir(exist_ok=True)
    (cache / ("cx-beat.%s.json" % SESS[:8])).write_text(
        json.dumps({"at": time.time() - ago}))


PATCH = ("*** Begin Patch\n"
         "*** Update File: src/app.py\n"
         "@@ x\n+y\n"
         "*** End Patch\n")


class TestRegistration:
    def test_session_start_registers_cx_actor_with_model(self, env, repo,
                                                         stub_server):
        run_hook(hook("SessionStart", repo, {"source": "startup"}))
        assert wait_for(lambda: any(
            r["path"].endswith("/actors") for r in stub_server.requests))
        reg = [r for r in stub_server.requests
               if r["path"].endswith("/actors")][0]["body"]
        assert reg["id"] == "cx-cxsess42"
        assert reg["meta"]["harness"] == "codex"
        # model came straight from the payload — no transcript, no cache
        assert reg["meta"]["model"] == "gpt-5.6-sol"
        assert reg["meta"]["branch"] == "work"
        assert reg["meta"]["git_name"] == "Ada Lovelace"
        pres = by_type(stub_server, "presence.working")
        assert pres and pres[0]["value"] == "session started"
        assert pres[0]["corr"] == SESS

    def test_subagent_start_parents_to_root(self, env, repo, stub_server):
        run_hook(hook("SubagentStart", repo, {"turn_id": "u1"},
                      agent="ab12cd34ef"))
        assert wait_for(lambda: any(
            r["path"].endswith("/actors") for r in stub_server.requests))
        reg = [r for r in stub_server.requests
               if r["path"].endswith("/actors")][0]["body"]
        assert reg["id"] == "cx-cxsess42-sub-ab12cd34"
        assert reg["parent"] == "cx-cxsess42"
        assert reg["meta"]["subagent_type"] == "reviewer"


class TestAttention:
    def test_apply_patch_spools_edit_and_beats_presence(self, env, repo,
                                                        stub_server):
        run_hook(hook("PostToolUse", repo, {
            "tool_name": "apply_patch", "tool_use_id": "t1",
            "turn_id": "u1", "tool_input": {"input": PATCH},
            "tool_response": {"ok": True}}))
        out = attention.decode_lines(open(spool_of(env)).read())
        assert out[0]["k"] == "edit" and out[0]["p"] == "src/app.py"
        assert out[0]["l"] is None            # patch hunks carry no lines
        assert wait_for(lambda: len(by_type(stub_server,
                                            "presence.working")))
        assert by_type(stub_server, "presence.working")[0]["value"] \
            == "editing src/app.py"

    def test_shell_read_spools_no_fork(self, env, repo, stub_server):
        _stamp_beat(env)                      # a recent beat exists
        run_hook(shell(repo, "sed -n '1,30p' src/app.py"))
        out = attention.decode_lines(open(spool_of(env)).read())
        assert out[0] == {"t": out[0]["t"], "k": "read", "p": "src/app.py",
                          "l": [1, 30], "tool": "Bash", "agent": ""}
        time.sleep(0.4)
        assert stub_server.requests == []     # spool-only: zero network

    def test_shell_beat_when_throttle_lapsed(self, env, repo, stub_server):
        _stamp_beat(env, ago=300)             # stale: beat is due
        run_hook(shell(repo, "make build 2>&1"))
        assert wait_for(lambda: len(by_type(stub_server,
                                            "presence.working")))
        ev = by_type(stub_server, "presence.working")[0]
        assert ev["value"] == "running make"
        assert ev["payload"]["branch"] == "work"
        # ...and the beat re-armed the throttle: the next call is silent
        n = len(stub_server.requests)
        run_hook(shell(repo, "make build 2>&1"))
        time.sleep(0.4)
        assert len(stub_server.requests) == n

    def test_search_and_outside_paths(self, env, repo, stub_server,
                                      tmp_path):
        _stamp_beat(env)
        run_hook(shell(repo, 'rg -n "greet" src'))
        out = attention.decode_lines(open(spool_of(env)).read())
        assert out[0]["k"] == "search" and out[0]["p"] == "src"
        assert out[0]["pattern"] == "greet"
        run_hook(shell(repo, "cat %s" % (tmp_path / "elsewhere.txt")))
        out = attention.decode_lines(open(spool_of(env)).read())
        assert len(out) == 1                  # outside the repo: skipped


class TestOutcomes:
    def test_prompt_posts_focus_and_started(self, env, repo, stub_server):
        run_hook(hook("UserPromptSubmit", repo,
                      {"prompt": "port the reporter to codex",
                       "turn_id": "u1"}))
        assert wait_for(lambda: len(by_type(stub_server, "task.status")))
        assert by_type(stub_server, "attention.focus")[0]["value"] \
            == "port the reporter to codex"
        st = by_type(stub_server, "task.status")[0]
        assert st["value"] == "started"
        assert st["actor"] == "cx-cxsess42"

    def test_permission_request_means_blocked(self, env, repo,
                                              stub_server):
        run_hook(hook("UserPromptSubmit", repo,
                      {"prompt": "port the reporter to codex",
                       "turn_id": "u1"}))
        assert wait_for(lambda: len(by_type(stub_server, "task.status")))
        run_hook(hook("PermissionRequest", repo, {
            "tool_name": "Bash", "turn_id": "u2",
            "tool_input": {"command": "rm -rf build"}}))
        assert wait_for(
            lambda: len(by_type(stub_server, "task.status")) >= 2)
        assert [e["value"] for e in by_type(stub_server, "task.status")] \
            == ["started", "blocked"]

    def test_tests_and_commit_flow(self, env, repo, stub_server):
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", "seed")
        run_hook(hook("SessionStart", repo, {"source": "startup"}))
        assert wait_for(lambda: any(
            r["path"].endswith("/actors") for r in stub_server.requests))
        run_hook(shell(repo, "python -m pytest -q",
                       stdout="== 7 passed in 0.2s =="))
        assert wait_for(lambda: len(by_type(stub_server,
                                            "sweep.completed")))
        ev = by_type(stub_server, "sweep.completed")[0]
        assert ev["value"] == "pass" and ev["payload"]["passed"] == 7

        (repo / "src" / "app.py").write_text("print('v2')\n")
        _git(repo, "commit", "-q", "-am", "flip it")
        run_hook(shell(repo, "git commit -qam 'flip it'", stdout="done"))
        assert wait_for(lambda: len(by_type(stub_server, "vcs.commit")))
        ev = by_type(stub_server, "vcs.commit")[0]
        assert ev["value"] == "flip it"
        assert ev["payload"]["branch"] == "work"
        # isolated: nothing shares the vcs.commit request
        for r in stub_server.requests:
            if r["method"] == "POST" and r["path"].endswith("/events"):
                types = {e["type"] for e in r["body"].get("events", [])}
                if "vcs.commit" in types:
                    assert types == {"vcs.commit"}

    def test_session_end_done_and_purge(self, env, repo, stub_server):
        run_hook(hook("UserPromptSubmit", repo,
                      {"prompt": "port the reporter to codex",
                       "turn_id": "u1"}))
        assert wait_for(lambda: len(by_type(stub_server, "task.status")))
        run_hook(hook("SessionEnd", repo, {"reason": "exit"}))
        assert wait_for(
            lambda: len(by_type(stub_server, "task.status")) >= 2)
        assert by_type(stub_server, "task.status")[-1]["value"] == "done"
        clears = [e for e in by_type(stub_server, "presence.working")
                  if e.get("ttl") == 0]
        assert clears and clears[0]["value"] == "ended: exit"
        stamp = env / ("cx-status.%s.json" % SESS[:8])
        assert wait_for(lambda: not stamp.exists())


class TestResilience:
    def test_rejected_commit_type_costs_nothing_else(self, env, repo,
                                                     stub_server):
        stub_server.reject_types = {"vcs.commit"}
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", "seed")
        run_hook(hook("SessionStart", repo, {"source": "startup"}))
        assert wait_for(lambda: any(
            r["path"].endswith("/actors") for r in stub_server.requests))
        (repo / "src" / "app.py").write_text("print('v3')\n")
        _git(repo, "commit", "-q", "-am", "wont land")
        run_hook(shell(repo, "git commit -qam x", stdout="ok"))
        assert wait_for(lambda: len(by_type(stub_server, "vcs.commit")))
        n = len(by_type(stub_server, "vcs.commit"))
        time.sleep(0.4)
        assert len(by_type(stub_server, "vcs.commit")) == n   # no retry

    def test_garbage_and_no_server_exit_zero(self, env, repo, monkeypatch,
                                             stub_server):
        import os
        import sys
        from conftest import SCRIPT
        p = subprocess.run([sys.executable, SCRIPT], input=b"not json{",
                           capture_output=True, timeout=10,
                           env=os.environ.copy())
        assert p.returncode == 0
        monkeypatch.delenv("GITMAP_SERVER")
        run_hook(hook("SessionStart", repo, {"source": "startup"}))
        time.sleep(0.3)
        assert stub_server.requests == []
