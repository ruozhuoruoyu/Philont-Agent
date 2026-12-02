#!/bin/bash
# Exp 137 arm B2 (2026-12-02, owner: "修，修完重跑B组"): arm B exactly, on snapshot 1e3c646 + db6ba7b (the aux
# skill selector sees the end of long messages; it saw only the first 1200 chars, i.e. never the AppWorld
# instruction at char 2129). Same env file, same 4-slice learn partition, same freeze-per-quarter mapping.
set -u
AWD=/root/yexz/dev/philosophers/experiments/116-appworld
DATA=/root/yexz/dev/philosophers/data/philont_live/appworld
LOGD=$DATA/logs; mkdir -p "$LOGD"
ENVF=/root/yexz/dev/philosophers/data/philont_live/env.ds137
PDIR=/root/yexz/dev/philont-base-1e3c646-recallfix
LOG=$LOGD/chain137_b2.log
log() { echo "[$(date '+%F %T')] $*" >> "$LOG"; }
cd "$AWD" || exit 1
log "B2 start (philont snapshot $(git -C $PDIR log -1 --format=%h), env $(basename $ENVF))"
CH_PER=105
for i in 0 1 2 3; do
  tag=$(printf "\\x$(printf %x $((97+i)))")
  (
    python3 run_aw.py --name B2_learn_$tag --arm pstock --split test_normal --offset $((i*42)) --n 42 --timeout 1200 \
      --philont-dir "$PDIR" --env-file "$ENVF" >> "$LOGD/B2_learn_$tag.log" 2>&1
    mem=$DATA/B2_learn_$tag/memory/memory.sqlite
    frozen=$DATA/B2_learn_$tag/memory/frozen.sqlite
    python3 -c "import sqlite3,sys; s=sqlite3.connect(sys.argv[1]); d=sqlite3.connect(sys.argv[2]); s.backup(d); d.close(); s.close()" "$mem" "$frozen"
    log "B2_learn_$tag done ($(wc -l < $DATA/B2_learn_$tag/tasks.jsonl) tasks); frozen memory $(du -h $frozen | cut -f1)"
    python3 run_aw.py --name B2_chal_$tag --arm pfresh --split test_challenge --offset $((i*CH_PER)) --n $CH_PER --timeout 1200 \
      --philont-dir "$PDIR" --env-file "$ENVF" --memory-db-ro "$frozen" >> "$LOGD/B2_chal_$tag.log" 2>&1
    log "B2_chal_$tag done"
  ) &
done
wait
log "B2 done"
touch "$LOGD/CHAIN137_B2_DONE"
