"""Docker sandbox execution with explicit stdin attachment and resource limits."""
from __future__ import annotations

import hashlib
import os
import re
import resource
import signal
import subprocess
import time
import uuid
from pathlib import Path

DEFAULT_DOCKER = "docker"
DEFAULT_IMAGE = "phase02-sandbox:local"
TIME_BIN = "/usr/bin/time"


def set_child_limits(cpu_s: int) -> None:
    try:
        resource.setrlimit(resource.RLIMIT_CPU, (cpu_s + 5, cpu_s + 5))
        resource.setrlimit(resource.RLIMIT_FSIZE, (64 * 1024 * 1024, 64 * 1024 * 1024))
        resource.setrlimit(resource.RLIMIT_NOFILE, (512, 512))
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        resource.setrlimit(resource.RLIMIT_AS, (4 * 1024**3, 4 * 1024**3))
    except Exception:
        pass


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


def build_docker_args(
    *,
    workdir: Path,
    tools_dir: Path,
    argv: list[str],
    docker: str = DEFAULT_DOCKER,
    image: str = DEFAULT_IMAGE,
    name: str,
    timeout: int,
    uid: int | None = None,
    gid: int | None = None,
    extra_env: dict | None = None,
) -> list[str]:
    """Build a locked-down ``docker run`` command.

    The critical repair is the explicit ``-i`` flag. Without it Docker does not
    attach the container's stdin to the host CLI, so ``communicate(stdin_data)``
    writes bytes that the container never sees (the exact Phase 02 empty-stdout
    failure).
    """
    if uid is None:
        uid = os.getuid()
    if gid is None:
        gid = os.getgid()
    args = [
        docker, "run", "--rm", "-i", "--name", name,
        "--network", "none", "--read-only",
        "--tmpfs", "/tmp:rw,nosuid,nodev,size=64m",
        "--tmpfs", "/cache:rw,nosuid,nodev,size=512m",
        "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
        "--pids-limit", "256", "--memory", "3g", "--cpus", "2",
        "--user", f"{uid}:{gid}",
        "--mount", f"type=bind,src={workdir},dst=/work",
        "--mount", f"type=bind,src={tools_dir},dst=/tools,readonly",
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
    args.append(image)
    args += list(argv)
    return args


def sandbox_run(
    *,
    workdir: Path,
    tools_dir: Path,
    argv: list[str],
    stdin_data: bytes = b"",
    timeout: int = 30,
    extra_env: dict | None = None,
    measure: bool = True,
    check_mem: bool = False,
    mem_guard_bytes: int | None = None,
    docker: str = DEFAULT_DOCKER,
    image: str = DEFAULT_IMAGE,
    runner_temp: Path | None = None,
) -> dict:
    if check_mem:
        avail = mem_available_bytes()
        if mem_guard_bytes is not None and avail < mem_guard_bytes:
            raise RuntimeError(
                f"BLOCKED_MEMORY_GUARD: MemAvailable={avail} bytes < {mem_guard_bytes}"
            )
    if not workdir.is_dir():
        raise RuntimeError(f"missing workdir {workdir}")
    if not tools_dir.is_dir():
        raise RuntimeError(f"missing tools dir {tools_dir}")
    (workdir / "tmp").mkdir(exist_ok=True)
    timefile = workdir / ".phase02_time"
    try:
        if timefile.exists():
            timefile.unlink()
    except OSError:
        pass
    container_argv = list(argv)
    if measure:
        container_argv = [TIME_BIN, "-v", "-o", "/work/.phase02_time"] + container_argv
    name = "phase02-" + uuid.uuid4().hex[:12]
    args = build_docker_args(
        workdir=workdir, tools_dir=tools_dir, argv=container_argv,
        docker=docker, image=image, name=name, timeout=timeout,
        extra_env=extra_env,
    )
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
            subprocess.run([docker, "rm", "-f", name], capture_output=True, timeout=15)
        except Exception:
            pass
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        out, err = p.communicate()
        rc = 124
    finally:
        if timed_out:
            try:
                subprocess.run([docker, "rm", "-f", name], capture_output=True, timeout=15)
            except Exception:
                pass
    elapsed = time.perf_counter() - start
    tv = read_time_v(timefile)
    try:
        timefile.unlink()
    except OSError:
        pass
    return {
        "argv": list(argv),
        "container_argv": container_argv,
        "container_name": name,
        "returncode": rc,
        "timed_out": timed_out,
        "elapsed_s": round(elapsed, 6),
        "stdin_bytes": len(stdin_data),
        "stdin_sha256": hashlib.sha256(stdin_data).hexdigest(),
        "stdout": out.decode("utf-8", "replace"),
        "stderr": err.decode("utf-8", "replace"),
        "stdout_bytes": len(out),
        "stderr_bytes": len(err),
        "max_rss_bytes": tv.get("max_rss_bytes"),
        "time_v": tv,
    }


def mem_available_bytes() -> int:
    for line in Path("/proc/meminfo").read_text().splitlines():
        if line.startswith("MemAvailable:"):
            return int(line.split()[1]) * 1024
    raise RuntimeError("MemAvailable missing")
