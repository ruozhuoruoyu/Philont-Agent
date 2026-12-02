#!/bin/bash
# Exp 137: philont on AppWorld with deepseek-v4.1-flash, leaderboard protocol
# (pfresh = fresh memory per task, no in-task unit-test oracle, pass@1).
# Model: neolink/deepseek-v4.1-flash via env.ds137 (the bare id 404s on the gateway since late Nov).
# Usage: NAME=base_normal PHILONT_DIR=/root/yexz/dev/philont-base-1e3c646 SPLIT=test_normal N=168 SLICES=4 [CONFIG=K=V,...] ./launch.sh
# Each slice runs as a transient systemd unit so it survives Claude Code session restarts; run_aw.py resumes from tasks.jsonl.
set -eu
HERE=$(cd "$(dirname "$0")" && pwd); AWD=$(cd "$HERE/../116-appworld" && pwd); RUN=$AWD/run_aw.py
LOGD=/root/yexz/dev/philosophers/data/philont_live/appworld/logs; mkdir -p "$LOGD"
NAME=${NAME:?}; PDIR=${PHILONT_DIR:?}; SPLIT=${SPLIT:-test_normal}; N=${N:-168}; SLICES=${SLICES:-4}; T=${T:-1200}; CONFIG=${CONFIG:-}; ENVF=${ENV_FILE:-/root/yexz/dev/philosophers/data/philont_live/env.ds137}
per=$(( (N + SLICES - 1) / SLICES ))
for i in $(seq 0 $((SLICES-1))); do
  off=$((i*per)); tag=$(printf "\\x$(printf %x $((97+i)))"); unit=aw137-${NAME}-${tag}
  systemd-run --unit "$unit" --collect --property=WorkingDirectory=$AWD \
    /bin/bash -c "exec python3 $RUN --name ${NAME}_${tag} --arm pfresh --split $SPLIT --offset $off --n $per --timeout $T --philont-dir $PDIR --env-file $ENVF ${CONFIG:+--config $CONFIG} >> $LOGD/${NAME}_${tag}.log 2>&1"
  sleep 2
done
echo "launched $SLICES slices of $NAME"
