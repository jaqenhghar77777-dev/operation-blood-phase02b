#!/usr/bin/env python3
"""Resume the Phase 02C pilot from its preserved, already-paid-counted response."""
from __future__ import annotations

import argparse
import base64
import json
import os
import sys
from pathlib import Path

from instrument.harness import runner
from instrument.harness.recovery import create_recovery_call, prepare_recovery


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--source-artifact", required=True, type=Path)
    parser.add_argument("--source-run-id", required=True)
    parser.add_argument("--expected-raw-sha256", required=True)
    parser.add_argument("--api-latency-upper-bound-s", required=True, type=float)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--tools", required=True, type=Path)
    args = parser.parse_args()

    cfg = json.loads(Path("instrument/config.json").read_text())
    trials = json.loads(Path("instrument/runs/pilot_order.json").read_text())["trials"]
    public_cases = json.loads(Path("instrument/specs/public_cases.json").read_text())["cases"]
    hidden_b64 = os.environ.pop("BLOOD_HIDDEN_CASES_B64", "")
    api_key = os.environ.pop("OPENROUTER_API_KEY", "")
    if not hidden_b64 or not api_key:
        raise RuntimeError("required secrets are missing")
    hidden_raw = base64.b64decode(hidden_b64 + "=" * (-len(hidden_b64) % 4))
    if runner.sha256_bytes(hidden_raw) != runner.HIDDEN_SHA256:
        raise RuntimeError("hidden-case hash mismatch")
    hidden_cases = json.loads(hidden_raw)["cases"]

    if Path("instrument/VERSION").read_text().strip() != runner.HARNESS_VERSION:
        raise RuntimeError("instrument VERSION and runner version disagree")
    if cfg["experimental_design"]["max_inference_requests"] != 9:
        raise RuntimeError("frozen cumulative request ceiling changed")
    if len(trials) != 3 or [t["language"] for t in trials] != ["python", "rust", "blood"]:
        raise RuntimeError("frozen pilot order changed")
    if any(t["model"] != "flint-1.1" for t in trials):
        raise RuntimeError("only Flint 1.1 is permitted")
    if cfg["provider_request_guard"] != {
        "allow_fallbacks": False,
        "max_price": {"prompt": 0, "completion": 0},
    }:
        raise RuntimeError("zero-price provider guard changed")

    recovery = prepare_recovery(
        args.source_artifact, args.out, trials, cfg,
        expected_run_id=args.source_run_id,
        expected_raw_sha256=args.expected_raw_sha256,
        api_latency_upper_bound_s=args.api_latency_upper_bound_s,
    )
    additional_allowance = int(cfg["experimental_design"]["max_inference_requests"]) - 1
    if additional_allowance != 8:
        raise RuntimeError("cumulative inference allowance is not exactly eight additional requests")
    recovered_call = create_recovery_call(
        recovery, cfg, max_new_requests=additional_allowance)

    version = runner.HARNESS_VERSION
    launch = {
        "phase": "operation-blood-001/phase02c-targeted-recovery",
        "harness_version": version,
        "harness_commit": os.environ.get("GITHUB_SHA"),
        "workflow_run_id": os.environ.get("GITHUB_RUN_ID"),
        "recovered_from_run_id": args.source_run_id,
        "recovered_response_sha256": recovery.raw_sha256,
        "model": "flint-1.1",
        "openrouter_id": "recursive/flint-v1.1:free",
        "languages": [t["language"] for t in trials],
        "sessions": len(trials),
        "max_attempts_per_session": 3,
        "cumulative_max_inference_requests": 9,
        "previously_consumed_requests": 1,
        "maximum_additional_inference_requests": 8,
        "provider_request_guard": cfg["provider_request_guard"],
        "hidden_cases_sha256": runner.HIDDEN_SHA256,
        "pilot_order_sha256": runner.sha256_bytes(Path("instrument/runs/pilot_order.json").read_bytes()),
    }
    runner.write_json(args.out / "pilot_launch.json", launch)

    results = runner.run_sessions(
        trials, cfg, public_cases, hidden_cases,
        out_root=args.out, api_key=api_key, call_fn=recovered_call,
        resume=True, tools_dir=args.tools, docker_image="phase02-sandbox:local",
    )
    total_requests = int(results["meta"]["inference_requests"])
    total_cost = float(results["meta"]["total_cost_usd"])
    if recovered_call.replayed_requests != 1:
        raise RuntimeError("preserved Python response was not replayed exactly once")
    if recovered_call.new_requests > 8 or total_requests > 9:
        raise RuntimeError("cumulative inference ceiling exceeded")
    if total_cost != 0.0:
        raise RuntimeError(f"nonzero inference cost detected: {total_cost}")

    python = next(s for s in results["sessions"] if s["session_id"] == recovery.trial["session_id"])
    if not python["attempts"] or python["attempts"][0].get("api", {}).get("response_id") != recovery.response.get("id"):
        raise RuntimeError("recovered Python response is absent from final checkpoint")
    runner.write_json(args.out / "recovery_completion.json", {
        "harness_version": version,
        "completed_at_utc": runner.utcnow(),
        "source_run_id": args.source_run_id,
        "response_replayed": recovered_call.replayed_requests,
        "new_inference_requests": recovered_call.new_requests,
        "cumulative_inference_requests": total_requests,
        "max_cumulative_inference_requests": 9,
        "total_cost_usd": total_cost,
        "python_attempt_1_outcome": python["attempts"][0].get("outcome"),
        "python_attempt_1_correctness": python.get("first_attempt_correctness"),
        "session_stop_reasons": [
            {"session_id": s["session_id"], "stopped_reason": s["stopped_reason"],
             "attempts_used": s["attempts_used"], "final_correctness": s["final_correctness"]}
            for s in results["sessions"]
        ],
    })
    print(json.dumps({
        "sessions": len(results["sessions"]),
        "replayed_existing_requests": recovered_call.replayed_requests,
        "new_inference_requests": recovered_call.new_requests,
        "cumulative_inference_requests": total_requests,
        "total_cost_usd": total_cost,
        "python_attempt_1_outcome": python["attempts"][0].get("outcome"),
        "python_attempt_1_correctness": python.get("first_attempt_correctness"),
    }, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
