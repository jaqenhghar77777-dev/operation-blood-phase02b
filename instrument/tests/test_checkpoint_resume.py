import json
import pathlib
import tempfile
import unittest

from instrument.harness.runner import run_sessions

CONFIG = {
    "phase": "operation-blood-001/phase02b",
    "harness_version": "test",
    "experimental_design": {"max_attempts_per_session": 3, "max_inference_requests": 9},
    "models": {"flint-1.1": {"openrouter_id": "recursive/flint-v1.1:free", "max_tokens": 32768}},
    "languages": {
        "python": {
            "docs": "docs/python_reference.md",
            "submission_files": ["solution.py"],
            "compile_command": [],
            "run_command": ["python3", "solution.py"],
            "language_note": "test",
        }
    },
    "provider_request_guard": {"allow_fallbacks": False, "max_price": {"prompt": 0, "completion": 0}},
    "safety": {"memory_guard_bytes": 1, "compile_timeout_seconds": 5, "run_timeout_seconds": 5},
}

TRIAL = {
    "session_id": "fake__python__rep1",
    "order": 1,
    "model": "flint-1.1",
    "language": "python",
    "repetition": 1,
    "trial_seed": 123,
}

GOOD_CONTENT = "```solution.py\nprint('ok')\n```\n"


def make_doc(content=GOOD_CONTENT, finish="stop"):
    return {
        "id": "fake-id",
        "model": "fake/model:free",
        "provider": "fake",
        "choices": [{
            "finish_reason": finish,
            "native_finish_reason": finish,
            "message": {"content": content, "reasoning": "r"},
        }],
        "usage": {
            "prompt_tokens": 10,
            "completion_tokens": 5,
            "total_tokens": 15,
            "cost": 0,
            "completion_tokens_details": {"reasoning_tokens": 2},
        },
    }


def fake_eval_fail(*args, **kwargs):
    return {
        "compile_ok": True,
        "compile": None,
        "public_results": [{
            "id": "p1", "pass": False, "returncode": 0, "timed_out": False,
            "elapsed_s": 0.01, "max_rss_bytes": 1,
            "input": "INIT a 1\n", "expected": "OK\n", "actual": "", "stderr": "",
        }],
        "hidden_results": [],
        "public_all_pass": False,
        "hidden_all_pass": False,
    }


def fake_eval_pass(*args, **kwargs):
    out = fake_eval_fail()
    out["public_results"][0]["pass"] = True
    out["public_all_pass"] = True
    out["hidden_results"] = [{"id": "h1", "pass": True, "returncode": 0, "timed_out": False, "elapsed_s": 0.01, "max_rss_bytes": 1}]
    out["hidden_all_pass"] = True
    return out


class ResumeTests(unittest.TestCase):
    def test_resume_after_interruption_does_not_repeat_completed_attempt(self):
        with tempfile.TemporaryDirectory() as td:
            out = pathlib.Path(td)
            calls = []

            def call_first(api_key, model_key, messages, seed):
                calls.append(seed)
                if len(calls) == 1:
                    return make_doc(), 0.1, {"http_status": 200, "raw_bytes": 10}
                raise RuntimeError("simulated process interruption before response")

            with self.assertRaises(RuntimeError):
                run_sessions(
                    [TRIAL], CONFIG, [], [],
                    out_root=out, api_key="test",
                    call_fn=call_first, evaluate_fn=fake_eval_fail,
                    resume=True,
                )

            state_path = out / "sessions" / "01_fake__python__rep1" / "checkpoint.json"
            interrupted_state = json.loads(state_path.read_text())
            self.assertEqual(len(interrupted_state["attempts"]), 1)
            self.assertEqual(interrupted_state["inflight"]["attempt"], 2)
            self.assertEqual(interrupted_state["next_attempt"], 2)
            self.assertEqual(len(calls), 2)

            resume_calls = []

            def call_resume(api_key, model_key, messages, seed):
                resume_calls.append(seed)
                return make_doc(), 0.2, {"http_status": 200, "raw_bytes": 10}

            results = run_sessions(
                [TRIAL], CONFIG, [], [],
                out_root=out, api_key="test",
                call_fn=call_resume, evaluate_fn=fake_eval_fail,
                resume=True,
            )
            self.assertEqual(len(resume_calls), 1, "should only call the unfinished attempt")
            sess = results["sessions"][0]
            self.assertEqual([a["attempt"] for a in sess["attempts"]], [1, 2, 3])
            self.assertEqual(sess["attempts"][1]["outcome"], "interrupted")
            self.assertEqual(sess["attempts_used"], 3)
            self.assertEqual(sess["stopped_reason"], "max_attempts")
            # Completed attempt 1 raw artifact must still exist.
            self.assertTrue((out / sess["attempts"][0]["response_file"]).exists())

    def test_completed_session_is_skipped_on_resume(self):
        with tempfile.TemporaryDirectory() as td:
            out = pathlib.Path(td)
            calls = []

            def call_once(api_key, model_key, messages, seed):
                calls.append(seed)
                return make_doc(), 0.1, {"http_status": 200, "raw_bytes": 10}

            results = run_sessions(
                [TRIAL], CONFIG, [], [],
                out_root=out, api_key="test",
                call_fn=call_once, evaluate_fn=fake_eval_pass,
                resume=True,
            )
            self.assertEqual(len(calls), 1)
            self.assertEqual(results["sessions"][0]["stopped_reason"], "all_pass")
            self.assertEqual(results["sessions"][0]["attempts_used"], 1)

            def call_forbidden(*args, **kwargs):
                raise AssertionError("completed session must not be re-requested")

            results2 = run_sessions(
                [TRIAL], CONFIG, [], [],
                out_root=out, api_key="test",
                call_fn=call_forbidden, evaluate_fn=fake_eval_pass,
                resume=True,
            )
            self.assertEqual(results2["sessions"][0]["stopped_reason"], "all_pass")
            self.assertEqual(results2["sessions"][0]["attempts_used"], 1)
            self.assertEqual(results2["meta"]["inference_requests"], 1)


if __name__ == "__main__":
    unittest.main()
