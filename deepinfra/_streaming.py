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
from typing import Any

from ._exceptions import SandboxExecError
from ._sandbox_models import ExecEvent, ExecResult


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


class _ExecDecoder:
    """Type raw exec-stream lines; the exit event is held until the stream ends."""

    def __init__(self) -> None:
        self._returncode: int | None = None

    def feed(self, event: dict[str, Any]) -> Iterator[ExecEvent]:
        if "error" in event:
            raise SandboxExecError(str(event["error"]))
        if "stdout" in event:
            yield ExecEvent(type="stdout", data=event["stdout"])
        if "stderr" in event:
            yield ExecEvent(type="stderr", data=event["stderr"])
        if "returncode" in event:
            self._returncode = int(event["returncode"])

    def exit_event(self) -> ExecEvent:
        if self._returncode is None:
            raise SandboxExecError("Exec stream ended without a return code")
        return ExecEvent(type="exit", returncode=self._returncode)


def iter_exec_events(lines: Iterable[str]) -> Iterator[ExecEvent]:
    decoder = _ExecDecoder()
    for event in iter_ndjson(lines):
        yield from decoder.feed(event)
    yield decoder.exit_event()


async def aiter_exec_events(lines: AsyncIterator[str]) -> AsyncIterator[ExecEvent]:
    decoder = _ExecDecoder()
    async for event in aiter_ndjson(lines):
        for exec_event in decoder.feed(event):
            yield exec_event
    yield decoder.exit_event()


def fold_exec_events(events: Iterable[ExecEvent]) -> ExecResult:
    """Accumulate exec events into an ExecResult."""
    output: dict[str, list[str]] = {"stdout": [], "stderr": []}
    for event in events:
        if event.returncode is not None:
            return ExecResult(
                stdout="".join(output["stdout"]),
                stderr="".join(output["stderr"]),
                returncode=event.returncode,
            )
        output[event.type].append(event.data)
    raise AssertionError("unreachable")
