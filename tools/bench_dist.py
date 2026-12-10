#!/usr/bin/env python3
"""bench_dist — 빠른 병렬 스캔(pscan)의 작업 분배(노는 워커에게 일 넘기기)를 같은 조건에서 비교하는 벤치마크.

합성 트리 + 폴더 목록 읽기 지연 주입(NFS 왕복 모사)으로, 한쪽으로 쏠린 트리(무거운 하위 폴더 하나 · 중간 하나 ·
가벼운 것 여럿)와 고른 트리에서 걸린 시간 · 작업 단위 수 · 다시 나눈 폴더 수 · 합계를 잰다.

두 코드(예: 이전 버전과 지금)를 비교하려면 --code 에 각 저장소(또는 압축을 푼 릴리스) 경로를 준다 — 각 코드는 따로
프로세스에서 돈다(같은 이름의 모듈이 섞이지 않게).

  python3 tools/bench_dist.py --code /tmp/old --code . --procs 8 --lat-ms 10 --repeat 3

정직성: 합성 + 지연 주입은 '분배 방식'의 차이를 보이는 용도다. 실제 NAS 의 수치는 그 NAS 에서 재야 한다.
읽기 전용(만든 트리만 읽는다).
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time


def _mk(d: str, files: int) -> None:
    os.makedirs(d, exist_ok=True)
    for i in range(files):
        with open(os.path.join(d, "f%03d.dat" % i), "wb") as fh:
            fh.write(b"x" * (64 + i))


def _deep(d: str, depth: int, fan: int, files: int) -> int:
    _mk(d, files)
    n = 1
    if depth > 0:
        for i in range(fan):
            n += _deep(os.path.join(d, "s%02d" % i), depth - 1, fan, files)
    return n


def build(root: str, kind: str) -> dict:
    """kind: skew(무거운 하위 하나), two(무거운 하위 둘), flat(고른 하위 16개), bigskew(skew 의 큰 판),
    chain(깊은 공통 경로 뒤에 일이 몰림)."""
    os.makedirs(root)
    dirs = 0
    if kind == "skew":
        dirs += _deep(os.path.join(root, "big"), 4, 6, 4)        # 1,555 폴더
        dirs += _deep(os.path.join(root, "mid"), 3, 5, 4)        # 156 폴더
        for i in range(10):
            dirs += _deep(os.path.join(root, "small%02d" % i), 1, 2, 4)
    elif kind == "two":
        for nm in ("bigA", "bigB"):
            dirs += _deep(os.path.join(root, nm), 4, 5, 4)       # 781 폴더씩
        for i in range(10):
            dirs += _deep(os.path.join(root, "small%02d" % i), 1, 2, 4)
    elif kind == "bigskew":
        dirs += _deep(os.path.join(root, "big"), 5, 6, 2)        # 9,331 폴더
        dirs += _deep(os.path.join(root, "mid"), 4, 5, 2)        # 781 폴더
        for i in range(30):
            dirs += _deep(os.path.join(root, "small%02d" % i), 2, 3, 2)
    elif kind == "chain":
        d = os.path.join(root, "deep")
        for i in range(30):                                      # 공통 경로 30단 뒤에 일이 몰린 트리
            d = os.path.join(d, "c%02d" % i)
            _mk(d, 1)
        dirs += 30 + _deep(os.path.join(d, "work"), 3, 8, 2)     # 585 폴더
        for i in range(6):
            dirs += _deep(os.path.join(root, "small%02d" % i), 1, 2, 2)
    else:
        for i in range(16):
            dirs += _deep(os.path.join(root, "t%02d" % i), 2, 5, 4)   # 31 폴더씩
    return {"dirs": dirs}


CHILD = r'''
import json, os, sys, time
code, root, procs, lat = sys.argv[1], sys.argv[2], int(sys.argv[3]), float(sys.argv[4])
spill = float(sys.argv[5]) if len(sys.argv) > 5 and sys.argv[5] else None
sys.path.insert(0, code)
real = os.scandir
class _It:
    def __init__(self, p):
        time.sleep(lat)
        self._it = real(p)
    def __enter__(self):
        return self
    def __exit__(self, *a):
        self._it.close()
    def __iter__(self):
        return self
    def __next__(self):
        return next(self._it)
    def close(self):
        self._it.close()
os.scandir = lambda p=".": _It(p)      # fork 로 뜬 워커가 그대로 물려받는다
from isilon_usage import pscan
t0 = time.time()
r = pscan.parallel_scan(root, processes=procs, **({} if spill is None else {"spill_secs": spill}))
el = time.time() - t0
os.scandir = real
print(json.dumps({"secs": el, "files": r.get("total_files"), "bytes": r.get("total_bytes"), "dirs": r.get("total_dirs"),
                  "units": r.get("units"), "spilled": r.get("spilled_dirs"), "ok": r.get("complete"),
                  "dist": (r.get("dist") or {}).get("moves")}))
'''


def run(code: str, root: str, procs: int, lat: float, spill=None) -> dict:
    out = subprocess.run([sys.executable, "-c", CHILD, os.path.abspath(code), root, str(procs), str(lat),
                          "" if spill is None else str(spill)],
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=900)
    if out.returncode != 0:
        raise SystemExit("실패(%s): %s" % (code, out.stderr.decode("utf-8", "replace")[-2000:]))
    return json.loads(out.stdout.decode().strip().splitlines()[-1])


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--code", action="append", required=True, help="비교할 코드 경로(isilon_usage 패키지가 든 폴더)")
    ap.add_argument("--procs", type=int, default=8)
    ap.add_argument("--lat-ms", type=float, default=10.0, help="폴더 목록 읽기마다 넣는 지연(ms)")
    ap.add_argument("--repeat", type=int, default=3)
    ap.add_argument("--kinds", default="skew,two,flat")
    ap.add_argument("--spill", type=float, default=None, help="다시 나누기까지 기다리는 초(spill_secs, 기본은 코드 기본값)")
    a = ap.parse_args()
    base = tempfile.mkdtemp(prefix="bench_dist_")
    try:
        for kind in a.kinds.split(","):
            root = os.path.join(base, kind)
            info = build(root, kind)
            print("== %s (폴더 %d, 프로세스 %d, 폴더당 지연 %.1fms)" % (kind, info["dirs"], a.procs, a.lat_ms))
            for code in a.code:
                rows = [run(code, root, a.procs, a.lat_ms / 1000.0, a.spill) for _ in range(a.repeat)]
                secs = sorted(r["secs"] for r in rows)
                tot = {(r["files"], r["bytes"], r["dirs"]) for r in rows}
                print("  %-40s 시간 %s초(중앙 %.2f) · 단위 %s · 다시 나눈 폴더 %s · 옮김 %s · 합계 %s%s" % (
                    code[-40:], "/".join("%.2f" % s for s in secs), secs[len(secs) // 2],
                    "/".join(str(r["units"]) for r in rows), "/".join(str(r["spilled"]) for r in rows),
                    "/".join(str(r["dist"]) for r in rows),
                    "같음" if len(tot) == 1 else "다름 %s" % tot, "" if all(r["ok"] for r in rows) else " (미완료!)"))
                sys.stdout.flush()
    finally:
        shutil.rmtree(base, ignore_errors=True)


if __name__ == "__main__":
    main()
