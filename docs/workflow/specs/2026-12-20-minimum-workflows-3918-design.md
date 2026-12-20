# Assess the minimum KDIVE 0.6.0 workflows (#3918)

## Problem

The qualification inventory counts cases. Release reviewers also need to know which
kernel experiment would become impossible if they stopped supporting a particular path.

## Scope

Write one workflow-first assessment in the contributor guides. Link it from the documentation
index. Start from the smallest deployment that lets a project reproduce a kernel problem,
inspect it and check a fix. Explain who operates it and what additional paths buy the user.

Use the shipped architecture, tool and role contracts, install paths, platform guide and
coverage inventory as the baseline. Separate recommendations for #3920 from current obligations.
These sources keep their existing owners. No interface, caller or qualification rule changes.

### Failure model

- Actors and deployments — kernel developers, agents, operators and release reviewers comparing
  host processes, Compose and Helm across local and remote libvirt.
- Invariants and assets at stake — accurate support claims, project boundaries, native versus
  emulated results, and traceable evidence without private lab details.
- Accepted failure classes — later inventory drift is possible because this is a dated assessment.
  Pin the inventory revision and identify its sources so a reviewer can check for changes.
- Covered elsewhere — #3919 examines ownership and recovery. #3920 decides scope. #3921 changes
  the product and contract. #3922, #2803 and #2818 own proofs. #2819 owns publication gates.

## Success

1. A reader can trace the indispensable jobs to roles, tools and a minimum deployment.
2. Group paths with equivalent needs and costs. Distinguish host and guest combinations,
   architectures, accelerators, provider capabilities, run modes and public or operator surfaces
   where support differs. Give each group a need, burden and keep, defer or drop recommendation.
3. Separate implementation, documentation and prior proof for each group. Cite candidate,
   environment and outcome for credited results. Mark missing or partial evidence and preserve
   the qualification and publication obligations in #2818 and #2819.

## Validation

- **Workflow and support judgments (1–3)** — Mode: task-test-not-applicable. No program
  consumes these recommendations. Whether two paths serve the same job or a historical run
  supports a claim requires comparing the guide with the cited sources. Review the groups
  against the registry, catalog, expanded coverage cases and dated run records.
- **Index navigation (1)** — Mode: focused-test. Stage the index link before adding the guide.
  Expect `just docs-links` to flag its missing target, then pass with the guide in place.
  Run `just docs-paths` and `just coverage-check` to check references and inventory ownership.
