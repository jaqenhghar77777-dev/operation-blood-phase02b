import json
import pathlib
import tempfile
import unittest

from instrument.harness.runner import ProviderCallError, classify_usage, run_sessions
from instrument.tests.test_checkpoint_resume import CONFIG, TRIAL


class TokenClassificationTests(unittest.TestCase):
    def test_reasoning_and_output_tokens_are_separated(self):
        u = classify_usage({
            "prompt_tokens": 10,
            "completion_tokens": 100,
            "total_tokens": 110,
            "cost": 0,
            "completion_tokens_details": {"reasoning_tokens": 80},
        })
        self.assertEqual(u["reasoning_tokens"], 80)
        self.assertEqual(u["output_tokens"], 20)
        self.assertFalse(u["usage_anomaly"])
        self.assertEqual(u["cost_usd"], 0.0)

    def test_provider_usage_anomaly_is_flagged_not_hidden(self):
        u = classify_usage({
            "prompt_tokens": 10,
            "completion_tokens": 10,
            "total_tokens": 20,
            "completion_tokens_details": {"reasoning_tokens": 12},
        })
        self.assertTrue(u["usage_anomaly"])
        self.assertIsNone(u["output_tokens"])

    def test_provider_error_is_recorded_as_provider_error_not_parse_error(self):
        with tempfile.TemporaryDirectory() as td:
            calls = []

            def failing_call(api_key, model_key, messages, seed):
                calls.append(seed)
                raise ProviderCallError("HTTP 502: network lost", {"http_status": 502, "raw_body": b""})

            results = run_sessions(
                [TRIAL], CONFIG, [], [],
                out_root=pathlib.Path(td), api_key="test",
                call_fn=failing_call, evaluate_fn=lambda *a, **k: None,
                resume=False,
            )
            sess = results["sessions"][0]
            self.assertEqual(len(calls), 3)
            self.assertEqual([a["outcome"] for a in sess["attempts"]], ["provider_error"] * 3)
            self.assertEqual(sess["stopped_reason"], "max_attempts")
            self.assertEqual(sess["requests_used"], 3)
            self.assertEqual(sess["attempts"][0]["parse_ok"], False)
            self.assertIsNone(sess["attempts"][0]["eval"])

    def test_config_token_bounds_are_explicit_and_within_model_limits(self):
        cfg = json.loads((pathlib.Path(__file__).resolve().parents[1] / "config.json").read_text())
        for name, m in cfg["models"].items():
            self.assertGreater(m["max_tokens"], 0, name)
            self.assertLessEqual(m["max_tokens"], m["max_completion_tokens"], name)
            self.assertTrue(m["openrouter_id"].endswith(":free"), name)


if __name__ == "__main__":
    unittest.main()
