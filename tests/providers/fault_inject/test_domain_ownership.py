"""The fake changes only a domain that belongs to the System in its name (#3947)."""

from __future__ import annotations

from collections.abc import Callable
from typing import cast
from uuid import UUID

import pytest

from kdive.domain.capture import CaptureMethod
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.domain.operations.jobs import PowerAction
from kdive.profiles.provisioning import ProvisioningProfile
from kdive.providers.core.invocation import ProviderInvocation
from kdive.providers.fault_inject.inventory import FaultInjectInventory
from kdive.providers.fault_inject.lifecycle.connect import FaultInjectConnect
from kdive.providers.fault_inject.lifecycle.control import FaultInjectControl
from kdive.providers.fault_inject.lifecycle.hotplug import FaultInjectHotplug
from kdive.providers.fault_inject.lifecycle.install import FaultInjectInstall
from kdive.providers.fault_inject.lifecycle.provisioning import (
    FaultInjectProvisioning,
    domain_name,
)
from kdive.providers.fault_inject.retrieve import FaultInjectRetrieve
from kdive.providers.fault_inject.work import FaultInjectWork
from kdive.providers.ports.handles import SystemHandle
from kdive.providers.ports.lifecycle import (
    DeviceSpec,
    HotplugDeviceKind,
    InstallRequest,
    UnchangedGuestError,
)
from kdive.store.assembly import UNCONFIGURED_OBJECT_STORE

_SYSTEM = UUID("11111111-1111-1111-1111-111111111111")
_OTHER = UUID("22222222-2222-2222-2222-222222222222")
_NAME = domain_name(_SYSTEM)
_DISK = DeviceSpec(HotplugDeviceKind.DISK, "dev-disk", network=None, size_gb=4)

_Call = Callable[[FaultInjectInventory], object]


def _teardown(inventory: FaultInjectInventory) -> object:
    return FaultInjectProvisioning(inventory).teardown(_NAME)


def _provision(inventory: FaultInjectInventory) -> object:
    return FaultInjectProvisioning(inventory).provision(_SYSTEM, cast(ProvisioningProfile, None))


def _release_devices(inventory: FaultInjectInventory) -> object:
    return FaultInjectHotplug(inventory, None).release_all(_NAME)


def _installer(inventory: FaultInjectInventory) -> FaultInjectInstall:
    return FaultInjectInstall(
        FaultInjectWork(inventory), invocation=ProviderInvocation.synchronous()
    )


def _install(inventory: FaultInjectInventory) -> object:
    request = InstallRequest(
        system_id=_SYSTEM,
        run_id=_OTHER,
        kernel_ref="kernel",
        cmdline="",
        method=CaptureMethod.CONSOLE,
    )
    return _installer(inventory).install(request)


def _boot(inventory: FaultInjectInventory) -> object:
    return _installer(inventory).boot(_SYSTEM)


@pytest.mark.parametrize("call", [_teardown, _provision, _release_devices, _install, _boot])
def test_a_domain_of_another_system_is_refused_and_left_as_it_is(call: _Call) -> None:
    inventory = FaultInjectInventory()
    inventory.record(_OTHER, _NAME)
    before = inventory.guest(_NAME)

    with pytest.raises(CategorizedError) as caught:
        call(inventory)

    assert caught.value.category is ErrorCategory.CONFLICT
    assert caught.value.details["reason"] == "domain_ownership_unproved"
    assert (inventory.system_id_of(_NAME), inventory.guest(_NAME)) == (_OTHER, before)


def test_an_install_on_a_moved_root_disk_is_refused_before_any_change() -> None:
    inventory = FaultInjectInventory()
    inventory.record(_SYSTEM, _NAME)
    inventory.move_root_disk(_NAME)
    before = inventory.guest(_NAME)

    with pytest.raises(UnchangedGuestError) as caught:
        _install(inventory)

    assert (caught.value.category, caught.value.terminal) == (ErrorCategory.CONFLICT, True)
    assert caught.value.details["reason"] == "root_disk_moved"
    assert inventory.guest(_NAME) == before
    _boot(inventory)  # a boot is still allowed


def test_provision_refuses_the_guest_an_earlier_one_left() -> None:
    inventory = FaultInjectInventory()
    inventory.record(_SYSTEM, _NAME)
    before = inventory.guest(_NAME)

    with pytest.raises(CategorizedError) as caught:
        _provision(inventory)

    assert caught.value.details["reason"] == "provision_leftovers"
    assert inventory.guest(_NAME) == before


def test_refused_device_release_keeps_the_devices() -> None:
    inventory = FaultInjectInventory()
    inventory.record(_SYSTEM, _NAME)
    port = FaultInjectHotplug(inventory, None)
    port.plug(_NAME, _DISK)
    inventory._domains[_NAME] = _OTHER

    with pytest.raises(CategorizedError):
        port.release_all(_NAME)

    inventory._domains[_NAME] = _SYSTEM
    assert port.is_attached(_NAME, _DISK.device_id, None, kind=HotplugDeviceKind.DISK)


@pytest.mark.parametrize("call", [_teardown, _release_devices])
def test_an_absent_domain_is_not_refused(call: _Call) -> None:
    call(FaultInjectInventory())


def _control(inventory: FaultInjectInventory) -> FaultInjectControl:
    return FaultInjectControl(
        inventory, FaultInjectWork(inventory), invocation=ProviderInvocation.synchronous()
    )


def _power(action: PowerAction) -> _Call:
    return lambda inventory: _control(inventory).power(_NAME, action)


def _host_dump(inventory: FaultInjectInventory) -> object:
    retrieve = FaultInjectRetrieve(
        inventory,
        FaultInjectWork(inventory),
        invocation=ProviderInvocation.synchronous(),
        store_factory=lambda: UNCONFIGURED_OBJECT_STORE,
    )
    return retrieve.capture(_SYSTEM, _OTHER, CaptureMethod.HOST_DUMP, execution_id=_OTHER)


_CHANGES_AND_ENDPOINTS: dict[str, _Call] = {
    "host_dump": _host_dump,
    **{f"power_{action.value}": _power(action) for action in PowerAction},
    "force_crash": lambda inventory: _control(inventory).force_crash(_NAME),
    "sysrq": lambda inventory: _control(inventory).diagnostic_sysrq(_NAME, "m"),
    "gdbstub": lambda i: FaultInjectConnect(i).open_transport(SystemHandle(_NAME), "gdbstub"),
    "ssh": lambda i: FaultInjectConnect(i).open_transport(SystemHandle(_NAME), "drgn-live"),
    "ssh_endpoint": lambda i: FaultInjectConnect(i).recorded_ssh_endpoint(SystemHandle(_NAME)),
    "crash_mark": lambda inventory: inventory.mark(_NAME),
    "crash_read": lambda inventory: inventory.crashed_since(_NAME, "1:0"),
    "plug": lambda i: FaultInjectHotplug(i, None).plug(_NAME, _DISK),
    "unplug": lambda i: FaultInjectHotplug(i, None).unplug(
        _NAME, _DISK.device_id, None, kind=HotplugDeviceKind.DISK
    ),
    "force_unplug": lambda i: FaultInjectHotplug(i, None).force_unplug(
        _NAME, _DISK.device_id, None, kind=HotplugDeviceKind.DISK
    ),
    "is_attached": lambda i: FaultInjectHotplug(i, None).is_attached(
        _NAME, _DISK.device_id, None, kind=HotplugDeviceKind.DISK
    ),
}


@pytest.mark.parametrize("call", _CHANGES_AND_ENDPOINTS.values(), ids=_CHANGES_AND_ENDPOINTS)
def test_a_guest_of_another_system_is_not_changed_or_attached_to(call: _Call) -> None:
    inventory = FaultInjectInventory()
    inventory.record(_OTHER, _NAME)
    before = inventory.guest(_NAME)

    with pytest.raises(CategorizedError) as caught:
        call(inventory)

    assert caught.value.details["reason"] == "domain_ownership_unproved"
    assert inventory.guest(_NAME) == before
