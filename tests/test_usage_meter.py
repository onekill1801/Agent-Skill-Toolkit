#!/usr/bin/env python3
"""Agent turns record REAL tokens / cost in `usage` (steward §14, S1-M a)."""

import json
import os
import runpy
import sys
import tempfile
import unittest
from unittest import mock

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
runpy.run_path(os.path.join(_ROOT, ".claude", "skills", "_runtime", "bootstrap.py"))["activate"]()
from agent_skill_toolkit.core import store as S  # noqa: E402
from agent_skill_toolkit.workflows.execution import usage as U  # noqa: E402

sys.path.insert(0, os.path.join(_ROOT, ".claude", "skills", "auto-dev", "tools"))
import agent_runner as AR  # noqa: E402

CLAUDE_OUT = json.dumps({"type": "result", "is_error": False, "result": "  the answer  ", "total_cost_usd": 0.0123,
                         "usage": {"input_tokens": 10, "output_tokens": 7, "cache_creation_input_tokens": 100,
                                   "cache_read_input_tokens": 50}})


class MeterTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="meter-")
        mock.patch.dict(os.environ, {"TOOLKIT_STORE": os.path.join(self.tmp, "t.db"), "TOOLKIT_STATE_DIR": self.tmp,
                                     "WORK_DIR": self.tmp}).start()
        os.environ.pop("TOOLKIT_USAGE_TIER", None)

    def tearDown(self):
        mock.patch.stopall()

    def test_claude_json_gives_text_and_meter(self):
        m = {}
        self.assertEqual(AR._claude_json(CLAUDE_OUT, m), "the answer")
        self.assertEqual(m, {"tokens_in": 10, "tokens_out": 7, "tokens_cache": 150, "cost_usd": 0.0123})

    def test_non_json_is_passed_through_unmeasured(self):
        m = {}
        self.assertEqual(AR._claude_json("plain text", m), "plain text")
        self.assertEqual(AR._claude_json('{"other": 1}', m), '{"other": 1}')
        self.assertEqual(m, {})

    def test_is_error_raises_classified(self):
        out = json.dumps({"type": "result", "is_error": True, "result": "Claude AI usage limit reached|1796200000"})
        with self.assertRaises(AR.AgentRunError):
            AR._claude_json(out, {})

    def test_preset_asks_for_json(self):
        self.assertIn("--output-format", AR.CLI_PRESETS["claude"]["argv"])

    def test_turn_settles_tokens_into_usage(self):
        def fake_cli(*a, **k):
            return AR._claude_json(CLAUDE_OUT, k["meter"])
        with mock.patch.object(AR, "_run_cli", side_effect=fake_cli):
            self.assertEqual(AR.run_turn("p", backend="claude", model="sonnet", timeout=60), "the answer")
        with S.Store() as st:
            r = st.db.execute("select tokens_in, tokens_out, tokens_cache, cost_usd from usage where backend=?",
                              (U.AGENT_BACKEND,)).fetchone()
        self.assertEqual(tuple(r), (10, 7, 150, 0.0123))

    def test_unmeasured_turn_stays_null(self):
        with mock.patch.object(AR, "_run_cli", return_value="ok"):
            AR.run_turn("p", backend="claude", model="sonnet", timeout=60)
        with S.Store() as st:
            r = st.db.execute("select tokens_in, cost_usd from usage where backend=?", (U.AGENT_BACKEND,)).fetchone()
        self.assertEqual(tuple(r), (None, None))                 # not measured != 0


if __name__ == "__main__":
    unittest.main()
