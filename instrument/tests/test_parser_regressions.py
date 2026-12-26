import pathlib
import unittest

from instrument.harness.parser_protocol import parse_submission, format_parse_feedback

FIXTURES = pathlib.Path(__file__).resolve().parent / "fixtures" / "parser"


def load(name: str) -> str:
    return (FIXTURES / name).read_text()


class RecoveredResponseRegressionTests(unittest.TestCase):
    def test_04_attempt1_python_tag_is_accepted_after_repair(self):
        r = parse_submission(load("04_attempt1_python_tag.txt"), ["solution.py"], language="python")
        self.assertTrue(r["ok"], r)
        self.assertIn("def main", r["files"]["solution.py"])
        self.assertIn('if __name__ == "__main__"', r["files"]["solution.py"])

    def test_04_attempt2_python_tag_is_accepted_after_repair(self):
        r = parse_submission(load("04_attempt2_python_tag.txt"), ["solution.py"], language="python")
        self.assertTrue(r["ok"], r)
        self.assertIn("def main", r["files"]["solution.py"])

    def test_04_attempt3_exact_fence_is_accepted(self):
        r = parse_submission(load("04_attempt3_valid_solution.txt"), ["solution.py"], language="python")
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["files"]["solution.py"].count("\n"), 156)

    def test_03_attempt1_blood_exact_fences_accepted(self):
        r = parse_submission(
            load("03_attempt1_valid_blood.txt"),
            ["package.blood", "main.blood"],
            language="blood",
        )
        self.assertTrue(r["ok"], r)
        self.assertIn("Package {", r["files"]["package.blood"])
        self.assertIn("fn main", r["files"]["main.blood"])

    def test_08_attempt1_blood_language_tag_is_ambiguous(self):
        r = parse_submission(
            load("08_attempt1_blood_tag.txt"),
            ["package.blood", "main.blood"],
            language="blood",
        )
        self.assertFalse(r["ok"])
        self.assertTrue(any(e["code"] == "ambiguous_label" for e in r["errors"]), r)
        fb = format_parse_feedback(r, ["package.blood", "main.blood"])
        self.assertIn("ambiguous", fb.lower())

    def test_08_attempt2_blood_language_tag_is_ambiguous(self):
        r = parse_submission(
            load("08_attempt2_blood_tag.txt"),
            ["package.blood", "main.blood"],
            language="blood",
        )
        self.assertFalse(r["ok"])
        self.assertTrue(any(e["code"] == "ambiguous_label" for e in r["errors"]), r)

    def test_08_attempt3_exact_fences_accepted(self):
        r = parse_submission(
            load("08_attempt3_valid_blood.txt"),
            ["package.blood", "main.blood"],
            language="blood",
        )
        self.assertTrue(r["ok"], r)
        self.assertIn("pub fn main", r["files"]["main.blood"])

    def test_02_attempt3_placeholder_tags_rejected_as_truncated(self):
        r = parse_submission(
            load("02_attempt3_placeholder_tags.txt"),
            ["package.blood", "main.blood"],
            language="blood",
        )
        self.assertFalse(r["ok"])
        self.assertTrue(r["truncated"])
        self.assertTrue(any(e["code"] in ("empty_label", "unclosed_fence") for e in r["errors"]), r)

    def test_06_attempt1_placeholder_solution_normalizes_then_detects_truncation(self):
        r = parse_submission(
            load("06_attempt1_placeholder_solution.txt"),
            ["solution.py"],
            language="python",
        )
        self.assertFalse(r["ok"])
        self.assertTrue(r["truncated"])
        self.assertEqual(r["blocks"][0]["filename"], "solution.py")
        self.assertTrue(any(e["code"] == "unclosed_fence" for e in r["errors"]), r)


if __name__ == "__main__":
    unittest.main()
