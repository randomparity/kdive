# Independent accepted fake execution

## Problem and scope

[#3939](https://github.com/randomparity/kdive/issues/3939) requires an effect to survive
its submitting worker. The existing manager preserves data, but worker-local calls apply
creation, destruction and both capture writes. The approved interface is one independently
spawned fixture executor per case (Q-3939-FIXTURE, `ANSWER: A`). Its target generation and
observations are test data, not a new production contract or recovery policy.

Keep the existing queue, workers, Resource binding, fake provider, disposable Postgres and
versioned store. Extend `tests/integration/ownership/` and its developer guide. Leave existing
production-failure reproductions intact. Fault wiring belongs to #3937, durable invocation
attempts to #3938, production recovery to #3932, adapters to #3934 and native proof to #3922.
No production seam, real-provider, database or deployment changes; no ADR is needed for this
local fixture interface.

## Execution and evidence

The controller owns a manager, one executor process and spawned worker submitters. A queue
carries operation submissions and controller stage commands. Accepted work belongs to the
executor, so worker termination cannot cancel it. Commands advance one named operation at a
time and return a checked acknowledgement; a staged operation cannot block another submission.
A failure or absent response fails the test with operation, stage and expected evidence.

Each operation binds a unique effect identity, actual job invocation/attempt, submitting
worker, System, target and fixture generation. A single executor serializes inventory changes
and the ordered history. Record acceptance, applied effect or raw/redacted exact object
version, completion and delivered reply as separate observations. Read state independently
of jobs and require matching identities, generations, sequence and effect counts. Creation
under a reused name cannot silently replace another generation; destruction cannot remove a
foreign generation. Capture uses existing conditional-write behavior and exact version data.

Stages cover acceptance before effects, raw-only capture, completion before reply, and cleanup.
Drive either accepted operation to completion first. The integration proof kills capture
attempt one after observing its actual queued binding and live claim, verifies same-deadline
expiry, then starts attempt two for the same job on the same executor. Check distinct execution
IDs, exact versions, actual bound attempts and the preserved history prefix in both orders.
A lost reply preserves completion evidence.
Permanent submitter loss leaves no fabricated reply or job success. Verify controller-observed
SIGKILL exit and process non-liveness before advancing the delayed effect. Check the original
claim live and then expired on the database clock using the existing harness helpers.
Immediately after death and before advancing, independently inspect inventory and object
versions. A raw-only capture has its exact raw version and no redacted object. Accepted create
has no target; accepted destroy retains its original target/generation until the named destroy
barrier is released, then records exactly one matching removal. Delayed observations cannot
stand in for physically delayed effects; an eager write with a delayed event must be detected.

A test-driver adoption requires exact completed identity, generation and observed inventory or
capture versions; adoption makes no second effect. Separately, a hold with incomplete or wrong
evidence records retained owner, reason, missing evidence, safe inspection action and withheld
conflicting effect. These demonstrate fixture observability before #3931; they neither dispatch
production recovery nor turn an unsafe backend path into a passing recovery test.

## Success and validation

Ordinary tests cover create, destroy and capture; accepted completion after actual worker death;
both completion orders; partial writes; reply loss; cleanup barriers; adoption and actionable
holds. Negative cases remove an observation or barrier, alter identity/generation, duplicate an
effect, or make an executor fail. Each must fail for the intended assertion. Preserve the
existing #3925 controls and explicit failing reproductions, with the #3921 migration table.

Use committed Linux snapshots for focused and full tests on macOS. Run format/lint, whole-tree
type, fake and documentation guards, staged hooks and final Linux suite. The installed pre-push
hook and GitHub CI remain independent gates. Record actual commands, revisions and durations.

## Failure model

- Actors and deployments: ordinary CI/developers with trusted disposable test inputs, Linux,
  spawned workers, one fixture executor and disposable Postgres/versioned S3.
- Invariants/assets: exact effect identity and counts, ordered observable state after death,
  truthful completion evidence, bounded waits, complete process and object cleanup.
- Accepted failure classes: no proof for a real provider or deployed termination witness;
  fixture results are explicitly restricted to the disposable environment.
- Covered elsewhere: backend settlement/recovery #3932, fault wiring #3937, invocation attempts
  #3938, real adapters #3934, native deployment qualification #3922.

Cleanup runs before bucket teardown: stop owned submitters, close executor work, join or kill
and reap owned processes, shut down manager, then remove test objects and versions. Cleanup
failure is a test failure. No shared daemon/container sweep or host cleanup is performed.
