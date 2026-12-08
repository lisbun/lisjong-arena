#!/usr/bin/env bash
# Invoke from the fixed science checkout under its venv. The watchdog and target
# are siblings in the same bounded slice; the target cannot outlive its guard.
set -euo pipefail
umask 077
test "$#" = 3
case "$1" in run|host-probe) mode=$1 ;; *) exit 2 ;; esac
lock=$(realpath "$2")
sha=$3
prep=$(dirname "$(realpath "$0")")
py=$(command -v python)
science=$(pwd -P)
test "$(git rev-parse HEAD)" = 45db57cb23f7f0418a2c3aad535680115480cdbf
test -z "$(git status --porcelain)"
test "$(sha256sum "$lock" | cut -d' ' -f1)" = "$sha"
for unit in pilot625-run.service pilot625-watch.service; do
    test "$(systemctl --user show "$unit" -p LoadState --value)" = not-found
done
common=(--user --collect --slice=pilot625.slice "--working-directory=$science"
        --setenv="PYTHONPATH=$science/scripts" --setenv=PYTHONNOUSERSITE=1
        --setenv=OMP_NUM_THREADS=1 --setenv=OPENBLAS_NUM_THREADS=1
        --setenv=MKL_NUM_THREADS=1 --setenv=LISJONG_SHANTEN_BACKEND=rust
        -p UMask=0077 -p KillMode=control-group -p TimeoutStopSec=3s)
remaining=$("$py" "$prep/pilot_625.py" remaining "$lock" "$sha")
common+=(-p "RuntimeMaxSec=${remaining}s")
systemd-run "${common[@]}" --unit=pilot625-watch --service-type=notify \
    -p WatchdogSec=20s -p NotifyAccess=main \
    -p 'ExecStopPost=/usr/bin/systemctl --user --no-block stop pilot625-run.service' \
    "$py" "$prep/pilot_625.py" watch "$lock" "$sha"
trap 'systemctl --user stop pilot625-watch.service || true' EXIT
systemd-run "${common[@]}" --unit=pilot625-run --wait --service-type=exec \
    -p BindsTo=pilot625-watch.service -p After=pilot625-watch.service \
    "$py" "$prep/pilot_625.py" "$mode" "$lock" "$sha"
