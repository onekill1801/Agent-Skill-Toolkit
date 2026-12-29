#!/usr/bin/env python3
"""agent_runner: tool-call trace from claude stream-json + write-only deny rules (review quarantine attribution)."""

import json
import os
import sys
import tempfile
import unittest
from unittest import mock

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(_ROOT, ".claude", "skills", "auto-dev", "tools"))
import agent_runner as AR  # noqa: E402

RESULT = {"type": "result", "is_error": False, "result": "ok", "usage": {"input_tokens": 1, "output_tokens": 2}}
STREAM = "\n".join(json.dumps(e) for e in [
    {"type": "system", "subtype": "init"},
    {"type": "assistant", "message": {"content": [
        {"type": "text", "text": "looking"},
        {"type": "tool_use", "name": "Bash", "input": {"command": "git diff"}}]}},
    {"type": "assistant", "parent_tool_use_id": "t1", "message": {"content": [
        {"type": "tool_use", "name": "Edit", "input": {"file_path": "/x/a.py"}}]}},
    RESULT])


class TraceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="trace-")
        self.trace = os.path.join(self.tmp, "t.jsonl")

    def lines(self):
        with open(self.trace) as fh:
            return [json.loads(x) for x in fh]

    def test_stream_argv(self):
        a = AR._stream_argv(["claude", "-p", "--output-format", "json", "--model", "m"])
        self.assertEqual(a[a.index("--output-format") + 1], "stream-json")
        self.assertIn("--verbose", a)

    def test_stream_gives_result_and_every_tool_call(self):
        out = AR._claude_stream(STREAM, self.trace, 0)
        m = {}
        self.assertEqual(AR._claude_json(out, m), "ok")
        self.assertEqual(m["tokens_out"], 2)
        rec = self.lines()[0]
        self.assertTrue(rec["complete"])
        self.assertEqual([u["name"] for u in rec["tool_uses"]], ["Bash", "Edit"])   # subagent calls too

    def test_no_result_event_is_incomplete(self):
        AR._claude_stream(STREAM.rsplit("\n", 1)[0], self.trace, 1)
        self.assertFalse(self.lines()[0]["complete"])

    def test_write_only_deny_rules(self):
        with mock.patch.dict(os.environ, {AR.DENY_WRITE_ENV: self.tmp}):
            os.environ.pop(AR.DENY_ENV, None)
            argv = AR._deny_argv("claude", ["claude"])
        rules = argv[argv.index("--disallowedTools") + 1]
        self.assertIn("Edit(", rules)
        self.assertIn("NotebookEdit(", rules)
        self.assertNotIn("Read(", rules)                     # the agent may still read toolkit code
        with mock.patch.dict(os.environ, {AR.DENY_WRITE_ENV: self.tmp}):
            with self.assertRaises(AR.AgentRunError):
                AR._deny_argv("codex", ["codex"])


if __name__ == "__main__":
    unittest.main()
