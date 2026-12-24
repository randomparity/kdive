## Summary

<!-- What does this PR change, and why? Describe what the code does now. -->

## Linked issue

<!-- e.g. Closes #123 -->

## Checklist

- [ ] Relevant checks pass; tests added or updated when behavior changes
- [ ] `just ci` passes locally
- [ ] Commits follow Conventional Commits (imperative subject ≤72 chars, one logical change each)
- [ ] This is not a squash merge for a code PR (small commits are kept so `git bisect` stays useful)
- [ ] Docs updated if behavior changed (README / ARCHITECTURE / ADR / operating docs)
- [ ] Provider contract changed? `fault_inject` and the contract suite changed in this PR, the
      first failing test ran against `fault_inject`, or a `Fake-impact: none -- <reason>`
      trailer explains why not
- [ ] Job claiming, finishing, recovery or repair changed? The same commit changed `fault_inject`,
      the contract suite or `tests/integration/ownership/`, or carries that trailer
- [ ] No retry, recovery, cleanup or ownership logic was added to one provider for behavior a
      second provider would also need (AGENTS.md, "Backend contracts and the reference fake")
