#!/usr/bin/env python3
"""Team capability catalog: every skill / command / tool / @bot command it names exists; renders are in sync."""

import os
import sys
import tempfile
import unittest

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(_ROOT, ".claude", "skills", "dev-automation", "tools"))
import capabilities as C  # noqa: E402


class CatalogTest(unittest.TestCase):
    def test_catalog_matches_code(self):
        self.assertEqual(C.check(C.load()), [])

    def test_broken_ref_is_reported(self):
        cat = C.load()
        cat["items"][0]["refs"] = [["tool", "no_such_tool_xyz"], ["board", "no_such_cmd"]]
        probs = C.check(cat)
        self.assertTrue(any("no_such_tool_xyz" in p for p in probs))
        self.assertTrue(any("no_such_cmd" in p for p in probs))

    def test_committed_renders_are_up_to_date(self):
        cat = C.load()
        with open(os.path.join(_ROOT, "docs", "team", "CAPABILITIES.md"), encoding="utf-8") as fh:
            self.assertEqual(fh.read(), C.render_md(cat), "run: python agentkit.py capabilities render")
        with open(os.path.join(_ROOT, "docs", "team", "capabilities.html"), encoding="utf-8") as fh:
            self.assertEqual(fh.read(), C.render_html(cat), "run: python agentkit.py capabilities render")

    def test_html_escapes_text(self):
        cat = C.load()
        cat["items"][0]["what"] = "<script>alert(1)</script>"
        page = C.render_html(cat)
        self.assertNotIn("<script>alert(1)", page)
        self.assertIn("&lt;script&gt;", page)

    def test_render_writes_both_files(self):
        out = tempfile.mkdtemp(prefix="cap-")
        res = C.render(C.load(), out)
        self.assertEqual(len(res["written"]), 2)
        self.assertTrue(all(os.path.getsize(p) > 0 for p in res["written"]))


if __name__ == "__main__":
    unittest.main()
