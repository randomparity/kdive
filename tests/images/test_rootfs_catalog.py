"""Tests for the declarative local rootfs catalog loader (ADR-0251)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from kdive.domain.catalog.images import Capability
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.domain.platform.arch_traits import arch_traits
from kdive.images.drgn_support import live_drgn_capability
from kdive.images.families import family_for
from kdive.images.families.base import CustomizeContext
from kdive.images.kdump_support import DEFAULT_KERNEL_BASIS, kdump_capability
from kdive.images.rootfs.catalog import (
    DEFAULT_CATALOG_PATH,
    CloudImageSource,
    VirtBuilderSource,
    load_rootfs_catalog,
    resolve_rootfs_entry,
)
from kdive.images.rootfs.kinds import RootfsImageKind
from tests.support.customize_steps import commands, installed, rendered

_CLOUD_URL = "https://example.test/Fedora-Cloud-Base-Generic-44-1.7.x86_64.qcow2"

# The curated build-time makedumpfile version per release (verified against distro package
# indexes 2026-06-26; see the archived local multidistro rootfs catalog spec). This is the
# per-image operand of the computed kdump-capability predicate (ADR-0253): it must match the
# structured ``makedumpfile_version`` field in rootfs_catalog.toml. The capability itself is now
# computed (kdump_support), not stored.
_EXPECTED_MAKEDUMPFILE: dict[str, str] = {
    "fedora-kdive-ready-44": "1.7.9",
    "fedora-kdive-ready-44-ppc64le": "1.7.9",
    "fedora-kdive-ready-43": "1.7.8",
    "fedora-kdive-ready-43-cloud": "1.7.8",
    "rocky-kdive-ready-10": "1.7.8",
    "rocky-kdive-ready-9": "1.7.6",
    "rocky-kdive-ready-8": "1.7.2",
    "centos-stream-kdive-ready-10": "1.8.0",
    "centos-stream-kdive-ready-9": "1.8.0",
    "debian-kdive-ready-12": "1.7.2",
    "debian-kdive-ready-13": "1.7.6",
    "ubuntu-kdive-ready-24.04": "1.7.5",
    "ubuntu-kdive-ready-26.04": "1.7.7",
    "fedora-kdive-ready-43-cloud-ppc64le": "1.7.8",
    "rocky-kdive-ready-9-ppc64le": "1.7.6",
    "rocky-kdive-ready-10-ppc64le": "1.7.8",
    "centos-stream-kdive-ready-9-ppc64le": "1.8.0",
    "centos-stream-kdive-ready-10-ppc64le": "1.8.0",
    "opensuse-tumbleweed-kdive-ready": "1.7.7",
    "opensuse-leap-kdive-ready-15.6": "1.7.4",
}

# The curated build-time drgn version per release (verified against distro package indexes
# 2026-07-12). drgn ships unpinned from distro repos (rhel: EPEL, debian: python3-drgn), so this is
# the per-image operand of the computed live-drgn-introspection predicate (ADR-0328): it must match
# the structured ``drgn_version`` field in rootfs_catalog.toml. The capability is computed
# (drgn_support) not stored (#3121).
_EXPECTED_DRGN: dict[str, str | None] = {
    "fedora-kdive-ready-43": "0.1.0",
    "fedora-kdive-ready-43-cloud": "0.2.0",
    "fedora-kdive-ready-44": "0.0.33",
    "fedora-kdive-ready-44-ppc64le": "0.0.33",
    "rocky-kdive-ready-8": "0.0.32",
    "rocky-kdive-ready-9": "0.0.33",
    "rocky-kdive-ready-10": "0.0.33",
    "centos-stream-kdive-ready-9": "0.3.0",
    "centos-stream-kdive-ready-10": "0.3.0",
    "debian-kdive-ready-12": "0.0.22",
    "debian-kdive-ready-13": "0.0.31",
    "ubuntu-kdive-ready-24.04": "0.0.25",
    "ubuntu-kdive-ready-26.04": "0.0.33",
    "fedora-kdive-ready-43-cloud-ppc64le": "0.2.0",
    "rocky-kdive-ready-9-ppc64le": "0.0.33",
    "rocky-kdive-ready-10-ppc64le": "0.0.33",
    "centos-stream-kdive-ready-9-ppc64le": "0.3.0",
    "centos-stream-kdive-ready-10-ppc64le": "0.3.0",
    "opensuse-tumbleweed-kdive-ready": "0.1.0",
    "opensuse-leap-kdive-ready-15.6": None,
}


def _write_catalog(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "rootfs_catalog.toml"
    path.write_text(body, encoding="utf-8")
    return path


def test_loads_both_fedora_entries() -> None:
    cat = load_rootfs_catalog()
    assert {"fedora-kdive-ready-43", "fedora-kdive-ready-44"} <= set(cat)


def test_loads_fedora_build_host_entry() -> None:
    cat = load_rootfs_catalog()
    entry = cat["fedora-kdive-build-44"]
    kind: RootfsImageKind = entry.kind
    assert kind == "build"
    assert entry.distro == "fedora"
    assert entry.version == "44"


def test_loads_all_rhel_family_entries() -> None:
    cat = load_rootfs_catalog()
    assert {
        "rocky-kdive-ready-8",
        "rocky-kdive-ready-9",
        "rocky-kdive-ready-10",
        "centos-stream-kdive-ready-9",
        "centos-stream-kdive-ready-10",
    } <= set(cat)


_DEBIAN_FAMILY_ROWS = (
    "debian-kdive-ready-12",
    "debian-kdive-ready-13",
    "ubuntu-kdive-ready-24.04",
    "ubuntu-kdive-ready-26.04",
)


def test_loads_debian_family_entries() -> None:
    cat = load_rootfs_catalog()
    assert set(_DEBIAN_FAMILY_ROWS) <= set(cat)
    for name in _DEBIAN_FAMILY_ROWS:
        assert cat[name].family == "debian", name
        assert cat[name].distro == name.split("-", 1)[0], name


_SUSE_FAMILY_ROWS = (
    "opensuse-tumbleweed-kdive-ready",
    "opensuse-leap-kdive-ready-15.6",
)


def test_loads_suse_family_entries() -> None:
    cat = load_rootfs_catalog()
    assert set(_SUSE_FAMILY_ROWS) <= set(cat)
    assert cat[_SUSE_FAMILY_ROWS[0]].distro == "opensuse-tumbleweed"
    assert cat[_SUSE_FAMILY_ROWS[1]].distro == "opensuse-leap"
    for name in _SUSE_FAMILY_ROWS:
        assert cat[name].family == "suse"
        assert cat[name].arch == "x86_64"
        assert cat[name].kind == "debug"


def test_suse_rows_pin_versioned_cloud_images() -> None:
    cat = load_rootfs_catalog()
    tumbleweed = cat["opensuse-tumbleweed-kdive-ready"].source
    leap = cat["opensuse-leap-kdive-ready-15.6"].source
    assert isinstance(tumbleweed, CloudImageSource)
    assert isinstance(leap, CloudImageSource)
    assert "Snapshot20261005" in tumbleweed.url
    assert "Build19.146" in leap.url
    assert tumbleweed.url.endswith(".qcow2") and leap.url.endswith(".qcow2")
    assert "Minimal-VM.x86_64" in tumbleweed.url
    assert "Minimal-VM.x86_64" in leap.url


_ROCKY_ARCHIVE_PREFIX = "https://dl.rockylinux.org/vault/rocky/"
_ROCKY_POINT_RELEASE_ROWS = (
    "rocky-kdive-ready-9",
    "rocky-kdive-ready-9-ppc64le",
    "rocky-kdive-ready-10",
    "rocky-kdive-ready-10-ppc64le",
)


def test_rocky_point_release_rows_pin_the_versioned_archive() -> None:
    """A Rocky row pinned to a point release uses the vault path for that release.

    The rolling `pub/rocky/<major>/` path holds only the newest point release, so the vendor
    prunes the pinned file there at the next release; the vault path keeps it.
    """
    cat = load_rootfs_catalog()
    for name in _ROCKY_POINT_RELEASE_ROWS:
        entry = cat[name]
        src = entry.source
        assert isinstance(src, CloudImageSource), name
        file_name = src.url.rsplit("/", 1)[-1]
        release = re.search(rf"^Rocky-{entry.version}-GenericCloud-Base-([\d.]+)-", file_name)
        assert release, name
        assert src.url == (
            f"{_ROCKY_ARCHIVE_PREFIX}{release.group(1)}/images/{entry.arch}/{file_name}"
        ), name


def test_ubuntu_rows_pin_dated_release_serials() -> None:
    """An Ubuntu row pins a `release-YYYYMMDD` serial, never the rotating `release/` alias.

    Ubuntu's `.img` cloud files are qcow2; the pin is what makes the sha256 reproducible.
    """
    cat = load_rootfs_catalog()
    for name in ("ubuntu-kdive-ready-24.04", "ubuntu-kdive-ready-26.04"):
        src = cat[name].source
        assert isinstance(src, CloudImageSource), name
        assert "cloud-images.ubuntu.com/releases/" in src.url, name
        assert "/release-2" in src.url and "/release/" not in src.url, name
        assert src.url.endswith("-server-cloudimg-amd64.img"), name


def test_loads_the_ppc64le_entry() -> None:
    # The one ppc64le row proves the catalog `arch` column and the arch-aware provisioning seam.
    entry = load_rootfs_catalog()["fedora-kdive-ready-44-ppc64le"]
    assert entry.arch == "ppc64le"
    assert entry.family == "rhel"
    assert isinstance(entry.source, CloudImageSource)
    assert "ppc64le" in entry.source.url


def test_cloud_image_entries_are_sha256_pinned() -> None:
    cat = load_rootfs_catalog()
    for name in _EXPECTED_MAKEDUMPFILE:
        if name == "fedora-kdive-ready-43":
            continue  # the lone virt-builder regression reference (its -cloud sibling is pinned)
        src = cat[name].source
        assert isinstance(src, CloudImageSource), name
        # Ubuntu publishes its qcow2 cloud images with a `.img` suffix.
        assert src.url.endswith((".qcow2", ".img")), name
        assert len(src.sha256) == 64, name


def test_catalog_makedumpfile_versions_match_snapshot() -> None:
    cat = load_rootfs_catalog()
    for name, version in _EXPECTED_MAKEDUMPFILE.items():
        assert cat[name].makedumpfile_version == version, name


def test_catalog_drgn_versions_match_snapshot() -> None:
    cat = load_rootfs_catalog()
    for name, version in _EXPECTED_DRGN.items():
        assert cat[name].drgn_version == version, name


def test_catalog_live_drgn_status_matches_tooling_and_version_evidence() -> None:
    """Absent tooling is not applicable; installed versions are capable."""
    cat = load_rootfs_catalog()
    for name in _EXPECTED_DRGN:
        entry = cat[name]
        family = family_for(entry.family)
        tooling = Capability.DRGN in family.capabilities(entry.kind, entry.distro, entry.version)
        cap = live_drgn_capability(drgn_version=entry.drgn_version, drgn_tooling=tooling)
        expected = "not_applicable" if entry.drgn_version is None else "capable"
        assert cap.status == expected, name


def test_ppc64le_row_drgn_version_is_capability_meaningful() -> None:
    """#1150: the ppc64le row's ``drgn_version`` is meaningful, not a placeholder.

    Restates, named explicitly for the ppc64le row (grep-able against the #1150 acceptance
    criterion "drgn_version stays meaningful for ppc64le rows"), the invariant the generic loops
    above cover across all rows: the value is non-empty and computes a ``capable`` live-drgn
    verdict (the version parses). The parse machinery lives in
    ``drgn_support``; this asserts it, it does not re-implement it.
    """
    row = load_rootfs_catalog()["fedora-kdive-ready-44-ppc64le"]
    assert row.drgn_version  # non-empty / non-placeholder
    cap = live_drgn_capability(drgn_version=row.drgn_version, drgn_tooling=True)
    assert cap.status == "capable"


# The #1152 ppc64le rhel-family sibling rows (fedora-kdive-ready-44-ppc64le predates this issue and
# is covered by the dedicated tests above). Each is `<x86_64-row-name>-ppc64le` (ADR-0350).
_NEW_PPC64LE_ROWS = (
    "fedora-kdive-ready-43-cloud-ppc64le",
    "rocky-kdive-ready-9-ppc64le",
    "rocky-kdive-ready-10-ppc64le",
    "centos-stream-kdive-ready-9-ppc64le",
    "centos-stream-kdive-ready-10-ppc64le",
)


def test_new_ppc64le_rows_are_rhel_cloud_images() -> None:
    """Every new ppc64le sibling is an rhel-family sha256-pinned cloud image with the arch token."""
    cat = load_rootfs_catalog()
    for name in _NEW_PPC64LE_ROWS:
        entry = cat[name]
        assert entry.arch == "ppc64le", name
        assert entry.family == "rhel", name
        assert entry.kind == "debug", name
        src = entry.source
        assert isinstance(src, CloudImageSource), name
        assert src.url.endswith(".qcow2"), name
        assert "ppc64le" in src.url, name
        assert len(src.sha256) == 64, name


def test_ppc64le_rows_mirror_their_x86_64_sibling_versions() -> None:
    """A ppc64le row's makedumpfile/drgn versions equal its x86_64 sibling's (arch-invariant).

    Distro package versions are built once per release across arches (ADR-0350 Decision 2), so a
    ppc64le row that drifts from its x86_64 sibling is a data error, not a real arch difference.
    """
    cat = load_rootfs_catalog()
    for name in _NEW_PPC64LE_ROWS:
        sibling = name.removesuffix("-ppc64le")
        assert cat[name].makedumpfile_version == cat[sibling].makedumpfile_version, name
        assert cat[name].drgn_version == cat[sibling].drgn_version, name


def test_no_ppc64le_row_for_deferred_or_unported_distros() -> None:
    """N/A decision, executable (ADR-0350): no ppc64le row for the debian family (Debian
    publishes no `genericcloud` ppc64el base; the customization boot itself is cross-arch since
    #1167) or for Rocky 8 (no ppc64le port). A future addition of an unproven row fails here
    loudly; adding a debian-family ppc64le row with its TCG proof must update this guard
    deliberately.
    """
    cat = load_rootfs_catalog()
    ppc = [e for e in cat.values() if e.arch == "ppc64le"]
    assert ppc, "expected ppc64le rows in the catalog"
    assert not [e for e in ppc if e.family == "debian"], "no proven debian-family ppc64le base"
    assert not [e for e in ppc if e.family == "suse"], "no proven SUSE ppc64le base"
    assert "rocky-kdive-ready-8-ppc64le" not in cat, "Rocky 8 has no ppc64le port"


def test_debug_row_drgn_evidence_matches_family_capability() -> None:
    cat = load_rootfs_catalog()
    for entry in cat.values():
        if entry.kind != "debug":
            continue
        family = family_for(entry.family)
        capabilities = family.capabilities(entry.kind, entry.distro, entry.version)
        assert (entry.drgn_version is not None) is (Capability.DRGN in capabilities), entry.name


_CAPABLE_ROWS = {
    "fedora-kdive-ready-44",
    "fedora-kdive-ready-44-ppc64le",
    "centos-stream-kdive-ready-9",
    "centos-stream-kdive-ready-9-ppc64le",
    "centos-stream-kdive-ready-10",
    "centos-stream-kdive-ready-10-ppc64le",
}


def test_only_rows_with_makedumpfile_1_7_9_or_newer_are_capable_for_the_default_basis() -> None:
    """Guard: against the characterized basis, only the >= 1.7.9 rows compute ``capable``."""
    cat = load_rootfs_catalog()
    for name in _EXPECTED_MAKEDUMPFILE:
        cap = kdump_capability(
            makedumpfile_version=cat[name].makedumpfile_version,
            target_kernel=DEFAULT_KERNEL_BASIS,
            kdump_tooling=True,
        )
        expected = "capable" if name in _CAPABLE_ROWS else "incapable"
        assert cap.status == expected, name


def test_missing_makedumpfile_version_is_config_error(tmp_path: Path) -> None:
    path = _write_catalog(
        tmp_path,
        """
[[image]]
name = "no-version"
distro = "fedora"
version = "44"
family = "rhel"
arch = "x86_64"
kind = "debug"
source = { kind = "virt-builder", template = "fedora-44" }
""",
    )
    with pytest.raises(CategorizedError) as exc:
        load_rootfs_catalog(path=path)
    assert exc.value.category is ErrorCategory.CONFIGURATION_ERROR
    assert exc.value.details["field"] == "makedumpfile_version"


def test_missing_drgn_version_is_config_error(tmp_path: Path) -> None:
    path = _write_catalog(
        tmp_path,
        """
[[image]]
name = "no-drgn"
distro = "fedora"
version = "44"
family = "rhel"
arch = "x86_64"
kind = "debug"
makedumpfile_version = "1.7.9"
source = { kind = "virt-builder", template = "fedora-44" }
""",
    )
    with pytest.raises(CategorizedError) as exc:
        load_rootfs_catalog(path=path)
    assert exc.value.category is ErrorCategory.CONFIGURATION_ERROR
    assert exc.value.details["field"] == "drgn_version"


def test_explicit_absent_drgn_version_parses_as_none(tmp_path: Path) -> None:
    path = _write_catalog(
        tmp_path,
        """
[[image]]
name = "no-drgn-package"
distro = "opensuse-leap"
version = "15.6"
family = "suse"
arch = "x86_64"
kind = "debug"
makedumpfile_version = "1.7.4"
drgn_version = "absent"
source = { kind = "virt-builder", template = "opensuse-leap-15.6" }
""",
    )

    assert load_rootfs_catalog(path=path)["no-drgn-package"].drgn_version is None


@pytest.mark.parametrize("value", ['""', "42"])
def test_invalid_drgn_version_is_config_error(tmp_path: Path, value: str) -> None:
    path = _write_catalog(
        tmp_path,
        f"""
[[image]]
name = "invalid-drgn"
distro = "opensuse-leap"
version = "15.6"
family = "suse"
arch = "x86_64"
kind = "debug"
makedumpfile_version = "1.7.4"
drgn_version = {value}
source = {{ kind = "virt-builder", template = "opensuse-leap-15.6" }}
""",
    )

    with pytest.raises(CategorizedError) as exc:
        load_rootfs_catalog(path=path)
    assert exc.value.category is ErrorCategory.CONFIGURATION_ERROR
    assert exc.value.details["field"] == "drgn_version"


def test_virt_builder_and_cloud_image_sources_parse() -> None:
    cat = load_rootfs_catalog()
    assert isinstance(cat["fedora-kdive-ready-43"].source, VirtBuilderSource)
    f44 = cat["fedora-kdive-ready-44"].source
    assert isinstance(f44, CloudImageSource)
    assert f44.url.endswith(".qcow2")
    assert len(f44.sha256) == 64


def test_fedora_43_has_both_a_virt_builder_and_a_cloud_image_entry() -> None:
    """The two Fedora 43 entries coexist: the virt-builder reference and its cloud sibling.

    The cloud entry (ADR-0336) is built from a single-kernel GenericCloud base so it can offer an
    unambiguous baseline kernel config, which the multi-kernel virt-builder image cannot.
    """
    cat = load_rootfs_catalog()
    assert isinstance(cat["fedora-kdive-ready-43"].source, VirtBuilderSource)
    cloud = cat["fedora-kdive-ready-43-cloud"].source
    assert isinstance(cloud, CloudImageSource)
    assert "Fedora-Cloud-Base-Generic-43" in cloud.url
    assert len(cloud.sha256) == 64


def test_resolve_unknown_name_is_config_error() -> None:
    with pytest.raises(CategorizedError) as exc:
        resolve_rootfs_entry("nope")
    assert exc.value.category is ErrorCategory.CONFIGURATION_ERROR


def test_unknown_family_is_config_error(tmp_path: Path) -> None:
    path = _write_catalog(
        tmp_path,
        """
[[image]]
name = "bad-family"
distro = "fedora"
version = "44"
family = "arch"
arch = "x86_64"
kind = "debug"
source = { kind = "virt-builder", template = "fedora-44" }
""",
    )
    with pytest.raises(CategorizedError) as exc:
        load_rootfs_catalog(path=path)
    assert exc.value.category is ErrorCategory.CONFIGURATION_ERROR
    assert exc.value.details["field"] == "family"


def test_unknown_rootfs_kind_is_config_error(tmp_path: Path) -> None:
    path = _write_catalog(
        tmp_path,
        """
[[image]]
name = "bad-rootfs-kind"
distro = "fedora"
version = "44"
family = "rhel"
arch = "x86_64"
kind = "rescue"
source = { kind = "virt-builder", template = "fedora-44" }
""",
    )
    with pytest.raises(CategorizedError) as exc:
        load_rootfs_catalog(path=path)
    assert exc.value.category is ErrorCategory.CONFIGURATION_ERROR
    assert exc.value.details["field"] == "kind"


def test_cloud_image_missing_sha256_is_config_error(tmp_path: Path) -> None:
    path = _write_catalog(
        tmp_path,
        f"""
[[image]]
name = "no-sha"
distro = "fedora"
version = "44"
family = "rhel"
arch = "x86_64"
kind = "debug"
source = {{ kind = "cloud-image", url = "{_CLOUD_URL}" }}
""",
    )
    with pytest.raises(CategorizedError) as exc:
        load_rootfs_catalog(path=path)
    assert exc.value.category is ErrorCategory.CONFIGURATION_ERROR
    assert exc.value.details["field"] == "sha256"


def test_virt_builder_missing_template_is_config_error(tmp_path: Path) -> None:
    path = _write_catalog(
        tmp_path,
        """
[[image]]
name = "no-template"
distro = "fedora"
version = "43"
family = "rhel"
arch = "x86_64"
kind = "debug"
source = { kind = "virt-builder" }
""",
    )
    with pytest.raises(CategorizedError) as exc:
        load_rootfs_catalog(path=path)
    assert exc.value.category is ErrorCategory.CONFIGURATION_ERROR
    assert exc.value.details["field"] == "template"


def test_duplicate_name_is_config_error(tmp_path: Path) -> None:
    path = _write_catalog(
        tmp_path,
        """
[[image]]
name = "dupe"
distro = "fedora"
version = "43"
family = "rhel"
arch = "x86_64"
kind = "debug"
makedumpfile_version = "1.7.8"
drgn_version = "0.1.0"
source = { kind = "virt-builder", template = "fedora-43" }

[[image]]
name = "dupe"
distro = "fedora"
version = "44"
family = "rhel"
arch = "x86_64"
kind = "debug"
makedumpfile_version = "1.7.9"
drgn_version = "0.0.33"
source = { kind = "virt-builder", template = "fedora-44" }
""",
    )
    with pytest.raises(CategorizedError) as exc:
        load_rootfs_catalog(path=path)
    assert exc.value.category is ErrorCategory.CONFIGURATION_ERROR
    assert exc.value.details["field"] == "name"


def test_bad_source_kind_is_config_error(tmp_path: Path) -> None:
    path = _write_catalog(
        tmp_path,
        """
[[image]]
name = "bad-kind"
distro = "fedora"
version = "44"
family = "rhel"
arch = "x86_64"
kind = "debug"
source = { kind = "iso", template = "fedora-44" }
""",
    )
    with pytest.raises(CategorizedError) as exc:
        load_rootfs_catalog(path=path)
    assert exc.value.category is ErrorCategory.CONFIGURATION_ERROR
    assert exc.value.details["field"] == "source.kind"


@pytest.mark.parametrize(
    "value",
    [None, '"6.18.5-200.fc43.x86_64"', '"vmlinuz-6.18.5-200.fc43.x86_64"', '""', "42", "false"],
)
def test_retained_kernel_catalog_contract(tmp_path: Path, value: str | None) -> None:
    text = DEFAULT_CATALOG_PATH.read_text().split("[[image]]")[1]
    text = "[[image]]" + "\n".join(
        line for line in text.splitlines() if not line.startswith("retained_kernel =")
    )
    if value is not None:
        text += f"\nretained_kernel = {value}\n"
    path = _write_catalog(tmp_path, text)
    if value in ('""', "42", "false"):
        with pytest.raises(CategorizedError) as error:
            load_rootfs_catalog(path)
        assert error.value.details["field"] == "retained_kernel"
    else:
        entry = next(iter(load_rootfs_catalog(path).values()))
        assert entry.retained_kernel == (None if value is None else value.strip('"'))


@pytest.mark.parametrize("change", ["retired", "distro", "arch"])
def test_retained_kernel_rejects_unsupported_contract(tmp_path: Path, change: str) -> None:
    text = "[[image]]" + DEFAULT_CATALOG_PATH.read_text().split("[[image]]")[1]
    if change == "retired":
        text = text.replace("retained_kernel", "customization_kernel")
    elif change == "distro":
        text = text.replace('distro = "fedora"', 'distro = "rocky"')
    else:
        text = text.replace('arch = "x86_64"', 'arch = "ppc64le"')
    with pytest.raises(CategorizedError) as error:
        load_rootfs_catalog(_write_catalog(tmp_path, text))
    assert error.value.category is ErrorCategory.CONFIGURATION_ERROR


_RTAS_HOTPLUG_PACKAGES = {"powerpc-utils", "ppc64-diag"}


@pytest.mark.parametrize("name", sorted(load_rootfs_catalog()))
def test_each_row_carries_the_hotplug_daemon_exactly_on_a_pseries_arch(
    name: str, tmp_path: Path
) -> None:
    # The package choice by architecture and family (#3888): each ppc64le row installs the RTAS
    # hot-plug daemon and its tool and enables the service; each other row names neither. A
    # ppc64le row of a family that emits no hot-plug steps fails here.
    entry = load_rootfs_catalog()[name]
    family = family_for(entry.family)
    traits = arch_traits(entry.arch)
    steps = family.customize_steps(
        CustomizeContext(
            kind=entry.kind,
            packages=family.packages(entry.kind, entry.distro, entry.version),
            readiness_unit_path=tmp_path / "kdive-ready.service",
            is_cloud_image=isinstance(entry.source, CloudImageSource),
            distro=entry.distro,
            version=entry.version,
            fadump_capture=traits.fadump_capture,
            rtas_hotplug=traits.rtas_hotplug,
        )
    )
    if entry.arch == "ppc64le":
        assert set(installed(steps)) >= _RTAS_HOTPLUG_PACKAGES
        assert "systemctl enable rtas_errd.service" in commands(steps)
    else:
        text = rendered(steps)
        assert not any(package in text for package in _RTAS_HOTPLUG_PACKAGES)
        assert "rtas_errd" not in text
