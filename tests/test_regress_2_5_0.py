#!/usr/bin/env python3
"""2.5.0 회귀 — 파일 찾기의 기간 조건(사용자 요청: "기간별로 수정된/생성된 (시작-끝)의 날짜와 시간 별로 찾는 기능",
"날짜로 찾거나, 파일로 찾거나 복합 조건으로 찾는 기능").

A 조건 정리 — 이름만 · 기간만(찾는 이름 '*') · 둘 다, 잘못된 값 거절, 한 줄 설명
B 시각 비교 — 시작·끝 포함(끝은 그 초까지), 한쪽만, 기준 4가지(수정·생성·수정 또는 생성·변경), 생성 시각을 모를 때
C 끝에서 끝(pscan, 직렬·스레드) — 합계는 그대로, 찾은 목록은 직접 걸어서 센 것과 같음, 목록의 둘째 시각
D 중지 → 재개 — 처음 조건(기간 포함)으로 이어 간다, 겹침·빠짐 없음
E 생성 시각 읽기(ftimes) — 읽을 수 있는 곳·없는 곳·없는 경로, 예외 없음
F 서버 — 시작 검사(시작>끝·알려 주지 않는 경로), /api/find/times, 요약·목록·CSV 의 기간과 둘째 시각,
   기간만으로 찾은 목록은 스캔 경로 전체를 한 번에 지우기·지우기 스크립트 내려받기 거절(폴더 하나·고른 줄은 됨)
G 포탈 입력 검사 — 기간 조건의 이상한 값
H 화면·문서·버전
직접 실행: python3 tests/test_regress_2_5_0.py
"""
import json
import math
import os
import shutil
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "isilon_usage")
REPO = os.path.dirname(HERE)
sys.path.insert(0, REPO)

from isilon_usage import pscan, server as SV, db as DB, portal as P  # noqa: E402
from isilon_usage import findfiles as FF, findexport as FX, ftimes as FT, manager as MG  # noqa: E402
from isilon_usage import SCHEMA_VERSION, __version__  # noqa: E402

DAY = 86400
NOW = int(time.time())


def _read(name, base=HERE):
    with open(os.path.join(base, name), encoding="utf-8") as fh:
        return fh.read()


def _spec(raw):
    sp, err = FF.normalize_spec(raw)
    assert err is None and sp is not None, err
    return sp


def _tree(root):
    """수정 시각이 여러 날에 걸친 작은 트리 — {상대 경로: 수정 시각}. 생성·변경 시각은 모두 '지금'."""
    files = {}
    i = 0
    for top in ("a", "b", "c", "d", "e"):
        for sub in ("x", "y/z"):
            for k in range(6):
                rel = "%s/%s/f%d.%s" % (top, sub, k, "log" if k % 2 else "dat")
                files[rel] = NOW - (i % 50) * DAY - 3600
                i += 1
    files["root.log"] = NOW - 40 * DAY
    files["!Readme.txt"] = NOW - 400 * DAY
    for rel, mt in files.items():
        p = os.path.join(root, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as fh:
            fh.write("x" * 5)
        os.utime(p, (mt, mt))
    return files


def _got(fdir, root, extra=False):
    rows = list(FF.iter_found(fdir, root, extra=extra))
    paths = [os.path.relpath(os.path.join(r[2], r[3]), root) for r in rows]
    assert len(paths) == len(set(paths)), "겹친 줄 %d개" % (len(paths) - len(set(paths)))
    return {p: (r[9] if extra else r[5]) for p, r in zip(paths, rows)}


def _tot(r):
    return (r["total_bytes"], r["total_files"], r["total_dirs"], r["error_count"])


# ---------------------------------------------------------------- A
def check_a_spec() -> None:
    sp = _spec({"patterns": ["*.log"]})
    assert "period" not in sp and not FF.period_only(sp) and not FF.needs_btime(sp)             # A1 이름만 — 예전과 같은 모양
    sp = _spec({"period": {"basis": "m", "start": 100, "end": 200}})
    assert sp["patterns"] == ["*"] and sp["period"] == {"basis": "m", "start": 100, "end": 200}  # A2 기간만 → '모든 이름'
    assert FF.period_only(sp) and FF.compile_matcher(sp)("아무 이름.bin") == 0
    sp = _spec({"patterns": ["*.log", "b?"], "mode": "exact", "period": {"start": 100}})
    assert sp["patterns"] == ["*.log", "b?"] and sp["period"] == {"basis": "m", "start": 100, "end": None}   # A3 둘 다 · 기준 기본값
    assert not FF.period_only(sp)
    for basis in ("b", "mb"):
        assert FF.needs_btime(_spec({"period": {"basis": basis, "end": 5}}))
    assert not FF.needs_btime(_spec({"period": {"basis": "c", "end": 5}}))
    # A4 기간이 비었으면 없는 것 — 이름도 없으면 찾지 않는다
    for empty in (None, {}, {"basis": "b"}, {"start": None, "end": None}, {"start": "", "end": ""}):
        sp, err = FF.normalize_spec({"patterns": ["x"], "period": empty})
        assert err is None and "period" not in sp, (empty, sp, err)
        sp, err = FF.normalize_spec({"patterns": [], "period": empty})
        assert sp is None, (empty, sp)
    # A5 잘못된 값은 이유와 함께 거절(조용히 고치지 않는다)
    bad = [{"start": 200, "end": 100}, {"start": -1}, {"start": float("nan")}, {"end": float("inf")}, {"start": True},
           {"start": "2026-01-01"}, {"start": 10 ** 12}, {"basis": "x", "start": 1}, "어제", [1, 2]]
    for b in bad:
        sp, err = FF.normalize_spec({"patterns": ["x"], "period": b})
        assert sp is None and err, (b, sp, err)
    sp, err = FF.normalize_spec({"patterns": ["*"]})
    assert sp is None and "기간" in err, err                                                    # A6 '*' 만은 기간과 함께일 때만
    assert FF.normalize_period({"start": 5.9, "end": 6.2})[0] == {"basis": "m", "start": 5, "end": 6}
    # A7 사람이 읽는 글
    assert FF.pattern_label("*") == "모든 이름" and FF.pattern_label("a*") == "a*"
    t0 = int(time.mktime((2026, 12, 1, 0, 0, 0, 0, 0, -1)))
    t1 = int(time.mktime((2026, 12, 3, 6, 0, 59, 0, 0, -1)))
    assert FF.period_text({"basis": "m", "start": t0, "end": t1}) == "2026-12-01 00:00:00 ~ 2026-12-03 06:00:59 사이에 수정된"
    assert FF.period_text({"basis": "b", "start": t0, "end": None}) == "2026-12-01 00:00:00 이후에 생성된"
    assert FF.period_text({"basis": "c", "start": None, "end": t1}).endswith("이전에 변경된")
    assert FF.spec_text(_spec({"period": {"start": t0}})).startswith("모든 이름 · 2026-12-01")
    assert FF.spec_text(_spec({"patterns": ["a", "b"]})) == "이름 2개"
    assert FF.extra_name(_spec({"period": {"basis": "mb", "start": 1}})) == "생성된 시각"
    assert FF.extra_name(_spec({"period": {"basis": "c", "start": 1}})) == "변경된 시각"
    assert FF.extra_name(_spec({"period": {"basis": "m", "start": 1}})) is None
    assert FF.bulk_root_why(_spec({"period": {"start": 1}})) and FF.bulk_root_why(_spec({"patterns": ["a"], "period": {"start": 1}})) is None
    print("[A1~A7] OK  조건 정리 — 이름만·기간만·둘 다, 빈 기간, 잘못된 값 거절, 한 줄 설명")


# ---------------------------------------------------------------- B
class _St:
    def __init__(self, m, c):
        self.st_mtime, self.st_ctime = m, c
        self.st_mtime_ns, self.st_ctime_ns = int(round(m * 1e9)), int(round(c * 1e9))   # 2.6.0: 정수 나노초로 견준다


def check_b_filter() -> None:
    assert FF.time_filter(None) is None
    f = FF.time_filter({"basis": "m", "start": 100, "end": 200})
    assert f("p", _St(100.0, 0)) == -1 and f("p", _St(200.9, 0)) == -1                          # B1 시작·끝 포함(끝은 그 초까지)
    assert f("p", _St(99.99, 0)) is None and f("p", _St(201.0, 0)) is None
    f = FF.time_filter({"basis": "m", "start": 100, "end": None})
    assert f("p", _St(1e10, 0)) == -1 and f("p", _St(50, 0)) is None                            # B2 한쪽만
    f = FF.time_filter({"basis": "m", "start": None, "end": 200})
    assert f("p", _St(0, 0)) == -1 and f("p", _St(201, 0)) is None
    f = FF.time_filter({"basis": "c", "start": 100, "end": 200})
    assert f("p", _St(0, 150.7)) == 150 and f("p", _St(150, 99)) is None                        # B3 변경 시각 — 함께 적는다
    old = FF._ftimes.btime_ns
    try:
        FF._ftimes.btime_ns = lambda p: {"in": 150500000000, "out": 500000000000}.get(p)
        f = FF.time_filter({"basis": "b", "start": 100, "end": 200})
        assert f("in", _St(0, 0)) == 150 and f("out", _St(150, 150)) is None                    # B4 생성 시각만 본다
        assert f("unknown", _St(150, 150)) is None                                              # B5 모르면 맞지 않는 것으로
        f = FF.time_filter({"basis": "mb", "start": 100, "end": 200})
        assert f("in", _St(0, 0)) == 150 and f("out", _St(150, 0)) == 500                       # B6 수정 또는 생성 — 하나라도
        assert f("out", _St(0, 0)) is None
        assert f("unknown", _St(150, 0)) == 0 and f("unknown", _St(0, 0)) is None               # B7 생성 시각을 모르면 수정 시각만(0 = 모름)
    finally:
        FF._ftimes.btime_ns = old
    # B8 목록 줄: 둘째 시각이 없으면 예전과 같은 6칸, 있으면 7칸(읽을 때 None · 0 · 값 구분)
    assert FF.extra_time(["n", 1, 2, 3, 0, "f"]) is None and FF.extra_time(["n", 1, 2, 3, 0, "f", 0]) == 0
    assert FF.extra_time(["n", 1, 2, 3, 0, "f", 77]) == 77 and FF.extra_time(["n", 1, 2, 3, 0, "f", "x"]) is None
    assert FF.extra_time(["n", 1, 2, 3, 0, "f", True]) is None and FF.extra_time(["n", 1, 2, 3, 0, "f", -5]) is None
    print("[B1~B8] OK  시각 비교 — 경계 포함, 한쪽만, 기준 4가지, 생성 시각을 모를 때")


# ---------------------------------------------------------------- C
def check_c_end_to_end() -> None:
    d = tempfile.mkdtemp(prefix="iu250c_")
    try:
        root = d + "/tree"
        files = _tree(root)
        plain = pscan.parallel_scan(root, processes=3, size_mode="apparent")
        lo, hi = NOW - 30 * DAY, NOW - 10 * DAY

        def run(raw, tag, tpp):
            sp = _spec(raw)
            fdir = "%s/f_%s_%d" % (d, tag, tpp)
            r = pscan.parallel_scan(root, processes=3, size_mode="apparent", threads_per_proc=tpp,
                                    find={"spec": sp, "dir": fdir})
            assert _tot(r) == _tot(plain), (tag, tpp, _tot(r), _tot(plain))                     # C1 합계는 그대로
            got = _got(fdir, root)
            assert r["find"]["total"] == len(got), (tag, r["find"]["total"], len(got))
            return sp, r, got, fdir

        def want(pred):
            return sorted(p for p, mt in files.items() if pred(os.path.basename(p), mt))
        for tpp in (1, 3):
            sp, r, got, fdir = run({"patterns": ["*.log"]}, "n", tpp)
            assert sorted(got) == want(lambda n, mt: n.endswith(".log"))                        # C2 이름만 — 예전과 같다
            assert all(v is None for v in _got(fdir, root, extra=True).values())
            sp, r, got, fdir = run({"period": {"basis": "m", "start": lo, "end": hi}}, "p", tpp)
            assert sorted(got) == want(lambda n, mt: lo <= mt < hi + 1) and got                 # C3 기간만
            assert r["find"]["period"] == sp["period"] and FF.read_summary(fdir)["period"] == sp["period"]
            assert FF.read_spec(fdir)["period"] == sp["period"]
            assert all(v is None for v in _got(fdir, root, extra=True).values())                # 수정 시각 기준은 둘째 시각 없음
            sp, r, got, fdir = run({"patterns": ["*.log"], "period": {"start": lo, "end": hi}}, "np", tpp)
            assert sorted(got) == want(lambda n, mt: n.endswith(".log") and lo <= mt < hi + 1) and got   # C4 둘 다(AND)
            sp, r, got, fdir = run({"period": {"start": lo}}, "s", tpp)
            assert sorted(got) == want(lambda n, mt: mt >= lo)                                  # C5 시작만
            sp, r, got, fdir = run({"period": {"end": hi}}, "e", tpp)
            assert sorted(got) == want(lambda n, mt: mt < hi + 1)                               # C6 끝만
            sp, r, got, fdir = run({"period": {"basis": "c", "start": NOW - 300, "end": NOW + 300}}, "c", tpp)
            ext = _got(fdir, root, extra=True)
            assert sorted(got) == sorted(files) and all(abs(v - NOW) <= 300 for v in ext.values())   # C7 변경 시각(방금 만든 파일)
            sp, r, got, fdir = run({"period": {"basis": "c", "end": NOW - DAY}}, "c0", tpp)
            assert got == {}
            if FT.probe(root)["btime"]:                                                         # C8 생성 시각(읽을 수 있는 곳에서만)
                sp, r, got, fdir = run({"period": {"basis": "b", "start": NOW - 300, "end": NOW + 300}}, "b", tpp)
                ext = _got(fdir, root, extra=True)
                assert sorted(got) == sorted(files) and all(abs(v - NOW) <= 300 for v in ext.values())
                sp, r, got, fdir = run({"period": {"basis": "b", "start": lo, "end": hi}}, "b0", tpp)
                assert got == {}                                                                # 수정 시각이 기간 안이어도 생성은 지금
                sp, r, got, fdir = run({"patterns": ["*.dat"], "period": {"basis": "mb", "start": lo, "end": hi}}, "mb", tpp)
                assert sorted(got) == want(lambda n, mt: n.endswith(".dat") and lo <= mt < hi + 1)
                assert all(abs(v - NOW) <= 300 for v in _got(fdir, root, extra=True).values())
                rows = FF.list_found(fdir, root, limit=5)
                assert rows and all("xtime" in x for x in rows)                                 # C9 목록 한 쪽에도 둘째 시각
        rows = FF.list_found("%s/f_n_1" % d, root, limit=5)
        assert rows and all("xtime" not in x for x in rows)
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("[C1~C9] OK  끝에서 끝(직렬·스레드) — 합계 그대로, 이름만·기간만·둘 다·한쪽만·기준별, 둘째 시각")


# ---------------------------------------------------------------- D
def check_d_resume() -> None:
    d = tempfile.mkdtemp(prefix="iu250d_")
    try:
        root = d + "/tree"
        files = _tree(root)
        for a in range(40):                         # 멈출 틈이 있게 폴더를 늘린다
            for b in range(4):
                p = "%s/big/c%02d/s%d/f.log" % (root, a, b)
                os.makedirs(os.path.dirname(p), exist_ok=True)
                with open(p, "w") as fh:
                    fh.write("y")
                mt = NOW - ((a + b) % 50) * DAY - 3600
                os.utime(p, (mt, mt))
                files[os.path.relpath(p, root)] = mt
        lo, hi = NOW - 30 * DAY, NOW - 10 * DAY
        sp = _spec({"patterns": ["*.log"], "period": {"start": lo, "end": hi}})
        exp = sorted(p for p, mt in files.items() if p.endswith(".log") and lo <= mt < hi + 1)
        plain = pscan.parallel_scan(root, processes=3, size_mode="apparent")
        dbp = d + "/ck.db"
        real = os.scandir

        class _It:
            def __init__(self, p):
                time.sleep(0.004)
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
        stopped_once = False
        for i, stop_at in enumerate((0.15, 0.3, 0.5)):
            for x in (dbp, dbp + "-wal", dbp + "-shm"):
                if os.path.exists(x):
                    os.remove(x)
            DB.init_db(dbp)
            c = DB.connect(dbp)
            rid = DB.create_run(c, root, backend="pscan", size_mode="apparent", scanner_pid=os.getpid())
            c.close()
            fdir = "%s/found%d" % (d, i)
            os.scandir = lambda p=".": _It(p)
            try:
                ev = threading.Event()
                threading.Timer(stop_at, ev.set).start()
                r1 = pscan.parallel_scan(root, processes=3, size_mode="apparent", stop_event=ev,
                                         checkpoint={"db": dbp, "run_id": rid}, find={"spec": sp, "dir": fdir})
            finally:
                os.scandir = real
            stopped_once = stopped_once or bool(r1.get("stopped"))
            # 재개 때 다른 조건(기간 없음)을 줘도 처음 조건으로 이어 간다 — 저장 폴더의 조건이 기준
            other = _spec({"patterns": ["*.log"]})
            r2 = pscan.parallel_scan(root, processes=3, size_mode="apparent",
                                     checkpoint={"db": dbp, "run_id": rid}, find={"spec": other, "dir": fdir})
            assert r2["complete"] and _tot(r2) == _tot(plain), (i, _tot(r2), _tot(plain))        # D1
            assert sorted(_got(fdir, root)) == exp and r2["find"]["total"] == len(exp), (i, r2["find"]["total"], len(exp))   # D2
            assert FF.read_spec(fdir)["period"] == sp["period"] and r2["find"]["period"] == sp["period"]    # D3 기간이 남아 있다
        assert stopped_once, "한 번도 중간에 멈추지 못했다"
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("[D1~D3] OK  중지 → 재개 — 처음 조건(기간 포함)으로, 겹침·빠짐 없음(3회)")


# ---------------------------------------------------------------- E
def check_e_ftimes() -> None:
    d = tempfile.mkdtemp(prefix="iu250e_")
    try:
        assert FT.btime(d + "/없는 파일") is None                                               # E1 없는 경로 — 예외 없이 None
        assert FT.btime("\udcff\udcfe") is None and FT.btime(None) is None and FT.btime(123) is None
        pr = FT.probe(d + "/없는 폴더")
        assert pr["btime"] is False and pr["why"], pr                                           # E2 사유를 준다
        pr = FT.probe(d)
        assert isinstance(pr["btime"], bool) and (pr["why"] is None) == pr["btime"], pr
        if pr["btime"]:
            p = d + "/f"
            with open(p, "w") as fh:
                fh.write("x")
            os.utime(p, (NOW - 100 * DAY, NOW - 100 * DAY))
            bt = FT.btime(p)
            assert bt is not None and abs(bt - time.time()) < 120, bt                           # E3 수정 시각을 바꿔도 생성 시각은 그대로
            os.symlink(d + "/없는 대상", d + "/lnk")
            assert FT.btime(d + "/lnk") is not None                                             # E4 링크는 따라가지 않는다
            assert FF.btime_why(_spec({"period": {"basis": "b", "start": 1}}), d) is None
        if os.path.isdir("/proc"):
            pp = FT.probe("/proc")
            if not pp["btime"]:
                why = FF.btime_why(_spec({"period": {"basis": "mb", "start": 1}}), "/proc")
                assert why and "수정된 시각" in why, why                                          # E5 알려 주지 않는 곳 — 바꿀 기준을 알린다
        assert FF.btime_why(_spec({"period": {"basis": "m", "start": 1}}), "/proc") is None      # 필요 없는 조건이면 묻지 않는다
        # E6 여러 스레드가 함께 불러도 값이 섞이지 않는다(스레드마다 버퍼)
        if pr["btime"]:
            out = []

            def w():
                out.append(all(FT.btime(d + "/f") == bt for _ in range(300)))
            ts = [threading.Thread(target=w) for _ in range(6)]
            [t.start() for t in ts]
            [t.join() for t in ts]
            assert out == [True] * 6, out
        # E7 ctypes 가 없는 파이썬에서도 모듈이 읽히고(서버가 뜨고) '지원하지 않음'으로 답한다 — 이름·수정 시각 찾기는 그대로
        code = ("import sys; sys.path.insert(0, %r); sys.modules['ctypes'] = None\n"
                "from isilon_usage import ftimes, findfiles\n"
                "assert ftimes.ctypes is None and ftimes.btime('/') is None and ftimes.probe('/')['btime'] is False\n"
                "sp, err = findfiles.normalize_spec({'period': {'basis': 'b', 'start': 1}})\n"
                "assert findfiles.btime_why(sp, '/')\n"
                "sp, err = findfiles.normalize_spec({'patterns': ['a'], 'period': {'basis': 'm', 'start': 1}})\n"
                "assert findfiles.btime_why(sp, '/') is None\n"
                "print('noctypes-ok')\n") % REPO
        import subprocess
        r = subprocess.run([sys.executable, "-c", code], stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
        assert r.returncode == 0 and b"noctypes-ok" in r.stdout, r.stderr.decode()[-400:]
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("[E1~E7] OK  생성 시각 읽기 — 없는 경로·알려 주지 않는 곳·링크·스레드·ctypes 없는 파이썬")


# ---------------------------------------------------------------- F
def check_f_server() -> None:
    d = tempfile.mkdtemp(prefix="iu250f_")
    httpd = None
    try:
        root = d + "/mnt/nas01/projects"
        files = _tree(root)
        httpd = SV.serve(os.path.join(d, "data"), host="127.0.0.1", port=0, enable_scan=True)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        base = "http://127.0.0.1:%d" % httpd.server_address[1]
        ctl = httpd.RequestHandlerClass.controller
        hdr = {"Content-Type": "application/json", "X-Requested-With": "isilon-usage"}

        def post(path, body, tok=None):
            h = dict(hdr)
            if tok:
                h["X-Op-Token"] = tok
            req = urllib.request.Request(base + path, data=json.dumps(body).encode(), headers=h)
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    return r.status, json.loads(r.read().decode())
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read().decode() or "{}")

        def get(path, raw=False):
            try:
                with urllib.request.urlopen(base + path, timeout=30) as r:
                    b = r.read()
                    return (r.status, b) if raw else json.loads(b.decode())
            except urllib.error.HTTPError as e:
                b = e.read()
                return (e.code, b) if raw else json.loads(b.decode() or "{}")

        def scan(find):
            st, j = post("/api/scan/start", {"path": root, "engine": "pscan", "find": find})
            assert st == 200 and j["ok"], (st, j)
            sid = j["scan_id"]
            end = time.time() + 60
            while time.time() < end:
                sc = get("/api/scans")
                if [s for s in sc["scans"] if s["id"] == sid and s["status"] == "done"] and sid not in sc["running"]:
                    return sid, j
                time.sleep(0.05)
            raise AssertionError("스캔이 끝나지 않음")
        q = urllib.parse.quote
        # F1 생성 시각을 알려 주는 경로인가
        j = get("/api/find/times?path=" + q(root))
        assert j["ok"] and isinstance(j["btime"], bool) and j["path"] == root, j
        can_b = j["btime"]
        assert get("/api/find/times?path=" + q(d + "/없음"))["ok"] is False
        assert get("/api/find/times")["ok"] is False and get("/api/find/times?path=relative")["ok"] is False
        # F2 시작 검사 — 잘못된 기간은 이유와 함께 거절(스캔을 만들지 않는다)
        n0 = len(get("/api/scans")["scans"])
        st, j = post("/api/scan/start", {"path": root, "engine": "pscan", "find": {"period": {"start": 9, "end": 1}}})
        assert st == 400 and "늦" in j["reason"], (st, j)
        st, j = post("/api/scan/start", {"path": root, "engine": "pscan", "find": {"patterns": ["*"]}})
        assert st == 400 and "기간" in j["reason"], (st, j)
        st, j = post("/api/scan/start", {"path": root, "engine": "pscan", "find": {"period": {"basis": "z", "start": 1}}})
        assert st == 400, (st, j)
        assert len(get("/api/scans")["scans"]) == n0
        if os.path.isdir("/proc") and not FT.probe("/proc")["btime"]:
            # 생성 시각을 알려 주지 않는 경로 — 화면에서 직접 고른 찾기는 시작하지 않고 알린다
            for fn in (lambda: ctl.start_scan("/proc", engine="pscan", confirm_outside=True,
                                              find={"period": {"basis": "b", "start": 1}}),):
                r = fn()
                assert r["ok"] is False and "생성된 시각" in r["reason"], r
            r = ctl.autotune_start(path="/proc", confirm_outside=True, find={"period": {"basis": "mb", "start": 1}})
            assert r["ok"] is False and "생성된 시각" in r["error"], r
        # F3 이름 + 기간
        lo, hi = NOW - 30 * DAY, NOW - 10 * DAY
        sid, j = scan({"patterns": ["*.log"], "period": {"basis": "m", "start": lo, "end": hi}})
        assert j["find"]["spec"]["period"] == {"basis": "m", "start": lo, "end": hi}, j["find"]
        exp = sorted(p for p, mt in files.items() if p.endswith(".log") and lo <= mt < hi + 1)
        s = get("/api/find/summary?scan=%d" % sid)
        fi = s["find"]
        assert fi["total"] == len(exp) and fi["period"] == {"basis": "m", "start": lo, "end": hi}, fi
        assert fi["period_only"] is False and s["root_why"] is None and fi["complete"], s
        ls = get("/api/find/list?scan=%d&limit=500" % sid)
        assert sorted(os.path.relpath(x["dir"] + "/" + x["name"], root) for x in ls["rows"]) == exp
        assert all("xtime" not in x for x in ls["rows"])
        sc = [x for x in get("/api/find/scans")["scans"] if x["scan_id"] == sid][0]
        assert sc["period"] == fi["period"] and sc["period_only"] is False, sc
        ov = [x for x in get("/api/scans")["overall"]["roots"] if x.get("scan_id") == sid][0]
        assert ov["find"]["period"] == fi["period"], ov["find"]                                  # 포탈로 가는 값에도
        # F4 기간만(변경 시각) — 둘째 시각 칸, '모든 이름'
        sid2, j = scan({"period": {"basis": "c", "start": NOW - 300, "end": NOW + 300}})
        s2 = get("/api/find/summary?scan=%d" % sid2)
        assert s2["find"]["patterns"] == ["*"] and s2["find"]["period_only"] is True and s2["find"]["total"] == len(files), s2["find"]
        assert s2["root_why"] == FF.BULK_ROOT_WHY
        ls = get("/api/find/list?scan=%d&limit=500" % sid2)
        assert len(ls["rows"]) == len(files) and all(abs(x["xtime"] - NOW) <= 300 for x in ls["rows"]), ls["rows"][:2]
        st, body = get("/api/find/export?scan=%d&fmt=csv" % sid2, raw=True)
        lines = body.decode("utf-8").split("\r\n")
        assert st == 200 and lines[0] == "﻿경로,크기(바이트),수정한 날,소유자(uid),찾는 이름,종류,지우기 결과,변경된 시각", lines[0]
        cells = lines[1].split(",")
        assert len(cells) == 8 and cells[4] == "모든 이름" and cells[7].startswith(time.strftime("%Y-")), cells   # F5 CSV 의 둘째 시각
        st, body = get("/api/find/export?scan=%d&fmt=csv" % sid, raw=True)
        assert body.decode("utf-8").split("\r\n")[0] == "﻿경로,크기(바이트),수정한 날,소유자(uid),찾는 이름,종류,지우기 결과"   # 예전 모양 그대로
        # F6 기간만으로 찾은 목록 — 스캔 경로 전체는 지우기 스크립트로 받지 못한다(폴더 하나·경로 목록·CSV 는 된다)
        st, body = get("/api/find/export?scan=%d&fmt=sh" % sid2, raw=True)
        assert st == 403 and json.loads(body.decode())["reason"] == FF.BULK_ROOT_WHY, (st, body[:200])
        st, body = get("/api/find/export?scan=%d&fmt=sh&path=%s" % (sid2, q(root + "/a")), raw=True)
        assert st == 200 and body.startswith(b"#!/bin/sh") and "모든 이름" not in body.decode() and b"rm -f -- " in body
        assert "변경된" in body.decode("utf-8").split("\n")[1], body.decode("utf-8").split("\n")[1]   # 머리말에 기간
        st, body = get("/api/find/export?scan=%d&fmt=paths0" % sid2, raw=True)
        assert st == 200 and body.count(b"\0") == len(files)
        st, body = get("/api/find/export?scan=%d&fmt=sh" % sid, raw=True)
        assert st == 200 and body.startswith(b"#!/bin/sh")                                      # 이름이 있는 조건은 예전대로
        # F7 지우기 — 기간만으로 찾은 목록은 스캔 경로 전체를 한 번에 세지도 않는다
        ctl.setup_op_password("test1234")
        tok = ctl.unlock("test1234")["token"]
        st, j = post("/api/settings", {"find_delete": True}, tok)
        assert st == 200, (st, j)
        for body_ in ({"scan_id": sid2}, {"scan_id": sid2, "path": root}, {"scan_id": sid2, "path": root + "/"},
                      {"scan_id": sid2, "pi": 0}, {"scan_id": sid2, "limit": 10}):
            st, j = post("/api/find/delete/prepare", body_, tok)
            assert st == 403 and j["reason"] == FF.BULK_ROOT_WHY, (body_, st, j)
        assert sorted(os.listdir(root + "/a/x")) == ["f%d.%s" % (k, "log" if k % 2 else "dat") for k in range(6)]
        st, j = post("/api/find/delete/prepare", {"scan_id": sid2, "path": root + "/a/x"}, tok)
        assert st == 200 and j["ok"], (st, j)                                                   # 폴더 하나는 된다
        jid = j["job"]["id"] if isinstance(j.get("job"), dict) else j.get("job")
        end = time.time() + 30
        cnt = None
        while time.time() < end:
            stt = get("/api/find/delete/status?scan=%d" % sid2)
            jb = stt.get("job") or {}
            if jb.get("state") == "ready":
                cnt = jb.get("count")
                jid = jb.get("id") or jid
                break
            time.sleep(0.05)
        assert cnt == 6, (cnt, stt)
        st, j = post("/api/find/delete/cancel", {"scan_id": sid2, "job": jid}, tok)
        assert st == 200, (st, j)
        row = ls["rows"][0]
        st, j = post("/api/find/delete/prepare", {"scan_id": sid2, "items": [[row["part"], row["line"]]]}, tok)
        assert st == 200 and j["ok"], (st, j)                                                   # 고른 줄도 된다
        end = time.time() + 30
        while time.time() < end:
            jb = get("/api/find/delete/status?scan=%d" % sid2).get("job") or {}
            if jb.get("state") == "ready":
                st, j = post("/api/find/delete/cancel", {"scan_id": sid2, "job": jb["id"]}, tok)
                assert st == 200, (st, j)
                break
            time.sleep(0.05)
        st, j = post("/api/find/delete/prepare", {"scan_id": sid, "limit": 3}, tok)
        assert st == 200 and j["ok"], (st, j)                                                   # 이름이 있는 조건은 전체도 예전대로
        assert len(os.listdir(root + "/a/x")) == 6                                              # 아무것도 지워지지 않았다
        # F8 생성 시각(읽을 수 있는 곳에서만)
        if can_b:
            sid3, j = scan({"patterns": ["*.dat"], "period": {"basis": "b", "start": NOW - 300}})
            s3 = get("/api/find/summary?scan=%d" % sid3)
            assert s3["find"]["total"] == len([p for p in files if p.endswith(".dat")]), s3["find"]
            ls3 = get("/api/find/list?scan=%d&limit=5" % sid3)
            assert all(abs(x["xtime"] - NOW) <= 300 for x in ls3["rows"]) and ls3["rows"]
        # F9 스캔 기록(관리 DB)의 요약 — find_info 한 곳에서
        fi2 = MG.find_info({"opt_find": json.dumps({"spec": {"patterns": ["*"], "period": {"basis": "b", "start": 5, "end": None}},
                                                    "dir": "/x"}), "find_stats": None})
        assert fi2["period"] == {"basis": "b", "start": 5, "end": None} and fi2["period_only"] is True, fi2
        fi3 = MG.find_info({"opt_find": json.dumps({"spec": {"patterns": ["a"], "period": {"basis": "q", "start": 5}}, "dir": "/x"}),
                            "find_stats": None})
        assert fi3["period"] is None and fi3["period_only"] is False, fi3                       # 못 읽는 기간은 없는 것으로
    finally:
        if httpd is not None:
            httpd.shutdown()
        shutil.rmtree(d, ignore_errors=True)
    print("[F1~F9] OK  서버 — 시작 검사·/api/find/times·요약·목록·CSV·지우기/스크립트 전체 범위 거절")


# ---------------------------------------------------------------- G
def check_g_portal() -> None:
    S = P._sanitize_period
    assert S({"basis": "m", "start": 5, "end": 9.7}) == {"basis": "m", "start": 5, "end": 9}
    assert S({"basis": "b", "start": None, "end": 9}) == {"basis": "b", "start": None, "end": 9}
    for bad in (None, "x", [], {}, {"basis": "m"}, {"basis": "zz", "start": 1}, {"basis": "m", "start": "1"},
                {"basis": "m", "start": True}, {"basis": "m", "start": -1}, {"basis": "m", "start": float("nan")},
                {"basis": "m", "end": float("inf")}, {"basis": "m", "start": 10 ** 13}):
        assert S(bad) is None, bad
    assert math.isnan(float("nan"))
    fi = P._sanitize_find({"patterns": ["*"], "n": [7], "period": {"basis": "c", "start": 1, "end": 2}})
    assert fi["period"] == {"basis": "c", "start": 1, "end": 2} and fi["total"] == 7, fi
    fi = P._sanitize_find({"patterns": ["a"], "n": [1]})                                        # 이전 버전 엣지 — 기간 없음
    assert fi["period"] is None, fi
    fi = P._sanitize_find({"patterns": ["a"], "n": [1], "period": {"basis": "m", "start": "어제"}})
    assert fi is not None and fi["period"] is None, fi                                          # 이상한 기간이 요약 전체를 버리지 않는다
    print("[G1~G3] OK  포탈 — 기간 조건의 이상한 값")


# ---------------------------------------------------------------- H
def check_h_ui_docs() -> None:
    h = _read("dashboard.html")
    for k in ('id="findStart"', 'id="findEnd"', 'name="findBasis" value="m" checked', 'name="findBasis" value="b"',
              'name="findBasis" value="mb"', 'name="findBasis" value="c"', 'id="findSummary"', 'id="findUtc"',
              'id="findPeriodErr"', 'id="findOnlyNote"', 'id="findBtimeNote"', 'data-fq="24h"', 'data-fq="clear"',
              "/api/find/times?path=", "function findPeriod()", "function findFormCheck(", "function findPatLabel("):
        assert k in h, k
    assert h.count("function findSpec()") == 1 and h.count("find: findSpec()") == 2, "조건은 한 함수에서(시작·오토튜닝)"
    assert "root_why" in h and "_foundAtRoot()" in h, "전체 범위 막는 사유는 서버가 준 문장으로"
    assert FF.BULK_ROOT_WHY not in h, "사유 문장을 화면에 복제하지 않는다"
    # 리뷰에서 나와 고친 것: 읽지 못하는 시각(1970년 이전 등)을 '비어 있음'으로 넘기지 않는다 · 확인 결과는 정해진 답만 기억
    assert "(sv && s == null) || (ev && e == null)" in h and "if (per.bad) return per.why;" in h
    assert "if (per && !per.bad) sp.period" in h and "if (j && j.ok) { _findBt.path = path;" in h
    assert "ff.pattern_label(pats[pi])" in _read("finddelete.py"), "지운 기록 CSV 도 '모든 이름'으로"
    ph = _read("portal.html")
    assert "function _foPeriod(" in ph and "function _foPat(" in ph
    en = _read("i18n_en.js")
    for k in ("기간으로", "수정된 시각", "생성된 시각", "변경된 시각", "기간 지우기", "모든 이름"):
        assert '"%s"' % k in en, k
    v = tuple(int(x) for x in __version__.split(".")[:2])
    assert v >= (2, 5) and SCHEMA_VERSION == 17, (__version__, SCHEMA_VERSION)                   # 스키마는 그대로
    ch = _read("CHANGELOG.md", REPO)
    assert "## [2.5.0]" in ch and "/api/find/times" in ch and "기간" in ch, "CHANGELOG"
    ug = _read(os.path.join("docs", "USER_GUIDE.md"), REPO)
    assert "기간으로" in ug and "생성된 시각" in ug and "/api/find/times" in ug, "안내서"
    assert "2.5.0" in _read(os.path.join("docs", "PROMPT_HISTORY.md"), REPO)
    # 옛 파이썬(3.6)에서도 읽히는 문법
    import ast
    for name in ("ftimes.py", "findfiles.py", "findexport.py"):
        ast.parse(_read(name), feature_version=(3, 6))
    print("[H1~H6] OK  화면·포탈·영어·버전·문서·3.6 문법")


def main() -> int:
    for fn in (check_a_spec, check_b_filter, check_c_end_to_end, check_d_resume, check_e_ftimes, check_f_server,
               check_g_portal, check_h_ui_docs):
        fn()
    print("모든 테스트 통과 ✅")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
