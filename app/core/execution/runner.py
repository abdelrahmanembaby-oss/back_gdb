"""Unified task runner.

Spawns the worker subprocess and routes events directly to TaskExecutionState.
Previously split across engine.py (subprocess/IPC) and runner.py (queue/thread/state routing).
Merged: the generator→queue→sender-thread chain is replaced by inline state.handle_event() calls.
"""

import logging
import os
import queue
import signal
import subprocess
import sys
import threading
import time
from contextlib import contextmanager

from app.core.config import settings
from app.core.execution.contracts import ErrorEvent, LogEvent, ProgressEvent, ResultEvent
from app.core.execution.diagnostics import infer_process_failure, tail_text
from app.core.execution.payload import TaskExecutionContext, TaskPayload
from app.core.execution.state import TaskExecutionState
from app.core.logging import logger
from app.constants.task_status import TaskStatus
from app.utils.serialization import json_loads

POST_EXIT_STDOUT_DRAIN_GRACE_SECONDS = 2.0


@contextmanager
def _task_heartbeat(state: TaskExecutionState):
    stop_event = threading.Event()

    def _pulse():
        while not stop_event.is_set():
            try:
                state.heartbeat()
            except Exception as e:
                logger.warning(f"heartbeat_failed: {e}")
            if stop_event.wait(30):
                break

    thread = threading.Thread(target=_pulse, daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop_event.set()
        if thread.is_alive():
            thread.join(timeout=1.0)


def _kill_process_group(process: subprocess.Popen) -> None:
    try:
        pgid = os.getpgid(process.pid)
        os.killpg(pgid, signal.SIGTERM)
        time.sleep(2)
        os.killpg(pgid, signal.SIGKILL)
    except Exception:
        process.kill()


def _handle_process_exit(
    process: subprocess.Popen,
    received_terminal_event: bool,
    stdout_buffer: list[str],
    stderr_buffer: list[str],
    state: TaskExecutionState,
) -> None:
    retcode = process.poll()
    if retcode != 0 and not received_terminal_event:
        failure_code, error_details, error_msg = infer_process_failure(
            phase="worker_process",
            exit_code=retcode,
            stdout="\n".join(stdout_buffer),
            stderr="\n".join(stderr_buffer),
        )
        state.handle_event(ErrorEvent(
            error=error_msg,
            failure_code=failure_code,
            error_details=error_details,
        ))


def _finalize_exited_process(
    process: subprocess.Popen,
    *,
    received_terminal_event: bool,
    stdout_buffer: list[str],
    stderr_buffer: list[str],
    state: TaskExecutionState,
    stdout_closed: threading.Event,
    process_exited_at: float | None,
    force: bool = False,
) -> bool:
    """Finalize once the worker has exited.

    Normally we wait for stdout EOF so the reader thread can flush the final
    event stream. In Batch, descendant processes can inherit stdout and keep the
    pipe open forever even after the worker exits. When that happens, `force`
    lets us stop waiting after a short grace period.
    """
    retcode = process.poll()
    if retcode is None:
        return False

    if not stdout_closed.is_set() and not force:
        return False

    if not stdout_closed.is_set() and force:
        drain_for = max(0.0, time.time() - (process_exited_at or time.time()))
        logger.warning(
            "Runner: worker process exited but stdout never reached EOF after %.1fs; "
            "finalizing anyway. A descendant process likely inherited stdout and kept "
            "the pipe open.",
            drain_for,
        )

    _handle_process_exit(process, received_terminal_event, stdout_buffer, stderr_buffer, state)
    return True


def _execute_subprocess(payload: TaskPayload, state: TaskExecutionState, timeout: int) -> None:
    """Spawn the worker subprocess and route events directly to state."""
    from app.utils.files import get_current_workspace

    # Recompute workspace locally so Cloud Run uses its own /app/workspace
    # rather than the dispatcher's dev path baked into the payload.
    workspace_path = str(
        get_current_workspace(
            payload.context.session_id,
            payload.context.task_id,
        ).resolve()
    )

    env = os.environ.copy()
    env.update(settings.execution.subprocess_env_vars)
    project_root = os.path.dirname(
        os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    )
    env["PYTHONPATH"] = f"{project_root}:{env.get('PYTHONPATH', '')}".strip(":")

    updated_context = TaskExecutionContext.model_validate({
        **payload.context.model_dump(),
        "workspace_path": workspace_path,
    })
    config_json = payload.model_copy(update={"context": updated_context}).to_json()

    process = subprocess.Popen(
        [sys.executable, "-u", "-m", "app.core.execution.worker"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=workspace_path,
        env=env,
        text=True,
        bufsize=1,
        start_new_session=True,
    )

    # Multiplex stdout + stderr onto one queue so a single loop drives both.
    thread_errors: list[Exception] = []
    output_queue: queue.Queue[tuple[str, str | None]] = queue.Queue()
    stdout_closed = threading.Event()

    def _write_stdin():
        try:
            process.stdin.write(config_json)
            process.stdin.close()
        except Exception as e:
            logger.error(f"Runner: stdin writer failed: {e}")
            thread_errors.append(e)

    def _read_stdout():
        try:
            for line in process.stdout:
                output_queue.put(("stdout", line))
        except Exception as e:
            logger.warning(f"Runner: stdout reader failed: {e}")
            thread_errors.append(e)
        finally:
            stdout_closed.set()
            output_queue.put(("stdout_eof", None))

    def _read_stderr():
        try:
            for line in process.stderr:
                output_queue.put(("stderr", line))
        except Exception as e:
            logger.warning(f"Runner: stderr reader failed: {e}")
        finally:
            output_queue.put(("stderr_eof", None))

    for fn in (_write_stdin, _read_stdout, _read_stderr):
        threading.Thread(target=fn, daemon=True).start()

    start_time = time.time()
    received_terminal_event = False
    stdout_buffer: list[str] = []
    stderr_buffer: list[str] = []
    process_exited_at: float | None = None

    try:
        while True:
            if thread_errors:
                raise RuntimeError(f"Runner stdin writer failed: {thread_errors[0]}")

            if time.time() - start_time > timeout:
                _kill_process_group(process)
                state.handle_event(ErrorEvent(
                    error=f"Task timed out after {timeout}s",
                    failure_code="TIMEOUT",
                    error_details={
                        "phase": "runner",
                        "error_type": "Timeout",
                    },
                ))
                return

            if process_exited_at is None and process.poll() is not None:
                process_exited_at = time.time()

            if (
                process_exited_at is not None
                and time.time() - process_exited_at >= POST_EXIT_STDOUT_DRAIN_GRACE_SECONDS
                and _finalize_exited_process(
                    process,
                    received_terminal_event=received_terminal_event,
                    stdout_buffer=stdout_buffer,
                    stderr_buffer=stderr_buffer,
                    state=state,
                    stdout_closed=stdout_closed,
                    process_exited_at=process_exited_at,
                    force=True,
                )
            ):
                break

            try:
                stream_name, line = output_queue.get(timeout=0.5)
            except queue.Empty:
                if _finalize_exited_process(
                    process,
                    received_terminal_event=received_terminal_event,
                    stdout_buffer=stdout_buffer,
                    stderr_buffer=stderr_buffer,
                    state=state,
                    stdout_closed=stdout_closed,
                    process_exited_at=process_exited_at,
                ):
                    break
                continue

            if stream_name.endswith("_eof"):
                if _finalize_exited_process(
                    process,
                    received_terminal_event=received_terminal_event,
                    stdout_buffer=stdout_buffer,
                    stderr_buffer=stderr_buffer,
                    state=state,
                    stdout_closed=stdout_closed,
                    process_exited_at=process_exited_at,
                ):
                    break
                continue

            clean_line = (line or "").strip()
            if not clean_line:
                continue

            if stream_name == "stderr":
                stderr_buffer.append(clean_line)
                print(f"WORKER_STDERR: {clean_line}", flush=True)
                continue

            if clean_line.startswith("[GRIID_EVENT]"):
                try:
                    event_data = json_loads(clean_line[len("[GRIID_EVENT]"):])
                    etype = event_data.get("type")
                    if etype in ("result", "error"):
                        received_terminal_event = True

                    if etype == "progress":
                        state.handle_event(ProgressEvent.model_validate(event_data))
                    elif etype == "log":
                        event = LogEvent.model_validate(event_data)
                        level = getattr(logging, event.level.upper(), logging.INFO)
                        logger.log(level, f"[Task] {event.message}")
                        if level >= logging.INFO:
                            print(f"WORKER_LOG: {event.message}", flush=True)
                    elif etype == "result":
                        state.handle_event(ResultEvent.model_validate(event_data))
                    elif etype == "error":
                        event = ErrorEvent.model_validate(event_data)
                        logger.error(
                            "task_execution_error",
                            error=event.error,
                            failure_code=event.failure_code,
                            error_details=event.error_details,
                        )
                        state.handle_event(event)
                except Exception as e:
                    state.handle_event(ErrorEvent(
                        error=f"Failed to parse worker event: {e}",
                        failure_code="EVENT_PARSE_FAILED",
                        error_details={
                            "phase": "runner",
                            "bad_line": tail_text(clean_line, max_lines=1, max_chars=500),
                        },
                    ))
            else:
                stdout_buffer.append(clean_line)
                logger.info(f"[Task] {clean_line}")
                print(f"WORKER_LOG: {clean_line}", flush=True)

    except Exception as e:
        _kill_process_group(process)
        state.handle_event(ErrorEvent(
            error=str(e),
            failure_code="RUNNER_FAILURE",
            error_details={
                "phase": "runner",
                "error_type": e.__class__.__name__,
            },
        ))


def execute_tool_logic(payload_json: str) -> dict:
    """Execute a tool: spawn subprocess, drive state updates, finalize."""
    from app.services.duckdb_service import duckdb_service

    payload = TaskPayload.from_json(payload_json)
    ctx = payload.context

    if ctx.trace_id:
        from app.core.context import set_trace_id
        set_trace_id(ctx.trace_id)

    logger.info(f"Task Started: {payload.tool_name or payload.function_name}")

    state = TaskExecutionState(payload)

    try:
        with duckdb_service.task_scope():
            state.report_progress("Getting started...", 0.0)
            with _task_heartbeat(state):
                _execute_subprocess(
                    payload, state,
                    timeout=settings.execution.code_execution_timeout,
                )
        result = state.finalize()
        return result.model_dump()

    except Exception as e:
        logger.exception(f"Tool execution failed: {e}")
        error_result = {
            "name": payload.tool_name or payload.function_name,
            "task_id": ctx.task_id,
            "external_id": ctx.external_id,
            "status": TaskStatus.FAILURE.value,
            "is_background": True,
            "message": str(e),
            "session_id": ctx.session_id,
            "toolcall_id": ctx.toolcall_id,
            "error_details": {"phase": "runner", "error_type": e.__class__.__name__},
        }
        if not state._finalized:
            try:
                state.finalize(error_result)
            except Exception as finalize_err:
                logger.critical(
                    f"[Runner] finalize failed while reporting tool error — task result may not be persisted: {finalize_err}"
                )
        raise


if __name__ == "__main__":
    payload_data = sys.stdin.read()
    if payload_data:
        execute_tool_logic(payload_data)
