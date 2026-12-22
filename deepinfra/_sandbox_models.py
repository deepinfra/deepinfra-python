"""Pydantic models for the sandbox API wire format."""

from __future__ import annotations

from typing import Literal, Optional

import pydantic


class SandboxNetwork(pydantic.BaseModel):
    """A sandbox's network rule: what it can reach, and whether that is in force yet."""

    mode: str = "public"
    allow: list[str] = pydantic.Field(default_factory=list)
    # pydantic evaluates the annotation, and Python 3.9 has no `str | None`.
    status: Optional[str] = None  # noqa: UP045

    model_config = pydantic.ConfigDict(extra="ignore")

    @property
    def pending(self) -> bool:
        """True while the sandbox runs and its node has not confirmed the rule."""
        return self.status == "pending"


class SandboxInfo(pydantic.BaseModel):
    """Server-side view of a sandbox (GET /v1/sandboxes/{id})."""

    sandbox_id: str
    plan: str = ""
    image: str = ""
    state: str = ""
    tags: dict[str, str] = pydantic.Field(default_factory=dict)
    created_at: int = 0
    provider: str = ""
    fail_reason: str = ""
    # None from a server older than network rules.
    network: Optional[SandboxNetwork] = None  # noqa: UP045

    model_config = pydantic.ConfigDict(extra="ignore")


class SandboxPlan(pydantic.BaseModel):
    """A plan offered by GET /v1/sandboxes/catalog."""

    id: str
    vcpu: int
    ram_gb: int
    disk_gb: int
    price_per_hour: float

    model_config = pydantic.ConfigDict(extra="ignore")


class ExecEvent(pydantic.BaseModel):
    """A chunk of a running command's output, or its exit status (always the last event)."""

    type: Literal["stdout", "stderr", "exit"]
    data: str = ""
    returncode: Optional[int] = None  # noqa: UP045


class ExecResult(pydantic.BaseModel):
    """Aggregated result of a sandbox command."""

    stdout: str = ""
    stderr: str = ""
    returncode: int

    def check(self) -> ExecResult:
        """Return self, or raise CommandFailedError if the command exited non-zero."""
        if self.returncode != 0:
            from ._exceptions import CommandFailedError

            raise CommandFailedError(self)
        return self
