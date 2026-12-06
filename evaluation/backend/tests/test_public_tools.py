"""Offline checks of the published command entry points and final ranking rule."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from evaluation_tools import rank_reports


def report(name, successes):
    return {"team_name": name, "cases": [
        {"case_id": str(i), "difficulty": level,
         "status": "succeeded" if i in successes else "failed"}
        for i, level in enumerate(("easy", "medium", "hard", "medium"))]}


class PublicToolsTests(unittest.TestCase):
    def test_validator_module_exposes_the_real_cli(self):
        completed = subprocess.run([sys.executable, "-m", "build_case", "--help"],
                                   cwd=Path(__file__).resolve().parents[2],
                                   capture_output=True, text=True)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("--patch", completed.stdout)
        self.assertIn("--input", completed.stdout)

    def test_score_uses_difficulty_and_shared_rank_without_efficiency_tiebreak(self):
        a, b, c = report("A", {0, 2}), report("B", {1, 3}), report("C", {0})
        a.update(token_count=99999, elapsed_seconds=999)
        b.update(token_count=1, elapsed_seconds=1)
        rows = rank_reports([a, b, c], expected_cases=4)
        self.assertEqual([(r["weighted_score"], r["rank"]) for r in rows], [(6, 1), (6, 1), (1, 3)])
        self.assertEqual(rows[0]["max_score"], 12)
        self.assertEqual(rows[0]["pass_rate"], 0.5)

    def test_pending_infrastructure_and_mismatched_inventories_are_not_final_scores(self):
        a, b = report("A", {0}), report("B", {0})
        b["cases"][0]["status"] = "infrastructure_error"
        with self.assertRaises(ValueError):
            rank_reports([a, b], expected_cases=4)
        b = report("B", {0})
        b["cases"][0]["difficulty"] = "hard"
        with self.assertRaises(ValueError):
            rank_reports([a, b], expected_cases=4)

    def test_patch_cli_emits_real_worktree_diff_and_rejects_out_of_scope_edits(self):
        root = Path(__file__).resolve().parents[2]
        with tempfile.TemporaryDirectory() as directory:
            tmp = Path(directory)
            for name, content in (("original", "old\n"), ("modified", "new\n")):
                (tmp / name / "input").mkdir(parents=True)
                (tmp / name / "input/main.c").write_text(content, encoding="utf-8")
            command = [sys.executable, "-m", "evaluation_tools", "patch", "--original",
                       str(tmp / "original"), "--modified", str(tmp / "modified"),
                       "--output", str(tmp / "repair.diff")]
            completed = subprocess.run(command, cwd=root, capture_output=True, text=True)
            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertEqual(json.loads(completed.stdout)["changed_paths"], ["input/main.c"])
            self.assertIn("-old\n+new", (tmp / "repair.diff").read_text(encoding="utf-8"))
            (tmp / "modified/manifest.json").write_text("{}", encoding="utf-8")
            rejected = subprocess.run(command, cwd=root, capture_output=True, text=True)
            self.assertNotEqual(rejected.returncode, 0)


if __name__ == "__main__":
    unittest.main()
