"""Opt-in mux diagnostics without logging commands, paths or exception text."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import PureWindowsPath

from ..core.diagnostics import current_recorder
from ..core.network import NetworkStopped


@dataclass(slots=True)
class _Step:
    operation: str
    tool: str
    reported: list[BaseException]


_current: ContextVar[_Step | None] = ContextVar("unidl_mux_step", default=None)
_TOOLS = {"ffmpeg", "ffprobe", "mkvmerge", "mp4box", "auto"}


def _tool_label(tool: str) -> str:
    name = PureWindowsPath(tool).name.lower().removesuffix(".exe")
    return name if name in _TOOLS else "external tool"


def _trace_frames(exc: BaseException) -> list[dict[str, str | int]]:
    # The traceback is walked directly: no filenames, source text, locals,
    # arguments, stderr or chained exception messages are copied to the log.
    frames = []
    traceback = exc.__traceback__
    while traceback:
        frame = traceback.tb_frame
        frames.append({
            "module": frame.f_globals.get("__name__", ""),
            "function": frame.f_code.co_name,
            "line": traceback.tb_lineno,
        })
        traceback = traceback.tb_next
    return frames[-10:]


def _root_cause(exc: BaseException) -> BaseException:
    """Follow intentional wrapping without including unrelated handled errors."""
    seen = {id(exc)}
    while (cause := exc.__cause__) is not None and id(cause) not in seen:
        seen.add(id(cause))
        exc = cause
    return exc


@contextmanager
def mux_step(stage: str, operation: str, *, tool: str = "") -> Iterator[None]:
    """Record the most specific boundary that sees a given mux exception."""
    recorder = current_recorder()
    if recorder is None:
        yield
        return
    parent = _current.get()
    label = _tool_label(tool) if tool else parent.tool if parent else ""
    step = _Step(operation, label, parent.reported if parent else [])
    token = _current.set(step)
    try:
        yield
    except Exception as exc:
        from .embedding import DownloadCancelled

        cause = _root_cause(exc)
        if not isinstance(exc, (DownloadCancelled, NetworkStopped)) and not any(
            logged is exc or logged is cause for logged in step.reported
        ):
            # Diagnostics must never replace the original error or change a
            # retry/fallback decision (e.g. mkvmerge to FFmpeg).
            with suppress(Exception):
                frames = _trace_frames(cause)
                # Standalone managed_run uses subprocess.run rather than
                # managed_popen; classify a failure in its spawn path too.
                if stage == "execute" and any(
                    frame["module"] == "subprocess"
                    and frame["function"] in {"_get_handles", "_execute_child"}
                    for frame in frames
                ):
                    stage = "launch"
                site = " -> ".join(
                    f"{f['module']}.{f['function']}:{f['line']}" for f in frames
                )
                numbers = {}
                for field in ("winerror", "errno"):
                    value = getattr(cause, field, getattr(exc, field, None))
                    if isinstance(value, int):
                        numbers[field] = value
                label = f"{stage}: {operation}" + (f" ({step.tool})" if step.tool else "")
                detail = " ".join(f"{field}={value}" for field, value in numbers.items())
                exception_label = type(exc).__name__
                if cause is not exc:
                    exception_label += f" from {type(cause).__name__}"
                summary = f"{label}: {exception_label}" + (f" {detail}" if detail else "")
                recorder.record_event(
                    "mux.step_failed", stage=stage,
                    mirror_text=f"{summary} at {site}" if site else summary,
                    operation=operation, tool=step.tool, exception_type=type(exc).__name__,
                    cause_type=type(cause).__name__, frames=frames, **numbers,
                )
                step.reported.append(cause)
        raise
    finally:
        _current.reset(token)


@contextmanager
def mux_tool_step(executable: str, operation: str) -> Iterator[None]:
    """Trace media tools only when invoked by an active mux operation."""
    if _current.get() is None:
        yield
    else:
        with mux_step("execute", operation, tool=executable):
            yield


@contextmanager
def mux_tool_launch() -> Iterator[None]:
    step = _current.get()
    if step is None or not step.tool:
        yield
    else:
        with mux_step("launch", step.operation, tool=step.tool):
            yield
