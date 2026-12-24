"""Show which old libvirt requests still act after a virtqemud restart (#3988).

Run as root on a disposable host whose libvirt daemons nobody else is using:

    python3 reproduce.py {queued,signaled,dump} {none,clean,kill} [COUNT]

It needs python3-libvirt and virt-admin, creates only guests named q3988-*, and restarts or
kills virtqemud. "none" is the control. Nothing here is specific to one CPU architecture.
"""

import contextlib
import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

import libvirt

UNIT = "virtqemud.service"
URI = "qemu:///system"
CORE = Path("/var/lib/libvirt/images/q3988.core")
CLIENT = f"""
import libvirt, sys
d = libvirt.open("{URI}").lookupByName(sys.argv[2])
print("ready", flush=True)
sys.stdin.readline()
if sys.argv[1] == "dump":
    d.coreDumpWithFormat("{CORE}", 0, libvirt.VIR_DUMP_MEMORY_ONLY)
else:
    getattr(d, sys.argv[1])()
"""


def run(*args: str) -> str:
    return subprocess.run(args, check=True, capture_output=True, text=True).stdout.strip()


def wait(condition: Callable[[], bool], seconds: float) -> bool:
    end = time.monotonic() + seconds
    while not condition() and time.monotonic() < end:
        time.sleep(0.02)
    return condition()


def connect() -> libvirt.virConnect:
    for _ in range(600):
        try:
            return libvirt.open(URI)
        except libvirt.libvirtError:
            time.sleep(0.1)
    raise SystemExit("virtqemud did not come back within 60 s")


def start(name: str, mib: int = 256) -> int:
    """Start a guest with no disk and return its QEMU process ID."""
    connect().createXML(
        f"<domain type='kvm'><name>q3988-{name}</name><memory unit='MiB'>{mib}</memory>"
        "<os><type>hvm</type></os><devices><memballoon model='none'/></devices></domain>"
    )
    return int(Path(f"/run/libvirt/qemu/q3988-{name}.pid").read_text())


def alive(pid: int) -> bool:
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False


def client(operation: str, name: str) -> subprocess.Popen[str]:
    """Connect a client that sends one request when a line arrives on its stdin."""
    args = [sys.executable, "-c", CLIENT, operation, f"q3988-{name}"]
    process = subprocess.Popen(
        args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True
    )
    assert process.stdout and process.stdout.readline() == "ready\n"
    return process


def send(process: subprocess.Popen[str]) -> None:
    assert process.stdin
    process.stdin.write("go\n")
    process.stdin.flush()


def pool(field: str) -> int:
    lines = run("virt-admin", "-c", "virtqemud:///system", "srv-threadpool-info", "virtqemud")
    return next(int(x.split(":")[1]) for x in lines.splitlines() if x.startswith(field))


def limit_pool(least: int, most: int, priority: int) -> None:
    """Destroy is a high-priority call, so it waits only if there are no priority workers."""
    sizes = ("--min-workers", least, "--max-workers", most, "--priority-workers", priority)
    admin = ("virt-admin", "-c", "virtqemud:///system", "srv-threadpool-set", "virtqemud")
    run(*admin, *map(str, sizes))


def restart(arm: str) -> None:
    """Return once a different service run has answered a call; do nothing for the control."""
    if arm == "none":
        return
    old = run("systemctl", "show", UNIT, "-P", "InvocationID")
    if arm == "clean":
        run("systemctl", "restart", UNIT)
    else:
        run("systemctl", "kill", "--kill-whom=main", "--signal=KILL", UNIT)
    assert wait(lambda: run("systemctl", "show", UNIT, "-P", "InvocationID") not in ("", old), 60)
    connect().listAllDomains()
    run("systemctl", "reset-failed", UNIT)


def exits(pid: int) -> tuple[bool, bool]:
    """Say whether QEMU was gone when the new daemon answered, or else went after that."""
    if not alive(pid):
        return True, False
    resume()
    return False, wait(lambda: not alive(pid), 6)


def queued(arm: str) -> tuple[bool, bool]:
    """A destroy waits for a worker thread behind a request that cannot finish yet."""
    blocker, victim = start("blocker"), start("victim")
    slow, request = client("suspend", "blocker"), client("destroy", "victim")
    before = pool("minWorkers"), pool("maxWorkers"), pool("prioWorkers")
    limit_pool(1, 1, 0)
    try:
        os.kill(blocker, signal.SIGSTOP)
        send(slow)
        assert wait(lambda: pool("freeWorkers") == 0, 5)
        send(request)
        assert wait(lambda: pool("jobQueueDepth") == 1, 5), "the request was not queued"
        request.kill()
        restart(arm)
        return exits(victim)
    finally:
        slow.kill()
        resume()
        limit_pool(*before)


def signaled(arm: str) -> tuple[bool, bool]:
    """A destroy has sent SIGTERM to a QEMU that is not reacting yet."""
    victim = start("victim")
    request = client("destroy", "victim")
    os.kill(victim, signal.SIGSTOP)
    send(request)
    time.sleep(1.5)
    request.kill()
    restart(arm)
    return exits(victim)


def dump(arm: str) -> tuple[bool, bool]:
    """QEMU is writing a memory dump; nothing is slowed down."""
    start("victim", 8192)
    request = client("dump", "victim")
    send(request)
    assert wait(lambda: CORE.exists() and CORE.stat().st_size > 64 << 20, 10)
    request.kill()
    restart(arm)
    size = CORE.stat().st_size
    return size >= 8192 << 20, wait(lambda: CORE.stat().st_size > size, 3)


def resume() -> None:
    """Let every guest process that this script stopped run again."""
    for path in Path("/run/libvirt/qemu").glob("q3988-*.pid"):
        with contextlib.suppress(OSError):
            os.kill(int(path.read_text()), signal.SIGCONT)


def cleanup() -> None:
    """Remove this script's guests; one may disappear while it is being removed."""

    def remaining() -> list[libvirt.virDomain]:
        return [d for d in connect().listAllDomains() if d.name().startswith("q3988-")]

    def removed() -> bool:
        for domain in remaining():
            with contextlib.suppress(libvirt.libvirtError):
                domain.destroy()
        return not remaining()

    resume()
    assert wait(removed, 30), "guests named q3988-* are left behind"
    CORE.unlink(missing_ok=True)


def main() -> None:
    case, arm = sys.argv[1:3]
    for _ in range(int(sys.argv[3]) if len(sys.argv) > 3 else 1):
        cleanup()
        try:
            bystander = start("bystander")
            before, after = {"queued": queued, "signaled": signaled, "dump": dump}[case](arm)
            time.sleep(2)  # a new daemon is still reconnecting to guests when it first answers
            row = {"case": case, "restart": arm, "acted_before_new_daemon": before}
            row |= {"acted_after": after, "bystander": alive(bystander)}
            print(json.dumps(row), flush=True)
        finally:
            cleanup()


if __name__ == "__main__":
    main()
