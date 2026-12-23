from types import SimpleNamespace

import httpx
import pytest
import respx

from deepinfra import BadRequestError, DeepInfraClient, NotFoundError, RateLimitError, Sandbox
from deepinfra._sandbox_models import SandboxInfo
from deepinfra.clients import deepinfra as client_module

from .conftest import API_KEY, BASE_URL

SB_ID = "sb_fs"
FS_URL = f"{BASE_URL}/v1/sandboxes/{SB_ID}/fs/content"


def _sandbox(client):
    return Sandbox(SandboxInfo(sandbox_id=SB_ID, state="running"), client=client)


@respx.mock
def test_fs_write_bytes(client):
    route = respx.put(FS_URL).respond(json={})
    payload = bytes(range(256))
    _sandbox(client).fs.write("/work/blob.bin", payload)
    request = route.calls.last.request
    assert request.url.params["path"] == "/work/blob.bin"
    assert request.headers["Content-Type"] == "application/octet-stream"
    assert request.content == payload


@respx.mock
def test_fs_write_str_encodes_utf8(client):
    route = respx.put(FS_URL).respond(json={})
    _sandbox(client).fs.write("/work/т.txt", "здрасти")
    assert route.calls.last.request.content == "здрасти".encode()


@respx.mock
def test_fs_read_bytes_roundtrip(client):
    payload = bytes(range(256)) * 3
    respx.get(FS_URL).respond(content=payload, content_type="application/octet-stream")
    assert _sandbox(client).fs.read("/work/blob.bin") == payload


@respx.mock
def test_fs_read_missing_file(client):
    respx.get(FS_URL).respond(status_code=404, json={"detail": {"error": "File not found"}})
    with pytest.raises(NotFoundError, match="File not found"):
        _sandbox(client).fs.read("/nope")


@respx.mock
def test_fs_read_directory_rejected(client):
    respx.get(FS_URL).respond(status_code=400, json={"error": "Is a directory"})
    with pytest.raises(BadRequestError, match="directory"):
        _sandbox(client).fs.read("/work")


@respx.mock
async def test_fs_async_roundtrip(client):
    respx.put(FS_URL).respond(json={})
    respx.get(FS_URL).respond(content=b"abc")
    sb = _sandbox(client)
    await sb.fs.awrite("/work/a", b"abc")
    assert await sb.fs.aread("/work/a") == b"abc"


BUSY = httpx.Response(429, json={"detail": {"error": "Too many file transfers at once"}})


@respx.mock
async def test_fs_repeats_a_call_refused_for_too_many_transfers(client):
    put, get = respx.put(FS_URL), respx.get(FS_URL)
    # More refusals than max_retries, which counts only failed connections.
    put.side_effect = [BUSY] * 4 + [httpx.Response(200, json={})] + [BUSY, httpx.Response(200)]
    get.side_effect = [BUSY, httpx.Response(200, content=b"abc")] * 2
    fs = _sandbox(client).fs
    fs.write("/workspace/a", b"abc")
    assert put.call_count == 5
    assert put.calls.last.request.content == b"abc"
    await fs.awrite("/workspace/a", b"abc")
    assert put.call_count == 7
    assert fs.read("/workspace/a") == await fs.aread("/workspace/a") == b"abc"


@respx.mock
def test_fs_gives_up_after_a_minute_of_refusals(client, monkeypatch):
    route = respx.get(FS_URL).mock(return_value=BUSY)
    now = [0.0]
    clock = SimpleNamespace(
        monotonic=lambda: now[0], sleep=lambda s: now.__setitem__(0, now[0] + s)
    )
    monkeypatch.setattr(client_module, "time", clock)
    with pytest.raises(RateLimitError, match="Too many file transfers"):
        _sandbox(client).fs.read("/workspace/a")
    assert 45 < now[0] <= 60
    assert 6 < route.call_count < 20


@respx.mock
async def test_fs_counts_the_minute_from_the_first_refusal(client, monkeypatch):
    now = [0.0]

    def refused_after_a_slow_upload(_request):
        now[0] += 100
        return BUSY

    clock = SimpleNamespace(monotonic=lambda: now[0], sleep=lambda _s: None)
    monkeypatch.setattr(client_module, "time", clock)
    put = respx.put(FS_URL)
    put.side_effect = [refused_after_a_slow_upload, httpx.Response(200)] * 2
    fs = _sandbox(client).fs
    fs.write("/workspace/a", b"abc")
    await fs.awrite("/workspace/a", b"abc")
    assert put.call_count == 4


@respx.mock
def test_other_calls_and_max_retries_0_do_not_repeat_a_429(client):
    route = respx.post(f"{BASE_URL}/v1/sandboxes").mock(return_value=BUSY)
    with pytest.raises(RateLimitError):
        Sandbox.create(client=client)
    assert route.call_count == 1
    route = respx.get(FS_URL).mock(return_value=BUSY)
    with pytest.raises(RateLimitError):
        _sandbox(DeepInfraClient(API_KEY, max_retries=0)).fs.read("/workspace/a")
    assert route.call_count == 1
