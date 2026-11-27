---
name: feature-review
description: Review a factory feature plan, or verify the integrated behavior after implementation with --implemented.
argument-hint: "<effort> [--implemented]"
---

# Factory feature review

For `--implemented`, use the implementation verification below. Otherwise, review the plan.

Locate the effort under the configured tracker root. Use one fresh, read-only agent. Pass it the
effort path, repo root, and the rubric below. Leave the shaping conversation out of its context.
A different model is helpful when one is available at similar cost. Sonnet is the default.

## Review rubric

Read the feature contract, tickets and relevant existing code. Trace the feature from the normal
entry point to an observable result. For a consequential step, name the invariant or promised
outcome and try a realistic input or event order grounded in the contract, code or fixtures. Choose
relevant cases, such as older and new data during cutover or rollback, an interruption between a
write and its effect, a lost acknowledgment and retry, or a concurrent change before a write or
queued effect. For a rollout, check write ownership and which versions can read each format.
Trace the case to the final state or external effect.

For consequential data handoffs, compare the specific producer and consumer tickets with the
contract, any linked governing rules and proof, and the named sources or fixtures. Compare relevant
source variants, especially when acceptance shows only one format. Use the shared case to check
the expected value, its format and meaning, any conversion and its owner and timing, and the
consumer result, including how missing or unknown values affect it where relevant.

Report only a gap that affects behavior, risks incorrect state, or makes verification unreliable.
For each finding, cite a contract, ticket or symbol. Give the smallest input or event sequence,
the expected outcome, the wrong outcome the cited evidence allows, and the missing rule or proof.
Apply existing governing decisions and proof. Ask about a missing product decision. Mark
plausible risks with unproven premises as checks to run, and reserve blockers for grounded gaps.
Flag acceptance that promises more than its proof demonstrates. If the plan is sufficient,
return PASS. Leave named open decisions alone unless a ticket depends on treating one as settled.

## Resolve

Check each finding against the repo. Report only findings that hold up. If the user has authorized
revisions, apply confirmed changes through the feature reconciliation workflow. Bring unresolved
product decisions back together, with consequences. Leave findings and decisions in the relevant
ticket or contract so they survive the session. Save reproducible counterexamples in the shared
contract scenario or the relevant ticket proof.

Submit the resulting finished issue plans through the approval step in [Factory feature](../feature/SKILL.md).
For acceptance that depends on visual behavior, inspect `UI-Proof: screenshots` and the named
screen, states and observations expected at narrow and wide widths. The header is part of the
ticket revision approved in Plannotator.

Plannotator captures the owner's decision on the current Markdown revisions.

## Verify the implementation

1. Run `python3 "${CLAUDE_PLUGIN_ROOT}/bin/factory" feature-evidence <effort>` from the project root.
   Review the current contract, ticket acceptance, checkout commits, and any missing deliveries.
   Use completed ticket checks as historical evidence. If a branch was squash-merged or the
   contract changed, establish the affected behavior on the current checkout. Record any unfinished
   work or unavailable checkout as a limit of the review. Check integration against the affected
   repos' target refs and their documented merge confirmations.
2. Map the contract guarantees to existing proofs. Run the smallest current test or scenario that
   exercises the feature through its normal entry point and observes the outcome across ticket
   boundaries. For asynchronous work, inspect the final consumer or side effect. Add one failure
   or compatibility case when a plausible failure could survive the ticket gates. Prefer local
   fixtures and existing checks. Reuse their evidence and results for all covered guarantees.
3. If a consequential gap remains, use one fresh read-only reviewer. Give it the current contract,
   exact checkout commits, the scoped code path, and the proof already available. Ask for a concrete
   failing scenario or the minimum check to resolve each gap. Use the review to target a test or
   inspection and distinguish confirmed failures from unresolved findings.
4. Run `feature-evidence` again. If the checked commits, contract or tickets changed, repeat affected checks.
   A dirty checkout can provide working-tree evidence. Attribute commit-level verification only
   to a clean checkout at the recorded commits. Mark the result passed only when all guarantees
   have proof and all required deliveries are accounted for.
5. Write a short `verification.md` alongside the tickets with the contract or ticket revisions,
   exact commits, checked guarantees, commands and results, and any failures or gaps. Reuse this
   report while its revisions, commits, and proof are current. Send confirmed regressions back
   through the owner ticket or a follow-up ticket. For a changed requirement, use `/factory:feature revise`.
