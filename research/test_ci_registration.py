"""Issue #36 step F: the research tests must be part of the repository check that CI runs."""
import os
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
COMMAND = "python3 -m unittest discover -s research -p 'test_*.py'"


def read(*parts):
    with open(os.path.join(ROOT, *parts), encoding="utf-8") as fh:
        return fh.read()


class CiRegistrationTests(unittest.TestCase):
    def test_check_script_runs_research_tests(self):
        lines = [ln.strip() for ln in read("scripts", "check.sh").splitlines()]
        self.assertIn(COMMAND, lines)

    def test_ci_workflow_runs_check_script(self):
        self.assertIn("run: bash scripts/check.sh", read(".github", "workflows", "ci.yml"))


if __name__ == "__main__":
    unittest.main()
