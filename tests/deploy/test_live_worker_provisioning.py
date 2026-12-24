"""Structural proofs for the fixed live-worker host provisioning contract."""

from __future__ import annotations

import contextlib
import os
import re
import shlex
import socket
import stat
import subprocess
from pathlib import Path
from typing import Any, cast

import pytest
import yaml
from jinja2 import Environment, StrictUndefined

ROOT = Path(__file__).resolve().parents[2]
SYSTEMD = ROOT / "deploy" / "systemd"
ROLE = ROOT / "deploy" / "ansible" / "roles" / "live_vm_host"
INSTALLER = SYSTEMD / "install-live-worker-lifecycle.sh"
MAIN_TASKS = ROLE / "tasks" / "main.yml"
VERIFY_TASKS = ROLE / "tasks" / "verify.yml"
DEFAULTS = ROLE / "defaults" / "main.yml"
AUTHORITY_LIBVIRT_CONFIG = SYSTEMD / "libvirtd-external-boot-authority.conf"
AUTHORITY_ENV = SYSTEMD / "provider-authority.env.example"
AUTHORITY_SERVICE = SYSTEMD / "system" / "kdive-external-boot-authority.service"
AUTHORITY_TEARDOWN = ROOT / "deploy" / "ansible" / "playbooks" / "authority_host_teardown.yml"
AUTHORITY_PROOF = ROOT / "scripts" / "operations" / "prove-external-boot-authority-host.sh"
AUTHORITY_PREFLIGHT = ROLE / "tasks" / "authority_preflight.yml"
AUTHORITY_ENV_TEMPLATE = ROLE / "templates" / "provider-authority.env.j2"
AUTHORITY_SERVICE_TEMPLATE = ROLE / "templates" / "external-boot-authority.service.j2"
RUNNER_PLAY = ROOT / "deploy" / "ansible" / "playbooks" / "runner.yml"
LOCAL_PLAY = ROOT / "deploy" / "ansible" / "playbooks" / "local-libvirt-host.yml"
PROVIDER_AUTHORITY = ROLE.parent / "provider_authority_host"
LOCAL_WORKER = ROLE.parent / "local_worker_host"


def _text(path: Path) -> str:
    text = path.read_text(encoding="utf-8")
    if path == MAIN_TASKS:
        # Inspect the runner's ordered task composition, including the extracted role.
        def expand_worker_import(match: re.Match[str]) -> str:
            task = yaml.safe_load(match.group())[0]
            imported = LOCAL_WORKER / "tasks" / task["ansible.builtin.import_role"]["tasks_from"]
            return imported.read_text(encoding="utf-8").removeprefix("---\n")

        text = re.sub(
            r"(?m)^- name: Import reusable [^\n]+\n(?:^(?!- name:).+\n)*",
            expand_worker_import,
            text,
        )

        # Inline the credential installation files at the call sites main.yml imports them.
        def expand_task_import(match: re.Match[str]) -> str:
            imported = ROLE / "tasks" / match.group(1)
            return imported.read_text(encoding="utf-8").removeprefix("---\n")

        text = re.sub(
            r"(?m)^- name: Import the [^\n]+\n  ansible\.builtin\.import_tasks: (\S+)\n",
            expand_task_import,
            text,
        )
        # Follow the shared endpoint task at the same call site the runner executes it.
        shared = PROVIDER_AUTHORITY / "tasks/libvirt.yml"
        start = text.find("- name: Consume the shared private authority libvirt endpoint tasks")
        if start >= 0:
            end = text.index("- name: Start the external-boot authority service", start)
            expanded = shared.read_text(encoding="utf-8").removeprefix("---\n")
            expanded = expanded.replace("provider_authority_host_", "live_vm_host_authority_")
            text = text[:start] + expanded + "\n" + text[end:]
    elif path == DEFAULTS:
        text += "\n" + (LOCAL_WORKER / "defaults/main.yml").read_text(
            encoding="utf-8"
        ).removeprefix("---\n")
    return text


def _yaml(path: Path) -> dict[str, object]:
    document: object = yaml.safe_load(_text(path))
    if not isinstance(document, dict):
        raise TypeError(f"expected YAML mapping in {path}")
    return cast(dict[str, object], document)


def test_remote_play_owns_authority_and_firewall_before_service_start() -> None:
    plays = yaml.safe_load(_text(ROOT / "deploy/ansible/site.yml"))
    authority = [
        play
        for play in plays
        if any(
            (role.get("role") if isinstance(role, dict) else role) == "provider_authority_host"
            for role in play.get("roles", [])
        )
    ]
    assert len(authority) == 1, "production remote hosts need the authority owner"
    assert authority[0]["hosts"] == "remote_libvirt_hosts"
    tasks = _text(PROVIDER_AUTHORITY / "tasks/main.yml")
    assert tasks.index("prepare.yml") < tasks.index("name: gdbstub_acl")
    assert tasks.index("name: gdbstub_acl") < tasks.index("install.yml")
    assert plays[0]["pre_tasks"], "partial authority input must fail before host mutation"
    prepare = yaml.safe_load(_text(PROVIDER_AUTHORITY / "tasks/prepare.yml"))
    quiesce = next(task for task in prepare if "ansible.builtin.systemd_service" in task)
    assert quiesce["ansible.builtin.systemd_service"]["state"] == "stopped"
    condition = Environment(undefined=StrictUndefined).compile_expression(quiesce["when"][1])
    previous = {"source": "192.0.2.0/24", "port": 18443}
    for current, pending, enabled, expected in (
        (previous, None, True, False),
        (previous, previous, True, True),
        (previous | {"port": 18444}, None, True, True),
        (previous | {"source": "198.51.100.0/24"}, None, True, True),
        (None, None, True, True),
        (None, None, False, True),
    ):
        assert (
            condition(
                provider_authority_host_enabled=enabled,
                gdbstub_acl_authority_targets={
                    "previous": previous,
                    "pending": pending,
                    "current": current,
                },
            )
            is expected
        )


def test_provider_authority_defaults_expose_no_listener() -> None:
    path = PROVIDER_AUTHORITY / "defaults/main.yml"
    assert path.is_file(), "production authority defaults are missing"
    defaults = _yaml(path)
    assert defaults["provider_authority_host_enabled"] is False
    assert defaults["provider_authority_host_network_address"] == ""
    assert defaults["provider_authority_host_network_port"] is None


def test_provider_authority_environment_retracts_only_network_configuration() -> None:
    path = PROVIDER_AUTHORITY / "templates/environment.j2"
    assert path.is_file(), "production authority environment is missing"
    template = Environment(undefined=StrictUndefined).from_string(_text(path))
    values = dict(
        provider_authority_host_instance="authority-test",
        provider_authority_host_uid=991,
        provider_authority_host_gid=992,
        provider_authority_host_client_gid=993,
        provider_authority_host_network_address="127.0.0.1",
        provider_authority_host_network_port=18443,
        provider_authority_host_denied_identities=["operator", "observer"],
        provider_authority_host_fault_proof_enabled=False,
    )
    enabled = template.render(**values)
    assert "KDIVE_EXTERNAL_BOOT_AUTHORITY_NETWORK_ADDRESS=127.0.0.1\n" in enabled
    assert "KDIVE_EXTERNAL_BOOT_AUTHORITY_NETWORK_PORT=18443\n" in enabled
    assert "KDIVE_EXTERNAL_BOOT_AUTHORITY_DENIED_IDENTITIES=operator,observer\n" in enabled
    assert template.render(**values) == enabled
    disabled = template.render(
        **(
            values
            | {
                "provider_authority_host_network_address": "",
                "provider_authority_host_network_port": None,
            }
        )
    )
    assert "NETWORK_" not in disabled
    assert "REQUEST_SOCKET=/run/kdive/provider-authority/request/authority.sock" in disabled
    # pragma: allowlist nextline secret -- fixed socket path, not a credential
    assert "PROVIDER_SOCKET=/run/kdive/provider-authority/libvirt/libvirt-sock" in disabled
    assert "KDIVE_EXTERNAL_BOOT_AUTHORITY_REMOTE_MODULE_ENABLED=false" in disabled
    assert "REMOTE_MODULE_ARCHITECTURES" not in disabled
    assert "REMOTE_LIBVIRT_STORAGE_POOL" not in disabled
    assert "PROOF_SOCKET" not in disabled
    proof = template.render(**(values | {"provider_authority_host_fault_proof_enabled": True}))
    assert (
        "KDIVE_EXTERNAL_BOOT_AUTHORITY_PROOF_SOCKET="
        "/run/kdive/provider-authority/proof-control/control.sock\n" in proof
    )
    drift = template.render(**(values | {"provider_authority_host_network_port": 18444}))
    assert "NETWORK_PORT=18444" in drift
    assert "NETWORK_PORT=18443" not in drift


def test_provider_authority_reuses_service_confinement_and_rechecks_drift() -> None:
    path = PROVIDER_AUTHORITY / "tasks/install.yml"
    assert path.is_file(), "production authority installation is missing"
    tasks = _text(path)
    assert "kdive-external-boot-authority.service" in tasks
    assert "--locked" in tasks
    assert "--no-editable" in tasks
    assert "Restart provider authority after deployed changes" in tasks
    assert "check-external-boot-authority-host" in tasks
    service = _text(AUTHORITY_SERVICE)
    assert "RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6" in service
    assert "NoNewPrivileges=yes" in service
    assert "User=kdive-provider-authority" in service
    assert "ReadWritePaths=/run/kdive/provider-authority/request" in service
    assert "ReadWritePaths=/var/lib/kdive/provider-authority/journal" in service
    assert "remote-module-preparations" not in service
    defaults = yaml.safe_load(_text(PROVIDER_AUTHORITY / "defaults/main.yml"))
    assert all(
        "e2fsprogs" in packages
        for packages in defaults["provider_authority_host_packages"].values()
    )


def test_provider_authority_disable_retains_journal_evidence() -> None:
    path = PROVIDER_AUTHORITY / "tasks/disable.yml"
    assert path.is_file(), "production authority cleanup is missing"
    tasks = _text(path)
    assert "state: stopped" in tasks
    assert "enabled: false" in tasks
    assert "state: absent" in tasks
    assert "/etc/kdive/provider-authority.env" in tasks
    assert "/etc/kdive/credentials/provider-authority" in tasks
    assert "/var/lib/kdive/provider-authority/journal" not in tasks


def test_provider_authority_owns_ansible_temporary_directories() -> None:
    tasks = yaml.safe_load(_text(PROVIDER_AUTHORITY / "tasks/install.yml"))
    inspection = next(
        task for task in tasks if task.get("register") == "provider_authority_host_paths"
    )
    creation = next(
        task for task in tasks if task["name"] == "Create private authority directories"
    )
    for path in (
        "/var/lib/kdive/provider-authority/.ansible",
        "/var/lib/kdive/provider-authority/.ansible/tmp",
    ):
        assert path in inspection["loop"], "temporary paths need the existing symlink refusal"
        assert {"path": path} in creation["loop"]
    policy = creation["ansible.builtin.file"]
    assert policy["owner"] == "kdive-provider-authority"
    assert policy["group"] == "{{ item.group | default('kdive-provider-authority') }}"
    assert policy["mode"] == "{{ item.mode | default('0700') }}"
    first_user_tasks = next(
        task for task in tasks if task.get("ansible.builtin.import_tasks") == "libvirt.yml"
    )
    assert tasks.index(creation) < tasks.index(first_user_tasks)
    cleanup = yaml.safe_load(_text(PROVIDER_AUTHORITY / "tasks/disable.yml"))
    removal = next(
        task for task in cleanup if task.get("register") == "provider_authority_host_removed"
    )
    assert "/var/lib/kdive/provider-authority/.ansible" in removal["loop"]


def test_provider_authority_failed_convergence_stops_the_service() -> None:
    tasks = yaml.safe_load(_text(PROVIDER_AUTHORITY / "tasks/main.yml"))
    convergence = next(
        task for task in tasks if task["name"] == "Converge the production authority"
    )
    rescue = convergence["rescue"]
    block = convergence["block"]
    firewall = next(i for i, task in enumerate(block) if "ansible.builtin.include_role" in task)
    assert block[firewall]["ansible.builtin.include_role"]["name"] == "gdbstub_acl"
    assert (
        block[firewall - 1]["ansible.builtin.set_fact"]["provider_authority_host_failure_phase"]
        == "Protected-port firewall convergence"
    )
    assert (
        "Disabled provider authority cleanup"
        in block[firewall + 1]["ansible.builtin.set_fact"]["provider_authority_host_failure_phase"]
    )
    assert any(
        task.get("ansible.builtin.systemd_service", {}).get("state") == "stopped" for task in rescue
    )
    assert rescue[-1].get("ansible.builtin.fail"), (
        "failed readiness must remain a failed deployment"
    )


def test_provider_authority_rechecks_the_installed_environment_despite_revision_match() -> None:
    tasks = yaml.safe_load(_text(PROVIDER_AUTHORITY / "tasks/install.yml"))
    install = next(task for task in tasks if "frozen dependency lock" in task["name"])
    assert "when" not in install, "a matching revision cannot hide a removed or drifted venv"


def test_project_venv_sync_repairs_drift_without_checkout_change() -> None:
    tasks = yaml.safe_load(_text(MAIN_TASKS))
    sync = next(task for task in tasks if task["name"].startswith("Build the venv"))

    assert "when" not in sync, "an unchanged checkout cannot prove that the venv converged"
    assert sync["register"] == "live_vm_host_project_sync"
    assert sync["changed_when"] == (
        "live_vm_host_project_sync.stderr is search("
        "'(?m)^(Installed|Uninstalled|Creating virtual environment) ')"
    )


def test_runner_venv_sync_pins_grpc_system_openssl_and_zlib() -> None:
    """The runner-owned venv sync also builds grpcio from source on ppc64le (#2666).

    The exported ``GRPC_PYTHON_BUILD_SYSTEM_OPENSSL``/``_ZLIB`` an interactive operator sets
    never reaches an unattended Ansible task; the flags must be set on the task itself. Inert
    (unset) on an arch where grpcio installs from a wheel, so setting them unconditionally is
    safe.
    """
    tasks = yaml.safe_load(_text(MAIN_TASKS))
    sync = next(task for task in tasks if task["name"].startswith("Build the venv"))
    assert sync["environment"] == {
        "GRPC_PYTHON_BUILD_SYSTEM_OPENSSL": "1",
        "GRPC_PYTHON_BUILD_SYSTEM_ZLIB": "1",
    }


def test_witness_venv_install_pins_grpc_system_openssl_and_zlib() -> None:
    """The root-owned lifecycle witness venv install populates root's `uv` cache from empty.

    This is the exact failure the issue reports: grpcio has no ppc64le wheel, its vendored
    BoringSSL has no ppc64le target, and root's `uv` cache carries none of an operator's
    exported flags (#2666).
    """
    tasks = yaml.safe_load(_text(MAIN_TASKS))
    install = next(
        task for task in tasks if task["name"] == "Install KDIVE into the lifecycle witness venv"
    )
    assert install["environment"] == {
        "UV_PROJECT_ENVIRONMENT": "/opt/kdive-live-worker-lifecycle/.venv",
        "GRPC_PYTHON_BUILD_SYSTEM_OPENSSL": "1",
        "GRPC_PYTHON_BUILD_SYSTEM_ZLIB": "1",
    }


def test_authority_venv_install_pins_grpc_system_openssl_and_zlib() -> None:
    """The optional external-boot authority venv, embedded in this role, installs the full
    project (`{{ live_vm_venv }}`) via `uv pip install` -- the same grpcio source-build gap on
    ppc64le as every other site (#2666); found during self-review, not in the original site list.
    """
    tasks = yaml.safe_load(_text(MAIN_TASKS))
    install = next(
        task for task in tasks if task["name"] == "Install KDIVE into the authority venv"
    )
    assert install["environment"] == {
        "GRPC_PYTHON_BUILD_SYSTEM_OPENSSL": "1",
        "GRPC_PYTHON_BUILD_SYSTEM_ZLIB": "1",
    }


def test_provider_authority_install_pins_grpc_system_openssl_and_zlib() -> None:
    """The provider-authority root `uv sync` shares the same root cause and fix (#2666, #2666
    triage: operator-approved in scope as the same root cause)."""
    tasks = yaml.safe_load(_text(PROVIDER_AUTHORITY / "tasks/install.yml"))
    install = next(task for task in tasks if "frozen dependency lock" in task["name"])
    assert install["environment"] == {
        "UV_PROJECT_ENVIRONMENT": "/opt/kdive-provider-authority/.venv",
        "UV_PYTHON_DOWNLOADS": "never",
        "GRPC_PYTHON_BUILD_SYSTEM_OPENSSL": "1",
        "GRPC_PYTHON_BUILD_SYSTEM_ZLIB": "1",
    }


def test_production_identity_preflight_does_not_inherit_become_root_or_create_placeholders() -> (
    None
):
    tasks = yaml.safe_load(_text(PROVIDER_AUTHORITY / "tasks/preflight.yml"))
    gather = next(task for task in tasks if "ansible.builtin.setup" in task)
    assert gather["become"] is False
    assert "ansible_user_id" in gather["ansible.builtin.setup"]["filter"]
    installation = yaml.safe_load(_text(PROVIDER_AUTHORITY / "tasks/install.yml"))
    assert [
        task["ansible.builtin.user"]["name"]
        for task in installation
        if "ansible.builtin.user" in task
    ] == ["kdive-provider-authority"]


def test_provider_authority_firewall_harness_runs_input_and_drift_contracts() -> None:
    harness = _text(ROOT / "deploy/ansible/tests/run-gdbstub-acl-prune.sh")
    assert "provider_authority_preflight" in harness
    assert "authority_firewall" in harness


def test_selected_authority_roles_do_not_read_injected_top_level_facts() -> None:
    for role, filename in (
        ("provider_authority_host", "preflight.yml"),
        ("provider_authority_host", "install.yml"),
        ("gdbstub_acl", "authority_validate.yml"),
        ("gdbstub_acl", "authority_rules.yml"),
        ("gdbstub_acl", "main.yml"),
    ):
        tasks = yaml.safe_load(_text(ROLE.parent / role / "tasks" / filename))
        # setup's filter names the fact to gather, not an injected-variable read.
        reads = [task for task in tasks if "ansible.builtin.setup" not in task]
        assert not re.search(r"\bansible_(user_id|os_family)\b", yaml.safe_dump(reads)), (
            f"{role}/{filename} must consume gathered ansible_facts directly"
        )


def test_fixed_slot_accounts_and_groups_are_declared() -> None:
    defaults = _yaml(DEFAULTS)
    assert defaults["live_vm_host_worker_accounts"] == [
        f"kdive-worker-{slot}" for slot in range(1, 9)
    ]
    assert defaults["live_vm_host_worker_control_group"] == "kdive-live-control"
    assert defaults["live_vm_host_worker_libvirt_group"] == "kdive-live-libvirt"
    assert defaults["live_vm_host_worker_libvirt_uri"] == (
        "qemu+unix:///session?socket=/run/kdive/live-libvirt/libvirt/libvirt-sock"
    )
    witness_dsn = defaults["live_vm_host_worker_witness_dsn"]
    assert isinstance(witness_dsn, str)
    assert "kdive-witness-member:kdive-witness-local" in witness_dsn


def test_authority_endpoint_is_a_distinct_session() -> None:
    assert AUTHORITY_LIBVIRT_CONFIG.is_file(), "missing authority endpoint configuration"

    defaults = _yaml(DEFAULTS)
    assert defaults["live_vm_host_authority_enabled"] is False
    assert defaults["live_vm_host_authority_local_mutation_enabled"] is False
    assert defaults["live_vm_host_authority_fault_proof_enabled"] is False
    assert defaults["live_vm_host_authority_account"] == "kdive-provider-authority"
    assert defaults["live_vm_host_authority_client_group"] == ("kdive-provider-authority-client")
    assert defaults["live_vm_host_authority_runtime_root"] == ("/run/kdive/provider-authority")
    assert defaults["live_vm_host_authority_libvirt_uri"] == (
        "qemu+unix:///session?socket=/run/kdive/provider-authority/libvirt/libvirt-sock"
    )
    assert defaults["live_vm_host_authority_denied_paths"] == [
        "/opt/kdive-provider-authority",
        "/etc/kdive/credentials/provider-authority",
        "/var/lib/kdive/provider-authority",
        "/var/lib/kdive/provider-authority/journal",
        "/run/kdive/provider-authority",
        "/run/kdive/provider-authority/request",
        "/run/kdive/provider-authority/libvirt",
    ]

    config = _text(AUTHORITY_LIBVIRT_CONFIG)
    assert 'unix_sock_group = "kdive-provider-authority"' in config
    assert 'unix_sock_rw_perms = "0700"' in config
    assert 'unix_sock_dir = "/run/kdive/provider-authority/libvirt"' in config
    assert "kdive-live-libvirt" not in config
    assert "/run/kdive/live-libvirt" not in config

    tasks = _text(MAIN_TASKS)
    verify = _text(VERIFY_TASKS)
    for evidence in (
        "Create the external-boot authority groups",
        "Create the external-boot authority account",
        "Inspect authority protected paths without following links",
        "Create authority protected paths",
        "Install the authority session-libvirt configuration",
        "Install the dormant authority session-libvirtd user unit",
        "Enable the dormant authority session-libvirtd user unit",
        "Start the dormant authority session libvirtd",
    ):
        assert evidence in tasks
    account = tasks[
        tasks.index("- name: Create the external-boot authority account") : tasks.index(
            "- name: Create the reconciler proof group"
        )
    ]
    assert "create_home: false" in account
    reconciler = tasks[
        tasks.index("- name: Create the reconciler denial-proof identity") : tasks.index(
            "- name: Enable linger for the external-boot authority account"
        )
    ]
    assert "home: /opt/kdive" in reconciler
    assert 'groups: ["{{ live_vm_host_authority_client_group }}"]' in tasks
    assert "loginctl enable-linger {{ live_vm_host_authority_account }}" in tasks
    runtime_environment = (
        "Environment=XDG_RUNTIME_DIR=/run/kdive/provider-authority"  # pragma: allowlist secret
    )
    assert runtime_environment in tasks
    assert (
        "ExecStart=/usr/sbin/libvirtd --daemon \\\n"
        "        --config /etc/kdive/libvirtd-external-boot-authority.conf \\\n"
        "        --pid-file /run/kdive/provider-authority/libvirt/libvirtd.pid" in tasks
    )
    for path in (
        "/opt/kdive-provider-authority",
        "/etc/kdive/credentials/provider-authority",
        "/var/lib/kdive/provider-authority/journal",
        "/run/kdive/provider-authority/request",
        "/run/kdive/provider-authority/libvirt",
    ):
        assert path in tasks
        assert path in verify
    assert "Assert the dormant authority endpoint is distinct and reachable" in verify
    assert "Verify the authority session-libvirtd user unit syntax" in verify
    assert "Prove fixed workers cannot traverse authority provider paths" in verify
    assert "Prove the reconciler cannot traverse authority paths" in verify
    assert "cannot access the authority mutation socket" in verify
    assert "cannot read the authority provider config" in verify
    assert "cannot access authority provider objects" in verify
    assert "virsh -c {{ live_vm_host_authority_libvirt_uri }} list" in verify


def test_live_authority_local_mutation_is_closed_and_owner_only() -> None:
    defaults = _yaml(DEFAULTS)
    assert defaults["live_vm_host_authority_recovery_root"] == (
        "/var/lib/kdive/provider-authority/recovery"
    )
    assert defaults["live_vm_host_authority_rootfs_root"] == (
        "/var/lib/kdive/provider-authority/rootfs"
    )
    assert defaults["live_vm_host_authority_console_root"] == (
        "/var/lib/kdive/provider-authority/console"
    )
    assert defaults["live_vm_host_authority_external_boot_capacity_bytes"] is None
    assert defaults["live_vm_host_authority_s3_endpoint_url"] == ""
    assert defaults["live_vm_host_authority_s3_bucket"] == ""
    assert defaults["live_vm_host_authority_s3_credentials_source"] == ""

    preflight = _text(AUTHORITY_PREFLIGHT)
    for value in (
        "live_vm_host_authority_local_mutation_enabled",
        "live_vm_host_authority_external_boot_capacity_bytes",
        "live_vm_host_authority_s3_endpoint_url",
        "live_vm_host_authority_s3_bucket",
        "live_vm_host_authority_s3_region",
        "live_vm_host_authority_s3_credentials_source",
        "live_vm_host_authority_recovery_root",
        "live_vm_host_authority_rootfs_root",
        "live_vm_host_authority_console_root",
    ):
        assert value in preflight
    assert "value['capacity'] is None" in preflight
    assert "endpoint.username" in preflight
    assert "mode in ['0400', '0600']" in preflight

    tasks = _text(MAIN_TASKS)
    assert "Create the owner-only authority recovery root" in tasks
    assert 'mode: "0700"' in tasks
    assert "Install protected authority S3 credentials" in tasks
    assert 'mode: "0400"' in tasks
    assert "Symlink the target-native libguestfs binding into the authority venv" in tasks
    assert "if live_vm_host_authority_local_mutation_enabled else" in tasks
    assert "Create owner-only authority runtime roots" in tasks
    assert "u:{{ live_vm_host_authority_account }}:rwx" not in tasks
    assert "AWS_SHARED_CREDENTIALS_FILE" in tasks

    environment = _text(AUTHORITY_ENV_TEMPLATE)
    assert environment.splitlines()[2] == "LIBGUESTFS_BACKEND=direct"
    assert "KDIVE_LIBVIRT_RECOVERY_ROOT={{ live_vm_host_authority_recovery_root }}" in environment
    assert "KDIVE_LIBVIRT_ROOTFS_ROOT={{ live_vm_host_authority_rootfs_root }}" in environment
    assert "KDIVE_LIBVIRT_CONSOLE_ROOT={{ live_vm_host_authority_console_root }}" in environment
    assert "KDIVE_LIBVIRT_EXTERNAL_BOOT_CAPACITY_BYTES=" in environment
    assert "KDIVE_S3_ENDPOINT_URL={{ live_vm_host_authority_s3_endpoint_url }}" in environment

    service = _text(AUTHORITY_SERVICE_TEMPLATE)
    assert "ProtectSystem=strict" in service
    assert "LoadCredential=s3-credentials:" in service
    assert "Environment=AWS_SHARED_CREDENTIALS_FILE=%d/s3-credentials" in service
    assert "DeviceAllow=/dev/kvm rw" in service
    for path in (
        "live_vm_host_authority_recovery_root",
        "live_vm_host_authority_rootfs_root",
        "live_vm_host_authority_console_root",
    ):
        assert f"ReadWritePaths={{{{ {path} }}}}" in service
    assert "ReadWritePaths=/var/lib/kdive\n" not in service


def test_live_authority_system_installation_precedes_readiness_and_scopes_writes() -> None:
    defaults = _yaml(DEFAULTS)
    assert defaults["live_vm_host_authority_system_manifest_source"] == ""
    assert defaults["live_vm_host_authority_system_local_bases"] == []

    tasks = _text(MAIN_TASKS)
    for name in (
        "Inspect authority System provisioning paths without following links",
        "Create private authority System provisioning paths",
        "Install the canonical authority System manifest",
        "Install owner-only local authority System bases",
    ):
        assert name in tasks
    assert tasks.index("Install the canonical authority System manifest") < tasks.index(
        "Run the one-shot authority readiness probe"
    )

    preflight = _text(AUTHORITY_PREFLIGHT)
    for value in (
        "live_vm_host_authority_system_manifest_source",
        "live_vm_host_authority_system_local_bases",
        "validate_authority_system_provisioning.py",
    ):
        assert value in preflight

    environment = Environment(undefined=StrictUndefined)
    environment.filters["bool"] = bool
    template = environment.from_string(_text(AUTHORITY_SERVICE_TEMPLATE))
    rendered = template.render(
        live_vm_host_authority_account="kdive-provider-authority",
        live_vm_host_authority_environment="/etc/kdive/provider-authority.env",
        live_vm_host_authority_credentials_dir="/etc/kdive/credentials/provider-authority",
        live_vm_host_authority_runtime_install="/opt/kdive-provider-authority",
        live_vm_host_authority_local_mutation_enabled=True,
        live_vm_host_authority_recovery_root="/var/lib/kdive/provider-authority/recovery",
        live_vm_host_authority_rootfs_root="/var/lib/kdive/provider-authority/rootfs",
        live_vm_host_authority_console_root="/var/lib/kdive/provider-authority/console",
        live_vm_host_authority_fault_proof_enabled=False,
        live_vm_host_authority_system_manifest_source="/controller/manifest.json",
        live_vm_host_authority_system_local_bases=[
            {"digest": "a" * 64, "source": "/controller/base"}
        ],
    )
    assert (
        "ReadWritePaths=/var/lib/kdive/provider-authority/system-provisioning/system-operations"
        in rendered
    )
    assert (
        "ReadWritePaths=/var/lib/kdive/provider-authority/system-provisioning/local/state"
        in rendered
    )
    assert (
        "ReadWritePaths=/var/lib/kdive/provider-authority/system-provisioning/local/rootfs/systems"
        in rendered
    )
    assert (
        "ReadWritePaths=/var/lib/kdive/provider-authority/system-provisioning/local/rootfs/baselines"
        in rendered
    )
    assert "system-provisioning/local/rootfs/bases" not in rendered
    # libguestfs builds its appliance from /lib/modules, which ProtectKernelModules hides.
    assert "ProtectKernelModules=no" in rendered
    # supermin unpacks a base image that carries setuid/setgid entries.
    assert "RestrictSUIDSGID=no" in rendered


def test_existing_worker_provider_contract_is_preserved() -> None:
    defaults = _yaml(DEFAULTS)
    assert defaults["live_vm_host_worker_accounts"] == [
        f"kdive-worker-{slot}" for slot in range(1, 9)
    ]
    assert defaults["live_vm_host_worker_control_group"] == "kdive-live-control"
    assert defaults["live_vm_host_worker_libvirt_group"] == "kdive-live-libvirt"
    assert defaults["live_vm_host_worker_libvirt_runtime"] == "/run/kdive/live-libvirt"
    assert defaults["live_vm_host_worker_libvirt_uri"] == (
        "qemu+unix:///session?socket=/run/kdive/live-libvirt/libvirt/libvirt-sock"
    )
    assert _text(SYSTEMD / "libvirtd-live.conf") == (
        "# Dedicated session daemon shared by the operator and fixed KDIVE worker accounts.\n"
        'unix_sock_group = "kdive-live-libvirt"\n'
        'unix_sock_rw_perms = "0770"\n'
        'unix_sock_dir = "/run/kdive/live-libvirt/libvirt"\n'
    )
    assert _text(SYSTEMD / "system" / "kdive-live-worker@.service") == (
        "[Unit]\n"
        "Description=KDIVE retained live worker slot %i\n"
        "After=network-online.target\n"
        "Wants=network-online.target\n\n"
        "[Service]\n"
        "Type=simple\n"
        "User=kdive-worker-%i\n"
        "SupplementaryGroups=kdive-live-libvirt\n"
        "EnvironmentFile=/var/lib/kdive/live-workers/slots/%i/worker.env\n"
        "LoadCredential=worker-incarnation:"
        "/var/lib/kdive/live-workers/slots/%i/worker-incarnation.credential\n"
        "ExecStart=/usr/local/libexec/kdive-live-worker-gate %i\n"
        "Restart=no\n"
        "KillMode=control-group\n"
        "ExitType=cgroup\n"
        "# Let a provision finish: 900 s first boot window plus 900 s of image and disk "
        "preparation.\n"
        "# How to raise it: docs/operating/runbooks/live-stack.md.\n"
        "TimeoutStopSec=1800\n"
        "RemainAfterExit=yes\n\n"
        "[Install]\n"
        "WantedBy=multi-user.target\n"
    )

    tasks = _text(MAIN_TASKS)
    verify = _text(VERIFY_TASKS)
    assert "[live_vm_host_worker_libvirt_group, 'kvm']" in tasks
    assert "Start the operator-owned dedicated session libvirtd" in tasks
    assert "Verify existing worker provider path remains usable after authority endpoint" in verify
    assert "Verify every worker can use the KVM device" in verify
    assert "live_vm_host_authority_client_group" in verify
    assert "live_vm_host_worker_authority_enabled | bool" in verify
    assert "live_vm_host_authority_client_group not in" in verify


def test_authority_group_verification_tracks_local_mutation_kvm_requirement() -> None:
    tasks = yaml.safe_load(_text(VERIFY_TASKS))
    task = next(item for item in tasks if item.get("name") == "Read the authority account groups")
    environment = Environment(undefined=StrictUndefined)
    environment.filters["bool"] = bool
    failed = environment.compile_expression(task["failed_when"])

    for local_mutation, groups, expected_failure in (
        (False, "kdive-provider-authority kdive-provider-authority-client", False),
        (False, "kdive-provider-authority kdive-provider-authority-client kvm", True),
        (True, "kdive-provider-authority kdive-provider-authority-client kvm", False),
        (True, "kdive-provider-authority kdive-provider-authority-client", True),
        (
            True,
            "kdive-provider-authority kdive-provider-authority-client kdive-live-libvirt kvm",
            True,
        ),
    ):
        assert (
            failed(
                live_vm_host_authority_group_result={"stdout": groups},
                live_vm_host_authority_client_group="kdive-provider-authority-client",
                live_vm_host_worker_libvirt_group="kdive-live-libvirt",
                live_vm_host_authority_local_mutation_enabled=local_mutation,
            )
            is expected_failure
        )


@pytest.mark.parametrize(
    ("extra_group", "expected_failure"),
    [
        (None, False),
        ("kdive-live-control", True),
        ("sudo", True),
        ("wheel", True),
        ("docker", True),
    ],
)
def test_worker_group_verification_refuses_installer_refused_groups(
    extra_group: str | None, expected_failure: bool
) -> None:
    tasks = yaml.safe_load(_text(VERIFY_TASKS))
    task = next(
        item for item in tasks if item.get("name") == "Read every fixed worker account's groups"
    )
    environment = Environment(undefined=StrictUndefined)
    environment.filters["bool"] = bool
    failed = environment.compile_expression(task["failed_when"])
    groups = ["kdive-live-libvirt", "kvm", "kdive-provider-authority-client"]
    if extra_group is not None:
        groups.append(extra_group)

    assert (
        failed(
            live_vm_host_worker_group_results={"stdout": " ".join(groups)},
            live_vm_host_worker_libvirt_group="kdive-live-libvirt",
            live_vm_host_worker_control_group="kdive-live-control",
            live_vm_host_worker_authority_enabled=True,
            live_vm_host_authority_client_group="kdive-provider-authority-client",
        )
        is expected_failure
    )


@pytest.mark.parametrize(
    ("local_mutation", "result", "expected_failure"),
    [
        (False, {"rc": 0, "stdout": ""}, False),
        (False, {"rc": 0, "stdout": "fixture-domain\n"}, True),
        (True, {"rc": 0, "stdout": "fixture-domain\n"}, False),
        (True, {"rc": 1, "stdout": ""}, True),
    ],
)
def test_authority_domain_verification_tracks_local_mutation_and_command_failure(
    local_mutation: bool, result: dict[str, object], expected_failure: bool
) -> None:
    tasks = yaml.safe_load(_text(VERIFY_TASKS))
    task = next(
        item
        for item in tasks
        if item.get("name") == "Verify the authority can use its private provider endpoint"
    )
    environment = Environment(undefined=StrictUndefined)
    environment.filters["bool"] = bool
    failed = environment.compile_expression(task["failed_when"])

    assert (
        failed(
            live_vm_host_authority_domains=result,
            live_vm_host_authority_local_mutation_enabled=local_mutation,
        )
        is expected_failure
    )


def test_ansible_installs_authority_in_clean_host_order() -> None:
    tasks = _text(MAIN_TASKS)
    verify = _text(VERIFY_TASKS)
    defaults = _yaml(DEFAULTS)

    assert AUTHORITY_SERVICE.is_file()
    assert AUTHORITY_ENV.is_file()
    assert AUTHORITY_TEARDOWN.is_file()
    assert AUTHORITY_PROOF.is_file()
    assert AUTHORITY_PREFLIGHT.is_file()
    assert defaults["live_vm_host_authority_runtime_install"] == "/opt/kdive-provider-authority"
    assert defaults["live_vm_host_authority_credentials_dir"] == (
        "/etc/kdive/credentials/provider-authority"
    )
    assert defaults["live_vm_host_authority_database_login"] == "kdive_authority_host"
    authority_packages = defaults["live_vm_host_authority_packages"]
    assert isinstance(authority_packages, list)
    assert "python3-psycopg" in authority_packages
    assert '- {path: /etc/kdive/credentials, mode: "0711"}' in tasks
    assert 'mode: "2750"' in tasks[tasks.index("Create authority protected children") :]

    ordered = (
        "Install external-boot authority prerequisites",
        "Create the external-boot authority groups",
        "Create the external-boot authority account",
        "Create authority protected paths",
        "Install KDIVE into the authority venv",
        "Install external-boot authority credentials",
        "Install the external-boot authority environment",
        "Install the external-boot authority service unit",
        "Start the dormant authority session libvirtd",
        "Start the external-boot authority service",
        "Run the one-shot authority readiness probe",
        "Create the transient authority proof identity",
        "Prove mutual TLS server client and worker authentication",
        "Retire the transient authority proof worker incarnation",
        "Remove the transient authority proof identity",
    )
    positions = [tasks.index(f"- name: {name}") for name in ordered]
    assert positions == sorted(positions)

    for evidence in (
        "Assert the authority service is ready",
        "Assert the authority database LOGIN is least privilege",
        "Prove fixed workers cannot traverse authority provider paths",
        "Prove the reconciler cannot traverse authority paths",
        "Verify existing worker provider path remains usable after authority endpoint",
        "Prove authority service restart restores readiness",
        "Prove authority readiness retracts on credential and ACL drift",
        "Prove journal restoration gates authority readiness",
    ):
        assert evidence in verify
    assert "NRestarts" in verify

    preflight = _text(AUTHORITY_PREFLIGHT)
    assert "Validate external-boot authority inputs before host mutation" in preflight
    for source in (
        "live_vm_host_authority_database_dsn_source",
        "live_vm_host_authority_server_key_source",
        "live_vm_host_authority_server_certificate_source",
        "live_vm_host_authority_server_ca_source",
        "live_vm_host_authority_worker_client_ca_source",
        "live_vm_host_authority_health_client_certificate_source",
        "live_vm_host_authority_health_client_key_source",
    ):
        assert source in preflight
    assert tasks.index("authority_preflight.yml") < tasks.index(
        "Install external-boot authority prerequisites"
    )
    runner_play = _text(RUNNER_PLAY)
    assert runner_play.index("authority_preflight.yml") < runner_play.index("roles:")

    proof = _text(AUTHORITY_PROOF)
    assert proof.startswith("#!/bin/bash\nset -euo pipefail\n")
    assert "git bundle create" in proof
    assert "live_vm_repo_url" in proof
    assert "live_vm_repo_version" in proof
    assert "git rev-parse HEAD" in proof
    assert "authority_host_teardown.yml" in proof
    assert "teardown pass 1" in proof
    assert "teardown pass 2" in proof
    assert "reboot: validating boot-persistent authority services" in proof
    assert "provision: installing exact revision $revision" in proof
    assert "live_vm_repo_version: $revision" in proof
    assert "upgrade: installing exact revision" in proof
    assert "proof: exercising authority failure boundaries" in proof
    assert "converged: rerunning the exact revision" in proof
    assert "authority_inputs_digest" in proof
    assert "converged: unrelated changed task groups" in proof
    assert "changed=0" not in proof
    assert '--extra-vars "live_vm_host_authority_enabled=true"' in proof
    assert "cleanup_remote_proof" in proof
    assert proof.index("upgrade: installing exact revision") < proof.index(
        "proof: exercising authority failure boundaries"
    )
    assert "--set=password=" not in proof
    assert "ub26-big.dev.pdx.drc.nz" not in proof
    assert "Clone the exact Git bundle for the venv" in tasks
    assert "live_vm_repo_url.endswith('.bundle')" in tasks
    assert "asyncio.IncompleteReadError" in tasks

    teardown = _text(AUTHORITY_TEARDOWN)
    assert "/usr/bin/python3" in teardown
    assert "from psycopg import connect, sql" in teardown
    assert "PGDATABASE:" not in teardown
    for evidence in (
        "Require the authority database administrative DSN",
        "Stop and disable the external-boot authority service",
        "Stop and disable the dormant authority endpoint",
        "Revoke the authority database LOGIN",
        "Assert the authority database LOGIN is revoked",
        "Assert authority services and processes are inactive",
        "Remove transient proof identity and material",
        "Retire the transient proof worker incarnation",
        "Assert authority units and endpoint artifacts are absent",
        "Assert retained authority evidence remains",
        "Verify the fixed-worker provider path remains usable",
    ):
        assert evidence in teardown
    assert "failed_when: false" not in teardown
    assert '"{{ authority_install }}"' in teardown

    journal_drift = verify[
        verify.index("- name: Prove journal restoration gates authority readiness") : verify.index(
            "- name: Prove authority readiness retracts on credential and ACL drift"
        )
    ]
    access_drift = verify[
        verify.index(
            "- name: Prove authority readiness retracts on credential and ACL drift"
        ) : verify.index("- name: Create root-owned permission-probe markers for every slot")
    ]
    assert "  always:" in journal_drift
    assert "  always:" in access_drift

    assert "from psycopg import connect" in tasks
    assert "PGDATABASE:" not in tasks


def test_authority_teardown_removes_the_user_manager_memlock_drop_in() -> None:
    document: object = yaml.safe_load(_text(AUTHORITY_TEARDOWN))
    assert isinstance(document, list)
    tasks = cast(list[dict[str, object]], cast(dict[str, object], document[0])["tasks"])
    drop_in = (
        "/etc/systemd/system/user@{{ ansible_facts.getent_passwd[authority_account][1] }}"
        ".service.d/kdive-memlock.conf"
    )
    known = "ansible_facts.getent_passwd[authority_account] | default(none) is not none"
    removal = next(
        t for t in tasks if t["name"] == "Remove the authority user manager memlock drop-in"
    )
    assert removal["ansible.builtin.file"] == {"path": drop_in, "state": "absent"}
    assert removal["when"] == known
    inspect = next(t for t in tasks if t["name"] == "Inspect the removed memlock drop-in")
    assert inspect["ansible.builtin.stat"] == {"path": drop_in}
    assert inspect["when"] == known
    check = next(t for t in tasks if t["name"] == "Assert the memlock drop-in is absent")
    assert check["when"] == known
    assert tasks.index(removal) < tasks.index(inspect) < tasks.index(check)


def _teardown_tasks() -> list[dict[str, object]]:
    document: object = yaml.safe_load(_text(AUTHORITY_TEARDOWN))
    assert isinstance(document, list)
    return cast(list[dict[str, object]], cast(dict[str, object], document[0])["tasks"])


KNOWN_AUTHORITY = "ansible_facts.getent_passwd[authority_account] | default(none) is not none"


def test_authority_teardown_passwd_guards_tolerate_a_missing_account() -> None:
    # getent with fail_key: false records a missing account as a None entry, so a membership
    # test passes and indexing the entry fails on a host without the account (#2891).
    tasks = _teardown_tasks()
    assert " in ansible_facts.getent_passwd" not in yaml.safe_dump(tasks, width=10**6)
    indexing = [
        t for t in tasks if "getent_passwd[authority_account][1]" in yaml.safe_dump(t, width=10**6)
    ]
    assert len(indexing) >= 9
    for task in indexing:
        when = task["when"]
        first = when if isinstance(when, str) else cast(list[str], when)[0]
        assert first == KNOWN_AUTHORITY, task["name"]
    known = Environment(undefined=StrictUndefined).compile_expression(KNOWN_AUTHORITY)
    account = "kdive-provider-authority"
    missing = {"getent_passwd": {account: None}}
    assert known(authority_account=account, ansible_facts=missing) is False
    present = {"getent_passwd": {account: ["x", "981"]}}
    assert known(authority_account=account, ansible_facts=present) is True
    check = next(
        t for t in tasks if t["name"] == "Assert authority services and processes are inactive"
    )
    clauses = cast(list[str], cast(dict[str, object], check["ansible.builtin.assert"])["that"])
    for clause in clauses[1:]:
        evaluate = Environment(undefined=StrictUndefined).compile_expression(clause)
        assert evaluate(authority_account=account, ansible_facts=missing) is True


def test_authority_teardown_restarts_a_user_manager_holding_the_retired_ceiling() -> None:
    # Removing the drop-in only changes the unit's configured limit; a lingering authority user
    # manager keeps its unlimited ceiling until it restarts (ADR-0708).
    tasks = _teardown_tasks()
    named = {cast(str, t["name"]): t for t in tasks}
    manager = "user@{{ ansible_facts.getent_passwd[authority_account][1] }}.service"
    pid = named["Read the authority user manager main PID"]
    configured = named["Read the authority user manager configured memlock limit"]
    running = named["Read the authority user manager running memlock limit"]
    restart = named["Restart the authority user manager to retire its memlock ceiling"]
    show = ["/usr/bin/systemctl", "show"]
    assert cast(dict[str, list[str]], pid["ansible.builtin.command"])["argv"] == [
        *show,
        "--property=MainPID",
        "--value",
        manager,
    ]
    assert cast(dict[str, list[str]], configured["ansible.builtin.command"])["argv"] == [
        *show,
        "--property=LimitMEMLOCK",
        "--value",
        manager,
    ]
    assert cast(dict[str, list[str]], running["ansible.builtin.command"])["argv"] == [
        "/usr/bin/prlimit",
        "--memlock",
        "--noheadings",
        "--output=HARD",
        f"--pid={{{{ {pid['register']}.stdout }}}}",
    ]
    # prlimit localizes "unlimited" through gettext.
    assert running["environment"] == {"LC_ALL": "C"}
    assert restart["ansible.builtin.systemd_service"] == {"name": manager, "state": "restarted"}
    running_pid = f'{pid["register"]}.stdout not in ["", "0"]'
    assert running["when"] == [KNOWN_AUTHORITY, running_pid]
    assert restart["when"] == [
        KNOWN_AUTHORITY,
        running_pid,
        f"{running['register']}.stdout | trim == 'unlimited'",
        f"{configured['register']}.stdout | trim != 'infinity'",
    ]
    order = [
        named["Assert authority services and processes are inactive"],
        named["Remove the authority user manager memlock drop-in"],
        named["Reload systemd after authority unit removal"],
        named["Assert the authority database LOGIN is revoked"],
        pid,
        configured,
        running,
        restart,
    ]
    assert [tasks.index(t) for t in order] == sorted(tasks.index(t) for t in order)


def test_authority_teardown_reports_login_revocation_only_on_transition() -> None:
    document: object = yaml.safe_load(_text(AUTHORITY_TEARDOWN))
    assert isinstance(document, list)
    play = cast(dict[str, object], document[0])
    tasks = cast(list[object], play["tasks"])
    revoke = cast(
        dict[str, object],
        next(
            task
            for task in tasks
            if isinstance(task, dict) and task.get("name") == "Revoke the authority database LOGIN"
        ),
    )

    assert revoke["register"] == "authority_database_login_revocation"
    assert revoke["changed_when"] == (
        'authority_database_login_revocation.stdout == "login-revoked"'
    )
    assert revoke["no_log"] is True
    command = cast(dict[str, object], revoke["ansible.builtin.command"])
    argv = cast(list[object], command["argv"])
    script = argv[-1]
    assert isinstance(script, str)
    assert "SELECT rolcanlogin FROM pg_roles WHERE rolname=%s" in script
    assert 'print("login-revoked")' in script


def test_authority_services_restart_on_deployed_input_changes() -> None:
    tasks = _text(MAIN_TASKS)
    for registration in (
        "live_vm_host_authority_install",
        "live_vm_host_authority_credentials",
        "live_vm_host_authority_environment_result",
        "live_vm_host_authority_service_unit",
        "live_vm_host_authority_libvirt_config",
        "live_vm_host_authority_user_unit",
    ):
        assert f"register: {registration}" in tasks
    assert "Restart the dormant authority session libvirtd after deployed changes" in tasks
    assert "Restart the external-boot authority service after deployed changes" in tasks
    assert tasks.index(
        "Restart the external-boot authority service after deployed changes"
    ) < tasks.index("Run the one-shot authority readiness probe")


def test_authority_runtime_is_recreated_at_boot_with_exact_acl() -> None:
    tasks = _text(MAIN_TASKS)
    assert "Install the external-boot authority tmpfiles policy" in tasks
    assert "Apply the external-boot authority tmpfiles policy" in tasks
    assert "d /run/kdive/provider-authority 0710" in tasks
    assert "d /run/kdive/provider-authority/request 2750" in tasks
    assert "d /run/kdive/provider-authority/libvirt 0700" in tasks
    assert "ConditionPathIsDirectory=/run/kdive/provider-authority/libvirt" in tasks


def test_fixed_worker_system_unit_renders_the_configured_libvirt_group() -> None:
    tasks = _text(MAIN_TASKS)
    assert "SupplementaryGroups=kvm {{ live_vm_host_worker_libvirt_group }}" in tasks
    assert "SupplementaryGroups=kvm kdive-live-libvirt" not in tasks


def test_ansible_uses_declarative_account_and_file_modules() -> None:
    tasks = _text(MAIN_TASKS)
    for module in (
        "ansible.builtin.group:",
        "ansible.builtin.user:",
        "ansible.builtin.file:",
        "ansible.builtin.copy:",
        "ansible.builtin.systemd_service:",
    ):
        assert module in tasks
    assert "live_vm_host_worker_accounts" in tasks
    assert "[live_vm_host_worker_libvirt_group, 'kvm']" in tasks
    assert "groups: [sudo" not in tasks
    assert "groups: [docker" not in tasks


def test_ansible_installs_witness_venv_in_clean_host_order() -> None:
    tasks = _text(MAIN_TASKS)
    commands = re.sub(r"\s+", " ", tasks)
    create = (
        "{{ live_vm_host_uv_bin }} venv --python /usr/bin/python3 "
        "/opt/kdive-live-worker-lifecycle/.venv"
    )
    install = (
        "{{ live_vm_host_uv_bin }} sync --locked --no-editable --no-dev --group live "
        "--reinstall-package kdive --project {{ live_vm_venv }} "
        "--python /opt/kdive-live-worker-lifecycle/.venv/bin/python"
    )
    assert commands.index(create) < commands.index(install)
    assert "path: /opt/kdive-live-worker-lifecycle" in tasks
    assert "owner: root" in tasks
    assert "group: root" in tasks
    assert 'mode: "0755"' in tasks
    assert "dest: /opt/kdive-live-worker-lifecycle/revision" in tasks
    assert 'mode: "0444"' in tasks
    assert "Symlink the libguestfs binding into the lifecycle worker venv" in tasks


def test_witness_venv_is_built_with_the_live_group_and_verified_to_import_drgn() -> None:
    """`drgn` lives only in the `live` dependency group; the role once omitted it (#2956)."""
    tasks = yaml.safe_load(_text(MAIN_TASKS))
    names = [task["name"] for task in tasks]
    install = tasks[names.index("Install KDIVE into the lifecycle witness venv")]
    assert "--group live" in install["ansible.builtin.command"]["cmd"]
    assert "--locked" in install["ansible.builtin.command"]["cmd"]

    verify = tasks[names.index("Verify the lifecycle witness venv imports drgn")]
    assert verify["ansible.builtin.command"]["argv"] == [
        "/opt/kdive-live-worker-lifecycle/.venv/bin/python",
        "-c",
        "import drgn",
    ]
    assert names.index("Install KDIVE into the lifecycle witness venv") < names.index(
        "Verify the lifecycle witness venv imports drgn"
    )


def test_ansible_bakes_checkout_identity_before_installing_fixed_worker_runtime() -> None:
    tasks = _text(MAIN_TASKS)
    stamp = "Stamp the exact checkout build identity"
    install = "Install KDIVE into the lifecycle witness venv"
    stamp_block = tasks[tasks.index(stamp) : tasks.index(install)]

    assert "scripts/stamp-buildinfo.sh" in stamp_block
    assert '- "false"' in stamp_block
    assert 'KDIVE_BUILDINFO_COMMIT: "{{ live_vm_host_checkout.after[0:12] }}"' in stamp_block
    assert 'become_user: "{{ live_vm_host_operator_user }}"' in stamp_block
    assert "safe.directory" not in tasks
    assert tasks.index(stamp) < tasks.index(install)


def test_ansible_installs_manifest_from_final_fixed_worker_runtime() -> None:
    tasks = _text(MAIN_TASKS)
    runtime = "Keep the lifecycle witness environment root-owned"
    locate = "Locate the lifecycle witness venv site-packages"
    build = "Build the fixed-worker capture bootstrap manifest"
    install = "Install the root-owned fixed-worker capture bootstrap manifest"
    producer_verify = "Verify the installed fixed-worker capture bootstrap manifest"
    consumer_verify = "Verify capture readiness as the fixed worker identity"

    assert tasks.index(runtime) < tasks.index(locate) < tasks.index(build)
    assert tasks.index(build) < tasks.index(install) < tasks.index(producer_verify)
    assert tasks.index(producer_verify) < tasks.index(consumer_verify)
    assert "scripts/generate/build-capture-bootstrap-manifest.py" in tasks
    assert "ansible.builtin.tempfile:" in tasks
    assert "live_vm_host_capture_manifest_staged.path" in tasks
    assert "/opt/kdive-live-worker-lifecycle/.venv/bin/python" in tasks
    assert "/usr/share/kdive/capture-bootstrap-manifest.json" in tasks
    assert "become_user: kdive-worker-1" in tasks[tasks.index(consumer_verify) :]


def test_installer_reads_dsn_from_stdin_and_pins_install_order() -> None:
    source = _text(INSTALLER)
    assert source.startswith("#!/bin/bash\nset -euo pipefail\n")
    assert "IFS= read -r witness_dsn" in source
    assert "--witness-dsn" not in source
    sync = '"$uv_bin" sync --locked --no-editable --no-dev --group live'
    prepare = "_prepare_attested_runtime_root /opt/kdive-live-worker-lifecycle root root"
    assert source.index(prepare) < source.index(sync)
    assert "UV_PROJECT_ENVIRONMENT=/opt/kdive-live-worker-lifecycle/.venv" in source
    assert "-m 0600" in source
    assert "/etc/kdive/credentials/live-worker-witness.dsn" in source
    assert "/opt/kdive-live-worker-lifecycle/revision" in source
    assert (
        "_link_system_guestfs_binding /opt/kdive-live-worker-lifecycle/.venv/bin/python" in source
    )
    ownership = "chown -R root:root /opt/kdive-live-worker-lifecycle"
    harden = "_harden_runtime_tree /opt/kdive-live-worker-lifecycle"
    assert source.index(ownership) < source.index(harden)
    assert "getent group kvm >/dev/null" in source
    assert '--groups "$libvirt_group,kvm"' in source
    assert 'usermod -a -G "$libvirt_group,kvm" "$worker"' in source
    assert 'usermod -G "$libvirt_group,kvm"' not in source


def _run_worker_account_convergence(
    tmp_path: Path, *, existing_groups: str
) -> tuple[subprocess.CompletedProcess[str], str]:
    """Run ``_converge_worker_account`` for an existing account against stub account tools.

    Returns the result and the recorded ``usermod`` invocations.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    usermod_log = tmp_path / "usermod.log"
    stubs = {
        "getent": "exit 0",
        "groupadd": "exit 97",
        "useradd": "exit 97",
        "usermod": f'printf "%s\\n" "$*" >>{usermod_log}',
        "id": f'[[ "$*" == "-nG kdive-worker-1" ]] || exit 97; echo "{existing_groups}"',
    }
    for name, body in stubs.items():
        stub = bin_dir / name
        stub.write_text(f"#!/bin/bash\n{body}\n", encoding="utf-8")
        stub.chmod(0o755)
    result = subprocess.run(
        [
            "/bin/bash",
            "-c",
            'set -euo pipefail; source "$1"; PATH="$2:$PATH"; '
            "_converge_worker_account kdive-worker-1 kdive-live-libvirt kdive-live-control",
            "bash",
            str(INSTALLER),
            str(bin_dir),
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    return result, usermod_log.read_text(encoding="utf-8") if usermod_log.exists() else ""


def test_installer_keeps_an_existing_worker_authority_client_membership(tmp_path: Path) -> None:
    """The installer appends its groups; replacing them dropped the authority client group.

    The local_worker_host role adds each worker to the authority client group (ADR-0619) before
    the playbook runs this installer, so a replacing ``usermod -G`` stripped the membership and
    every worker attempt failed ``authority: tls-secret-unavailable`` (#2925).
    """
    result, usermod_calls = _run_worker_account_convergence(
        tmp_path,
        existing_groups="kdive-worker-1 kdive-live-libvirt kvm kdive-provider-authority-client",
    )

    assert result.returncode == 0, result.stderr
    assert usermod_calls == "-a -G kdive-live-libvirt,kvm kdive-worker-1\n"


@pytest.mark.parametrize("forbidden", ["kdive-live-control", "sudo", "wheel", "docker"])
def test_installer_refuses_a_worker_holding_a_forbidden_group(
    tmp_path: Path, forbidden: str
) -> None:
    """Appending no longer prunes, so a forbidden membership is refused before any change.

    deploy/systemd/README.md promises workers never belong to the control, sudo, or Docker
    groups; the replacing ``usermod -G`` used to enforce that on the standalone path (#2925).
    """
    result, usermod_calls = _run_worker_account_convergence(
        tmp_path, existing_groups=f"kdive-worker-1 kvm {forbidden}"
    )

    assert result.returncode != 0
    assert usermod_calls == ""
    assert f"kdive-worker-1 belongs to the {forbidden} group" in result.stderr
    assert f"gpasswd -d kdive-worker-1 {forbidden}" in result.stderr


def _run_guestfs_link(
    tmp_path: Path, *, base_imports_guestfs: bool
) -> subprocess.CompletedProcess[str]:
    """Run ``_link_system_guestfs_binding`` for a venv whose python links to a stub base.

    The stub answers as the base interpreter when invoked by its own path and as the venv when
    invoked through the venv symlink, as ``readlink -f`` separates them in the installer.
    """
    binding = tmp_path / "base-site"
    binding.mkdir()
    (binding / "guestfs.py").write_text("", encoding="utf-8")
    (binding / "libguestfsmod.cpython-399-x86_64-linux-gnu.so").write_text("", encoding="utf-8")
    venv_site = tmp_path / "venv-site"
    venv_site.mkdir()
    base_python = tmp_path / "python3.99"
    base_import = f"echo {binding}" if base_imports_guestfs else "echo DlopenFailed >&2; exit 1"
    base_python.write_text(
        "#!/bin/bash\n"
        f"if [[ $0 == {base_python} ]]; then\n"
        f'  case "$2" in *"import guestfs, pathlib"*) {base_import} ;; *) exit 97 ;; esac\n'
        "  exit\n"
        "fi\n"
        'case "$2" in\n'
        f"  *sysconfig*) echo {venv_site} ;;\n"
        f"  'import guestfs') [[ -L {venv_site}/guestfs.py ]] ;;\n"
        "  *) exit 97 ;;\n"
        "esac\n",
        encoding="utf-8",
    )
    base_python.chmod(0o755)
    venv_python = tmp_path / "venv-python"
    venv_python.symlink_to(base_python)
    return subprocess.run(
        ["/bin/bash", "-c", 'source "$1"; _link_system_guestfs_binding "$2"', "bash"]
        + [str(INSTALLER), str(venv_python)],
        check=False,
        capture_output=True,
        text=True,
    )


def test_guestfs_link_uses_the_venv_base_interpreter_binding(tmp_path: Path) -> None:
    """The binding comes from the interpreter the venv is built on, not /usr/bin/python3.

    On Ubuntu 26.04 and Fedora 44 the two are the same interpreter; on Enterprise Linux
    /usr/bin/python3 is 3.12 while the venv is 3.14, so only the venv's own base interpreter can
    hold a binding the venv can load (#2781).
    """
    result = _run_guestfs_link(tmp_path, base_imports_guestfs=True)

    assert result.returncode == 0, result.stderr
    linked = {path.name: path.readlink() for path in (tmp_path / "venv-site").iterdir()}
    assert linked == {
        "guestfs.py": tmp_path / "base-site" / "guestfs.py",
        "libguestfsmod.cpython-399-x86_64-linux-gnu.so": (
            tmp_path / "base-site" / "libguestfsmod.cpython-399-x86_64-linux-gnu.so"
        ),
    }


def test_guestfs_link_fails_loud_without_a_base_interpreter_binding(tmp_path: Path) -> None:
    """The worker venv provisions, so a missing binding is a failed install.

    ADR-0272 makes the binding a provision prerequisite; reporting only lost kdump capture and
    exiting 0 left an EL host "prepared" that failed every provision (#2781).
    """
    result = _run_guestfs_link(tmp_path, base_imports_guestfs=False)

    assert result.returncode != 0
    for needed_by in ("provision", "build-fs", "external boot", "kdump capture"):
        assert needed_by in result.stderr, result.stderr
    assert "unaffected" not in result.stderr
    assert str(tmp_path / "python3.99") in result.stderr
    assert "re-run this installer" in result.stderr
    # The interpreter's own import error is relayed: an installed binding that fails to load
    # must not read as an absent one.
    assert result.stderr.index("DlopenFailed") < result.stderr.index("cannot import")
    assert not list((tmp_path / "venv-site").iterdir())


def test_installer_builds_the_worker_venv_locked_with_the_live_group() -> None:
    """A venv the installer builds alone must carry ``drgn`` and the locked ``grpcio``.

    Deviation 8 of the #2383 proof record (#2399): the old ``uv venv`` + ``uv pip install``
    pair did neither -- it ignored ``uv.lock`` and never requested the ``live`` dependency
    group.
    """
    source = _text(INSTALLER)
    assert "uv venv --python" not in source
    assert "uv pip install --python" not in source
    assert "--locked" in source
    assert "--group live" in source
    assert "--no-editable" in source
    assert "UV_PROJECT_ENVIRONMENT=/opt/kdive-live-worker-lifecycle/.venv" in source
    # Discovery, not a pinned path: Enterprise Linux keeps 3.12 at /usr/bin/python3 and
    # packages the project's interpreter beside it, so a hard-coded path fails there.
    assert "--project /opt/kdive --python-preference only-system" in source


def test_installer_pins_grpc_system_openssl_and_zlib_for_the_sync() -> None:
    """grpcio has no ppc64le wheel and its source build needs the system TLS/zlib libraries.

    The installer runs as root under ``sudo``/Ansible ``become``, which does not carry an
    operator's exported ``GRPC_PYTHON_BUILD_SYSTEM_OPENSSL``/``_ZLIB``, and root's ``uv``
    cache is separate from the operator's (#2666). The flags must reach the same command
    that carries ``UV_PROJECT_ENVIRONMENT``; they are inert (unset) on an arch where grpcio
    installs from a wheel, so setting them unconditionally is safe.
    """
    source = _text(INSTALLER)
    sync = '"$uv_bin" sync --locked --no-editable --no-dev --group live'
    prefix = (
        "UV_PROJECT_ENVIRONMENT=/opt/kdive-live-worker-lifecycle/.venv "
        "UV_PYTHON_DOWNLOADS=never \\\n"
        "  GRPC_PYTHON_BUILD_SYSTEM_OPENSSL=1 GRPC_PYTHON_BUILD_SYSTEM_ZLIB=1 \\\n  " + sync
    )
    assert prefix in source


def test_installer_uv_provisioning_uses_existing_selection() -> None:
    play = yaml.safe_load(_text(LOCAL_PLAY))[0]
    install = next(
        task
        for task in play["tasks"]
        if task["name"] == "Install the fixed live-worker lifecycle contract"
    )
    assert install["ansible.builtin.command"]["argv"][-2:] == ["--uv", "{{ live_vm_host_uv_bin }}"]
    assert install["no_log"] is True


def test_installer_resolves_uv_before_it_mutates_the_host() -> None:
    """A bare ``uv`` exits 127 under ``sudo``, whose ``secure_path`` hides a user-local one.

    The installer runs as root from the provisioning play, so the binary it will need at the
    end must be resolved -- and refused, with the remedy -- before the first host mutation
    (#2506).
    """
    source = _text(INSTALLER)
    resolve = 'uv_bin="$(_resolve_uv_bin "${uv_selection[@]}")"'
    first_mutation = 'getent group "$control_group" >/dev/null || groupadd'
    sync = '"$uv_bin" sync --locked --no-editable --no-dev --group live'
    assert resolve in source
    assert sync in source
    assert source.index(resolve) < source.index(first_mutation)
    assert source.index(resolve) < source.index(sync)
    assert source.index(resolve) < source.index("IFS= read -r witness_dsn")


def test_installer_uv_resolution_names_the_remedy_and_refuses(tmp_path: Path) -> None:
    command = r"""
source "$1"
export PATH="$2"
_resolve_uv_bin
"""

    result = subprocess.run(
        ["/bin/bash", "-c", command, "bash", str(INSTALLER), str(tmp_path)],
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode != 0
    assert result.stdout == ""
    # The message has to carry the diagnosis (the PATH that was searched) and the remedy,
    # because this is the only output the operator gets.
    assert "uv is not resolvable" in result.stderr
    assert str(tmp_path) in result.stderr
    assert "secure_path" in result.stderr
    assert "--uv" in result.stderr


@pytest.mark.parametrize(
    "fault",
    [
        None,
        "symlink",
        "missing",
        "relative",
        "empty",
        "directory",
        "nonexec",
        "owner",
        "writable",
        "ancestor_owner",
        "ancestor_writable",
        "version",
        "version_exit",
    ],
)
def test_installer_uv_explicit_selection(tmp_path: Path, fault: str | None) -> None:
    stub = tmp_path / "selected-uv"
    marker = tmp_path / "executed"
    version = "not-uv" if fault == "version" else "uv 0.12.22"
    stub.write_text(
        f"#!/bin/bash\nprintf executed > '{marker}'\nprintf '%s\\n' '{version}'\n"
        + ("exit 1\n" if fault == "version_exit" else ""),
        encoding="utf-8",
    )
    stub.chmod(0o644 if fault == "nonexec" else 0o755)
    link = tmp_path / "uv-link"
    link.symlink_to(stub)
    selected = {
        "symlink": str(link),
        "missing": str(tmp_path / "absent"),
        "relative": "selected-uv",
        "empty": "",
        "directory": str(tmp_path),
    }.get(fault or "", str(stub))
    # Ownership is the privilege boundary; emulate metadata only, keeping real file,
    # canonicalization, execution and version checks on an unprivileged test runner.
    command = r"""
source "$1"
fixture="$3"; fault="$4"; ancestor="$5"
stat() {
  local owner=0 mode=755 target="${@: -1}"
  if [[ $target == "$fixture" ]]; then
    [[ $fault != owner ]] || owner=1000
    [[ $fault != writable ]] || mode=775
  elif [[ $target == "$ancestor" ]]; then
    [[ $fault != ancestor_owner ]] || owner=1000
    [[ $fault != ancestor_writable ]] || mode=777
  fi
  printf '%s %s\n' "$owner" "$mode"
}
export PATH=/usr/bin:/bin
_resolve_uv_bin "$2"
"""
    result = subprocess.run(
        [
            "/bin/bash",
            "-c",
            command,
            "bash",
            str(INSTALLER),
            selected,
            str(stub),
            fault or "",
            str(tmp_path),
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    if fault in {None, "symlink"}:
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == str(stub.resolve())
        assert marker.exists()
    else:
        assert result.returncode != 0
        assert result.stdout == ""
        assert "uv" in result.stderr
        assert marker.exists() == (fault in {"version", "version_exit"})


@pytest.mark.parametrize("valid_version", [True, False])
def test_installer_uv_version_probe_preserves_caller_input(
    tmp_path: Path, valid_version: bool
) -> None:
    stub = tmp_path / "uv"
    eof = tmp_path / "eof"
    version = "uv 0.12.22" if valid_version else "unsuitable"
    stub.write_text(
        f"#!/bin/bash\nif IFS= read -r input; then exit 99; fi\n"
        f"printf eof > '{eof}'\nprintf '%s\\n' '{version}'\n",
        encoding="utf-8",
    )
    stub.chmod(0o755)
    command = r"""
source "$1"
export PATH="$2"
status=0
_resolve_uv_bin >/dev/null || status=$?
IFS= read -r remaining
printf '%s\n%s\n' "$status" "$remaining"
"""
    result = subprocess.run(
        ["/bin/bash", "-c", command, "bash", str(INSTALLER), str(tmp_path)],
        input="synthetic-witness-input\n",
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert eof.read_text() == "eof"
    assert result.stdout.splitlines() == ["0" if valid_version else "1", "synthetic-witness-input"]


def test_installer_never_emits_the_witness_dsn() -> None:
    """The play reports this installer's stderr from an uncensored task, so stderr is public.

    `no_log: true` still censors the invocation that carries the DSN on stdin, but the failure
    report outside it prints whatever the installer wrote (#2506). That makes "the installer
    never echoes the DSN" a load-bearing invariant: pin the lines allowed to name it, so a new
    diagnostic or a debugging `set -x` fails here instead of shipping a live credential into an
    Ansible log.
    """
    source = _text(INSTALLER)
    naming_the_dsn = [line.strip() for line in source.splitlines() if "witness_dsn" in line]

    assert naming_the_dsn == [
        "IFS= read -r witness_dsn || [[ -n $witness_dsn ]]",
        "[[ -n $witness_dsn ]] || {",
        'printf \'%s\\n\' "$witness_dsn" >"$credential_temp"',
    ]
    # Every spelling of xtrace, not one: the traced line would be the `printf` above.
    for tracing in ("set -x", "set -o xtrace", "BASH_XTRACEFD", "SHELLOPTS"):
        assert tracing not in source


def test_installer_uv_resolution_returns_an_absolute_path(tmp_path: Path) -> None:
    stub = tmp_path / "uv"
    stub.write_text("#!/bin/bash\nprintf 'uv 0.12.22\\n'\n", encoding="utf-8")
    stub.chmod(0o755)
    command = r"""
source "$1"
export PATH="$2"
_resolve_uv_bin
"""

    result = subprocess.run(
        ["/bin/bash", "-c", command, "bash", str(INSTALLER), str(tmp_path)],
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == str(stub)


def test_installer_builds_the_capture_manifest_after_the_venv_it_attests() -> None:
    """A reinstall must rebuild the manifest, because the manifest describes what it replaced.

    The manifest attests the interpreter and the installed package, so it is valid only for
    the venv built above it. A stale or absent one fails the worker's
    ``capture_bootstrap_manifest`` readiness check, and a not-ready worker skips ``dequeue``
    rather than erroring -- the queue never drains and neither side logs anything.
    """
    source = _text(INSTALLER)
    sync = '"$uv_bin" sync --locked --no-editable --no-dev --group live'
    harden = "_harden_runtime_tree /opt/kdive-live-worker-lifecycle"
    build = '"$manifest_python" "$manifest_builder" build'
    install = '"$manifest_python" "$manifest_builder" install'
    verify = '"$manifest_python" "$manifest_builder" verify'
    assert source.index(sync) < source.index(build)
    # After hardening, because the manifest records the tree as it finds it.
    assert source.index(harden) < source.index(build)
    assert source.index(build) < source.index(install)
    assert source.index(install) < source.index(verify)
    assert "/usr/share/kdive/capture-bootstrap-manifest.json" in source
    # The manifest must describe the installed package, never the checkout it was built from.
    assert 'sysconfig.get_path("purelib")' in source
    assert '[[ -z $manifest_temp || ! -e $manifest_temp ]] || unlink "$manifest_temp"' in source


def test_installer_hardens_runtime_install_parent(tmp_path: Path) -> None:
    parent = tmp_path / "opt"
    parent.mkdir()
    parent.chmod(0o777)
    runtime_root = parent / "kdive-live-worker-lifecycle"
    command = r"""
source "$1"
_prepare_attested_runtime_root "$2" "$(id -u)" "$(id -g)"
"""

    result = subprocess.run(
        ["/bin/bash", "-c", command, "bash", str(INSTALLER), str(runtime_root)],
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    assert stat.S_IMODE(parent.stat().st_mode) == 0o755
    assert stat.S_IMODE(runtime_root.stat().st_mode) == 0o755


def test_installer_clears_trusted_runtime_before_python_can_use_it(tmp_path: Path) -> None:
    parent = tmp_path / "opt"
    runtime_root = parent / "kdive-live-worker-lifecycle"
    planted = runtime_root / ".venv/lib/python3.14/sitecustomize.py"
    planted.parent.mkdir(parents=True)
    planted.write_text("raise RuntimeError('SENSITIVE_PREPLANT_SENTINEL')\n", encoding="utf-8")
    parent.chmod(0o755)
    runtime_root.chmod(0o755)
    command = r"""
source "$1"
_prepare_attested_runtime_root "$2" "$(id -u)" "$(id -g)"
"""

    result = subprocess.run(
        ["/bin/bash", "-c", command, "bash", str(INSTALLER), str(runtime_root)],
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    assert list(runtime_root.iterdir()) == []
    assert "SENSITIVE_PREPLANT_SENTINEL" not in result.stdout
    assert "SENSITIVE_PREPLANT_SENTINEL" not in result.stderr


def test_installer_rejects_symlink_runtime_install_parent_without_path_output(
    tmp_path: Path,
) -> None:
    external = tmp_path / "external"
    external.mkdir()
    parent = tmp_path / "SENSITIVE_PARENT_SENTINEL"
    parent.symlink_to(external, target_is_directory=True)
    runtime_root = parent / "runtime"
    command = r"""
source "$1"
_prepare_attested_runtime_root "$2" "$(id -u)" "$(id -g)"
"""

    result = subprocess.run(
        ["/bin/bash", "-c", command, "bash", str(INSTALLER), str(runtime_root)],
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode != 0
    assert result.stdout == ""
    assert result.stderr == (
        "lifecycle-runtime-error component=lifecycle_runtime_parent reason=not_real_directory\n"
    )
    assert "SENSITIVE_PARENT_SENTINEL" not in result.stderr


def test_installer_rejects_symlink_runtime_install_root(tmp_path: Path) -> None:
    parent = tmp_path / "opt"
    parent.mkdir()
    parent.chmod(0o755)
    external = tmp_path / "external"
    external.mkdir()
    external.chmod(0o777)
    runtime_root = parent / "SENSITIVE_ROOT_SENTINEL"
    runtime_root.symlink_to(external, target_is_directory=True)
    target_before = external.stat()
    command = r"""
source "$1"
_prepare_attested_runtime_root "$2" "$(id -u)" "$(id -g)"
"""

    result = subprocess.run(
        ["/bin/bash", "-c", command, "bash", str(INSTALLER), str(runtime_root)],
        check=False,
        capture_output=True,
        text=True,
    )
    target_after = external.stat()

    assert result.returncode != 0
    assert result.stdout == ""
    assert result.stderr == (
        "lifecycle-runtime-error component=lifecycle_runtime_root reason=not_real_directory\n"
    )
    assert "SENSITIVE_ROOT_SENTINEL" not in result.stderr
    assert runtime_root.is_symlink()
    assert (
        target_after.st_uid,
        target_after.st_gid,
        stat.S_IMODE(target_after.st_mode),
    ) == (
        target_before.st_uid,
        target_before.st_gid,
        stat.S_IMODE(target_before.st_mode),
    )


def test_installer_hardens_runtime_tree_without_following_symlinks(tmp_path: Path) -> None:
    runtime_root = tmp_path / "runtime"
    nested = runtime_root / "nested"
    nested.mkdir(parents=True)
    installed = nested / "installed.py"
    installed.write_text("installed", encoding="utf-8")
    external = tmp_path / "external"
    external.write_text("external", encoding="utf-8")
    (nested / "external-link").symlink_to(external)
    for path in (runtime_root, nested, installed, external):
        path.chmod(0o777)

    command = r"""
source "$1"
_harden_runtime_tree "$2"
"""
    result = subprocess.run(
        ["/bin/bash", "-c", command, "bash", str(INSTALLER), str(runtime_root)],
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    assert stat.S_IMODE(runtime_root.stat().st_mode) == 0o755
    assert stat.S_IMODE(nested.stat().st_mode) == 0o755
    assert stat.S_IMODE(installed.stat().st_mode) == 0o755
    assert stat.S_IMODE(external.stat().st_mode) == 0o777


def test_installer_reports_socket_activation_failure_context() -> None:
    source = _text(INSTALLER)

    assert "could not enable the live-worker lifecycle socket" in source
    assert "systemctl status --no-pager --full kdive-live-worker-lifecycle.socket" in source


def test_installer_provisions_the_fixed_worker_fixture_catalog() -> None:
    source = _text(INSTALLER)
    assert "install_fixed_fixture_catalog" in source
    assert "/var/lib/kdive/fixtures/local-libvirt" in source
    assert "--no-dereference" in source
    assert "_fixture_files" in source
    assert '/var/lib/kdive/fixtures/local-libvirt 0 "$libvirt_group_gid"' in source


def _fixture_catalog(tmp_path: Path) -> Path:
    catalog = tmp_path / "source" / "fixtures" / "local-libvirt"
    (catalog / "profiles").mkdir(parents=True)
    for relative in (
        "manifest.yaml",
        "rootfs_catalog.toml",
        "profiles/console-ready_ppc64le.yaml",
        "profiles/console-ready_x86_64.yaml",
    ):
        (catalog / relative).write_text(relative, encoding="utf-8")
    return catalog


def _install_fixture_catalog(source: Path, destination: Path) -> subprocess.CompletedProcess[str]:
    command = r"""
source "$1"
install_fixed_fixture_catalog "$2" "$3" "$(id -u)" "$(id -g)"
"""
    return subprocess.run(
        ["/bin/bash", "-c", command, "bash", str(INSTALLER), str(source), str(destination)],
        capture_output=True,
        text=True,
        check=False,
    )


def test_installer_fixture_copy_is_exact_and_removes_stale_files(tmp_path: Path) -> None:
    source = _fixture_catalog(tmp_path)
    destination = tmp_path / "installed" / "local-libvirt"
    destination.mkdir(parents=True)
    (destination / "stale").write_text("stale", encoding="utf-8")
    result = _install_fixture_catalog(source, destination)
    assert result.returncode == 0, result.stderr
    assert sorted(path.relative_to(destination).as_posix() for path in destination.rglob("*")) == [
        "manifest.yaml",
        "profiles",
        "profiles/console-ready_ppc64le.yaml",
        "profiles/console-ready_x86_64.yaml",
        "rootfs_catalog.toml",
    ]
    assert all(path.stat().st_mode & 0o777 == 0o640 for path in destination.rglob("*.yaml"))


def test_installer_fixture_copy_rejects_source_or_destination_links(tmp_path: Path) -> None:
    source = _fixture_catalog(tmp_path)
    external = tmp_path / "external"
    external.mkdir()
    source_link = tmp_path / "source-link"
    source_link.symlink_to(source, target_is_directory=True)
    source_result = _install_fixture_catalog(source_link, tmp_path / "installed" / "catalog")
    assert source_result.returncode != 0
    destination_link = tmp_path / "installed" / "catalog"
    destination_link.parent.mkdir(parents=True)
    destination_link.symlink_to(external, target_is_directory=True)
    destination_result = _install_fixture_catalog(source, destination_link)
    assert destination_result.returncode != 0
    assert not list(external.iterdir())


def test_installer_fixture_copy_rejects_a_symlinked_source_ancestor(tmp_path: Path) -> None:
    source = _fixture_catalog(tmp_path)
    external = tmp_path / "external"
    external.mkdir()
    linked_fixtures = tmp_path / "source" / "fixtures"
    linked_fixtures.rename(external / "fixtures")
    linked_fixtures.symlink_to(external / "fixtures", target_is_directory=True)
    destination = tmp_path / "installed" / "local-libvirt"
    result = _install_fixture_catalog(source, destination)
    assert result.returncode != 0
    assert not destination.exists()


def test_installer_fixture_copy_preserves_a_converged_catalog(tmp_path: Path) -> None:
    source = _fixture_catalog(tmp_path)
    destination = tmp_path / "installed" / "local-libvirt"
    first = _install_fixture_catalog(source, destination)
    assert first.returncode == 0, first.stderr
    before = (destination / "manifest.yaml").stat()
    second = _install_fixture_catalog(source, destination)
    assert second.returncode == 0, second.stderr
    after = (destination / "manifest.yaml").stat()
    assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)


def test_installer_is_an_executable_host_contract() -> None:
    assert INSTALLER.stat().st_mode & stat.S_IXUSR


def test_ansible_creates_shared_slots_parent_before_private_children() -> None:
    installer = _text(INSTALLER)
    tasks = _text(MAIN_TASKS)
    parent_start = tasks.index("- name: Create the shared slots parent")
    child_start = tasks.index("- name: Create root-owned fixed slot directories")
    assert parent_start < child_start
    parent = tasks[parent_start:child_start]
    assert 'path: "{{ live_vm_host_worker_state_root }}/slots"' in parent
    assert "owner: root" in parent
    assert "group: root" in parent
    assert 'mode: "0711"' in parent
    assert 'install -d -o root -g root -m 0711 "$state_root/slots"' in installer


def _exercise_source_link_helper(
    tmp_path: Path, *, preexisting: bool
) -> subprocess.CompletedProcess:
    source = tmp_path / "source"
    source.mkdir()
    link = tmp_path / "kdive"
    if preexisting:
        link.symlink_to(source, target_is_directory=True)
    command = r"""
source "$1"
_prepare_source_link "$2" "$3"
[[ -L "$3" ]]
_cleanup_source_link
if [[ "$4" == preexisting ]]; then
  [[ -L "$3" ]]
else
  [[ ! -e "$3" && ! -L "$3" ]]
fi
"""
    return subprocess.run(
        [
            "/bin/bash",
            "-c",
            command,
            "bash",
            str(INSTALLER),
            str(source),
            str(link),
            "preexisting" if preexisting else "created",
        ],
        check=False,
        capture_output=True,
        text=True,
    )


def test_installer_preserves_preexisting_matching_source_link(tmp_path: Path) -> None:
    result = _exercise_source_link_helper(tmp_path, preexisting=True)
    assert result.returncode == 0, result.stderr


def test_installer_removes_only_source_link_created_by_this_run(tmp_path: Path) -> None:
    result = _exercise_source_link_helper(tmp_path, preexisting=False)
    assert result.returncode == 0, result.stderr


def _select_libvirt_tuple(
    tmp_path: Path, *, os_release: str, binaries: tuple[str, ...]
) -> subprocess.CompletedProcess:
    release = tmp_path / "os-release"
    release.write_text(os_release, encoding="utf-8")
    binary_dir = tmp_path / "bin"
    binary_dir.mkdir()
    for binary in binaries:
        path = binary_dir / binary
        path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        path.chmod(0o755)
    command = r"""
source "$1"
PATH="$2"
_select_libvirt_tuple "$3"
printf '%s\n' "$_libvirt_daemon" "$_libvirt_config" "$_libvirt_socket" \
  "$_libvirt_pid" "$_libvirt_uri"
"""
    return subprocess.run(
        ["/bin/bash", "-c", command, "bash", str(INSTALLER), str(binary_dir), str(release)],
        check=False,
        capture_output=True,
        text=True,
    )


def test_installer_selects_debian_monolithic_tuple(tmp_path: Path) -> None:
    result = _select_libvirt_tuple(
        tmp_path, os_release='ID=ubuntu\nID_LIKE="debian"\n', binaries=("libvirtd",)
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        "libvirtd",
        "libvirtd-live.conf",
        "libvirt-sock",
        "libvirtd.pid",
        "qemu+unix:///session?socket=/run/kdive/live-libvirt/libvirt/libvirt-sock",
    ]


def test_installer_selects_redhat_modular_tuple(tmp_path: Path) -> None:
    result = _select_libvirt_tuple(
        tmp_path, os_release='ID=fedora\nID_LIKE="rhel fedora"\n', binaries=("virtqemud",)
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        "virtqemud",
        "virtqemud-live.conf",
        "virtqemud-sock",
        "virtqemud.pid",
        "qemu+unix:///session?socket=/run/kdive/live-libvirt/libvirt/virtqemud-sock",
    ]


def test_installer_selects_suse_modular_tuple(tmp_path: Path) -> None:
    result = _select_libvirt_tuple(
        tmp_path, os_release='ID=sles\nID_LIKE="suse"\n', binaries=("virtqemud",)
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        "virtqemud",
        "virtqemud-live.conf",
        "virtqemud-sock",
        "virtqemud.pid",
        "qemu+unix:///session?socket=/run/kdive/live-libvirt/libvirt/virtqemud-sock",
    ]


def test_installer_rejects_unsupported_distro_family(tmp_path: Path) -> None:
    result = _select_libvirt_tuple(tmp_path, os_release="ID=arch\n", binaries=())
    assert result.returncode != 0
    assert "unsupported distro family" in result.stderr


def test_installer_rejects_missing_selected_daemon(tmp_path: Path) -> None:
    result = _select_libvirt_tuple(tmp_path, os_release="ID=debian\nID_LIKE=debian\n", binaries=())
    assert result.returncode != 0
    assert "selected Debian-family libvirtd executable is missing" in result.stderr


def test_installer_and_ansible_install_the_same_fixed_files() -> None:
    installer = _text(INSTALLER)
    tasks = _text(MAIN_TASKS)
    names = (
        "kdive-live-worker-gate",
        "kdive-live-worker-lifecycle",
        "kdive-live-worker@.service",
        "kdive-live-worker-lifecycle.socket",
        "kdive-live-worker-lifecycle@.service",
        "libvirtd-live.conf",
        "live-worker-libvirt.env",
        "live-worker-lifecycle.conf",
    )
    for name in names:
        assert name in installer
        assert name in tasks
    for destination in ("/usr/local/libexec/", "/etc/systemd/system/", "/etc/kdive/"):
        assert destination in installer
        assert destination in tasks


def test_installer_and_ansible_pin_equivalent_authority_modes() -> None:
    installer = _text(INSTALLER)
    tasks = _text(MAIN_TASKS)
    for mode in ("0700", "0711", "0750", "2770", "0600", "0755", "0644", "0640", "0444"):
        assert mode in installer
        assert f'"{mode}"' in tasks


def test_installer_and_ansible_agree_on_credentials_directory_mode() -> None:
    """Two writers set /etc/kdive/credentials's mode: the installer's `install -d` and the
    imported `worker_install_dirs.yml` task. A mismatch makes each run undo the other's write,
    so the task reports `changed` forever instead of converging (#2514)."""
    installer = _text(INSTALLER)
    tasks = _text(MAIN_TASKS)

    installer_match = re.search(
        r"^install -d -o root -g root -m (\d+) /etc/kdive/credentials$",
        installer,
        re.MULTILINE,
    )
    assert installer_match, "installer no longer creates /etc/kdive/credentials as pinned"

    tasks_match = re.search(r'\{path: /etc/kdive/credentials, mode: "(\d+)"\}', tasks)
    assert tasks_match, "ansible task no longer creates /etc/kdive/credentials as pinned"

    assert installer_match.group(1) == tasks_match.group(1), (
        "the installer and the Ansible task disagree on /etc/kdive/credentials's mode "
        f"({installer_match.group(1)!r} vs {tasks_match.group(1)!r})"
    )


def test_libvirt_config_and_shared_provider_directories_are_fixed() -> None:
    for name in ("libvirtd-live.conf", "virtqemud-live.conf"):
        config = _text(SYSTEMD / name)
        assert 'unix_sock_group = "kdive-live-libvirt"' in config
        assert 'unix_sock_rw_perms = "0770"' in config
        assert 'unix_sock_dir = "/run/kdive/live-libvirt/libvirt"' in config
    tasks = _text(MAIN_TASKS)
    provisioning = tasks + _text(DEFAULTS)
    assert "XDG_RUNTIME_DIR=/run/kdive/live-libvirt" in tasks
    assert "/usr/sbin/libvirtd --daemon --config /etc/kdive/libvirtd-live.conf" in tasks
    assert "virtqemud" not in provisioning
    for path in (
        "/run/kdive/live-libvirt",
        "/var/lib/kdive/rootfs",
        "/var/lib/kdive/console",
        "/var/lib/kdive/pcap",
        "/var/lib/kdive/build",
        "/var/lib/kdive/install",
        "/var/lib/kdive/fixtures/local-libvirt",
    ):
        assert path in provisioning


def test_session_libvirtd_has_system_manager_credentials() -> None:
    tasks = yaml.safe_load(_text(MAIN_TASKS))
    install = next(
        t for t in tasks if t["name"] == "Install the boot-persistent session libvirtd system unit"
    )
    unit = install["ansible.builtin.copy"]
    assert unit["dest"] == "/etc/systemd/system/kdive-libvirtd-live.service"
    assert unit["owner"] == unit["group"] == "root"
    content = unit["content"]
    assert "User={{ live_vm_host_operator_user }}" in content
    assert "Group={{ live_vm_host_operator_user }}" in content
    assert "SupplementaryGroups=kvm {{ live_vm_host_worker_libvirt_group }}" in content
    assert "ExecStart=/usr/sbin/libvirtd --daemon" in content
    assert "WantedBy=multi-user.target" in content
    assert "After=systemd-tmpfiles-setup.service" in content
    for name in (
        "Enable the boot-persistent session libvirtd system unit",
        "Start the operator-owned dedicated session libvirtd",
    ):
        task = next(t for t in tasks if t["name"] == name)
        assert task["ansible.builtin.systemd_service"].get("scope", "system") == "system"
        assert "become_user" not in task
    assert not any(
        t["name"] == "Ensure the runner's systemd user unit directory exists" for t in tasks
    )


def test_session_libvirtd_unit_matches_the_installer_limits() -> None:
    """#3868: libvirt sets RLIMIT_MEMLOCK for a ppc64 guest; the boot unit must allow it."""
    tasks = yaml.safe_load(_text(MAIN_TASKS))
    install = _task(tasks, "Install the boot-persistent session libvirtd system unit")
    content = cast(dict[str, str], install["ansible.builtin.copy"])["content"]
    service = content.split("[Service]\n", 1)[1].split("\n[", 1)[0].splitlines()
    assert "LimitMEMLOCK=infinity" in service
    assert "LimitCORE=infinity" in service
    assert "prlimit --memlock=unlimited --core=unlimited --" in _text(INSTALLER)


def _session_libvirtd_memlock_tasks() -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    tasks = yaml.safe_load(_text(VERIFY_TASKS))
    names = [t["name"] for t in tasks]
    pid = _task(tasks, "Read the selected session libvirtd main PID")
    limit = _task(tasks, "Read the selected session libvirtd locked-memory limit")
    check = _task(tasks, "Require an unlimited selected session libvirtd memlock limit")
    live = names.index("Verify the selected session libvirtd process is live")
    assert live < names.index(pid["name"]) < names.index(limit["name"]) < names.index(check["name"])
    return pid, limit, check


def test_verify_reads_the_running_session_libvirtd_memlock_limit() -> None:
    """#3868: a daemon started before the unit carried the limit keeps the old 8 MiB limit."""
    pid, limit, check = _session_libvirtd_memlock_tasks()
    assert pid["ansible.builtin.command"]["argv"] == [
        "systemctl",
        "show",
        "--property=MainPID",
        "--value",
        "kdive-libvirtd-live.service",
    ]
    assert "become_user" not in pid
    assert limit["ansible.builtin.command"]["argv"] == [
        "prlimit",
        "--memlock",
        "--noheadings",
        "--output=SOFT,HARD",
        "--pid={{ live_vm_host_system_libvirt_main_pid.stdout }}",
    ]
    # prlimit localizes "unlimited" through gettext.
    assert limit["environment"] == {"LC_ALL": "C"}
    assert limit["changed_when"] is False
    message = check["ansible.builtin.assert"]["fail_msg"]
    for evidence in ("#3868", "Drain", "systemctl restart kdive-libvirtd-live.service", "rerun"):
        assert evidence in message


@pytest.mark.parametrize(
    "main_pid,limits,allowed",
    [
        ("4242", "unlimited unlimited\n", True),
        ("4242", "8388608 8388608\n", False),
        ("4242", "unlimited 8388608\n", False),
        ("0", "", False),
        ("", "", False),
    ],
)
def test_verify_refuses_a_session_libvirtd_without_unlimited_memlock(
    main_pid: str, limits: str, allowed: bool
) -> None:
    _, limit, check = _session_libvirtd_memlock_tasks()
    environment = Environment(undefined=StrictUndefined)
    context: dict[str, object] = {
        "live_vm_host_system_libvirt_main_pid": {"stdout": main_pid},
    }
    if bool(environment.compile_expression(limit["when"])(**context)):
        context["live_vm_host_system_libvirt_memlock"] = {"stdout": limits}
    # Ansible's assert stops at the first false condition, so a skipped read is never consulted.
    verdicts = (
        bool(environment.compile_expression(expression)(**context))
        for expression in check["ansible.builtin.assert"]["that"]
    )
    assert all(verdicts) is allowed


@pytest.mark.parametrize(
    "state,allowed",
    [("active", False), ("activating", False), ("inactive", True), ("failed", True)],
)
def test_legacy_session_migration_refuses_active_unit(state: str, allowed: bool) -> None:
    tasks = yaml.safe_load(_text(MAIN_TASKS))
    guard = next(
        t for t in tasks if t["name"] == "Refuse automatic takeover from the legacy user unit"
    )
    evaluate = Environment(undefined=StrictUndefined).compile_expression(
        guard["ansible.builtin.assert"]["that"][0]
    )
    assert bool(evaluate(live_vm_host_legacy_libvirt_state={"stdout": state})) is allowed
    assert tasks.index(guard) < next(
        i
        for i, t in enumerate(tasks)
        if t["name"] == "Reconcile the selected libvirt tuple under a protected hierarchy"
    )


@pytest.mark.parametrize(
    "live,pid,owner,allowed",
    [
        (False, "", "0", True),
        (True, "31", "31", True),
        (True, "31", "0", False),
        (True, "31", "32", False),
    ],
)
def test_session_migration_refuses_unmanaged_daemon(
    live: bool, pid: str, owner: str, allowed: bool
) -> None:
    tasks = yaml.safe_load(_text(MAIN_TASKS))
    guard = next(
        t for t in tasks if t["name"] == "Refuse takeover of an unmanaged selected session daemon"
    )
    expression = guard["ansible.builtin.assert"]["that"][0]
    evaluate = Environment(undefined=StrictUndefined).compile_expression(expression)
    assert (
        bool(
            evaluate(
                live_vm_host_worker_libvirtd_live=live,
                live_vm_host_worker_libvirtd_pid=pid,
                live_vm_host_system_libvirt_pid={"stdout": owner},
            )
        )
        is allowed
    )
    assert tasks.index(guard) < next(
        i
        for i, t in enumerate(tasks)
        if t["name"] == "Remove only the inactive legacy selected user unit"
    )


@pytest.mark.parametrize(
    "metadata,allowed",
    [
        ({"exists": False}, True),
        ({"exists": True, "isreg": True, "islnk": False, "pw_name": "operator"}, True),
        ({"exists": True, "isreg": True, "islnk": False, "pw_name": "other"}, False),
        ({"exists": True, "isreg": False, "islnk": True, "pw_name": "operator"}, False),
    ],
)
def test_session_migration_retirement_checks_file_owner(
    metadata: dict[str, object], allowed: bool
) -> None:
    tasks = yaml.safe_load(_text(MAIN_TASKS))
    task = next(
        t
        for t in tasks
        if t["name"] == "Require a regular operator-owned legacy unit before retirement"
    )
    env = Environment(undefined=StrictUndefined)
    assert (
        all(
            env.compile_expression(clause)(
                live_vm_host_legacy_libvirt_unit={"stat": metadata},
                live_vm_host_operator_user="operator",
            )
            for clause in task["ansible.builtin.assert"]["that"]
        )
        is allowed
    )


@pytest.mark.parametrize("mode", ["kvm", "tcg", "empty", "malformed", "missing", "error"])
def test_selected_endpoint_native_kvm_probe(mode: str, monkeypatch: pytest.MonkeyPatch) -> None:
    import sys
    from types import SimpleNamespace

    tasks = yaml.safe_load(_text(VERIFY_TASKS))
    task = next(
        t for t in tasks if t["name"] == "Verify native KVM on the selected libvirt endpoints"
    )
    assert task["become_user"] == "{{ item.user }}"
    assert task["loop"][0]["uri"] == "{{ live_vm_host_worker_libvirt_uri }}"
    assert task["loop"][1]["uri"] == "{{ live_vm_host_authority_libvirt_uri }}"
    assert task["loop"][1]["user"] == "{{ live_vm_host_authority_account }}"
    script = task["ansible.builtin.command"]["argv"][2]
    closed = []
    xml = (
        "<capabilities><host><cpu><arch>x86_64</arch></cpu></host>"
        "<guest><os_type>hvm</os_type><arch name='x86_64'><emulator>/qemu</emulator>"
        f"<domain type='{mode}'/></arch></guest><guest><os_type>hvm</os_type>"
        "<arch name='ppc64le'><emulator>/qemu-ppc</emulator><domain type='qemu'/>"
        "</arch></guest></capabilities>"
    )

    def capabilities() -> str:
        if mode == "error":
            raise RuntimeError("capability request failed")
        return "" if mode == "empty" else "<broken" if mode == "malformed" else xml

    connection = SimpleNamespace(getCapabilities=capabilities, close=lambda: closed.append(True))

    def open_endpoint(uri: str) -> object:
        assert uri == "test:///selected"
        return None if mode == "missing" else connection

    monkeypatch.setitem(sys.modules, "libvirt", SimpleNamespace(open=open_endpoint))
    monkeypatch.setattr(sys, "argv", ["probe", "test:///selected", "operator"])
    if mode == "kvm":
        exec(script, {})
    else:
        with pytest.raises(RuntimeError if mode == "error" else SystemExit):
            exec(script, {})
    assert closed == ([] if mode == "missing" else [True])


def test_live_vm_host_packages_declare_kmod_for_host_depmod() -> None:
    """`depmod` (from `kmod`) is a hard requirement for host-side module indexing (ADR-0346,
    #2300); a genuinely fresh host provisioned from this role alone must have it (#2331)."""
    defaults = _yaml(DEFAULTS)
    packages = defaults["live_vm_host_packages"]
    assert isinstance(packages, list)
    assert "kmod" in packages


def test_local_worker_host_packages_provision_openssl_and_zlib_headers_per_family() -> None:
    """grpcio's ppc64le source build needs the system OpenSSL/zlib development headers on every
    supported distro family, not just the flags that select them (#2666)."""
    defaults = _yaml(DEFAULTS)
    debian_packages = defaults["live_vm_host_packages"]
    redhat_packages = defaults["local_worker_host_packages_redhat"]
    suse_packages = defaults["local_worker_host_packages_suse"]
    assert isinstance(debian_packages, list)
    assert isinstance(redhat_packages, list)
    assert isinstance(suse_packages, list)
    assert "libssl-dev" in debian_packages
    assert "zlib1g-dev" in debian_packages
    assert "openssl-devel" in redhat_packages
    assert "zlib-devel" in redhat_packages
    assert "libopenssl-devel" in suse_packages
    assert "zlib-devel" in suse_packages


def test_local_worker_host_packages_provision_pip_module_prerequisites_per_family() -> None:
    """tasks/uv.yml runs ansible.builtin.pip against /usr/bin/python3, which imports both pip
    and packaging there; python3-pip does not pull packaging in on Fedora 44 (#2906)."""
    defaults = _yaml(DEFAULTS)
    for family_list in (
        "live_vm_host_packages",
        "local_worker_host_packages_redhat",
        "local_worker_host_packages_suse",
    ):
        packages = defaults[family_list]
        assert isinstance(packages, list)
        assert {"python3-pip", "python3-packaging"} <= set(packages), family_list


def test_redhat_worker_provisions_python_headers_for_locked_venv() -> None:
    defaults = _yaml(DEFAULTS)
    packages = defaults["local_worker_host_packages_redhat"]
    assert isinstance(packages, list)
    assert "python3-devel" in packages


def test_el10_guestfs_builder_runs_after_its_host_dependencies() -> None:
    defaults = _yaml(LOCAL_WORKER / "defaults/main.yml")
    packages = defaults["local_worker_host_guestfs_packages_el10"]
    assert isinstance(packages, list)
    assert {
        "python3.14",
        "python3.14-devel",
        "libguestfs-devel",
        "dnf-plugins-core",
        "rpm-build",
        "cpio",
    } <= set(packages)
    tasks = yaml.safe_load((LOCAL_WORKER / "tasks/packages_redhat.yml").read_text())
    install = next(task for task in tasks if task["name"].startswith("Install the EL10 Python"))
    build = next(task for task in tasks if task["name"].startswith("Build the EL10 Python"))
    assert tasks.index(install) < tasks.index(build)
    assert (
        install["when"]
        == build["when"]
        == [
            "ansible_facts['distribution'] in ['RedHat', 'Rocky', 'AlmaLinux']",
            "ansible_facts['distribution_major_version'] | int == 10",
        ]
    )
    assert build["ansible.builtin.script"] == "build-el10-guestfs-binding.sh"
    assert (LOCAL_WORKER / "files/build-el10-guestfs-binding.sh").is_file()


def _el10_source_download(
    tmp_path: Path, distro: str, arch: str = "x86_64", dnf_exit: int = 0
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    release = tmp_path / "os-release"
    release.write_text(f"ID={distro}\n", encoding="utf-8")
    arguments = tmp_path / "dnf-args"
    script = _text(LOCAL_WORKER / "files/build-el10-guestfs-binding.sh")
    block = script[script.index("  source_nevr=") : script.index("  [[ -f $stage/$source_rpm")]
    block = block.replace("/etc/os-release", '"$1"')
    command = (
        r"""
set -euo pipefail
source_rpm=libguestfs-1.58.1-9.el10_2.src.rpm
stage="$2/source directory"
rpm() { printf '%s\n' "$TEST_ARCH"; }
dnf() { printf '%s\n' "$@" > "$DNF_ARGS"; return "$DNF_EXIT"; }
"""
        + block
    )
    result = subprocess.run(
        ["bash", "-c", command, "bash", str(release), str(tmp_path)],
        env={
            **os.environ,
            "TEST_ARCH": arch,
            "DNF_ARGS": str(arguments),
            "DNF_EXIT": str(dnf_exit),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    return result, arguments.read_text().splitlines() if arguments.exists() else []


@pytest.mark.parametrize(
    ("distro", "arch", "repository"),
    [
        ("rocky", "x86_64", "appstream-source"),
        ("almalinux", "x86_64", "appstream-source"),
        ("rhel", "x86_64", "rhel-10-for-x86_64-appstream-source-rpms"),
        ("rhel", "ppc64le", "rhel-10-for-ppc64le-appstream-source-rpms"),
    ],
)
def test_el10_guestfs_download_uses_only_distribution_source(
    tmp_path: Path, distro: str, arch: str, repository: str
) -> None:
    result, arguments = _el10_source_download(tmp_path, distro, arch)
    assert result.returncode == 0, result.stderr
    # --repo disables other enabled repos as well as avoiding disabled third-party sources.
    assert arguments == [
        "-q",
        "download",
        "--source",
        f"--repo={repository}",
        "--destdir",
        str(tmp_path / "source directory"),
        "libguestfs-1.58.1-9.el10_2",
    ]


def test_el10_guestfs_source_download_rejects_unsupported_distro(tmp_path: Path) -> None:
    result, arguments = _el10_source_download(tmp_path, "fedora")
    assert result.returncode != 0
    assert "does not support distribution: fedora" in result.stderr
    assert not arguments


def test_el10_guestfs_source_download_propagates_failure(tmp_path: Path) -> None:
    result, arguments = _el10_source_download(tmp_path, "rocky", dnf_exit=17)
    assert result.returncode == 17
    assert arguments


def test_el10_rootfs_tools_are_provisioned_without_changing_other_redhat_hosts() -> None:
    tasks = yaml.safe_load(_text(ROLE.parent / "libvirt_stack/tasks/main.yml"))
    tools = next(task for task in tasks if task["name"] == "Install EL10 rootfs build tools")
    assert tools["ansible.builtin.dnf"]["name"] == "guestfs-tools"
    assert tools["when"] == [
        "ansible_facts['distribution'] in ['RedHat', 'Rocky', 'AlmaLinux']",
        "ansible_facts['distribution_major_version'] | int == 10",
    ]


def test_local_host_links_el10_binding_into_checkout_venv() -> None:
    play = yaml.safe_load(_text(LOCAL_PLAY))[0]
    python = Environment(undefined=StrictUndefined).from_string(
        play["vars"]["local_libvirt_host_guestfs_python"]
    )
    for distribution, major, expected in (
        ("Rocky", "10", "/usr/bin/python3.14"),
        ("RedHat", "10", "/usr/bin/python3.14"),
        ("AlmaLinux", "10", "/usr/bin/python3.14"),
        ("Fedora", "44", "/usr/bin/python3"),
        ("Rocky", "9", "/usr/bin/python3"),
    ):
        facts = {"distribution": distribution, "distribution_major_version": major}
        assert python.render(ansible_facts=facts).strip() == expected

    tasks = play["tasks"]
    named = {task["name"]: task for task in tasks}
    source = named["Read the system guestfs module directory"]
    site = named["Read the project venv site-packages directory"]
    link = named["Link the system guestfs binding into the project venv"]
    verify = named["Verify the linked guestfs binding imports from the project venv"]
    assert source["ansible.builtin.command"]["argv"][0] == "{{ local_libvirt_host_guestfs_python }}"
    assert tasks.index(source) < tasks.index(site) < tasks.index(link) < tasks.index(verify)


def test_provider_authority_host_packages_provision_openssl_and_zlib_headers_per_family() -> None:
    """The provider-authority host's root `uv sync` shares the same source-build gap (#2666)."""
    defaults = yaml.safe_load(_text(PROVIDER_AUTHORITY / "defaults/main.yml"))
    packages = defaults["provider_authority_host_packages"]
    assert "libssl-dev" in packages["Debian"]
    assert "zlib1g-dev" in packages["Debian"]
    assert "openssl-devel" in packages["RedHat"]
    assert "zlib-devel" in packages["RedHat"]


def test_ubuntu_native_runner_provisions_extractor_for_refresh_account() -> None:
    tasks = yaml.safe_load((LOCAL_WORKER / "tasks/packages_debian.yml").read_text())
    block = next(
        task for task in tasks if task["name"] == "Prepare the native x86 Ubuntu kernel extractor"
    )
    assert block["when"] == [
        "ansible_facts['distribution'] == 'Ubuntu'",
        "ansible_facts['architecture'] == 'x86_64'",
    ]
    install, inspect, require, link, verify = block["block"]
    assert install["ansible.builtin.apt"]["name"] == "linux-headers-{{ ansible_kernel }}"
    extractor = "/usr/src/linux-headers-{{ ansible_kernel }}/scripts/extract-vmlinux"
    assert inspect["ansible.builtin.stat"]["path"] == extractor
    assert require["ansible.builtin.assert"]["that"] == [
        "local_worker_host_extract_vmlinux.stat.exists",
        "local_worker_host_extract_vmlinux.stat.executable",
    ]
    assert link["ansible.builtin.file"] == {
        "src": extractor,
        "dest": "/usr/local/bin/extract-vmlinux",
        "state": "link",
    }
    argv = verify["ansible.builtin.command"]["argv"]
    assert argv[:4] == ["/usr/sbin/runuser", "-u", "{{ local_worker_host_operator_user }}", "--"]
    assert "command -v extract-vmlinux" in argv[-1]
    runner_tasks = yaml.safe_load(MAIN_TASKS.read_text())
    runner_import = next(
        task for task in runner_tasks if task["name"] == "Import reusable Debian worker packages"
    )
    assert runner_import["vars"]["local_worker_host_operator_user"] == (
        "{{ live_vm_host_operator_user }}"
    )


def test_fedora_worker_packages_declare_a_container_runtime_behind_a_fedora_gate() -> None:
    """Fedora hosts need a runtime for the compose stack and testcontainers (#2505).

    Neither package can join `local_worker_host_packages_redhat`: that list installs on every
    `os_family == 'RedHat'` host and `preflight.yml` admits RHEL, Rocky and AlmaLinux, none of
    which package a Docker engine at all. An ungated addition would fail `dnf` there, so the
    gate is part of the contract, not an implementation detail.
    """
    defaults = _yaml(DEFAULTS)
    _assert_no_docker_provider(defaults, "local_worker_host_packages_redhat")
    _assert_runtime_tasks(
        "packages_redhat.yml",
        module="ansible.builtin.dnf",
        distribution="Fedora",
        compose=("local_worker_host_compose_packages_fedora", ["docker-compose"]),
        engine=("local_worker_host_engine_packages_fedora", ["moby-engine"]),
        register="local_worker_host_docker_provider_redhat",
    )


def test_tumbleweed_worker_packages_declare_a_container_runtime_behind_a_tumbleweed_gate() -> None:
    """Tumbleweed hosts need a runtime for the compose stack and testcontainers (#2505).

    `preflight.yml` admits SLES on the same `os_family == 'Suse'` route, and SLES ships Docker
    in the Containers Module rather than the base product, so these packages carry the same
    distribution gate the Fedora ones do.
    """
    defaults = _yaml(DEFAULTS)
    _assert_no_docker_provider(defaults, "local_worker_host_packages_suse")
    _assert_runtime_tasks(
        "packages_suse.yml",
        module="community.general.zypper",
        distribution="openSUSE Tumbleweed",
        compose=("local_worker_host_compose_packages_tumbleweed", ["docker-compose"]),
        engine=("local_worker_host_engine_packages_tumbleweed", ["docker"]),
        register="local_worker_host_docker_provider_suse",
    )


# Every package that would put /usr/bin/docker on the host. None may appear in a family-wide
# list: those install before the probe task, so one of them there recreates the ordering defect
# the probe exists to prevent — the probe would see a provider and skip the engine forever.
DOCKER_PROVIDERS = frozenset(
    {"docker", "docker-cli", "docker.io", "moby-engine", "podman-docker", "docker-compose"}
)


def _assert_no_docker_provider(defaults: dict[str, object], variable: str) -> None:
    packages = defaults[variable]
    assert isinstance(packages, list)
    assert not DOCKER_PROVIDERS.intersection(packages), variable


def _assert_runtime_tasks(
    task_file: str,
    *,
    module: str,
    distribution: str,
    compose: tuple[str, list[str]],
    engine: tuple[str, list[str]],
    register: str,
) -> None:
    """The compose plugin and the engine carry different gates, and the difference is the
    contract: the plugin is the only source of `docker compose`, so it installs on every host of
    its distribution, while the engine is skipped where /usr/bin/docker already has a provider it
    would conflict with. Each family registers the probe under its own name, so a skipped sibling
    task cannot leave a stale value behind."""
    defaults = _yaml(DEFAULTS)
    tasks = yaml.safe_load((LOCAL_WORKER / "tasks" / task_file).read_text("utf-8"))
    distribution_gate = f"ansible_facts['distribution'] == '{distribution}'"

    def _one(variable: str) -> dict[str, object]:
        declared = "{{ " + variable + " }}"
        found = [task for task in tasks if task.get(module, {}).get("name") == declared]
        assert len(found) == 1, f"{task_file}: {variable}"
        return cast(dict[str, object], found[0])

    for variable, expected in (compose, engine):
        assert defaults[variable] == expected

    assert _one(compose[0])["when"] == distribution_gate
    assert _one(engine[0])["when"] == [distribution_gate, f"not {register}.stat.exists"]

    probes = [
        task
        for task in tasks
        if task.get("ansible.builtin.stat", {}).get("path") == "/usr/bin/docker"
    ]
    assert len(probes) == 1, task_file
    assert probes[0]["register"] == register
    # Probe, then engine, then plugin. Installing the plugin first would resolve its engine
    # dependency by pulling the CLI package that owns /usr/bin/docker, and the probe would then
    # suppress the engine install on this and every later run.
    assert tasks.index(probes[0]) < tasks.index(_one(engine[0])) < tasks.index(_one(compose[0]))
    for task in tasks:
        assert task["tags"] == ["authority_prerequisites"], task["name"]


def test_ansible_provisions_and_verifies_worker_accessible_fixture_catalog() -> None:
    tasks = _text(MAIN_TASKS)
    verify = _text(VERIFY_TASKS)
    assert "Create the fixed worker fixture catalog" in tasks
    assert "{{ role_path }}/../../../../fixtures/local-libvirt/{{ item }}" in tasks
    start = tasks.index("Install exact fixed worker fixture files")
    end = tasks.index("Install the fixed live-worker executables", start)
    assert "remote_src: true" not in tasks[start:end]
    assert "live_vm_host_worker_fixture_catalog" in tasks
    assert "Verify workers can access installed Python and provider paths" in verify
    assert "/opt/kdive-live-worker-lifecycle/.venv/bin/python" in verify
    assert "import guestfs, pathlib, kdive" in verify
    assert "/var/lib/kdive/build" in verify
    assert "Verify every worker can read every host kernel" in verify
    assert "Verify every worker can use the KVM device" in verify


def test_worker_access_verification_uses_the_shell_builtin_test() -> None:
    verify = _text(VERIFY_TASKS)
    start = verify.index("- name: Verify workers can access installed Python and provider paths")
    end = verify.index("- name: Verify every worker can read every host kernel", start)
    access_check = verify[start:end]

    assert "/bin/sh -c 'test -x" in access_check
    assert "/usr/bin/test" not in access_check
    assert "test -w /var/lib/kdive/build" in access_check


def test_socket_namespaces_are_traversable_but_not_worker_writable() -> None:
    installer = _text(INSTALLER)
    tasks = _text(MAIN_TASKS)
    verify = _text(VERIFY_TASKS)

    assert "_lock_libvirt_runtime /run/kdive /run/kdive/live-libvirt" in installer
    assert 'chmod 0755 "$runtime_parent"' in installer
    assert 'chmod 0750 "$runtime_root"' in installer
    assert "-m 2770" in installer

    parent = tasks[
        tasks.index("- name: Create the protected runtime parent") : tasks.index(
            "- name: Create the protected session-libvirt socket namespaces"
        )
    ]
    assert "path: /run/kdive" in parent
    assert "owner: root" in parent
    assert "group: root" in parent
    assert 'mode: "0755"' in parent

    namespaces = tasks[
        tasks.index("- name: Create the protected session-libvirt socket namespaces") : tasks.index(
            "- name: Create group-writable provider data directories"
        )
    ]
    assert 'mode: "0750"' in namespaces
    assert "live_vm_host_worker_libvirt_runtime + '/libvirt'" in namespaces

    provider_data = tasks[
        tasks.index("- name: Create group-writable provider data directories") : tasks.index(
            "- name: Install the fixed live-worker executables"
        )
    ]
    assert 'mode: "2770"' in provider_data
    assert "live_vm_host_worker_shared_directories" in provider_data

    for path in (
        "/run/kdive",
        "/run/kdive/live-libvirt",
        "/run/kdive/live-libvirt/libvirt",
    ):
        assert path in verify
    assert "Assert the runtime parent and socket namespace authority" in verify
    assert "Prove a worker cannot write protected socket namespaces" in verify
    assert "/usr/bin/test ! -w {{ item }}" in verify
    assert 'mode == "0755"' in verify
    assert 'mode == "0750"' in verify
    assert "/run/kdive/live-worker-lifecycle.sock" in verify
    assert 'mode == "0660"' in verify


def test_installer_rejects_libvirt_child_symlink_without_touching_target(tmp_path: Path) -> None:
    runtime_parent = tmp_path / "kdive"
    runtime_root = runtime_parent / "live-libvirt"
    runtime_root.mkdir(parents=True)
    external_target = tmp_path / "external"
    external_target.mkdir(mode=0o711)
    target_before = external_target.stat()
    (runtime_root / "libvirt").symlink_to(external_target, target_is_directory=True)
    command = r"""
source "$1"
_lock_libvirt_runtime "$2" "$3" "$4" "$5" "$4"
"""

    result = subprocess.run(
        [
            "/bin/bash",
            "-c",
            command,
            "bash",
            str(INSTALLER),
            str(runtime_parent),
            str(runtime_root),
            str(os.getuid()),
            str(os.getgid()),
        ],
        check=False,
        capture_output=True,
        text=True,
    )

    target_after = external_target.stat()
    assert result.returncode != 0
    assert "libvirt runtime child must be a real directory" in result.stderr
    assert (runtime_root / "libvirt").is_symlink()
    assert runtime_root.stat().st_uid == os.getuid()
    assert stat.S_IMODE(runtime_root.stat().st_mode) == 0o750
    assert (target_after.st_uid, target_after.st_gid, stat.S_IMODE(target_after.st_mode)) == (
        target_before.st_uid,
        target_before.st_gid,
        stat.S_IMODE(target_before.st_mode),
    )


def test_ansible_materializes_only_debian_libvirt_tuple() -> None:
    defaults = _text(DEFAULTS)
    tasks = _text(MAIN_TASKS)
    verify = _text(VERIFY_TASKS)
    assert "libvirtd-live.conf" in tasks
    assert "libvirt-sock" in defaults + tasks + verify
    assert "libvirtd.pid" in tasks
    assert "virtqemud" not in defaults + tasks + verify
    assert "pgrep" in verify and "libvirtd" in verify
    assert "--pidfile /run/kdive/live-libvirt/libvirt/libvirtd.pid" in verify


def test_selected_uri_file_is_public_root_owned_and_verified() -> None:
    installer = _text(INSTALLER)
    tasks = _text(MAIN_TASKS)
    verify = _text(VERIFY_TASKS)
    path = "/etc/kdive/live-worker-libvirt.env"
    for text in (installer, tasks, verify):
        assert path in text
    assert "printf 'KDIVE_LIBVIRT_URI=%s\\n' \"$_libvirt_uri\"" in installer
    assert "install -o root -g root -m 0644" in installer
    assert "KDIVE_LIBVIRT_URI={{ live_vm_host_worker_libvirt_uri }}" in tasks
    assert 'mode: "0644"' in tasks
    assert "owner: root" in tasks and "group: root" in tasks
    assert 'mode == "0644"' in verify


def test_installer_validates_selected_daemon_pid_and_socket_authority() -> None:
    source = _text(INSTALLER)
    assert '--pid-file "$libvirt_pid_path"' in source
    assert 'kill -0 "$_libvirt_tuple_pid"' in source
    assert "[[ ! -S $socket_path || -L $socket_path ]]" in source
    assert "stat -c '%u:%g:%a' \"$socket_path\"" in source
    assert '"$operator_uid:$group_gid:770"' in source


def _reconcile_libvirt_tuple(
    socket_path: Path, pid_path: Path, daemon: str
) -> subprocess.CompletedProcess[str]:
    command = r"""
source "$1"
_reconcile_libvirt_tuple "$2" "$3" "$4" "$5" "$6"
printf '%s\n' "$_libvirt_tuple_action"
"""
    return subprocess.run(
        [
            "/bin/bash",
            "-c",
            command,
            "bash",
            str(INSTALLER),
            str(socket_path),
            str(pid_path),
            daemon,
            str(os.getuid()),
            str(os.getgid()),
        ],
        check=False,
        capture_output=True,
        text=True,
    )


def _stale_unix_socket(path: Path) -> None:
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(path))
    path.chmod(0o770)


def test_installer_clears_only_proven_stale_selected_tuple(short_socket_dir: Path) -> None:
    socket_path = short_socket_dir / "libvirt-sock"
    pid_path = short_socket_dir / "libvirtd.pid"
    _stale_unix_socket(socket_path)
    pid_path.write_text("999999999\n", encoding="utf-8")

    result = _reconcile_libvirt_tuple(socket_path, pid_path, "libvirtd")

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "start"
    assert not socket_path.exists()
    assert not pid_path.exists()
    source = _text(INSTALLER)
    assert "if [[ $libvirt_tuple_action == start ]]" in source
    assert 'runuser -u "$operator"' in source


def test_installer_launches_session_libvirt_with_unlimited_process_limits() -> None:
    source = _text(INSTALLER)

    assert 'prlimit --memlock=unlimited --core=unlimited -- runuser -u "$operator"' in source


def test_installer_waits_for_daemon_readiness_before_relocking_the_runtime() -> None:
    source = _text(INSTALLER)
    start = source[source.index("_start_libvirt_daemon() {") :]
    start = start[: start.index("\n}\n")]

    launch = start.index("--daemon")
    wait = start.index("_await_libvirt_daemon_ready")
    lock = start.index("_lock_libvirt_runtime")
    assert launch < wait < lock < start.index("_reconcile_libvirt_tuple")
    assert "_start_libvirt_daemon /run/kdive /run/kdive/live-libvirt" in source


# A stand-in for `libvirtd --daemon` with libvirt's real start order: the launcher returns once
# the pid file is written and the socket listens; driver initialization, which creates a state
# directory under the runtime tree, runs afterwards.
_FAKE_LIBVIRTD = """#!/usr/bin/python3
import os
import socket
import sys
import time

pid_path = sys.argv[sys.argv.index("--pid-file") + 1]
runtime_child = os.path.join(os.environ["XDG_RUNTIME_DIR"], "libvirt")
if os.environ.get("FAKE_LAUNCH_FAILS"):
    with open(os.environ["FAKE_JOURNAL"], "w", encoding="utf-8") as journal:
        journal.write("libvirtd: Unable to obtain pidfile\\n")
    sys.exit(1)
status_read, status_write = os.pipe()
if os.fork():
    os.close(status_write)
    os.read(status_read, 1)
    sys.exit(0)
os.setsid()
null = os.open(os.devnull, os.O_RDWR)
for fd in (0, 1, 2):
    os.dup2(null, fd)
listener = socket.socket(socket.AF_UNIX)
listener.bind(os.path.join(runtime_child, "libvirt-sock"))
os.chmod(os.path.join(runtime_child, "libvirt-sock"), 0o770)
listener.listen()
with open(pid_path, "w", encoding="utf-8") as pid_file:
    pid_file.write(f"{os.getpid()}\\n")
os.write(status_write, b"0")
time.sleep(float(os.environ["FAKE_INIT_DELAY"]))
if os.environ.get("FAKE_INIT_FAILS"):
    with open(os.environ["FAKE_JOURNAL"], "w", encoding="utf-8") as journal:
        journal.write("libvirtd: Driver state initialization failed\\n")
    sys.exit(1)
os.mkdir(os.path.join(runtime_child, "hostdevmgr"))
time.sleep(60)
"""

_FAKE_COMMANDS = {
    "libvirtd": _FAKE_LIBVIRTD,
    # The installer's own launch and probe paths, minus the privilege change.
    "prlimit": '#!/bin/sh\nwhile [ "$1" != -- ]; do shift; done\nshift\nexec "$@"\n',
    "runuser": '#!/bin/sh\nwhile [ "$1" != -- ]; do shift; done\nshift\nexec "$@"\n',
    "journalctl": '#!/bin/sh\ncat -- "$FAKE_JOURNAL"\n',
    # Ready exactly when the fake daemon's driver initialization has finished.
    "virsh": '#!/bin/sh\ntest -z "$FAKE_NEVER_READY" && test -d "$XDG_READY_DIR"\n',
}


def _run_fake_libvirt_start(
    short_socket_dir: Path, *, init_delay: float, failure: str = ""
) -> subprocess.CompletedProcess[str]:
    return _start_fake_libvirt(
        short_socket_dir,
        short_socket_dir / "live-libvirt",
        init_delay=init_delay,
        failure=failure,
    )


def _start_fake_libvirt(
    tmp_path: Path, runtime_root: Path, *, init_delay: float, failure: str
) -> subprocess.CompletedProcess[str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in _FAKE_COMMANDS.items():
        (bin_dir / name).write_text(body, encoding="utf-8")
        (bin_dir / name).chmod(0o755)
    (runtime_root / "libvirt").mkdir(parents=True, mode=0o750)
    command = r"""
source "$1"
_libvirt_family=Debian-family _libvirt_daemon=libvirtd _libvirt_config=libvirtd-live.conf
_libvirt_socket=libvirt-sock _libvirt_pid=libvirtd.pid _libvirt_uri=qemu+unix:///session
_libvirt_executable="$(command -v libvirtd)"
eval "$(declare -f _lock_libvirt_runtime | sed '1s/^_lock_libvirt_runtime/_installer_lock/')"
_lock_libvirt_runtime() {
  [[ -d $XDG_READY_DIR ]] || echo "runtime locked before the daemon was ready" >&2
  _installer_lock "$@"
}
eval "$(declare -f _await_libvirt_daemon_ready | sed '1s/^_await/_installer_await/')"
_await_libvirt_daemon_ready() {
  _installer_await_libvirt_daemon_ready "$1" "$2" "$3" "${FAKE_READY_TIMEOUT:-$4}"
}
_start_libvirt_daemon "$2" "$3" op "$4" "$5" "$4"
"""
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "FAKE_INIT_DELAY": str(init_delay),
        "FAKE_JOURNAL": str(tmp_path / "journal"),
        "XDG_READY_DIR": str(runtime_root / "libvirt" / "hostdevmgr"),
    }
    if failure:
        env[failure] = "1"
    if failure == "FAKE_NEVER_READY":
        env["FAKE_READY_TIMEOUT"] = "2"
    try:
        return subprocess.run(
            [
                "/bin/bash",
                "-c",
                command,
                "bash",
                str(INSTALLER),
                str(runtime_root.parent),
                str(runtime_root),
                str(os.getuid()),
                str(os.getgid()),
            ],
            check=False,
            capture_output=True,
            text=True,
            env=env,
            timeout=30,
        )
    finally:
        pid_path = runtime_root / "libvirt" / "libvirtd.pid"
        if pid_path.exists():
            with contextlib.suppress(ProcessLookupError):
                os.kill(int(pid_path.read_text(encoding="utf-8")), 9)


def test_installer_relocks_the_runtime_only_after_the_daemon_finishes_init(
    short_socket_dir: Path,
) -> None:
    result = _run_fake_libvirt_start(short_socket_dir, init_delay=1.0)

    assert result.returncode == 0, result.stderr
    assert "runtime locked before the daemon was ready" not in result.stderr


def test_installer_fails_fast_with_the_daemon_log_when_init_fails(short_socket_dir: Path) -> None:
    result = _run_fake_libvirt_start(short_socket_dir, init_delay=0.5, failure="FAKE_INIT_FAILS")

    assert result.returncode != 0
    assert "exited during initialization" in result.stderr
    assert "did not produce a complete live tuple" in result.stderr
    assert "Driver state initialization failed" in result.stderr


def test_installer_fails_when_a_live_daemon_never_becomes_ready(short_socket_dir: Path) -> None:
    result = _run_fake_libvirt_start(short_socket_dir, init_delay=0.5, failure="FAKE_NEVER_READY")

    assert result.returncode != 0
    assert "was not ready within 2s" in result.stderr
    assert "did not produce a complete live tuple" in result.stderr


def test_installer_reports_the_daemon_journal_when_launch_fails(short_socket_dir: Path) -> None:
    result = _run_fake_libvirt_start(short_socket_dir, init_delay=0, failure="FAKE_LAUNCH_FAILS")

    assert result.returncode != 0
    assert "failed to start" in result.stderr
    assert "Unable to obtain pidfile" in result.stderr


def test_installer_readiness_wait_does_not_follow_a_pid_symlink(tmp_path: Path) -> None:
    target = tmp_path / "elsewhere"
    target.write_text("999999999\n", encoding="utf-8")
    pid_path = tmp_path / "libvirtd.pid"
    pid_path.symlink_to(target)
    runuser = tmp_path / "runuser"
    runuser.write_text(_FAKE_COMMANDS["runuser"], encoding="utf-8")
    runuser.chmod(0o755)
    command = r"""
source "$1"
_await_libvirt_daemon_ready "$2" op qemu+unix:///session 1
"""
    result = subprocess.run(
        ["/bin/bash", "-c", command, "bash", str(INSTALLER), str(pid_path)],
        check=False,
        capture_output=True,
        text=True,
        env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"},
        timeout=30,
    )

    assert result.returncode != 0
    assert "was not ready within 1s" in result.stderr
    assert "999999999" not in result.stderr


def test_installer_readiness_wait_is_bounded(tmp_path: Path) -> None:
    command = r"""
source "$1"
_await_libvirt_daemon_ready "$2" op qemu+unix:///session 1
"""
    result = subprocess.run(
        ["/bin/bash", "-c", command, "bash", str(INSTALLER), str(tmp_path / "absent.pid")],
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert result.returncode != 0
    assert "was not ready within 1s" in result.stderr


def test_installer_adopts_complete_matching_live_tuple(short_socket_dir: Path) -> None:
    socket_path = short_socket_dir / "libvirt-sock"
    pid_path = short_socket_dir / "libvirtd.pid"
    daemon = Path(f"/proc/{os.getpid()}/comm").read_text(encoding="utf-8").strip()
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(socket_path))
        listener.listen()
        socket_path.chmod(0o770)
        pid_path.write_text(f"{os.getpid()}\n", encoding="utf-8")

        result = _reconcile_libvirt_tuple(socket_path, pid_path, daemon)

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "adopt"
    assert socket_path.exists()
    assert pid_path.exists()


def test_installer_leaves_contradictory_live_tuple_untouched(short_socket_dir: Path) -> None:
    socket_path = short_socket_dir / "libvirt-sock"
    pid_path = short_socket_dir / "libvirtd.pid"
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(socket_path))
        listener.listen()
        socket_path.chmod(0o770)
        pid_path.write_text(f"{os.getpid()}\n", encoding="utf-8")

        result = _reconcile_libvirt_tuple(socket_path, pid_path, "libvirtd")

    assert result.returncode != 0
    assert "contradictory selected libvirt tuple" in result.stderr
    assert "left untouched" in result.stderr
    assert socket_path.exists()
    assert pid_path.exists()


def test_installer_leaves_wrong_authority_residue_untouched(short_socket_dir: Path) -> None:
    socket_path = short_socket_dir / "libvirt-sock"
    pid_path = short_socket_dir / "libvirtd.pid"
    _stale_unix_socket(socket_path)
    socket_path.chmod(0o777)
    pid_path.write_text("999999999\n", encoding="utf-8")

    result = _reconcile_libvirt_tuple(socket_path, pid_path, "libvirtd")

    assert result.returncode != 0
    assert "wrong authority" in result.stderr
    assert "left untouched" in result.stderr
    assert socket_path.exists()
    assert pid_path.exists()


def test_installer_does_not_partially_remove_changed_stale_tuple(short_socket_dir: Path) -> None:
    socket_path = short_socket_dir / "libvirt-sock"
    pid_path = short_socket_dir / "libvirtd.pid"
    _stale_unix_socket(socket_path)
    pid_path.write_text("999999999\n", encoding="utf-8")
    replace_socket = """
import os
import socket
import sys

os.unlink(sys.argv[1])
with socket.socket(socket.AF_UNIX) as replacement:
    replacement.bind(sys.argv[1])
# Make the replacement observably different even on filesystems that immediately reuse the
# unlinked socket inode. The cleanup identity includes authority as well as device and inode.
os.chmod(sys.argv[1], 0o750)
"""
    command = r"""
source "$1"
_inspect_libvirt_pid "$3" "$5" "$2"
_inspect_libvirt_socket "$2" "$5" "$6" "$3"
/usr/bin/python3 -c "$4" "$2"
_remove_stale_libvirt_tuple "$2" "$3"
"""

    result = subprocess.run(
        [
            "/bin/bash",
            "-c",
            command,
            "bash",
            str(INSTALLER),
            str(socket_path),
            str(pid_path),
            replace_socket,
            str(os.getuid()),
            str(os.getgid()),
        ],
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode != 0
    assert "changed during inspection" in result.stderr
    assert "left untouched" in result.stderr
    assert pid_path.exists()
    assert socket_path.exists()


def test_installer_stops_when_first_stale_unlink_fails(short_socket_dir: Path) -> None:
    socket_path = short_socket_dir / "libvirt-sock"
    pid_path = short_socket_dir / "libvirtd.pid"
    _stale_unix_socket(socket_path)
    pid_path.write_text("999999999\n", encoding="utf-8")
    command = r"""
source "$1"
unlink() { return 1; }
if ! _reconcile_libvirt_tuple "$2" "$3" libvirtd "$4" "$5"; then
  printf '%s\n' "$_libvirt_tuple_action"
  exit 1
fi
"""

    result = subprocess.run(
        [
            "/bin/bash",
            "-c",
            command,
            "bash",
            str(INSTALLER),
            str(socket_path),
            str(pid_path),
            str(os.getuid()),
            str(os.getgid()),
        ],
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode != 0
    assert "could not remove stale pid residue" in result.stderr
    assert result.stdout.strip() == ""
    assert pid_path.exists()
    assert socket_path.exists()


def test_installer_rechecks_listener_before_stale_unlink(short_socket_dir: Path) -> None:
    socket_path = short_socket_dir / "libvirt-sock"
    pid_path = short_socket_dir / "libvirtd.pid"
    pid_path.write_text("999999999\n", encoding="utf-8")
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(socket_path))
        listener.listen()
        socket_path.chmod(0o770)
        command = r"""
source "$1"
_libvirt_tuple_pid=999999999
_libvirt_tuple_pid_identity="$(stat -c '%d:%i:%u:%a' "$3")"
_libvirt_tuple_socket_identity="$(stat -c '%d:%i:%u:%g:%a' "$2")"
_remove_stale_libvirt_tuple "$2" "$3"
"""
        result = subprocess.run(
            [
                "/bin/bash",
                "-c",
                command,
                "bash",
                str(INSTALLER),
                str(socket_path),
                str(pid_path),
            ],
            check=False,
            capture_output=True,
            text=True,
        )

    assert result.returncode != 0
    assert "socket gained a listener during inspection" in result.stderr
    assert pid_path.exists()
    assert socket_path.exists()


def test_ansible_reconciles_complete_tuple_before_start() -> None:
    tasks = _text(MAIN_TASKS)
    start = tasks[tasks.index("- name: Start the operator-owned dedicated session libvirtd") :]
    assert "creates:" not in start
    for evidence in (
        "Inspect the selected libvirtd pid file",
        "Inspect the selected libvirt socket residue",
        "Probe the selected libvirt socket listener",
        "Inspect the selected libvirtd pid process",
        "Fail closed on contradictory selected libvirt evidence",
        "Remove proven stale selected libvirt residues",
    ):
        assert evidence in tasks
    assert tasks.index("Fail closed on contradictory selected libvirt evidence") < tasks.index(
        "Remove proven stale selected libvirt residues"
    )
    assert tasks.index("Remove proven stale selected libvirt residues") < tasks.index(
        "Start the operator-owned dedicated session libvirtd"
    )


def test_ansible_locks_and_identity_binds_tuple_recovery() -> None:
    tasks = _text(MAIN_TASKS)
    for evidence in (
        "Inspect the runtime root without following links",
        "Lock the session-libvirt runtime root",
        "Inspect the libvirt child without following links",
        "Lock the selected libvirt tuple hierarchy",
        "Refresh selected libvirt residue identity before cleanup",
        "Reinspect the selected libvirtd process before cleanup",
        "Reprobe the selected libvirt socket listener before cleanup",
        "Assert selected libvirt evidence did not change under lock",
        "Restore the session-libvirt runtime hierarchy",
    ):
        assert evidence in tasks
    assert tasks.count("follow: false") >= 6
    assert "always:" in tasks
    assert tasks.index("Lock the selected libvirt tuple hierarchy") < tasks.index(
        "Inspect the selected libvirtd pid file"
    )
    assert tasks.index("Refresh selected libvirt residue identity before cleanup") < tasks.index(
        "Remove proven stale selected libvirt residues"
    )
    assert tasks.index("Assert selected libvirt evidence did not change under lock") < tasks.index(
        "Remove proven stale selected libvirt residues"
    )
    assert tasks.index("Reinspect the selected libvirtd process before cleanup") < tasks.index(
        "Remove proven stale selected libvirt residues"
    )
    assert tasks.index("Reprobe the selected libvirt socket listener before cleanup") < tasks.index(
        "Remove proven stale selected libvirt residues"
    )
    assert tasks.index("Restore the session-libvirt runtime hierarchy") < tasks.index(
        "Start the operator-owned dedicated session libvirtd"
    )


def test_installer_has_no_compatibility_socket_alias() -> None:
    source = _text(INSTALLER)
    assert not re.search(r"\bln\b[^\n]*(?:libvirt|virtqemud)-sock", source)


def test_lifecycle_config_example_contains_no_database_authority() -> None:
    config = _text(SYSTEMD / "live-worker-lifecycle.conf.example")
    assert "KDIVE_LIVE_WORKER_OPERATOR_UID=1000" in config
    expected_state_root = (
        "KDIVE_LIVE_WORKER_STATE_ROOT="  # pragma: allowlist secret
        "/var/lib/kdive/live-workers"
    )
    assert expected_state_root in config
    assert "DATABASE" not in config
    assert "witness" not in config.lower()


def test_verification_covers_accounts_socket_virsh_and_slot_isolation() -> None:
    verify = _text(VERIFY_TASKS)
    for evidence in (
        "live_vm_host_worker_accounts",
        "sudo",
        "docker",
        "live_vm_host_worker_control_group",
        "/run/kdive/live-worker-lifecycle.sock",
        "ansible.builtin.systemd_service:",
        "systemd-analyze verify",
        "virsh -c {{ live_vm_host_worker_libvirt_uri }} list",
        "permission-probe",
        "sibling",
    ):
        assert evidence in verify


def test_root_only_configuration_and_revision_are_verified() -> None:
    verify = _text(VERIFY_TASKS)
    for path in (
        "/etc/kdive/credentials/live-worker-witness.dsn",
        "/etc/kdive/live-worker-lifecycle.conf",
        "/etc/kdive/live-worker-libvirt.env",
        "/opt/kdive-live-worker-lifecycle/revision",
    ):
        assert path in verify
    assert 'mode == "0600"' in verify
    assert 'mode == "0644"' in verify
    assert 'mode == "0444"' in verify


def test_external_boot_recovery_root_defaults_are_declared() -> None:
    # ADR-0586 / #2210: the configured recovery root is durable provider state and must be
    # provisioned with the worker's permissions. The path is absolute so it matches what
    # KDIVE_LIBVIRT_RECOVERY_ROOT accepts.
    defaults = _yaml(DEFAULTS)
    root = defaults["live_vm_host_worker_recovery_root"]
    assert isinstance(root, str)
    assert root.startswith("/")
    assert root == "/var/lib/kdive/live-workers/external-boot-recovery"
    # The parent's owner is deliberately NOT a variable. A health gate that compares an
    # observed owner against the same variable that set it agrees by construction and can
    # never fail, and a parent owned by a worker account could unlink and recreate another
    # slot's recovery root.
    assert "live_vm_host_worker_recovery_root_owner" not in defaults


def test_runner_external_boot_capacity_fits_measured_free_space() -> None:
    defaults = _yaml(DEFAULTS)
    runner = defaults | _yaml(ROOT / "deploy/ansible/inventory/group_vars/live_vm_runners.yml")
    capacity_bytes = runner["live_vm_host_external_boot_capacity_bytes"]
    concurrent = runner["live_vm_host_external_boot_concurrent_activations"]
    assert isinstance(capacity_bytes, int)
    assert isinstance(concurrent, int)
    # Issue #2563 measured this many available bytes with the gate's df command.
    measured_free_bytes = 208_365_330_432
    assert capacity_bytes * concurrent <= measured_free_bytes
    assert concurrent == 6
    assert capacity_bytes == defaults["live_vm_host_external_boot_capacity_bytes"] == 32 * 1024**3
    assert capacity_bytes * concurrent == 192 * 1024**3
    assert defaults["live_vm_host_external_boot_concurrent_activations"] == 8
    assert runner["live_vm_host_worker_accounts"] == [
        f"kdive-worker-{slot}" for slot in range(1, 9)
    ]


def test_local_play_external_boot_capacity_fits_typical_free_space() -> None:
    # #2664: the local-libvirt host play (`just prepare-local-libvirt-host`) reads no inventory
    # group, so the runner-only #2563 override never reaches it; it must lower its own
    # concurrency in the play's own vars instead.
    defaults = _yaml(DEFAULTS)
    plays = yaml.safe_load(_text(LOCAL_PLAY))
    assert isinstance(plays, list) and len(plays) == 1
    local_vars = plays[0]["vars"]
    capacity_bytes = defaults["live_vm_host_external_boot_capacity_bytes"]
    concurrent = local_vars["live_vm_host_external_boot_concurrent_activations"]
    assert isinstance(capacity_bytes, int)
    assert isinstance(concurrent, int)
    # Issue #2664 measured this many available bytes with the gate's df command, on an Ubuntu
    # 26.04.1 POWER9 host with a 196 GB root filesystem -- a typical developer/lab host, not the
    # self-hosted runner #2563 sized for. 3 is the value the issue reports actually let
    # provisioning proceed there, leaving headroom for the gate's per-run recheck as the host
    # fills.
    measured_free_bytes = 141_997_105_152
    assert capacity_bytes * concurrent <= measured_free_bytes
    assert concurrent == 3
    assert capacity_bytes * concurrent == 96 * 1024**3
    # The shared role default and the runner override (#2563) are untouched by this local-play
    # fix.
    assert defaults["live_vm_host_external_boot_concurrent_activations"] == 8
    runner = _yaml(ROOT / "deploy/ansible/inventory/group_vars/live_vm_runners.yml")
    assert runner["live_vm_host_external_boot_concurrent_activations"] == 6


def test_external_boot_capacity_is_checked_before_worker_release() -> None:
    defaults = _yaml(DEFAULTS)
    capacity_bytes = defaults["live_vm_host_external_boot_capacity_bytes"]
    concurrent = defaults["live_vm_host_external_boot_concurrent_activations"]
    assert isinstance(capacity_bytes, int) and capacity_bytes > 0
    # The shipped value admits one plan at every existing contract maximum: decoded
    # kernel, initrd, installed module tree, member overhead, archive capture plus its
    # atomic temporary, the exact compressed-bundle validation spool, and the bounded
    # projection/recovery records.
    maximum_live_bytes = (
        2_147_483_648
        + 536_870_912
        + 8_589_934_592
        + 200_000 * 1024
        + 9_409_134_592 * 2
        + 2_147_483_648
        + 16_384
        + 65_536
    )
    assert capacity_bytes >= maximum_live_bytes
    assert isinstance(concurrent, int) and concurrent > 0
    tasks = _text(MAIN_TASKS)
    probe = tasks.index("Measure per-slot external-boot recovery free bytes")
    capacity = tasks.index("Require provisioned external-boot recovery capacity")
    release = tasks.index("Install the fixed live-worker executables")
    assert probe < capacity < release
    assert "ansible.builtin.command:\n    argv:" in tasks
    assert "live_vm_host_external_boot_capacity_bytes | int" in tasks
    assert "live_vm_host_external_boot_concurrent_activations | int" in tasks
    role_tasks = yaml.safe_load(_text(MAIN_TASKS))
    assert isinstance(role_tasks, list)
    capacity_probe = next(
        task
        for task in role_tasks
        if task.get("name") == "Measure per-slot external-boot recovery free bytes"
    )
    assert capacity_probe["check_mode"] is False
    assert capacity_probe["changed_when"] is False


def test_external_boot_recovery_roots_are_created_per_worker_slot() -> None:
    # One root per fixed slot, not one shared root: RecoveryMetadataStore requires
    # st_uid == geteuid(), which a single directory cannot satisfy for eight accounts.
    tasks = re.sub(r"\s+", " ", _text(MAIN_TASKS))
    parent = (
        'path: "{{ live_vm_host_worker_recovery_root }}" state: directory '
        'owner: root group: root mode: "0711"'
    )
    assert parent in tasks
    # Asserted as pieces, not one contiguous run: explanatory comments sit between these
    # keys in the role and would break a single-substring match without any behaviour
    # changing.
    assert 'path: "{{ live_vm_host_worker_recovery_root }}/{{ item }}" state: directory' in tasks
    assert 'owner: "{{ item }}"' in tasks
    # No group on the per-slot roots: at 0700 the group has no access, and requiring a group
    # named after each account is not universally satisfiable.
    assert 'owner: "{{ item }}" group: "{{ item }}" mode: "0700"' not in tasks
    # follow defaults to true; without this both create tasks would dereference a symlink
    # planted between the pre-create stat and the create, applying owner and mode to its
    # target. Verified: with the default, the module succeeds and changes the target's mode.
    assert tasks.count("follow: false") >= 2


def test_external_boot_recovery_parent_is_checked_before_creation() -> None:
    # A pre-create stat with follow: false plus an assert is what stops provisioning
    # writing through a symlink planted at the recovery parent.
    tasks = re.sub(r"\s+", " ", _text(MAIN_TASKS))
    assert (
        'path: "{{ live_vm_host_worker_recovery_root }}" follow: false '
        "register: local_worker_host_recovery_root_before" in tasks
    )
    assert "local_worker_host_recovery_root_before.stat.islnk" in tasks


def test_external_boot_recovery_roots_are_health_gated() -> None:
    verify = re.sub(r"\s+", " ", _text(VERIFY_TASKS))
    # stat.exists precedes stat.isdir so an absent root reports what is wrong instead of
    # failing on an undefined attribute.
    # Pieces, not one contiguous run: explanatory comments and the `is defined` guards sit
    # between these arms in the role.
    for arm in (
        "item.stat.exists",
        "item.stat.isdir",
        "not item.stat.islnk",
        "item.stat.pw_name == item.item",
        "item.stat.mode == '0700'",
    ):
        assert arm in verify
    # `is defined` precedes each owner equality: the stat module fills pw_name inside a
    # try/except around pwd.getpwuid, so an orphaned uid leaves the key absent and the
    # equality would raise an undefined-attribute error instead of the fail_msg.
    assert "item.stat.pw_name is defined" in verify
    assert "live_vm_host_recovery_root_check.stat.pw_name is defined" in verify
    assert "live_vm_host_recovery_root_check.stat.mode == '0711'" in verify
    assert "live_vm_host_recovery_root_check.stat.exists" in verify
    # The parent-owner arm compares against the literal root, never against a variable the
    # create task also consumed -- an assertion that reads back the value that produced it
    # asserts nothing.
    assert "live_vm_host_recovery_root_check.stat.pw_name == 'root'" in verify
    assert "live_vm_host_recovery_root_check.stat.gr_name == 'root'" in verify
    assert "live_vm_host_worker_recovery_root_owner" not in verify
    # No group arm on the per-slot roots: at 0700 the group has no access, and requiring a
    # group named after each account is not universally satisfiable (GitHub-hosted Ubuntu
    # runners give their account a primary group of `docker`).
    assert "item.stat.gr_name == item.item" not in verify


def test_external_boot_recovery_slot_roots_are_checked_before_creation() -> None:
    # ansible.builtin.file with state=directory treats a symlink to a directory as already
    # satisfied, so without a per-slot pre-create guard a substituted slot root is reported
    # converged and rerunning provisioning can never repair it. The parent guard alone is
    # not enough: the per-slot roots are the directories a worker actually opens.
    tasks = re.sub(r"\s+", " ", _text(MAIN_TASKS))
    assert (
        'path: "{{ live_vm_host_worker_recovery_root }}/{{ item }}" follow: false '
        'loop: "{{ live_vm_host_worker_accounts }}" '
        "register: local_worker_host_recovery_slots_before" in tasks
    )
    assert "not item.stat.exists or (item.stat.isdir and not item.stat.islnk)" in tasks


def test_external_boot_recovery_root_harness_runs_in_ci() -> None:
    # A run-*.sh that is not named in the test-ansible recipe never runs in CI.
    harness = ROOT / "deploy" / "ansible" / "tests" / "run-external-boot-recovery-root.sh"
    assert harness.is_file()
    assert harness.stat().st_mode & stat.S_IXUSR
    assert "run-external-boot-recovery-root.sh" in _text(ROOT / "justfile")


def test_local_worker_declares_boot_kernel_readability() -> None:
    """Debian/Ubuntu ship /boot/vmlinuz-* root:root 0600 and libguestfs copies a host kernel
    as the invoking user to build its supermin appliance (ADR-0222, #2479), so an undeclared
    mode breaks the next clean reprovision of a local-libvirt host."""
    tasks = _text(LOCAL_WORKER / "tasks" / "boot_kernels.yml")
    assert "ansible.builtin.find" in tasks
    assert 'patterns: ["vmlinuz-*", "vmlinux-*"]' in tasks
    assert "group: kvm" in tasks
    # 0640 root:kvm, not 0644: live_vm_host chose group scope over undoing /boot hardening
    # for every local uid, and this role follows that choice.
    assert 'mode: "0640"' in tasks
    assert 'mode: "0644"' not in tasks
    # RedHat and Suse ship these world-readable and must not be narrowed.
    assert "ansible_facts['os_family'] == 'Debian'" in tasks
    # Declaring the mode is not proving it: the read is granted through the group, so the
    # membership is checked too. NOT via a per-account `become_user` read (live_vm_host's
    # shape) — this role's play is connection: local with an unprivileged connection user,
    # where becoming another unprivileged account falls back to setfacl and no role this
    # play runs declares the `acl` package.
    assert "become_user" not in tasks
    assert "getent" in tasks
    assert "live_vm_host_worker_accounts" in tasks
    assert "boot_kernels.yml" in _text(LOCAL_WORKER / "tasks" / "main.yml")


def test_installer_forces_a_fresh_project_wheel_into_the_worker_venv() -> None:
    """`--no-editable` installs a copy, and uv keys that copy on name and version.

    A checkout whose sources changed under an unchanged `version` in pyproject.toml re-syncs to
    the cached wheel, so the venv keeps the old code while provisioning reports success. That is
    invisible until a request is sent: `lifecycle_protocol_identity` is derived from the
    installed code, so `require_compatible_lifecycle` then refuses every operation on a host the
    role just declared healthy (#2532). Reproduced on uv with a two-line project: sync, edit the
    source, sync again, and the second import still returns the first value.
    """
    source = _text(INSTALLER)
    sync = '"$uv_bin" sync --locked --no-editable --no-dev --group live --reinstall-package kdive'

    assert sync in source
    # Scoped to the project: third-party wheels stay cached, so a reinstall is not a full rebuild.
    assert "--reinstall " not in source
    assert "--reinstall-package kdive" in source

    # The role builds the same venv by a second, independent path; both must force the rebuild,
    # or a host provisioned through the role alone carries a venv the installer's gate would fail.
    role = _text(MAIN_TASKS)
    install = "Install KDIVE into the lifecycle witness venv"
    install_block = role[role.index(install) :].split("- name:", 2)[0]
    assert "--reinstall-package kdive" in install_block
    # Unconditional: its `when:` proxies could not see a venv left stale by a failed earlier run,
    # and the protocol assertion in verify.yml now makes that state unrecoverable.
    assert not any(line.strip().startswith("when:") for line in install_block.splitlines())


def test_verify_asserts_the_installed_venv_carries_this_checkout_protocol() -> None:
    """The revision stamp is written by the role, so it records intent, not installed code.

    Only comparing `lifecycle_protocol_identity` between the checkout and the installed venv
    catches a stale worker venv while provisioning is still running, instead of leaving it for
    the first `worker-lifecycle.sh` request to discover (#2532).
    """
    tasks = yaml.safe_load(_text(VERIFY_TASKS))
    names = [task["name"] for task in tasks]
    probe = "Read the checkout lifecycle protocol identity"
    installed = "Read the installed lifecycle protocol identity"
    assertion = "Assert the installed lifecycle protocol matches the checkout"

    assert names.index(probe) < names.index(installed) < names.index(assertion)
    checkout = tasks[names.index(probe)]
    checkout_argv = checkout["ansible.builtin.command"]["argv"]
    installed_argv = tasks[names.index(installed)]["ansible.builtin.command"]["argv"]

    # Two interpreters, one expression: the same comparison require_compatible_lifecycle makes.
    assert checkout_argv[0] == "{{ live_vm_venv }}/.venv/bin/python"
    assert installed_argv[0] == "/opt/kdive-live-worker-lifecycle/.venv/bin/python"
    assert checkout_argv[1:] == installed_argv[1:]
    assert "-I" in checkout_argv
    assert "lifecycle_protocol_identity()" in checkout_argv[-1]
    # The checkout is writable by the runner account, so root must not import from it.
    assert checkout["become_user"] == "{{ live_vm_host_operator_user }}"
    assert "become_user" not in tasks[names.index(installed)]

    compared = tasks[names.index(assertion)]["ansible.builtin.assert"]
    assert "live_vm_host_worker_installed_protocol.stdout" in compared["that"][0]
    assert "live_vm_host_worker_checkout_protocol.stdout" in compared["that"][0]
    assert "refuse every request" in compared["fail_msg"]


def test_installer_makes_the_session_libvirt_runtime_root_boot_durable() -> None:
    """The session libvirt runtime root lives on tmpfs, so it needs a tmpfiles rule.

    `_lock_libvirt_runtime` creates `/run/kdive/live-libvirt` and its `libvirt` child at install
    time, but `/run` is tmpfs and nothing else recreates them. Without a root-owned rule that runs
    at boot, `kdive-libvirtd-live.service` restart-loops on `Unable to obtain pidfile` and every
    entry point resolving the published session URI dies with "dedicated session daemon could not
    be started". The unit cannot repair this itself: it runs as the operator, and `/run/kdive` is
    root-owned 0755.
    """
    installer = _text(INSTALLER)
    assert "/etc/tmpfiles.d/kdive-live-libvirt.conf" in installer
    assert "_install_libvirt_runtime_tmpfiles" in installer

    # The rule must cover the child too — the pid file is written there, not in the root.
    assert "d /run/kdive/live-libvirt/libvirt 0750" in installer
    assert "d /run/kdive/live-libvirt 0750" in installer
    assert "d /run/kdive 0755 root root" in installer

    # Modes must agree with _lock_libvirt_runtime's post-restore state, because tmpfiles
    # reapplies them on every boot and would otherwise silently overwrite the installer.
    assert 'chmod 0750 "$runtime_root"' in installer
    assert 'chmod 0750 "$_libvirt_runtime_child"' in installer
    assert 'chmod 0755 "$runtime_parent"' in installer

    # Installed after the directories exist, so the immediate --create has something consistent
    # to reconcile rather than racing the lock/restore pair.
    assert installer.index("_restore_libvirt_runtime\n_install_libvirt_runtime_tmpfiles") > 0

    # Applied during the run as well as at boot, so an installer run repairs a host whose
    # runtime root is already gone without waiting for a reboot.
    assert "systemd-tmpfiles --create" in installer


def test_role_installs_the_same_boot_runtime_policy_as_the_installer() -> None:
    tasks = yaml.safe_load(_text(MAIN_TASKS))
    names = [task["name"] for task in tasks]
    name = "Install the session libvirt runtime tmpfiles policy"
    policy = tasks[names.index(name)]["ansible.builtin.copy"]
    assert policy["dest"] == "/etc/tmpfiles.d/kdive-live-libvirt.conf"
    assert policy["owner"] == policy["group"] == "root"
    assert policy["mode"] == "0644"
    rendered = (
        Environment(undefined=StrictUndefined)
        .from_string(policy["content"])
        .render(
            live_vm_host_operator_user="operator", live_vm_host_worker_libvirt_group="socket-group"
        )
    )
    installer_rules = (
        "\n".join(line for line in _text(INSTALLER).splitlines() if line.startswith("d /run/kdive"))
        .replace("${operator}", "operator")
        .replace("${libvirt_group}", "socket-group")
    )
    assert rendered.strip() == installer_rules
    assert names.index(name) < names.index(
        "Enable the boot-persistent session libvirtd system unit"
    )


def test_session_libvirtd_unit_depends_on_a_runtime_root_it_cannot_create() -> None:
    """Pin the reason the tmpfiles rule exists, so removing it fails here rather than at boot.

    The operator-owned unit names the pid file under `/run/kdive/live-libvirt/libvirt` and sets
    XDG_RUNTIME_DIR to the root, but declares no RuntimeDirectory and no ExecStartPre — its operator
    cannot create either path under root-owned `/run/kdive`.
    """
    tasks = _text(MAIN_TASKS)
    unit_start = tasks.index("Install the boot-persistent session libvirtd system unit")
    unit = tasks[unit_start : unit_start + 1400]
    # The pragma marks a runtime path, not a credential: detect-secrets reads the long
    # slash-separated literal below as a base64 high-entropy string.
    xdg = "Environment=XDG_RUNTIME_DIR=/run/kdive/live-libvirt"  # pragma: allowlist secret
    assert xdg in unit
    assert "PIDFile=/run/kdive/live-libvirt/libvirt/libvirtd.pid" in unit
    # If either of these ever appears, the unit gained its own directory management and this
    # pairing should be revisited rather than left as two mechanisms for one invariant.
    assert "RuntimeDirectory=" not in unit
    assert "ExecStartPre=" not in unit


@pytest.mark.parametrize("pip_version", [None, "21.2.3", "23.0.1", "25.0.1"])
@pytest.mark.parametrize("managed", [False, True])
def test_uv_probe_harness_oracle_handles_hosts_without_system_pip(
    pip_version: str | None,
    managed: bool,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Exercise the embedded oracle without running the entire Ansible harness. Its real
    # system-Python invocation is covered by just test-ansible; pip is not a dev dependency.
    import ast
    import sysconfig

    tree = ast.parse((ROOT / "deploy/ansible/tests/run-local-worker-host.py").read_text())
    function = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef)
        and node.name == "uv_break_system_packages_probe_matches_host"
    )
    script = next(
        ast.literal_eval(node.value)
        for node in function.body
        if isinstance(node, ast.Assign)
        and any(
            isinstance(target, ast.Name) and target.id == "check_script" for target in node.targets
        )
    )

    def pip_probe(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        assert args[1:] == ["-I", "-m", "pip", "--version"]
        if pip_version is None and kwargs.get("check"):
            raise subprocess.CalledProcessError(1, args)
        return subprocess.CompletedProcess(
            args,
            1 if pip_version is None else 0,
            "" if pip_version is None else f"pip {pip_version} from /system/pip (python 3.14)",
        )

    with monkeypatch.context() as patch:
        patch.setattr(subprocess, "run", pip_probe)
        patch.setattr(sysconfig, "get_path", lambda _: "/system/stdlib")
        patch.setattr(os.path, "exists", lambda path: managed)
        exec(script, {})
    expected = managed or pip_version in {"23.0.1", "25.0.1"}
    assert capsys.readouterr().out.strip() == str(expected).lower()


def test_role_creates_the_server_debug_directory() -> None:
    """The operator starts the host server and may lack passwordless sudo (#1293, #2955)."""
    tasks = yaml.safe_load(_text(MAIN_TASKS))
    task = next(t for t in tasks if t["name"] == "Create the server debug transcript directory")
    assert task["ansible.builtin.file"] == {
        "path": "/var/lib/kdive/debug",
        "state": "directory",
        "owner": "{{ live_vm_host_operator_user }}",
        "group": "{{ live_vm_host_operator_user }}",
        "mode": "0750",
        "follow": False,
    }


def test_local_worker_host_packages_provision_pahole_per_family() -> None:
    """A BTF kernel build needs `pahole`. This role owns the live worker's kernel-debug
    toolchain and must not rely on libvirt_stack also being applied (#2734)."""
    defaults = _yaml(DEFAULTS)
    providers = {
        "live_vm_host_packages": "pahole",
        "local_worker_host_packages_redhat": "dwarves",
        "local_worker_host_packages_suse": "dwarves",
    }
    for family_list, provider in providers.items():
        packages = defaults[family_list]
        assert isinstance(packages, list)
        assert provider in packages, family_list


def test_installed_local_authority_play_preflights_without_runner() -> None:
    path = ROOT / "deploy/ansible/playbooks/installed-local-authority.yml"
    play = yaml.safe_load(_text(path))[0]
    assert play["hosts"] == "live_vm_runners"
    assert play["roles"] == ["libvirt_stack", "libvirt_pool_net", "live_vm_host"]
    assert play["vars"]["live_vm_host_operator_user"] == ("{{ installed_authority_operator_user }}")
    preflight = play["pre_tasks"][-1]
    assert preflight["ansible.builtin.include_role"] == {
        "name": "live_vm_host",
        "tasks_from": "authority_preflight.yml",
    }
    assert "when" not in preflight
    assert "playbooks/installed-local-authority.yml" in _text(ROOT / "justfile")


def test_installed_local_authority_requires_pinned_enabled_inputs() -> None:
    path = ROOT / "deploy/ansible/playbooks/installed-local-authority.yml"
    tasks = yaml.safe_load(_text(path))[0]["pre_tasks"]
    identity = tasks[0]["ansible.builtin.assert"]["that"]
    assert "installed_authority_operator_user is defined" in identity
    assert "installed_authority_operator_user | length > 0" in identity
    assert "live_vm_repo_version is match('^[0-9a-f]{40}$')" in identity
    assert "ansible_facts['distribution'] == 'Ubuntu'" in identity
    assert "ansible_facts['distribution_version'] == '26.04'" in identity
    assert "ansible_facts['architecture'] == 'x86_64'" in identity
    assert tasks[1]["ansible.builtin.assert"]["that"] == [
        "live_vm_host_authority_enabled | bool",
        "live_vm_host_worker_authority_enabled | bool",
        "live_vm_host_authority_local_mutation_enabled | bool",
        "live_vm_host_authority_system_manifest_source | length > 0",
    ]
    assert tasks[1]["no_log"] is True
    assert "when" not in tasks[0] and "when" not in tasks[1]


_ROUTE_FILE = "/etc/kdive/live-worker-authority.env"
ROUTE_TEMPLATE = ROLE / "templates" / "live-worker-authority.env.j2"
_ROUTE_NAMES = (
    "KDIVE_WORKER_EXTERNAL_BOOT_AUTHORITY_INSTANCE",
    "KDIVE_WORKER_EXTERNAL_BOOT_AUTHORITY_REQUEST_SOCKET",
    "KDIVE_WORKER_EXTERNAL_BOOT_AUTHORITY_SERVER_CA_REF",
    "KDIVE_WORKER_EXTERNAL_BOOT_AUTHORITY_CLIENT_CERT_REF",
    "KDIVE_WORKER_EXTERNAL_BOOT_AUTHORITY_CLIENT_KEY_REF",
)


def _render_fully(text: str, variables: dict[str, object]) -> str:
    """Render until stable: role defaults nest templates (instance -> authority instance).

    Ansible's template module and lookup keep a template's trailing newline; plain jinja2 drops it.
    """
    environment = Environment(undefined=StrictUndefined, keep_trailing_newline=True)
    for _ in range(5):
        rendered = environment.from_string(text).render(variables)
        if rendered == text:
            return rendered
        text = rendered
    raise AssertionError("role defaults did not settle")


def _task(tasks: list[dict[str, object]], name: str) -> dict[str, object]:
    return next(task for task in tasks if task.get("name") == name)


def test_worker_authority_route_file_is_published_verified_and_withdrawn() -> None:
    """#3215: the role publishes the route the lifecycle client forwards, in its exact format."""
    tasks = cast(list[dict[str, object]], yaml.safe_load(MAIN_TASKS.read_text(encoding="utf-8")))
    publish = _task(tasks, "Publish the fixed-worker authority route for stack bring-up")
    template = cast(dict[str, str], publish["ansible.builtin.template"])
    assert (template["src"], template["dest"]) == (ROUTE_TEMPLATE.name, _ROUTE_FILE)
    assert (template["owner"], template["group"], template["mode"]) == ("root", "root", "0644")
    assert publish["when"] == "live_vm_host_worker_authority_enabled | bool"
    defaults = cast(dict[str, object], yaml.safe_load(DEFAULTS.read_text(encoding="utf-8")))
    rendered = _render_fully(
        ROUTE_TEMPLATE.read_text(encoding="utf-8"), {**defaults, "inventory_hostname": "lane-host"}
    )
    lines = rendered.splitlines()
    assert [line.split("=", 1)[0] for line in lines] == list(_ROUTE_NAMES)
    assert lines[0] == f"{_ROUTE_NAMES[0]}=lane-host"
    assert lines[1].endswith("=/run/kdive/provider-authority/request/authority.sock")
    assert lines[4].endswith("=external-boot-authority/client-key")
    assert rendered.endswith("\n")

    withdraw = _task(tasks, "Withdraw the fixed-worker authority route when the client is disabled")
    assert withdraw["ansible.builtin.file"] == {"path": _ROUTE_FILE, "state": "absent"}
    assert withdraw["when"] == "not (live_vm_host_worker_authority_enabled | bool)"

    checks = cast(list[dict[str, object]], yaml.safe_load(VERIFY_TASKS.read_text(encoding="utf-8")))
    exact = _task(checks, "Assert the authority route is public, root-owned and exact")
    assertion = cast(dict[str, object], exact["ansible.builtin.assert"])
    that = "\n".join(cast(list[str], assertion["that"]))
    assert 'mode == "0644"' in that
    assert f"lookup('ansible.builtin.template', '{ROUTE_TEMPLATE.name}')" in that
    presence = _task(checks, "Assert the authority route is published only with the worker client")
    assert "live_vm_host_worker_authority_enabled" in str(presence["ansible.builtin.assert"])

    teardown = cast(list[dict[str, object]], yaml.safe_load(_text(AUTHORITY_TEARDOWN)))
    plays = cast(list[dict[str, object]], teardown[0]["tasks"])
    for name in (
        "Remove authority unit and endpoint artifacts",
        "Inspect removed authority endpoint artifacts",
    ):
        assert _ROUTE_FILE in cast(list[str], _task(plays, name)["loop"])


def _host_dump_installer_function(name: str) -> str:
    source = _text(INSTALLER)
    start = source.index(name + "() {")
    return source[start : source.index("\n}\n", start) + 3]


@pytest.mark.parametrize("source", ["installer", "ansible"])
@pytest.mark.parametrize("unsafe", [None, "acl", "default_acl", "symlink"])
def test_host_dump_preparation_refuses_unsafe_acl_or_link(
    tmp_path: Path, source: str, unsafe: str | None
) -> None:
    import struct

    parent = tmp_path / "kdive"
    parent.mkdir()
    root = parent / "host-dump"
    root.mkdir(mode=0o3770)
    root.chmod(0o3770)
    if unsafe in {"acl", "default_acl"}:
        entries = [
            (1, 7, 0xFFFFFFFF),
            (2, 7, os.getuid() + 100000),
            (4, 7, 0xFFFFFFFF),
            (16, 7, 0xFFFFFFFF),
            (32, 0, 0xFFFFFFFF),
        ]
        acl = struct.pack("<I", 2) + b"".join(struct.pack("<HHI", *entry) for entry in entries)
        acl_path = root if unsafe == "acl" else parent
        attribute = "system.posix_acl_access" if unsafe == "acl" else "system.posix_acl_default"
        os.setxattr(acl_path, attribute, acl)
    elif unsafe == "symlink":
        root.rmdir()
        target = tmp_path / "private"
        target.mkdir(mode=0o700)
        root.symlink_to(target, target_is_directory=True)
    before = root.stat().st_mode
    if source == "installer":
        code = _host_dump_installer_function("_check_host_dump_acl")
        argv = [
            "/bin/bash",
            "-c",
            code.replace("/var/lib/kdive", str(parent)) + "\n_check_host_dump_acl",
        ]
    else:
        tasks = yaml.safe_load((LOCAL_WORKER / "tasks/shared_directories.yml").read_text())
        task = next(task for task in tasks if task["name"] == "Validate host-dump ACL safety")
        code = task["ansible.builtin.command"]["argv"][2]
        argv = ["python3", "-c", code.replace("/var/lib/kdive", str(parent))]
    result = subprocess.run(argv, capture_output=True, text=True, check=False)
    assert (result.returncode == 0) == (unsafe is None), result.stderr
    assert root.stat().st_mode == before


@pytest.mark.parametrize(
    "mode,existing,restore_failure",
    [
        ("Disabled", False, False),
        ("Enforcing", False, False),
        ("Enforcing", True, False),
        ("Enforcing", False, True),
    ],
)
def test_host_dump_installer_prepares_selinux(
    tmp_path: Path, mode: str, existing: bool, restore_failure: bool
) -> None:
    log = tmp_path / "calls log"
    quoted_log = shlex.quote(str(log))
    functions = f"""
getenforce() {{ echo {mode}; }}
semanage() {{
  echo "semanage $*" >> {quoted_log}
  [[ $2 != -a || {str(not existing).lower()} == true ]]
}}
restorecon() {{
  echo "restorecon $*" >> {quoted_log}
  return {int(restore_failure)}
}}
"""
    result = subprocess.run(
        [
            "/bin/bash",
            "-c",
            functions
            + _host_dump_installer_function("_label_host_dump_spool")
            + "\n_label_host_dump_spool",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert (result.returncode == 0) == (not restore_failure), result.stderr
    calls = log.read_text() if log.exists() else ""
    assert ("svirt_image_t" in calls) == (mode == "Enforcing")
    assert ("fcontext -m" in calls) == existing
    assert ("restorecon -R /var/lib/kdive/host-dump" in calls) == (mode == "Enforcing")


def test_host_dump_preparation_contract_is_fixed_and_ordered() -> None:
    tasks = yaml.safe_load((LOCAL_WORKER / "tasks/shared_directories.yml").read_text())
    task = next(
        task for task in tasks if task["name"] == "Prepare the trusted host-dump spool root"
    )
    assert task["ansible.builtin.file"] == {
        "path": "/var/lib/kdive/host-dump",
        "state": "directory",
        "follow": False,
        "owner": "root",
        "group": "{{ live_vm_host_worker_libvirt_group }}",
        "mode": "3770",
    }
    names = [task["name"] for task in tasks]
    assert (
        names.index("Validate host-dump ACL safety")
        < names.index(task["name"])
        < names.index("Recheck host-dump ACL safety")
    )
    installer = _text(INSTALLER)
    call = '_require_real_directory /var/lib/kdive/host-dump 0 "$libvirt_group_gid" 3770'
    assert (
        "_check_host_dump_acl\n" + call + "\n_check_host_dump_acl\n_label_host_dump_spool"
        in installer
    )
    defaults = yaml.safe_load((LOCAL_WORKER / "defaults/main.yml").read_text())
    assert "/var/lib/kdive/host-dump" in defaults["local_worker_host_svirt_image_directories"]


def test_host_dump_selinux_preparation_requires_utilities() -> None:
    code = "getenforce() { echo Enforcing; }\n" + _host_dump_installer_function(
        "_label_host_dump_spool"
    )
    result = subprocess.run(
        ["/bin/bash", "-c", code + "\n_label_host_dump_spool"],
        env={"PATH": "/nonexistent"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "requires semanage and restorecon" in result.stderr


def test_authority_proof_issues_its_one_day_pki_through_authority_pki() -> None:
    """#3273: the carrier delegates issuance to authority-pki.sh and keeps its one-day PKI."""
    proof = _text(AUTHORITY_PROOF)
    pki = '"$pki" '
    assert 'pki="$source_root/scripts/operations/authority-pki.sh"' in proof
    assert f'{pki}ca --dir "$secrets" --subject kdive-2150-proof-ca --days 1 --key new' in proof
    assert (
        f'{pki}leaf --dir "$secrets" --name server --usage server --days 1 --key new \\\n'
        '  --authority-instance "$authority_instance"'
    ) in proof
    for client in ("health-client", "proof-client"):
        assert (
            f'{pki}leaf --dir "$secrets" --name {client} --usage client --days 1 --key new'
        ) in proof
    assert "openssl req" not in proof
    assert "openssl x509 -req" not in proof
    assert "issue_certificate" not in proof
    assert proof.index('install -d -m 0700 "$secrets"') < proof.index(f"{pki}ca ")
    assert proof.index(f'{pki}leaf --dir "$secrets" --name proof-client') < proof.index(
        "live_vm_host_authority_server_certificate_source: $secrets/server.pem"
    )


def test_credential_installation_is_shared_with_the_renewal_playbook() -> None:
    """ADR-0803: the credential tasks moved verbatim into files main.yml imports in place."""
    tasks_dir = ROLE / "tasks"

    def task_list(name: str) -> list[dict[str, Any]]:
        return cast(list[dict[str, Any]], yaml.safe_load((tasks_dir / name).read_text()))

    authority = task_list("authority_credentials.yml")
    worker = task_list("worker_authority_tls.yml")
    assert [task["name"] for task in authority] == ["Install external-boot authority credentials"]
    assert [task["name"] for task in worker] == [
        "Inspect the fixed-worker authority secrets root without following links",
        "Refuse a substituted fixed-worker authority secrets root",
        "Create the protected fixed-worker authority secrets root",
        "Install protected fixed-worker authority TLS files",
    ]
    install = authority[0]
    assert install["ansible.builtin.copy"] == {
        "src": "{{ item.source }}",
        "dest": "{{ live_vm_host_authority_credentials_dir }}/{{ item.name }}",
        "owner": "{{ live_vm_host_authority_account }}",
        "group": "{{ live_vm_host_authority_account }}",
        "mode": "0400",
    }
    assert [item["name"] for item in install["loop"]] == [
        "database-dsn",
        "service-credential",
        "server-certificate",
        "server-ca",
        "worker-client-ca",
        "health-client-certificate",
        "health-client-key",
    ]
    assert install["no_log"] is True
    assert install["register"] == "live_vm_host_authority_credentials"
    assert install["notify"] == "Restart the external-boot authority service after deployed changes"
    files = worker[3]
    assert files["ansible.builtin.copy"]["mode"] == "0440"
    assert files["ansible.builtin.copy"]["owner"] == "root"
    assert files["ansible.builtin.copy"]["group"] == "{{ live_vm_host_authority_client_group }}"
    assert [item["name"] for item in files["loop"]] == [
        "server-ca",
        "client-certificate",
        "client-key",
    ]
    assert files["no_log"] is True
    assert worker[2]["ansible.builtin.file"]["mode"] == "0750"

    main = [task.get("name") for task in task_list("main.yml")]
    worker_import = main.index("Import the fixed-worker authority TLS installation")
    assert main[worker_import + 1] == "Import reusable worker slots and runtime paths"
    authority_import = main.index("Import the external-boot authority credential installation")
    assert main[authority_import - 1] == "Record the installed external-boot authority revision"
    assert main[authority_import + 1] == "Install protected authority S3 credentials"


def test_renewal_playbook_installs_credentials_in_the_reviewed_order() -> None:
    """ADR-0803: preconditions, authority files, one restart, then worker files and verification."""
    playbook = ROOT / "deploy" / "ansible" / "playbooks" / "renew-local-authority-tls.yml"
    play = cast(list[dict[str, Any]], yaml.safe_load(playbook.read_text()))[0]
    assert play["hosts"] == "live_vm_runners"
    tasks = cast(list[dict[str, Any]], play["tasks"])
    names = [task["name"] for task in tasks]

    def module(task: dict[str, Any]) -> str:
        known = {"name", "when", "loop", "loop_control", "register", "delegate_to", "become"}
        known |= {"changed_when", "check_mode", "vars"}
        (key,) = [k for k in task if k not in known]
        return key

    allowed = {
        "ansible.builtin.assert",
        "ansible.builtin.command",
        "ansible.builtin.import_role",
        "ansible.builtin.meta",
        "ansible.builtin.slurp",
        "ansible.builtin.systemd_service",
    }
    assert {module(task) for task in tasks} <= allowed
    imports = [
        (
            task["ansible.builtin.import_role"]["name"],
            task["ansible.builtin.import_role"]["tasks_from"],
        )
        for task in tasks
        if module(task) == "ansible.builtin.import_role"
    ]
    assert imports == [
        ("local_worker_host", "worker_install_dirs.yml"),
        ("live_vm_host", "authority_preflight.yml"),
        ("live_vm_host", "authority_credentials.yml"),
        ("live_vm_host", "worker_authority_tls.yml"),
        ("live_vm_host", "tls_expiry.yml"),
    ]
    assert tasks[0]["when"] is False
    lane = cast(list[str], tasks[1]["ansible.builtin.assert"]["that"])
    assert "live_vm_host_worker_authority_instance == live_vm_host_authority_instance" in lane

    order = [
        "Validate protected authority inputs before host mutation",
        "Verify the source certificate chains each side checks at runtime",
        "Require each source certificate to match its key",
        "Require a clean controller checkout at exactly the installed revision",
        "Install the authority credentials",
        "Reset the authority unit's failed state before its planned restart",
        "Restart the authority after changed credentials",
        "Restart the authority when no credential changed",
        "Install the fixed-worker authority TLS files",
        "Require installed authority certificates to outlive the expiry margin",
        "Require the authority to be active",
        "Verify the installed certificate chains each side checks at runtime",
        "Require each worker to verify the authority serving the installed certificate",
    ]
    assert [names.index(name) for name in order] == sorted(names.index(name) for name in order)
    by_name = {task["name"]: task for task in tasks}
    reset = by_name["Reset the authority unit's failed state before its planned restart"]
    assert reset["ansible.builtin.command"]["argv"][:2] == ["systemctl", "reset-failed"]
    assert by_name["Restart the authority after changed credentials"]["ansible.builtin.meta"] == (
        "flush_handlers"
    )
    restart = by_name["Restart the authority when no credential changed"]
    assert restart["when"] == "not live_vm_host_authority_credentials.changed"
    assert restart["ansible.builtin.systemd_service"]["state"] == "restarted"
    for task in tasks[: names.index("Install the authority credentials")]:
        if module(task) == "ansible.builtin.command":
            assert task["delegate_to"] == "localhost" and task["become"] is False, task["name"]
    expiry = by_name["Require installed authority certificates to outlive the expiry margin"]
    checked = [item["name"] for item in expiry["vars"]["live_vm_host_tls_expiry_certificates"]]
    assert len(checked) == 6
    assert all(
        "key" not in item["path"] for item in expiry["vars"]["live_vm_host_tls_expiry_certificates"]
    )


def test_authority_proof_resolves_the_role_siblings_it_imports() -> None:
    """#3273: live_vm_host imports local_worker_host, so every carrier play sets the roles path."""
    proof = _text(AUTHORITY_PROOF)
    runs = re.findall(
        r'(ANSIBLE_ROLES_PATH="?\$source_root/deploy/ansible/roles"?(?: \\\n\s*| ))?'
        r"uv run --with ansible-core==2\.21\.1 ansible-playbook",
        proof,
    )
    assert len(runs) == 3
    assert all(runs), runs
    assert proof.count("ansible-playbook") == 3
    assert "role: $source_root/deploy/ansible/roles/live_vm_host" in proof


def test_authority_proof_tears_down_only_after_its_prerequisites_installed_acl() -> None:
    """#3273: teardown becomes unprivileged accounts, which needs the role-installed acl."""
    defaults = _yaml(DEFAULTS)
    assert "acl" in cast(list[str], defaults["live_vm_host_authority_packages"])
    proof = _text(AUTHORITY_PROOF)
    marker = '"$remote_root/prerequisites-installed"'
    prerequisites = proof.index("--tags authority_prerequisites")
    assert proof.index(f"touch {marker}") > prerequisites
    assert proof.index(f"touch {marker}") < proof.index('createdb "$database"')
    cleanup = proof[proof.index("<<'REMOTE_CLEANUP'") : proof.index("\nREMOTE_CLEANUP\n")]
    guard = (
        f"if [[ ! -f {marker} ]]; then\n"
        '  echo "teardown skipped: the authority prerequisites never installed" >&2\n'
        "elif [[ -f $source_root/deploy/ansible/playbooks/authority_host_teardown.yml"
    )
    assert guard in cleanup
    assert cleanup.index(guard) < cleanup.index("ansible-playbook -i inventory")


GUEST_APPARMOR_TASKS = LOCAL_WORKER / "tasks" / "guest_apparmor.yml"


def _guest_apparmor_tasks() -> list[dict[str, Any]]:
    return yaml.safe_load(GUEST_APPARMOR_TASKS.read_text(encoding="utf-8"))


def _guest_apparmor_task(name: str) -> dict[str, Any]:
    for block in _guest_apparmor_tasks():
        for task in block.get("block", []):
            if task["name"] == name:
                return {**task, "when": block["when"]}
    raise AssertionError(f"no task named {name!r}")


def test_guest_apparmor_gate_is_debian_with_apparmor_enabled() -> None:
    fact = _task(
        _guest_apparmor_tasks(), "Decide whether session guests get per-domain AppArmor profiles"
    )
    expression = cast(dict[str, str], fact["ansible.builtin.set_fact"])[
        "local_worker_host_guest_apparmor"
    ]
    env = Environment(undefined=StrictUndefined)
    for family, status, expected in [
        ("Debian", "enabled", "True"),
        ("Debian", "disabled", "False"),
        ("RedHat", "enabled", "False"),
    ]:
        facts = {"os_family": family, "apparmor": {"status": status}}
        assert env.from_string(expression).render(ansible_facts=facts).strip() == expected
    no_fact = env.from_string(expression).render(ansible_facts={"os_family": "Debian"})
    assert no_fact.strip() == "False"


def test_guest_apparmor_runs_on_both_host_plays() -> None:
    local = yaml.safe_load((LOCAL_WORKER / "tasks" / "main.yml").read_text(encoding="utf-8"))
    local_import = _task(local, "Confine session guests with per-domain AppArmor profiles")
    assert local_import["ansible.builtin.import_tasks"] == "guest_apparmor.yml"
    runner = yaml.safe_load(MAIN_TASKS.read_text(encoding="utf-8"))
    runner_import = _task(runner, "Import reusable session guest AppArmor confinement")
    assert runner_import["ansible.builtin.import_role"] == {
        "name": "local_worker_host",
        "tasks_from": "guest_apparmor.yml",
    }
    assert runner_import["vars"] == {
        "local_worker_host_operator_user": "{{ live_vm_host_operator_user }}"
    }
    names = [t["name"] for t in runner]
    assert names.index("Import reusable session guest AppArmor confinement") < names.index(
        "Install the boot-persistent session libvirtd system unit"
    )


def test_guest_apparmor_role_files_exist() -> None:
    for task_name in ("Install the QEMU confinement shim", "Install the AppArmor profile helper"):
        source = _guest_apparmor_task(task_name)["ansible.builtin.copy"]["src"]
        assert (LOCAL_WORKER / "files" / source).is_file()
    hook = _guest_apparmor_task("Install the KDIVE libvirt qemu hook")
    assert "'kdive_guest_apparmor_hook.py'" in hook["ansible.builtin.copy"]["content"]
    assert (LOCAL_WORKER / "files" / "kdive_guest_apparmor_hook.py").is_file()


def test_guest_apparmor_links_every_emulator_name() -> None:
    find = _guest_apparmor_task("Find the host's QEMU system emulator names")
    assert find["when"] == "local_worker_host_guest_apparmor"
    assert cast(dict[str, str], find["ansible.builtin.find"])["file_type"] == "any"


def test_guest_apparmor_sudoers_and_daemon_rules() -> None:
    sudoers = _guest_apparmor_task(
        "Allow the operator to run exactly the profile helper operations"
    )
    copy = cast(dict[str, str], sudoers["ansible.builtin.copy"])
    assert copy["validate"] == "visudo -cf %s"
    assert copy["mode"] == "0440"
    assert copy["content"].count("NOPASSWD:") == 1
    assert (
        "/usr/lib/kdive/kdive-guest-apparmor prepare, /usr/lib/kdive/kdive-guest-apparmor release"
        in copy["content"]
    )
    rule = _guest_apparmor_task(
        "Let the libvirtd profile exec sudo for the hook and the confinement shim"
    )
    block = cast(dict[str, str], rule["ansible.builtin.blockinfile"])
    assert block["path"] == "/etc/apparmor.d/local/usr.sbin.libvirtd"
    assert block["block"].splitlines() == [
        "{{ local_worker_host_sudo_binary.stdout }} PUx,",
        "/usr/bin/kdive-qemu-confine PUx,",
    ]


def test_guest_apparmor_reloads_the_libvirtd_profile_on_every_converge() -> None:
    """A reload gated on the block changing is never retried after it fails once."""
    install = next(block for block in _guest_apparmor_tasks() if "block" in block)
    reload = next(
        task
        for task in install["block"]
        if task["name"] == "Reload the libvirtd profile with the hook's rules"
    )
    assert "when" not in reload
    assert reload["ansible.builtin.command"]["argv"] == [
        "apparmor_parser",
        "-r",
        "/etc/apparmor.d/usr.sbin.libvirtd",
    ]
    assert reload["changed_when"] == "local_worker_host_libvirtd_local_rule.changed"


def test_guest_apparmor_removal_branch_covers_every_installed_path() -> None:
    removal = _guest_apparmor_task("Remove the session guest AppArmor files")
    assert removal["when"] == "not local_worker_host_guest_apparmor"
    assert set(removal["loop"]) == {
        "/etc/libvirt/hooks/qemu.d/50-kdive-guest-apparmor",
        "/etc/sudoers.d/kdive-guest-apparmor",
        "{{ local_worker_host_guest_apparmor_shim_dir }}",
        "/usr/bin/kdive-qemu-confine",
        "/usr/lib/kdive/kdive-guest-apparmor",
        "/var/lib/kdive/guest-apparmor",
    }
    rule = _guest_apparmor_task("Remove the hook's sudo and shim rules from the libvirtd profile")
    assert rule["ansible.builtin.blockinfile"]["state"] == "absent"


def _session_unit_content(gated: bool) -> str:
    tasks = yaml.safe_load(_text(MAIN_TASKS))
    install = _task(tasks, "Install the boot-persistent session libvirtd system unit")
    content = cast(dict[str, str], install["ansible.builtin.copy"])["content"]
    env = Environment(undefined=StrictUndefined, trim_blocks=True)
    return env.from_string(content).render(
        live_vm_host_operator_user="op",
        live_vm_host_worker_libvirt_group="kdive-live-libvirt",
        local_worker_host_guest_apparmor=gated,
        local_worker_host_guest_apparmor_shim_dir="/usr/lib/kdive/qemu-confine",
    )


def test_session_libvirtd_unit_puts_the_shim_first_when_gated() -> None:
    assert (
        "Environment=PATH=/usr/lib/kdive/qemu-confine:/usr/local/sbin:/usr/local/bin:"
        "/usr/sbin:/usr/bin:/sbin:/bin\n"
    ) in _session_unit_content(True)
    assert "Environment=PATH=" not in _session_unit_content(False)


@pytest.mark.parametrize(
    ("environ", "passes"),
    [
        ("XDG_RUNTIME_DIR=/run\0PATH=/usr/lib/kdive/qemu-confine:/usr/bin\0", True),
        ("PATH=/usr/lib/kdive/qemu-confine:/usr/bin\0", True),
        ("PATH=/usr/local/sbin:/usr/bin\0", False),
        ("LD_LIBRARY_PATH=/usr/lib/kdive/qemu-confine:\0", False),
    ],
)
def test_verify_requires_the_shim_on_the_running_daemon_path(environ: str, passes: bool) -> None:
    tasks = yaml.safe_load(_text(VERIFY_TASKS))
    check = _task(tasks, "Require the confinement shim first on the session libvirtd PATH")
    assert check["when"] == "local_worker_host_guest_apparmor"
    that = cast(dict[str, list[str]], check["ansible.builtin.assert"])["that"]
    env = Environment(undefined=StrictUndefined)
    env.filters["b64decode"] = lambda value: value
    rendered = env.from_string("{{ " + that[0] + " }}").render(
        live_vm_host_system_libvirt_environ={"content": environ},
        local_worker_host_guest_apparmor_shim_dir="/usr/lib/kdive/qemu-confine",
    )
    assert rendered == str(passes)


def test_guest_apparmor_hook_gets_the_operator_uid() -> None:
    hook = _guest_apparmor_task("Install the KDIVE libvirt qemu hook")
    copy = cast(dict[str, str], hook["ansible.builtin.copy"])

    def role_file(_kind: str, name: str) -> str:
        return (LOCAL_WORKER / "files" / name).read_text(encoding="utf-8")

    rendered = (
        Environment(undefined=StrictUndefined)
        .from_string(copy["content"])
        .render(
            lookup=role_file,
            local_worker_host_operator_user="op",
            ansible_facts={
                "getent_passwd": {"op": ["x", "1234", "1234", "", "/home/op", "/bin/sh"]}
            },
        )
    )
    assert 'OPERATOR_UID = "1234"' in rendered
    assert "@OPERATOR_UID@" not in rendered
    assert (copy["dest"], copy["mode"]) == (
        "/etc/libvirt/hooks/qemu.d/50-kdive-guest-apparmor",
        "0755",
    )


@pytest.mark.parametrize(
    ("daemon", "confine_exists", "environ", "adopted"),
    (
        ("libvirtd", True, "XDG_RUNTIME_DIR=/run\0PATH={confine}:/usr/bin\0", True),
        ("libvirtd", True, "PATH=/usr/bin:{confine}\0", False),
        ("libvirtd", True, "LD_LIBRARY_PATH={confine}:/x\0PATH=/usr/bin\0", False),
        ("libvirtd", True, "HOME=/home/op\0", False),
        ("libvirtd", True, "PATH=/usr/bin\0PATH={confine}:/usr/bin\0", False),
        ("libvirtd", True, None, False),
        ("libvirtd", False, "PATH=/usr/bin\0", True),
        ("virtqemud", True, "PATH=/usr/bin\0", True),
    ),
)
def test_installer_refuses_an_adopted_libvirtd_without_the_shim_path(
    tmp_path: Path, daemon: str, confine_exists: bool, environ: str | None, adopted: bool
) -> None:
    """ADR-0879: an adopted daemon that predates the shim directory runs QEMU unconfined, and
    nothing downstream can tell, so the installer must refuse to adopt it."""
    confine = tmp_path / "qemu-confine"
    if confine_exists:
        confine.mkdir()
    proc = tmp_path / "proc"
    (proc / "4242").mkdir(parents=True)
    if environ is not None:
        (proc / "4242" / "environ").write_text(environ.format(confine=confine), encoding="utf-8")
    result = subprocess.run(
        [
            "/bin/bash",
            "-c",
            'source "$1"; _require_confined_libvirt_daemon 4242 "$2" "$3" "$4"',
            "bash",
            str(INSTALLER),
            daemon,
            str(confine),
            str(proc),
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert (result.returncode == 0) is adopted, result.stderr
    if not adopted:
        assert "session libvirtd 4242" in result.stderr
        assert ("drain Systems" in result.stderr) is (environ is not None)


def test_installer_checks_the_path_of_every_adopted_daemon() -> None:
    text = _text(INSTALLER)
    main = text[text.index('libvirt_tuple_action="$_libvirt_tuple_action"') :]
    main = main[: main.index("\nfi\n")]
    assert 'libvirt_tuple_pid="$_libvirt_tuple_pid"' in main
    adopt = main[main.index("\nelse\n") :]
    assert '_require_confined_libvirt_daemon "$libvirt_tuple_pid" "$_libvirt_daemon"' in adopt
    assert "/usr/lib/kdive/qemu-confine" in adopt


@pytest.mark.parametrize(
    ("daemon", "installed", "confined"),
    [("libvirtd", True, True), ("libvirtd", False, False), ("virtqemud", True, False)],
)
def test_installer_scopes_the_confinement_environment(
    tmp_path: Path, daemon: str, installed: bool, confined: bool
) -> None:
    confine = tmp_path / "test shim"
    if installed:
        confine.mkdir()
    script = _text(INSTALLER).replace("/usr/lib/kdive/qemu-confine", "${shim_dir}")
    installer = tmp_path / "installer"
    installer.write_text(script)
    result = subprocess.run(
        [
            "bash",
            "-c",
            """
shim_dir="$3"
source "$1"
virsh() { return 0; }
prlimit() { printf '%s\\n' "$@"; exit 0; }
_libvirt_daemon=$2 _libvirt_pid=pid _libvirt_socket=sock
_libvirt_executable=daemon _libvirt_config=config
_start_libvirt_daemon /run /run/kdive op 1 2 3
""",
            "bash",
            str(installer),
            daemon,
            str(confine),
        ],
        check=True,
        text=True,
        capture_output=True,
    )
    argv = result.stdout.splitlines()
    assert ("XDG_CONFIG_HOME" in argv) is confined
    assert any(arg.startswith(f"PATH={confine}:") for arg in argv) is confined
    assert "XDG_RUNTIME_DIR=/run/kdive" in argv
