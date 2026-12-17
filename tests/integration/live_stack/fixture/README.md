# Live-script restoration fixture

Prepare a private copy of the native guest for the named live-script spine. The observer
checks the same System before install and after the external-boot release job succeeds.
Its evidence includes the running kernel release, machine architecture, SHA-256 of
`/sys/kernel/notes`, and the size and SHA-256 (or absence) of
`/usr/lib/debug/lib/modules/<upload-release>/vmlinux`. The path uses the uploaded
kernel's release even when the baseline runs a different release.

1. On a private copy, create an ordinary account named `kdive-observer` with a login
   shell compatible with sshd ForceCommand. Give it no administrative groups, sudo,
   or writable boot/debug files. The kernel notes and any original regular debug file
   must be readable with the account's ordinary permissions. An unreadable file fails
   the proof. Each ancestor must be a directory, with one supported package layout:
   Fedora's root-owned `/usr/lib/debug/lib -> usr/lib` alias. Its two fixed target
   components and containing debug directory must be root-owned directories without group
   or other write permission. Other symlinks fail the observation.
2. Install [baseline_observer.py](baseline_observer.py) root-owned at
   `/usr/libexec/kdive-baseline-observer.py` (0644). Install the uploaded kernel tree's
   `include/config/kernel.release` at `/etc/kdive-proof/upload-release` (0644, root-owned).
   The pin is one release followed by LF, at most 64 ASCII release characters.
3. Generate a dedicated Ed25519 observation key pair. Keep the private key on the worker
   host, owner-only. Put only its public key, prefixed with the OpenSSH key option
   `restrict`, in `/etc/kdive-proof/observer.authorized_keys` (0644, root-owned).
   Keep the helper, configuration and all their parent directories unwritable by the
   observation account. Install a unique guest Ed25519 host key on the private copy.
   Preserve it across boots and pin its public key from the offline image on the worker.
4. Install this sshd stanza in the fixture and validate its effective configuration using
   `sshd -t` and `sshd -T -C user=kdive-observer,host=localhost,addr=127.0.0.1`.
   Ensure the normal guest policy disables user-provided SSH environments and the account
   can authenticate only with the intended fixture identity.

   ```text
   Match User kdive-observer
       AuthenticationMethods publickey
       AuthorizedKeysFile /etc/kdive-proof/observer.authorized_keys
       DisableForwarding yes
       PermitTTY no
       PermitUserRC no
       ForceCommand /usr/bin/python3 -I -S /usr/libexec/kdive-baseline-observer.py
   Match all
   ```

5. Run the named test on the worker host with `KDIVE_PROOF_OBSERVER_IDENTITY` set to the
   observation private-key path and `KDIVE_PROOF_OBSERVER_HOST_PUBKEY` to the trusted
   plain host public-key path. The test obtains the provisioned System's loopback port
   from `systems.ssh_info`. Each observation has a 300-second elapsed-time budget that
   includes SSH readiness and hashing. A missing response, invalid identity, permissions
   failure or mismatch fails the test. Inspect the failed phase and the fixture before
   repeating. The guest helper accepts only the literal request `kdive-baseline-observe`
   with empty stdin. It reads at most 1 MiB of kernel notes and a regular debug file up to
   4 GiB, and returns a single JSON record.

Choose a baseline guest kernel and prior debug-file state distinguishable from the upload.
The spine observes all three phases, checks the booted release and staged file against
the upload declaration, and checks the original state again after explicit restoration.
The Milestone proof separately requires the per-System debugger credential to be confined
to its two reviewed fixed operations. Verify that restriction independently on the private
image before native registration. The observation account uses a separate identity.
