# ADR-104: Jev as a hosted decider

**Status:** accepted (owner 2026-12-25: a local model first, Jev directly supported). Extends
ADR-101 and ADR-103.

## Decision

- `model.decider.change` accepts `provider: jev`, next to the local `opendecider`. Same question,
  same confidence floor, same fallback: a failure or an unsure answer keeps both facts, flagged.
- The client speaks TypeSafe's own API: `POST https://api.typesafe.ai/v1/systemone`, one `noul`
  question, P(yes) at `answers.<name>.noul` (docs.typesafe.ai/api, read 2026-12-25). Gateways
  use other paths and are not supported.
- **Off unless configured.** Choosing it sends the two sentences of an unclear change out of the
  machine. A sentence of a record above `consent.remote_llm_max_tier` is never sent.
- The key comes from an environment variable (`TYPESAFE_API_KEY`), never from the configuration.
  A missing key stops the start. Only https is accepted, except for this machine.
- No retry. The model version that answered is stored with the decision, since `jev-latest` moves.

## Consequences

- Tested against a fake server only. A live call needs the owner's approval and a key.
- TypeSafe's privacy policy offers zero data retention on request; without it no period is stated.
- The read-path and routing deciders do not accept `jev`: they would send whole memories.
