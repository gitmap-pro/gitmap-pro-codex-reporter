"""Codex-specific tool-payload parsing: shell command extraction,
apply_patch file paths, and shell-derived read/search attention.

Codex differs from Claude Code in how work reaches the hooks: file edits
arrive as one `apply_patch` tool call (no per-file Edit tool, no
structuredPatch), and file *reads* mostly happen through shell commands
(`sed -n`, `cat`, `rg`) rather than a Read tool. So attention here is
derived from the patch text and from read/search-shaped shell commands.

Pure logic, no I/O, stdlib only — same split as attention.py/outcomes.py.
"""
import re
import shlex

PATCH_FILE_RX = re.compile(
    r"^\*\*\* (?:Update|Add|Delete) File: (.+?)\s*$", re.MULTILINE)

READ_CMDS = ("cat", "sed", "head", "tail", "less", "bat", "nl")
SEARCH_CMDS = ("rg", "grep", "egrep", "fgrep")
READ_FILES_CAP = 4

# sed -n '120,180p' -> [120, 180]; sed -n 120,180p likewise
SED_RANGE_RX = re.compile(r"-n\s+'?(\d+),(\d+)\s*p'?")


def command_text(tool_input):
    """The shell command out of a Bash/shell tool_input, as one string.

    Codex sends `command` as a string or an argv list depending on the
    shell tool flavor; older payloads used `cmd`. Anything else: "".
    """
    ti = tool_input if isinstance(tool_input, dict) else {}
    cmd = ti.get("command", ti.get("cmd"))
    if isinstance(cmd, list):
        return " ".join(str(c) for c in cmd)
    return cmd if isinstance(cmd, str) else ""


def patch_text(tool_input):
    """The patch body out of an apply_patch tool_input (string or dict)."""
    if isinstance(tool_input, str):
        return tool_input
    if isinstance(tool_input, dict):
        for k in ("input", "patch", "content"):
            v = tool_input.get(k)
            if isinstance(v, str):
                return v
    return ""


def patch_paths(text):
    """Files an apply_patch touches, in order, de-duplicated.

    The patch format anchors hunks on context lines, not line numbers, so
    edits derived from it are path-only (no ranges) — a recorded contract
    difference from Claude Code's structuredPatch.
    """
    seen, out = set(), []
    for p in PATCH_FILE_RX.findall(text or ""):
        if p not in seen:
            seen.add(p)
            out.append(p)
    return out


def _words(cmd):
    try:
        return shlex.split(cmd)
    except ValueError:
        return cmd.split()


def shell_touches(cmd):
    """(kind, path_or_None, lines_or_None, pattern_or_None) tuples for a
    shell command that reads or searches the tree; [] when it does neither.

    Only the first command segment's verb is classified — a `sed | head`
    pipeline is still one read. Paths come back as written (relative or
    absolute); the caller repo-relativizes and drops outsiders.
    """
    out = []
    for seg in re.split(r"[;|]|&&|\|\|", cmd or ""):
        words = _words(seg.strip())
        # skip env-var assignments and sudo-ish prefixes
        while words and ("=" in words[0] and not words[0].startswith("-")):
            words = words[1:]
        if not words:
            continue
        verb = words[0].rsplit("/", 1)[-1]
        args = [w for w in words[1:] if not w.startswith("-")]
        if verb in SEARCH_CMDS:
            pattern = args[0] if args else None
            root = args[1] if len(args) > 1 else None
            out.append(("search", root, None, (pattern or "")[:200] or None))
        elif verb in READ_CMDS:
            lines = None
            m = SED_RANGE_RX.search(seg)
            if m:
                a, b = int(m.group(1)), int(m.group(2))
                if b >= a >= 1:
                    lines = [a, b]
            # dotted-basename heuristic: separates file args from counts
            # and flag values without a stat call in the hot hook path.
            # The cost is missing extensionless files (Makefile, LICENSE)
            # — a chosen miss, attention here is best-effort by design.
            files = [a for a in args if "." in a.rsplit("/", 1)[-1]]
            for f in files[:READ_FILES_CAP]:
                out.append(("read", f, lines if len(files) == 1 else None,
                            None))
    return out
