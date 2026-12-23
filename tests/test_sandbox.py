import json
from types import SimpleNamespace

import httpx
import pytest
import respx

from deepinfra import (
    NotFoundError,
    Sandbox,
    SandboxFailedError,
    SandboxInfo,
    SandboxTimeoutError,
    TooManySandboxesError,
    sandbox_api,
)

from .conftest import BASE_URL

SB_ID = "sb_abc"


def _info(state="running", **kw):
    return {
        "sandbox_id": SB_ID,
        "plan": kw.get("plan", "medium"),
        "image": kw.get("image", ""),
        "state": state,
        "tags": kw.get("tags", {}),
        "created_at": 1,
        "provider": "kata-qemu",
        "fail_reason": kw.get("fail_reason", ""),
    }


@respx.mock
def test_create_waits_until_running(client):
    create = respx.post(f"{BASE_URL}/v1/sandboxes").respond(json={"sandbox_id": SB_ID})
    get = respx.get(f"{BASE_URL}/v1/sandboxes/{SB_ID}")
    get.side_effect = [
        httpx.Response(200, json=_info("creating")),
        httpx.Response(200, json=_info("starting")),
        httpx.Response(200, json=_info("running")),
    ]
    sb = Sandbox.create(plan="medium", timeout="10m", tags={"job": "t"}, client=client)
    assert sb.id == SB_ID
    assert sb.state == "running"
    assert get.call_count == 3
    body = json.loads(create.calls.last.request.content)
    assert body == {
        "plan": "medium",
        "tags": {"job": "t"},
        "timeout_seconds": 600,
    }


@respx.mock
def test_create_no_wait_populates_fields(client):
    respx.post(f"{BASE_URL}/v1/sandboxes").respond(json={"sandbox_id": SB_ID})
    get = respx.get(f"{BASE_URL}/v1/sandboxes/{SB_ID}").respond(json=_info("creating"))
    sb = Sandbox.create(wait=False, client=client)
    assert sb.id == SB_ID
    assert sb.state == "creating"
    assert sb.plan == "medium"
    assert get.call_count == 1


@respx.mock
def test_sandbox_id_is_url_quoted(client):
    quoted = f"{BASE_URL}/v1/sandboxes/..%2Fmodels"
    get = respx.get(quoted).respond(status_code=404, json={"error": "Sandbox not found"})
    with pytest.raises(NotFoundError):
        Sandbox.from_id("../models", client=client)
    assert get.call_count == 1
    assert get.calls.last.request.url.raw_path.endswith(b"/v1/sandboxes/..%2Fmodels")


def test_from_id_empty_raises(client):
    with pytest.raises(ValueError):
        Sandbox.from_id("", client=client)


@respx.mock
@pytest.mark.parametrize("image, wait_timeout", [("", 300.0), ("python:3.12-slim", 720.0)])
def test_create_sends_an_image_only_when_given_and_waits_longer_for_one(
    client, monkeypatch, image, wait_timeout
):
    create = respx.post(f"{BASE_URL}/v1/sandboxes").respond(json={"sandbox_id": SB_ID})
    waited = []
    monkeypatch.setattr(
        Sandbox, "wait_until_running", lambda self, timeout: waited.append(timeout)
    )
    Sandbox.create(image=image, client=client)
    body = json.loads(create.calls.last.request.content)
    assert body.get("image") == (image or None)
    assert waited == [wait_timeout]


@respx.mock
def test_create_failed_state_raises_with_the_reason(client):
    reason = "Container failed to start (StartError)"
    respx.post(f"{BASE_URL}/v1/sandboxes").respond(json={"sandbox_id": SB_ID})
    respx.get(f"{BASE_URL}/v1/sandboxes/{SB_ID}").respond(
        json=_info("failed", fail_reason=reason)
    )
    with pytest.raises(SandboxFailedError, match=r"failed.*StartError") as excinfo:
        Sandbox.create(image="gcr.io/distroless/static-debian12", client=client)
    assert excinfo.value.sandbox_id == SB_ID
    assert excinfo.value.fail_reason == reason
    assert Sandbox.from_id(SB_ID, client=client).fail_reason == reason


@respx.mock
@pytest.mark.parametrize("image, waited", [("", 300), ("python@sha256:ab", 720)])
def test_wait_until_running_waits_longer_for_an_image_by_default(
    client, monkeypatch, image, waited
):
    respx.get(f"{BASE_URL}/v1/sandboxes/{SB_ID}").respond(
        json=_info("starting", image=image)
    )
    now = [0.0]
    clock = SimpleNamespace(
        monotonic=lambda: now[0], sleep=lambda s: now.__setitem__(0, now[0] + s)
    )
    monkeypatch.setattr(sandbox_api, "time", clock)
    sandbox = Sandbox(SandboxInfo(sandbox_id=SB_ID), client=client)
    with pytest.raises(SandboxTimeoutError, match=f"after {waited}s"):
        sandbox.wait_until_running()
    assert waited - 4 < now[0] <= waited


@respx.mock
def test_wait_timeout_mentions_id(client, monkeypatch):
    respx.post(f"{BASE_URL}/v1/sandboxes").respond(json={"sandbox_id": SB_ID})
    respx.get(f"{BASE_URL}/v1/sandboxes/{SB_ID}").respond(json=_info("creating"))
    with pytest.raises(SandboxTimeoutError, match=SB_ID) as excinfo:
        Sandbox.create(wait_timeout=0.5, client=client)
    assert excinfo.value.sandbox_id == SB_ID


@respx.mock
@pytest.mark.parametrize("failure", [httpx.Response(500), httpx.Response(429), httpx.ReadError("")])
def test_wait_survives_a_failed_poll(client, failure):
    respx.post(f"{BASE_URL}/v1/sandboxes/{SB_ID}/stop").respond(json={})
    get = respx.get(f"{BASE_URL}/v1/sandboxes/{SB_ID}")
    get.side_effect = [failure] * 3 + [httpx.Response(200, json=_info("stopped"))]
    Sandbox(SandboxInfo(sandbox_id=SB_ID, state="running"), client=client).stop()
    assert get.call_count == 4


@respx.mock
async def test_await_does_not_return_on_a_stale_state(client):
    get = respx.get(f"{BASE_URL}/v1/sandboxes/{SB_ID}")
    get.side_effect = [httpx.Response(500), httpx.Response(200, json=_info("failed"))]
    sb = Sandbox(SandboxInfo(sandbox_id=SB_ID, state="running"), client=client)
    with pytest.raises(SandboxFailedError):
        await sb.await_until_running()


@respx.mock
def test_wait_timeout_names_the_failed_poll_and_other_errors_raise_at_once(client):
    get = respx.get(f"{BASE_URL}/v1/sandboxes/{SB_ID}").respond(500, json={"error": "db down"})
    sb = Sandbox(SandboxInfo(sandbox_id=SB_ID, state="creating"), client=client)
    with pytest.raises(SandboxTimeoutError, match="last status check failed: 500: db down"):
        sb.wait_until_running(timeout=0.1)
    get.respond(404, json={"error": "Sandbox not found"})
    with pytest.raises(NotFoundError):
        sb.wait_until_running()
    assert get.call_count == 2


@respx.mock
def test_create_cap_error(client):
    respx.post(f"{BASE_URL}/v1/sandboxes").respond(
        status_code=429,
        json={"detail": {"error": "You have reached the maximum of 5 active sandboxes"}},
    )
    with pytest.raises(TooManySandboxesError, match="maximum of 5"):
        Sandbox.create(client=client)


@respx.mock
def test_from_id_and_refresh(client):
    get = respx.get(f"{BASE_URL}/v1/sandboxes/{SB_ID}")
    get.side_effect = [
        httpx.Response(200, json=_info("stopped")),
        httpx.Response(200, json=_info("running")),
    ]
    sb = Sandbox.from_id(SB_ID, client=client)
    assert sb.state == "stopped"
    sb.refresh()
    assert sb.state == "running"


@respx.mock
def test_from_id_not_found(client):
    respx.get(f"{BASE_URL}/v1/sandboxes/missing").respond(
        status_code=404, json={"detail": {"error": "Sandbox not found"}}
    )
    with pytest.raises(NotFoundError):
        Sandbox.from_id("missing", client=client)


@respx.mock
def test_list_with_client_side_tag_filter(client):
    respx.get(f"{BASE_URL}/v1/sandboxes").respond(
        json=[
            {**_info(), "sandbox_id": "sb_1", "tags": {"job": "etl", "env": "prod"}},
            {**_info(), "sandbox_id": "sb_2", "tags": {"job": "other"}},
        ]
    )
    all_sbs = Sandbox.list(client=client)
    assert [sb.id for sb in all_sbs] == ["sb_1", "sb_2"]
    filtered = Sandbox.list(tags={"job": "etl"}, client=client)
    assert [sb.id for sb in filtered] == ["sb_1"]


@respx.mock
def test_stop_start_terminate(client):
    stop = respx.post(f"{BASE_URL}/v1/sandboxes/{SB_ID}/stop").respond(json={})
    start = respx.post(f"{BASE_URL}/v1/sandboxes/{SB_ID}/start").respond(json={})
    get = respx.get(f"{BASE_URL}/v1/sandboxes/{SB_ID}")
    get.side_effect = [
        httpx.Response(200, json=_info("running")),  # from_id
        httpx.Response(200, json=_info("stopping")),  # stop() wait poll
        httpx.Response(200, json=_info("stopped")),
        httpx.Response(200, json=_info("running")),  # start() wait poll
    ]
    delete = respx.delete(f"{BASE_URL}/v1/sandboxes/{SB_ID}").respond(json={})

    sb = Sandbox.from_id(SB_ID, client=client)
    sb.stop()
    assert sb.state == "stopped"
    sb.start()
    assert sb.state == "running"
    sb.terminate()
    assert stop.call_count == 1
    assert start.call_count == 1
    assert delete.call_count == 1
    assert get.call_count == 4


@respx.mock
def test_stop_no_wait_skips_polling(client):
    respx.get(f"{BASE_URL}/v1/sandboxes/{SB_ID}").respond(json=_info("running"))
    stop = respx.post(f"{BASE_URL}/v1/sandboxes/{SB_ID}/stop").respond(json={})
    sb = Sandbox.from_id(SB_ID, client=client)
    sb.stop(wait=False)
    assert stop.call_count == 1
    assert sb.state == "running"  # not refreshed


@respx.mock
def test_stop_wait_timeout(client):
    respx.post(f"{BASE_URL}/v1/sandboxes/{SB_ID}/stop").respond(json={})
    respx.get(f"{BASE_URL}/v1/sandboxes/{SB_ID}").respond(json=_info("running"))
    sb = Sandbox.from_id(SB_ID, client=client)
    with pytest.raises(SandboxTimeoutError, match="stopped") as excinfo:
        sb.stop(wait_timeout=0.5)
    assert excinfo.value.sandbox_id == SB_ID


@respx.mock
def test_context_manager_terminates(client):
    respx.get(f"{BASE_URL}/v1/sandboxes/{SB_ID}").respond(json=_info("running"))
    delete = respx.delete(f"{BASE_URL}/v1/sandboxes/{SB_ID}").respond(json={})
    with Sandbox.from_id(SB_ID, client=client) as sb:
        assert sb.state == "running"
    assert delete.call_count == 1


@respx.mock
def test_context_manager_tolerates_already_deleted(client):
    respx.get(f"{BASE_URL}/v1/sandboxes/{SB_ID}").respond(json=_info("running"))
    respx.delete(f"{BASE_URL}/v1/sandboxes/{SB_ID}").respond(
        status_code=404, json={"error": "Sandbox not found"}
    )
    with Sandbox.from_id(SB_ID, client=client):
        pass


@respx.mock
async def test_async_lifecycle(client):
    respx.post(f"{BASE_URL}/v1/sandboxes").respond(json={"sandbox_id": SB_ID})
    get = respx.get(f"{BASE_URL}/v1/sandboxes/{SB_ID}")
    get.side_effect = [
        httpx.Response(200, json=_info("creating")),
        httpx.Response(200, json=_info("running")),
        httpx.Response(200, json=_info("stopped")),  # astop() wait poll
    ]
    stop = respx.post(f"{BASE_URL}/v1/sandboxes/{SB_ID}/stop").respond(json={})
    delete = respx.delete(f"{BASE_URL}/v1/sandboxes/{SB_ID}").respond(json={})

    sb = await Sandbox.acreate(client=client)
    assert sb.state == "running"
    await sb.astop()
    assert sb.state == "stopped"
    await sb.aterminate()
    assert stop.call_count == 1
    assert delete.call_count == 1


@respx.mock
def test_catalog(client):
    plans = [
        {"id": "nano", "vcpu": 1, "ram_gb": 1, "disk_gb": 10, "price_per_hour": 0.01},
        {"id": "medium", "vcpu": 4, "ram_gb": 8, "disk_gb": 40, "price_per_hour": 0.08},
    ]
    get = respx.get(f"{BASE_URL}/v1/sandboxes/catalog").respond(json=plans)
    result = Sandbox.catalog(client=client)
    assert get.call_count == 1
    assert [p.id for p in result] == ["nano", "medium"]
    assert result[0].vcpu == 1
    assert result[1].price_per_hour == 0.08


@respx.mock
async def test_acatalog(client):
    plans = [{"id": "nano", "vcpu": 1, "ram_gb": 1, "disk_gb": 10, "price_per_hour": 0.01}]
    respx.get(f"{BASE_URL}/v1/sandboxes/catalog").respond(json=plans)
    result = await Sandbox.acatalog(client=client)
    assert result[0].id == "nano"


@respx.mock
async def test_async_context_manager(client):
    respx.get(f"{BASE_URL}/v1/sandboxes/{SB_ID}").respond(json=_info("running"))
    delete = respx.delete(f"{BASE_URL}/v1/sandboxes/{SB_ID}").respond(json={})
    async with await Sandbox.afrom_id(SB_ID, client=client):
        pass
    assert delete.call_count == 1
