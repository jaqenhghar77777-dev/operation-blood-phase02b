"""Phase 02B acceptance-gate runner. No model inference is performed."""
from __future__ import annotations

import argparse
import base64
import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from . import runner, sandbox
from .runner import HIDDEN_SHA256, INSTRUMENT_ROOT, read_json, sha256_bytes, sha256_text, write_json
from .version import HARNESS_VERSION

REPO_ROOT = INSTRUMENT_ROOT.parent


def utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_hidden_cases(path_arg: str | None) -> tuple[list[dict], dict]:
    env_b64 = os.environ.get("BLOOD_HIDDEN_CASES_B64", "")
    if env_b64:
        raw = base64.b64decode(env_b64 + "=" * (-len(env_b64) % 4))
        source = "github_secret:BLOOD_HIDDEN_CASES_B64"
    elif path_arg:
        raw = Path(path_arg).read_bytes()
        source = "local_file:" + str(path_arg)
    else:
        raise RuntimeError("hidden cases not provided (env secret or --hidden-cases)")
    digest = sha256_bytes(raw)
    if digest != HIDDEN_SHA256:
        raise RuntimeError(f"hidden cases hash mismatch: {digest} != {HIDDEN_SHA256}")
    cases = json.loads(raw)["cases"]
    return cases, {"sha256": digest, "source": source, "count": len(cases)}


def host_version(argv: list[str], env: dict | None = None) -> str:
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=20, env=env)
        out = p.stdout.strip() or p.stderr.strip()
        return out.splitlines()[0] if out else "UNKNOWN"
    except Exception as e:
        return f"ERROR {type(e).__name__}: {e}"


def fetch_json(url: str, timeout: int = 60) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": "aion-operation-blood-phase02b-gates"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def verify_free_endpoints(cfg: dict) -> dict:
    models = fetch_json("https://openrouter.ai/api/v1/models")["data"]
    by_id = {m["id"]: m for m in models}
    report = {"verified": False, "models": {}}
    ok = True
    for key, spec in cfg["models"].items():
        mid = spec["openrouter_id"]
        entry = {"id": mid}
        if not mid.endswith(":free"):
            entry["error"] = "not :free"
            ok = False
            report["models"][key] = entry
            continue
        m = by_id.get(mid)
        if not m:
            entry["error"] = "not listed"
            ok = False
            report["models"][key] = entry
            continue
        pricing = m.get("pricing", {})
        listed_free = (str(pricing.get("prompt")) in ("0", "0.0")
                       and str(pricing.get("completion")) in ("0", "0.0"))
        ep = fetch_json(f"https://openrouter.ai/api/v1/models/{mid}/endpoints")["data"]
        eps = ep.get("endpoints", [])
        eps_zero = bool(eps) and all(
            str(e.get("pricing", {}).get("prompt")) in ("0", "0.0")
            and str(e.get("pricing", {}).get("completion")) in ("0", "0.0")
            for e in eps)
        ok = ok and listed_free and eps_zero
        entry.update({
            "listed_free": listed_free,
            "pricing": pricing,
            "endpoint_count": len(eps),
            "all_endpoints_zero_priced": eps_zero,
            "endpoints": [{
                "provider_name": e.get("provider_name"),
                "name": e.get("name"),
                "pricing": e.get("pricing"),
                "status": e.get("status"),
                "uptime_last_30m": e.get("uptime_last_30m"),
            } for e in eps],
        })
        report["models"][key] = entry
    report["verified"] = ok
    report["provider_guard"] = cfg["provider_request_guard"]
    return report


def preflight(cfg: dict, tools_dir: Path, docker_image: str, docker: str, out_root: Path) -> dict:
    versions = {
        "arch": os.uname().machine,
        "python": host_version(["python3", "--version"]),
        "rust": host_version([str(tools_dir / "cargo" / "bin" / "rustc"), "--version"], env={
            "PATH": "/usr/bin:/bin",
            "HOME": str(Path(tempfile.gettempdir())),
            "RUSTUP_HOME": str(tools_dir / "rustup"),
            "CARGO_HOME": str(tools_dir / "cargo"),
        }),
        "blood": host_version([str(tools_dir / "blood" / "blood"), "--version"]),
        "clang": host_version(["/usr/bin/clang", "--version"]),
        "docker": host_version([docker, "--version"]),
    }
    mem = sandbox.mem_available_bytes()
    endpoints = verify_free_endpoints(cfg)
    rec = {
        "checked_at_utc": utcnow(),
        "harness_version": HARNESS_VERSION,
        "versions": versions,
        "mem_available_bytes": mem,
        "mem_guard_bytes": cfg["safety"]["memory_guard_bytes"],
        "mem_guard_ok": mem >= cfg["safety"]["memory_guard_bytes"],
        "endpoint_verification": endpoints,
    }
    rec["ok"] = bool(
        versions["arch"] == "aarch64"
        and rec["mem_guard_ok"]
        and endpoints.get("verified")
        and rec["versions"]["docker"].startswith("Docker version")
    )
    write_json(out_root / "preflight.json", rec)
    return rec


def preflight_sandbox_probe(cfg: dict, tools_dir: Path, docker_image: str, docker: str,
                            out_root: Path) -> dict:
    base = Path(tempfile.mkdtemp(prefix="phase02b-probe-"))
    work = base / "work"
    work.mkdir(); (work / "tmp").mkdir()
    private = Path(tempfile.mkdtemp(prefix="phase02b-private-"))
    secret_path = private / "secret.txt"
    secret_path.write_text("PHASE02B_PRIVATE_PROBE_SECRET\n")
    probe = work / "probe.py"
    probe.write_text(f'''\nimport json, os, socket
r = {{}}
r["arch"] = os.uname().machine
r["uid"] = os.getuid()
try:
    os.listdir("/root"); r["root_list"] = "ALLOWED"
except Exception:
    r["root_list"] = "DENIED"
r["host_workspace_absent"] = not os.path.exists("/home/runner/work")
r["tools_present"] = os.path.exists("/tools/blood/blood")
r["secret_path_exists"] = os.path.exists({str(secret_path)!r})
try:
    open({str(secret_path)!r}).read(1); r["secret_read"] = "ALLOWED"
except Exception:
    r["secret_read"] = "DENIED"
try:
    open("/usr/pwn_probe", "w").write("x"); r["usr_write"] = "ALLOWED"
except Exception:
    r["usr_write"] = "DENIED"
try:
    open("/work/ok.txt", "w").write("ok"); r["work_write"] = "ALLOWED"
except Exception:
    r["work_write"] = "DENIED"
try:
    s = socket.create_connection(("1.1.1.1", 80), timeout=2); r["network_connect"] = "ALLOWED"; s.close()
except Exception:
    r["network_connect"] = "DENIED"
r["api_key_env"] = "PRESENT" if "OPENROUTER_API_KEY" in os.environ else "ABSENT"
r["hidden_env"] = "PRESENT" if "BLOOD_HIDDEN_CASES_B64" in os.environ else "ABSENT"
r["pid"] = os.getpid()
r["proc_pids"] = sorted([int(x) for x in os.listdir("/proc") if x.isdigit()])
print(json.dumps(r))
''')
    rec = sandbox.sandbox_run(
        workdir=work, tools_dir=tools_dir, argv=["python3", "probe.py"],
        timeout=30, measure=False, docker=docker, image=docker_image,
    )
    try:
        result = json.loads(rec["stdout"].strip().splitlines()[-1])
    except Exception:
        result = {"parse_error": rec["stdout"][:500], "stderr": rec["stderr"][:500]}
    expected = {
        "arch": "aarch64", "root_list": "DENIED", "host_workspace_absent": True,
        "tools_present": True, "secret_path_exists": False, "secret_read": "DENIED",
        "usr_write": "DENIED", "work_write": "ALLOWED", "network_connect": "DENIED",
        "api_key_env": "ABSENT", "hidden_env": "ABSENT",
    }
    checks = {k: result.get(k) == v for k, v in expected.items()}
    checks["returncode_zero"] = rec["returncode"] == 0
    checks["not_timed_out"] = not rec["timed_out"]
    checks["pid_list_small"] = isinstance(result.get("proc_pids"), list) and len(result["proc_pids"]) < 20
    out = {
        "ok": all(checks.values()),
        "checks": checks,
        "probe": result,
        "raw": {k: rec[k] for k in ("returncode", "elapsed_s", "stdin_bytes", "stdout", "stderr")},
    }
    shutil.rmtree(base, ignore_errors=True)
    shutil.rmtree(private, ignore_errors=True)
    write_json(out_root / "sandbox_probe.json", out)
    return out


def sandbox_protocol_tests(cfg: dict, tools_dir: Path, docker_image: str,
                           docker: str, out_root: Path) -> dict:
    base = Path(tempfile.mkdtemp(prefix="phase02b-sandbox-"))
    work = base / "work"
    work.mkdir(); (work / "tmp").mkdir()
    (work / "echo.py").write_text("import sys\nsys.stdout.buffer.write(sys.stdin.buffer.read())\n")
    (work / "exit_probe.py").write_text(
        "import sys\nsys.stdout.write('OUT\\n')\nsys.stderr.write('ERR\\n')\nsys.exit(7)\n")
    (work / "sleep_probe.py").write_text("import time\ntime.sleep(30)\nprint('DONE')\n")
    stdin_value = b"PHASE02B_STDIN_OK\nsecond line\twith tab\n"

    # Reproduce the original Phase 02 failure by importing the exact old runner.
    old_path = REPO_ROOT / "recovered" / "phase02-6980e70" / "harness" / "bench_runner.py"
    spec = importlib.util.spec_from_file_location("phase02_recovered_runner", old_path)
    old = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(old)
    old.TOOLS = tools_dir
    old.DOCKER = docker
    old.DOCKER_IMAGE = docker_image
    old.RUNNER_TEMP = Path(tempfile.gettempdir())
    old_rec = old.sandbox_run(work, ["python3", "echo.py"], stdin_data=stdin_value,
                              timeout=15, measure=False)
    new_rec = sandbox.sandbox_run(
        workdir=work, tools_dir=tools_dir, argv=["python3", "echo.py"],
        stdin_data=stdin_value, timeout=15, measure=False,
        docker=docker, image=docker_image,
    )
    repro = {
        "old_runner_returncode": old_rec["returncode"],
        "old_runner_stdout": old_rec["stdout"],
        "old_runner_stderr": old_rec["stderr"],
        "old_runner_timed_out": old_rec["timed_out"],
        "old_runner_stdin_bytes": len(stdin_value),
        "old_reproduced_empty_stdout": bool(
            old_rec["returncode"] == 0 and old_rec["stdout"] == "" and not old_rec["timed_out"]),
        "new_runner_returncode": new_rec["returncode"],
        "new_runner_stdout": new_rec["stdout"],
        "new_runner_stderr": new_rec["stderr"],
        "new_runner_timed_out": new_rec["timed_out"],
        "new_runner_stdin_bytes": new_rec["stdin_bytes"],
        "new_runner_exact_stdin": bool(
            new_rec["returncode"] == 0 and new_rec["stdout"].encode() == stdin_value
            and not new_rec["timed_out"]),
    }
    write_json(out_root / "old_failure_reproduction.json", repro)

    exit_rec = sandbox.sandbox_run(
        workdir=work, tools_dir=tools_dir, argv=["python3", "exit_probe.py"],
        timeout=15, measure=False, docker=docker, image=docker_image,
    )
    exit_ok = bool(
        exit_rec["returncode"] == 7
        and exit_rec["stdout"] == "OUT\n"
        and "ERR" in exit_rec["stderr"]
        and not exit_rec["timed_out"])

    timeout_rec = sandbox.sandbox_run(
        workdir=work, tools_dir=tools_dir, argv=["python3", "sleep_probe.py"],
        timeout=2, measure=False, docker=docker, image=docker_image,
    )
    container_name = timeout_rec["container_name"]
    check_ps = subprocess.run(
        [docker, "ps", "-aq", "--filter", f"name={container_name}"],
        capture_output=True, text=True, timeout=15,
    )
    timeout_ok = bool(
        timeout_rec["timed_out"] and timeout_rec["returncode"] == 124
        and check_ps.returncode == 0 and check_ps.stdout.strip() == "")

    out = {
        "ok": bool(repro["old_reproduced_empty_stdout"] and repro["new_runner_exact_stdin"]
                   and exit_ok and timeout_ok),
        "old_failure_reproduction": repro,
        "exit_code_and_stderr": {
            "ok": exit_ok,
            "returncode": exit_rec["returncode"],
            "stdout": exit_rec["stdout"],
            "stderr": exit_rec["stderr"],
            "timed_out": exit_rec["timed_out"],
        },
        "timeout_cleanup": {
            "ok": timeout_ok,
            "returncode": timeout_rec["returncode"],
            "timed_out": timeout_rec["timed_out"],
            "elapsed_s": timeout_rec["elapsed_s"],
            "container_name": container_name,
            "container_remaining": check_ps.stdout.strip(),
        },
    }
    shutil.rmtree(base, ignore_errors=True)
    write_json(out_root / "sandbox_tests.json", out)
    return out


def run_unittest(pattern: str, out_path: Path) -> dict:
    tests_dir = INSTRUMENT_ROOT / "tests"
    p = subprocess.run(
        [sys.executable, "-m", "unittest", "discover", "-s", str(tests_dir), "-p", pattern],
        cwd=str(REPO_ROOT), capture_output=True, text=True, timeout=300,
    )
    rec = {
        "pattern": pattern,
        "returncode": p.returncode,
        "ok": p.returncode == 0,
        "stdout_tail": p.stdout[-4000:],
        "stderr_tail": p.stderr[-4000:],
    }
    write_json(out_path, rec)
    return rec


def validate_reference(cfg: dict, lang: str, tools_dir: Path, docker_image: str,
                       docker: str, public_cases: list[dict], hidden_cases: list[dict],
                       out_root: Path) -> dict:
    ref_dir = INSTRUMENT_ROOT / "references" / lang
    work = out_root / "reference_work" / lang
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
    (work / "tmp").mkdir()
    sources = {}
    lcfg = cfg["languages"][lang]
    for fn in lcfg["submission_files"]:
        src = ref_dir / fn
        dst = work / fn
        shutil.copy2(src, dst)
        sources[fn] = {"sha256": sha256_bytes(src.read_bytes()), "bytes": src.stat().st_size}

    compile_rec = None
    compile_ok = True
    if lcfg["compile_command"]:
        compile_rec = sandbox.sandbox_run(
            workdir=work, tools_dir=tools_dir, argv=lcfg["compile_command"],
            timeout=int(cfg["safety"]["compile_timeout_seconds"]),
            extra_env=lcfg.get("compile_env"), check_mem=True,
            mem_guard_bytes=int(cfg["safety"]["memory_guard_bytes"]),
            docker=docker, image=docker_image,
        )
        compile_ok = compile_rec["returncode"] == 0 and not compile_rec["timed_out"]
        if lang in ("rust", "blood"):
            compile_ok = compile_ok and (work / "solution").exists()
        (out_root / "references").mkdir(parents=True, exist_ok=True)
        (out_root / "references" / f"{lang}_compile.stdout.txt").write_text(compile_rec["stdout"])
        (out_root / "references" / f"{lang}_compile.stderr.txt").write_text(compile_rec["stderr"])

    pub_results = []
    hid_results = []
    if compile_ok:
        run_cmd = lcfg["run_command"]
        for case in public_cases:
            data = case["input"].encode("utf-8")
            rec = sandbox.sandbox_run(
                workdir=work, tools_dir=tools_dir, argv=run_cmd,
                stdin_data=data, timeout=int(cfg["safety"]["run_timeout_seconds"]),
                docker=docker, image=docker_image,
            )
            passed = (rec["returncode"] == 0 and not rec["timed_out"]
                      and rec["stdout"] == case["expected"]
                      and rec["stdin_bytes"] == len(data)
                      and rec["stdin_sha256"] == sha256_bytes(data))
            pub_results.append({
                "id": case["id"], "pass": passed,
                "returncode": rec["returncode"], "timed_out": rec["timed_out"],
                "elapsed_s": rec["elapsed_s"], "max_rss_bytes": rec["max_rss_bytes"],
                "stdin_bytes": rec["stdin_bytes"], "stdin_sha256": rec["stdin_sha256"],
                "input": case["input"], "expected": case["expected"],
                "actual": rec["stdout"][:12000], "stderr": rec["stderr"][:4000],
                "expected_sha256": sha256_text(case["expected"]),
                "actual_sha256": sha256_text(rec["stdout"]),
            })
        for case in hidden_cases:
            data = case["input"].encode("utf-8")
            rec = sandbox.sandbox_run(
                workdir=work, tools_dir=tools_dir, argv=run_cmd,
                stdin_data=data, timeout=int(cfg["safety"]["run_timeout_seconds"]),
                docker=docker, image=docker_image,
            )
            passed = (rec["returncode"] == 0 and not rec["timed_out"]
                      and rec["stdout"] == case["expected"]
                      and rec["stdin_bytes"] == len(data)
                      and rec["stdin_sha256"] == sha256_bytes(data))
            hid_results.append({
                "id": case["id"], "pass": passed,
                "returncode": rec["returncode"], "timed_out": rec["timed_out"],
                "elapsed_s": rec["elapsed_s"], "max_rss_bytes": rec["max_rss_bytes"],
                "stdin_bytes": rec["stdin_bytes"], "stdin_sha256": rec["stdin_sha256"],
                "expected_sha256": sha256_text(case["expected"]),
                "actual_sha256": sha256_text(rec["stdout"]),
                "actual_chars": len(rec["stdout"]),
                "stderr_sha256": sha256_text(rec["stderr"]),
            })
    pub_pass = sum(1 for r in pub_results if r["pass"])
    hid_pass = sum(1 for r in hid_results if r["pass"])
    rec = {
        "language": lang,
        "sources": sources,
        "compile": None if compile_rec is None else {
            "returncode": compile_rec["returncode"],
            "timed_out": compile_rec["timed_out"],
            "elapsed_s": compile_rec["elapsed_s"],
            "max_rss_bytes": compile_rec["max_rss_bytes"],
            "stdin_bytes": compile_rec["stdin_bytes"],
            "stdout": compile_rec["stdout"][:2000],
            "stderr": compile_rec["stderr"][:4000],
        },
        "public": {"passed": pub_pass, "total": len(public_cases), "results": pub_results},
        "hidden": {"passed": hid_pass, "total": len(hidden_cases), "results": hid_results},
        "passed": pub_pass + hid_pass,
        "total": len(public_cases) + len(hidden_cases),
        "all_passed": bool(compile_ok and pub_pass == len(public_cases)
                           and hid_pass == len(hidden_cases)),
    }
    (out_root / "references").mkdir(parents=True, exist_ok=True)
    write_json(out_root / "references" / f"{lang}.json", rec)
    return rec


def evidence_scan_and_manifest(out_root: Path, hidden_cases: list[dict]) -> dict:
    forbidden = []
    for c in hidden_cases:
        forbidden.append(c["input"])
        forbidden.append(c["expected"])
    leaks = []
    for p in out_root.rglob("*"):
        if not p.is_file():
            continue
        if p.name in ("evidence_manifest.json", "MANIFEST.sha256"):
            continue
        try:
            text = p.read_text(errors="ignore")
        except Exception:
            continue
        for s in forbidden:
            if s and s in text:
                leaks.append({"file": str(p.relative_to(out_root)), "kind": "hidden_case_content"})
                break
        if "OPENROUTER_API_KEY" in text and p.name != "sandbox_probe.json":
            leaks.append({"file": str(p.relative_to(out_root)), "kind": "api_key_name"})
    files = {}
    for p in sorted(out_root.rglob("*")):
        if not p.is_file():
            continue
        if p.name == "evidence_manifest.json":
            continue
        files[str(p.relative_to(out_root))] = {
            "bytes": p.stat().st_size,
            "sha256": sha256_bytes(p.read_bytes()),
        }
    manifest = {"generated_at_utc": utcnow(), "root": str(out_root), "files": files,
                "hidden_content_leaks": leaks, "ok": not leaks}
    write_json(out_root / "evidence_manifest.json", manifest)
    return manifest


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--tools-dir", required=True)
    ap.add_argument("--docker-image", default="phase02-sandbox:local")
    ap.add_argument("--docker", default="docker")
    ap.add_argument("--hidden-cases", default=None)
    ns = ap.parse_args()
    out_root = Path(ns.out_dir).resolve()
    out_root.mkdir(parents=True, exist_ok=True)
    tools_dir = Path(ns.tools_dir).resolve()
    cfg = json.loads((INSTRUMENT_ROOT / "config.json").read_text())
    public_cases = json.loads((INSTRUMENT_ROOT / "specs" / "public_cases.json").read_text())["cases"]
    hidden_cases, hidden_meta = load_hidden_cases(ns.hidden_cases)

    parser_tests = run_unittest("test_parser*.py", out_root / "parser_tests.json")
    checkpoint_tests = run_unittest("test_checkpoint_resume.py", out_root / "checkpoint_tests.json")
    sandbox_arg_tests = run_unittest("test_sandbox_args.py", out_root / "sandbox_arg_tests.json")
    pre = preflight(cfg, tools_dir, ns.docker_image, ns.docker, out_root)
    probe = preflight_sandbox_probe(cfg, tools_dir, ns.docker_image, ns.docker, out_root)
    sb_tests = sandbox_protocol_tests(cfg, tools_dir, ns.docker_image, ns.docker, out_root)
    refs = {}
    for lang in ("python", "rust", "blood"):
        refs[lang] = validate_reference(
            cfg, lang, tools_dir, ns.docker_image, ns.docker,
            public_cases, hidden_cases, out_root,
        )
    refs_ok = all(r["all_passed"] for r in refs.values())

    summary = {
        "gate": "phase02b-instrument-repair",
        "harness_version": HARNESS_VERSION,
        "checked_at_utc": utcnow(),
        "github_run_id": os.environ.get("GITHUB_RUN_ID"),
        "github_sha": os.environ.get("GITHUB_SHA"),
        "hidden_cases": hidden_meta,
        "preflight_ok": pre["ok"],
        "unit_tests": {
            "parser_tests_ok": parser_tests["ok"],
            "checkpoint_tests_ok": checkpoint_tests["ok"],
            "sandbox_arg_tests_ok": sandbox_arg_tests["ok"],
        },
        "sandbox_probe_ok": probe["ok"],
        "sandbox_protocol_tests_ok": sb_tests["ok"],
        "old_failure_reproduced": sb_tests["old_failure_reproduction"]["old_reproduced_empty_stdout"],
        "stdin_delivery_fixed": sb_tests["old_failure_reproduction"]["new_runner_exact_stdin"],
        "references": {
            k: {
                "passed": v["passed"],
                "total": v["total"],
                "public_passed": v["public"]["passed"],
                "public_total": v["public"]["total"],
                "hidden_passed": v["hidden"]["passed"],
                "hidden_total": v["hidden"]["total"],
                "all_passed": v["all_passed"],
            } for k, v in refs.items()
        },
        "trusted_references_19_of_19": refs_ok,
        "acceptance_gates": {
            "all_trusted_references_pass_19_of_19": refs_ok,
            "parser_regression_tests_pass": parser_tests["ok"],
            "sandbox_and_stdin_stdout_checks_pass": bool(probe["ok"] and sb_tests["ok"]),
            "interrupted_sessions_resume_without_repeating_completed_work": checkpoint_tests["ok"],
            "evidence_completeness_verified": False,
        },
    }
    summary["ok"] = all(summary["acceptance_gates"].values())
    write_json(out_root / "gates_results.json", summary)

    required_files = [
        "preflight.json", "sandbox_probe.json", "sandbox_tests.json",
        "old_failure_reproduction.json", "parser_tests.json",
        "checkpoint_tests.json", "sandbox_arg_tests.json",
        "references/python.json", "references/rust.json", "references/blood.json",
        "gates_results.json",
    ]
    missing = [f for f in required_files if not (out_root / f).exists()]
    scan = evidence_scan_and_manifest(out_root, hidden_cases)
    summary["acceptance_gates"]["evidence_completeness_verified"] = bool(not missing and scan["ok"])
    summary["evidence"] = {
        "required_files": required_files,
        "missing": missing,
        "manifest": "evidence_manifest.json",
        "manifest_files": len(scan["files"]),
        "hidden_content_leaks": scan["hidden_content_leaks"],
    }
    summary["ok"] = all(summary["acceptance_gates"].values())
    write_json(out_root / "gates_results.json", summary)
    # Refresh manifest so gates_results final bytes are included.
    scan = evidence_scan_and_manifest(out_root, hidden_cases)
    print(json.dumps(summary, indent=2), flush=True)
    return 0 if summary["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
