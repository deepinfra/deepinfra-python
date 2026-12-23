import json

import httpx
import pytest
import respx

from deepinfra import (
    APITimeoutError,
    CommandFailedError,
    ConflictError,
    ExecEvent,
    Sandbox,
    SandboxExecError,
)
from deepinfra._sandbox_models import SandboxInfo
from deepinfra._streaming import fold_exec_events, iter_exec_events

from .conftest import BASE_URL

SB_ID = "sb_test123"


def _sandbox(client):
    return Sandbox(SandboxInfo(sandbox_id=SB_ID, state="running"), client=client)


def _ndjson(*events):
    return "".join(json.dumps(e) + "\n" for e in events)


@respx.mock
def test_exec_aggregates_stream(client):
    route = respx.post(f"{BASE_URL}/v1/sandboxes/{SB_ID}/exec").respond(
        text=_ndjson(
            {"stdout": "hello "},
            {"stderr": "warn\n"},
            {"stdout": "world"},
            {},  # heartbeat
            {"returncode": 0},
        ),
        content_type="application/x-ndjson",
    )
    result = _sandbox(client).exec("bash", "-c", "echo hello world")
    assert result.stdout == "hello world"
    assert result.stderr == "warn\n"
    assert result.returncode == 0
    body = json.loads(route.calls.last.request.content)
    assert body == {"command": ["bash", "-c", "echo hello world"], "timeout_seconds": 0}


@respx.mock
def test_exec_timeout_param_and_check(client):
    route = respx.post(f"{BASE_URL}/v1/sandboxes/{SB_ID}/exec").respond(
        text=_ndjson({"stderr": "boom"}, {"returncode": 3}),
    )
    result = _sandbox(client).exec("false", timeout="2m")
    assert result.returncode == 3
    with pytest.raises(CommandFailedError, match="code 3"):
        result.check()
    body = json.loads(route.calls.last.request.content)
    assert body["timeout_seconds"] == 120


@respx.mock
def test_exec_mid_stream_error(client):
    respx.post(f"{BASE_URL}/v1/sandboxes/{SB_ID}/exec").respond(
        text=_ndjson({"stdout": "partial"}, {"error": "sandbox died"}),
    )
    with pytest.raises(SandboxExecError, match="sandbox died"):
        _sandbox(client).exec("sleep", "100")


@respx.mock
def test_exec_missing_terminal_line(client):
    respx.post(f"{BASE_URL}/v1/sandboxes/{SB_ID}/exec").respond(
        text=_ndjson({"stdout": "partial"}),
    )
    with pytest.raises(SandboxExecError, match="without a return code"):
        _sandbox(client).exec("true")


@respx.mock
def test_exec_pre_stream_http_error(client):
    respx.post(f"{BASE_URL}/v1/sandboxes/{SB_ID}/exec").respond(
        status_code=409, json={"detail": {"error": "Sandbox is stopped, not running"}}
    )
    with pytest.raises(ConflictError, match="not running"):
        _sandbox(client).exec("true")


@respx.mock
def test_run_python_wraps_exec(client):
    route = respx.post(f"{BASE_URL}/v1/sandboxes/{SB_ID}/exec").respond(
        text=_ndjson({"stdout": "2\n"}, {"returncode": 0}),
    )
    result = _sandbox(client).run_python("print(1+1)")
    assert result.stdout == "2\n"
    body = json.loads(route.calls.last.request.content)
    assert body["command"] == ["python3", "-c", "print(1+1)"]


def test_exec_requires_command(client):
    for method in ("exec", "exec_stream", "aexec_stream"):
        with pytest.raises(ValueError):
            getattr(_sandbox(client), method)()


def test_fold_handles_split_reads():
    # Lines arriving fragmented across reads are reassembled by iter_lines;
    # fold only sees whole lines. Simulate the folded path directly.
    lines = ['{"stdout": "a"}', "", '{"stdout": "b"}', '{"returncode": 1}']
    result = fold_exec_events(iter_exec_events(iter(lines)))
    assert result.stdout == "ab"
    assert result.returncode == 1


@respx.mock
async def test_aexec(client):
    respx.post(f"{BASE_URL}/v1/sandboxes/{SB_ID}/exec").respond(
        text=_ndjson({"stdout": "async"}, {}, {"returncode": 0}),  # {} heartbeat
    )
    result = await _sandbox(client).aexec("echo", "async")
    assert result.stdout == "async"
    assert result.returncode == 0


@respx.mock
async def test_arun_python_error(client):
    respx.post(f"{BASE_URL}/v1/sandboxes/{SB_ID}/exec").respond(
        text=_ndjson({"error": "gone"}),
    )
    with pytest.raises(SandboxExecError, match="gone"):
        await _sandbox(client).arun_python("print(1)")


@respx.mock
def test_exec_http_read_timeout_derived(client):
    captured = {}

    def _capture(request):
        captured["timeout"] = request.extensions.get("timeout")
        return httpx.Response(200, text=_ndjson({"returncode": 0}))

    respx.post(f"{BASE_URL}/v1/sandboxes/{SB_ID}/exec").mock(side_effect=_capture)
    _sandbox(client).exec("true", timeout=600)
    assert captured["timeout"]["read"] == 630.0


class _Body(httpx.SyncByteStream, httpx.AsyncByteStream):
    """A response body that records how far it was read and whether it was closed."""

    def __init__(self, *chunks):
        self._chunks = chunks
        self.sent = 0
        self.closed = False

    def __iter__(self):
        for chunk in self._chunks:
            if isinstance(chunk, Exception):
                raise chunk
            self.sent += 1
            yield _ndjson(chunk).encode()

    async def __aiter__(self):
        for chunk in self:
            yield chunk

    def close(self):
        self.closed = True

    async def aclose(self):
        self.closed = True


def _mock_exec(body):
    return respx.post(f"{BASE_URL}/v1/sandboxes/{SB_ID}/exec").mock(
        return_value=httpx.Response(200, stream=body)
    )


EVENTS = [
    ExecEvent(type="stdout", data="a"),
    ExecEvent(type="stderr", data="b"),
    ExecEvent(type="exit", returncode=3),
]


@respx.mock
def test_exec_stream_yields_while_the_command_runs(client):
    body = _Body({"stdout": "a"}, {}, {"stderr": "b"}, {"returncode": 3}, {})
    route = _mock_exec(body)
    events = _sandbox(client).exec_stream("make", timeout="2m")
    assert not route.called  # the command starts with the iteration
    assert next(events) == EVENTS[0]
    assert body.sent == 1
    assert [next(events), next(events)] == EVENTS[1:]
    assert body.sent == 4  # the exit does not wait for the end of the stream
    assert list(events) == []
    sent = json.loads(route.calls.last.request.content)
    assert sent == {"command": ["make"], "timeout_seconds": 120}


@respx.mock
def test_leaving_exec_stream_closes_the_response(client):
    body = _Body({"stdout": "a"}, {"returncode": 0})
    _mock_exec(body)
    for _ in _sandbox(client).exec_stream("make"):
        break
    assert body.closed
    assert body.sent == 1


@respx.mock
async def test_aexec_stream_yields_and_closes(client):
    _mock_exec(_Body({"stdout": "a"}, {"stderr": "b"}, {"returncode": 3}))
    assert [e async for e in _sandbox(client).aexec_stream("make")] == EVENTS
    body = _Body({"stdout": "a"}, {"returncode": 0})
    _mock_exec(body)
    events = _sandbox(client).aexec_stream("make")
    assert await events.__anext__() == EVENTS[0]
    await events.aclose()
    assert body.closed
    assert body.sent == 1


@respx.mock
def test_exec_stream_errors_are_typed(client):
    for last, error in [
        ({"error": "sandbox died"}, SandboxExecError),
        ({}, SandboxExecError),  # the stream ends without a return code
        (httpx.ReadTimeout("stalled"), APITimeoutError),
    ]:
        _mock_exec(_Body({"stdout": "a"}, last))
        events = _sandbox(client).exec_stream("make")
        assert next(events) == EVENTS[0]
        with pytest.raises(error):
            next(events)


@respx.mock
async def test_a_connection_lost_after_the_return_code_is_ignored(client):
    def mock():
        _mock_exec(_Body({"stdout": "a"}, {"stderr": "b"}, {"returncode": 3}, httpx.ReadError("")))
        return _sandbox(client)

    assert list(mock().exec_stream("make")) == EVENTS
    assert [e async for e in mock().aexec_stream("make")] == EVENTS
    assert mock().exec("make").returncode == 3
    assert (await mock().aexec("make")).returncode == 3
