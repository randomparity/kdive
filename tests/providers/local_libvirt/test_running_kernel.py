"""Which kernel a local guest was started with (#3948)."""

from __future__ import annotations

from uuid import UUID, uuid4

import libvirt
import pytest

from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.providers.local_libvirt.lifecycle.boot.running_kernel import LocalLibvirtRunningKernel
from kdive.providers.ports.running_kernel import RunningKernel
from kdive.providers.shared.runtime_paths import domain_name_for
from tests.providers.local_libvirt.fakes import FakeDomain, FakeLibvirtConn

_SYSTEM = UUID("11111111-1111-1111-1111-111111111111")
_RUN = UUID("22222222-2222-2222-2222-222222222222")


def _domain(kernel: str | None, *, active: bool = True) -> FakeDomain:
    os_xml = "" if kernel is None else f"<kernel>{kernel}</kernel>"
    return FakeDomain(
        domain_name_for(_SYSTEM),
        system_id=str(_SYSTEM),
        active=active,
        xml_desc=f'<domain type="kvm"><os><type>hvm</type>{os_xml}</os></domain>',
    )


def _port(*domains: FakeDomain) -> LocalLibvirtRunningKernel:
    conn = FakeLibvirtConn(lookup={domain.domain_name: domain for domain in domains})
    return LocalLibvirtRunningKernel(connect=lambda: conn)


@pytest.mark.parametrize(
    ("kernel", "expected"),
    [
        (f"/var/lib/kdive/install/{_SYSTEM}/{_RUN}/kernel", RunningKernel.EXPECTED),
        # KDIVE_INSTALL_STAGING changed since the install.
        (f"/elsewhere/{_SYSTEM}/{_RUN}/kernel", RunningKernel.EXPECTED),
        (f"/var/lib/kdive/install/{_SYSTEM}/{uuid4()}/kernel", RunningKernel.OTHER),
        (f"/var/lib/kdive/install/{uuid4()}/{_RUN}/kernel", RunningKernel.OTHER),
        (f"/var/lib/kdive/install/{_SYSTEM}/{_RUN}/initrd", RunningKernel.OTHER),
        (None, RunningKernel.OTHER),
    ],
)
def test_the_kernel_that_the_guest_was_started_with(
    kernel: str | None, expected: RunningKernel
) -> None:
    assert _port(_domain(kernel)).running_kernel(_SYSTEM, _RUN) is expected


def test_a_guest_that_is_off_runs_no_kernel() -> None:
    port = _port(_domain("/boot/vmlinuz", active=False))

    assert port.running_kernel(_SYSTEM, _RUN) is RunningKernel.UNKNOWN


@pytest.mark.parametrize("domain", [None, "unreadable", "malformed"])
def test_a_guest_that_cannot_be_read_is_an_error(domain: str | None) -> None:
    found = None if domain is None else _domain("/boot/vmlinuz")
    if domain == "unreadable":
        assert found is not None
        found.raise_on["XMLDesc"] = libvirt.VIR_ERR_INTERNAL_ERROR
    elif domain == "malformed":
        assert found is not None
        found.xml_desc = "<domain>"
    port = _port(*(() if found is None else (found,)))

    with pytest.raises(CategorizedError) as raised:
        port.running_kernel(_SYSTEM, _RUN)

    assert raised.value.category is ErrorCategory.INFRASTRUCTURE_FAILURE
