"""DeepInfra Sandboxes: isolated microVMs for running untrusted code.

    from deepinfra import Sandbox

    for plan in Sandbox.catalog():
        print(plan.id, plan.vcpu, plan.ram_gb, plan.price_per_hour)

    sb = Sandbox.create(plan="small", timeout="10m")
    r = sb.exec("bash", "-c", "pip install --break-system-packages pandas"
                " && python3 -c 'import pandas'")
    print(r.stdout, r.returncode)
    sb.fs.write("/workspace/in.csv", b"a,b\n1,2\n")
    data = sb.fs.read("/workspace/in.csv")
    sb.terminate()

Only paths under /workspace are readable/writable through fs, and /workspace is
the only directory that survives stop/start -- everything else reverts to the
sandbox's image. Pass image="python:3.12-slim" (any public image with /bin/sh)
to boot from your own image instead of the default one.

A sandbox reaches the public internet by default. Pass network="blocked" or
network="allowlist" to create() to limit that, and change it later with
sb.set_network().

Every method that calls the API has an async twin prefixed with "a"
(exec/aexec, create/acreate, ...).
"""

from __future__ import annotations

import builtins
import time
from collections.abc import AsyncGenerator, Generator, Mapping, Sequence
from typing import Any, Union
from urllib.parse import quote

from ._exceptions import (
    APIConnectionError,
    APIStatusError,
    DeepInfraError,
    NotFoundError,
    SandboxError,
    SandboxFailedError,
    SandboxTimeoutError,
)
from ._sandbox_models import ExecEvent, ExecResult, SandboxInfo, SandboxNetwork, SandboxPlan
from ._streaming import aiter_exec_events, fold_exec_events, iter_exec_events
from ._utils import backoff_delays, parse_duration, tags_match
from .clients.deepinfra import DeepInfraClient, RequestSpec, default_client

_SANDBOXES = "/v1/sandboxes"
_DEFAULT_WAIT_TIMEOUT = 300.0
# The server fails a custom image that is still starting only after 600 to 660 s.
_IMAGE_WAIT_TIMEOUT = 720.0
_DEFAULT_EXEC_TIMEOUT = 60
_EXEC_HTTP_GRACE = 30.0
_NETWORK_WAIT_TIMEOUT = 60.0
# One call waits 10 s for the node, and up to about 30 s when the cluster is slow.
_NETWORK_HTTP_TIMEOUT = 45.0
# How long an fs call that a 429 refuses is repeated, from the first refusal.
_FS_BUSY_TIMEOUT = 60.0
# The one list the server takes for "allowlist" for now.
_DEFAULT_ALLOW = ("api.deepinfra.com",)

_RUNNING = "running"
_STOPPED = "stopped"
_TERMINAL_STATES = ("failed", "deleted")

Duration = Union[int, float, str]
# A mode, or a whole rule: {"mode": ..., "allow": [...]} or a SandboxNetwork.
NetworkRule = Union[str, SandboxNetwork, Mapping[str, Any]]


class Sandbox:
    """Handle to one sandbox. Fields mirror the server; refresh() updates them."""

    def __init__(
        self,
        info: SandboxInfo,
        *,
        client: DeepInfraClient | None = None,
    ) -> None:
        self._info = info
        self._client = client or default_client()
        self.fs = SandboxFS(self)

    # -- cached server fields --

    @property
    def id(self) -> str:
        return self._info.sandbox_id

    @property
    def plan(self) -> str:
        return self._info.plan

    @property
    def image(self) -> str:
        return self._info.image

    @property
    def state(self) -> str:
        return self._info.state

    @property
    def tags(self) -> dict[str, str]:
        return self._info.tags

    @property
    def created_at(self) -> int:
        return self._info.created_at

    @property
    def provider(self) -> str:
        return self._info.provider

    @property
    def fail_reason(self) -> str:
        """Why the sandbox failed; empty unless its state is "failed"."""
        return self._info.fail_reason

    @property
    def network(self) -> SandboxNetwork | None:
        """The network rule; None from a server older than network rules."""
        return self._info.network

    def __repr__(self) -> str:
        return f"Sandbox(id={self.id!r}, state={self.state!r}, plan={self.plan!r})"

    # -- constructors --

    @classmethod
    def create(
        cls,
        *,
        plan: str = "",
        image: str = "",
        timeout: Duration | None = None,
        tags: Mapping[str, str] | None = None,
        network: NetworkRule | None = None,
        wait: bool = True,
        wait_timeout: float | None = None,
        client: DeepInfraClient | None = None,
    ) -> Sandbox:
        """Create a sandbox; by default block until it is running.

        ``image`` boots a public container image instead of the default one.
        ``network`` limits what the sandbox can reach: "public" (the default),
        "allowlist" (only api.deepinfra.com, and DNS) or "blocked".
        ``wait_timeout`` defaults to 300 s, or 720 s with an image, whose first
        pull can take minutes.
        """
        client = client or default_client()
        reply = client.request(cls._create_spec(plan, image, timeout, tags, network)).json()
        sandbox = cls(SandboxInfo(sandbox_id=reply["sandbox_id"]), client=client)
        if wait:
            sandbox.wait_until_running(timeout=_wait_timeout(wait_timeout, image))
        else:
            sandbox.refresh()
        return sandbox

    @classmethod
    async def acreate(
        cls,
        *,
        plan: str = "",
        image: str = "",
        timeout: Duration | None = None,
        tags: Mapping[str, str] | None = None,
        network: NetworkRule | None = None,
        wait: bool = True,
        wait_timeout: float | None = None,
        client: DeepInfraClient | None = None,
    ) -> Sandbox:
        client = client or default_client()
        reply = (
            await client.arequest(cls._create_spec(plan, image, timeout, tags, network))
        ).json()
        sandbox = cls(SandboxInfo(sandbox_id=reply["sandbox_id"]), client=client)
        if wait:
            await sandbox.await_until_running(timeout=_wait_timeout(wait_timeout, image))
        else:
            await sandbox.arefresh()
        return sandbox

    @classmethod
    def from_id(
        cls, sandbox_id: str, *, client: DeepInfraClient | None = None
    ) -> Sandbox:
        client = client or default_client()
        info = SandboxInfo.model_validate(
            client.request(_get_spec(sandbox_id)).json()
        )
        return cls(info, client=client)

    @classmethod
    async def afrom_id(
        cls, sandbox_id: str, *, client: DeepInfraClient | None = None
    ) -> Sandbox:
        client = client or default_client()
        info = SandboxInfo.model_validate(
            (await client.arequest(_get_spec(sandbox_id))).json()
        )
        return cls(info, client=client)

    @classmethod
    def list(
        cls,
        *,
        tags: Mapping[str, str] | None = None,
        client: DeepInfraClient | None = None,
    ) -> builtins.list[Sandbox]:
        """List this account's sandboxes, optionally filtered by tag subset."""
        client = client or default_client()
        items = client.request(_list_spec()).json()
        return cls._from_list(items, tags, client)

    @classmethod
    async def alist(
        cls,
        *,
        tags: Mapping[str, str] | None = None,
        client: DeepInfraClient | None = None,
    ) -> builtins.list[Sandbox]:
        client = client or default_client()
        items = (await client.arequest(_list_spec())).json()
        return cls._from_list(items, tags, client)

    @classmethod
    def catalog(
        cls,
        *,
        client: DeepInfraClient | None = None,
    ) -> builtins.list[SandboxPlan]:
        """List available sandbox plans with their specs and hourly pricing."""
        client = client or default_client()
        items = client.request(_catalog_spec()).json()
        return [SandboxPlan.model_validate(item) for item in items]

    @classmethod
    async def acatalog(
        cls,
        *,
        client: DeepInfraClient | None = None,
    ) -> builtins.list[SandboxPlan]:
        client = client or default_client()
        items = (await client.arequest(_catalog_spec())).json()
        return [SandboxPlan.model_validate(item) for item in items]

    # -- lifecycle --

    def refresh(self) -> Sandbox:
        self._info = SandboxInfo.model_validate(
            self._client.request(_get_spec(self.id)).json()
        )
        return self

    async def arefresh(self) -> Sandbox:
        self._info = SandboxInfo.model_validate(
            (await self._client.arequest(_get_spec(self.id))).json()
        )
        return self

    def wait_until_running(self, timeout: float | None = None) -> Sandbox:
        """``timeout`` defaults to 300 s, or 720 s for a custom image."""
        return self._wait_for_state(_RUNNING, timeout)

    def wait_until_stopped(self, timeout: float = _DEFAULT_WAIT_TIMEOUT) -> Sandbox:
        return self._wait_for_state(_STOPPED, timeout)

    async def await_until_running(self, timeout: float | None = None) -> Sandbox:
        return await self._await_for_state(_RUNNING, timeout)

    async def await_until_stopped(
        self, timeout: float = _DEFAULT_WAIT_TIMEOUT
    ) -> Sandbox:
        return await self._await_for_state(_STOPPED, timeout)

    def stop(
        self, *, wait: bool = True, wait_timeout: float = _DEFAULT_WAIT_TIMEOUT
    ) -> None:
        """Stop the sandbox (frees compute, keeps disk).

        Stopping is asynchronous server-side; by default block until the
        state is "stopped", so a following start() cannot race it.
        """
        self._client.request(_op_spec(self.id, "stop"))
        if wait:
            self.wait_until_stopped(timeout=wait_timeout)

    async def astop(
        self, *, wait: bool = True, wait_timeout: float = _DEFAULT_WAIT_TIMEOUT
    ) -> None:
        await self._client.arequest(_op_spec(self.id, "stop"))
        if wait:
            await self.await_until_stopped(timeout=wait_timeout)

    def start(self, *, wait: bool = True, wait_timeout: float | None = None) -> None:
        """Start a stopped sandbox; on another node a custom image is pulled again."""
        self._client.request(_op_spec(self.id, "start"))
        if wait:
            self.wait_until_running(timeout=wait_timeout)

    async def astart(
        self, *, wait: bool = True, wait_timeout: float | None = None
    ) -> None:
        await self._client.arequest(_op_spec(self.id, "start"))
        if wait:
            await self.await_until_running(timeout=wait_timeout)

    def set_network(
        self,
        rule: NetworkRule,
        *,
        allow: Sequence[str] | None = None,
        wait: bool = True,
        wait_timeout: float = _NETWORK_WAIT_TIMEOUT,
    ) -> SandboxNetwork:
        """Change what a running or stopped sandbox can reach.

        ``rule`` is "public", "allowlist" or "blocked", or a whole rule such as
        another sandbox's ``network``. By default block until the rule is in
        force; with ``wait=False`` the returned rule may still be ``pending``.
        Raises SandboxError if another call changes the rule meanwhile, and
        SandboxFailedError if the sandbox fails or is deleted during the wait.
        """
        spec = self._network_spec(rule, allow)
        mode = spec.json["mode"]
        started = time.monotonic()
        network = self._store_network(self._client.request(spec).json(), mode)
        poll_error: Exception | None = None
        for delay in backoff_delays():
            if not wait or not network.pending:
                return network
            if time.monotonic() + delay > started + wait_timeout:
                raise self._network_timeout_error(wait_timeout, poll_error)
            time.sleep(delay)
            poll_error = None
            try:
                # Look before each repeat: it must not overwrite a newer rule.
                self.refresh()
                network = self._refreshed_network(mode) or network
                if network.pending:
                    reply = self._store_network(self._client.request(spec).json(), mode)
                    if reply.status is None:
                        # No longer running; only a fresh state tells stopped from failed.
                        self.refresh()
                        reply = self._refreshed_network(mode) or reply
                    network = reply
            except DeepInfraError as exc:
                if not _is_transient(exc):
                    raise
                poll_error = exc
        raise AssertionError("unreachable")

    async def aset_network(
        self,
        rule: NetworkRule,
        *,
        allow: Sequence[str] | None = None,
        wait: bool = True,
        wait_timeout: float = _NETWORK_WAIT_TIMEOUT,
    ) -> SandboxNetwork:
        import asyncio

        spec = self._network_spec(rule, allow)
        mode = spec.json["mode"]
        started = time.monotonic()
        network = self._store_network((await self._client.arequest(spec)).json(), mode)
        poll_error: Exception | None = None
        for delay in backoff_delays():
            if not wait or not network.pending:
                return network
            if time.monotonic() + delay > started + wait_timeout:
                raise self._network_timeout_error(wait_timeout, poll_error)
            await asyncio.sleep(delay)
            poll_error = None
            try:
                # Look before each repeat: it must not overwrite a newer rule.
                await self.arefresh()
                network = self._refreshed_network(mode) or network
                if network.pending:
                    reply = self._store_network((await self._client.arequest(spec)).json(), mode)
                    if reply.status is None:
                        # No longer running; only a fresh state tells stopped from failed.
                        await self.arefresh()
                        reply = self._refreshed_network(mode) or reply
                    network = reply
            except DeepInfraError as exc:
                if not _is_transient(exc):
                    raise
                poll_error = exc
        raise AssertionError("unreachable")

    def terminate(self) -> None:
        self._client.request(_delete_spec(self.id))

    async def aterminate(self) -> None:
        await self._client.arequest(_delete_spec(self.id))

    # -- execution --

    def exec(self, *command: str, timeout: Duration | None = None) -> ExecResult:
        """Run a command and return its aggregated stdout/stderr/returncode."""
        return fold_exec_events(self.exec_stream(*command, timeout=timeout))

    async def aexec(
        self, *command: str, timeout: Duration | None = None
    ) -> ExecResult:
        events = self.aexec_stream(*command, timeout=timeout)
        return fold_exec_events([event async for event in events])

    def exec_stream(
        self, *command: str, timeout: Duration | None = None
    ) -> Generator[ExecEvent, None, None]:
        """Run a command and yield its output while it runs; the last event is its exit.

        The command starts when iteration starts. Leaving the loop early stops the
        reading, not the command, which runs until it exits or reaches its timeout.
        But the sandbox no longer counts it as activity, and its idle timeout can
        stop it: keep the sandbox's idle timeout longer than the command.
        """
        return self._exec_events(self._exec_spec(command, timeout))

    def aexec_stream(
        self, *command: str, timeout: Duration | None = None
    ) -> AsyncGenerator[ExecEvent, None]:
        """Iterate it with ``async for``, without ``await``."""
        return self._aexec_events(self._exec_spec(command, timeout))

    def run_python(self, code: str, *, timeout: Duration | None = None) -> ExecResult:
        """Run a Python snippet (python3 -c).

        For large scripts prefer fs.write("/workspace/script.py", code) +
        exec("python3", "/workspace/script.py").
        """
        return self.exec("python3", "-c", code, timeout=timeout)

    async def arun_python(
        self, code: str, *, timeout: Duration | None = None
    ) -> ExecResult:
        return await self.aexec("python3", "-c", code, timeout=timeout)

    # -- context managers (terminate on exit) --

    def __enter__(self) -> Sandbox:
        return self

    def __exit__(self, *exc_info: Any) -> None:
        try:
            self.terminate()
        except NotFoundError:
            pass

    async def __aenter__(self) -> Sandbox:
        return self

    async def __aexit__(self, *exc_info: Any) -> None:
        try:
            await self.aterminate()
        except NotFoundError:
            pass

    # -- internals --

    def _exec_events(self, spec: RequestSpec) -> Generator[ExecEvent, None, None]:
        with self._client.stream(spec) as response:
            yield from iter_exec_events(response.iter_lines())

    async def _aexec_events(self, spec: RequestSpec) -> AsyncGenerator[ExecEvent, None]:
        async with self._client.astream(spec) as response:
            async for event in aiter_exec_events(response.aiter_lines()):
                yield event

    def _wait_for_state(self, target: str, timeout: float | None) -> Sandbox:
        started = time.monotonic()
        for delay in backoff_delays():
            poll_error: Exception | None = None
            try:
                self.refresh()
            except DeepInfraError as exc:
                if not _is_transient(exc):
                    raise
                poll_error = exc
            else:
                self._check_wait_state(target)
                if self._reached(target):
                    return self
            # Set after a refresh: a handle that has not loaded yet has no image.
            limit = _wait_timeout(timeout, self.image)
            if time.monotonic() + delay > started + limit:
                raise self._wait_timeout_error(target, limit, poll_error)
            time.sleep(delay)
        raise AssertionError("unreachable")

    async def _await_for_state(self, target: str, timeout: float | None) -> Sandbox:
        import asyncio

        started = time.monotonic()
        for delay in backoff_delays():
            poll_error: Exception | None = None
            try:
                await self.arefresh()
            except DeepInfraError as exc:
                if not _is_transient(exc):
                    raise
                poll_error = exc
            else:
                self._check_wait_state(target)
                if self._reached(target):
                    return self
            limit = _wait_timeout(timeout, self.image)
            if time.monotonic() + delay > started + limit:
                raise self._wait_timeout_error(target, limit, poll_error)
            await asyncio.sleep(delay)
        raise AssertionError("unreachable")

    def _reached(self, target: str) -> bool:
        """A running sandbox refuses exec until a rule narrower than public is in force."""
        if self.state != target:
            return False
        return target != _RUNNING or not self._restriction_pending

    @property
    def _restriction_pending(self) -> bool:
        network = self.network
        return network is not None and network.mode != "public" and network.pending

    def _network_spec(self, rule: NetworkRule, allow: Sequence[str] | None) -> RequestSpec:
        return RequestSpec(
            "PUT",
            _id_path(self.id, "network"),
            json=_network_body(rule, allow),
            timeout=_NETWORK_HTTP_TIMEOUT,
        )

    def _store_network(self, reply: Any, mode: str) -> SandboxNetwork:
        network = SandboxNetwork.model_validate(reply)
        self._info.network = network
        self._requested_network(mode)
        return network

    def _refreshed_network(self, mode: str) -> SandboxNetwork | None:
        """_requested_network() right after a refresh; also raises if the sandbox ended."""
        self._check_wait_state(_RUNNING)
        return self._requested_network(mode)

    def _requested_network(self, mode: str) -> SandboxNetwork | None:
        """The rule last reported; raises if another call replaced the requested one."""
        network = self.network
        if network is not None and network.mode != mode:
            raise SandboxError(
                f"Network rule of sandbox {self.id} was changed to {network.mode!r} by another call"
            )
        return network

    def _network_timeout_error(
        self, timeout: float, poll_error: Exception | None
    ) -> SandboxTimeoutError:
        return SandboxTimeoutError(
            f"Network rule of sandbox {self.id} still pending after {timeout:.0f}s"
            f"{_last_poll(poll_error)}",
            sandbox_id=self.id,
        )

    def _check_wait_state(self, target: str) -> None:
        if self.state in _TERMINAL_STATES and self.state != target:
            reason = f": {self.fail_reason}" if self.fail_reason else ""
            raise SandboxFailedError(
                f"Sandbox {self.id} entered state {self.state!r}{reason}",
                sandbox_id=self.id,
                fail_reason=self.fail_reason,
            )

    def _wait_timeout_error(
        self, target: str, timeout: float, poll_error: Exception | None
    ) -> SandboxTimeoutError:
        pending = " with its network rule pending" if self._restriction_pending else ""
        return SandboxTimeoutError(
            f"Sandbox {self.id} still {self.state!r}{pending} (waiting for {target!r}) "
            f"after {timeout:.0f}s (terminate it if unwanted){_last_poll(poll_error)}",
            sandbox_id=self.id,
        )

    def _exec_spec(
        self, command: tuple[str, ...], timeout: Duration | None
    ) -> RequestSpec:
        if not command:
            raise ValueError("exec() needs at least one command argument")
        timeout_seconds = parse_duration(timeout) if timeout is not None else 0
        # Read timeout outlives the server-side command timeout so the
        # server's kill surfaces as a terminal error line, not a socket error.
        http_timeout = (timeout_seconds or _DEFAULT_EXEC_TIMEOUT) + _EXEC_HTTP_GRACE
        return RequestSpec(
            "POST",
            _id_path(self.id, "exec"),
            json={"command": list(command), "timeout_seconds": timeout_seconds},
            timeout=http_timeout,
        )

    @staticmethod
    def _create_spec(
        plan: str,
        image: str,
        timeout: Duration | None,
        tags: Mapping[str, str] | None,
        network: NetworkRule | None,
    ) -> RequestSpec:
        body: dict[str, Any] = {
            "plan": plan,
            "tags": dict(tags or {}),
            "timeout_seconds": parse_duration(timeout) if timeout is not None else 0,
        }
        if image:
            body["image"] = image
        if network is not None:
            body["network"] = _network_body(network)
        return RequestSpec("POST", _SANDBOXES, json=body)

    @classmethod
    def _from_list(
        cls,
        items: builtins.list[dict[str, Any]],
        tags: Mapping[str, str] | None,
        client: DeepInfraClient,
    ) -> builtins.list[Sandbox]:
        sandboxes = [
            cls(SandboxInfo.model_validate(item), client=client) for item in items
        ]
        if tags:
            sandboxes = [sb for sb in sandboxes if tags_match(tags, sb.tags)]
        return sandboxes


class SandboxFS:
    """File transfer to/from a sandbox (absolute paths inside the guest).

    While the server has too many file transfers at once (429), a call is
    repeated for up to a minute from the first refusal, then raises RateLimitError.
    """

    def __init__(self, sandbox: Sandbox) -> None:
        self._sandbox = sandbox

    def write(self, path: str, data: bytes | str) -> None:
        self._client.request(self._write_spec(path, data))

    async def awrite(self, path: str, data: bytes | str) -> None:
        await self._client.arequest(self._write_spec(path, data))

    def read(self, path: str) -> bytes:
        return self._client.request(self._read_spec(path)).content

    async def aread(self, path: str) -> bytes:
        return (await self._client.arequest(self._read_spec(path))).content

    @property
    def _client(self) -> DeepInfraClient:
        return self._sandbox._client

    def _write_spec(self, path: str, data: bytes | str) -> RequestSpec:
        if isinstance(data, str):
            data = data.encode("utf-8")
        return RequestSpec(
            "PUT",
            self._content_path(),
            params={"path": path},
            content=data,
            headers={"Content-Type": "application/octet-stream"},
            busy_timeout=_FS_BUSY_TIMEOUT,
        )

    def _read_spec(self, path: str) -> RequestSpec:
        return RequestSpec(
            "GET", self._content_path(), params={"path": path}, busy_timeout=_FS_BUSY_TIMEOUT
        )

    def _content_path(self) -> str:
        return _id_path(self._sandbox.id, "fs", "content")


def _network_body(rule: NetworkRule, allow: Sequence[str] | None = None) -> dict[str, Any]:
    """The wire form of a rule; the server refuses a list its mode does not take."""
    given: Sequence[str] | None
    if isinstance(rule, SandboxNetwork):
        mode = rule.mode
        given = rule.allow if "allow" in rule.model_fields_set else None
    elif isinstance(rule, str):
        mode, given = rule, None
    else:
        mode, given = rule["mode"], rule.get("allow")
    if allow is not None:
        given = allow
    if given is None:
        given = _DEFAULT_ALLOW if mode == "allowlist" else ()
    if isinstance(given, str):
        given = [given]
    return {"mode": mode, "allow": list(given)}


def _wait_timeout(wait_timeout: float | None, image: str) -> float:
    if wait_timeout is not None:
        return wait_timeout
    return _IMAGE_WAIT_TIMEOUT if image else _DEFAULT_WAIT_TIMEOUT


def _last_poll(error: Exception | None) -> str:
    return f"; the last status check failed: {error}" if error else ""


def _is_transient(error: Exception) -> bool:
    """True for a failed poll that a later one may not repeat: 5xx, 429 or no response."""
    if isinstance(error, APIStatusError):
        return error.status_code >= 500 or error.status_code == 429
    return isinstance(error, APIConnectionError)


def _id_path(sandbox_id: str, *suffix: str) -> str:
    """Build a /v1/sandboxes/{id}[/...] path with the id URL-quoted.

    Quoting keeps ids like "../models" from escaping the path, so a bad id
    always surfaces as a clean 404 instead of hitting an unrelated endpoint.
    """
    if not sandbox_id:
        raise ValueError("sandbox_id must not be empty")
    return "/".join((_SANDBOXES, quote(sandbox_id, safe=""), *suffix))


def _get_spec(sandbox_id: str) -> RequestSpec:
    return RequestSpec("GET", _id_path(sandbox_id), retry_connect=True)


def _list_spec() -> RequestSpec:
    return RequestSpec("GET", _SANDBOXES, retry_connect=True)


def _catalog_spec() -> RequestSpec:
    return RequestSpec("GET", f"{_SANDBOXES}/catalog", retry_connect=True)


def _op_spec(sandbox_id: str, op: str) -> RequestSpec:
    return RequestSpec("POST", _id_path(sandbox_id, op))


def _delete_spec(sandbox_id: str) -> RequestSpec:
    return RequestSpec("DELETE", _id_path(sandbox_id))
