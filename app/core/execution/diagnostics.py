"""Shared failure diagnostics and subprocess helpers for task execution."""

from __future__ import annotations

import signal
import subprocess
import errno
import time
from typing import Any, Optional

from app.core.logging import logger


def tail_text(text: Optional[str], max_lines: int = 50, max_chars: int = 4000) -> Optional[str]:
    """Return a compact tail of a potentially large text blob."""
    if not text:
        return None
    lines = text.splitlines()
    tailed = "\n".join(lines[-max_lines:])
    if len(tailed) > max_chars:
        return tailed[-max_chars:]
    return tailed


def first_nonempty_line(text: Optional[str]) -> Optional[str]:
    """Return the first non-empty line from a text blob."""
    if not text:
        return None
    for line in text.splitlines():
        stripped = line.strip()
        if stripped:
            return stripped
    return None



def text_looks_like_oom(*chunks: Optional[str]) -> bool:
    """Heuristic check for OOM-like diagnostics."""
    haystack = "\n".join(chunk for chunk in chunks if chunk).lower()
    if not haystack:
        return False
    markers = (
        "out of memory",
        "cannot allocate memory",
        "memory exhausted",
        "std::bad_alloc",
        "killed process",
    )
    return any(marker in haystack for marker in markers)


def text_looks_like_disk_space(*chunks: Optional[str]) -> bool:
    """Heuristic check for disk / ephemeral storage exhaustion diagnostics."""
    haystack = "\n".join(chunk for chunk in chunks if chunk).lower()
    if not haystack:
        return False
    markers = (
        "no space left on device",
        "enospc",
        "disk quota exceeded",
        "errno 28",
    )
    return any(marker in haystack for marker in markers)


def infer_failure_code(
    *,
    phase: Optional[str] = None,
    exit_code: Optional[int] = None,
    signal_name: Optional[str] = None,
    oom_suspected: bool = False,
    disk_space_suspected: bool = False,
    timeout: bool = False,
    missing_dependency: bool = False,
) -> str:
    """Infer a stable failure code from execution context."""
    if timeout:
        return "TIMEOUT"
    if missing_dependency:
        return "MISSING_DEPENDENCY"
    if disk_space_suspected:
        return "DISK_SPACE"
    if oom_suspected or exit_code in {137, -9} or signal_name == "SIGKILL":
        return "OOM"
    if phase:
        normalized = phase.upper().replace("-", "_").replace(" ", "_")
        return f"{normalized}_FAILED"
    return "EXECUTION_FAILED"


def infer_process_failure(
    *,
    phase: str,
    exit_code: Optional[int] = None,
    stdout: Optional[str] = None,
    stderr: Optional[str] = None,
) -> tuple[str, dict[str, Any], str]:
    """Infer failure details for a local worker process crash."""
    oom_suspected = text_looks_like_oom(tail_text(stdout), tail_text(stderr))
    disk_space_suspected = text_looks_like_disk_space(tail_text(stdout), tail_text(stderr))
    signal_name = "SIGKILL" if exit_code in {137, -9} else None
    failure_code = infer_failure_code(
        phase=phase,
        exit_code=exit_code,
        signal_name=signal_name,
        oom_suspected=oom_suspected,
        disk_space_suspected=disk_space_suspected,
    )
    error_msg = f"Process exited with code {exit_code}"
    if failure_code == "OOM":
        error_msg = "Process was killed by the system (OOM/Out of Memory suspected)"
    elif failure_code == "DISK_SPACE":
        error_msg = "Process failed because local disk / ephemeral storage was exhausted"
    details = {
        "phase": phase,
        "error_type": "AbnormalExit",
        "exit_code": exit_code,
        "oom_suspected": oom_suspected,
        "disk_space_suspected": disk_space_suspected,
    }
    return failure_code, details, error_msg


class SubprocessExecutionError(RuntimeError):
    """Structured subprocess failure with preserved command diagnostics."""

    def __init__(
        self,
        *,
        phase: str,
        cmd: Any,
        exit_code: Optional[int] = None,
        stdout: Optional[str] = None,
        stderr: Optional[str] = None,
        signal_name: Optional[str] = None,
        timeout: bool = False,
        missing_dependency: bool = False,
        note: Optional[str] = None,
    ):
        self.phase = phase
        self.cmd = cmd
        self.exit_code = exit_code
        self.stdout = stdout
        self.stderr = stderr
        self.signal_name = signal_name
        self.timeout = timeout
        self.missing_dependency = missing_dependency
        self.oom_suspected = text_looks_like_oom(stdout, stderr)
        self.disk_space_suspected = text_looks_like_disk_space(stdout, stderr)
        self.failure_code = infer_failure_code(
            phase=phase,
            exit_code=exit_code,
            signal_name=signal_name,
            oom_suspected=self.oom_suspected,
            disk_space_suspected=self.disk_space_suspected,
            timeout=timeout,
            missing_dependency=missing_dependency,
        )

        summary = note or (
            f"{phase} failed"
            + (f" with exit code {exit_code}" if exit_code is not None else "")
            + (f" ({signal_name})" if signal_name else "")
        )
        super().__init__(summary)

    def human_message(self) -> str:
        """Return a concise operator-facing message with the best available detail."""
        detail = first_nonempty_line(self.stderr) or first_nonempty_line(self.stdout)
        base = str(self)
        if detail:
            return f"{base}: {detail}"
        return base

    def to_error_details(self) -> dict[str, Any]:
        return {
            "phase": self.phase,
            "error_type": self.__class__.__name__,
            "exit_code": self.exit_code,
            "signal": self.signal_name,
            "oom_suspected": self.oom_suspected,
            "disk_space_suspected": self.disk_space_suspected,
            "missing_dependency": self.missing_dependency,
            "timeout": self.timeout,
        }


def exception_error_details(exc: BaseException, *, phase: Optional[str] = None) -> dict[str, Any]:
    """Convert any exception into a structured diagnostic envelope."""
    if isinstance(exc, SubprocessExecutionError):
        return exc.to_error_details()

    return {
        "phase": phase,
        "error_type": exc.__class__.__name__,
        "oom_suspected": isinstance(exc, MemoryError) or text_looks_like_oom(str(exc)),
        "disk_space_suspected": (
            isinstance(exc, OSError) and getattr(exc, "errno", None) in {errno.ENOSPC, errno.EDQUOT}
        ) or text_looks_like_disk_space(str(exc)),
    }


def run_checked_subprocess(
    cmd: list[str],
    *,
    phase: str,
    cwd: Optional[str] = None,
    env: Optional[dict[str, str]] = None,
    timeout: Optional[int] = None,
) -> subprocess.CompletedProcess[str]:
    """Run a subprocess and raise a structured error on failure."""
    started_at = time.monotonic()
    executable = str(cmd[0]) if cmd else None
    logger.info(
        "subprocess_phase_started",
        phase=phase,
        executable=executable,
        arg_count=len(cmd),
        cwd=cwd,
        timeout_seconds=timeout,
    )
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            cwd=cwd,
            env=env,
            timeout=timeout,
        )
    except FileNotFoundError as exc:
        logger.error(
            "subprocess_phase_missing_executable",
            phase=phase,
            executable=executable,
            elapsed_ms=round((time.monotonic() - started_at) * 1000, 2),
            error=str(exc),
        )
        raise SubprocessExecutionError(
            phase=phase,
            cmd=cmd,
            stderr=str(exc),
            missing_dependency=True,
            note=f"{phase} failed: missing executable",
        ) from exc
    except subprocess.TimeoutExpired as exc:
        logger.error(
            "subprocess_phase_timed_out",
            phase=phase,
            executable=executable,
            elapsed_ms=round((time.monotonic() - started_at) * 1000, 2),
            timeout_seconds=timeout,
        )
        raise SubprocessExecutionError(
            phase=phase,
            cmd=cmd,
            stdout=exc.stdout,
            stderr=exc.stderr,
            timeout=True,
            note=f"{phase} timed out",
        ) from exc

    if result.returncode != 0:
        signal_name = None
        if result.returncode is not None and result.returncode < 0:
            try:
                signal_name = signal.Signals(-result.returncode).name
            except Exception:
                signal_name = f"SIG{-result.returncode}"
        logger.error(
            "subprocess_phase_failed",
            phase=phase,
            executable=executable,
            exit_code=result.returncode,
            signal=signal_name,
            elapsed_ms=round((time.monotonic() - started_at) * 1000, 2),
            stdout_tail=tail_text(result.stdout, max_lines=10, max_chars=1000),
            stderr_tail=tail_text(result.stderr, max_lines=10, max_chars=1000),
        )
        raise SubprocessExecutionError(
            phase=phase,
            cmd=cmd,
            exit_code=result.returncode,
            stdout=result.stdout,
            stderr=result.stderr,
            signal_name=signal_name,
        )
    logger.info(
        "subprocess_phase_finished",
        phase=phase,
        executable=executable,
        exit_code=result.returncode,
        elapsed_ms=round((time.monotonic() - started_at) * 1000, 2),
        stdout_bytes=len(result.stdout or ""),
        stderr_bytes=len(result.stderr or ""),
    )
    return result


def run_checked_subprocess_capture(
    cmd: list[str],
    *,
    phase: str,
    cwd: Optional[str] = None,
    env: Optional[dict[str, str]] = None,
    timeout: Optional[int] = None,
) -> str:
    """Run a subprocess and return stdout text."""
    return run_checked_subprocess(cmd, phase=phase, cwd=cwd, env=env, timeout=timeout).stdout
