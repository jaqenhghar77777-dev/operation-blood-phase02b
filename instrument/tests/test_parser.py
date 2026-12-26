import unittest

from instrument.harness.parser_protocol import parse_submission, format_parse_feedback


class ParserProtocolTests(unittest.TestCase):
    def test_valid_single_file_exact_label(self):
        content = "prose\n```solution.py\nprint('ok')\n```\nmore prose\n"
        r = parse_submission(content, ["solution.py"], language="python")
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["files"], {"solution.py": "print('ok')\n"})
        self.assertEqual(r["errors"], [])

    def test_valid_multiple_files_exact_labels(self):
        content = (
            "```package.blood\nPackage { name: \"solution\", entry: \"solution.main\" }\n```\n"
            "```main.blood\nnamespace solution\npub fn main() -> u8 { 0 }\n```\n"
        )
        r = parse_submission(content, ["package.blood", "main.blood"], language="blood")
        self.assertTrue(r["ok"], r)
        self.assertEqual(sorted(r["files"]), ["main.blood", "package.blood"])
        self.assertTrue(r["files"]["main.blood"].endswith("}\n"))

    def test_accepts_language_alias_for_single_file(self):
        content = "```python\nprint('ok')\n```\n"
        r = parse_submission(content, ["solution.py"], language="python")
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["files"], {"solution.py": "print('ok')\n"})

    def test_accepts_angle_bracket_placeholder(self):
        content = "```<solution.py>\nprint('ok')\n```\n"
        r = parse_submission(content, ["solution.py"], language="python")
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["files"], {"solution.py": "print('ok')\n"})

    def test_accepts_dot_slash_path(self):
        content = "```./main.rs\nfn main() {}\n```\n"
        r = parse_submission(content, ["main.rs"], language="rust")
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["files"], {"main.rs": "fn main() {}\n"})

    def test_rejects_ambiguous_language_alias_for_multiple_files(self):
        content = "```blood\nPackage { name: \"solution\" }\n```\n"
        r = parse_submission(content, ["package.blood", "main.blood"], language="blood")
        self.assertFalse(r["ok"])
        self.assertTrue(any(e["code"] == "ambiguous_label" for e in r["errors"]), r)
        self.assertEqual(r["files"], {})

    def test_rejects_duplicate_file_block_even_if_identical(self):
        content = (
            "```solution.py\nprint(1)\n```\n"
            "```solution.py\nprint(1)\n```\n"
        )
        r = parse_submission(content, ["solution.py"], language="python")
        self.assertFalse(r["ok"])
        self.assertTrue(any(e["code"] == "duplicate_file" for e in r["errors"]), r)

    def test_rejects_unclosed_fence_as_truncated(self):
        content = "```solution.py\nprint(1)\n"
        r = parse_submission(content, ["solution.py"], language="python")
        self.assertFalse(r["ok"])
        self.assertTrue(r["truncated"])
        self.assertTrue(any(e["code"] == "unclosed_fence" for e in r["errors"]), r)

    def test_rejects_no_fenced_blocks(self):
        r = parse_submission("I cannot solve this.", ["solution.py"], language="python")
        self.assertFalse(r["ok"])
        codes = {e["code"] for e in r["errors"]}
        self.assertIn("no_fenced_blocks", codes)
        self.assertIn("missing_files", codes)

    def test_rejects_empty_label(self):
        content = "```\nprint(1)\n```\n"
        r = parse_submission(content, ["solution.py"], language="python")
        self.assertFalse(r["ok"])
        self.assertTrue(any(e["code"] == "empty_label" for e in r["errors"]), r)

    def test_rejects_empty_body(self):
        content = "```solution.py\n```\n"
        r = parse_submission(content, ["solution.py"], language="python")
        self.assertFalse(r["ok"])
        self.assertTrue(any(e["code"] == "empty_body" for e in r["errors"]), r)

    def test_rejects_unknown_label(self):
        content = "```ruby\nputs 1\n```\n"
        r = parse_submission(content, ["solution.py"], language="python")
        self.assertFalse(r["ok"])
        self.assertTrue(any(e["code"] == "unknown_label" for e in r["errors"]), r)

    def test_rejects_extra_unexpected_block_alongside_valid_block(self):
        content = (
            "```solution.py\nprint(1)\n```\n"
            "```notes.txt\nhello\n```\n"
        )
        r = parse_submission(content, ["solution.py"], language="python")
        self.assertFalse(r["ok"])
        self.assertTrue(any(e["code"] == "unknown_label" for e in r["errors"]), r)

    def test_diagnostic_names_found_and_expected_labels(self):
        content = "```ruby\nputs 1\n```\n"
        r = parse_submission(content, ["solution.py"], language="python")
        fb = format_parse_feedback(r, ["solution.py"])
        self.assertIn("ruby", fb)
        self.assertIn("solution.py", fb)


if __name__ == "__main__":
    unittest.main()
