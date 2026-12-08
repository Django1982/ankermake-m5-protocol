#!/usr/bin/env python3
"""Before/after benchmark of the upload path: v1.11.1 helpers (tests/_gcode_oracle_v1_11_1.py)
versus the streaming code in cli/util.py.

Usage (one size per fresh process, from the repository root):
    python benchmarks/bench_upload_path.py . old 50
    python benchmarks/bench_upload_path.py . new 50
    python benchmarks/bench_upload_path.py . new 50 notrace   # timing without tracemalloc
"""

import hashlib
import sys
import tempfile
import time
import tracemalloc

sys.path[:0] = [sys.argv[1], sys.argv[1] + "/tests"]
import _gcode_oracle_v1_11_1 as old

import cli.util as new


def old_split_chunks(data, chunksize):
    data = data[:]
    res = []
    while data:
        res.append(data[:chunksize])
        data = data[chunksize:]
    return res


def make(mib):
    line = b"G1 X123.4 Y56.7 E0.0123\n"
    body = line * (mib * 1024 * 1024 // len(line))
    return (
        b"; generated\n;LAYER_COUNT:300\nM104 S210\nG28\n"
        + body
        + b"; estimated printing time (normal mode) = 4h 44m 44s\n"
    )


mode, mib = sys.argv[2], int(sys.argv[3])
data = make(mib)
size = len(data)
spool = tempfile.SpooledTemporaryFile(max_size=500 * 1024)  # noqa: SIM115  used until the script exits
spool.write(data)
spool.seek(0)
del data
trace = len(sys.argv) < 5
if trace:
    tracemalloc.start()
t0 = time.perf_counter()
if mode == "old":
    raw = spool.read()
    old.extract_layer_count(raw)
    old.extract_filament_info(raw)
    out = old.patch_gcode_time(raw)
    hashlib.md5(out).hexdigest()
    payload = bytes(out)
    old.extract_gcode_thumbnail(payload)
    t1 = time.perf_counter()
    chunks = old_split_chunks(out, 32 * 1024)
    split_s = time.perf_counter() - t1
    n = sum(len(c) for c in chunks)
else:
    out = new.read_upload(spool)
    new.extract_layer_count(out)
    new.extract_filament_info(out)
    new.patch_gcode_time(out)
    hashlib.md5(out).hexdigest()
    new.extract_gcode_thumbnail(out)
    t1 = time.perf_counter()
    n = sum(len(c) for c in new.iter_chunks(out, 32 * 1024))
    split_s = time.perf_counter() - t1
total = time.perf_counter() - t0
_, peak = tracemalloc.get_traced_memory() if trace else (0, 0)
print(
    f"{mode:3} {mib:3} MiB  peak {peak / 2**20:7.1f} MiB ({peak / size:4.2f}x)  chunking {split_s:7.3f} s  total {total:7.2f} s  sent {n}"
)
