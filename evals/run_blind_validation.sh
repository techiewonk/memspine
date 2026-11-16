#!/usr/bin/env bash
# V03: run ONE arm on both BLIND validation slices (MAB-CR 400 q + ConvoMem 200 q).
#
#   bash evals/run_blind_validation.sh <arm> [--topk N] [--force] [--check-only]
#   python evals/eval_blind.py <arm> --ref <reference-arm> --mab-data data/mab/Conflict_Resolution.parquet
#
# BLIND - validation only, never inspect per-question failures for design. Nothing is tuned on
# these slices; read only the aggregate output of eval_blind.py. (Do not open the run files.)
#
# BLIND_FLAGS (env, default empty = unchanged): extra run.sh flags for every run, e.g. a GC arm passes
#   BLIND_FLAGS="--memspine-build-sleep --max-model-calls 10000" (the sleep stage and a call cap above the questions*3+200 default).
#
# Order: byte-only selected preflights first (no blind questions or model calls), then the full
# slices (bv-<arm>-mab, bv-<arm>-cm). A failed preflight stops before any full run.
# Estimate at ~1 s answer + ~1 s judge + ~4 s retrieval per question: MAB-CR 400 q about 40 min,
# ConvoMem 200 q about 20 min, plus ingestion (6k/32k contexts: 455-2,310 facts; ConvoMem ~56 turns).
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$here"

arm="${1:?usage: run_blind_validation.sh <arm> [--topk N] [--force] [--check-only]}"; shift
topk=10 force="" check_only=0
while [ $# -gt 0 ]; do
  case "$1" in
    --topk) topk=${2:?}; shift 2 ;;
    --force) force="--force"; shift ;;
    --check-only) check_only=1; shift ;;
    *) echo "run_blind_validation.sh: unknown argument: $1" >&2; exit 2 ;;
  esac
done

mab_data="data/mab/Conflict_Resolution.parquet"
cm_data="data/convomem"
mab_split="analysis/blind_split_mab.json"
cm_split="analysis/blind_split_convomem.json"
for f in "$mab_split" "$cm_split"; do [ -f "$f" ] || { echo "missing frozen slice: evals/$f" >&2; exit 2; }; done

run() {  # run <run-id> <dataset> <data> <questions> <extra flags> [max-queries-per-item]
  local id=$1 ds=$2 data=$3 q=$4 flags=$5 mq=${6:+--max-queries $6}
  bash run.sh $mq --arm "$arm" --run-id "$id" --mode qa --topk "$topk" --dataset "$ds" \
    --data "$data" --questions "$q" --flags "$flags ${BLIND_FLAGS:-}" $force
}

preflight() {  # preflight <dataset> <data> <split> <revision> <max-model-calls>
  local ds=$1 data=$2 split=$3 revision=$4 cap=$5
  PYTHONPATH="$here/../src" "${PYTHON:-python}" -m memspine_evals c0-1 \
    --dataset "$ds" --path "$data" --revision "$revision" \
    --selected-split "$split" --split-role blind --selected-preflight-only \
    --mode qa --reader-model "${READER_MODEL:-qwen3.5:9b}" \
    --judge-model "${JUDGE_MODEL:-qwen3.5:9b}" \
    --base-url "${BASE_URL:-http://127.0.0.1:11434/v1}" \
    --max-model-calls "$cap" --with-memspine --only-systems memspine \
    --memspine-config "$(cat "arms/$arm.json")" --per-stratum 1000
}
preflight memoryagentbench "$mab_data" "$mab_split" sha256:24d5c3f09ce0ce15 1400
preflight convomem "$cm_data" "$cm_split" auto 800
[ "$check_only" -eq 0 ] || { echo "preflights ok; stopping (--check-only; no blind questions run)"; exit 0; }

run "bv-$arm-mab" memoryagentbench "$mab_data" 400 "--selected-split $mab_split --split-role blind --revision sha256:24d5c3f09ce0ce15"
run "bv-$arm-cm" convomem "$cm_data" 200 "--selected-split $cm_split --split-role blind --revision auto"
echo "done: python evals/eval_blind.py $arm --ref <reference> --mab-data evals/$mab_data"
