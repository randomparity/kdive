"""Developer setup installs tool dependencies and cannot succeed with a partial environment."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]
_LIBRARY = _ROOT / "scripts/lib/setup-developer.sh"


def _stub(path: Path, body: str) -> None:
    path.write_text("#!/bin/bash\nset -eu\n" + body)
    path.chmod(0o755)


def _run(
    tmp_path: Path,
    *,
    failure: str = "",
    arch: str = "x86_64",
    distro: str = "debian",
    shellcheck_rpm: str = "",
    shellcheck_deb: str = "(none)",
    missing_tool: str = "",
    uv_bin: str = "",
    path_entry: str = "",
    library: Path = _LIBRARY,
):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    log = tmp_path / "install.log"
    _stub(bindir / "uname", 'if [[ "$1" == -s ]]; then echo Linux; else echo "$TEST_ARCH"; fi\n')
    _stub(
        bindir / "uv",
        """
if [[ "$*" == 'tool dir --bin' ]]; then echo "${TEST_UV_BIN:-$TEST_BIN}"; exit; fi
printf 'uv %s\\n' "$*" >> "$TEST_LOG"
[[ "$TEST_FAILURE" != uv ]]
""",
    )
    _stub(bindir / "shellcheck", 'echo "version: 0.10.0"\n')
    _stub(bindir / "c++", "exit 0\n")
    _stub(
        bindir / "dnf",
        r"""if [[ "$3" == *'\n' ]]; then
  printf '%s\n' "$TEST_SHELLCHECK_RPM"
else
  printf '%s' "${TEST_SHELLCHECK_RPM//$'\n'/}"
fi
""",
    )
    # An unknown package prints nothing; a known one without a candidate prints "(none)".
    # apt translates its labels outside the C locale.
    _stub(
        bindir / "apt-cache",
        r"""[[ "$*" == 'policy shellcheck' && -n "$TEST_SHELLCHECK_DEB" ]] || exit 0
label=Installationskandidat:
[[ "${LC_ALL-}" != C ]] || label=Candidate:
printf 'shellcheck:\n  Installed: (none)\n  %s %s\n' "$label" "$TEST_SHELLCHECK_DEB"
""",
    )
    _stub(
        bindir / "docker",
        """
if [[ "$1" == compose ]]; then echo 'Docker Compose version v2'; exit; fi
[[ "$TEST_FAILURE" != docker ]]
""",
    )
    _stub(bindir / "pkg-config", "exit 0\n")
    _stub(bindir / "go", 'echo "mod example.test/module v1.0.0"\n')
    # No host cabal must run when exercising the POWER path.
    _stub(
        bindir / "cabal",
        (
            'printf "cabal %s\\n" "$*" >> "$TEST_LOG"\n'
            'printf "#!/bin/sh\\necho version: 0.11.0\\n" > "$TEST_BIN/shellcheck"\n'
        ),
    )
    script = tmp_path / "run.sh"
    script.write_text(f"""#!/bin/bash
set -euo pipefail
source '{library}'
distro="$TEST_DISTRO"
distro_exact=ubuntu
host_arch="$TEST_ARCH"
required_packages=(libvirt-dev)
recommended_packages=(make)
command_exists() {{
  [[ "$1" != promtool && "$1" != "$TEST_MISSING_TOOL" ]] &&
    command -v "$1" >/dev/null 2>&1
}}
package_for() {{ printf '%s' "$1"; }}
arch_needs_rust() {{ [[ "$1" == ppc64le ]]; }}
probe_all() {{ :; }}
dev_install_packages() {{
  printf 'packages %s\\n' "$*" >> "$TEST_LOG"
  if [[ "$*" == ShellCheck-0.11.0-4.fc44.ppc64le || "$*" == shellcheck=*0.11.0* ]]; then
    printf '#!/bin/sh\\necho version: 0.11.0\\n' > "$TEST_BIN/shellcheck"
  fi
  [[ "$TEST_FAILURE" != packages ]]
}}
dev_install_archive() {{
  printf 'archive %s\\n' "$*" >> "$TEST_LOG"
  [[ "$TEST_FAILURE" != checksum ]]
  if [[ "$1" == shellcheck ]]; then
    printf '#!/bin/sh\\necho version: 0.11.0\\n' > "$TEST_BIN/shellcheck"
  fi
}}
dev_install_shfmt() {{
  printf 'go shfmt %s\\n' "$*" >> "$TEST_LOG"
  [[ "$TEST_FAILURE" != go ]]
}}
dev_install_go_tool() {{
  printf 'go %s\\n' "$*" >> "$TEST_LOG"
  [[ "$TEST_FAILURE" != go ]]
}}
install_developer_dependencies
echo complete
""")
    result = subprocess.run(
        ["bash", str(script)],
        env={
            **{name: value for name, value in os.environ.items() if name != "LC_ALL"},
            "PATH": f"{path_entry or bindir}:{os.environ['PATH']}",
            "TEST_BIN": str(bindir),
            "TEST_UV_BIN": uv_bin,
            "TEST_LOG": str(log),
            "TEST_FAILURE": failure,
            "TEST_ARCH": arch,
            "TEST_DISTRO": distro,
            "TEST_SHELLCHECK_RPM": shellcheck_rpm,
            "TEST_SHELLCHECK_DEB": shellcheck_deb,
            "TEST_MISSING_TOOL": missing_tool,
        },
        text=True,
        capture_output=True,
        check=False,
    )
    return result, log.read_text() if log.exists() else ""


def _guestfs_installs(log: str) -> list[str]:
    """Install-command lines naming guestfs; shfmt lines carry the checkout path."""
    installs = ("packages ", "uv ", "archive ", "cabal ")
    return [line for line in log.splitlines() if line.startswith(installs) and "guestfs" in line]


def test_installs_all_developer_tool_families(tmp_path: Path) -> None:
    result, log = _run(tmp_path)
    assert result.returncode == 0, result.stderr
    assert "uv tool install prek==0.4.3" in log
    for tool in ("shfmt", "actionlint", "helm", "gitleaks"):
        assert f"go {tool} " in log
    assert "archive shellcheck " in log
    assert "archive promtool " in log
    assert "packages libvirt-dev make" in log
    assert "complete" in result.stdout
    assert not _guestfs_installs(log)


def test_checkout_path_containing_guestfs_is_not_a_guestfs_install(tmp_path: Path) -> None:
    checkout_lib = tmp_path / "guestfs-checkout/scripts/lib"
    checkout_lib.mkdir(parents=True)
    library = checkout_lib / _LIBRARY.name
    library.write_text(_LIBRARY.read_text())
    result, log = _run(tmp_path, library=library)
    assert result.returncode == 0, result.stderr
    assert "guestfs" in log
    assert not _guestfs_installs(log)


@pytest.mark.parametrize("failure", ["packages", "uv", "checksum", "go", "docker"])
def test_install_or_verification_failure_prevents_success(tmp_path: Path, failure: str) -> None:
    result, _ = _run(tmp_path, failure=failure)
    assert result.returncode != 0
    assert "complete" not in result.stdout
    if failure == "docker":
        assert "unavailable to this session" in result.stderr


def test_uv_bin_spelling_with_dotdot_matches_resolved_path_entry(tmp_path: Path) -> None:
    # uv reports $XDG_DATA_HOME/../bin unnormalized; PATH names the same directory.
    result, _ = _run(tmp_path, uv_bin=f"{tmp_path}/share/../bin")
    assert result.returncode == 0, result.stderr
    assert "complete" in result.stdout


def test_path_refusal_names_the_canonical_directory(tmp_path: Path) -> None:
    result, _ = _run(tmp_path, uv_bin=f"{tmp_path}/share/../missing/bin")
    assert result.returncode != 0
    assert f"Add {tmp_path}/missing/bin to PATH" in result.stderr


def test_uv_bin_symlink_spelling_is_kept(tmp_path: Path) -> None:
    alias = tmp_path / "alias"
    alias.symlink_to(tmp_path / "bin")
    result, _ = _run(tmp_path, uv_bin=str(alias), path_entry=str(alias))
    assert result.returncode == 0, result.stderr


def test_power_builds_shellcheck_natively(tmp_path: Path) -> None:
    result, log = _run(tmp_path, arch="ppc64le")
    assert result.returncode == 0, result.stderr
    assert "cabal install ShellCheck-0.11.0" in log
    assert "archive shellcheck" not in log


@pytest.mark.parametrize("package_version", ["0.11.0", "0.11.01", ""])
def test_fedora_power_uses_only_the_pinned_shellcheck_rpm(
    tmp_path: Path, package_version: str
) -> None:
    metadata = (
        f"0.12.0 ShellCheck-0.12.0-1.fc44.ppc64le\n"
        f"{package_version} ShellCheck-{package_version}-4.fc44.ppc64le"
    )
    result, log = _run(
        tmp_path,
        arch="ppc64le",
        distro="fedora",
        shellcheck_rpm=metadata if package_version else "",
        missing_tool="shellcheck",
    )
    assert result.returncode == 0, result.stderr
    assert ("packages ShellCheck-0.11.0-4.fc44.ppc64le" in log) == (package_version == "0.11.0")
    assert ("cabal install ShellCheck-0.11.0" in log) == (package_version != "0.11.0")


@pytest.mark.parametrize(
    ("candidate", "matched"),
    [
        ("0.11.0-2", True),
        ("1:0.11.0-2", True),
        ("0.11.0", True),
        ("0.11.0-2ubuntu1~bpo1", True),
        ("0.11.01-2", False),
        ("0.11.0.1-1", False),
        ("0.11.0+dfsg-1", False),
        ("0.11.0-1-2", False),
        ("0.10.0-0.11.0", False),
        ("0.10.0-1", False),
        ("(none)", False),
        ("", False),
    ],
)
def test_debian_power_uses_only_the_pinned_shellcheck_package(
    tmp_path: Path, candidate: str, matched: bool
) -> None:
    result, log = _run(
        tmp_path, arch="ppc64le", shellcheck_deb=candidate, missing_tool="shellcheck"
    )
    assert result.returncode == 0, result.stderr
    assert (f"packages shellcheck={candidate}" in log.splitlines()) == matched
    assert ("cabal install ShellCheck-0.11.0" in log) == (not matched)
    assert "archive shellcheck" not in log


def test_debian_power_keeps_the_source_build_when_another_shellcheck_exists(
    tmp_path: Path,
) -> None:
    result, log = _run(tmp_path, arch="ppc64le", shellcheck_deb="0.11.0-2")
    assert result.returncode == 0, result.stderr
    assert "packages shellcheck=" not in log
    assert "cabal install ShellCheck-0.11.0" in log


@pytest.mark.parametrize("arch", ["x86_64", "aarch64"])
def test_debian_upstream_binary_hosts_ignore_the_shellcheck_package(
    tmp_path: Path, arch: str
) -> None:
    result, log = _run(tmp_path, arch=arch, shellcheck_deb="0.11.0-2", missing_tool="shellcheck")
    assert result.returncode == 0, result.stderr
    assert "archive shellcheck " in log
    assert "packages shellcheck=" not in log


def _first_package_set(log: str) -> list[str]:
    return log.splitlines()[0].removeprefix("packages ").split()


@pytest.mark.parametrize(
    ("distro", "package"),
    [
        ("debian", "g++"),
        ("fedora", "gcc-c++"),
        ("el", "gcc-c++"),
        ("opensuse", "gcc-c++"),
        ("arch", "gcc"),
    ],
)
@pytest.mark.parametrize("missing_tool", ["c++", ""])
def test_power_installs_the_family_cxx_compiler_when_needed(
    tmp_path: Path, distro: str, package: str, missing_tool: str
) -> None:
    result, log = _run(tmp_path, arch="ppc64le", distro=distro, missing_tool=missing_tool)
    assert result.returncode == 0, result.stderr
    assert log.startswith("packages ")
    assert (package in _first_package_set(log)) == (missing_tool == "c++")


@pytest.mark.parametrize("arch", ["x86_64", "aarch64"])
def test_other_architectures_install_no_cxx_compiler(tmp_path: Path, arch: str) -> None:
    result, log = _run(tmp_path, arch=arch, missing_tool="c++")
    assert result.returncode == 0, result.stderr
    assert not {"g++", "gcc-c++"} & set(_first_package_set(log))


@pytest.mark.parametrize("arch, flags", [("ppc64le", "1 1"), ("x86_64", "unset unset")])
def test_sync_uses_system_crypto_for_power(tmp_path: Path, arch: str, flags: str) -> None:
    just = shutil.which("just")
    if just is None:
        pytest.skip("just is required to exercise the sync recipe")
    _stub(tmp_path / "uname", f"echo {arch}\n")
    _stub(
        tmp_path / "uv",
        'printf "%s %s %s\\n" "$*" "${GRPC_PYTHON_BUILD_SYSTEM_OPENSSL-unset}" '
        '"${GRPC_PYTHON_BUILD_SYSTEM_ZLIB-unset}"\n',
    )
    env = dict(os.environ, PATH=f"{tmp_path}:{os.environ['PATH']}")
    for name in ("GRPC_PYTHON_BUILD_SYSTEM_OPENSSL", "GRPC_PYTHON_BUILD_SYSTEM_ZLIB"):
        env.pop(name, None)
    result = subprocess.run(
        [just, "--justfile", str(_ROOT / "justfile"), "sync"],
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == f"sync --locked {flags}"


def test_archive_checksum_failure_cannot_install_a_binary(tmp_path: Path) -> None:
    bindir = tmp_path / "bin"
    bindir.mkdir()
    _stub(bindir / "curl", 'while [[ "$1" != --output ]]; do shift; done\necho bad > "$2"\n')
    marker = tmp_path / "extracted"
    _stub(bindir / "tar", f'touch "{marker}"\n')
    result = subprocess.run(
        [
            "bash",
            "-euo",
            "pipefail",
            "-c",
            'source "$1"; dev_bin="$2"; '
            'dev_install_archive tool https://example.test/tool "$3" tool',
            "test",
            str(_LIBRARY),
            str(bindir),
            "0" * 64,
        ],
        env={**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}"},
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode != 0
    assert not marker.exists()
    assert not (bindir / "tool").exists()


def test_setup_pins_match_ci_and_hooks() -> None:
    source = _LIBRARY.read_text()
    ci = (_ROOT / ".github/workflows/ci.yml").read_text()
    hooks = (_ROOT / ".pre-commit-config.yaml").read_text()
    body_scan = (_ROOT / ".github/workflows/pr-body-scan.yml").read_text()
    for version in ("v3.13.1", "v3.21.0", "0.11.0", "0.4.3"):
        assert version in source and version in ci
    assert "v1.7.12" in source and "v1.7.12" in hooks
    assert "8.30.1" in source and "8.30.1" in body_scan


def test_installed_go_tool_is_reused(tmp_path: Path) -> None:
    bindir = tmp_path / "bin"
    bindir.mkdir()
    selected = bindir / "tool"
    selected.touch()
    selected.chmod(0o755)
    _stub(bindir / "go", '[[ "$1" == version ]]\necho "mod example.test/tool v1.2.3"\n')
    result = subprocess.run(
        [
            "bash",
            "-euo",
            "pipefail",
            "-c",
            'source "$1"; dev_install_go_tool tool example.test/tool v1.2.3',
            "test",
            str(_LIBRARY),
        ],
        env={**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}"},
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_helm_rebuilds_matching_version_without_release_flags(tmp_path: Path) -> None:
    bindir = tmp_path / "bin"
    bindir.mkdir()
    _stub(bindir / "helm", "exit 0\n")
    metadata = tmp_path / "metadata"
    metadata.write_text("mod helm.sh/helm/v3 v3.21.0\n")
    _stub(
        bindir / "go",
        "\n".join(
            [
                'if [[ "$*" == "env GOVERSION" ]]; then echo go1.27.5; exit; fi',
                'if [[ "$1" == version ]]; then cat "$TEST_METADATA"; exit; fi',
                '[[ "$1" == install && "$2" == -ldflags ]]',
                'printf "%s\\n" "$3" > "$TEST_METADATA"',
            ]
        ),
    )
    result = subprocess.run(
        [
            "bash",
            "-euo",
            "pipefail",
            "-c",
            'source "$1"; dev_bin="$2"; dev_install_helm',
            "test",
            str(_LIBRARY),
            str(bindir),
        ],
        env={
            **os.environ,
            "PATH": f"{bindir}:{os.environ['PATH']}",
            "TEST_METADATA": str(metadata),
        },
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    flags = metadata.read_text()
    assert "internal/version.version=v3.21.0" in flags
    for package in ("pkg/lint/rules", "pkg/chartutil"):
        assert f"{package}.k8sVersionMajor=1" in flags
        assert f"{package}.k8sVersionMinor=35" in flags


@pytest.mark.parametrize(
    ("private", "ambient", "expected"),
    [
        ("v3.13.1", "v3.14.1", 7),
        (None, "v3.13.1", 7),
        (None, "v3.14.1", 1),
        (None, None, 1),
        ("v3.14.1", "v3.13.1", 1),
        ("nonexecutable", "v3.13.1", 1),
        ("dangling", "v3.13.1", 1),
        ("broken", "v3.13.1", 1),
        ("bad-status", "v3.13.1", 1),
        (None, "bad-status", 1),
    ],
)
def test_shfmt_selection_and_forwarding(
    tmp_path: Path, private: str | None, ambient: str | None, expected: int
) -> None:
    import shutil

    root = tmp_path / "checkout with spaces"
    scripts = root / "scripts"
    scripts.mkdir(parents=True)
    shutil.copy2(_ROOT / "scripts/shfmt.sh", scripts / "shfmt.sh")
    bindir = tmp_path / "ambient"
    bindir.mkdir()
    (bindir / "bash").symlink_to("/bin/bash")
    for path, version in [
        (root / "build/dev-tools/bin/shfmt", private),
        (bindir / "shfmt", ambient),
    ]:
        if version is None:
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        if version == "dangling":
            path.symlink_to("absent")
        else:
            _stub(
                path,
                f'if [[ "$1" == --version ]]; then echo {version}; exit; fi\n'
                'printf "%s\\n" "$@"\nexit 7\n',
            )
            if version == "nonexecutable":
                path.chmod(0o644)
            elif version == "broken":
                _stub(path, "exit 9\n")
            elif version == "bad-status":
                _stub(path, "echo v3.13.1\nexit 9\n")
    result = subprocess.run(
        [str(scripts / "shfmt.sh"), "argument with spaces", "-d"],
        env={**os.environ, "PATH": str(bindir)},
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == expected, result.stderr
    if expected == 7:
        assert result.stdout.splitlines() == ["argument with spaces", "-d"]
    else:
        assert "run just setup" in result.stderr


@pytest.mark.parametrize(
    "initial,failure",
    [
        (None, ""),
        ("v3.14.1", ""),
        ("bad-status", ""),
        (None, "go"),
        (None, "version"),
        (None, "status"),
    ],
)
def test_private_shfmt_install_preserves_host_and_reuses_exact_pin(
    tmp_path: Path, initial: str | None, failure: str
) -> None:
    shared = tmp_path / "user-bin"
    system = tmp_path / "system-bin"
    private = tmp_path / "checkout with spaces/build/dev-tools/bin"
    for path in (shared, system, private):
        path.mkdir(parents=True)
    _stub(system / "shfmt", "echo v3.14.1\n")
    original = (system / "shfmt").read_bytes()
    if initial:
        _stub(
            private / "shfmt",
            "echo v3.13.1\nexit 9\n" if initial == "bad-status" else f"echo {initial}\n",
        )
    log = tmp_path / "go.log"
    _stub(
        system / "go",
        """
if [[ "$*" == "env GOVERSION" ]]; then echo go1.27.5; exit; fi
[[ "$*" == 'install mvdan.cc/sh/v3/cmd/shfmt@v3.13.1' ]]
echo install >> "$TEST_LOG"
[[ "$TEST_FAILURE" != go ]] || exit 17
version=v3.13.1
[[ "$TEST_FAILURE" != version ]] || version=v3.14.1
printf '#!/bin/bash\necho %s\n' "$version" > "$GOBIN/shfmt"
[[ "$TEST_FAILURE" != status ]] || printf 'exit 9\n' >> "$GOBIN/shfmt"
chmod +x "$GOBIN/shfmt"
""",
    )
    result = subprocess.run(
        [
            "bash",
            "-euo",
            "pipefail",
            "-c",
            'source "$1"; dev_install_shfmt "$2"; dev_install_shfmt "$2"; command -v shfmt',
            "test",
            str(_LIBRARY),
            str(private),
        ],
        env={
            **os.environ,
            "PATH": f"{shared}:{system}:/usr/bin:/bin",
            "TEST_LOG": str(log),
            "TEST_FAILURE": failure,
        },
        text=True,
        capture_output=True,
        check=False,
    )
    assert (system / "shfmt").read_bytes() == original
    assert not (shared / "shfmt").exists()
    if failure:
        assert result.returncode != 0
    else:
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == str(system / "shfmt")
        assert (
            subprocess.check_output([str(private / "shfmt"), "--version"], text=True).strip()
            == "v3.13.1"
        )
        assert log.read_text().splitlines() == ["install"]


def test_lint_shell_dispatches_both_formatter_invocations(tmp_path: Path) -> None:
    import shutil

    just = shutil.which("just")
    assert just is not None
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    shutil.copy2(_ROOT / "scripts/shfmt.sh", scripts / "shfmt.sh")
    shutil.copy2(_ROOT / "justfile", tmp_path / "justfile")
    private = tmp_path / "build/dev-tools/bin"
    private.mkdir(parents=True)
    log = tmp_path / "calls"
    _stub(
        private / "shfmt",
        'if [[ "$1" == --version ]]; then echo v3.13.1; exit; fi\n'
        'printf "%s\\n" "$*" >> "$TEST_LOG"\n',
    )
    ambient = tmp_path / "ambient"
    ambient.mkdir()
    _stub(ambient / "shfmt", "exit 99\n")
    _stub(ambient / "shellcheck", "exit 0\n")
    result = subprocess.run(
        [just, "--justfile", str(tmp_path / "justfile"), "lint-shell"],
        env={**os.environ, "PATH": f"{ambient}:{os.environ['PATH']}", "TEST_LOG": str(log)},
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    calls = log.read_text().splitlines()
    assert len(calls) == 2
    assert calls[0].startswith("-f scripts deploy/compose ")
    assert calls[1].startswith("-i 2 -d scripts deploy/compose ")


_GO_COMPILER_STUB = r"""
printf 'go %s %s %s\n' "$0" "${GOTOOLCHAIN-unset}" "$*" >> "$TEST_LOG"
if [[ "$*" == 'env GOVERSION' ]]; then
  [[ "$TEST_FAILURE" != compiler ]] || exit 17
  echo go1.27.5; exit
fi
if [[ "$1" == version ]]; then cat "$3.metadata"; exit; fi
[[ "$1" == install ]]
[[ "$TEST_FAILURE" != build ]] || exit 17
module="${!#}"
case "$module" in
  *shfmt*) tool=shfmt; version=v3.13.1 ;;
  *actionlint*) tool=actionlint; version=v1.7.12 ;;
  *helm*) tool=helm; version=v3.21.0 ;;
  *gitleaks*) tool=gitleaks; version=v8.30.1 ;;
esac
[[ "$TEST_FAILURE" != "$tool" ]] || exit 17
printf '#!/bin/sh\necho %s\n' "$version" > "$GOBIN/$tool"
chmod +x "$GOBIN/$tool"
printf '%s\n' "$version ${3-}" > "$GOBIN/$tool.metadata"
"""

_GO_HOST_STUB = r"""
if [[ "$*" == 'env GOVERSION' ]]; then
  [[ "$TEST_VERSION" != missing ]]
  echo "$TEST_VERSION"; exit
fi
if [[ "$1" == version ]]; then
  [[ "${GOTOOLCHAIN-}" == local && "$TEST_VERSION" != broken ]] || exit 17
  cat "$3.metadata"; exit
fi
exec "$TEST_COMPILER" "$@"
"""


def _go_group(
    tmp_path: Path,
    *,
    version: str = "go1.19.8",
    arch: str = "x86_64",
    failure: str = "",
    installed: tuple[str, ...] = (),
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    """Fake external transports/compilers while executing the real build group."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    temporary = tmp_path / "temporary"
    temporary.mkdir()
    log = tmp_path / "calls"
    compiler = tmp_path / "compiler"
    _stub(
        compiler,
        _GO_COMPILER_STUB,
    )
    _stub(
        bindir / "go",
        _GO_HOST_STUB,
    )
    _stub(
        bindir / "curl",
        r"""
printf 'curl %s\n' "$*" >> "$TEST_LOG"
[[ "$TEST_FAILURE" != download ]] || exit 17
while [[ "$1" != --output ]]; do shift; done
printf archive > "$2"
""",
    )
    _stub(
        bindir / "sha256sum",
        'cat >> "$TEST_LOG"\necho checksum >> "$TEST_LOG"\n[[ "$TEST_FAILURE" != checksum ]]\n',
    )
    _stub(
        bindir / "tar",
        r"""
echo extract >> "$TEST_LOG"
[[ "$TEST_FAILURE" != extract ]] || exit 17
while [[ "$1" != -C ]]; do shift; done
mkdir -p "$2/go/bin"
cp "$TEST_COMPILER" "$2/go/bin/go"
""",
    )
    if failure == "temporary":
        _stub(bindir / "mktemp", "exit 17\n")
    for tool in installed:
        destination = tmp_path / "private" if tool == "shfmt" else bindir
        destination.mkdir(exist_ok=True)
        pin = {
            "shfmt": "v3.13.1",
            "actionlint": "v1.7.12",
            "helm": "v3.21.0",
            "gitleaks": "v8.30.1",
        }[tool]
        _stub(destination / tool, f"echo {pin}\n")
        flags = ""
        if tool == "helm":
            flags = "-X helm.sh/helm/v3/internal/version.version=v3.21.0"
            for package in ("pkg/lint/rules", "pkg/chartutil"):
                flags += f" -X helm.sh/helm/v3/{package}.k8sVersionMajor=1"
                flags += f" -X helm.sh/helm/v3/{package}.k8sVersionMinor=35"
        (destination / f"{tool}.metadata").write_text(f"{pin} {flags}\n")
    env = {
        **os.environ,
        "PATH": f"{bindir}:{os.environ['PATH']}",
        "TMPDIR": str(temporary),
        "TEST_LOG": str(log),
        "TEST_COMPILER": str(compiler),
        "TEST_VERSION": version,
        "TEST_FAILURE": failure,
        "GOTOOLCHAIN": "go1.26.3",
    }
    original_go = (bindir / "go").read_bytes()
    result = subprocess.run(
        [
            "bash",
            "-euo",
            "pipefail",
            "-c",
            'source "$1"; dev_bin="$2"; host_arch="$4"; '
            'before_path="$PATH"; before_root="${GOROOT-unset}"; '
            'dev_install_go_tools "$3"; '
            '[[ "$PATH" == "$before_path" && "${GOROOT-unset}" == "$before_root" ]]; '
            "echo complete",
            "test",
            str(_LIBRARY),
            str(bindir),
            str(tmp_path / "private"),
            arch,
        ],
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert (bindir / "go").read_bytes() == original_go
    return result, log.read_text().splitlines() if log.exists() else []


@pytest.mark.parametrize(
    "version",
    ["missing", "go1.19.8", "go1.20.14", "go1.20.14-vendor", "go1.27.5broken", "unparseable"],
)
def test_old_or_missing_go_uses_one_temporary_compiler(tmp_path: Path, version: str) -> None:
    result, calls = _go_group(tmp_path, version=version)
    assert result.returncode == 0, result.stderr
    assert sum(line.startswith("curl ") for line in calls) == 1
    assert calls.index("checksum") < calls.index("extract")
    installs = [line for line in calls if " install " in line]
    assert len(installs) == 4
    assert len({line.split(" auto ")[0] for line in installs}) == 1
    assert not list((tmp_path / "temporary").iterdir())


@pytest.mark.parametrize(
    "version",
    [
        "go1.21.0",
        "go1.27.5",
        "go1.27.5-custom",
        "go1.25.9 (Red Hat 1.25.9-1.el9_7) X:strictfipsruntime",
    ],
)
def test_compatible_go_builds_without_archive(tmp_path: Path, version: str) -> None:
    result, calls = _go_group(tmp_path, version=version, failure="download")
    assert result.returncode == 0, result.stderr
    assert not any(line.startswith("curl ") for line in calls)
    assert len([line for line in calls if " install " in line]) == 4
    assert not list((tmp_path / "temporary").iterdir())


@pytest.mark.parametrize(
    "failure", ["temporary", "download", "checksum", "extract", "compiler", "build"]
)
def test_temporary_go_failure_is_actionable_and_cleans_up(tmp_path: Path, failure: str) -> None:
    result, calls = _go_group(tmp_path, failure=failure)
    assert result.returncode != 0
    assert "just setup" in result.stderr
    assert "complete" not in result.stdout
    assert not list((tmp_path / "temporary").iterdir())
    if failure in ("download", "checksum"):
        assert "extract" not in calls
    if failure != "build":
        assert not any(" install " in line for line in calls)


@pytest.mark.parametrize(
    "arch,archive", [("x86_64", "amd64"), ("aarch64", "arm64"), ("ppc64le", "ppc64le")]
)
def test_temporary_go_archive_is_native(tmp_path: Path, arch: str, archive: str) -> None:
    result, calls = _go_group(tmp_path, arch=arch)
    assert result.returncode == 0, result.stderr
    assert any(f"go1.27.5.linux-{archive}.tar.gz" in line for line in calls)


def test_unknown_bootstrap_architecture_fails_before_download(tmp_path: Path) -> None:
    result, calls = _go_group(tmp_path, arch="unknown")
    assert result.returncode != 0
    assert "unknown" in result.stderr and "just setup" in result.stderr
    assert not any(line.startswith("curl ") for line in calls)


def test_matching_tools_need_no_compiler_download(tmp_path: Path) -> None:
    result, calls = _go_group(
        tmp_path, version="go1.19.8", installed=("shfmt", "actionlint", "helm", "gitleaks")
    )
    assert result.returncode == 0, result.stderr
    assert not any(line.startswith("curl ") or " install " in line for line in calls)


def test_matching_shfmt_does_not_hide_a_sibling_build(tmp_path: Path) -> None:
    result, calls = _go_group(tmp_path, installed=("shfmt", "helm", "gitleaks"))
    assert result.returncode == 0, result.stderr
    installs = [line for line in calls if " install " in line]
    assert len(installs) == 1 and "actionlint" in installs[0]
    assert not list((tmp_path / "temporary").iterdir())


def test_later_build_failure_removes_shared_compiler(tmp_path: Path) -> None:
    result, calls = _go_group(tmp_path, failure="gitleaks")
    assert result.returncode != 0
    assert len([line for line in calls if " install " in line]) == 4
    assert not list((tmp_path / "temporary").iterdir())


def test_missing_go_retains_existing_distro_dependency(tmp_path: Path) -> None:
    result, log = _run(tmp_path, missing_tool="go")
    assert result.returncode == 0, result.stderr
    assert "golang-go" in _first_package_set(log)


def test_selected_compiler_rechecks_unreadable_installed_metadata(tmp_path: Path) -> None:
    result, calls = _go_group(
        tmp_path, version="broken", installed=("shfmt", "actionlint", "helm", "gitleaks")
    )
    assert result.returncode == 0, result.stderr
    assert sum(line.startswith("curl ") for line in calls) == 1
    assert not any(" install " in line for line in calls)
    assert not list((tmp_path / "temporary").iterdir())
