# SPDX-License-Identifier: GPL-3.0-or-later
"""tools/launcher.html lists every option snahost has, and no others.
Run:  python3 -m unittest -v"""
import contextlib
import io
import os
import re
import sys
import unittest

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)

from snahost.__main__ import main                           # noqa: E402


class Launcher(unittest.TestCase):
    def test_every_option(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
            main(["--help"])
        # option lines are indented by two; their help text by more
        real = set(re.findall(r"^  (?:-\w(?: \w+)?, )?(--[\w-]+)",
                              out.getvalue(), re.M))
        with open(os.path.join(ROOT, "tools", "launcher.html"),
                  encoding="utf-8") as f:
            page = set(re.findall(r'\{flag: "(?:-\w, )?(--[\w-]+)"', f.read()))
        self.assertGreater(len(real), 30)
        self.assertEqual(real, page)


if __name__ == "__main__":
    unittest.main()
