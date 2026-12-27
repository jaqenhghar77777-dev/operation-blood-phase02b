from __future__ import annotations

import json
import pathlib
import tempfile
import unittest
from unittest import mock

from instrument.harness import runner
from instrument.harness.recovery import create_recovery_call, prepare_recovery

CONFIG = {
    "phase": "operation-blood-001/phase02c",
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
TRIAL = {
    "session_id": "flint-1.1__python__pilot", "order": 1, "model": "flint-1.1",
    "language": "python", "repetition": 1, "trial_seed": 77,
}


def response_doc() -> dict:
    return {
        "id": "recorded-flint-response",
        "model": "recursive/flint-v1.1:free",
        "provider": "Recursive",
        "choices": [{"finish_reason": "stop", "message": {
            "content": "```solution.py\nprint('OK')\n```\n", "reasoning": "recorded",
        }}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20,
                   "cost": 0, "completion_tokens_details": {"reasoning_tokens": 2}},
    }


def sandbox_record(stdin_data=None):
    data = stdin_data or b""
    return {"returncode": 0, "timed_out": False, "elapsed_s": 0.01,
            "max_rss_bytes": 1, "stdout": "OK\n", "stderr": "",
            "stdin_bytes": len(data), "stdin_sha256": runner.sha256_bytes(data)}


class RecoveryTests(unittest.TestCase):
    def _make_source_artifact(self, root: pathlib.Path) -> pathlib.Path:
        source = root / "source"
        (source / "raw").mkdir(parents=True)
        (source / "requests").mkdir()
        session = source / "sessions" / f"01_{TRIAL['session_id']}"
        session.mkdir(parents=True)
        runner.write_json(source / "pilot_launch.json", {
            "workflow_run_id": "52019472086",
            "harness_commit": "04313173917b34ef8b205ca18ed20a85f24956f3",
            "model": "flint-1.1",
            "openrouter_id": "recursive/flint-v1.1:free",
            "max_inference_requests": 9,
        })
        state = runner._new_state(TRIAL, CONFIG, [{"role": "user", "content": "frozen prompt"}])
        state["requests_used"] = 1
        state["inflight"] = {"attempt": 1, "requested_at_utc": "2026-12-26T22:40:51Z", "seed": 78}
        runner.write_json(session / "checkpoint.json", state)
        raw_body = (json.dumps(response_doc(), indent=2) + "\n").encode()
        (source / "raw" / f"01_{TRIAL['session_id']}_attempt1.json").write_bytes(raw_body)
        runner.write_json(source / "requests" / f"01_{TRIAL['session_id']}_attempt1.json", {
            "attempt": 1, "model": "flint-1.1", "model_slug": "recursive/flint-v1.1:free",
            "seed": 78, "provider_guard": CONFIG["provider_request_guard"],
            "request_payload": {"model": "recursive/flint-v1.1:free"},
        })
        files = session / "attempt_1" / "files"
        files.mkdir(parents=True)
        (files / "solution.py").write_text("print('OK')\n")
        return source

    def test_replays_saved_response_once_and_resumes_checkpoint_without_network(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            source = self._make_source_artifact(root)
            out = root / "out"
            recovery = prepare_recovery(source, out, [TRIAL], CONFIG, expected_run_id="52019472086")
            replay_call = create_recovery_call(
                recovery, CONFIG, max_new_requests=8,
                post_chat_fn=lambda *args: self.fail("replay must not call provider"),
            )
            staged = json.loads((out / "sessions" / f"01_{TRIAL['session_id']}" / "checkpoint.json").read_text())
            original = json.loads((out / "recovered_source" / "sessions" / f"01_{TRIAL['session_id']}" / "checkpoint.json").read_text())
            self.assertEqual(original["requests_used"], 1)
            self.assertEqual(original["inflight"]["attempt"], 1)
            self.assertEqual(staged["requests_used"], 0)
            self.assertIsNone(staged["inflight"])

            def fake_sandbox_run(*, workdir, tools_dir, argv, timeout, stdin_data=None,
                                 extra_env=None, check_mem=False, mem_guard_bytes=0, image):
                self.assertEqual(image, "phase02-sandbox:local")
                return sandbox_record(stdin_data)

            with mock.patch.object(runner.sandbox, "sandbox_run", side_effect=fake_sandbox_run):
                results = runner.run_sessions(
                    [TRIAL], CONFIG,
                    [{"id": "p1", "input": "", "expected": "OK\n"}],
                    [{"id": "h1", "input": "x\n", "expected": "OK\n"}],
                    out_root=out, api_key="not-used", call_fn=replay_call,
                    tools_dir=root / "tools", docker_image="phase02-sandbox:local", resume=True,
                )
                resumed = runner.run_sessions(
                    [TRIAL], CONFIG,
                    [{"id": "p1", "input": "", "expected": "OK\n"}],
                    [{"id": "h1", "input": "x\n", "expected": "OK\n"}],
                    out_root=out, api_key="not-used", call_fn=replay_call,
                    tools_dir=root / "tools", docker_image="phase02-sandbox:local", resume=True,
                )

            self.assertEqual(replay_call.replayed_requests, 1)
            self.assertEqual(replay_call.new_requests, 0)
            self.assertEqual(results["meta"]["inference_requests"], 1)
            self.assertTrue(results["sessions"][0]["final_correctness"])
            self.assertEqual(resumed["meta"]["inference_requests"], 1)
            self.assertEqual(resumed["sessions"][0]["attempts_used"], 1)
            self.assertTrue((out / "recovery_replay.json").exists())

    def test_rejects_unexpected_original_run(self):
        with tempfile.TemporaryDirectory() as td:
            source = self._make_source_artifact(pathlib.Path(td))
            with self.assertRaisesRegex(ValueError, "run id mismatch"):
                prepare_recovery(source, pathlib.Path(td) / "out", [TRIAL], CONFIG,
                                 expected_run_id="999")


if __name__ == "__main__":
    unittest.main()
