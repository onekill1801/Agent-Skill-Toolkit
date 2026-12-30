#!/usr/bin/env python3
"""core.pty_session: drive an interactive child behind a pseudo-terminal (ConPTY on Windows)."""

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".claude", "skills", "_runtime"))
from agent_skill_toolkit.core.pty_session import PtySession, clean  # noqa: E402


class PtySessionTest(unittest.TestCase):
    def test_prompt_answer_and_exit(self):
        s = PtySession([sys.executable, "-c", "import sys; x = input('name? '); print('got:' + x[::-1])"])
        try:
            self.assertIsNotNone(s.wait_for(r"name\?", timeout=20), s.text())
            s.send("abc\r")
            self.assertIsNotNone(s.wait_for(r"got:cba", timeout=20), s.text())
            self.assertIsNone(s.wait_for(r"never-printed", timeout=10))   # returns once the child exits
            self.assertEqual(s.exit_code, 0)
        finally:
            s.close()

    def test_kill_on_close(self):
        s = PtySession([sys.executable, "-c", "import time; print('up', flush=True); time.sleep(60)"])
        self.assertIsNotNone(s.wait_for("up", timeout=20))
        self.assertTrue(s.alive())
        s.close()
        self.assertFalse(s.alive())

    def test_clean_strips_ansi_and_osc(self):
        self.assertEqual(clean("\x1b[1mhi\x1b[0m\r\n\x1b]8;;https://x\x1b\\link\x1b]8;;\x1b\\"), "hi\nlink")


if __name__ == "__main__":
    unittest.main()
