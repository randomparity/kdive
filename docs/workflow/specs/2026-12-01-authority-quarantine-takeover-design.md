# Recover a provision quarantine followed by a takeover

A provision task can outlive its worker lease. The replacement worker can allocate another
attempt before the original task records its retained quarantine. In #3796 the successor
then advanced the authority journal through its three takeover phases. The predecessor still
owned the System. The worker could not acknowledge the successor until the receipt was
consumed, and the reconciler required the exact terminal journal head to consume it.

## Prevent a new occurrence

During candidate resolution, a terminal unconsumed receipt for the same System prevents
starting a takeover. Repeat this condition in the database journal compare-and-swap under
the existing System lock. Resolution alone cannot serialize a later database append. A failed
append can leave the existing one-record unconfirmed file tail, handled by the authority's
existing journal retry protocol. Consuming a receipt restores normal takeover eligibility.

## Cut over between authority requests

Prevent new requests and gracefully drain the authority service's own shielded tasks before
migration. Check for a pending retained provision whose database head is the successor's
watermark or takeover superseded. Abort the migration if such a partial confirmed suffix
exists. Report the affected System and preserve its evidence for investigation.

## Recover an existing deployment

Extend only the reconciler's retained-provision path during requested preactivation teardown.
Keep all existing lease, role, current-attempt and lock checks. Require an allocating successor
for the same System and provision job, a later job attempt and the immediately following
generation. Verify its identity and the predecessor's receipt binding. From the immutable
terminal digest, calculate the hashes of the only accepted suffix, in order: watermark,
takeover superseded, takeover acknowledged. Each uses the successor's identical binding,
null observation and outcome, consecutive sequence, and the preceding digest. Compare to the
actual ownership head and its canonical payload. These comparisons authenticate the suffix
without persisting a reconstructed record. A mismatch leaves both attempts intact.

Only the existing quarantine consumption and obsolete provision cancellation may follow.
A live worker cannot acknowledge its successor after cancellation. Existing teardown
allocation can supersede the abandoned candidate. System teardown still requires an
independent authority receipt proving absence and the normal core cleanup. The deployment
keeps its journal, receipt bytes, System and Allocation until their normal gates allow progress.

## Validation

Exercise the preallocated candidate against an actual database terminal append and the upgraded
database role functions. Reproduce the old three-record advance before upgrading, verify
idempotent repair using a binding with non-ASCII, quotes, backslashes and punctuation. Check mismatched chain, receipt and candidate evidence. Exercise the
remaining release fence and supported preactivation teardown path. #3794 owns baseline boot
and #3123 owns the subsequent uploaded-debuginfo proof. Live deployment requires operator
approval. The design follows ADR-0623 and the forward migration policy in ADR-0015.
