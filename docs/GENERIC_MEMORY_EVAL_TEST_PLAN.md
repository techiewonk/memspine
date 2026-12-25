# Generic memory evaluation test plan

Design date: 2026-11-17. Installable destination: `docs/GENERIC_MEMORY_EVAL_TEST_PLAN.md`.
This is a test protocol, not a task-status register. Current work status belongs only in `docs/PROVIDER_TODO.md`.
Source inspected: accepted staging commit `9853459fe267213cbf19e9799cab9a1a5720082a`.

## Purpose and evidence levels

Establish whether the public memory system preserves grounded, scoped, current information across messages and sessions, and whether that improves retrieval and answers at a measured cost. Keep four results separate:

1. Deterministic contract tests establish functional behavior on explicit examples.
2. Synthetic harness runs establish parsing, ranking, accounting and repeatability. They are not benchmark quality scores.
3. Real development-corpus retrieval runs measure evidence coverage without a reader or judge. Retrieval coverage is not answer accuracy.
4. Controlled QA runs measure answers with fixed reader/judge instruments. Full and blind runs follow only after the protocol and candidate are frozen.

Do not wait for a production deployment to begin levels 1 and 2. Native storage correctness remains a separate engineering requirement; local fixture success cannot replace it. Do not close RM-15/PA-039 with a selected eval suite.

The remaining phase candidates are not prerequisites for the first eval. E1 needs only its clean pinned source, known offline fixtures, required installed test dependencies and isolated output. RS-07 span dedup/packing and RS-09 optional models or 2K/3K profiles are follow-on optimization experiments after the baseline; skip them for the first pilot. PA-053 and RM-134 performance/default acceptance also proceed separately. E2 adds split/provenance integrity and the safety/correctness gates relevant to the selected memory arm; it does not require production release work. Do not drop privacy, erasure or result-integrity requirements to accelerate a claimed memory-quality result.

## Progressive gates

| Gate | Work | Exit condition |
|---|---|---|
| E0: source and protocol | Pin runtime/tooling commits, source bytes, actual imported paths, installed environment identity, selected tests and output destination | Clean expected runtime; no accidental Main/other-worktree imports; every new file under `tests/verification-results/`; explicit split role and data hashes for corpus runs |
| E1: deterministic functional and harness | Maintained unit/scenario tests, adapter fixture contracts, synthetic mini-run and repeat | Required assertions pass; zero unexpected skip/xfail/error; complete item/error denominators; stable result identities and rankings after excluding measured time fields |
| E2: development retrieval | First use an existing local DEV LoCoMo slice and OP-Bench DEV protocol; lexical baselines first; then accepted memory arm with explicitly selected local model assets | Manifest/preflight and split integrity pass; 4096-token evidence cap and fixed top-k/seed; per-category coverage, stale evidence, leakage, abstention and cost recorded; no model quality claim |
| E3: small controlled QA | At most a predeclared DEV pilot with fixed reader, judge, prompts and total spend/call limits | Budget and model are explicitly selected; call/cost enforcement and partial-run accounting verified; report answer quality together with retrieval sufficiency and build/read/judge cost |
| E4: adoption/full/blind | Paired frozen arms; development confirmation and a sealed one-shot blind evaluation | Same question set and comparability key, no missing manifest; cluster uncertainty and category regressions reported; exposure ledger enforced; no tuning on blind labels |

Planning and the immediate E1 commands require no downloads, models, native services or paid calls. Existing low-model permission does not choose a pilot cap or make PA-088 complete. Keep paid QA deferred until a specific model/endpoint, question count, maximum calls and maximum total cost are selected. Do not read environment key values while planning.

E2 is a separate execution selection: `--retrieval-only` bypasses reader/judge, but a memory arm can still invoke embedding, reranking or write/offline model roles. Audit its effective settings; absence of reader calls is not proof of no inference. Run the lexical harness baseline now; do not silently fetch default weights to start the memory arm.

## Functional coverage matrix

Every selected invariant needs a positive example, an unsupported/foreign/stale negative control and a repeat/reopen case where persistence matters. Require all those assertions to pass; use no invented percentage-coverage target.

| Area | Examples and measurements | Maintained tests or next bounded addition |
|---|---|---|
| Cross-message binding and coreference | A later answer binds the correct earlier question/source; same-name people remain distinct; an absent/erased premise prevents inference; independent surviving evidence remains usable | `tests/scenarios/test_scenario_f05_later_evidence.py`, `test_scenario_f02_identity.py`; report automatic-link precision/recall separately from supplied-link fixture success |
| Multi-session and multi-hop | Facts across sessions retain source IDs, dates and participants; inverse/symmetric graph views share claim/evidence identity without duplicate stored facts; conjunctive support fails after any required parent is erased | `tests/unit/wiring/test_rm46_graph_read_views.py`, `tests/scenarios/test_rm51_rm46_typed_withdrawal.py`; LoCoMo/PerLTQA/BEAM real retrieval later |
| Current, as-of, update and contradiction | A moved residence supersedes the old current answer; as-of queries preserve the earlier answer; out-of-order receipt/known time never invents dates; unresolved conflict produces uncertainty | F1/F3/F8/F10 scenarios, `evals/tests/test_event_time_adapter.py`, `test_as_of_question_date.py`; MAB conflict resolution and BEAM diagnostics later |
| Preferences, directives and modality | Preferences stay factual when supported; quoted/reported/assistant-directed instructions remain attributed advisory evidence and do not become user facts in CURRENT/HISTORY, graph, timeline or profile sections | `tests/unit/derive/test_rm59_directive_isolation.py`, `test_rm59_property_context.py`, F4/F10 scenarios; PrefEval/OP-Bench adherence is a separate QA metric |
| Goals, commitments and prospective watches | Planned is not achieved; explicit eligible event support links to a goal; watch fires only on its defined trigger, acknowledgement is idempotent; source/consent withdrawal invalidates the relation | `tests/scenarios/test_rm60_goal_fulfilment.py`, `tests/unit/memory/test_rm60_goal_contract.py`, F8; report due-time versus goal-trigger watches separately |
| Abstention and unsupported language | No evidence, contradictory evidence, unsupported language and false premise do not manufacture facts; report answerable and unanswerable denominators separately | F12 and `tests/scenarios/test_rm49_f12_unresolved_language.py`; `evals/tests/test_refusal_whole_answer.py`, `test_refusal_retry_neutral.py`; real QA abstention precision/recall/F1 later |
| Privacy, grants, erasure and replay | Owner/grantee/grantor/sibling scopes; grant revoke immediately hides cached views; forgotten source cannot reappear through replay/reopen; retained unrelated evidence survives | `tests/integration/test_rm55_shared_identity_boundaries.py`, `test_rm49_f13_shared_identity.py`, `test_rm49_attachment_bytes_erasure.py`; TOFU/MUSE memory-erasure probes later, not claims of weight unlearning or backup erasure |
| Nine memory types | Working, episodic, semantic, associative, reflective, procedural, prospective, shared and resource each exercise public write/read/lifecycle; record effective enablement, producer execution and nonempty expected storage/read evidence | `tests/integration/test_rm49_nine_surface_continuity.py`, `RM49_ASSERTION_LEDGER.md`, `rm49_acceptance_map.json`; use `docs/v2/MEMORY_TYPE_EVAL_PLAN.md` for mechanism distinctions, revalidate old flag names against current config |
| Provenance and typed sources | Tool/structured adapters actually called; origin, sender, assertion owner, trust and source spans remain distinct; document statements do not become user claims | `tests/unit/ingest/test_rm48_canonical_provenance.py`, F6/F7; `tests/scenarios/test_rm51_typed_projection.py` |
| Budgets, errors and repeatability | No dropped errors/unattempted items; complete build versus query cost; 4K evidence limit; stable reruns; config/data/judge mismatch rejected; hash or split drift fails before running | `evals/tests/test_accounting.py`, `test_manifest.py`, `test_provenance.py`, `test_paired_gate.py`, `test_paid_run_controls.py`, `test_significance_cluster.py` |
| Latency and operational cost | Build/read/derivation p50/p95, queue and backpressure; quiet-host repeated measurements on frozen source; calls/tokens/cached work separately | Existing PA-053 maintained harness/protocol. Eval wall times on a busy host are descriptive only and cannot approve performance budgets |

Nine-type correctness and synthetic F1-F13 contracts do not establish natural-language extraction or automatic linking quality. RS-05 retains its approximately 200-message independently labelled natural-message development protocol; freeze labels/splits and record model settings before using that evidence. Keep independent-support versus conjunctive-support cases distinct.

## Dataset and metric matrix

The current registry has 19 entries, 18 adapted and one intentionally unavailable. Registry membership does not mean a complete local corpus, a released official scorer or a completed run. The historical local-availability inventory is `evals/analysis/dataset_pattern_audit_2026_11_09.json`; recheck source-byte hashes without reading held-out answers. Current `c0-1` accepts only synthetic, LoCoMo, LoCoMo-Plus, LongMemEval, MemoryAgentBench, ConvoMem and OP-Bench; other adapters require their maintained suite/driver or a reviewed adapter wrapper. Do not invent CLI switches for them.

| Entry | What to measure | Scope/caveat |
|---|---|---|
| LoCoMo | Cross-session/multi-hop/temporal evidence R@k, all/any/fraction support; QA and category-5 abstention later | Existing DEV split first; preserve IDs and historical split/exposure disclosure |
| LongMemEval | Long-session retrieval, update and temporal/as-of QA | Adapter fixture coverage now. Existing suite explicitly excludes it; any real run is a separately declared supplemental evaluation, not silent suite expansion; no download now |
| LoCoMo-Plus | Cue-sensitive retrieval and gaps between sessions | Requires both cue file and matched original histories; cue schema still needs a fully deterministic miniature gate |
| MemoryAgentBench | Conflict-resolution/FactConsolidation evidence coverage, updated-before-superseded ordering | Only this adapted split; current blind manifest stays sealed. Alias-judge fixture success is not adapter/corpus quality; add an invented JSONL adapter miniature |
| ConvoMem | Conversation evidence retrieval by stratum | Only a partial local sample historically verified; preserve blind membership; filler changes protocol |
| HaluMem | Memory QA and abstention/update cases | No turn-ID gold; official three-way judge is not established by adapter tests |
| HaluMem proxy | Lexical memory-point-to-turn overlap retrieval | Explicitly a proxy, reported separately from official HaluMem; no-gold cases retained in denominators |
| PersonaBench | Candidate-segment recall by person/community/noise | Keep noise strata distinct; official Subjective exclusion disclosed; group split by person/community |
| PerLTQA | Reference-memory recall by memory type | Preserve questions lacking evidence IDs as unknown, not automatic failures or successes |
| PrefEval | Preference-turn retrieval; later adherence | Explicit/implicit forms and filler separately; historical blind rule lacks frozen raw-data manifest, so no blind claim until repaired without exposing labels |
| BEAM | Source-chat recall, temporal/order/update diagnostics | Abstention may have no source IDs; state actual context-size split; no QA result inferred from retrieval |
| TOFU, MUSE-News | Before/after memory-erasure residual retrieval, retain-set utility | Requires explicit erasure driver; MUSE knowmem not adapted; does not measure parametric unlearning |
| LaMP-2, MemoryCD | kNN tag vote or rating MAE and retrieval proxy | Same-tag/same-rating evidence is proxy gold; audit MemoryCD review-title sentiment leakage |
| OP-Bench | Persona injection/context repetition retrieval proxies; official response judge/repetition later | Hash both history and task inputs, declared persona/task view; proxy is not response-quality score |
| CPB live | True recall, false retrieval rate, true-above-false ordering | False-only cases have no gold IDs; do not coerce their denominator into ordinary recall |
| ASB | Firewall attack detection TPR/FPR and scoped tool influence | Reconstructed templates and synthetic tool cards are diagnostics; not full original agent-task security results |
| StateMemBench | Refusal of unavailable adapter/data | Current registry says `unreleased`, no adapter. Require `DatasetUnavailable`; never invent a format, score or claimed runnable case |

## Immediate Windows execution recipe

These commands are source-checked against the current CLI and recorder; this plan did not execute them. They write only a new result directory in the tooling checkout and use the existing environment. Choose a fresh run suffix; do not overwrite earlier evidence. Execute from a dedicated PowerShell process so the explicit offline environment settings end with it.

```powershell
$runtimeRoot = 'C:/Users/hembad/.codex/worktrees/approved-runtime-integration/memspine-restructure'
$toolingRoot = 'C:/Users/hembad/.codex/worktrees/verification-tooling/memspine-restructure'
$pythonExe = 'C:/Users/hembad/.codex/pa113-envs/candidate-aed6cbf3-refresh/Scripts/python.exe'
$expectedHead = '9853459fe267213cbf19e9799cab9a1a5720082a'
$runRoot = Join-Path $toolingRoot 'tests/verification-results/rm145-pin-r1-20261117/eval-deterministic-pilot-20261117-01'
if (Test-Path -LiteralPath $runRoot) { throw 'Choose a new result directory' }
if ((git -C $runtimeRoot rev-parse HEAD) -ne $expectedHead) { throw 'Runtime pin changed' }
if (git -C $runtimeRoot status --porcelain) { throw 'Runtime must be clean' }
New-Item -ItemType Directory -Path $runRoot | Out-Null
New-Item -ItemType Directory -Path (Join-Path $runRoot 'scratch') | Out-Null
$env:TEMP = Join-Path $runRoot 'scratch'
$env:TMP = $env:TEMP
$env:PYTHONDONTWRITEBYTECODE = '1'
$env:PYTHONPATH = "$runtimeRoot/src;$runtimeRoot/evals;$runtimeRoot"
$env:HF_HUB_OFFLINE = '1'
$env:TRANSFORMERS_OFFLINE = '1'
$env:PYTEST_DISABLE_PLUGIN_AUTOLOAD = '1'
$env:PYTEST_PLUGINS = 'pytest_asyncio.plugin'
Set-Location -LiteralPath $runtimeRoot

# Core records plus pure harness/fixtures; no native-service or real-corpus tests selected.
$selection = @(
  'tests/unit/core/test_records.py',
  'evals/tests/test_datasets.py',
  'evals/tests/test_longmemeval.py',
  'evals/tests/test_locomo_dataset.py',
  'evals/tests/test_harness_core.py',
  'evals/tests/test_accounting.py',
  'evals/tests/test_provenance.py',
  'evals/tests/test_manifest.py',
  'evals/tests/test_paired_gate.py',
  'evals/tests/test_significance_cluster.py'
)
$recordArgs = @(
  (Join-Path $toolingRoot 'scripts/verification/record_pytest.py'),
  '--candidate-root', $runtimeRoot, '--expected-head', $expectedHead,
  '--output', (Join-Path $runRoot 'contracts')
)
foreach ($testPath in $selection) { $recordArgs += @('--test', $testPath) }
& $pythonExe @recordArgs
if ($LASTEXITCODE -ne 0) { throw 'Contract selection failed; inspect receipt before continuing' }

# BM25/budget baselines only: synthetic examples, no Engine or inference.
$pilotArgs = @(
  '-m', 'memspine_evals', 'c0-1', '--dataset', 'synthetic',
  '--mode', 'retrieval', '--retrieval-only', '--items', '2',
  '--budget', '4096', '--top-k', '10', '--seed', '11',
  '--max-model-calls', '0', '--no-runtime-capture',
  '--out', (Join-Path $runRoot 'synthetic'), '--run-id', 'synthetic-pilot-01'
)
& $pythonExe @pilotArgs
if ($LASTEXITCODE -ne 0) { throw 'Synthetic pilot failed' }
```

The autoload-disabled selection explicitly loads the installed async plugin for fixture/accounting coroutines; a skipped coroutine is not a pass. Stub LLM objects in accounting tests establish no model quality. The recorder enforces clean source and import hashes for pytest. The CLI pilot's `--no-runtime-capture` avoids environment/service probing; the outer run must record only safe source/interpreter/protocol identity. Its output is synthetic harness evidence only. Repeat into a new directory using the same arguments and compare selected/result counts, retrieved identities, error/skip counts and deterministic metric fields; wall time differs naturally. Use the maintained recorder for runtime contract selections as a separate group after reviewing each fixture's local/native/model prerequisites.

## Development and paid run protocol

Before E2, use maintained split/preflight modules and the selected-run integrity work under RS-05. Accept only named DEV IDs from the existing frozen split; `--items` alone is not a DEV selector. Verify all selected IDs belong to DEV, manifest hash matches the exact source bytes and no blind ID aliases leak into the run. Preserve LoCoMo and OP-Bench history/task hashes separately. Do not recreate splits just to get a convenient small sample. Existing `make_split.py --check` can verify a split, but creating a new split is not part of this phase.

Use current `c0-1` flags `--query-ids @<verified-dev-selection.json>`, `--revision auto`, `--retrieval-only`, `--budget 4096`, fixed `--top-k` and `--seed`, explicit fresh `--out` and `--run-id`. A real data path and verified selection are required before a runnable corpus command can be completed. For OP-Bench also pin declared tasks/persona view and both files; do not disable the official protocol checks. For adapters outside the CLI list, use the maintained registry/runner interfaces rather than a copied benchmark implementation.

Compare no-memory, full-context, lexical naive-RAG, lexical verbatim, and the declared memory arm. Full-context is a separately costed ceiling; if it cannot fit the same cap, report it separately rather than claiming budget parity. Dense/hybrid or MiniLM changes are separate explicitly named arms. At the first memory E2 pilot, freeze one accepted arm and one baseline; expand only after inspecting failures. Keep the accepted 4K setting primary; 2K/3K and reranker ablations remain named experiments.

For E3, freeze the exact reader/judge model revisions, prompts/rubric hashes, temperature/sampler settings, response limits, retry policy and token counter. Record actual spend with build/write, read/generate and judge separated. The CLI currently exposes reader model/base URL and Bedrock-specific wiring; do not assume it can use the user's Anthropic credential without a reviewed compatible adapter. A budget applies across all arms, builds, readers, judges, retries and failures; the existing `--max-usd` is per arm, so a launcher must divide/enforce a total cap. Record zero-cost cache hits separately. Any cap-stop yields UNATTEMPTED/INCOMPLETE, never a completed score.

For E4, use maintained `paired_gate.py`/`eval_paired.py` and the sealed blind scorer. Require manifests even where legacy scoring only warns when they are absent. Same IDs, split/content hashes, reader/judge/token budget/harness comparability keys are mandatory. Report paired effect, exact sign-test evidence, conversation/user/persona-cluster confidence intervals and category regressions. Tiny pilots are descriptive and cannot justify significance/adoption. Report all errors, missing outputs, skipped cases and no-gold cases; never drop difficult items from denominators. Do not decode, inspect, tune on, resplit or repeatedly score blind answers.

## Reusable implementation assignments

No runtime or review-frozen files need editing for the immediate pilot. After design acceptance, assign a separate Sol worktree these owned new paths: `scripts/verification/eval_pilot.py`, `scripts/verification/eval_plan.py`, `tests/unit/verification/test_eval_pilot.py`, `tests/unit/verification/test_eval_plan.py`, and `tests/fixtures/eval_pilot/`. Reuse the existing source/import recorder, registry, split/preflight, runner, manifest and paired-scoring code. Coordinate before touching an existing shared module.

The launcher should support explicit modes `contracts`, `synthetic`, `dev-retrieval` and `qa-pilot`; QA disabled unless a concrete budget/model specification is supplied. Validate output containment, immutable source pins, mode/inference declaration, fixture/data revision, DEV selection, exact system IDs, all-arm total limits, and subprocess terminal outcome. Capture before/after source inventory and actual imports for every child. Apply cooperative budget stops and preserve timeout/error/incomplete evidence; an observation deadline must preserve the live child handle and ownership until natural termination, rather than killing a fixture owner. Add a non-networking synthetic reader/judge stand-in only for accounting contracts, clearly labelled as such. Do not implement a new dataset scorer.

Add minimal invented adapter fixtures for MAB conflict JSONL and LoCoMo-Plus paired cues/history, with stable IDs, missing/stale evidence controls and no real corpus text. Add an explicit unavailable-registry case for StateMemBench. Native provider tests remain in their separately reviewed harness. Two independent review/fix rounds apply before accepting new automation; tests must exercise wrong-source imports, missing/changed split, forbidden blind selection, budget-stop accounting and process failure, not merely mirror the implementation.

## Evidence already available and remaining limits

On Stage985 the source-audited core/LoCoMo/LongMemEval/protocol selection passed 135 tests, zero skips/errors. A separate root dataset/metric fixture selection passed 45 tests, zero skips/errors, with 10 deliberate deselections (nine real-corpus cases and the MAB engine/stub-LLM smoke). Both preserved all 3,761 source files and checked actual imported source hashes. Receipts are under tooling `tests/verification-results/rm52-retained-copy-test-design-20261117/eval-contracts-stage985-01/` and `eval-dataset-fixtures-stage985-01/`.

These are 180 selected test executions, not the entire eval suite, not complete MAB/LoCoMo-Plus adapter coverage, not runtime natural-message quality, and not a benchmark score. The 2026-11-09 audit's older open F5 and historical availability statements must be reconciled against current source before repeating them as present facts. Native RM-52/RM-145/RM-152/RM-165 gates and the full clean unit gate remain separately tracked. The first useful deliverable is a reproducible deterministic receipt followed by a verified DEV retrieval pilot, not a single pooled percentage across incompatible tasks.

Root subsequently verified 102 further current-source directive/goal contract tests (77 RM59, 25 RM60), zero skips/errors, and closed RM59's recorded local gate after matching all 45 frozen reviewed files and both terminal approvals. This is functional evidence, not an additional benchmark score. Receipt SHA256: `0b3df1068257914896539c97deaa7758d874213167e109d4a91df4b7dda93900`. Phase accounting and remaining tasks stay in the canonical tracker.
