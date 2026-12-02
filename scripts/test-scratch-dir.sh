#!/usr/bin/env bash
# Print the scratch directory for pytest runs.
#
# The suite creates a temporary database, sockets and file trees per test
# (~2900 tests).  On this VM /tmp is ext4 on the network-backed cloud disk and
# /dev/shm is 2 GB tmpfs, so the same 264-test slice measured 40.7 s median on
# disk vs 34.1 s on tmpfs — and the disk arm swung 36-55 s where tmpfs stayed
# 34-39 s.  Isolation, not just speed: cloud-disk latency is what turns timing
# tests flaky.
#
# Falls back to the default temp dir when /dev/shm is missing, unwritable, or
# short on room — the gate must never fail because scratch space ran out.
set -euo pipefail

MIN_KB="${TOOLRECALL_TEST_SCRATCH_MIN_KB:-1048576}"  # 1 GB: one gate run peaks ~600 MB

if [ -d /dev/shm ] && [ -w /dev/shm ]; then
    free_kb=$(df -Pk /dev/shm | awk 'NR==2 {print $4}')
    if [ "${free_kb:-0}" -ge "$MIN_KB" ]; then
        echo /dev/shm
        exit 0
    fi
fi
# Fall back to disk, but NEVER under the production root: agent sessions set
# TMPDIR=<agent home>/cache/scratch, and the bench harnesses refuse a
# TOOLRECALL_DATA_DIR under ~/.hermes ("Refusing non-hermetic
# TOOLRECALL_DATA_DIR") — 10 extra gate failures. Try /tmp before TMPDIR.
prod_root="${TOOLRECALL_PROD_ROOT:-${HOME}/.hermes}"
for cand in /tmp "${TMPDIR:-/tmp}"; do
    [ -n "$cand" ] || continue
    case "${cand%/}/" in
        "${prod_root%/}"/*) continue ;;
    esac
    if [ -d "$cand" ] && [ -w "$cand" ]; then
        echo "$cand"
        exit 0
    fi
done

echo "test-scratch-dir: no usable scratch dir (checked /dev/shm, /tmp, TMPDIR=${TMPDIR:-unset})" >&2
exit 1
