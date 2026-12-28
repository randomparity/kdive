"""Fail-open reader for a Run's uploaded ``effective_config`` artifact (ADR-0318).

The config is SENSITIVE and Run-owned. This returns a parsed :class:`KernelConfig` only when a
real config is present; every failure mode but one (no row, store/DB error, degenerate parse)
returns ``None`` so the caller arms as today rather than converting a benign advisory read into an
install/vmcore failure. The exception is a config whose recorded version is gone from the store:
that raises, because another version is not the config of this build (ADR-0902).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Protocol
from uuid import UUID

from psycopg import AsyncConnection

from kdive.artifacts.catalog.read_model import effective_config_ref
from kdive.artifacts.storage import FetchedArtifact
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.kernel_config.parse import KernelConfig, parse_kernel_config
from kdive.store.objectstore import object_store_from_env

_log = logging.getLogger(__name__)

CONFIG_VERSION_GONE = "effective_config_version_gone"


class ConfigStore(Protocol):
    """The narrow object-store capability the reader needs (an ObjectStore satisfies it)."""

    def get_artifact(
        self, key: str, etag: str | None, *, version_id: str | None = None
    ) -> FetchedArtifact: ...


async def load_effective_config(
    conn: AsyncConnection,
    run_id: UUID,
    *,
    store_factory: Callable[[], ConfigStore] = object_store_from_env,
) -> KernelConfig | None:
    """Return the Run's uploaded kernel config, or ``None`` when it cannot be read/trusted.

    ``None`` (arm-as-today) covers: no uploaded config, ordinary store/DB/read/parse faults, and a
    degenerate (zero-enabled-symbol) upload. Task cancellation and other control-flow exceptions
    propagate; ordinary advisory faults never turn a config read into an action failure.

    Raises:
        CategorizedError: the version that this build was finalized with is gone from the store
            (:attr:`ErrorCategory.CONFIGURATION_ERROR`, reason :data:`CONFIG_VERSION_GONE`).
    """
    ref = None
    try:
        ref = await effective_config_ref(conn, run_id)
        if ref is None:
            return None
        key, version_id = ref.key, ref.version_id
        # Build the store and fetch on a worker thread — object_store_from_env constructs a
        # boto3 client (blocking) and get_artifact does blocking I/O; keep both off the loop.
        fetched = await asyncio.to_thread(
            lambda: store_factory().get_artifact(key, None, version_id=version_id)
        )
        config = parse_kernel_config(fetched.data)
        is_degenerate = config.is_degenerate
    except Exception as exc:  # noqa: BLE001 - this advisory must fail open for ordinary read faults
        if (
            ref is not None
            and ref.version_id is not None
            and isinstance(exc, CategorizedError)
            and exc.category is ErrorCategory.STALE_HANDLE
        ):
            raise CategorizedError(
                "the kernel config that was checked with this build is no longer in the object "
                "store; create a new Run and upload the build with its effective_config again",
                category=ErrorCategory.CONFIGURATION_ERROR,
                details={"reason": CONFIG_VERSION_GONE},
            ) from exc
        _log.warning(
            "effective_config read failed for run %s; arming as today", run_id, exc_info=True
        )
        return None
    if is_degenerate:
        _log.warning("effective_config for run %s is degenerate; arming as today", run_id)
        return None
    return config
