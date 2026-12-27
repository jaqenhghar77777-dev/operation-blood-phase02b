"""Integration regression tests for the corrected candidate-evaluation pathway.

These tests exercise the real `evaluate_candidate()` and `run_sessions()` code
paths.  The sandbox boundary is replaced by a deterministic fake for unit
speed; a separate Docker-backed test verifies the real integration in CI.
"""
from __future__ import annotations

import json
import os
import pathlib
import tempfile
import unittest
from unittest import mock

from instrument.harness import runner
from instrument.harness.runner import evaluate_candidate, run_sessions


CONFIG = {
    "phase": "operation-blood-001/phase02b",
    "harness_version": "phase02b-instrument-1.0.1",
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
    "safety": {"memory_guard_bytes": 1610612736, "compile_timeout_seconds": 5, "run_timeout_seconds": 5},
}

PUBLIC_CASES = [
    {"id": "p1", "input": "", "expected": "OK\n"},
    {"id": "p2", "input": "2 3\n", "expected": "OK\n"},
]
HIDDEN_CASES = [{"id": "h1", "input": "10 20\n", "expected": "OK\n"}]


def fake_record(stdin_data: bytes | None) -> dict:
    data = stdin_data or b""
    return {
        "returncode": 0,
        "timed_out": False,
        "elapsed_s": 0.01,
        "max_rss_bytes": 1,
        "stdout": "OK\n",
        "stderr": "",
        "stdin_bytes": len(data),
        "stdin_sha256": runner.sha256_bytes(data),
    }


def make_doc(content: str) -> dict:
    return {
        "id": "fake-recorded-id",
        "model": "recursive/flint-v1.1:free",
        "provider": "Recursive",
        "choices": [{
            "finish_reason": "stop",
            "native_finish_reason": "stop",
            "message": {"content": content, "reasoning": "r"},
        }],
        "usage": {
            "prompt_tokens": 10,
            "completion_tokens": 20,
            "total_tokens": 30,
            "cost": 0,
            "completion_tokens_details": {"reasoning_tokens": 5},
        },
    }


class EvaluateCandidateIntegrationTests(unittest.TestCase):
    @unittest.skipUnless(os.environ.get("PHASE02C_DOCKER_INTEGRATION") == "1",
                         "requires the workflow-built Docker sandbox")
    def test_actual_evaluate_candidate_uses_docker_sandbox(self):
        tools = pathlib.Path(os.environ["PHASE02B_TOOLS"])
        with tempfile.TemporaryDirectory() as td:
            result = evaluate_candidate(
                CONFIG, tools, "phase02-sandbox:local", pathlib.Path(td) / "work", 1,
                {"solution.py": "print('OK')\n"}, "python", PUBLIC_CASES, HIDDEN_CASES,
                pathlib.Path(td) / "session",
            )
        self.assertTrue(result["compile_ok"])
        self.assertTrue(result["public_all_pass"])
        self.assertTrue(result["hidden_all_pass"])
        self.assertEqual(len(result["public_results"]), len(PUBLIC_CASES))
        self.assertEqual(len(result["hidden_results"]), len(HIDDEN_CASES))

    def test_evaluate_candidate_passes_image_not_docker_image_to_sandbox(self):
        calls: list[dict] = []

        def fake_sandbox_run(*, workdir, tools_dir, argv, timeout, stdin_data=None,
                             extra_env=None, check_mem=False, mem_guard_bytes=0, image):
            calls.append({
                "image": image,
                "argv": argv,
                "stdin_bytes": len(stdin_data or b""),
                "stdin_sha256": runner.sha256_bytes(stdin_data or b""),
            })
            return fake_record(stdin_data)

        with tempfile.TemporaryDirectory() as td, mock.patch.object(
            runner.sandbox, "sandbox_run", side_effect=fake_sandbox_run
        ):
            out = pathlib.Path(td) / "out"
            out.mkdir()
            result = evaluate_candidate(
                CONFIG, pathlib.Path(td) / "tools", "phase02-sandbox:local",
                pathlib.Path(td) / "work", 1, {"solution.py": "print('OK')\n"},
                "python", PUBLIC_CASES, HIDDEN_CASES, out,
            )

        self.assertEqual(len(calls), 3, "expected two public and one hidden case")
        self.assertTrue(all(c["image"] == "phase02-sandbox:local" for c in calls))
        self.assertFalse(any("docker_image" in c for c in calls))
        self.assertTrue(result["compile_ok"])
        self.assertTrue(result["public_all_pass"])
        self.assertTrue(result["hidden_all_pass"])

    def test_compile_path_passes_image_keyword_to_sandbox(self):
        cfg = json.loads(json.dumps(CONFIG))
        cfg["languages"]["rust"] = {
            "submission_files": ["main.rs"],
            "compile_command": ["fake-rustc", "main.rs", "-o", "solution"],
            "run_command": ["./solution"],
        }
        calls = []

        def fake_sandbox_run(*, workdir, tools_dir, argv, timeout, stdin_data=None,
                             extra_env=None, check_mem=False, mem_guard_bytes=0, image):
            calls.append(image)
            if argv[0] == "fake-rustc":
                pathlib.Path(workdir, "solution").write_text("fake executable marker")
            return fake_record(stdin_data)

        with tempfile.TemporaryDirectory() as td, mock.patch.object(
            runner.sandbox, "sandbox_run", side_effect=fake_sandbox_run
        ):
            out = pathlib.Path(td) / "out"
            out.mkdir()
            result = evaluate_candidate(
                cfg, pathlib.Path(td) / "tools", "phase02-sandbox:local",
                pathlib.Path(td) / "work", 1, {"main.rs": "fn main() {}\n"},
                "rust", PUBLIC_CASES, HIDDEN_CASES, out,
            )
        self.assertEqual(calls, ["phase02-sandbox:local"] * 4)
        self.assertTrue(result["compile_ok"])
        self.assertTrue(result["public_all_pass"])
        self.assertTrue(result["hidden_all_pass"])

    def test_complete_inference_to_evaluation_pipeline_uses_recorded_response(self):
        calls: list[str] = []
        content = "```solution.py\nprint('OK')\n```\n"

        def call_fn(api_key, model_key, messages, seed):
            calls.append(seed)
            doc = make_doc(content)
            raw_body = (json.dumps(doc, indent=2) + "\n").encode("utf-8")
            return doc, 0.25, {"http_status": 200, "raw_body": raw_body,
                              "request_payload": {"model": "recursive/flint-v1.1:free"}}

        def fake_sandbox_run(*, workdir, tools_dir, argv, timeout, stdin_data=None,
                             extra_env=None, check_mem=False, mem_guard_bytes=0, image):
            self.assertEqual(image, "phase02-sandbox:local")
            return fake_record(stdin_data)

        cfg = json.loads(json.dumps(CONFIG))
        cfg["experimental_design"]["max_attempts_per_session"] = 1
        cfg["experimental_design"]["max_inference_requests"] = 1

        with tempfile.TemporaryDirectory() as td, mock.patch.object(
            runner.sandbox, "sandbox_run", side_effect=fake_sandbox_run
        ):
            results = run_sessions(
                [{"session_id": "test__python__one", "order": 1, "model": "flint-1.1",
                  "language": "python", "repetition": 1, "trial_seed": 77}],
                cfg, PUBLIC_CASES, HIDDEN_CASES,
                out_root=pathlib.Path(td) / "out", api_key="test", call_fn=call_fn,
                tools_dir=pathlib.Path(td) / "tools",
                docker_image="phase02-sandbox:local",
            )
            out_root = pathlib.Path(td) / "out"
            self.assertTrue((out_root / "raw" / "01_test__python__one_attempt1.json").exists())
            self.assertTrue((out_root / "phase02b_results.json").exists())

        self.assertEqual(len(calls), 1, "must not issue a second inference request")
        sess = results["sessions"][0]
        self.assertEqual(sess["attempts_used"], 1)
        self.assertEqual(sess["requests_used"], 1)
        self.assertEqual(sess["stopped_reason"], "all_pass")
        self.assertTrue(sess["final_correctness"])
        self.assertEqual(results["meta"]["inference_requests"], 1)


if __name__ == "__main__":
    unittest.main()
