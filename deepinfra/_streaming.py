"""NDJSON decoding for the sandbox exec stream.

The wire format is one JSON object per line:
    {"stdout": "chunk"} / {"stderr": "chunk"}   interleaved output
    {"returncode": 0}                            terminal line
    {"error": "message"}                         terminal line on failure
    {}                                           heartbeat (ignored)
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Iterable, Iterator
from contextlib import suppress
from typing import Any, cast

import httpx

from ._exceptions import SandboxExecError
from ._sandbox_models import ExecEvent, ExecResult

_NO_RETURN_CODE = "Exec stream ended without a return code"


def _parse_event(line: str) -> dict[str, Any] | None:
    """Decode one NDJSON line; None for blank lines and {} heartbeats."""
    line = line.strip()
    if not line:
        return None
    event = json.loads(line)
    if isinstance(event, dict) and event:
        return event
    return None


def iter_ndjson(lines: Iterable[str]) -> Iterator[dict[str, Any]]:
    for line in lines:
        event = _parse_event(line)
        if event is not None:
            yield event


async def aiter_ndjson(lines: AsyncIterator[str]) -> AsyncIterator[dict[str, Any]]:
    async for line in lines:
        event = _parse_event(line)
        if event is not None:
            yield event


def _output_events(event: dict[str, Any]) -> Iterator[ExecEvent]:
    """Type one raw exec-stream line; an error line raises."""
    if "error" in event:
        raise SandboxExecError(str(event["error"]))
    if "stdout" in event:
        yield ExecEvent(type="stdout", data=event["stdout"])
    if "stderr" in event:
        yield ExecEvent(type="stderr", data=event["stderr"])
    if "returncode" in event:
        yield ExecEvent(type="exit", returncode=int(event["returncode"]))


def iter_exec_events(lines: Iterator[str]) -> Iterator[ExecEvent]:
    for event in iter_ndjson(lines):
        yield from _output_events(event)
        if "returncode" in event:
            # Read to the end, so that the connection can be used again; the
            # command has finished, and a connection lost by now does not matter.
            with suppress(httpx.TransportError):
                for _ in lines:
                    pass
            return
    raise SandboxExecError(_NO_RETURN_CODE)


async def aiter_exec_events(lines: AsyncIterator[str]) -> AsyncIterator[ExecEvent]:
    async for event in aiter_ndjson(lines):
        for exec_event in _output_events(event):
            yield exec_event
        if "returncode" in event:
            with suppress(httpx.TransportError):
                async for _ in lines:
                    pass
            return
    raise SandboxExecError(_NO_RETURN_CODE)


def fold_exec_events(events: Iterable[ExecEvent]) -> ExecResult:
    """Accumulate exec events, the last of which is the exit, into an ExecResult."""
    *output, end = events
    return ExecResult(
        stdout="".join(e.data for e in output if e.type == "stdout"),
        stderr="".join(e.data for e in output if e.type == "stderr"),
        returncode=cast(int, end.returncode),
    )
