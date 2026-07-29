"""Codex tool-payload parsing: command extraction, patch paths, and
shell-derived read/search attention."""
import cxtools


class TestCommandText:
    def test_string_list_and_cmd_key(self):
        assert cxtools.command_text({"command": "ls -la"}) == "ls -la"
        assert cxtools.command_text({"command": ["git", "status"]}) \
            == "git status"
        assert cxtools.command_text({"cmd": "echo hi"}) == "echo hi"
        assert cxtools.command_text({"other": 1}) == ""
        assert cxtools.command_text(None) == ""


class TestPatchParsing:
    PATCH = ("*** Begin Patch\n"
             "*** Update File: src/app.py\n"
             "@@ def greet():\n"
             "-    return \"hello\"\n"
             "+    return \"hi\"\n"
             "*** Add File: src/new.py\n"
             "+X = 1\n"
             "*** Update File: src/app.py\n"
             "@@ other\n"
             "*** End Patch\n")

    def test_patch_text_shapes(self):
        assert cxtools.patch_text(self.PATCH) == self.PATCH
        assert cxtools.patch_text({"input": self.PATCH}) == self.PATCH
        assert cxtools.patch_text({"patch": "x"}) == "x"
        assert cxtools.patch_text({"n": 1}) == ""
        assert cxtools.patch_text(None) == ""

    def test_paths_ordered_deduped(self):
        assert cxtools.patch_paths(self.PATCH) \
            == ["src/app.py", "src/new.py"]
        assert cxtools.patch_paths("") == []


class TestShellTouches:
    def test_sed_read_with_range(self):
        t = cxtools.shell_touches("sed -n '120,180p' src/serve.py")
        assert t == [("read", "src/serve.py", [120, 180], None)]

    def test_cat_multiple_files_no_range(self):
        t = cxtools.shell_touches("cat a.py b.py")
        assert t == [("read", "a.py", None, None),
                     ("read", "b.py", None, None)]

    def test_rg_pattern_and_root(self):
        t = cxtools.shell_touches('rg -n "def main" src')
        assert t == [("search", "src", None, "def main")]
        t = cxtools.shell_touches("grep TODO")
        assert t == [("search", None, None, "TODO")]

    def test_pipeline_segments(self):
        t = cxtools.shell_touches("sed -n '1,50p' x.py | head -5; rg foo")
        assert ("read", "x.py", [1, 50], None) in t
        assert ("search", None, None, "foo") in t

    def test_env_prefix_and_paths(self):
        t = cxtools.shell_touches("LC_ALL=C /bin/cat notes.md")
        assert t == [("read", "notes.md", None, None)]

    def test_non_read_commands_ignored(self):
        assert cxtools.shell_touches("git status && ls -la") == []
        assert cxtools.shell_touches("python -m pytest -q") == []
        assert cxtools.shell_touches("") == []
