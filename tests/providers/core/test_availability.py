"""The table of what 0.6.0 does not ship, and how a runtime is narrowed by it."""

from __future__ import annotations

from dataclasses import replace
from typing import Any, cast

import pytest

from kdive.domain.capture import CaptureMethod
from kdive.domain.catalog.resources import ResourceKind
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.providers.core.availability import Feature, narrow, switched_off
from kdive.providers.core.resolver import ProviderBinding
from kdive.providers.core.runtime import ProviderRuntime
from kdive.providers.ports.lifecycle import HotplugDeviceKind
from tests.mcp.systems_support import provider_resolver

_EVERYTHING_BUT_TRAFFIC = frozenset(Feature) - {Feature.TRAFFIC_CAPTURE}
# A ppc64le guest still provisions; a remote host does not take a new System at all.
_PPC64LE = frozenset(Feature) - {Feature.PROVISION}


def _full_runtime() -> ProviderRuntime:
    resolver = provider_resolver(
        hotplugger=object(),
        traffic_capturer=object(),
        forced_unplug_devices=frozenset({HotplugDeviceKind.NIC}),
    )
    runtime = resolver.resolve(ResourceKind.LOCAL_LIBVIRT)
    return replace(runtime, fault_injection=cast(Any, object()))


@pytest.mark.parametrize(
    ("kind", "arch", "off"),
    [
        (ResourceKind.LOCAL_LIBVIRT, "x86_64", frozenset({Feature.TRAFFIC_CAPTURE})),
        (ResourceKind.LOCAL_LIBVIRT, None, frozenset({Feature.TRAFFIC_CAPTURE})),
        (ResourceKind.FAULT_INJECT, "x86_64", frozenset({Feature.TRAFFIC_CAPTURE})),
        (ResourceKind.LOCAL_LIBVIRT, "ppc64le", _PPC64LE),
        (ResourceKind.FAULT_INJECT, "ppc64le", _PPC64LE),
        (ResourceKind.REMOTE_LIBVIRT, "x86_64", frozenset(Feature)),
        (ResourceKind.REMOTE_LIBVIRT, None, frozenset(Feature)),
    ],
)
def test_the_table_by_kind_and_guest_architecture(
    kind: ResourceKind, arch: str | None, off: frozenset[Feature]
) -> None:
    assert switched_off(kind, arch) == off


def test_x86_64_local_loses_only_traffic_capture() -> None:
    runtime = _full_runtime()

    narrowed = narrow(runtime, switched_off(ResourceKind.LOCAL_LIBVIRT, "x86_64"))

    assert narrowed.support == replace(runtime.support, supports_traffic_capture=False)
    assert narrowed.fault_injection is runtime.fault_injection


def test_switched_off_support_is_withdrawn_and_every_port_stays() -> None:
    runtime = _full_runtime()

    narrowed = narrow(runtime, _EVERYTHING_BUT_TRAFFIC | {Feature.TRAFFIC_CAPTURE})

    support = narrowed.support
    assert support.capture_methods == runtime.support.capture_methods - {
        CaptureMethod.HOST_DUMP,
        CaptureMethod.FADUMP,
    }
    assert support.debug_transports == {"gdbstub"}
    assert support.introspection == {"offline-vmcore"}
    assert not support.supports_snapshots
    assert not support.supports_traffic_capture
    assert not support.hotplug_devices
    assert not support.forced_unplug_devices
    assert narrowed.fault_injection is None
    for port in ("snapshot", "device_hotplug", "traffic_capturer", "live_introspector"):
        assert getattr(narrowed, port) is getattr(runtime, port) is not None


@pytest.mark.parametrize("feature", list(Feature))
def test_a_binding_refuses_a_switched_off_feature_for_good(feature: Feature) -> None:
    runtime = _full_runtime()
    binding = ProviderBinding(
        kind=ResourceKind.LOCAL_LIBVIRT, runtime=runtime, switched_off=frozenset({feature})
    )

    with pytest.raises(CategorizedError) as refused:
        binding.require_on(feature)

    assert refused.value.category is ErrorCategory.CONFIGURATION_ERROR
    assert refused.value.terminal
    assert refused.value.details["reason"] == "capability_unsupported"
    assert refused.value.details["capability"] == feature.value
    ProviderBinding(kind=ResourceKind.LOCAL_LIBVIRT, runtime=runtime).require_on(feature)
