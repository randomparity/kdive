#!/usr/bin/python3
"""libvirt qemu hook: load and unload KDIVE session guests' AppArmor profiles (ADR-0879).

Every libvirt daemon on the host runs this script, inside its AppArmor profile; it acts only
for the KDIVE operator's daemons and execs nothing except sudo. The role substitutes the
operator's UID when it installs this file.
"""

from __future__ import annotations

import os
import sys

OPERATOR_UID = "@OPERATOR_UID@"
HELPER = "/usr/lib/kdive/kdive-guest-apparmor"
SUDO = "/usr/bin/sudo"
_OPERATIONS = {("prepare", "begin"): "prepare", ("release", "end"): "release"}


def main(argv: list[str]) -> int:
    operation = _OPERATIONS.get((argv[2], argv[3])) if len(argv) > 3 else None
    if operation is None or str(os.getuid()) != OPERATOR_UID:
        sys.stdin.buffer.read()
        return 0
    os.execv(SUDO, [SUDO, "-n", HELPER, operation])


if __name__ == "__main__":
    sys.exit(main(sys.argv))
