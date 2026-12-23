import json
from types import SimpleNamespace

import httpx
import pytest
import respx

from deepinfra import (
    ConflictError,
    InternalServerError,
    Sandbox,
    SandboxError,
    SandboxFailedError,
    SandboxInfo,
    SandboxNetwork,
    SandboxTimeoutError,
    sandbox_api,
)

from .conftest import BASE_URL

SB_ID = "sb_abc"
SB_URL = f"{BASE_URL}/v1/sandboxes/{SB_ID}"
API_HOSTS = ["api.deepinfra.com"]


def _network(mode, status=None):
    return {"mode": mode, "allow": API_HOSTS if mode == "allowlist" else [], "status": status}


def _info(state="running", network=None):
    info = {"sandbox_id": SB_ID, "state": state}
    return info if network is None else {**info, "network": network}


def _handle(client):
    return Sandbox(SandboxInfo(sandbox_id=SB_ID, state="running"), client=client)


def _body(route, call=-1):
    return json.loads(route.calls[call].request.content)


@respx.mock
@pytest.mark.parametrize(
    "rule, sent",
    [
        ("blocked", {"mode": "blocked", "allow": []}),
        ("allowlist", {"mode": "allowlist", "allow": API_HOSTS}),
        ({"mode": "allowlist", "allow": ["x.com"]}, {"mode": "allowlist", "allow": ["x.com"]}),
        (SandboxNetwork(mode="allowlist"), {"mode": "allowlist", "allow": API_HOSTS}),
        (
            SandboxNetwork(mode="blocked", status="applied"),
            {"mode": "blocked", "allow": []},
        ),
        ({"mode": "allowlist", "allow": "x.com"}, {"mode": "allowlist", "allow": ["x.com"]}),
        # An empty list is not widened to the default one: the server refuses it.
        ({"mode": "allowlist", "allow": []}, {"mode": "allowlist", "allow": []}),
    ],
)
def test_create_sends_the_rule(client, rule, sent):
    create = respx.post(f"{BASE_URL}/v1/sandboxes").respond(json={"sandbox_id": SB_ID})
    respx.get(SB_URL).respond(json=_info(network={**sent, "status": "applied"}))
    sb = Sandbox.create(network=rule, client=client)
    assert _body(create)["network"] == sent
    assert sb.network == SandboxNetwork(**sent, status="applied")


@respx.mock
def test_no_rule_sends_no_network_and_an_old_server_reports_none(client):
    create = respx.post(f"{BASE_URL}/v1/sandboxes").respond(json={"sandbox_id": SB_ID})
    respx.get(SB_URL).respond(json=_info())
    sb = Sandbox.create(client=client)
    assert "network" not in _body(create)
    assert sb.network is None


@respx.mock
@pytest.mark.parametrize("mode, polls", [("blocked", 2), ("public", 1)])
def test_create_waits_for_a_pending_rule_unless_public(client, mode, polls):
    respx.post(f"{BASE_URL}/v1/sandboxes").respond(json={"sandbox_id": SB_ID})
    get = respx.get(SB_URL)
    get.side_effect = [
        httpx.Response(200, json=_info(network=_network(mode, "pending"))),
        httpx.Response(200, json=_info(network=_network(mode, "applied"))),
    ]
    Sandbox.create(network=mode, client=client)
    assert get.call_count == polls


@respx.mock
def test_set_network_repeats_the_call_until_applied(client):
    respx.get(SB_URL).respond(json=_info(network=_network("allowlist", "pending")))
    put = respx.put(f"{SB_URL}/network")
    put.side_effect = [
        httpx.Response(200, json=_network("allowlist", "pending")),
        httpx.Response(200, json=_network("allowlist", "applied")),
    ]
    sb = _handle(client)
    network = sb.set_network("allowlist")
    assert put.call_count == 2
    assert _body(put, 0) == _body(put, 1) == {"mode": "allowlist", "allow": API_HOSTS}
    assert network.status == "applied"
    assert sb.network == network


@respx.mock
def test_set_network_without_wait_returns_pending(client):
    put = respx.put(f"{SB_URL}/network").respond(json=_network("blocked", "pending"))
    assert _handle(client).set_network("blocked", wait=False).pending
    assert put.call_count == 1


@respx.mock
def test_set_network_on_a_stopped_sandbox_does_not_wait(client):
    put = respx.put(f"{SB_URL}/network").respond(json=_network("blocked"))
    assert _handle(client).set_network("blocked").status is None
    assert put.call_count == 1


@respx.mock
def test_set_network_times_out(client, monkeypatch):
    respx.put(f"{SB_URL}/network").respond(json=_network("blocked", "pending"))
    respx.get(SB_URL).respond(500, json={"error": "db down"})
    now = [0.0]
    clock = SimpleNamespace(
        monotonic=lambda: now[0], sleep=lambda s: now.__setitem__(0, now[0] + s)
    )
    monkeypatch.setattr(sandbox_api, "time", clock)
    with pytest.raises(SandboxTimeoutError, match="after 60s; the last .* 500: db down") as excinfo:
        _handle(client).set_network("blocked")
    assert excinfo.value.sandbox_id == SB_ID
    assert 56 < now[0] <= 60


@respx.mock
def test_set_network_does_not_overwrite_a_newer_rule(client):
    put = respx.put(f"{SB_URL}/network").respond(json=_network("blocked", "pending"))
    respx.get(SB_URL).respond(json=_info(network=_network("public", "applied")))
    sb = _handle(client)
    with pytest.raises(SandboxError, match=f"{SB_ID} was changed to 'public' by another call"):
        sb.set_network("blocked")
    assert put.call_count == 1
    assert sb.network.mode == "public"
    with pytest.raises(SandboxError, match="changed to 'blocked'"):
        sb.set_network("allowlist", wait=False)


@respx.mock
async def test_aset_network_does_not_overwrite_a_newer_rule(client):
    put = respx.put(f"{SB_URL}/network").respond(json=_network("blocked", "pending"))
    respx.get(SB_URL).respond(json=_info(network=_network("public", "applied")))
    with pytest.raises(SandboxError, match="changed to 'public'"):
        await _handle(client).aset_network("blocked")
    assert put.call_count == 1


def _ended_while_pending(state, seen_by):
    pending = _info(network=_network("blocked", "pending"))
    ended = {**_info(state, _network("blocked")), "fail_reason": "node lost"}
    looks = [ended] if seen_by == "look" else [pending, ended]
    respx.get(SB_URL).side_effect = [httpx.Response(200, json=look) for look in looks]
    respx.put(f"{SB_URL}/network").side_effect = [
        httpx.Response(200, json=_network("blocked", status)) for status in ("pending", None)
    ]


@respx.mock
@pytest.mark.parametrize("seen_by", ["look", "repeat"])
@pytest.mark.parametrize("state", ["failed", "deleted"])
async def test_set_network_raises_if_the_sandbox_ends_while_it_waits(client, state, seen_by):
    match = f"entered state '{state}': node lost"
    _ended_while_pending(state, seen_by)
    with pytest.raises(SandboxFailedError, match=match) as excinfo:
        _handle(client).set_network("blocked")
    assert excinfo.value.fail_reason == "node lost"
    _ended_while_pending(state, seen_by)
    with pytest.raises(SandboxFailedError, match=match):
        await _handle(client).aset_network("blocked")


@respx.mock
@pytest.mark.parametrize("seen_by", ["look", "repeat"])
@pytest.mark.parametrize("state", ["stopping", "stopped"])
async def test_set_network_returns_if_the_sandbox_stops_while_it_waits(client, state, seen_by):
    _ended_while_pending(state, seen_by)
    assert _handle(client).set_network("blocked").status is None
    _ended_while_pending(state, seen_by)
    assert (await _handle(client).aset_network("blocked")).status is None


@respx.mock
def test_set_network_takes_one_host_as_a_string(client):
    put = respx.put(f"{SB_URL}/network").respond(json=_network("allowlist", "applied"))
    _handle(client).set_network("allowlist", allow="api.deepinfra.com")
    assert _body(put) == {"mode": "allowlist", "allow": API_HOSTS}


@respx.mock
def test_set_network_survives_failures_after_the_first_call(client):
    pending = httpx.Response(200, json=_info(network=_network("blocked", "pending")))
    applied = httpx.Response(200, json=_info(network=_network("blocked", "applied")))
    put = respx.put(f"{SB_URL}/network")
    put.side_effect = [
        httpx.Response(200, json=_network("blocked", "pending")),
        httpx.ReadError(""),
        httpx.Response(500),
    ]
    respx.get(SB_URL).side_effect = [httpx.Response(429), pending, applied]
    assert _handle(client).set_network("blocked").status == "applied"
    assert put.call_count == 2
    with pytest.raises(InternalServerError):  # the first call of another wait
        _handle(client).set_network("blocked")


@respx.mock
def test_set_network_in_the_wrong_state_is_a_conflict(client):
    respx.put(f"{SB_URL}/network").respond(409, json={"error": "Sandbox must be running"})
    with pytest.raises(ConflictError):
        _handle(client).set_network("blocked")


@respx.mock
async def test_aset_network_repeats_the_call_until_applied(client):
    respx.get(SB_URL).respond(json=_info(network=_network("blocked", "pending")))
    put = respx.put(f"{SB_URL}/network")
    put.side_effect = [
        httpx.Response(200, json=_network("blocked", "pending")),
        httpx.Response(200, json=_network("blocked", "applied")),
    ]
    assert (await _handle(client).aset_network("blocked")).status == "applied"
    assert put.call_count == 2
