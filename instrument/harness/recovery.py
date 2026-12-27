"""Recover and replay a preserved response before allowing new inference.

The source artifact is copied verbatim under ``recovered_source``. A staged
checkpoint is then prepared so the runner processes the saved response as its
already-consumed first request; no network call is made for that response.
"""
from __future__ import annotations

import hashlib
import json
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import runner


@dataclass
class RecoveryPackage:
    trial: dict
    response: dict
    raw_body: bytes
    request_payload: dict | None
    seed: int
    source_run_id: str
    raw_sha256: str
    original_checkpoint_sha256: str
    api_latency_upper_bound_s: float


class RecoveryCall:
    """Replay exactly one saved response, then delegate at most N live calls."""

    def __init__(self, package: RecoveryPackage, cfg: dict, max_new_requests: int,
                 post_chat_fn: Callable | None = None):
        if max_new_requests < 0 or max_new_requests > 8:
            raise ValueError("max_new_requests must be between 0 and 8")
        self.package = package
        self.cfg = cfg
        self.max_new_requests = max_new_requests
        self.post_chat_fn = post_chat_fn or runner.post_chat
        self.replayed_requests = 0
        self.new_requests = 0

    def __call__(self, api_key: str, model_key: str, messages: list[dict], seed: int):
        model_slug = self.cfg["models"][model_key]["openrouter_id"]
        guard = self.cfg["provider_request_guard"]
        if model_key != "flint-1.1" or not model_slug.endswith(":free"):
            raise RuntimeError("recovery permits Flint 1.1 :free only")
        if guard != {"allow_fallbacks": False, "max_price": {"prompt": 0, "completion": 0}}:
            raise RuntimeError("zero-price/no-fallback provider guard changed")

        if self.replayed_requests == 0:
            if model_key != self.package.trial["model"] or seed != self.package.seed:
                raise RuntimeError("saved response does not match the next runner request")
            self.replayed_requests = 1
            return self.package.response, self.package.api_latency_upper_bound_s, {
                "http_status": 200,
                "raw_body": self.package.raw_body,
                "request_payload": self.package.request_payload,
                "latency_estimated": True,
                "latency_source": "prior workflow step elapsed upper bound; original API timing was not checkpointed",
            }

        if self.new_requests >= self.max_new_requests:
            raise RuntimeError("cumulative new-inference allowance exhausted")
        self.new_requests += 1
        result = self.post_chat_fn(api_key, self.cfg, model_key, messages, seed)
        return result


def prepare_recovery(source_dir: Path, out_root: Path, trials: list[dict], cfg: dict,
                     *, expected_run_id: str | None = None,
                     expected_raw_sha256: str | None = None,
                     api_latency_upper_bound_s: float = 0.0) -> RecoveryPackage:
    source_dir = Path(source_dir)
    out_root = Path(out_root)
    launch_path = source_dir / "pilot_launch.json"
    if not launch_path.is_file():
        raise FileNotFoundError(f"pilot_launch.json missing under {source_dir}")
    launch = runner.read_json(launch_path)
    source_run_id = str(launch.get("workflow_run_id", ""))
    if expected_run_id is not None and source_run_id != str(expected_run_id):
        raise ValueError(f"run id mismatch: {source_run_id} != {expected_run_id}")
    if launch.get("model") != "flint-1.1" or launch.get("openrouter_id") != "recursive/flint-v1.1:free":
        raise ValueError("source pilot is not the frozen Flint 1.1 free pilot")
    if int(launch.get("max_inference_requests", 0)) != int(cfg["experimental_design"]["max_inference_requests"]):
        raise ValueError("source and recovery request ceilings differ")

    python_trials = [t for t in trials if t.get("model") == "flint-1.1" and t.get("language") == "python"]
    if len(python_trials) != 1:
        raise ValueError("recovery requires exactly one frozen Flint Python trial")
    trial = python_trials[0]
    sid = trial["session_id"]
    order = int(trial["order"])
    stem = f"{order:02d}_{sid}_attempt1"
    source_session = source_dir / "sessions" / f"{order:02d}_{sid}"
    source_checkpoint = source_session / "checkpoint.json"
    source_raw = source_dir / "raw" / f"{stem}.json"
    source_request = source_dir / "requests" / f"{stem}.json"
    for path in (source_checkpoint, source_raw, source_request):
        if not path.is_file():
            raise FileNotFoundError(f"required original evidence missing: {path}")

    checkpoint_bytes = source_checkpoint.read_bytes()
    checkpoint = json.loads(checkpoint_bytes)
    inflight = checkpoint.get("inflight") or {}
    if checkpoint.get("status") != "in_progress" or checkpoint.get("session_id") != sid:
        raise ValueError("source checkpoint is not the interrupted Python session")
    if int(checkpoint.get("requests_used", 0)) != 1 or int(inflight.get("attempt", 0)) != 1:
        raise ValueError("checkpoint does not identify exactly one consumed in-flight request")
    if int(checkpoint.get("next_attempt", 0)) != 1 or checkpoint.get("attempts"):
        raise ValueError("checkpoint is not at the expected pre-evaluation first-attempt state")

    request = runner.read_json(source_request)
    expected_slug = cfg["models"][trial["model"]]["openrouter_id"]
    expected_seed = int(trial["trial_seed"]) + 1
    if (int(request.get("attempt", 0)) != 1 or request.get("model") != trial["model"]
            or request.get("model_slug") != expected_slug or int(request.get("seed", -1)) != expected_seed):
        raise ValueError("saved request metadata does not match frozen Python attempt 1")
    if request.get("provider_guard") != cfg["provider_request_guard"]:
        raise ValueError("saved request did not use the frozen zero-price/no-fallback guard")

    raw_body = source_raw.read_bytes()
    raw_sha256 = hashlib.sha256(raw_body).hexdigest()
    if expected_raw_sha256 and raw_sha256 != expected_raw_sha256:
        raise ValueError(f"saved response hash mismatch: {raw_sha256} != {expected_raw_sha256}")
    response = json.loads(raw_body)
    choices = response.get("choices") or []
    if not choices or choices[0].get("finish_reason") != "stop":
        raise ValueError("saved Flint response is not a completed response")
    if response.get("model") != expected_slug:
        raise ValueError("saved response model does not match the frozen free model")
    usage = response.get("usage") or {}
    if float(usage.get("cost", 0) or 0) != 0.0:
        raise ValueError("saved response has nonzero cost")
    content = (choices[0].get("message") or {}).get("content") or ""
    parse_result = runner.parse_submission(
        content, cfg["languages"][trial["language"]]["submission_files"], language=trial["language"])
    if not parse_result.get("ok"):
        raise ValueError(f"saved response is not a complete parseable submission: {parse_result.get('errors')}")
    extracted = source_session / "attempt_1" / "files" / "solution.py"
    if not extracted.is_file() or extracted.read_text() != parse_result["files"].get("solution.py"):
        raise ValueError("saved extracted solution does not match the preserved raw response")

    out_root.mkdir(parents=True, exist_ok=True)
    preserved = out_root / "recovered_source"
    if preserved.exists():
        raise FileExistsError(f"refusing to overwrite preserved recovery source: {preserved}")
    shutil.copytree(source_dir, preserved)
    (out_root / "raw").mkdir(exist_ok=True)
    (out_root / "requests").mkdir(exist_ok=True)
    staged_session = out_root / "sessions" / f"{order:02d}_{sid}"
    staged_session.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(source_session, staged_session)
    shutil.copy2(source_raw, out_root / "raw" / source_raw.name)
    shutil.copy2(source_request, out_root / "requests" / source_request.name)

    staged_checkpoint = json.loads((staged_session / "checkpoint.json").read_text())
    staged_checkpoint["inflight"] = None
    staged_checkpoint["next_attempt"] = 1
    # run_sessions counts the replayed response as this existing request. The
    # immutable copy under recovered_source retains the original requests_used=1.
    staged_checkpoint["requests_used"] = 0
    staged_checkpoint["attempts_used"] = len(staged_checkpoint.get("attempts", []))
    runner.write_json(staged_session / "checkpoint.json", staged_checkpoint)

    ledger = {
        "source_run_id": source_run_id,
        "source_checkpoint_sha256": hashlib.sha256(checkpoint_bytes).hexdigest(),
        "response_id": response.get("id"),
        "raw_sha256": raw_sha256,
        "source_consumed_requests": 1,
        "replayed_existing_request": True,
        "additional_inference_allowance": 8,
        "replay_attempt": 1,
        "session_id": sid,
        "staged_checkpoint_requests_used": 0,
        "api_latency_upper_bound_s": float(api_latency_upper_bound_s),
        "latency_is_estimated": True,
    }
    runner.write_json(out_root / "recovery_replay.json", ledger)
    return RecoveryPackage(
        trial=trial, response=response, raw_body=raw_body,
        request_payload=request.get("request_payload"), seed=expected_seed,
        source_run_id=source_run_id, raw_sha256=raw_sha256,
        original_checkpoint_sha256=ledger["source_checkpoint_sha256"],
        api_latency_upper_bound_s=float(api_latency_upper_bound_s),
    )


def create_recovery_call(package: RecoveryPackage, cfg: dict, *, max_new_requests: int = 8,
                         post_chat_fn: Callable | None = None) -> RecoveryCall:
    return RecoveryCall(package, cfg, max_new_requests=max_new_requests,
                        post_chat_fn=post_chat_fn)
