# Local authority baseline root implementation

Expected implementation size: 130–245 changed lines across the baseline selection,
provider forwarding, XML and tests. Fixed design denominator: 250 changed lines (M), #3794.

1. Extend the authority and concrete provisioner calls with the bound root specification.
   Validate the storage tokens. Exercise their forwarding using the actual authority adapter
   and the fake libvirt connection. focused-test: provider regression for the defined XML,
   retained identity, storage flags, serial and crash policy.
2. Resolve the selected arguments where guestfs already inspects the baseline.
   Substitute the whole-disk device only after a matching disk/UUID check for an initrd-less
   filesystem UUID. Validate reused artifacts and intent before define. focused-test: fake
   guestfs tests for geometry and UUID mismatch, rejection of a foreign disk such as `/dev/sda1`,
   and an interrupted kernel-only baseline that reproves its disk and rejects an incompatible
   old intent before defining the domain.
3. Render the selected arguments in both authority consumers, preserving ordinary local
   provisioning. focused-test: local XML and existing provisioning command-line tests.
4. Run native Linux checks, independent review and a candidate-bound native ppc64le first
   boot through the authority. Check inactive XML, readiness and teardown of only the test
   resource. task-test-not-applicable: the ADR amendment explains the implemented rule
   and has no executable behavior of its own.
