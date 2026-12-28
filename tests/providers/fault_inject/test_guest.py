"""What install and boot do to a fake guest, and how a test scripts a boot (#3942)."""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from typing import Any, cast
from uuid import uuid4

import pytest

from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.domain.operations.jobs import PowerAction
from kdive.profiles.provisioning import ProvisioningProfile
from kdive.providers.core.invocation import ProviderInvocation
from kdive.providers.core.runtime import ProviderRuntime
from kdive.providers.fault_inject.composition import build_runtime
from kdive.providers.fault_inject.guest import PANIC, BootScript, FakeGuest
from kdive.providers.fault_inject.inventory import FaultInjectInventory
from kdive.providers.fault_inject.lifecycle.provisioning import domain_name
from kdive.providers.fault_inject.work import FaultInjectWork
from kdive.providers.ports.guest_crash import CrashAnswer
from kdive.providers.ports.lifecycle import DeviceSpec, HotplugDeviceKind, InstallRequest
from kdive.providers.ports.running_kernel import RunningKernel
from kdive.providers.ports.work_status import (
    ChangeTarget,
    RecordedChange,
    WorkAnswer,
    WorkFound,
    WorkState,
)

_SYSTEM = uuid4()
_NAME = domain_name(_SYSTEM)
_FIRST = InstallRequest(_SYSTEM, uuid4(), "first", "quiet")
_SECOND = replace(_FIRST, run_id=uuid4(), kernel_ref="second")
_OTHER = replace(_FIRST, run_id=uuid4(), kernel_ref="other")


class _Fake:
    """One provisioned guest, and calls to it under one claim."""

    def __init__(self) -> None:
        self.inventory = FaultInjectInventory()
        self.claim = ProviderInvocation(uuid4(), attempt=1, claim_number=2, origin="queued")
        self.accepted = {}
        self.runtime = self.bind(delayed=False)
        self.runtime.provisioner.provision(_SYSTEM, cast(ProvisioningProfile, object()))

    def bind(self, *, delayed: bool) -> ProviderRuntime:
        self.work = FaultInjectWork(self.inventory, accepted=self.accepted, delayed=delayed)
        return build_runtime(inventory=self.inventory, work=self.work, invocation=self.claim)

    def install(self, kernel: InstallRequest = _FIRST) -> None:
        self.runtime.installer.install(kernel)

    def boot(self) -> None:
        self.runtime.booter.boot(_SYSTEM)

    def boot_with(self, script: BootScript) -> None:
        self.inventory.script_boot(_NAME, script)
        self.inventory.restart(_NAME)

    def power(self, action: PowerAction) -> None:
        self.runtime.controller.power(_NAME, action)

    def found(self, operation: str) -> WorkAnswer:
        change = RecordedChange(self.claim.identity, self.claim.claim_number, operation)
        return self.runtime.check_work(change, ChangeTarget(_SYSTEM, _NAME))

    def cut_short(self, operation: str, steps: int, call: Callable[[ProviderRuntime], None]) -> str:
        """Make a call that ends after ``steps`` steps; return the category that its caller got."""
        late = self.bind(delayed=True)
        change = RecordedChange(self.claim.identity, self.claim.claim_number, operation)
        before = len(self.accepted)
        with ThreadPoolExecutor(1) as pool:
            running = pool.submit(call, late)
            while len(self.accepted) == before:
                assert not running.done()
            assert self.found(operation) == WorkAnswer(WorkState.RUNNING)
            self.work.finish(change, steps=steps)
            error = running.exception(timeout=10)
        assert isinstance(error, CategorizedError)
        return error.category


@pytest.fixture
def fake() -> _Fake:
    return _Fake()


def test_a_kernel_is_staged_and_installed_by_install_and_runs_after_boot(fake: _Fake) -> None:
    new = fake.inventory.guest(_NAME)
    assert (new.staged, new.installed, new.running) == (None, None, None)

    fake.install()
    installed = fake.inventory.guest(_NAME)
    assert (installed.staged, installed.installed, installed.running) == (_FIRST, _FIRST, None)
    assert installed.generation == new.generation

    fake.boot()
    assert fake.inventory.guest(_NAME).running == _FIRST
    for operation in ("install", "boot"):
        assert fake.found(operation) == WorkAnswer(WorkState.FINISHED, WorkFound.COMPLETED)


def test_the_running_kernel_stays_until_the_next_boot(fake: _Fake) -> None:
    fake.install()
    fake.boot()
    fake.install(_SECOND)
    assert fake.inventory.guest(_NAME).running == _FIRST
    fake.boot()
    assert fake.inventory.guest(_NAME).running == _SECOND


def test_each_boot_and_each_new_guest_raise_the_generation(fake: _Fake) -> None:
    seen = [fake.inventory.guest(_NAME).generation]
    fake.install()
    for _ in range(2):
        fake.boot()
        seen.append(fake.inventory.guest(_NAME).generation)
    fake.runtime.provisioner.teardown(_NAME)
    gone = fake.inventory.guest(_NAME)
    assert (gone.installed, gone.running) == (None, None)
    fake.runtime.provisioner.provision(_SYSTEM, cast(ProvisioningProfile, object()))
    seen.append(fake.inventory.guest(_NAME).generation)
    assert seen == [1, 2, 3, 4], "a generation was skipped or used again"


@pytest.mark.parametrize("steps", [0, 1])
def test_an_install_can_end_between_staging_and_installing(fake: _Fake, steps: int) -> None:
    fake.install()
    category = fake.cut_short("install", steps, lambda runtime: runtime.installer.install(_SECOND))

    assert category == ErrorCategory.INFRASTRUCTURE_FAILURE
    guest = fake.inventory.guest(_NAME)
    assert (guest.staged, guest.installed) == (_SECOND if steps else _FIRST, _FIRST)


@pytest.mark.parametrize("steps", [0, 1])
def test_a_boot_can_end_before_readiness_is_known(fake: _Fake, steps: int) -> None:
    fake.install()
    before = fake.inventory.guest(_NAME)
    category = fake.cut_short("boot", steps, lambda runtime: runtime.booter.boot(_SYSTEM))

    assert category == ErrorCategory.INFRASTRUCTURE_FAILURE
    guest = fake.inventory.guest(_NAME)
    assert guest.generation == before.generation + steps
    assert guest.running == (_FIRST if steps else None)
    left = WorkFound.PARTIAL if steps else WorkFound.NOTHING
    assert fake.found("boot") == WorkAnswer(WorkState.FINISHED, left)


def test_work_that_ends_after_the_teardown_changes_nothing(fake: _Fake) -> None:
    def boot_after_teardown(runtime: ProviderRuntime) -> None:
        fake.inventory.forget(_NAME)
        runtime.booter.boot(_SYSTEM)

    assert fake.cut_short("boot", 2, boot_after_teardown) == ErrorCategory.INFRASTRUCTURE_FAILURE
    assert fake.inventory.guest(_NAME) == FakeGuest(generation=1, power=None, gone=True)
    with pytest.raises(CategorizedError):
        fake.install()
    for operation in ("install", "boot"):
        assert fake.found(operation) == WorkAnswer(WorkState.FINISHED, WorkFound.NOTHING)


def test_a_guest_that_another_process_made_can_be_installed_and_booted(fake: _Fake) -> None:
    fake.inventory = FaultInjectInventory()
    fake.runtime = fake.bind(delayed=False)
    fake.install()
    fake.boot()
    assert fake.inventory.guest(_NAME).running == _FIRST


def test_a_boot_that_never_becomes_ready_started_but_is_not_completed(fake: _Fake) -> None:
    fake.install()
    fake.inventory.script_boot(_NAME, BootScript(ready=False))

    with pytest.raises(CategorizedError) as refused:
        fake.boot()

    assert refused.value.category is ErrorCategory.READINESS_FAILURE
    assert fake.inventory.guest(_NAME).running == _FIRST
    assert fake.found("boot") == WorkAnswer(WorkState.FINISHED, WorkFound.PARTIAL)


@pytest.mark.parametrize(
    ("script", "running"),
    [(BootScript(kernel="previous"), _FIRST), (BootScript(kernel=_OTHER), _OTHER)],
    ids=["previous", "other"],
)
def test_a_guest_can_come_up_with_an_unexpected_kernel(
    fake: _Fake, script: BootScript, running: InstallRequest
) -> None:
    fake.install()
    fake.boot()
    fake.install(_SECOND)
    fake.inventory.script_boot(_NAME, script)
    fake.boot()

    guest = fake.inventory.guest(_NAME)
    assert (guest.installed, guest.running) == (_SECOND, running)
    assert guest.generation == 3


def test_a_restart_outside_a_boot_job_is_a_boot_too(fake: _Fake) -> None:
    fake.install()
    fake.boot()
    fake.install(_SECOND)
    fake.inventory.script_boot(_NAME, BootScript(console=b"again\n"))
    before = fake.inventory.guest(_NAME)
    fake.inventory.restart(_NAME)

    guest = fake.inventory.guest(_NAME)
    assert (guest.generation, guest.running) == (before.generation + 1, _SECOND)
    assert guest.logs == (*before.logs, (guest.generation, b"again\n"))

    fake.runtime.provisioner.teardown(_NAME)
    fake.inventory.restart(_NAME)
    assert fake.inventory.guest(_NAME) == FakeGuest(
        generation=guest.generation, power=None, gone=True
    )


@pytest.mark.parametrize("teardown_first", [True, False])
def test_a_reprovision_makes_a_new_guest_for_the_same_system(
    fake: _Fake, teardown_first: bool
) -> None:
    fake.install()
    fake.boot()
    before = fake.inventory.guest(_NAME)
    if teardown_first:
        fake.runtime.provisioner.teardown(_NAME)
    fake.runtime.provisioner.provision(_SYSTEM, cast(ProvisioningProfile, object()))

    assert fake.inventory.system_id_of(_NAME) == _SYSTEM
    assert fake.inventory.guest(_NAME) == FakeGuest(
        generation=before.generation + 1, power=before.generation + 1
    )


def test_a_script_lasts_until_the_next_script_or_guest(fake: _Fake) -> None:
    fake.inventory.script_boot(_NAME, BootScript(ready=False))
    for _ in range(2):
        with pytest.raises(CategorizedError):
            fake.boot()
    fake.runtime.provisioner.provision(_SYSTEM, cast(ProvisioningProfile, object()))
    fake.boot()


def test_a_fault_drawn_before_an_install_or_boot_leaves_the_guest_alone(fake: _Fake) -> None:
    faults = {"fault_rate": {"install": 1.0, "boot": 1.0}}
    bound = fake.runtime.for_resource("fake", faults, invocation=fake.claim)
    before = fake.inventory.guest(_NAME)

    with pytest.raises(CategorizedError):
        bound.installer.install(_FIRST)
    with pytest.raises(CategorizedError):
        bound.booter.boot(_SYSTEM)

    assert fake.inventory.guest(_NAME) == before
    for operation in ("install", "boot"):
        assert fake.found(operation) == WorkAnswer(WorkState.UNKNOWN)


def test_the_gdbstub_answers_unless_the_current_boot_says_otherwise(fake: _Fake) -> None:
    connector = fake.runtime.connector
    handle = fake.runtime.system_handle(_SYSTEM, None)
    fake.inventory.script_boot(_NAME, BootScript(debugger=False))
    connector.open_transport(handle, "gdbstub")

    fake.boot()
    with pytest.raises(CategorizedError) as refused:
        connector.open_transport(handle, "gdbstub")
    assert refused.value.category is ErrorCategory.DEBUG_ATTACH_FAILURE
    connector.open_transport(handle, "drgn-live")


_DISK = DeviceSpec(HotplugDeviceKind.DISK, "dev-disk", network=None, size_gb=4)
_COMPLETED = WorkAnswer(WorkState.FINISHED, WorkFound.COMPLETED)
_NOTHING = WorkAnswer(WorkState.FINISHED, WorkFound.NOTHING)


def _has_disk(fake: _Fake) -> bool:
    hotplug = fake.runtime.device_hotplug
    assert hotplug is not None
    return hotplug.is_attached(_NAME, _DISK.device_id, None, kind=HotplugDeviceKind.DISK)


def _plug(fake: _Fake) -> None:
    hotplug = fake.runtime.device_hotplug
    assert hotplug is not None
    hotplug.plug(_NAME, _DISK)
    assert _has_disk(fake)


@pytest.mark.parametrize(
    ("action", "boots", "on", "keeps_devices"),
    [
        (PowerAction.ON, 0, True, True),
        (PowerAction.OFF, 0, False, False),
        (PowerAction.CYCLE, 1, True, False),
        (PowerAction.RESET, 1, True, True),
    ],
)
def test_a_power_action_on_a_guest_that_is_on(
    fake: _Fake, action: PowerAction, boots: int, on: bool, keeps_devices: bool
) -> None:
    fake.install()
    _plug(fake)
    before = fake.inventory.guest(_NAME)

    fake.power(action)

    guest = fake.inventory.guest(_NAME)
    assert fake.found(f"power_{action.value}") == _COMPLETED
    assert guest.generation == before.generation + boots
    assert guest.running == (_FIRST if boots else None)
    assert (guest.power is not None) is on
    assert _has_disk(fake) is keeps_devices


@pytest.mark.parametrize(
    ("action", "answer", "boots"),
    [
        (PowerAction.ON, _COMPLETED, 1),
        (PowerAction.OFF, _COMPLETED, 0),
        (PowerAction.CYCLE, _NOTHING, 0),
        (PowerAction.RESET, _NOTHING, 0),
    ],
)
def test_a_power_action_on_a_guest_that_is_off(
    fake: _Fake, action: PowerAction, answer: WorkAnswer, boots: int
) -> None:
    fake.power(PowerAction.OFF)
    fake.claim = replace(fake.claim, claim_number=3)
    fake.runtime = fake.bind(delayed=False)
    before = fake.inventory.guest(_NAME)

    if answer == _COMPLETED:
        fake.power(action)
    else:
        with pytest.raises(CategorizedError) as refused:
            fake.power(action)
        assert refused.value.category is ErrorCategory.CONTROL_FAILURE

    guest = fake.inventory.guest(_NAME)
    assert fake.found(f"power_{action.value}") == answer
    assert guest.generation == before.generation + boots
    assert (guest.power is not None) is bool(boots)


def _force_crash(runtime: ProviderRuntime) -> None:
    runtime.controller.force_crash(_NAME)


def _sysrq(runtime: ProviderRuntime) -> None:
    runtime.controller.diagnostic_sysrq(_NAME, "w")


_SIGNALS = pytest.mark.parametrize(
    ("operation", "call", "change"),
    [
        ("force_crash", _force_crash, FakeGuest.crashed),
        ("diagnostic_sysrq", _sysrq, lambda guest: guest.wrote(b"sysrq: Show Blocked State\n")),
    ],
)


@_SIGNALS
def test_a_crash_or_sysrq_reaches_the_current_boot(
    fake: _Fake,
    operation: str,
    call: Callable[[ProviderRuntime], None],
    change: Callable[[FakeGuest], FakeGuest],
) -> None:
    before = fake.inventory.guest(_NAME)
    call(fake.runtime)
    assert fake.found(operation) == _COMPLETED
    assert fake.inventory.guest(_NAME) == change(before) != before


@_SIGNALS
def test_a_guest_that_is_off_takes_no_crash_or_sysrq(
    fake: _Fake,
    operation: str,
    call: Callable[[ProviderRuntime], None],
    change: Callable[[FakeGuest], FakeGuest],
) -> None:
    fake.power(PowerAction.OFF)
    before = fake.inventory.guest(_NAME)
    with pytest.raises(CategorizedError) as refused:
        call(fake.runtime)
    assert refused.value.category is ErrorCategory.CONTROL_FAILURE
    assert fake.found(operation) == _NOTHING
    assert fake.inventory.guest(_NAME) == before


@pytest.mark.parametrize(
    ("operation", "call"),
    [
        *(
            (f"power_{action}", lambda runtime, a=action: runtime.controller.power(_NAME, a))
            for action in PowerAction
            if action is not PowerAction.RESUME
        ),
        ("force_crash", _force_crash),
        ("diagnostic_sysrq", _sysrq),
    ],
)
def test_a_control_call_that_was_cut_off_at_once_changed_nothing(
    fake: _Fake, operation: str, call: Callable[[ProviderRuntime], None]
) -> None:
    before = fake.inventory.guest(_NAME)
    assert fake.cut_short(operation, 0, call) == ErrorCategory.CONTROL_FAILURE
    assert fake.found(operation) == _NOTHING
    assert fake.inventory.guest(_NAME) == before


def test_a_cycle_that_ended_halfway_left_the_guest_off(fake: _Fake) -> None:
    _plug(fake)
    before = fake.inventory.guest(_NAME)
    fake.cut_short(
        "power_cycle", 1, lambda runtime: runtime.controller.power(_NAME, PowerAction.CYCLE)
    )
    assert fake.found("power_cycle") == WorkAnswer(WorkState.FINISHED, WorkFound.PARTIAL)
    assert fake.inventory.guest(_NAME) == replace(before, power=None)
    assert not _has_disk(fake)


def test_late_control_work_does_not_touch_a_guest_that_is_gone(fake: _Fake) -> None:
    late = fake.bind(delayed=True)
    change = RecordedChange(fake.claim.identity, fake.claim.claim_number, "power_reset")
    with ThreadPoolExecutor(1) as pool:
        running = pool.submit(late.controller.power, _NAME, PowerAction.RESET)
        while fake.found("power_reset").state is not WorkState.RUNNING:
            assert not running.done()
        fake.runtime.provisioner.teardown(_NAME)
        gone = fake.inventory.guest(_NAME)
        fake.work.finish(change)
        assert isinstance(running.exception(timeout=10), CategorizedError)
    assert fake.found("power_reset") == _NOTHING
    assert fake.inventory.guest(_NAME) == gone


def test_a_guest_that_is_off_has_no_debugger_and_no_running_kernel(fake: _Fake) -> None:
    fake.install()
    fake.boot()
    fake.power(PowerAction.OFF)
    handle = fake.runtime.system_handle(_SYSTEM, None)
    with pytest.raises(CategorizedError):
        fake.runtime.connector.open_transport(handle, "gdbstub")
    assert fake.inventory.running_kernel(_SYSTEM, _FIRST.run_id) is RunningKernel.UNKNOWN

    fake.power(PowerAction.ON)
    fake.runtime.connector.open_transport(handle, "gdbstub")
    assert fake.inventory.running_kernel(_SYSTEM, _FIRST.run_id) is RunningKernel.EXPECTED


def test_a_boot_takes_the_devices_as_the_local_provider_does(fake: _Fake) -> None:
    _plug(fake)
    fake.boot()
    assert not _has_disk(fake)


def test_a_guest_that_was_torn_down_is_off_and_takes_no_control_call(fake: _Fake) -> None:
    fake.runtime.provisioner.teardown(_NAME)
    gone = fake.inventory.guest(_NAME)
    assert gone.power is None
    with pytest.raises(CategorizedError) as refused:
        fake.power(PowerAction.ON)
    assert refused.value.category is ErrorCategory.CONTROL_FAILURE
    assert fake.found("power_on") == _NOTHING
    assert fake.inventory.guest(_NAME) == gone


def test_a_boot_turns_a_guest_on(fake: _Fake) -> None:
    fake.power(PowerAction.OFF)
    fake.boot()
    guest = fake.inventory.guest(_NAME)
    assert guest.power == guest.generation


def test_a_new_guest_has_power_and_none_of_the_old_devices(fake: _Fake) -> None:
    _plug(fake)
    fake.power(PowerAction.OFF)
    fake.runtime.provisioner.provision(_SYSTEM, cast(ProvisioningProfile, object()))
    assert not _has_disk(fake)
    _plug(fake)


@pytest.mark.parametrize(
    ("crash", "on", "stopped", "boots"),
    [("stops", True, True, 0), ("turns_off", False, True, 0), ("restarts", True, False, 1)],
)
def test_a_crash_is_seen_however_the_guest_ends(
    fake: _Fake, crash: Any, on: bool, stopped: bool, boots: int
) -> None:
    fake.boot_with(BootScript(crash=crash))
    port = fake.runtime.guest_crash
    assert port is not None
    before = fake.inventory.guest(_NAME)
    mark = port.mark(_NAME)
    assert port.crashed_since(_NAME, mark) is CrashAnswer.NOT_SEEN

    _force_crash(fake.runtime)

    guest = fake.inventory.guest(_NAME)
    assert port.crashed_since(_NAME, mark) is CrashAnswer.CRASHED
    assert (guest.power is not None, guest.stopped) == (on, stopped)
    assert guest.generation == before.generation + boots
    assert (before.generation, PANIC) in guest.logs
    if stopped:
        assert guest.crashed() == guest, "a guest that stopped cannot crash again"
        with pytest.raises(CategorizedError) as refused:
            port.mark(_NAME)
        assert refused.value.details["reason"] == "guest_not_running"
    else:
        assert port.crashed_since(_NAME, port.mark(_NAME)) is CrashAnswer.NOT_SEEN


@pytest.mark.parametrize(
    ("script", "answer"),
    [
        (BootScript(crash="ignored"), CrashAnswer.NOT_SEEN),
        (BootScript(crash_visible=False), CrashAnswer.UNKNOWN),
    ],
)
def test_a_crash_that_was_ignored_or_cannot_be_seen(
    fake: _Fake, script: BootScript, answer: CrashAnswer
) -> None:
    fake.boot_with(script)
    port = fake.runtime.guest_crash
    assert port is not None
    mark = port.mark(_NAME)
    _force_crash(fake.runtime)
    assert port.crashed_since(_NAME, mark) is answer


def test_nothing_is_known_about_a_guest_that_is_gone(fake: _Fake) -> None:
    port = fake.runtime.guest_crash
    assert port is not None
    mark = port.mark(_NAME)
    fake.inventory.forget(_NAME)
    assert port.crashed_since(_NAME, mark) is CrashAnswer.UNKNOWN
    with pytest.raises(CategorizedError, match="is gone"):
        port.mark(_NAME)
