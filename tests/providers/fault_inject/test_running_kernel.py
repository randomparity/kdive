"""Which kernel the fake provider says a guest runs (#3942)."""

from __future__ import annotations

from uuid import uuid4

import pytest

from kdive.domain.capture import CaptureMethod
from kdive.providers.core.invocation import ProviderInvocation
from kdive.providers.fault_inject.composition import build_runtime
from kdive.providers.fault_inject.guest import BootScript
from kdive.providers.fault_inject.inventory import FaultInjectInventory
from kdive.providers.fault_inject.lifecycle.provisioning import domain_name
from kdive.providers.ports.lifecycle import InstallRequest
from kdive.providers.ports.running_kernel import RunningKernel


@pytest.mark.parametrize(
    ("script", "expected"),
    [
        (BootScript(), RunningKernel.EXPECTED),
        (BootScript(kernel="previous"), RunningKernel.OTHER),
    ],
)
def test_the_kernel_of_the_last_boot(script: BootScript, expected: RunningKernel) -> None:
    system, run = uuid4(), uuid4()
    inventory = FaultInjectInventory()
    inventory.record(system, domain_name(system))
    runtime = build_runtime(inventory=inventory, invocation=ProviderInvocation.synchronous())
    port = runtime.running_kernel
    assert port is not None
    assert port.running_kernel(system, run) is RunningKernel.UNKNOWN, "nothing was installed yet"

    runtime.installer.install(
        InstallRequest(
            system_id=system,
            run_id=run,
            kernel_ref="kernel",
            cmdline="",
            method=CaptureMethod.CONSOLE,
        )
    )
    inventory.script_boot(domain_name(system), script)
    runtime.booter.boot(system)

    assert port.running_kernel(system, run) is expected
    assert port.running_kernel(system, uuid4()) is RunningKernel.OTHER
    assert port.running_kernel(uuid4(), run) is RunningKernel.UNKNOWN
