#!/usr/bin/env python3
"""Operation BLOOD Phase 02 standalone runner harness.

Runs on a disposable GitHub-hosted ubuntu-24.04-arm runner. Executes the frozen
12-session benchmark sequentially. Model inference uses only verified :free
OpenRouter slugs with allow_fallbacks=false and zero max_price. Generated code
is compiled/run inside a fresh bubblewrap sandbox with no network, cleared env,
read-only toolchains, a dedicated work directory, and hidden tests kept only in
parent-process memory.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import resource
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
CFG = json.loads((REPO / "harness" / "config.json").read_text())
ORDER = json.loads((REPO / "runs" / "trial_order.json").read_text())
OUT = Path(os.environ.get("PHASE02_OUT", str(REPO / "out")))
TOOLS = Path(os.environ.get("PHASE02_TOOLS", "/tmp/phase02-tools"))
RUNNER_TEMP = Path(os.environ.get("RUNNER_TEMP", "/tmp"))
DOCKER = shutil.which("docker") or "/usr/bin/docker"
DOCKER_IMAGE = "phase02-sandbox:local"
BWRAP_SCRIPT = "/usr/bin/time"
MIN_MEM_BYTES = int(CFG["safety"]["memory_guard_bytes"])
COMPILE_TIMEOUT = int(CFG["safety"]["compile_timeout_seconds"])
RUN_TIMEOUT = int(CFG["safety"]["run_timeout_seconds"])
HIDDEN_SHA256 = "473d9f8a2a79020802237c652115780bbbd37e98d3ef9b2a4cfb7f0ef1f27d9d"
API_URL = "https://openrouter.ai/api/v1/chat/completions"


class FatalCostError(RuntimeError):
    pass


class ApiError(RuntimeError):
    pass


def utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def sha256_text(s: str) -> str:
    return sha256_bytes(s.encode("utf-8"))


def est_tokens(text: str) -> int:
    return (len(text.encode("utf-8")) + 3) // 4


def mem_available_bytes() -> int:
    for line in Path("/proc/meminfo").read_text().splitlines():
        if line.startswith("MemAvailable:"):
            return int(line.split()[1]) * 1024
    raise RuntimeError("MemAvailable missing")


def require_mem_gate() -> int:
    avail = mem_available_bytes()
    if avail < MIN_MEM_BYTES:
        raise RuntimeError(
            f"BLOCKED_MEMORY_GUARD: MemAvailable={avail} bytes < {MIN_MEM_BYTES}")
    return avail


def write_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=2) + "\n")
    tmp.replace(path)


def fetch_json(url: str, timeout: int = 60) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": "aion-operation-blood-phase02"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"GET {url} -> HTTP {e.code}") from e


def read_time_v(path: Path) -> dict:
    if not path.exists():
        return {}
    text = path.read_text(errors="replace")
    out = {"raw": text}
    m = re.search(r"Maximum resident set size \(kbytes\): (\d+)", text)
    if m:
        out["max_rss_bytes"] = int(m.group(1)) * 1024
    m = re.search(r"Exit status: (\d+)", text)
    if m:
        out["exit_status"] = int(m.group(1))
    return out


def set_child_limits(cpu_s: int) -> None:
    try:
        resource.setrlimit(resource.RLIMIT_CPU, (cpu_s + 5, cpu_s + 5))
        resource.setrlimit(resource.RLIMIT_FSIZE, (64 * 1024 * 1024, 64 * 1024 * 1024))
        resource.setrlimit(resource.RLIMIT_NOFILE, (512, 512))
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        # Keep virtual-address limit generous enough for rustc/blood while bounded.
        resource.setrlimit(resource.RLIMIT_AS, (4 * 1024**3, 4 * 1024**3))
    except Exception:
        pass


def sandbox_run(workdir: Path, argv: list[str], stdin_data: bytes = b"",
                timeout: int = 30, extra_env: dict | None = None,
                measure: bool = True, check_mem: bool = False) -> dict:
    if check_mem:
        require_mem_gate()
    if not workdir.is_dir():
        raise RuntimeError(f"missing workdir {workdir}")
    if not TOOLS.is_dir():
        raise RuntimeError(f"missing tools dir {TOOLS}")
    (workdir / "tmp").mkdir(exist_ok=True)
    timefile = workdir / ".phase02_time"
    try:
        if timefile.exists():
            timefile.unlink()
    except OSError:
        pass
    run_argv = list(argv)
    if measure:
        run_argv = [BWRAP_SCRIPT, "-v", "-o", "/work/.phase02_time"] + run_argv
    name = "phase02-" + uuid.uuid4().hex[:12]
    args = [
        DOCKER, "run", "--rm", "--name", name,
        "--network", "none", "--read-only",
        "--tmpfs", "/tmp:rw,nosuid,nodev,size=64m",
        "--tmpfs", "/cache:rw,nosuid,nodev,size=512m",
        "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
        "--pids-limit", "256", "--memory", "3g", "--cpus", "2",
        "--user", f"{os.getuid()}:{os.getgid()}",
        "--mount", f"type=bind,src={workdir},dst=/work",
        "--mount", f"type=bind,src={TOOLS},dst=/tools,readonly",
        "--workdir", "/work",
        "-e", "PATH=/tools/cargo/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        "-e", "HOME=/work",
        "-e", "TMPDIR=/work/tmp",
        "-e", "LANG=C.UTF-8",
        "-e", "LC_ALL=C.UTF-8",
        "-e", "RUSTUP_HOME=/tools/rustup",
        "-e", "CARGO_HOME=/tools/cargo",
        "-e", "RUST_BACKTRACE=0",
        "-e", "PYTHONDONTWRITEBYTECODE=1",
    ]
    for k, v in (extra_env or {}).items():
        args += ["-e", f"{k}={v}"]
    args.append(DOCKER_IMAGE)
    args += run_argv
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(workdir),
        "TMPDIR": str(workdir / "tmp"),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
    }
    start = time.perf_counter()
    p = subprocess.Popen(
        args, cwd=str(workdir), env=env,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        start_new_session=True,
        preexec_fn=lambda: set_child_limits(timeout),
    )
    timed_out = False
    try:
        out, err = p.communicate(stdin_data, timeout=timeout)
        rc = p.returncode
    except subprocess.TimeoutExpired:
        timed_out = True
        try:
            subprocess.run([DOCKER, "rm", "-f", name], capture_output=True, timeout=15)
        except Exception:
            pass
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        out, err = p.communicate()
        rc = 124
    finally:
        # Ensure no container survives a client kill/timeout.
        if timed_out:
            try:
                subprocess.run([DOCKER, "rm", "-f", name], capture_output=True, timeout=15)
            except Exception:
                pass
    elapsed = time.perf_counter() - start
    tv = read_time_v(timefile)
    try:
        timefile.unlink()
    except OSError:
        pass
    return {
        "argv": run_argv,
        "returncode": rc,
        "timed_out": timed_out,
        "elapsed_s": round(elapsed, 6),
        "stdout": out.decode("utf-8", "replace"),
        "stderr": err.decode("utf-8", "replace"),
        "stdout_bytes": len(out),
        "stderr_bytes": len(err),
        "max_rss_bytes": tv.get("max_rss_bytes"),
        "time_v": tv,
    }


def verify_free_endpoints() -> dict:
    models = fetch_json("https://openrouter.ai/api/v1/models")["data"]
    by_id = {m["id"]: m for m in models}
    report = {"verified": False, "models": {}}
    ok = True
    for key, spec in CFG["models"].items():
        mid = spec["openrouter_id"]
        if not mid.endswith(":free"):
            ok = False
            report["models"][key] = {"id": mid, "error": "not :free"}
            continue
        m = by_id.get(mid)
        if not m:
            ok = False
            report["models"][key] = {"id": mid, "error": "not listed"}
            continue
        pr = m.get("pricing", {})
        listed_free = str(pr.get("prompt")) in ("0", "0.0") and str(pr.get("completion")) in ("0", "0.0")
        ep = fetch_json(f"https://openrouter.ai/api/v1/models/{mid}/endpoints")["data"]
        eps = ep.get("endpoints", [])
        eps_zero = bool(eps) and all(
            str(e.get("pricing", {}).get("prompt")) in ("0", "0.0") and
            str(e.get("pricing", {}).get("completion")) in ("0", "0.0") for e in eps)
        ok = ok and listed_free and eps_zero
        report["models"][key] = {
            "id": mid, "listed_free": listed_free, "pricing": pr,
            "endpoint_count": len(eps), "all_endpoints_zero_priced": eps_zero,
            "endpoints": [{"provider_name": e.get("provider_name"), "name": e.get("name"),
                           "pricing": e.get("pricing"), "status": e.get("status"),
                           "uptime_last_30m": e.get("uptime_last_30m")} for e in eps],
        }
    report["verified"] = ok
    report["provider_guard"] = CFG["provider_request_guard"]
    return report


def preflight_sandbox_probe() -> dict:
    base = Path(tempfile.mkdtemp(prefix="phase02-probe-", dir=str(RUNNER_TEMP)))
    work = base / "work"
    work.mkdir()
    (work / "tmp").mkdir()
    private = Path(tempfile.mkdtemp(prefix="phase02-private-", dir=str(RUNNER_TEMP)))
    secret_path = private / "secret.txt"
    secret_path.write_text("PHASE02_PRIVATE_PROBE_SECRET\n")
    probe = work / "probe.py"
    probe.write_text(f'''
import json, os, socket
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
    rec = sandbox_run(work, ["python3", "probe.py"], timeout=30, measure=False)
    result = {}
    try:
        result = json.loads(rec["stdout"].strip().splitlines()[-1])
    except Exception:
        result = {"parse_error": rec["stdout"][:500], "stderr": rec["stderr"][:500]}
    ok = (
        rec["returncode"] == 0 and not rec["timed_out"] and
        result.get("arch") == "aarch64" and
        result.get("root_list") == "DENIED" and
        result.get("host_workspace_absent") is True and
        result.get("tools_present") is True and
        result.get("secret_path_exists") is False and
        result.get("secret_read") == "DENIED" and
        result.get("usr_write") == "DENIED" and
        result.get("work_write") == "ALLOWED" and
        result.get("network_connect") == "DENIED" and
        result.get("api_key_env") == "ABSENT" and
        result.get("hidden_env") == "ABSENT" and
        isinstance(result.get("proc_pids"), list) and len(result["proc_pids"]) < 20
    )
    shutil.rmtree(base, ignore_errors=True)
    shutil.rmtree(private, ignore_errors=True)
    return {"ok": ok, "probe": result, "raw": {k: rec[k] for k in ("returncode", "elapsed_s", "stderr", "stdout")}}


def preflight_hello() -> dict:
    results = {}
    base = Path(tempfile.mkdtemp(prefix="phase02-hello-", dir=str(RUNNER_TEMP)))
    # Python
    w = base / "python"
    w.mkdir(); (w / "tmp").mkdir()
    (w / "solution.py").write_text('print("PY_OK")\n')
    rec = sandbox_run(w, ["python3", "solution.py"], timeout=30)
    results["python"] = {
        "ok": rec["returncode"] == 0 and rec["stdout"] == "PY_OK\n" and not rec["timed_out"],
        "returncode": rec["returncode"], "stdout": rec["stdout"], "stderr": rec["stderr"][:2000],
        "elapsed_s": rec["elapsed_s"], "max_rss_bytes": rec["max_rss_bytes"],
    }
    # Rust
    w = base / "rust"
    w.mkdir(); (w / "tmp").mkdir()
    (w / "main.rs").write_text('fn main() {\n    println!("RS_OK");\n}\n')
    c = sandbox_run(w, CFG["languages"]["rust"]["compile_command"], timeout=COMPILE_TIMEOUT, check_mem=True)
    r = None
    if c["returncode"] == 0 and (w / "solution").exists():
        r = sandbox_run(w, CFG["languages"]["rust"]["run_command"], timeout=RUN_TIMEOUT)
    results["rust"] = {
        "ok": bool(c["returncode"] == 0 and r and r["returncode"] == 0 and r["stdout"] == "RS_OK\n"),
        "compile": {k: c[k] for k in ("returncode", "elapsed_s", "max_rss_bytes", "timed_out")},
        "compile_stderr": c["stderr"][:2000], "compile_stdout": c["stdout"][:2000],
        "run": None if r is None else {k: r[k] for k in ("returncode", "elapsed_s", "max_rss_bytes", "stdout", "stderr")},
    }
    # Blood
    w = base / "blood"
    w.mkdir(); (w / "tmp").mkdir()
    (w / "package.blood").write_text('Package {\n    name: "preflight"\n    version: "0.1.0"\n    entry: "preflight.main"\n}\n')
    (w / "main.blood").write_text('namespace preflight\n\npub fn main() needs { std.sys.Stdio } fails { std.sys.IoError } {\n    std.sys.Stdio.write_out("BLOOD_OK\\n")?\n}\n')
    bcfg = CFG["languages"]["blood"]
    c = sandbox_run(w, bcfg["compile_command"], timeout=COMPILE_TIMEOUT,
                    extra_env=bcfg.get("compile_env"), check_mem=True)
    r = None
    if c["returncode"] == 0 and (w / "solution").exists():
        r = sandbox_run(w, bcfg["run_command"], timeout=RUN_TIMEOUT)
    results["blood"] = {
        "ok": bool(c["returncode"] == 0 and r and r["returncode"] == 0 and r["stdout"] == "BLOOD_OK\n"),
        "compile": {k: c[k] for k in ("returncode", "elapsed_s", "max_rss_bytes", "timed_out")},
        "compile_stderr": c["stderr"][:4000], "compile_stdout": c["stdout"][:4000],
        "run": None if r is None else {k: r[k] for k in ("returncode", "elapsed_s", "max_rss_bytes", "stdout", "stderr")},
    }
    shutil.rmtree(base, ignore_errors=True)
    return results


def host_version(argv: list[str], env: dict | None = None) -> str:
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=15, env=env)
        return (p.stdout.strip() or p.stderr.strip()).splitlines()[0] if (p.stdout.strip() or p.stderr.strip()) else "UNKNOWN"
    except Exception as e:
        return f"ERROR {e}"


def preflight() -> dict:
    print("[preflight] checking host, sandbox, endpoints and toolchains...", flush=True)
    run_mem = require_mem_gate()
    versions = {
        "arch": os.uname().machine,
        "python": host_version(["python3", "--version"]),
        "rust": host_version([str(TOOLS / "cargo" / "bin" / "rustc"), "--version"], env={
            "PATH": "/usr/bin:/bin",
            "HOME": str(RUNNER_TEMP),
            "RUSTUP_HOME": str(TOOLS / "rustup"),
            "CARGO_HOME": str(TOOLS / "cargo"),
        }),
        "blood": host_version([str(TOOLS / "blood" / "blood"), "--version"]),
        "clang": host_version(["/usr/bin/clang", "--version"]),
        "docker": host_version([DOCKER, "--version"]),
    }
    if versions["arch"] != "aarch64":
        raise RuntimeError(f"preflight: expected aarch64, got {versions['arch']}")
    if not TOOLS.exists():
        raise RuntimeError(f"preflight: TOOLS missing: {TOOLS}")
    chk = subprocess.run([DOCKER, "image", "inspect", DOCKER_IMAGE],
                         capture_output=True, text=True, timeout=20)
    if chk.returncode != 0:
        raise RuntimeError(f"preflight: docker sandbox image missing: {DOCKER_IMAGE}")
    ep = verify_free_endpoints()
    if not ep["verified"]:
        raise RuntimeError("preflight: free endpoint verification failed")
    sb = preflight_sandbox_probe()
    if not sb["ok"]:
        raise RuntimeError(f"preflight: sandbox boundary probe failed: {json.dumps(sb)[:1500]}")
    hello = preflight_hello()
    for lang, rec in hello.items():
        if not rec["ok"]:
            raise RuntimeError(f"preflight: {lang} hello failed: {json.dumps(rec)[:2000]}")
    rec = {
        "checked_at_utc": utcnow(),
        "versions": versions,
        "mem_available_bytes": run_mem,
        "endpoint_verification": ep,
        "sandbox_probe": sb,
        "hello": hello,
        "ok": True,
    }
    write_json(OUT / "preflight.json", rec)
    print("[preflight] OK", flush=True)
    return rec


def fmt_cases(cases: list[dict]) -> str:
    parts = []
    for c in cases:
        parts.append(f"### {c['id']}\nINPUT:\n{c['input']}EXPECTED OUTPUT:\n{c['expected']}")
    return "\n".join(parts)


def build_messages(trial: dict, public_cases: list[dict]) -> list[dict]:
    lang = trial["language"]
    lcfg = CFG["languages"][lang]
    spec = (REPO / "specs" / "task_spec.md").read_text()
    docs = (REPO / lcfg["docs"]).read_text()
    public_txt = fmt_cases(public_cases)
    files = ", ".join(lcfg["submission_files"])
    system = (
        "You are a coding agent in a controlled benchmark. Solve the task "
        "exactly from the frozen specification, language reference, and public "
        "examples. Use only the language standard library. Do not assume access "
        "to the hidden tests or external tools. Output the complete solution as "
        "fenced blocks, one per file, exactly in this form:\n"
        "```<relative-path>\n<file contents>\n```\n"
        "Do not omit files; do not use any other output format. Files: " + files + "."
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


def parse_files(content: str, expected: list[str]) -> tuple[dict[str, str], list[str]]:
    files: dict[str, str] = {}
    blocks = re.findall(r"```([^\n`]*)\n(.*?)```", content, re.S)
    for tag, body in blocks:
        raw_tag = tag.strip()
        tag = raw_tag.strip()
        if tag.startswith("./"):
            tag = tag[2:]
        base = os.path.basename(tag)
        candidates = [f for f in expected if f == tag or f == base or f.endswith("/" + tag)]
        if len(candidates) == 1:
            if not body.endswith("\n"):
                body += "\n"
            files[candidates[0]] = body
    missing = [f for f in expected if f not in files]
    return files, missing


def make_feedback(parse_error: str | None, compile_rec: dict | None,
                  public_results: list[dict], expected_files: list[str]) -> str:
    if parse_error:
        return (
            f"Your response could not be parsed into the required fenced file blocks for "
            f"{', '.join(expected_files)}. {parse_error} Return the complete solution using "
            "exactly ```<relative-path>\\n<file contents>\\n``` per file."
        )
    if compile_rec is not None and compile_rec["returncode"] != 0:
        msg = f"Compilation failed (exit {compile_rec['returncode']}):\n"
        msg += "STDOUT:\n" + compile_rec["stdout"][:3000] + "\n"
        msg += "STDERR:\n" + compile_rec["stderr"][:6000] + "\n"
        return msg[:9000]
    if public_results and not all(r["pass"] for r in public_results):
        lines = ["Public test results:"]
        for r in public_results:
            if r["pass"]:
                lines.append(f"- {r['id']}: PASS")
            else:
                lines.append(f"- {r['id']}: FAIL (exit {r['returncode']})")
                lines.append("  INPUT:\n  " + r["input"].replace("\n", "\n  "))
                lines.append("  EXPECTED:\n  " + r["expected"].replace("\n", "\n  "))
                lines.append("  ACTUAL:\n  " + r["actual"].replace("\n", "\n  "))
                if r.get("stderr"):
                    lines.append("  STDERR:\n  " + r["stderr"][:1000].replace("\n", "\n  "))
        return ("\n".join(lines))[:12000]
    return ""


def call_model(api_key: str, model_key: str, messages: list[dict], seed: int) -> tuple[dict, float, dict]:
    spec = CFG["models"][model_key]
    slug = spec["openrouter_id"]
    if not slug.endswith(":free"):
        raise RuntimeError(f"non-free model slug refused: {slug}")
    payload = {
        "model": slug,
        "messages": messages,
        "temperature": 0.0,
        "seed": seed,
        "max_tokens": 16384,
        "stream": False,
        "usage": {"include": True},
        "provider": CFG["provider_request_guard"],
    }
    req = urllib.request.Request(
        API_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": "Bearer " + api_key,
            "Content-Type": "application/json",
            "User-Agent": "aion-operation-blood-phase02-ghrunner",
        },
        method="POST",
    )
    start = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=300) as r:
            raw = r.read()
            status = r.status
    except urllib.error.HTTPError as e:
        body = e.read()[:1000].decode("utf-8", "replace")
        raise ApiError(f"HTTP {e.code}: {body}") from e
    elapsed = time.perf_counter() - start
    try:
        doc = json.loads(raw)
    except Exception as e:
        raise ApiError(f"invalid JSON response (status {status}): {raw[:300]!r}") from e
    return doc, elapsed, {"http_status": status, "raw_bytes": len(raw)}


def evaluate_candidate(session_work: Path, attempt_no: int, files: dict[str, str],
                       lang: str, public_cases: list[dict], hidden_cases: list[dict],
                       session_out: Path) -> dict:
    lcfg = CFG["languages"][lang]
    work = session_work / f"attempt_{attempt_no}"
    work.mkdir(parents=True, exist_ok=True)
    (work / "tmp").mkdir(exist_ok=True)
    for name, content in files.items():
        if "/" in name or "\\" in name or name in ("..", "."):
            raise RuntimeError(f"unsafe submission filename: {name}")
        (work / name).write_text(content)
    compile_rec = None
    compile_ok = True
    if lcfg["compile_command"]:
        compile_rec = sandbox_run(
            work, lcfg["compile_command"], timeout=COMPILE_TIMEOUT,
            extra_env=lcfg.get("compile_env"), check_mem=True,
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
            rec = sandbox_run(work, run_cmd, stdin_data=case["input"].encode("utf-8"), timeout=RUN_TIMEOUT)
            passed = (rec["returncode"] == 0 and not rec["timed_out"] and rec["stdout"] == case["expected"])
            public_results.append({
                "id": case["id"],
                "pass": passed,
                "returncode": rec["returncode"],
                "timed_out": rec["timed_out"],
                "elapsed_s": rec["elapsed_s"],
                "max_rss_bytes": rec["max_rss_bytes"],
                "input": case["input"],
                "expected": case["expected"],
                "actual": rec["stdout"][:12000],
                "stderr": rec["stderr"][:4000],
            })
        for case in hidden_cases:
            rec = sandbox_run(work, run_cmd, stdin_data=case["input"].encode("utf-8"), timeout=RUN_TIMEOUT)
            passed = (rec["returncode"] == 0 and not rec["timed_out"] and rec["stdout"] == case["expected"])
            hidden_results.append({
                "id": case["id"],
                "pass": passed,
                "returncode": rec["returncode"],
                "timed_out": rec["timed_out"],
                "elapsed_s": rec["elapsed_s"],
                "max_rss_bytes": rec["max_rss_bytes"],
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
        },
        "public_results": public_results,
        "hidden_results": hidden_results,
        "public_all_pass": public_all,
        "hidden_all_pass": hidden_all,
    }


def run_all(skip_preflight: bool = False) -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "raw").mkdir(exist_ok=True)
    (OUT / "sessions").mkdir(exist_ok=True)
    if skip_preflight:
        pre = json.loads((OUT / "preflight.json").read_text())
        if not pre.get("ok"):
            raise RuntimeError("preflight result is not ok")
    else:
        pre = preflight()

    api_key = os.environ.get("OPENROUTER_API_KEY", "")
    if not api_key:
        raise RuntimeError("OPENROUTER_API_KEY secret is not set")
    os.environ.pop("OPENROUTER_API_KEY", None)
    hidden_b64 = os.environ.get("BLOOD_HIDDEN_CASES_B64", "")
    if not hidden_b64:
        raise RuntimeError("BLOOD_HIDDEN_CASES_B64 secret is not set")
    os.environ.pop("BLOOD_HIDDEN_CASES_B64", None)
    hidden_raw = base64.b64decode(hidden_b64 + "=" * (-len(hidden_b64) % 4))
    if sha256_bytes(hidden_raw) != HIDDEN_SHA256:
        raise RuntimeError("hidden tests secret hash mismatch")
    hidden_cases = json.loads(hidden_raw)["cases"]
    public_cases = json.loads((REPO / "specs" / "public_cases.json").read_text())["cases"]
    hidden_ids = [c["id"] for c in hidden_cases]

    trials = ORDER["trials"]
    if len(trials) != 12:
        raise RuntimeError(f"expected 12 trials, got {len(trials)}")
    results = {
        "phase": "operation-blood-001/phase02",
        "runner": {
            "os": "GitHub-hosted ubuntu-24.04-arm",
            "github_run_id": os.environ.get("GITHUB_RUN_ID"),
            "github_sha": os.environ.get("GITHUB_SHA"),
            "repo": os.environ.get("GITHUB_REPOSITORY"),
            "started_at_utc": utcnow(),
            "preflight": pre,
        },
        "trial_order_sha256": sha256_text((REPO / "runs" / "trial_order.json").read_text()),
        "spec_sha256": sha256_text((REPO / "specs" / "task_spec.md").read_text()),
        "hidden_cases_sha256": HIDDEN_SHA256,
        "sessions": [],
        "meta": {
            "inference_requests": 0,
            "total_cost_usd": 0.0,
            "max_inference_requests": CFG["experimental_design"]["max_inference_requests"],
        },
    }
    write_json(OUT / "phase02_results.json", results)
    total_requests = 0
    fatal_error = None
    for trial in trials:
        sid = trial["session_id"]
        print(f"[session {trial['order']:02d}/12] {sid}", flush=True)
        sess_out = OUT / "sessions" / f"{trial['order']:02d}_{sid}"
        sess_out.mkdir(parents=True, exist_ok=True)
        sess_work = Path(tempfile.mkdtemp(prefix=f"phase02-{trial['order']:02d}-", dir=str(RUNNER_TEMP)))
        session_rec = {
            "session_id": sid,
            "order": trial["order"],
            "model": trial["model"],
            "language": trial["language"],
            "repetition": trial["repetition"],
            "trial_seed": trial["trial_seed"],
            "started_at_utc": utcnow(),
            "finished_at_utc": None,
            "attempts": [],
            "attempts_used": 0,
            "first_attempt_correctness": None,
            "final_correctness": None,
            "first_attempt_public_pass": None,
            "first_attempt_hidden_pass": None,
            "final_public_pass": None,
            "final_hidden_pass": None,
            "stopped_reason": None,
            "error": None,
            "tokens": {"prompt": 0, "completion": 0, "total": 0, "diagnostic_est": 0},
            "latency_s": {"api": 0.0, "compile": 0.0, "tests": 0.0, "total": 0.0},
            "max_rss_bytes": {"compile": None, "test_run": None},
        }
        messages = build_messages(trial, public_cases)
        prompt_text = "\n".join(m["content"] for m in messages)
        leaked = [hid for hid in hidden_ids if hid in prompt_text]
        if leaked:
            fatal_error = f"hidden case ID leaked into prompt: {leaked}"
            session_rec["error"] = fatal_error
            results["sessions"].append(session_rec)
            break
        sess_start = time.perf_counter()
        try:
            for attempt_no in range(1, CFG["experimental_design"]["max_attempts_per_session"] + 1):
                if total_requests >= CFG["experimental_design"]["max_inference_requests"]:
                    session_rec["stopped_reason"] = "global_inference_limit"
                    break
                attempt = {
                    "attempt": attempt_no,
                    "requested_at_utc": utcnow(),
                    "api": None,
                    "response_file": None,
                    "response_sha256": None,
                    "content_chars": None,
                    "parse_ok": False,
                    "missing_files": [],
                    "eval": None,
                    "feedback_file": None,
                    "feedback_chars": 0,
                    "feedback_est_tokens": 0,
                    "error": None,
                }
                total_requests += 1
                results["meta"]["inference_requests"] = total_requests
                try:
                    doc, api_elapsed, http_meta = call_model(api_key, trial["model"], messages, trial["trial_seed"] + attempt_no)
                except ApiError as e:
                    attempt["error"] = str(e)
                    # The request did not yield a generation; keep the same context
                    # for the next attempt (still bounded by the 3-attempt/36-request caps).
                    session_rec["attempts"].append(attempt)
                    session_rec["attempts_used"] = attempt_no
                    write_json(OUT / "phase02_results.json", results)
                    if attempt_no == 1:
                        session_rec["first_attempt_correctness"] = False
                        session_rec["first_attempt_public_pass"] = False
                        session_rec["first_attempt_hidden_pass"] = False
                    session_rec["final_correctness"] = False
                    session_rec["final_public_pass"] = False
                    session_rec["final_hidden_pass"] = False
                    continue
                usage = doc.get("usage") or {}
                cost = usage.get("cost", 0) or 0
                try:
                    cost_f = float(cost)
                except Exception:
                    cost_f = 0.0
                if cost_f > 0:
                    raise FatalCostError(f"paid inference detected in {sid}: usage.cost={cost}")
                prompt_toks = int(usage.get("prompt_tokens", 0) or 0)
                completion_toks = int(usage.get("completion_tokens", 0) or 0)
                total_toks = int(usage.get("total_tokens", 0) or 0)
                session_rec["tokens"]["prompt"] += prompt_toks
                session_rec["tokens"]["completion"] += completion_toks
                session_rec["tokens"]["total"] += total_toks
                session_rec["latency_s"]["api"] += api_elapsed
                results["meta"]["total_cost_usd"] += cost_f
                choice = (doc.get("choices") or [{}])[0]
                message = choice.get("message") or {}
                content = message.get("content") or ""
                if not isinstance(content, str):
                    content = str(content)
                raw_file = OUT / "raw" / f"{trial['order']:02d}_{sid}_attempt{attempt_no}.json"
                raw_file.write_text(json.dumps(doc, indent=2) + "\n")
                attempt.update({
                    "api": {
                        "latency_s": round(api_elapsed, 3),
                        "http_status": http_meta["http_status"],
                        "response_id": doc.get("id"),
                        "response_model": doc.get("model"),
                        "provider": doc.get("provider"),
                        "finish_reason": choice.get("finish_reason"),
                        "usage": usage,
                        **http_meta,
                    },
                    "response_file": str(raw_file.relative_to(OUT)),
                    "response_sha256": sha256_text(content),
                    "content_chars": len(content),
                })
                files, missing = parse_files(content, CFG["languages"][trial["language"]]["submission_files"])
                attempt["missing_files"] = missing
                if missing:
                    attempt["parse_ok"] = False
                    feedback = make_feedback("required files missing", None, [], CFG["languages"][trial["language"]]["submission_files"])
                    attempt["feedback_chars"] = len(feedback)
                    attempt["feedback_est_tokens"] = est_tokens(feedback)
                    fb_file = sess_out / f"attempt_{attempt_no}_feedback.txt"
                    fb_file.write_text(feedback)
                    attempt["feedback_file"] = str(fb_file.relative_to(OUT))
                    session_rec["tokens"]["diagnostic_est"] += attempt["feedback_est_tokens"]
                    messages.append({"role": "assistant", "content": content})
                    messages.append({"role": "user", "content": feedback})
                    results["meta"]["inference_requests"] = total_requests
                    session_rec["attempts"].append(attempt)
                    session_rec["attempts_used"] = attempt_no
                    write_json(OUT / "phase02_results.json", results)
                    if attempt_no == 1:
                        session_rec["first_attempt_correctness"] = False
                        session_rec["first_attempt_public_pass"] = False
                        session_rec["first_attempt_hidden_pass"] = False
                    session_rec["final_correctness"] = False
                    session_rec["final_public_pass"] = False
                    session_rec["final_hidden_pass"] = False
                    continue
                attempt["parse_ok"] = True
                eval_res = evaluate_candidate(
                    sess_work, attempt_no, files, trial["language"],
                    public_cases, hidden_cases, sess_out,
                )
                attempt["eval"] = eval_res
                if eval_res["compile"]:
                    session_rec["latency_s"]["compile"] += eval_res["compile"]["elapsed_s"]
                    cr = eval_res["compile"].get("max_rss_bytes")
                    if cr is not None:
                        session_rec["max_rss_bytes"]["compile"] = max(
                            session_rec["max_rss_bytes"]["compile"] or 0, cr)
                for r in eval_res["public_results"] + eval_res["hidden_results"]:
                    session_rec["latency_s"]["tests"] += r["elapsed_s"]
                    rr = r.get("max_rss_bytes")
                    if rr is not None:
                        session_rec["max_rss_bytes"]["test_run"] = max(
                            session_rec["max_rss_bytes"]["test_run"] or 0, rr)
                correct = bool(eval_res["public_all_pass"] and eval_res["hidden_all_pass"])
                if attempt_no == 1:
                    session_rec["first_attempt_correctness"] = correct
                    session_rec["first_attempt_public_pass"] = eval_res["public_all_pass"]
                    session_rec["first_attempt_hidden_pass"] = eval_res["hidden_all_pass"]
                session_rec["final_correctness"] = correct
                session_rec["final_public_pass"] = eval_res["public_all_pass"]
                session_rec["final_hidden_pass"] = eval_res["hidden_all_pass"]
                if eval_res["public_all_pass"]:
                    session_rec["stopped_reason"] = "public_pass"
                    session_rec["attempts"].append(attempt)
                    session_rec["attempts_used"] = attempt_no
                    write_json(OUT / "phase02_results.json", results)
                    break
                feedback = make_feedback(None, eval_res["compile"], eval_res["public_results"],
                                         CFG["languages"][trial["language"]]["submission_files"])
                attempt["feedback_chars"] = len(feedback)
                attempt["feedback_est_tokens"] = est_tokens(feedback)
                fb_file = sess_out / f"attempt_{attempt_no}_feedback.txt"
                fb_file.write_text(feedback)
                attempt["feedback_file"] = str(fb_file.relative_to(OUT))
                session_rec["tokens"]["diagnostic_est"] += attempt["feedback_est_tokens"]
                session_rec["attempts"].append(attempt)
                session_rec["attempts_used"] = attempt_no
                messages.append({"role": "assistant", "content": content})
                messages.append({"role": "user", "content": feedback})
                write_json(OUT / "phase02_results.json", results)
            else:
                session_rec["stopped_reason"] = session_rec["stopped_reason"] or "max_attempts"
            if session_rec["stopped_reason"] is None:
                session_rec["stopped_reason"] = "max_attempts" if session_rec["attempts_used"] >= 3 else "inference_limit"
        except FatalCostError:
            raise
        except Exception as e:
            session_rec["error"] = f"{type(e).__name__}: {e}"
            session_rec["stopped_reason"] = "harness_error"
        finally:
            session_rec["finished_at_utc"] = utcnow()
            session_rec["latency_s"]["total"] = round(time.perf_counter() - sess_start, 3)
            session_rec["latency_s"] = {k: round(v, 3) for k, v in session_rec["latency_s"].items()}
            shutil.rmtree(sess_work, ignore_errors=True)
            results["sessions"].append(session_rec)
            write_json(OUT / "phase02_results.json", results)
            print(f"  attempts={session_rec['attempts_used']} first={session_rec['first_attempt_correctness']} "
                  f"final={session_rec['final_correctness']} stop={session_rec['stopped_reason']} "
                  f"error={session_rec['error']}", flush=True)
        if fatal_error:
            break
    # Summary
    sessions = results["sessions"]
    by_lang = {}
    by_model = {}
    for s in sessions:
        for bucket, key in ((by_lang, s["language"]), (by_model, s["model"])):
            b = bucket.setdefault(key, {
                "sessions": 0, "first_attempt_correct": 0, "final_correct": 0,
                "attempts": 0, "prompt_tokens": 0, "completion_tokens": 0,
                "total_tokens": 0, "diagnostic_est_tokens": 0,
                "api_latency_s": 0.0, "max_compile_rss_bytes": 0,
            })
            b["sessions"] += 1
            b["first_attempt_correct"] += 1 if s.get("first_attempt_correctness") else 0
            b["final_correct"] += 1 if s.get("final_correctness") else 0
            b["attempts"] += int(s.get("attempts_used") or 0)
            b["prompt_tokens"] += int(s["tokens"]["prompt"])
            b["completion_tokens"] += int(s["tokens"]["completion"])
            b["total_tokens"] += int(s["tokens"]["total"])
            b["diagnostic_est_tokens"] += int(s["tokens"]["diagnostic_est"])
            b["api_latency_s"] += float(s["latency_s"]["api"])
            b["max_compile_rss_bytes"] = max(b["max_compile_rss_bytes"], int(s["max_rss_bytes"]["compile"] or 0))
    results["summary"] = {
        "finished_at_utc": utcnow(),
        "sessions_completed": len(sessions),
        "inference_requests": results["meta"]["inference_requests"],
        "total_cost_usd": results["meta"]["total_cost_usd"],
        "by_language": by_lang,
        "by_model": by_model,
        "fatal_error": fatal_error,
    }
    write_json(OUT / "phase02_results.json", results)
    lines = ["# Operation BLOOD Phase 02 Results", "",
             f"Finished: {results['summary']['finished_at_utc']}",
             f"Sessions: {len(sessions)}/12  Inference requests: {results['meta']['inference_requests']}/36  Cost: ${results['meta']['total_cost_usd']:.6f}",
             "", "## Per session", "",
             "| order | session | attempts | first | final | stop | tokens in/out | diag est | error |",
             "|---:|---|---:|---|---|---|---:|---:|---|"]
    for s in sessions:
        lines.append(
            f"| {s['order']} | {s['session_id']} | {s['attempts_used']} | "
            f"{s.get('first_attempt_correctness')} | {s.get('final_correctness')} | "
            f"{s.get('stopped_reason')} | {s['tokens']['prompt']}/{s['tokens']['completion']} | "
            f"{s['tokens']['diagnostic_est']} | {s.get('error') or ''} |")
    lines += ["", "## By language", "", "| lang | sessions | first correct | final correct | attempts | tokens |", "|---|---:|---:|---:|---:|---:|"]
    for k, v in sorted(by_lang.items()):
        lines.append(f"| {k} | {v['sessions']} | {v['first_attempt_correct']} | {v['final_correct']} | {v['attempts']} | {v['total_tokens']} |")
    lines += ["", "## By model", "", "| model | sessions | first correct | final correct | attempts | tokens |", "|---|---:|---:|---:|---:|---:|"]
    for k, v in sorted(by_model.items()):
        lines.append(f"| {k} | {v['sessions']} | {v['first_attempt_correct']} | {v['final_correct']} | {v['attempts']} | {v['total_tokens']} |")
    (OUT / "SUMMARY.md").write_text("\n".join(lines) + "\n")
    print("\n".join(lines[:20]), flush=True)
    return 0


def validate_only() -> int:
    public = json.loads((REPO / "specs" / "public_cases.json").read_text())["cases"]
    hidden = json.loads((REPO / ".secrets_local" / "hidden_cases.json").read_text())["cases"]
    hidden_ids = [c["id"] for c in hidden]
    rows = []
    for t in ORDER["trials"]:
        msgs = build_messages(t, public)
        text = "\n".join(m["content"] for m in msgs)
        leaked = [h for h in hidden_ids if h in text]
        if leaked:
            raise SystemExit(f"hidden leak {leaked}")
        rows.append({"session_id": t["session_id"], "order": t["order"],
                     "prompt_bytes": len(text.encode()), "prompt_est_tokens": est_tokens(text)})
    print(json.dumps({"trials": len(rows), "hidden_cases": len(hidden),
                      "max_attempts": CFG["experimental_design"]["max_attempts_per_session"],
                      "max_requests": CFG["experimental_design"]["max_inference_requests"],
                      "free_models": [v["openrouter_id"] for v in CFG["models"].values()],
                      "prompt_rows": rows}, indent=2))
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--validate-only", action="store_true")
    ap.add_argument("--preflight-only", action="store_true")
    ap.add_argument("--run-all", action="store_true")
    ap.add_argument("--skip-preflight", action="store_true")
    ns = ap.parse_args()
    if ns.validate_only:
        return validate_only()
    if ns.preflight_only:
        preflight()
        return 0
    if ns.run_all:
        return run_all(skip_preflight=ns.skip_preflight)
    ap.error("choose --validate-only, --preflight-only, or --run-all")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
