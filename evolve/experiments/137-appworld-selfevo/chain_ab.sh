#!/bin/bash
# Exp 137 chain (2026-12-01): ReAct calibration first, then the self-evolution arms.
#   cal   ReAct, test_normal first 42 tasks in the s0 order (same ids as react_test_normal_s0_ds of 2026-10-12),
#         to check the renamed gateway model (neolink/deepseek-v4.1-flash) against the October numbers.
#   A     self-evolution OFF: pfresh (fresh memory every task) on test_challenge (417). Its test_normal half is
#         base_normal_{a..d}, launched separately.
#   B     existing self-evolution: pstock learns online over test_normal (4 slices x 42, memory shared within a
#         slice); each learned memory is then frozen and copied over before every task of one quarter of
#         test_challenge (exp 117 evolve-then-freeze protocol).
# Everything else (plan loop, router, gates) is identical across arms: same snapshot, same env file.
# Run under systemd-run so it survives Claude Code restarts; every runner resumes from its tasks.jsonl.
set -u
AWD=/root/yexz/dev/philosophers/experiments/116-appworld
DATA=/root/yexz/dev/philosophers/data/philont_live/appworld
LOGD=$DATA/logs; mkdir -p "$LOGD"
ENVF=/root/yexz/dev/philosophers/data/philont_live/env.ds137
PDIR=/root/yexz/dev/philont-base-1e3c646
AWPY=/root/appworld_env/bin/python
LOG=$LOGD/chain137.log
log() { echo "[$(date '+%F %T')] $*" >> "$LOG"; }
cd "$AWD" || exit 1

log "chain start (philont snapshot $(git -C $PDIR log -1 --format=%h), env $(basename $ENVF))"

# ---- 1. ReAct calibration (2 slices of 21) ----
for i in 0 1; do
  $AWPY run_appworld.py --name react_cal42_ds137_$i --method react --split test_normal --offset $((i*21)) --n 21 --env-file "$ENVF" \
    >> "$LOGD/react_cal42_ds137_$i.log" 2>&1 &
done
wait
log "calibration done: $(cat $DATA/react_cal42_ds137_*/tasks.jsonl 2>/dev/null | python3 -c 'import sys,json; r=[json.loads(l) for l in sys.stdin]; print(sum(1 for x in r if x.get("success")), "/", len(r))')"

# ---- 2. A on test_challenge, B learning on test_normal (parallel) ----
CH_PER=105
for i in 0 1 2 3; do
  tag=$(printf "\\x$(printf %x $((97+i)))")
  python3 run_aw.py --name A_chal_$tag --arm pfresh --split test_challenge --offset $((i*CH_PER)) --n $CH_PER --timeout 1200 \
    --philont-dir "$PDIR" --env-file "$ENVF" >> "$LOGD/A_chal_$tag.log" 2>&1 &
done
log "A_chal launched"

# ---- 3. B: learn a quarter of test_normal, then freeze that memory for a quarter of test_challenge ----
for i in 0 1 2 3; do
  tag=$(printf "\\x$(printf %x $((97+i)))")
  (
    python3 run_aw.py --name B_learn_$tag --arm pstock --split test_normal --offset $((i*42)) --n 42 --timeout 1200 \
      --philont-dir "$PDIR" --env-file "$ENVF" >> "$LOGD/B_learn_$tag.log" 2>&1
    mem=$DATA/B_learn_$tag/memory/memory.sqlite
    frozen=$DATA/B_learn_$tag/memory/frozen.sqlite
    # Checkpoint the WAL into a standalone copy so every challenge task starts from the identical learned state.
    python3 -c "import sqlite3,sys; s=sqlite3.connect(sys.argv[1]); d=sqlite3.connect(sys.argv[2]); s.backup(d); d.close(); s.close()" "$mem" "$frozen"
    log "B_learn_$tag done ($(wc -l < $DATA/B_learn_$tag/tasks.jsonl) tasks); frozen memory $(du -h $frozen | cut -f1)"
    python3 run_aw.py --name B_chal_$tag --arm pfresh --split test_challenge --offset $((i*CH_PER)) --n $CH_PER --timeout 1200 \
      --philont-dir "$PDIR" --env-file "$ENVF" --memory-db-ro "$frozen" >> "$LOGD/B_chal_$tag.log" 2>&1
    log "B_chal_$tag done"
  ) &
done
log "B launched"
wait
log "chain done"
touch "$LOGD/CHAIN137_DONE"
