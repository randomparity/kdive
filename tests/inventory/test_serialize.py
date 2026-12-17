"""Serializer for ``ops.export_systems_toml`` (#640, ADR-0199).

Three layers, each tested at its own boundary:

* TOML emitter primitives — injection-safe, deterministic escaping (no DB).
* ``serialize_inventory`` — pure ``InventorySnapshot`` → deterministic ``systems.toml`` text.
* ``read_inventory_snapshot`` — live config-owned rows and declared local-libvirt rows →
  snapshot, honoring the override ledger for the config-owned rows.
"""

from __future__ import annotations

import asyncio
import tomllib
from dataclasses import replace
from decimal import Decimal

import psycopg
import pytest
from psycopg.types.json import Jsonb

from kdive.domain.catalog.discovery import ResourceRecord
from kdive.domain.catalog.images import Capability
from kdive.domain.catalog.resources import ResourceKind, ResourceStatus
from kdive.inventory import serialize
from kdive.inventory.model import InventoryDoc, StagedPathSource
from kdive.inventory.overrides import InventorySourceKind
from kdive.inventory.reconcile.resources import discovered_host_name, reconcile_resources
from kdive.inventory.serialize import _cap_int, _opt_cap_int
from kdive.providers.core.resource_registration import register_discovered_resource

# ---- TOML emitter primitives ----------------------------------------------------------


def _parse_value(emitted: str) -> object:
    """Parse a single ``k = <emitted>`` line and return the value of ``k``."""
    return tomllib.loads(f"k = {emitted}")["k"]


def test_toml_str_plain_round_trips() -> None:
    assert _parse_value(serialize._toml_str("hello")) == "hello"


def test_toml_str_escapes_quote_backslash_newline_tab() -> None:
    for value in ('a"b', "a\\b", "a\nb", "a\tb", "a\rb", "x\x00y"):
        assert _parse_value(serialize._toml_str(value)) == value


def test_toml_str_cannot_inject_a_key() -> None:
    # A value that, unescaped, would close the string and add a sibling key.
    hostile = 'evil"\ncoeff = "9'
    parsed = tomllib.loads(f"name = {serialize._toml_str(hostile)}")
    assert parsed == {"name": hostile}  # exactly one key; no injected coeff
    assert "coeff" not in parsed


def test_toml_array_escapes_elements_and_round_trips() -> None:
    items = ["a", 'b"c', "d\ne"]
    assert _parse_value(serialize._toml_array(items)) == items


def test_toml_array_empty() -> None:
    assert serialize._toml_array([]) == "[]"
    assert _parse_value(serialize._toml_array([])) == []


def test_toml_int() -> None:
    assert serialize._toml_int(5) == "5"
    assert _parse_value(serialize._toml_int(5)) == 5


# ---- serialize_inventory (pure) -------------------------------------------------------


_BASE_IMAGE = serialize.ImageRow(
    provider="remote-libvirt",
    name="ubuntu",
    arch="x86_64",
    format="qcow2",
    root_device="/dev/vda",
    visibility="public",
    capabilities=[],
    object_key=None,
    digest=None,
    volume=None,
    path=None,
    state="defined",
)


def _s3_image(
    *, name: str = "ubuntu", object_key: str = "object-key", digest: str | None = None
) -> serialize.ImageRow:
    return replace(_BASE_IMAGE, name=name, object_key=object_key, digest=digest, state="registered")


def _staged_image(*, name: str = "ubuntu", volume: str = "vol-x") -> serialize.ImageRow:
    return replace(_BASE_IMAGE, name=name, volume=volume, state="registered")


def _staged_path_image(
    *,
    name: str = "local-rootfs",
    path: str = "/var/lib/kdive/rootfs/local-rootfs.qcow2",
) -> serialize.ImageRow:
    return replace(
        _BASE_IMAGE,
        provider="local-libvirt",
        name=name,
        path=path,
        state="registered",
    )


def _remote(name: str = "host-a") -> serialize.ResourceRow:
    return serialize.ResourceRow(
        name=name,
        cost_class="remote",
        pool="remote",
        host_uri="qemu+tls://host/system",
        vcpus=8,
        memory_mb=16384,
        concurrent_allocation_cap=2,
        seed=None,
    )


def _snapshot(**overrides: object) -> serialize.InventorySnapshot:
    base: dict[str, object] = {
        "images": (),
        "remote_libvirt": (),
        "local_libvirt": (),
        "fault_inject": (),
        "cost_classes": (),
        "byo_host": (),
    }
    base.update(overrides)
    return serialize.InventorySnapshot(**base)  # type: ignore[arg-type]


def test_serialize_is_byte_deterministic() -> None:
    snap = _snapshot(
        remote_libvirt=(_remote("host-b"), _remote("host-a")),
        cost_classes=(("zeta", Decimal("3.0")), ("alpha", Decimal("0.5"))),
    )
    assert serialize.serialize_inventory(snap) == serialize.serialize_inventory(snap)


def test_serialize_emits_schema_version_and_header() -> None:
    text = serialize.serialize_inventory(_snapshot())
    assert "schema_version = 2" in text
    assert text.lstrip().startswith("#")  # a header comment leads
    parsed = tomllib.loads(text)
    assert parsed["schema_version"] == 2


def test_serialize_sorts_each_section() -> None:
    snap = _snapshot(remote_libvirt=(_remote("host-b"), _remote("host-a")))
    text = serialize.serialize_inventory(snap)
    assert text.index('name = "host-a"') < text.index('name = "host-b"')


def test_serialize_remote_skeleton_has_placeholders_and_live_values() -> None:
    snap = _snapshot(remote_libvirt=(_remote("host-a"),))
    text = serialize.serialize_inventory(snap)
    # file-only fields are placeholders
    for field in ("gdb_addr", "gdbstub_range", "client_cert_ref", "client_key_ref", "ca_cert_ref"):
        assert f"{field} = " in text
        assert "REPLACE_ME" in text
    assert "base_image = " in text
    assert "shapes = []" in text
    # live values are emitted, not placeholders
    assert 'uri = "qemu+tls://host/system"' in text
    assert "vcpus = 8" in text
    assert "memory_mb = 16384" in text
    assert "concurrent_allocation_cap = 2" in text
    assert 'cost_class = "remote"' in text


def test_serialize_omits_null_image_digest() -> None:
    snap = _snapshot(images=(_s3_image(object_key="k", digest=None),))
    text = serialize.serialize_inventory(snap)
    assert "digest" not in text
    assert 'object_key = "k"' in text


def test_serialize_emits_one_root_device_key_per_image_block() -> None:
    snap = _snapshot(
        images=(
            _staged_image(name="base-a", volume="vol-a"),
            _s3_image(name="base-b", object_key="obj-b"),
        )
    )
    text = serialize.serialize_inventory(snap)

    image_blocks = [block for block in text.split("[[image]]") if "root_device =" in block]

    assert len(image_blocks) == 2
    assert all(block.count("\nroot_device = ") == 1 for block in image_blocks)


def test_serialize_image_staged_source() -> None:
    snap = _snapshot(images=(_staged_image(volume="vol-x"),))
    text = serialize.serialize_inventory(snap)
    assert 'kind = "staged"' in text
    assert 'volume = "vol-x"' in text


def test_serialize_image_staged_path_source() -> None:
    snap = _snapshot(
        images=(
            _staged_path_image(
                name="local-rootfs",
                path="/var/lib/kdive/rootfs/local-rootfs.qcow2",
            ),
        )
    )
    text = serialize.serialize_inventory(snap)
    assert 'kind = "staged-path"' in text
    assert 'path = "/var/lib/kdive/rootfs/local-rootfs.qcow2"' in text
    # Round-trips: the emitted inventory re-parses with the staged-path source.
    parsed = InventoryDoc.parse(tomllib.loads(text))
    source = parsed.image[0].source
    assert isinstance(source, StagedPathSource)
    assert source.path == "/var/lib/kdive/rootfs/local-rootfs.qcow2"


def test_completed_remote_skeleton_parses_after_filling_placeholders() -> None:
    snap = _snapshot(
        images=(_staged_image(name="base", volume="vol-x"),),
        remote_libvirt=(_remote("host-a"),),
        cost_classes=(("remote", Decimal("1.0")),),
    )
    text = serialize.serialize_inventory(snap)
    # operator completes the placeholders (base_image -> an exported image name)
    completed = _complete_remote_skeleton(text, base_image="base")
    doc = InventoryDoc.parse(tomllib.loads(completed))
    assert doc.remote_libvirt[0].name == "host-a"
    assert doc.remote_libvirt[0].base_image == "base"
    assert doc.remote_libvirt[0].vcpus == 8


def test_unedited_remote_skeleton_does_not_parse() -> None:
    snap = _snapshot(
        images=(_staged_image(name="base", volume="vol-x"),),
        remote_libvirt=(_remote("host-a"),),
    )
    text = serialize.serialize_inventory(snap)
    # base_image = "REPLACE_ME_base_image" names no declared [[image]] -> InventoryError
    import pytest

    from kdive.inventory.errors import InventoryError

    with pytest.raises(InventoryError):
        InventoryDoc.parse(tomllib.loads(text))


# ---- read_inventory_snapshot (DB) -----------------------------------------------------


def test_read_snapshot_reads_config_rows_and_excludes_non_config(migrated_url: str) -> None:
    async def _run() -> None:
        async with await psycopg.AsyncConnection.connect(migrated_url, autocommit=True) as conn:
            await _seed_config_image(conn, name="base", volume="vol-x")
            await _seed_remote(conn, name="host-a", vcpus=8, memory_mb=16384, cap=2)
            await _seed_discovery_resource(conn)  # excluded: no config overlay names it
            snap = await serialize.read_inventory_snapshot(conn)
        assert snap.local_libvirt == ()
        image_names = {i.name for i in snap.images}
        assert image_names == {"base"}
        remote_names = {r.name for r in snap.remote_libvirt}
        assert remote_names == {"host-a"}
        host = next(r for r in snap.remote_libvirt if r.name == "host-a")
        assert host.vcpus == 8
        assert host.memory_mb == 16384
        assert host.concurrent_allocation_cap == 2
        # cost classes: the seeded local/remote (=1.0) are present
        by_name = dict(snap.cost_classes)
        assert by_name["remote"] == Decimal("1.0")

    asyncio.run(_run())


def test_read_snapshot_omits_removed_and_keeps_detached(migrated_url: str) -> None:
    async def _run() -> None:
        async with await psycopg.AsyncConnection.connect(migrated_url, autocommit=True) as conn:
            await _seed_remote(conn, name="gone", vcpus=4, memory_mb=4096, cap=1)
            await _seed_remote(conn, name="modified", vcpus=4, memory_mb=4096, cap=9)
            await _set_override(
                conn, InventorySourceKind.RESOURCE, "remote-libvirt", "gone", "removed"
            )
            await _set_override(
                conn, InventorySourceKind.RESOURCE, "remote-libvirt", "modified", "detached"
            )
            snap = await serialize.read_inventory_snapshot(conn)
        remote_names = {r.name for r in snap.remote_libvirt}
        assert remote_names == {"modified"}  # removed omitted; detached kept
        modified = next(r for r in snap.remote_libvirt if r.name == "modified")
        assert modified.concurrent_allocation_cap == 9  # the live (runtime-modified) value

    asyncio.run(_run())


def test_read_then_serialize_round_trips_through_the_model(migrated_url: str) -> None:
    async def _run() -> None:
        async with await psycopg.AsyncConnection.connect(migrated_url, autocommit=True) as conn:
            await _seed_config_image(conn, name="base", volume="vol-x")
            await _seed_remote(conn, name="host-a", vcpus=8, memory_mb=16384, cap=2)
            snap = await serialize.read_inventory_snapshot(conn)
        text = serialize.serialize_inventory(snap)
        completed = _complete_remote_skeleton(text, base_image="base")
        doc = InventoryDoc.parse(tomllib.loads(completed))
        assert doc.remote_libvirt[0].name == "host-a"
        assert doc.remote_libvirt[0].vcpus == 8
        assert doc.remote_libvirt[0].base_image == "base"
        assert doc.image[0].name == "base"

    asyncio.run(_run())


_FILE_ONLY_LOCAL_FIELDS = ("guest_egress", "authority_instance", "relocated_authority_instance")
_DECLARED_LOCAL: dict[str, object] = {
    "name": "workstation",
    "host_uri": "qemu:///system",
    "cost_class": "local",
    "pool": "lab",
    "concurrent_allocation_cap": 3,
}


async def _discover_local(conn: psycopg.AsyncConnection, host_uri: str) -> None:
    record = ResourceRecord(
        resource_id=host_uri,
        kind=ResourceKind.LOCAL_LIBVIRT,
        capabilities={"vcpus": 16, "memory_mb": 65536, "concurrent_allocation_cap": 1},
        status=ResourceStatus.AVAILABLE,
    )
    await register_discovered_resource(conn, record, pool="local-libvirt", cost_class="local")


def _local_doc(*instances: dict[str, object]) -> InventoryDoc:
    return InventoryDoc.parse({"schema_version": 2, "local_libvirt": list(instances)})


def test_export_round_trips_a_discovered_local_host_with_a_config_overlay(
    migrated_url: str,
) -> None:
    declared = _local_doc(_DECLARED_LOCAL)

    async def _run() -> str:
        async with await psycopg.AsyncConnection.connect(migrated_url, autocommit=True) as conn:
            await _discover_local(conn, "qemu:///system")
            await reconcile_resources(conn, declared)
            return serialize.serialize_inventory(await serialize.read_inventory_snapshot(conn))

    text = asyncio.run(_run())
    assert InventoryDoc.parse(tomllib.loads(text)).local_libvirt == declared.local_libvirt
    lines = text.splitlines()
    comment = lines[lines.index("[[local_libvirt]]") - 1]
    assert comment.startswith("# ")
    for field in _FILE_ONLY_LOCAL_FIELDS:
        assert field in comment
        assert field in serialize._HEADER


def test_export_omits_discovered_local_hosts_without_a_declaration(migrated_url: str) -> None:
    # The reconcile gives an undeclared discovered host its auto name; a host discovered after
    # the reconcile has no name yet. Neither is a declared host, so neither is exported.
    async def _run() -> serialize.InventorySnapshot:
        async with await psycopg.AsyncConnection.connect(migrated_url, autocommit=True) as conn:
            await _discover_local(conn, "qemu:///system")
            await reconcile_resources(conn, _local_doc())
            await _discover_local(conn, "qemu+ssh://late/system")
            names = await conn.execute(
                "SELECT host_uri, name FROM resources WHERE kind = 'local-libvirt'"
            )
            assert dict(await names.fetchall()) == {
                "qemu:///system": discovered_host_name("qemu:///system"),
                "qemu+ssh://late/system": None,
            }
            return await serialize.read_inventory_snapshot(conn)

    assert asyncio.run(_run()).local_libvirt == ()


def test_export_keeps_a_declared_local_host_with_a_removed_ledger_entry(
    migrated_url: str,
) -> None:
    # ADR-0199 keeps discovery-owned local rows outside the ledger, and the reconcile overlay
    # ignores it, so a stray `removed` entry must not hide a live declared host from the export.
    async def _run() -> serialize.InventorySnapshot:
        async with await psycopg.AsyncConnection.connect(migrated_url, autocommit=True) as conn:
            await _discover_local(conn, "qemu:///system")
            await reconcile_resources(conn, _local_doc(_DECLARED_LOCAL))
            await _set_override(
                conn, InventorySourceKind.RESOURCE, "local-libvirt", "workstation", "removed"
            )
            return await serialize.read_inventory_snapshot(conn)

    assert [r.name for r in asyncio.run(_run()).local_libvirt] == ["workstation"]


def _complete_remote_skeleton(text: str, *, base_image: str) -> str:
    """Fill the export's REPLACE_ME_* placeholders so the remote block parses.

    Built from ``(field, value)`` tuples rather than literal ``field = "value"`` lines so the
    secret scanner does not read a cert-ref assignment in the source (the values are obvious
    test placeholders, not secrets).
    """
    completions = {
        "base_image": base_image,
        "gdb_addr": "10.0.0.1:1234",
        "gdbstub_range": "1234-1240",
        "client_cert_ref": "ref://cc",
        "client_key_ref": "ref://ck",  # pragma: allowlist secret
        "ca_cert_ref": "ref://ca",
    }
    for field, value in completions.items():
        text = text.replace(f'{field} = "REPLACE_ME_{field}"', f'{field} = "{value}"')
    return text


# ---- DB seed helpers ------------------------------------------------------------------


async def _seed_config_image(conn: psycopg.AsyncConnection, *, name: str, volume: str) -> None:
    await conn.execute(
        "INSERT INTO image_catalog "
        "(provider, name, arch, format, root_device, visibility, capabilities, volume, state, "
        " managed_by) "
        "VALUES ('remote-libvirt', %s, 'x86_64', 'qcow2', '/dev/vda', 'public', '{}', %s, "
        " 'registered', 'config')",
        (name, volume),
    )


async def _seed_remote(
    conn: psycopg.AsyncConnection, *, name: str, vcpus: int, memory_mb: int, cap: int
) -> None:
    caps = Jsonb({"vcpus": vcpus, "memory_mb": memory_mb, "concurrent_allocation_cap": cap})
    await conn.execute(
        "INSERT INTO resources (kind, name, capabilities, pool, cost_class, status, host_uri, "
        " managed_by) "
        "VALUES ('remote-libvirt', %s, %s, 'remote', 'remote', 'available', "
        " 'qemu+tls://host/system', 'config')",
        (name, caps),
    )


async def _seed_discovery_resource(conn: psycopg.AsyncConnection) -> None:
    caps = Jsonb({"vcpus": 16, "memory_mb": 65536, "concurrent_allocation_cap": 1})
    await conn.execute(
        "INSERT INTO resources (kind, capabilities, pool, cost_class, status, host_uri, "
        " managed_by) "
        "VALUES ('local-libvirt', %s, 'local-libvirt', 'local', 'available', "
        " 'qemu:///system', 'discovery')",
        (caps,),
    )


async def _set_override(
    conn: psycopg.AsyncConnection,
    source_kind: InventorySourceKind,
    resource_kind: str,
    name: str,
    disposition: str,
) -> None:
    await conn.execute(
        "INSERT INTO inventory_overrides "
        "(source_kind, resource_kind, name, disposition, reason, actor) "
        "VALUES (%s, %s, %s, %s, 'test', 'op-1')",
        (source_kind.value, resource_kind, name, disposition),
    )


# ---- capability coercion (pure) -------------------------------------------------------


def test_cap_int_rejects_bool_and_non_int_and_names_resource() -> None:
    # bool is an int subclass but is not a valid capacity; the `or isinstance(bool)` clause
    # rejects it, and a non-int (str) is rejected by the `not isinstance(int)` clause. A missing
    # key resolves to None (also rejected). The resource name is threaded into every message.
    assert _cap_int({"cap": 5}, "cap", name="host-x") == 5
    with pytest.raises(ValueError, match="host-x"):
        _cap_int({"cap": True}, "cap", name="host-x")
    with pytest.raises(ValueError, match="host-x"):
        _cap_int({"cap": "5"}, "cap", name="host-x")
    with pytest.raises(ValueError, match="host-x"):
        _cap_int({}, "cap", name="host-x")


def test_opt_cap_int_allows_absent_but_rejects_bool_and_non_int() -> None:
    assert _opt_cap_int({}, "seed") is None
    assert _opt_cap_int({"seed": 7}, "seed") == 7
    with pytest.raises(ValueError, match="seed"):
        _opt_cap_int({"seed": True}, "seed")
    with pytest.raises(ValueError, match="seed"):
        _opt_cap_int({"seed": "7"}, "seed")


# ---- read_inventory_snapshot field mapping (DB) ---------------------------------------


async def _seed_config_image_full(
    conn: psycopg.AsyncConnection,
    *,
    name: str,
    capabilities: list[str],
    object_key: str | None = None,
    digest: str | None = None,
    volume: str | None = None,
    path: str | None = None,
    provider: str = "remote-libvirt",
    arch: str = "x86_64",
    fmt: str = "qcow2",
    root_device: str = "/dev/vda",
    visibility: str = "public",
    state: str = "registered",
) -> None:
    await conn.execute(
        "INSERT INTO image_catalog "
        "(provider, name, arch, format, root_device, visibility, capabilities, object_key, "
        " digest, volume, path, state, managed_by) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'config')",
        (
            provider,
            name,
            arch,
            fmt,
            root_device,
            visibility,
            capabilities,
            object_key,
            digest,
            volume,
            path,
            state,
        ),
    )


async def _seed_declared_resource(
    conn: psycopg.AsyncConnection,
    *,
    kind: str,
    name: str,
    host_uri: str,
    caps: dict[str, int],
    cost_class: str,
    pool: str,
) -> None:
    # Discovery owns every local-libvirt row (ADR-0199); the other kinds are config-owned.
    managed_by = "discovery" if kind == ResourceKind.LOCAL_LIBVIRT.value else "config"
    await conn.execute(
        "INSERT INTO resources "
        "(kind, name, capabilities, pool, cost_class, status, host_uri, managed_by) "
        "VALUES (%s, %s, %s, %s, %s, 'available', %s, %s)",
        (kind, name, Jsonb(caps), pool, cost_class, host_uri, managed_by),
    )


def test_read_snapshot_maps_every_image_field_and_source_shape(migrated_url: str) -> None:
    # Each ImageRow field is read from its own column: an s3 image carries object_key + digest,
    # a staged image carries volume, a staged-path image carries path — and the mutually
    # exclusive source columns stay None on the others.
    async def _run() -> None:
        async with await psycopg.AsyncConnection.connect(migrated_url, autocommit=True) as conn:
            await _seed_config_image_full(
                conn,
                name="img-s3",
                provider="remote-libvirt",
                arch="ppc64le",
                fmt="qcow2",
                root_device="/dev/sda",
                visibility="public",
                capabilities=["kdump", "ssh"],
                object_key="images/remote-libvirt/img-s3/ppc64le.qcow2",
                digest="sha256:abc123",
            )
            await _seed_config_image_full(
                conn, name="img-vol", capabilities=[], volume="staged-vol.qcow2"
            )
            await _seed_config_image_full(
                conn, name="img-path", capabilities=[], path="/staged/img-path.qcow2"
            )
            snap = await serialize.read_inventory_snapshot(conn)
        by_name = {i.name: i for i in snap.images}
        s3 = by_name["img-s3"]
        assert s3.provider == "remote-libvirt"
        assert s3.arch == "ppc64le"
        assert s3.format == "qcow2"
        assert s3.root_device == "/dev/sda"
        assert s3.visibility == "public"
        assert s3.capabilities == [Capability.KDUMP, Capability.SSH]
        assert s3.object_key == "images/remote-libvirt/img-s3/ppc64le.qcow2"
        assert s3.digest == "sha256:abc123"
        assert s3.volume is None
        assert s3.path is None
        assert s3.state == "registered"
        vol = by_name["img-vol"]
        assert vol.volume == "staged-vol.qcow2"
        assert vol.object_key is None
        assert vol.digest is None
        assert vol.path is None
        pathed = by_name["img-path"]
        assert pathed.path == "/staged/img-path.qcow2"
        assert pathed.volume is None
        assert pathed.object_key is None

    asyncio.run(_run())


def test_read_snapshot_maps_resource_fields_across_every_kind(migrated_url: str) -> None:
    # local_libvirt and fault_inject rows flow through the same ledger-honoring read as
    # remote_libvirt (so passing None for the overrides map would raise), and each scalar +
    # capability field lands on the right ResourceRow attribute (seed included, fault-inject).
    async def _run() -> None:
        async with await psycopg.AsyncConnection.connect(migrated_url, autocommit=True) as conn:
            await _seed_declared_resource(
                conn,
                kind="local-libvirt",
                name="loc-1",
                host_uri="qemu:///system",
                cost_class="cc-loc",
                pool="pool-loc",
                caps={"vcpus": 4, "memory_mb": 2048, "concurrent_allocation_cap": 3},
            )
            await _seed_declared_resource(
                conn,
                kind="fault-inject",
                name="fi-1",
                host_uri="fault-inject://local",
                cost_class="cc-fi",
                pool="pool-fi",
                caps={
                    "vcpus": 1,
                    "memory_mb": 512,
                    "concurrent_allocation_cap": 1,
                    "seed": 42,
                },
            )
            snap = await serialize.read_inventory_snapshot(conn)
        loc = next(r for r in snap.local_libvirt if r.name == "loc-1")
        assert loc.cost_class == "cc-loc"
        assert loc.pool == "pool-loc"
        assert loc.host_uri == "qemu:///system"
        assert loc.vcpus == 4
        assert loc.memory_mb == 2048
        assert loc.concurrent_allocation_cap == 3
        assert loc.seed is None
        fi = next(r for r in snap.fault_inject if r.name == "fi-1")
        assert fi.seed == 42
        assert fi.concurrent_allocation_cap == 1

    asyncio.run(_run())


def test_read_snapshot_missing_cap_raises_naming_the_resource(migrated_url: str) -> None:
    # A config resource whose capabilities omit concurrent_allocation_cap fails the read with a
    # ValueError that names the offending resource (the required-cap guard, name threaded in).
    async def _run() -> None:
        async with await psycopg.AsyncConnection.connect(migrated_url, autocommit=True) as conn:
            await _seed_declared_resource(
                conn,
                kind="local-libvirt",
                name="nocap-host",
                host_uri="qemu:///system",
                cost_class="cc",
                pool="pool",
                caps={"vcpus": 2, "memory_mb": 1024},
            )
            with pytest.raises(ValueError, match="nocap-host"):
                await serialize.read_inventory_snapshot(conn)

    asyncio.run(_run())
