"""Direct structural pin for the runs.* job-handler DI container (ADR-0268, #866)."""

from __future__ import annotations

import dataclasses
from typing import cast

import pytest
from pydantic import SecretStr

from kdive.jobs.handlers.runs.ports import RunHandlerPorts
from kdive.providers.core.resolver import ProviderResolver
from kdive.security.secrets.secret_registry import SecretRegistry
from tests.support.object_store import INERT_OBJECT_STORE


def _ports() -> RunHandlerPorts:
    return RunHandlerPorts(
        resolver=cast(ProviderResolver, object()),
        incarnation_credential=SecretStr("worker-test-incarnation-credential"),
        secret_registry=SecretRegistry(),
        artifact_store=INERT_OBJECT_STORE,
    )


def test_exposes_the_handler_dependencies() -> None:
    fields = {f.name for f in dataclasses.fields(RunHandlerPorts)}
    assert fields == {
        "resolver",
        "incarnation_credential",
        "secret_registry",
        "artifact_store",
    }


def test_is_frozen_and_slotted() -> None:
    ports = _ports()
    assert RunHandlerPorts.__dataclass_params__.frozen is True
    assert not hasattr(ports, "__dict__")
    with pytest.raises(dataclasses.FrozenInstanceError):
        ports.resolver = object()  # ty: ignore[invalid-assignment]


def test_binds_each_dependency_by_name() -> None:
    resolver = object()
    secrets = SecretRegistry()
    credential = SecretStr("worker-test-incarnation-credential")
    ports = RunHandlerPorts(
        resolver=cast(ProviderResolver, resolver),
        incarnation_credential=credential,
        secret_registry=secrets,
        artifact_store=INERT_OBJECT_STORE,
    )
    assert ports.resolver is resolver
    assert ports.incarnation_credential is credential
    assert ports.secret_registry is secrets
    assert ports.artifact_store is INERT_OBJECT_STORE
