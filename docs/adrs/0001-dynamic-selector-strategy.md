# ADR 0001 — Dynamic selector strategy: layered chains, not hardcoded selectors

- Status: accepted
- Date: 2026-10-19

## Context

Hardcoded CSS/XPath selectors in extraction code are the #1 cause of
scraper breakage and the #1 source of silent data corruption. We needed
extraction that survives website changes and tells us when it doesn't.

## Decision

1. **No selectors in code.** Every field in a site config declares an
   ORDERED chain of strategies: JSON-LD → microdata → stable attributes →
   CSS/XPath → regex → plugin. First success wins; provenance is stored
   per field (`records.field_sources`).
2. **Structured data first.** JSON-LD/microdata are semantic — they change
   far less than markup. Configs are expected to prefer them.
3. **Selector health.** Every attempt is counted per strategy; 50
   consecutive failures disable a strategy (cooldown) and the chain
   auto-degrades. Alerts fire on primary-strategy failure.
4. **Strict coercion.** A value that cannot become its declared type is a
   strategy failure, driving health — never a silent default.

## Consequences

- A site breakage degrades to fallbacks and pages humans instead of
  corrupting data.
- The cost: config authors must think in chains, and the config schema is
  stricter (documented in docs/site-configs.md).
