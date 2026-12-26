import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.core.targets import match_process


class TestMatchProcess:
    def test_exact_name(self):
        assert match_process("firefox", name="firefox") is True

    def test_case_insensitive(self):
        assert match_process("FIREFOX", name="firefox") is True
        assert match_process("firefox", name="Firefox") is True

    def test_exe_basename(self):
        assert match_process("firefox", exe="/usr/lib/firefox/firefox") is True

    def test_no_substring_matching(self):
        # The old substring logic conflated these; exact matching must not.
        assert match_process("chrome", name="chromedriver") is False
        assert match_process("chromedriver", name="chrome") is False

    def test_first_token_of_name(self):
        assert match_process("myapp", name="myapp --flag") is True

    def test_pid_target(self):
        assert match_process("4321", pid="4321") is True
        assert match_process("4321", pid=4321) is True
        assert match_process("4321", pid="123") is False

    def test_non_numeric_target_never_matches_pid_only(self):
        assert match_process("firefox", pid="123") is False

    def test_empty_target(self):
        assert match_process("", name="firefox") is False
        assert match_process(None, name="firefox") is False

    def test_different_names(self):
        assert match_process("lm-studio", name="lm_studio") is False
