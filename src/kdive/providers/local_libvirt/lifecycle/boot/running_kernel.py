"""Say which kernel file a local guest was started with (#3948, ADR-0902).

The live definition of a running guest names the kernel that its QEMU process got. An install
stages that file at ``<staging root>/<System>/<Run>/kernel``. Only the end of the path is compared,
so a changed ``KDIVE_INSTALL_STAGING`` does not fail a good boot. The kernel is not read from
inside the guest.
"""

from __future__ import annotations

import xml.etree.ElementTree as ET  # noqa: S405 - error type only; defusedxml does the parsing
from collections.abc import Callable
from contextlib import suppress
from pathlib import PurePosixPath
from typing import Any
from uuid import UUID

import libvirt
from defusedxml.common import DefusedXmlException
from defusedxml.ElementTree import fromstring as _safe_fromstring

import kdive.config as config
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.providers.local_libvirt.settings import LIBVIRT_URI
from kdive.providers.ports.running_kernel import RunningKernel
from kdive.providers.shared.runtime_paths import domain_name_for


class LocalLibvirtRunningKernel:
    """The ``RunningKernelPort`` for guests of the local libvirt."""

    def __init__(self, *, connect: Callable[[], Any]) -> None:
        self._connect = connect

    @classmethod
    def from_env(cls) -> LocalLibvirtRunningKernel:
        return cls(connect=lambda: libvirt.open(config.require(LIBVIRT_URI)))

    def running_kernel(self, system_id: UUID, run_id: UUID) -> RunningKernel:
        """Answer ``RunningKernelPort``; unknown only for a guest that is off."""
        domain_name = domain_name_for(system_id)
        try:
            conn = self._connect()
            try:
                domain = conn.lookupByName(domain_name)
                if not domain.isActive():
                    return RunningKernel.UNKNOWN
                kernel = _safe_fromstring(domain.XMLDesc(0)).findtext("os/kernel")
            finally:
                with suppress(libvirt.libvirtError):
                    conn.close()
        except (libvirt.libvirtError, ET.ParseError, DefusedXmlException) as exc:
            raise CategorizedError(
                "could not read which kernel the guest was started with",
                category=ErrorCategory.INFRASTRUCTURE_FAILURE,
                details={"domain": domain_name},
            ) from exc
        staged = (str(system_id), str(run_id), "kernel")
        if kernel is not None and PurePosixPath(kernel).parts[-3:] == staged:
            return RunningKernel.EXPECTED
        return RunningKernel.OTHER
