"""Owner-controlled authority host configuration for file-journal tests."""

import os
from pathlib import Path

from kdive.providers.external_boot_authority.host import AuthorityHostConfig


def _file(path: Path, *, mode: int, content: str = "value") -> Path:
    path.write_text(content, encoding="utf-8")
    path.chmod(mode)
    return path


def _config(tmp_path: Path) -> AuthorityHostConfig:
    journal = tmp_path / "journal"
    journal.mkdir(mode=0o700)
    return AuthorityHostConfig(
        authority_instance="authority-a",
        authority_uid=os.geteuid(),
        authority_gid=os.getegid(),
        authority_client_gid=os.getegid(),
        journal_dir=journal,
        request_socket=tmp_path / "request" / "authority.sock",
        provider_socket=tmp_path / "libvirt.sock",
        database_dsn=_file(tmp_path / "database-dsn", mode=0o400),
        server_private_key=_file(tmp_path / "service-credential", mode=0o400),
        server_certificate=_file(tmp_path / "server-certificate", mode=0o400),
        server_ca=_file(tmp_path / "server-ca", mode=0o400),
        worker_client_ca=_file(tmp_path / "worker-client-ca", mode=0o400),
        health_client_certificate=_file(tmp_path / "health-client-certificate", mode=0o400),
        health_client_key=_file(tmp_path / "health-client-key", mode=0o400),
        state_dir=tmp_path / "state",
    )
