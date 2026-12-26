#!/usr/bin/env bash
#
# Create, check or show the KDIVE host ID of this machine (ADR-0903). KDIVE uses it to see that two
# registered resources are one physical host, or that an address leads to another machine.
#
# The ID is the UUID of a libvirt storage pool that only serves as a label: it is never started and
# its directory need not exist. It is computed from /etc/machine-id, so repeating this is harmless.
#
# Usage: host-id.sh [--connect URI] ensure|show|renew
#   ensure  create the ID if there is none; fail if the ID of another machine is stored
#   show    print the ID
#   renew   replace the ID of another machine, after its disk was copied or its machine ID was reset
#
# Run it on the host itself, not in a container, which has a machine ID of its own.
# --connect names the libvirt that KDIVE uses on this machine (default qemu:///system). The script
# needs no other file, so it also runs over SSH: ssh HOST sudo bash -s -- ensure < host-id.sh
set -euo pipefail

pool=kdive-host-id
application_id=f1679517-a706-409d-8845-8e51405bad5a

fail() {
  echo "host-id.sh: $*" >&2
  exit 1
}

define_pool() {
  virsh -q -c "$uri" pool-define /dev/stdin >/dev/null <<XML ||
<pool type='dir'>
  <name>$pool</name>
  <uuid>$own</uuid>
  <target><path>/var/lib/kdive/host-id</path></target>
</pool>
XML
    fail "could not create the ID, and this host has none now; run the same command again"
  echo "KDIVE host ID created"
}

main() {
  local uri=qemu:///system own pools stored=""
  if [[ "${1:-}" == --connect ]]; then
    uri=${2:?--connect needs a URI}
    shift 2
  fi
  [[ $# == 1 && "$1" =~ ^(ensure|show|renew)$ ]] ||
    fail "usage: host-id.sh [--connect URI] ensure|show|renew"
  # The ID is computed here, so it must not go to the libvirt of another machine. A local socket
  # that is forwarded to one cannot be seen here.
  [[ "$uri" =~ ^[a-z]+(\+unix)?:/// ]] ||
    fail "$uri is not on this machine; run the script on the host itself, for example over SSH"
  own=$(systemd-id128 machine-id --app-specific="$application_id" --uuid) ||
    fail "cannot compute the ID; systemd-id128 and a valid /etc/machine-id are needed"
  pools=$(virsh -q -c "$uri" pool-list --all --name) ||
    fail "cannot list the storage pools of $uri; is libvirt running, and its storage daemon installed?"
  if grep -qxF "$pool" <<<"$pools"; then
    stored=$(virsh -q -c "$uri" pool-uuid "$pool")
  fi

  if [[ "$1" != renew && -n "$stored" && "$stored" != "$own" ]]; then
    fail "the stored ID belongs to another machine: this system was copied, or its machine ID" \
      "was reset. Check that, then run: host-id.sh --connect '$uri' renew"
  fi
  case "$1" in
  show)
    [[ -n "$stored" ]] || fail "$uri has no KDIVE host ID; run: host-id.sh --connect '$uri' ensure"
    echo "$stored"
    ;;
  *)
    if [[ "$stored" == "$own" ]]; then
      echo "KDIVE host ID present"
      return
    fi
    [[ -z "$stored" ]] || virsh -q -c "$uri" pool-undefine "$pool" >/dev/null
    define_pool
    ;;
  esac
}

main "$@"
