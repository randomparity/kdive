"""What 0.6.0 does not ship, keyed by provider kind and guest architecture.

The code of a switched-off feature stays, so its ports remain wired for clean-up. The provider
resolver narrows what a runtime advertises, and a path that does not read that support asks
``ProviderBinding.require_on``.
"""

from __future__ import annotations

from dataclasses import replace
from enum import StrEnum

from kdive.domain.capture import CaptureMethod
from kdive.domain.catalog.resources import ResourceKind
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.providers.core.runtime import ProviderRuntime


class Feature(StrEnum):
    SNAPSHOTS = "snapshots"
    DEVICE_HOTPLUG = "device_hotplug"
    HOST_DUMP = "host_dump"
    FADUMP = "fadump"
    LIVE_DRGN = "live_drgn"
    GUEST_FAULT_INJECTION = "guest_fault_injection"
    TRAFFIC_CAPTURE = "traffic_capture"
    EXTERNAL_BOOT = "external_boot"
    PROVISION = "provision"


CAPTURE_METHOD_FEATURES = {
    CaptureMethod.HOST_DUMP: Feature.HOST_DUMP,
    CaptureMethod.FADUMP: Feature.FADUMP,
}

_NOT_ON_PPC64LE = frozenset(Feature) - {Feature.TRAFFIC_CAPTURE, Feature.PROVISION}

# ``None`` matches every provider kind or every guest architecture. A feature comes back by
# leaving this table (milestone "ppc64le feature parity").
_SWITCHED_OFF: dict[tuple[ResourceKind | None, str | None], frozenset[Feature]] = {
    (None, None): frozenset({Feature.TRAFFIC_CAPTURE}),
    (None, "ppc64le"): _NOT_ON_PPC64LE,
    # A remote host is off as a whole: no new System is provisioned on one.
    (ResourceKind.REMOTE_LIBVIRT, None): _NOT_ON_PPC64LE | {Feature.PROVISION},
}


def switched_off(kind: ResourceKind, arch: str | None) -> frozenset[Feature]:
    """Return the features that are off for a guest of ``arch`` on a ``kind`` provider."""
    return frozenset().union(
        *(
            features
            for (row_kind, row_arch), features in _SWITCHED_OFF.items()
            if row_kind in (None, kind) and row_arch in (None, arch)
        )
    )


def require_on(kind: ResourceKind, off: frozenset[Feature], feature: Feature) -> None:
    """Refuse ``feature`` if it is in ``off``, before any effect.

    Raises:
        CategorizedError: ``CONFIGURATION_ERROR``, terminal for a job.
    """
    if feature in off:
        raise CategorizedError(
            f"{feature.value} is switched off for this System",
            category=ErrorCategory.CONFIGURATION_ERROR,
            details={
                "reason": "capability_unsupported",
                "capability": feature.value,
                "provider": kind.value,
            },
            terminal=True,
        )


def narrow(runtime: ProviderRuntime, off: frozenset[Feature]) -> ProviderRuntime:
    """Return ``runtime`` without the advertised support for ``off``; its ports stay."""
    support = runtime.support
    live = Feature.LIVE_DRGN in off
    devices = Feature.DEVICE_HOTPLUG in off
    narrowed = replace(
        support,
        capture_methods=support.capture_methods
        - {method for method, feature in CAPTURE_METHOD_FEATURES.items() if feature in off},
        debug_transports=support.debug_transports - ({"drgn-live"} if live else set()),
        introspection=support.introspection - ({"live", "live-script"} if live else set()),
        supports_snapshots=support.supports_snapshots and Feature.SNAPSHOTS not in off,
        supports_traffic_capture=support.supports_traffic_capture
        and Feature.TRAFFIC_CAPTURE not in off,
        hotplug_devices=frozenset() if devices else support.hotplug_devices,
        forced_unplug_devices=frozenset() if devices else support.forced_unplug_devices,
    )
    inspector = None if Feature.GUEST_FAULT_INJECTION in off else runtime.fault_injection
    if narrowed == support and inspector is runtime.fault_injection:
        return runtime
    return replace(runtime, support=narrowed, fault_injection=inspector)
