"""Build a :class:`KernelConfig` for a test whose y/m split is not the thing under test.

``KernelConfig.builtin`` deliberately does not default (ADR-0544 §2, #1860): a default of empty
would reinterpret every pre-existing positional fixture as a wholly modular kernel and fail an
``UNLESS_INITRD`` clause for a reason the test never intended. This helper names the common
intent - "a kernel with all of these built in" - so a fixture that does not care about the split
says so, and a fixture that does care still writes both sets out by hand.
"""

from __future__ import annotations

from collections.abc import Iterable
from functools import partial
from typing import Any
from uuid import UUID

from psycopg import AsyncConnection
from psycopg.types.json import Jsonb

from kdive.artifacts.storage import FetchedArtifact
from kdive.domain.catalog.artifacts import Sensitivity
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.kernel_config.fetch import load_effective_config
from kdive.kernel_config.parse import KernelConfig


def all_builtin(symbols: Iterable[str]) -> KernelConfig:
    """A config enabling ``symbols``, every one of them ``=y``."""
    both = frozenset(symbols)
    return KernelConfig(both, both)


class ConfigVersions:
    """An object store that holds versions of one config, oldest first."""

    def __init__(self, versions: dict[str, Iterable[str]]) -> None:
        self._versions = {
            version: "".join(f"CONFIG_{symbol}=y\n" for symbol in sorted(symbols)).encode()
            for version, symbols in versions.items()
        }

    def get_artifact(
        self, key: str, etag: str | None, *, version_id: str | None = None
    ) -> FetchedArtifact:
        data = self._versions.get(version_id or list(self._versions)[-1])
        if data is None:
            raise CategorizedError(f"{key} is gone", category=ErrorCategory.STALE_HANDLE)
        return FetchedArtifact(data, Sensitivity.SENSITIVE, "build")

    @property
    def load(self) -> Any:
        """The real reader on this store, to patch into the gate."""
        return partial(load_effective_config, store_factory=lambda: self)


async def record_config(conn: AsyncConnection, run_id: UUID, version: str | None) -> None:
    """Give a Run an uploaded config; ``None`` is a build from before versions were recorded."""
    await conn.execute(
        "INSERT INTO artifacts (owner_kind, owner_id, object_key, etag, sensitivity, "
        "retention_class) VALUES ('runs', %s, %s, 'etag', 'sensitive', 'build')",
        (run_id, f"local/runs/{run_id}/effective_config"),
    )
    versions = {} if version is None else {"artifact_versions": {"effective_config": version}}
    await conn.execute(
        "INSERT INTO run_steps (run_id, step, state, result) VALUES (%s, 'build', 'succeeded', %s) "
        "ON CONFLICT (run_id, step) DO UPDATE SET result = run_steps.result || EXCLUDED.result",
        (run_id, Jsonb(versions)),
    )
