#!/usr/bin/env bash
# Serialize the release gate across every checkout on this machine.
#
# Why: pytest is single-threaded, so concurrent gate runs do not go N times
# faster — they contend for the same cores and each one stretches.  Measured on
# this VM (2 vCPU, live daemon + parallel agent sessions): the same 264-test
# slice took 106 s at load ~7 and 34-41 s at load ~5, and a full gate run took
# 1404 s while only consuming ~364 s of CPU.  Three suites ran at once because
# parallel sessions work in separate checkouts (tr-speed, toolrecall-wt/*),
# which the merge flock does not cover.  One box-wide lock does.
#
# Usage:  scripts/with-gate-lock.sh <command> [args...]
# Env:    TOOLRECALL_GATE_LOCK       lock file (default /tmp/toolrecall-gate.lock)
#         TOOLRECALL_GATE_LOCK_WAIT  seconds to wait for the lock (default 7200)
set -euo pipefail

LOCK="${TOOLRECALL_GATE_LOCK:-/tmp/toolrecall-gate.lock}"
WAIT="${TOOLRECALL_GATE_LOCK_WAIT:-7200}"

if ! command -v flock >/dev/null 2>&1; then
    echo "with-gate-lock: flock not found — running unserialized" >&2
    exec "$@"
fi

if ! flock -n "$LOCK" true 2>/dev/null; then
    echo "with-gate-lock: another gate run holds $LOCK — waiting (max ${WAIT}s)" >&2
fi

exec flock -w "$WAIT" "$LOCK" "$@"
