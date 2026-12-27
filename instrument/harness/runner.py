"""Corrected Phase 02B harness: bounded inference, parser, sandbox, checkpoints.

This module is the independently versioned replacement for the recovered
Phase 02 ``harness/bench_runner.py``. It fixes the missing Docker stdin
attachment, replaces the ambiguous regex parser, classifies truncation and
provider failures, and makes sessions resumable from per-attempt checkpoints.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from . import sandbox
from .parser_protocol import format_parse_feedback, parse_submission
from .version import HARNESS_VERSION

INSTRUMENT_ROOT = Path(__file__).resolve().parents[1]
API_URL = "https://openrouter.ai/api/v1/chat/completions"
HIDDEN_SHA256 = "473d9f8a2a79020802237c652115780bbbd37e98d3ef9b2a4cfb7f0ef1f27d9d"


class FatalCostError(RuntimeError):
    pass


class ProviderCallError(RuntimeError):
    def __init__(self, message: str, meta: dict | None = None):
        super().__init__(message)
        self.meta = meta or {}


def utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def sha256_text(s: str) -> str:
    return sha256_bytes(s.encode("utf-8"))


def est_tokens(text: str) -> int:
    return (len(text.encode("utf-8")) + 3) // 4


def write_json(path: Path, obj) -> None:
    write_bytes_atomic(path, (json.dumps(obj, indent=2) + "\n").encode("utf-8"))


def write_bytes_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_bytes(data)
    tmp.replace(path)


def read_json(path: Path, default=None):
    if not path.exists():
        return default
    return json.loads(path.read_text())


def fmt_cases(cases: list[dict]) -> str:
    parts = []
    for c in cases:
        parts.append(f"### {c['id']}\nINPUT:\n{c['input']}EXPECTED OUTPUT:\n{c['expected']}")
    return "\n".join(parts)


def build_messages(cfg: dict, trial: dict, public_cases: list[dict]) -> list[dict]:
    lang = trial["language"]
    lcfg = cfg["languages"][lang]
    spec_path = INSTRUMENT_ROOT / cfg.get("spec_path", "specs/task_spec.md")
    spec = spec_path.read_text()
    docs = (INSTRUMENT_ROOT / lcfg["docs"]).read_text()
    public_txt = fmt_cases(public_cases)
    files = ", ".join(lcfg["submission_files"])
    example_file = lcfg["submission_files"][0]
    system = (
        "You are a coding agent in a controlled benchmark. Solve the task "
        "exactly from the frozen specification, language reference, and public "
        "examples. Use only the language standard library. Do not assume access "
        "to the hidden tests or external tools. Output the complete solution as "
        "fenced blocks, one block per file. The fence line must contain exactly "
        "the relative filename, with no language tag and no angle brackets. "
        "Example for " + example_file + ":\n"
        "```" + example_file + "\n<file contents>\n```\n"
        "Do not omit files; do not repeat a file; do not include other fenced "
        "blocks. Required files: " + files + "."
    )
    user = (
        f"LANGUAGE: {lang}\n"
        f"SUBMISSION FILES: {files}\n"
        f"BUILD/RUN INSTRUCTIONS: {lcfg['language_note']}\n\n"
        "=== FROZEN TASK SPECIFICATION ===\n" + spec + "\n"
        "=== LANGUAGE REFERENCE ===\n" + docs + "\n"
        "=== PUBLIC EXAMPLES ===\n" + public_txt + "\n"
        "=== END ===\n"
        "Write the complete solution now. Return only the required fenced file blocks."
    )
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


def classify_usage(usage: dict | None) -> dict:
    usage = usage or {}
    prompt = int(usage.get("prompt_tokens", 0) or 0)
    completion = int(usage.get("completion_tokens", 0) or 0)
    total = int(usage.get("total_tokens", 0) or 0)
    details = usage.get("completion_tokens_details") or {}
    reasoning = int(details.get("reasoning_tokens", 0) or 0)
    output = completion - reasoning
    anomaly = output < 0
    if anomaly:
        output = None
    cost = usage.get("cost", 0)
    try:
        cost_f = float(cost or 0)
    except Exception:
        cost_f = 0.0
    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "reasoning_tokens": reasoning,
        "output_tokens": output,
        "total_tokens": total,
        "cost_usd": cost_f,
        "usage_anomaly": anomaly,
    }


def make_feedback(eval_res: dict | None, parse_result: dict | None,
                  expected_files: list[str]) -> str:
    if parse_result is not None and not parse_result.get("ok"):
        return format_parse_feedback(parse_result, expected_files)
    if eval_res is None:
        return ""
    if not eval_res.get("compile_ok", True):
        c = eval_res.get("compile") or {}
        return (f"Compilation failed (exit {c.get('returncode')}):\n"
                f"STDOUT:\n{(c.get('stdout') or '')[:3000]}\n"
                f"STDERR:\n{(c.get('stderr') or '')[:6000]}\n")[:9000]
    public_results = eval_res.get("public_results") or []
    if public_results and not all(r.get("pass") for r in public_results):
        lines = ["Public test results:"]
        for r in public_results:
            if r.get("pass"):
                lines.append(f"- {r['id']}: PASS")
            else:
                lines.append(f"- {r['id']}: FAIL (exit {r.get('returncode')})")
                lines.append("  INPUT:\n  " + str(r.get("input", "")).replace("\n", "\n  "))
                lines.append("  EXPECTED:\n  " + str(r.get("expected", "")).replace("\n", "\n  "))
                lines.append("  ACTUAL:\n  " + str(r.get("actual", "")).replace("\n", "\n  "))
                if r.get("stderr"):
                    lines.append("  STDERR:\n  " + str(r["stderr"])[:1000].replace("\n", "\n  "))
        return ("\n".join(lines))[:12000]
    if eval_res.get("public_all_pass") and not eval_res.get("hidden_all_pass"):
        return ("Public examples pass, but the hidden test suite failed. "
                "Review the specification invariants and edge cases; hidden test "
                "inputs and expected outputs are not disclosed.")
    return ""


def post_chat(api_key: str, cfg: dict, model_key: str, messages: list[dict],
              seed: int) -> tuple[dict, float, dict]:
    spec = cfg["models"][model_key]
    slug = spec["openrouter_id"]
    if not slug.endswith(":free"):
        raise RuntimeError(f"non-free model slug refused: {slug}")
    max_tokens = int(spec.get("max_tokens", 32768))
    if max_tokens <= 0 or max_tokens > int(spec.get("max_completion_tokens", max_tokens)):
        raise RuntimeError(f"invalid max_tokens bound for {model_key}: {max_tokens}")
    payload = {
        "model": slug,
        "messages": messages,
        "temperature": 0.0,
        "seed": seed,
        "max_tokens": max_tokens,
        "stream": False,
        "usage": {"include": True},
        "provider": cfg["provider_request_guard"],
    }
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        API_URL, data=body,
        headers={
            "Authorization": "Bearer " + api_key,
            "Content-Type": "application/json",
            "User-Agent": "aion-operation-blood-phase02b",
        },
        method="POST",
    )
    start = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=int(spec.get("request_timeout_seconds", 600))) as r:
            raw = r.read()
            status = r.status
    except urllib.error.HTTPError as e:
        err_body = e.read()
        raise ProviderCallError(
            f"HTTP {e.code}: {err_body[:1000].decode('utf-8', 'replace')}",
            {"http_status": e.code, "raw_body": err_body, "request_payload": payload},
        ) from e
    except Exception as e:
        raise ProviderCallError(
            f"transport error: {type(e).__name__}: {e}",
            {"http_status": None, "raw_body": b"", "request_payload": payload},
        ) from e
    elapsed = time.perf_counter() - start
    try:
        doc = json.loads(raw)
    except Exception as e:
        raise ProviderCallError(
            f"invalid JSON response (status {status}): {raw[:300]!r}",
            {"http_status": status, "raw_body": raw, "request_payload": payload},
        ) from e
    meta = {
        "http_status": status,
        "raw_bytes": len(raw),
        "raw_body": raw,
        "request_payload": payload,
    }
    return doc, elapsed, meta


def evaluate_candidate(
    cfg: dict, tools_dir: Path, docker_image: str,
    session_work: Path, attempt_no: int, files: dict[str, str],
    lang: str, public_cases: list[dict], hidden_cases: list[dict],
    session_out: Path,
) -> dict:
    lcfg = cfg["languages"][lang]
    work = session_work / f"attempt_{attempt_no}"
    work.mkdir(parents=True, exist_ok=True)
    (work / "tmp").mkdir(exist_ok=True)
    for name, content in files.items():
        if "/" in name or "\\" in name or name in ("..", "."):
            raise RuntimeError(f"unsafe submission filename: {name}")
        (work / name).write_text(content)

    compile_rec = None
    compile_ok = True
    compile_timeout = int(cfg["safety"]["compile_timeout_seconds"])
    run_timeout = int(cfg["safety"]["run_timeout_seconds"])
    mem_guard = int(cfg["safety"]["memory_guard_bytes"])
    if lcfg["compile_command"]:
        compile_rec = sandbox.sandbox_run(
            workdir=work, tools_dir=tools_dir, argv=lcfg["compile_command"],
            timeout=compile_timeout, extra_env=lcfg.get("compile_env"),
            check_mem=True, mem_guard_bytes=mem_guard, image=docker_image,
        )
        compile_ok = (compile_rec["returncode"] == 0 and not compile_rec["timed_out"])
        if lang in ("rust", "blood"):
            compile_ok = compile_ok and (work / "solution").exists()
        log_dir = session_out / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        (log_dir / f"attempt_{attempt_no}_compile.stdout.txt").write_text(compile_rec["stdout"])
        (log_dir / f"attempt_{attempt_no}_compile.stderr.txt").write_text(compile_rec["stderr"])

    public_results = []
    hidden_results = []
    if compile_ok:
        run_cmd = lcfg["run_command"]
        for case in public_cases:
            data = case["input"].encode("utf-8")
            rec = sandbox.sandbox_run(
                workdir=work, tools_dir=tools_dir, argv=run_cmd,
                stdin_data=data, timeout=run_timeout, image=docker_image,
            )
            if rec["stdin_bytes"] != len(data) or rec["stdin_sha256"] != sha256_bytes(data):
                raise RuntimeError("harness failed to hand case input to sandbox_run")
            passed = (rec["returncode"] == 0 and not rec["timed_out"]
                      and rec["stdout"] == case["expected"])
            public_results.append({
                "id": case["id"], "pass": passed,
                "returncode": rec["returncode"], "timed_out": rec["timed_out"],
                "elapsed_s": rec["elapsed_s"], "max_rss_bytes": rec["max_rss_bytes"],
                "stdin_bytes": rec["stdin_bytes"], "stdin_sha256": rec["stdin_sha256"],
                "input": case["input"], "expected": case["expected"],
                "actual": rec["stdout"][:12000], "stderr": rec["stderr"][:4000],
                "actual_sha256": sha256_text(rec["stdout"]),
                "expected_sha256": sha256_text(case["expected"]),
            })
        for case in hidden_cases:
            data = case["input"].encode("utf-8")
            rec = sandbox.sandbox_run(
                workdir=work, tools_dir=tools_dir, argv=run_cmd,
                stdin_data=data, timeout=run_timeout, image=docker_image,
            )
            if rec["stdin_bytes"] != len(data) or rec["stdin_sha256"] != sha256_bytes(data):
                raise RuntimeError("harness failed to hand hidden input to sandbox_run")
            passed = (rec["returncode"] == 0 and not rec["timed_out"]
                      and rec["stdout"] == case["expected"])
            hidden_results.append({
                "id": case["id"], "pass": passed,
                "returncode": rec["returncode"], "timed_out": rec["timed_out"],
                "elapsed_s": rec["elapsed_s"], "max_rss_bytes": rec["max_rss_bytes"],
                "stdin_bytes": rec["stdin_bytes"], "stdin_sha256": rec["stdin_sha256"],
                "expected_sha256": sha256_text(case["expected"]),
                "actual_sha256": sha256_text(rec["stdout"]),
                "actual_chars": len(rec["stdout"]),
                "stderr_sha256": sha256_text(rec["stderr"]),
            })
    public_all = bool(public_results) and all(r["pass"] for r in public_results)
    hidden_all = bool(hidden_results) and all(r["pass"] for r in hidden_results)
    return {
        "compile_ok": compile_ok,
        "compile": None if compile_rec is None else {
            "returncode": compile_rec["returncode"],
            "timed_out": compile_rec["timed_out"],
            "elapsed_s": compile_rec["elapsed_s"],
            "max_rss_bytes": compile_rec["max_rss_bytes"],
            "stdout": compile_rec["stdout"][:4000],
            "stderr": compile_rec["stderr"][:4000],
            "stdin_bytes": compile_rec["stdin_bytes"],
        },
        "public_results": public_results,
        "hidden_results": hidden_results,
        "public_all_pass": public_all,
        "hidden_all_pass": hidden_all,
    }


def _new_state(trial: dict, cfg: dict, messages: list[dict]) -> dict:
    return {
        "session_id": trial["session_id"],
        "order": trial["order"],
        "model": trial["model"],
        "language": trial["language"],
        "repetition": trial["repetition"],
        "trial_seed": trial["trial_seed"],
        "harness_version": HARNESS_VERSION,
        "status": "in_progress",
        "started_at_utc": utcnow(),
        "finished_at_utc": None,
        "messages": messages,
        "attempts": [],
        "next_attempt": 1,
        "inflight": None,
        "requests_used": 0,
        "cost_usd": 0.0,
        "attempts_used": 0,
        "first_attempt_correctness": None,
        "final_correctness": None,
        "first_attempt_public_pass": None,
        "first_attempt_hidden_pass": None,
        "final_public_pass": None,
        "final_hidden_pass": None,
        "stopped_reason": None,
        "error": None,
        "tokens": {
            "prompt": 0, "completion": 0, "total": 0,
            "reasoning": 0, "output": 0, "usage_anomalies": 0,
            "diagnostic_est": 0,
        },
        "latency_s": {"api": 0.0, "compile": 0.0, "tests": 0.0, "total": 0.0},
        "max_rss_bytes": {"compile": None, "test_run": None},
    }


def _session_record(state: dict) -> dict:
    rec = {k: v for k, v in state.items()
           if k not in ("messages", "next_attempt", "inflight")}
    rec["attempts_used"] = len(state["attempts"])
    return rec


def _sync_results(results: dict, results_path: Path, states: dict) -> None:
    by_sid = {s["session_id"]: _session_record(s) for s in states.values()}
    results["sessions"] = sorted(by_sid.values(), key=lambda x: x["order"])
    results["meta"]["inference_requests"] = sum(int(s.get("requests_used", 0)) for s in by_sid.values())
    results["meta"]["total_cost_usd"] = round(sum(float(s.get("cost_usd", 0)) for s in by_sid.values()), 6)
    # Include total cost in session records too.
    for rec in results["sessions"]:
        rec["cost_usd"] = round(float(rec.get("cost_usd", 0)), 6)
    write_json(results_path, results)


def run_sessions(
    trials: list[dict], cfg: dict, public_cases: list[dict], hidden_cases: list[dict],
    *, out_root: Path, api_key: str = "", call_fn=None,
    evaluate_fn=None, resume: bool = True,
    tools_dir: Path | None = None, docker_image: str = "phase02-sandbox:local",
) -> dict:
    out_root = Path(out_root)
    out_root.mkdir(parents=True, exist_ok=True)
    (out_root / "raw").mkdir(exist_ok=True)
    (out_root / "requests").mkdir(exist_ok=True)
    (out_root / "sessions").mkdir(exist_ok=True)
    results_path = out_root / "phase02b_results.json"
    results = read_json(results_path, None) if resume else None
    if results is None:
        results = {
            "phase": cfg.get("phase", "operation-blood-001/phase02b"),
            "runner": {
                "harness_version": HARNESS_VERSION,
                "started_at_utc": utcnow(),
                "github_run_id": os.environ.get("GITHUB_RUN_ID"),
                "github_sha": os.environ.get("GITHUB_SHA"),
                "github_repo": os.environ.get("GITHUB_REPOSITORY"),
            },
            "sessions": [],
            "meta": {
                "inference_requests": 0,
                "total_cost_usd": 0.0,
                "max_inference_requests": int(cfg["experimental_design"]["max_inference_requests"]),
            },
        }
    if call_fn is None:
        call_fn = lambda key, model, msgs, seed: post_chat(key, cfg, model, msgs, seed)
    if evaluate_fn is None:
        if tools_dir is None:
            raise RuntimeError("tools_dir is required for production evaluation")
        def evaluate_fn(session_work, attempt_no, files, lang, pub, hid, session_out):
            return evaluate_candidate(cfg, Path(tools_dir), docker_image,
                                      session_work, attempt_no, files, lang,
                                      pub, hid, session_out)
    max_attempts = int(cfg["experimental_design"]["max_attempts_per_session"])
    max_requests = int(cfg["experimental_design"]["max_inference_requests"])
    states: dict[str, dict] = {}
    if resume:
        for trial in trials:
            sp = out_root / "sessions" / f"{trial['order']:02d}_{trial['session_id']}" / "checkpoint.json"
            if sp.exists():
                states[trial["session_id"]] = read_json(sp)
    work_root = Path(tempfile.mkdtemp(prefix="phase02b-work-"))
    try:
        for trial in trials:
            sid = trial["session_id"]
            sess_out = out_root / "sessions" / f"{trial['order']:02d}_{sid}"
            sess_out.mkdir(parents=True, exist_ok=True)
            state_path = sess_out / "checkpoint.json"
            state = states.get(sid)
            if state is None:
                messages = build_messages(cfg, trial, public_cases)
                state = _new_state(trial, cfg, messages)
                write_json(state_path, state)
            elif state.get("status") != "completed" and state.get("inflight"):
                inf = state["inflight"]
                state["attempts"].append({
                    "attempt": int(inf["attempt"]),
                    "requested_at_utc": inf.get("requested_at_utc"),
                    "outcome": "interrupted",
                    "error": "interrupted_in_flight",
                    "api": None,
                    "response_file": None,
                    "parse_ok": False,
                    "eval": None,
                    "feedback_file": None,
                })
                state["next_attempt"] = int(inf["attempt"]) + 1
                state["inflight"] = None
                state["attempts_used"] = len(state["attempts"])
                write_json(state_path, state)
            states[sid] = state
            if state["status"] == "completed":
                _sync_results(results, results_path, states)
                print(f"[session {trial['order']:02d}] {sid} skipped (completed: {state['stopped_reason']})", flush=True)
                continue
            sess_work = work_root / f"{trial['order']:02d}_{sid}"
            sess_work.mkdir(parents=True, exist_ok=True)
            while state["next_attempt"] <= max_attempts:
                total_requests = sum(int(s.get("requests_used", 0)) for s in states.values())
                if total_requests >= max_requests:
                    state["stopped_reason"] = "global_inference_limit"
                    break
                attempt_no = int(state["next_attempt"])
                state["inflight"] = {
                    "attempt": attempt_no,
                    "requested_at_utc": utcnow(),
                    "seed": trial["trial_seed"] + attempt_no,
                }
                state["requests_used"] += 1
                write_json(state_path, state)
                messages = state["messages"]
                try:
                    doc, api_elapsed, http_meta = call_fn(
                        api_key, trial["model"], messages, trial["trial_seed"] + attempt_no)
                except ProviderCallError as e:
                    attempt = {
                        "attempt": attempt_no,
                        "requested_at_utc": utcnow(),
                        "outcome": "provider_error",
                        "error": str(e),
                        "api": {
                            "http_status": e.meta.get("http_status"),
                            "raw_bytes": len(e.meta.get("raw_body") or b""),
                            "raw_sha256": sha256_bytes(e.meta.get("raw_body") or b""),
                        },
                        "response_file": None,
                        "parse_ok": False,
                        "eval": None,
                        "feedback_file": None,
                    }
                    state["attempts"].append(attempt)
                    state["next_attempt"] = attempt_no + 1
                    state["inflight"] = None
                    state["attempts_used"] = len(state["attempts"])
                    if attempt_no == 1:
                        state["first_attempt_correctness"] = False
                        state["first_attempt_public_pass"] = False
                        state["first_attempt_hidden_pass"] = False
                    state["final_correctness"] = False
                    state["final_public_pass"] = False
                    state["final_hidden_pass"] = False
                    write_json(state_path, state)
                    _sync_results(results, results_path, states)
                    continue
                except Exception:
                    write_json(state_path, state)
                    raise
                raw_body = http_meta.get("raw_body")
                if raw_body is None:
                    raw_body = (json.dumps(doc, indent=2) + "\n").encode("utf-8")
                raw_file = out_root / "raw" / f"{trial['order']:02d}_{sid}_attempt{attempt_no}.json"
                write_bytes_atomic(raw_file, raw_body)
                request_file = out_root / "requests" / f"{trial['order']:02d}_{sid}_attempt{attempt_no}.json"
                request_payload = http_meta.get("request_payload")
                request_meta = {
                    "attempt": attempt_no,
                    "model": trial["model"],
                    "model_slug": cfg["models"][trial["model"]]["openrouter_id"],
                    "max_tokens": int(cfg["models"][trial["model"]].get("max_tokens", 32768)),
                    "seed": trial["trial_seed"] + attempt_no,
                    "provider_guard": cfg["provider_request_guard"],
                    "request_payload": request_payload,
                    "request_payload_sha256": sha256_text(json.dumps(request_payload, sort_keys=True)) if request_payload is not None else None,
                    "message_count": len(messages),
                }
                write_json(request_file, request_meta)
                choice = (doc.get("choices") or [{}])[0]
                message = choice.get("message") or {}
                content = message.get("content") or ""
                if not isinstance(content, str):
                    content = str(content)
                finish_reason = choice.get("finish_reason")
                choice_error = choice.get("error")
                usage = classify_usage(doc.get("usage"))
                api_rec = {
                    "latency_s": round(float(api_elapsed), 3),
                    "latency_estimated": bool(http_meta.get("latency_estimated", False)),
                    "latency_source": http_meta.get("latency_source", "client_timer"),
                    "http_status": http_meta.get("http_status"),
                    "response_id": doc.get("id"),
                    "response_model": doc.get("model"),
                    "provider": doc.get("provider"),
                    "finish_reason": finish_reason,
                    "native_finish_reason": choice.get("native_finish_reason"),
                    "usage": doc.get("usage") or {},
                    "raw_bytes": len(raw_body),
                    "raw_sha256": sha256_bytes(raw_body),
                }
                attempt = {
                    "attempt": attempt_no,
                    "requested_at_utc": utcnow(),
                    "outcome": None,
                    "error": None,
                    "api": api_rec,
                    "response_file": str(raw_file.relative_to(out_root)),
                    "response_content_sha256": sha256_text(content),
                    "content_chars": len(content),
                    "parse_ok": False,
                    "parse_errors": [],
                    "missing_files": [],
                    "eval": None,
                    "feedback_file": None,
                    "feedback_chars": 0,
                    "feedback_est_tokens": 0,
                    "tokens": usage,
                }
                state["tokens"]["prompt"] += usage["prompt_tokens"]
                state["tokens"]["completion"] += usage["completion_tokens"]
                state["tokens"]["total"] += usage["total_tokens"]
                state["tokens"]["reasoning"] += usage["reasoning_tokens"]
                if usage["output_tokens"] is not None:
                    state["tokens"]["output"] += usage["output_tokens"]
                if usage["usage_anomaly"]:
                    state["tokens"]["usage_anomalies"] += 1
                state["latency_s"]["api"] += api_elapsed
                state["cost_usd"] += usage["cost_usd"]
                if usage["cost_usd"] > 0:
                    raise FatalCostError(f"paid inference detected in {sid}: cost={usage['cost_usd']}")

                if choice_error or finish_reason == "error":
                    attempt["outcome"] = "provider_error"
                    attempt["error"] = json.dumps(choice_error or {"finish_reason": finish_reason})
                    state["attempts"].append(attempt)
                    state["next_attempt"] = attempt_no + 1
                    state["inflight"] = None
                    state["attempts_used"] = len(state["attempts"])
                    if attempt_no == 1:
                        state["first_attempt_correctness"] = False
                        state["first_attempt_public_pass"] = False
                        state["first_attempt_hidden_pass"] = False
                    state["final_correctness"] = False
                    state["final_public_pass"] = False
                    state["final_hidden_pass"] = False
                    write_json(state_path, state)
                    _sync_results(results, results_path, states)
                    continue

                parse_result = parse_submission(
                    content,
                    cfg["languages"][trial["language"]]["submission_files"],
                    language=trial["language"],
                )
                attempt["parse_ok"] = bool(parse_result["ok"])
                attempt["parse_errors"] = parse_result["errors"]
                attempt["missing_files"] = [f for f in cfg["languages"][trial["language"]]["submission_files"]
                                            if f not in parse_result["files"]]
                attempt["truncated"] = bool(parse_result.get("truncated"))
                if not parse_result["ok"]:
                    if finish_reason == "length":
                        attempt["outcome"] = "truncated_no_content" if not content else "truncated_parse_error"
                    else:
                        attempt["outcome"] = "parse_error"
                    feedback = format_parse_feedback(
                        parse_result,
                        cfg["languages"][trial["language"]]["submission_files"],
                    )
                    fb_file = sess_out / f"attempt_{attempt_no}_feedback.txt"
                    fb_file.write_text(feedback)
                    attempt["feedback_file"] = str(fb_file.relative_to(out_root))
                    attempt["feedback_chars"] = len(feedback)
                    attempt["feedback_est_tokens"] = est_tokens(feedback)
                    state["tokens"]["diagnostic_est"] += attempt["feedback_est_tokens"]
                    state["messages"].append({"role": "assistant", "content": content})
                    state["messages"].append({"role": "user", "content": feedback})
                    state["attempts"].append(attempt)
                    state["next_attempt"] = attempt_no + 1
                    state["inflight"] = None
                    state["attempts_used"] = len(state["attempts"])
                    if attempt_no == 1:
                        state["first_attempt_correctness"] = False
                        state["first_attempt_public_pass"] = False
                        state["first_attempt_hidden_pass"] = False
                    state["final_correctness"] = False
                    state["final_public_pass"] = False
                    state["final_hidden_pass"] = False
                    write_json(state_path, state)
                    _sync_results(results, results_path, states)
                    continue

                # Persist exact extracted submission files as evidence.
                files_dir = sess_out / f"attempt_{attempt_no}" / "files"
                files_dir.mkdir(parents=True, exist_ok=True)
                for name, body in parse_result["files"].items():
                    write_bytes_atomic(files_dir / name, body.encode("utf-8"))
                attempt["extracted_files"] = sorted(parse_result["files"])

                eval_res = evaluate_fn(
                    sess_work, attempt_no, parse_result["files"], trial["language"],
                    public_cases, hidden_cases, sess_out,
                )
                attempt["eval"] = eval_res
                if eval_res.get("compile"):
                    state["latency_s"]["compile"] += float(eval_res["compile"].get("elapsed_s") or 0)
                    cr = eval_res["compile"].get("max_rss_bytes")
                    if cr is not None:
                        state["max_rss_bytes"]["compile"] = max(
                            state["max_rss_bytes"]["compile"] or 0, cr)
                for rr in (eval_res.get("public_results") or []) + (eval_res.get("hidden_results") or []):
                    state["latency_s"]["tests"] += float(rr.get("elapsed_s") or 0)
                    rss = rr.get("max_rss_bytes")
                    if rss is not None:
                        state["max_rss_bytes"]["test_run"] = max(
                            state["max_rss_bytes"]["test_run"] or 0, rss)
                correct = bool(eval_res["public_all_pass"] and eval_res["hidden_all_pass"])
                if not eval_res["compile_ok"]:
                    attempt["outcome"] = "compile_error"
                elif correct:
                    attempt["outcome"] = "pass"
                else:
                    attempt["outcome"] = "test_fail"
                if attempt_no == 1:
                    state["first_attempt_correctness"] = correct
                    state["first_attempt_public_pass"] = eval_res["public_all_pass"]
                    state["first_attempt_hidden_pass"] = eval_res["hidden_all_pass"]
                state["final_correctness"] = correct
                state["final_public_pass"] = eval_res["public_all_pass"]
                state["final_hidden_pass"] = eval_res["hidden_all_pass"]

                feedback = make_feedback(
                    eval_res, None,
                    cfg["languages"][trial["language"]]["submission_files"],
                )
                if feedback:
                    fb_file = sess_out / f"attempt_{attempt_no}_feedback.txt"
                    fb_file.write_text(feedback)
                    attempt["feedback_file"] = str(fb_file.relative_to(out_root))
                    attempt["feedback_chars"] = len(feedback)
                    attempt["feedback_est_tokens"] = est_tokens(feedback)
                    state["tokens"]["diagnostic_est"] += attempt["feedback_est_tokens"]
                    state["messages"].append({"role": "assistant", "content": content})
                    state["messages"].append({"role": "user", "content": feedback})
                state["attempts"].append(attempt)
                state["next_attempt"] = attempt_no + 1
                state["inflight"] = None
                state["attempts_used"] = len(state["attempts"])
                if correct:
                    state["stopped_reason"] = "all_pass"
                    write_json(state_path, state)
                    _sync_results(results, results_path, states)
                    break
                write_json(state_path, state)
                _sync_results(results, results_path, states)

            if state["status"] != "completed":
                if state["stopped_reason"] is None:
                    state["stopped_reason"] = "max_attempts"
                state["status"] = "completed"
                state["finished_at_utc"] = utcnow()
                state["latency_s"]["total"] = round(
                    state["latency_s"]["api"] + state["latency_s"]["compile"]
                    + state["latency_s"]["tests"], 3)
                state["latency_s"] = {k: round(float(v), 3) for k, v in state["latency_s"].items()}
                if state["first_attempt_correctness"] is None:
                    state["first_attempt_correctness"] = False
                    state["first_attempt_public_pass"] = False
                    state["first_attempt_hidden_pass"] = False
                if state["final_correctness"] is None:
                    state["final_correctness"] = False
                    state["final_public_pass"] = False
                    state["final_hidden_pass"] = False
                write_json(state_path, state)
                _sync_results(results, results_path, states)
                print(
                    f"[session {trial['order']:02d}] {sid} attempts={state['attempts_used']} "
                    f"stop={state['stopped_reason']} first={state['first_attempt_correctness']} "
                    f"final={state['final_correctness']}",
                    flush=True,
                )
        _sync_results(results, results_path, states)
    finally:
        shutil.rmtree(work_root, ignore_errors=True)
    return results
