"""Bounded, shell-free subprocess capture for the authorized local Ollama pull."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import os
from pathlib import Path
import subprocess
import threading
import time
from typing import Sequence


@dataclass(frozen=True)
class ProcessResult:
    argv: tuple[str, ...]
    exit_code: int | None
    timed_out: bool
    duration_seconds: float
    stdout_log: str
    stderr_log: str
    stdout_tail: str
    stderr_tail: str

    @property
    def succeeded(self) -> bool:
        return self.exit_code == 0 and not self.timed_out


@dataclass(frozen=True)
class PullPreflight:
    """Evidence flags required before the one authorized model acquisition."""

    wrapper_tests_passed: bool
    wrapper_identity_verified: bool
    executable_identity_verified: bool
    qwen_model_preserved: bool
    loopback_only_verified: bool
    published_metadata_verified: bool
    acquisition_authorization_unused: bool

    def require_ready(self) -> None:
        failed = [name for name, passed in vars(self).items() if passed is not True]
        if failed:
            raise PermissionError("BGE acquisition blocked; failed preflight: " + ", ".join(failed))


def run_captured_process(
    argv: Sequence[str],
    *,
    timeout_seconds: float,
    stdout_path: Path,
    stderr_path: Path,
    tail_bytes: int = 16_384,
    terminate_grace_seconds: float = 2.0,
) -> ProcessResult:
    """Run argv without a shell and drain stdout/stderr concurrently to logs."""
    if not argv or not all(isinstance(arg, str) and arg for arg in argv):
        raise ValueError("argv must be a non-empty sequence of non-empty strings")
    if timeout_seconds <= 0 or tail_bytes <= 0 or terminate_grace_seconds < 0:
        raise ValueError("timeouts and tail_bytes must be positive")
    stdout_path = Path(stdout_path)
    stderr_path = Path(stderr_path)
    if stdout_path.resolve() == stderr_path.resolve():
        raise ValueError("stdout and stderr logs must use separate files")
    stdout_path.parent.mkdir(parents=True, exist_ok=True)
    stderr_path.parent.mkdir(parents=True, exist_ok=True)
    if stdout_path.exists() or stderr_path.exists():
        raise FileExistsError("refusing to overwrite existing process logs")

    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    started = time.monotonic()
    proc = subprocess.Popen(
        list(argv),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        shell=False,
        bufsize=0,
        creationflags=creationflags,
    )
    tails = {"stdout": deque(maxlen=tail_bytes), "stderr": deque(maxlen=tail_bytes)}
    stream_errors: list[BaseException] = []

    def drain(name: str, stream, target: Path) -> None:
        try:
            with target.open("xb") as log:
                while True:
                    chunk = stream.read(8192)
                    if not chunk:
                        break
                    log.write(chunk)
                    tails[name].extend(chunk)
                log.flush()
                os.fsync(log.fileno())
        except BaseException as exc:  # propagate logging/reader failures to caller
            stream_errors.append(exc)
        finally:
            stream.close()

    threads = [
        threading.Thread(target=drain, args=("stdout", proc.stdout, stdout_path), daemon=True),
        threading.Thread(target=drain, args=("stderr", proc.stderr, stderr_path), daemon=True),
    ]
    for thread in threads:
        thread.start()

    timed_out = False
    try:
        proc.wait(timeout=timeout_seconds)
    except subprocess.TimeoutExpired:
        timed_out = True
        proc.terminate()
        try:
            proc.wait(timeout=terminate_grace_seconds)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
    finally:
        for thread in threads:
            thread.join(timeout=max(terminate_grace_seconds, 2.0))
        if any(thread.is_alive() for thread in threads):
            proc.kill()
            proc.wait()
            for thread in threads:
                thread.join(timeout=2.0)

    if stream_errors:
        raise RuntimeError(f"subprocess stream capture failed: {stream_errors[0]}") from stream_errors[0]
    return ProcessResult(
        argv=tuple(argv),
        exit_code=proc.returncode,
        timed_out=timed_out,
        duration_seconds=time.monotonic() - started,
        stdout_log=str(stdout_path),
        stderr_log=str(stderr_path),
        stdout_tail=bytes(tails["stdout"]).decode("utf-8", errors="replace"),
        stderr_tail=bytes(tails["stderr"]).decode("utf-8", errors="replace"),
    )


def run_authorized_bge_pull(
    executable: Path,
    *,
    preflight: PullPreflight,
    published_size_bytes: int,
    max_authorized_bytes: int,
    lock_path: Path,
    stdout_path: Path,
    stderr_path: Path,
    timeout_seconds: float = 2700.0,
) -> ProcessResult:
    """Serialize the single approved bge-m3 pull and enforce its artifact size cap."""
    preflight.require_ready()
    executable = Path(executable).resolve(strict=True)
    if not executable.is_file():
        raise FileNotFoundError("configured Ollama executable is not a file")
    if published_size_bytes <= 0 or max_authorized_bytes <= 0:
        raise ValueError("published and authorized sizes must be positive")
    if published_size_bytes > max_authorized_bytes:
        raise ValueError("published model size exceeds the authorized acquisition limit")

    lock_path = Path(lock_path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    fd = os.open(lock_path, flags, 0o600)
    try:
        os.write(fd, f"pid={os.getpid()} model=bge-m3:latest\n".encode("ascii"))
        os.close(fd)
        return run_captured_process(
            [str(executable), "pull", "bge-m3:latest"],
            timeout_seconds=timeout_seconds,
            stdout_path=stdout_path,
            stderr_path=stderr_path,
        )
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
        lock_path.unlink(missing_ok=True)
