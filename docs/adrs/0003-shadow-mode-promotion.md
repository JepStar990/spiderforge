# ADR 0003 — Shadow-mode promotion for versioned parsers

- Status: accepted
- Date: 2026-10-19

## Context

When a site changes, the operator must edit selectors. Editing config in
production is dangerous: the new selectors may be wrong, and bad data may
flow before anyone notices. We needed zero-downtime, self-verifying parser
updates.

## Decision

1. Site configs carry a `version`. The DATABASE stores the ACTIVE config
   (last promoted), the YAML holds the PROPOSED config.
2. A version bump activates **shadow mode**: every fetched page is parsed
   with both configs (one fetch, two parses — no extra traffic). Storage
   always comes from the active config.
3. Batches where the active config extracted nothing are inconclusive and
   never count. A shadow batch passes when it fills every required field
   at least as well as the active config. After `min_batches` (10) clean
   batches, the shadow **auto-promotes** to active.
4. A losing shadow never ships — it alerts and the active config stays.

## Consequences

- Parser updates are verifiable and automatic; bad selectors cannot reach
  production unobserved.
- The version protocol is mandatory: editing selectors without a version
  bump is detected as schema drift and alerts.
