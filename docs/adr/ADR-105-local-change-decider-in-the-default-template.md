# ADR-105: The local change decider is on in the default template

**Status:** accepted (owner 2026-12-26: no Jev now, use the local model; when it is enabled in the
settings it may download itself). Changes the default of ADR-103; extends ADR-084.

## Decision

- The `assistant` template, which `Engine()` uses, sets `model.decider.change` to `opendecider` with
  `backend: onnx` and `min_confidence: 0.6`. `base`, `simple` and `core` stay without a model.
- It is asked only when the words and the dates do not say whether a new home or job replaces the
  known one. Unsure, failed or not available: both facts stay, tagged `disputed` (ADR-101).
- An enabled slot may download its weights on first use (about 600 MB). `settings.local_files_only:
  true` forbids that; `memspine models fetch` gets them earlier; `change: null` turns the model off.
- The three files are pinned by repository revision, size and SHA-256, and checked before each load.
- Missing weights never stop a start, in strict mode too: a start with `local_files_only` and an
  empty cache only warns.

## Consequences

- The first unclear home or job change needs the network once, in the background window worker.
  Without a network the fact is kept beside the known one and flagged.
- The default process uses more memory after the first unclear change, while the model is loaded.
- In a live check (9 invented conversations, 2026-12-26) the rules settled 3; the model was asked 6
  times, was sure enough once and wrong in none. This is a small check, not a quality measurement.
- A template override that names another provider starts with that provider's own settings.
