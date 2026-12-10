#!/usr/bin/env python3
"""2.4.0 회귀 — 작업 분배(노는 워커가 아직 열지 않은 폴더가 가장 많은 단위의 일을 넘겨받는다) + 분배 현황 화면.

A 합계 동일(분배 켬/끔 · 직렬/스레드 · 하드링크 · 파일 찾기) + 실제로 넘겨받음
B 워커 쪽 넘겨주기(give_from · give_q) — 얕은 것부터, 하나는 남김, 다른 단위 요청 무시, 못 보내면 그대로
C 예전에 넘긴 폴더 건너뛰기(gave_skip) — 직렬·스레드, 다시 넘기지도 않는다
D 중지 → 재개(넘긴 기록 저장) — 겹침·빠짐 없음(여러 번)
E 저장분을 손으로 꾸민 재개 — 넘긴 단위만 미완료면 그 단위는 넘긴 폴더를 건너뛰고 다시 넘기지도 않는다
F 분배 현황(dist) 스냅샷 구조
G 서버 API(/api/scan/dist) · 화면 · 문서 · 버전
H 분산 마운트 재시도 + 넘기기 — 다시 훑는 단위가 예전에 넘긴 폴더의 조상을 새로 넘겨도 두 번 세지 않는다(리뷰 재현)
"""
import errno
import json
import os
import queue
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import urllib.request

HERE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "isilon_usage")
REPO = os.path.dirname(HERE)
sys.path.insert(0, REPO)

from isilon_usage import pscan, server as SV, db as DB  # noqa: E402
from isilon_usage import findfiles as FF  # noqa: E402
from isilon_usage import SCHEMA_VERSION, __version__  # noqa: E402


def _read(name):
    with open(os.path.join(HERE, name), encoding="utf-8") as fh:
        return fh.read()


def _mk(p, size=3):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w") as fh:
        fh.write("x" * size)


def _tot(r):
    """합계와 1단계 폴더별 파일·폴더 수(하드링크 용량이 어느 폴더 몫인지는 끝난 순서에 따른다 — 2.0.0 과 같은 기준)."""
    return (r["total_bytes"], r["total_files"], r["total_dirs"], r["error_count"], r["excluded_dirs"],
            sorted((t["path"], t["files"], t["dirs"]) for t in r["per_top"]))


class _Slow:
    """os.scandir 에 지연을 넣어 NAS 왕복을 흉내 낸다(fork 로 뜬 워커도 물려받는다)."""

    def __init__(self, lat):
        self.lat, self.real = lat, os.scandir

    def __enter__(self):
        lat, real = self.lat, self.real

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
        os.scandir = lambda p=".": _It(p)
        return self

    def __exit__(self, *a):
        os.scandir = self.real


def _skew(root, heavy=24, sub=6, files=2, light=20):
    """1단계 폴더를 프로세스×4 보다 많이 둔다(처음부터 더 깊이 나누지 않게) — 그중 H 만 무겁다(하위 heavy×sub 폴더).
    하드링크는 H 안과 밖에 걸쳐 둔다(넘겨받은 단위가 달라도 용량은 한 번만)."""
    for i in range(light):
        _mk("%s/t%02d/x/f.dat" % (root, i), 5 + i)
    for a in range(heavy):
        for b in range(sub):
            d = "%s/H/c%02d/s%d" % (root, a, b)
            for k in range(files):
                _mk("%s/f%d.dat" % (d, k), 3 + k)
            if b == 0:
                _mk(d + "/!Readme.txt", 7)
    for i in range(6):
        src = "%s/H/c%02d/s1/big%d" % (root, i, i)
        _mk(src, 4000)
        os.link(src, "%s/t%02d/lnk%d" % (root, i, i))
    _mk(root + "/rootfile", 11)


def _spec(pats):
    sp, err = FF.normalize_spec({"patterns": pats})
    assert err is None and sp is not None, err
    return sp


def _walk(root, spec):
    m = FF.compile_matcher(spec)
    out = {}
    for dp, _dn, fn in os.walk(root):
        for f in fn:
            i = m(f)
            if i >= 0:
                out[os.path.join(dp, f)] = i
    return out


def _got(fdir, root):
    rows = list(FF.iter_found(fdir, root))
    paths = [os.path.join(r[2], r[3]) for r in rows]
    assert len(paths) == len(set(paths)), "겹친 줄 %d개" % (len(paths) - len(set(paths)))
    return {os.path.join(r[2], r[3]): r[7] for r in rows}


def _new_run(dbp, root):
    for x in (dbp, dbp + "-wal", dbp + "-shm"):
        if os.path.exists(x):
            os.unlink(x)
    DB.init_db(dbp)
    c = DB.connect(dbp)
    rid = DB.create_run(c, root, backend="pscan", size_mode="apparent", scanner_pid=os.getpid())
    c.close()
    return rid


def _drop_hl_of(c, rid, root, unit_path):
    """저장분을 손으로 '미완료'로 되돌릴 때 그 단위가 가졌던 하드링크 기록도 지운다. 실제로는 단위의 값과 하드링크
    기록을 한 번에 적으므로 미완료 단위의 기록은 남지 않는다 — 남겨 두면 다시 훑을 때 그 용량을 한 번 더 뺀다
    (처음 스캔에서 이 단위가 맞은편 폴더보다 먼저 끝난 경우에만 — 8번에 1번꼴로 실패하던 원인, 2.5.0 에서 확인).
    _skew 의 하드링크는 H/c0i/s1/bigi ↔ t0i/lnki: t0i 의 저장 용량이 혼자 훑은 값보다 작으면 H 쪽이 가졌다."""
    assert unit_path == root + "/H", unit_path
    for i in range(6):
        t = "%s/t%02d" % (root, i)
        row = c.execute("SELECT bytes FROM pscan_units WHERE run_id=? AND path=? AND state='done'", (rid, t)).fetchone()
        if row is not None and row[0] != pscan.scan_subtree(t, "apparent")[1]:
            st = os.lstat("%s/H/c%02d/s1/big%d" % (root, i, i))
            c.execute("DELETE FROM pscan_hl WHERE run_id=? AND dev=? AND ino=?", (rid, st.st_dev, st.st_ino))


# ---------------------------------------------------------------- A
def check_a_totals() -> None:
    d = tempfile.mkdtemp(prefix="iu240a_")
    try:
        root = d + "/tree"
        _skew(root)
        spec = _spec(["!Readme.txt"])
        exp = _walk(root, spec)
        plain = pscan.parallel_scan(root, processes=4, size_mode="apparent", spill_secs=0)
        assert plain["dist"]["moves"] == 0 and plain["spilled_dirs"] == 0
        for tpp in (1, 3):
            fdir = "%s/found%d" % (d, tpp)
            with _Slow(0.004):
                r = pscan.parallel_scan(root, processes=4, size_mode="apparent", threads_per_proc=tpp,
                                        find={"spec": spec, "dir": fdir})
            assert _tot(r) == _tot(plain), (tpp, _tot(r)[:4], _tot(plain)[:4])                 # A1 합계 동일
            assert r["dist"]["moves"] > 0 and r["spilled_dirs"] > 0, (tpp, r["dist"], r["spilled_dirs"])   # A2 넘겨받음
            assert r["total_bytes"] == plain["total_bytes"]                                      # A3 하드링크 1회
            assert _got(fdir, root) == exp and r["find"]["total"] == len(exp)                    # A4 찾기 겹침·빠짐 없음
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("[A1~A4] OK  작업 분배 — 합계·하드링크·찾기 동일(직렬·스레드), 실제로 넘겨받음")


# ---------------------------------------------------------------- B
def _sk(useq=5):
    sk = pscan._Skips({}, "/u")
    sk.sh = {"pend": [0], "ask": [0], "need": [0]}
    sk.slot = 0
    sk.useq = useq
    return sk


def check_b_give_unit() -> None:
    old = pscan._PROG_Q
    pq = queue.Queue()
    pscan._PROG_Q = pq
    try:
        sk = _sk()
        todo = ["/u/a", "/u/b", "/u/c", "/u/d"]
        assert sk.give_from(todo) is None and todo == ["/u/a", "/u/b", "/u/c", "/u/d"]      # B1 요청 없음
        assert sk.sh["pend"][0] == 4 and pq.empty()
        sk.sh["ask"][0], sk.sh["need"][0] = 4, 2                                           # 다른 단위(번호 4)의 요청
        assert sk.give_from(todo) is None and len(todo) == 4 and sk.sh["ask"][0] == 4      # B2 남의 요청은 무시
        sk.sh["ask"][0] = 5
        gv = sk.give_from(todo)
        assert gv == ["/u/a", "/u/b"] and todo == ["/u/c", "/u/d"]                          # B3 얕은(스택 바닥) 것부터
        assert sk.sh["ask"][0] == 0 and sk.sh["pend"][0] == 2
        assert pq.get_nowait() == ("give", "/u", 5, ["/u/a", "/u/b"])
        sk.sh["ask"][0], sk.sh["need"][0] = 5, 99
        assert sk.give_from(todo) == ["/u/c"] and todo == ["/u/d"]                          # B4 하나는 남긴다
        pq.get_nowait()
        sk.sh["ask"][0] = 5
        assert sk.give_from(todo) is None and todo == ["/u/d"] and sk.sh["ask"][0] == 0     # B5 하나뿐이면 안 넘김
        pscan._PROG_Q = None                                                                # B6 못 보내면 떼지 않는다
        todo = ["/u/p", "/u/q", "/u/r"]
        sk.sh["ask"][0], sk.sh["need"][0] = 5, 1
        assert sk.give_from(todo) is None and todo == ["/u/p", "/u/q", "/u/r"]
        # 스레드판(큐) — 앞(먼저 들어온 = 얕은)부터, 끝 표시(None)는 넘기지 않는다, 못 보내면 그 자리로 되돌린다
        pscan._PROG_Q = pq
        q = queue.Queue()
        for x in ("/u/a", "/u/b", "/u/c", "/u/d"):
            q.put(x)
        sk.sh["ask"][0], sk.sh["need"][0] = 5, 2
        assert sk.give_q(q) == ["/u/a", "/u/b"] and list(q.queue) == ["/u/c", "/u/d"]      # B7
        assert pq.get_nowait() == ("give", "/u", 5, ["/u/a", "/u/b"]) and sk.sh["pend"][0] == 2
        q2 = queue.Queue()
        for x in (None, "/u/z", "/u/y"):
            q2.put(x)
        sk.sh["ask"][0] = 5
        assert sk.give_q(q2) is None and list(q2.queue) == [None, "/u/z", "/u/y"]           # B8 끝 표시 앞에서 멈춤
        pscan._PROG_Q = None
        sk.sh["ask"][0], sk.sh["need"][0] = 5, 2
        assert sk.give_q(q) is None and list(q.queue) == ["/u/c", "/u/d"]                  # B9 못 보내면 되돌림
        assert sk.give_q.__doc__ and "락" in sk.give_q.__doc__
        sk0 = pscan._Skips({}, "/u")
        assert sk0.useq == 0                                                                # B10 단독 호출 = 분배 끔
    finally:
        pscan._PROG_Q = old
    print("[B1~B10] OK  넘겨주기 — 얕은 것부터·하나는 남김·남의 요청 무시·못 보내면 그대로(직렬·스레드)")


# ---------------------------------------------------------------- C
def check_c_gave_skip() -> None:
    d = tempfile.mkdtemp(prefix="iu240c_")
    try:
        root = d + "/H"
        for a in range(4):
            for b in range(3):
                _mk("%s/c%d/s%d/f.dat" % (root, a, b), 10)
        full = pscan.scan_subtree(root, "apparent")
        skip = [root + "/c1", root + "/c3/s2"]
        for th in (1, 3):
            r = pscan.scan_subtree(root, "apparent", threads=th, opts={"gave_skip": skip})
            # c1(폴더 4개·파일 3개) + c3/s2(폴더 1·파일 1) 를 열지도 세지도 않는다
            assert r[2] == full[2] - 4 and r[3] == full[3] - 5, (th, r[2:4], full[2:4])     # C1
            assert r[13] == [], r[13]                                                        # C2 넘긴 것 없음(분배 끔)
        src = _read("pscan.py")
        # C3 예전에 넘긴 폴더는 할 일(스택·큐)에 넣기 전에 거른다 — 넣으면 다시 넘겨 같은 폴더가 두 단위가 된다
        assert src.count("subs = [s_ for s_ in subs if sk.logical(s_) not in gskip]") == 2
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("[C1~C3] OK  예전에 넘긴 폴더 건너뛰기 — 직렬·스레드, 할 일에 넣기 전에 거름")


# ---------------------------------------------------------------- D
def check_d_stop_resume() -> None:
    d = tempfile.mkdtemp(prefix="iu240d_")
    try:
        root = d + "/tree"
        _skew(root, heavy=30, sub=8)
        spec = _spec(["!Readme.txt"])
        exp = _walk(root, spec)
        plain = pscan.parallel_scan(root, processes=4, size_mode="apparent", spill_secs=0)
        dbp = d + "/ck.db"
        n_parent = 0
        for i, (stop_at, tpp) in enumerate(((0.6, 1), (1.0, 1), (0.8, 3), (1.4, 1))):
            fdir = "%s/found%d" % (d, i)
            rid = _new_run(dbp, root)
            with _Slow(0.004):
                ev = threading.Event()
                threading.Timer(stop_at, ev.set).start()
                r1 = pscan.parallel_scan(root, processes=4, size_mode="apparent", threads_per_proc=tpp, stop_event=ev,
                                         checkpoint={"db": dbp, "run_id": rid}, find={"spec": spec, "dir": fdir})
            c = sqlite3.connect(dbp)
            n_parent += c.execute("SELECT COUNT(*) FROM pscan_units WHERE run_id=? AND parent IS NOT NULL",
                                  (rid,)).fetchone()[0]
            c.close()
            with _Slow(0.002):
                r2 = pscan.parallel_scan(root, processes=4, size_mode="apparent", threads_per_proc=tpp,
                                         checkpoint={"db": dbp, "run_id": rid}, find={"spec": spec, "dir": fdir})
            assert r2["complete"] and _tot(r2) == _tot(plain), (i, r1.get("stopped"), _tot(r2)[:4], _tot(plain)[:4])  # D1
            assert _got(fdir, root) == exp and r2["find"]["total"] == len(exp), (i, r2["find"]["total"], len(exp))     # D2
        assert n_parent > 0, n_parent                                    # D3 넘긴 기록(parent)이 저장분에 남는다
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("[D1~D3] OK  중지 → 재개(넘긴 기록 저장) — 합계·찾기 겹침·빠짐 없음(4회)")


# ---------------------------------------------------------------- E
def check_e_crafted_resume() -> None:
    d = tempfile.mkdtemp(prefix="iu240e_")
    try:
        root = d + "/tree"
        _skew(root, heavy=30, sub=8)
        plain = pscan.parallel_scan(root, processes=4, size_mode="apparent", spill_secs=0)
        dbp = d + "/ck.db"
        checked = 0
        for tpp in (1, 3, 1):
            rid = _new_run(dbp, root)
            with _Slow(0.004):
                r = pscan.parallel_scan(root, processes=4, size_mode="apparent", threads_per_proc=tpp,
                                        checkpoint={"db": dbp, "run_id": rid})
            assert _tot(r) == _tot(plain)
            c = sqlite3.connect(dbp)
            row = c.execute("SELECT parent, COUNT(*) n FROM pscan_units WHERE run_id=? AND parent IS NOT NULL "
                            "GROUP BY parent ORDER BY n DESC LIMIT 1", (rid,)).fetchone()
            if row is None:
                c.close()
                continue
            # 넘긴 단위(부모)만 미완료로 되돌린다 — 넘겨받은 단위들은 끝난 채. 재개는 부모를 다시 훑되 넘긴 폴더는
            # 건너뛰어야 하고(겹침), 다시 훑는 동안 노는 워커가 또 넘겨 달라고 해도 그 폴더를 다시 넘기면 안 된다.
            c.execute("UPDATE pscan_units SET state='pending', bytes=0, files=0, dirs=0, errors=0 WHERE id=?", (row[0],))
            _pp = c.execute("SELECT path FROM pscan_units WHERE id=?", (row[0],)).fetchone()[0]
            if _pp == root + "/H":
                _drop_hl_of(c, rid, root, _pp)
            c.commit()
            c.close()
            with _Slow(0.004):
                r2 = pscan.parallel_scan(root, processes=4, size_mode="apparent", threads_per_proc=tpp,
                                         checkpoint={"db": dbp, "run_id": rid})
            assert r2["resumed"] and _tot(r2) == _tot(plain), (tpp, _tot(r2)[:4], _tot(plain)[:4])   # E1
            c = sqlite3.connect(dbp)
            paths = [x[0] for x in c.execute("SELECT path FROM pscan_units WHERE run_id=? AND rec=1", (rid,))]
            c.close()
            assert len(paths) == len(set(paths)), "같은 폴더가 두 단위"                                     # E2
            checked += 1
        assert checked >= 2, checked
        # E3 (결정적) 재개 저장분: 넘긴 단위 U(H)·U 가 다시 훑으며 넘긴 D(H/c03) 는 미완료, U 가 처음에 넘긴 E(H/c03/s2)
        #    는 끝남 — D 를 맡은 단위가 E 를 건너뛰지 않으면 E 를 두 번 센다(2.4.0 리뷰 — 고치기 전 코드는 매번 틀린다)
        rid = _new_run(dbp, root)
        r = pscan.parallel_scan(root, processes=4, size_mode="apparent", spill_secs=0, checkpoint={"db": dbp, "run_id": rid})
        assert _tot(r) == _tot(plain)
        H, D_, E_ = root + "/H", root + "/H/c03", root + "/H/c03/s2"
        e = pscan.scan_subtree(E_, "apparent")
        c = sqlite3.connect(dbp)
        uid, top = c.execute("SELECT id, top FROM pscan_units WHERE run_id=? AND path=?", (rid, H)).fetchone()
        c.execute("UPDATE pscan_units SET state='pending', bytes=0, files=0, dirs=0, errors=0 WHERE id=?", (uid,))
        c.execute("INSERT INTO pscan_units(run_id, path, top, rec, state, parent) VALUES (?,?,?,1,'pending',?)", (rid, D_, top, uid))
        c.execute("INSERT INTO pscan_units(run_id, path, top, rec, state, bytes, files, dirs, parent) "
                  "VALUES (?,?,?,1,'done',?,?,?,?)", (rid, E_, top, e[1], e[2], e[3], uid))
        _drop_hl_of(c, rid, root, H)
        c.commit()
        c.close()
        for sp in (0, pscan.GIVE_MIN_SECS):
            if sp:                                       # 같은 저장분으로 한 번 더(분배 켬) — 처음 상태로 되돌려서
                c = sqlite3.connect(dbp)
                c.execute("UPDATE pscan_units SET state='pending', bytes=0, files=0, dirs=0, errors=0 WHERE id=? OR path=?",
                          (uid, D_))
                c.execute("DELETE FROM pscan_units WHERE run_id=? AND parent IS NOT NULL AND path NOT IN (?, ?)", (rid, D_, E_))
                _drop_hl_of(c, rid, root, H)             # 방금 다시 훑으며 H·D 가 도로 가진 기록도 함께 되돌린다
                c.commit()
                c.close()
            r3 = pscan.parallel_scan(root, processes=4, size_mode="apparent", spill_secs=sp,
                                     checkpoint={"db": dbp, "run_id": rid})
            assert r3["resumed"] and _tot(r3) == _tot(plain), (sp, _tot(r3)[:4], _tot(plain)[:4])   # E3
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("[E1~E3] OK  넘긴 단위만 미완료인 저장분 재개 — 합계 동일, 같은 폴더가 두 단위가 되지 않음, 조상을 다시 넘긴 저장분도")


# ---------------------------------------------------------------- F
def check_f_dist_snapshot() -> None:
    d = tempfile.mkdtemp(prefix="iu240f_")
    try:
        root = d + "/tree"
        _skew(root, heavy=30, sub=8)
        snaps = []
        old, pscan.DIST_SECS = pscan.DIST_SECS, 0.0      # 짧은 테스트 스캔에서도 매번 새로 센다(기본 2초)
        try:
            with _Slow(0.004):
                r = pscan.parallel_scan(root, processes=4, size_mode="apparent",
                                        on_progress=lambda p: snaps.append(p.get("dist")),
                                        find={"spec": _spec(["!Readme.txt"]), "dir": d + "/found"})
        finally:
            pscan.DIST_SECS = old
        ds = [x for x in snaps if x]
        assert ds, "분배 현황이 한 번도 오지 않음"
        for x in ds:
            for k in ("tops", "n_tops", "reading", "waiting", "done", "unopened", "procs", "busy", "moves", "gave_dirs",
                      "on", "find", "more", "events"):
                assert k in x, k                                                                    # F1 구조
            assert x["procs"] == 4 and 0 <= x["busy"] <= 4 and x["on"] is True and x["find"] is True
            assert x["reading"] + x["waiting"] + x["done"] == x["n_tops"] >= len(x["tops"])        # F2 상태 합
            assert len(x["tops"]) <= pscan.DIST_TOPS and len(x["events"]) <= pscan.DIST_EVENTS
            for t in x["tops"]:
                assert t["state"] in ("reading", "waiting", "done") and not t["top"].startswith("/"), t   # F3 루트 기준
                assert t["workers"] >= 0 and t["unopened"] >= 0
            if x["more"]:
                assert x["n_tops"] == len(x["tops"]) + x["more"]["n"]
            for e in x["events"]:
                assert e["n"] > 0 and set(e) >= {"t", "top", "n", "pend", "idle"}
        assert r["dist"]["moves"] > 0 and any(x["events"] for x in ds)                             # F4 넘겨받은 기록
        assert ds[-1]["moves"] <= r["dist"]["moves"]
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("[F1~F4] OK  분배 현황 스냅샷 — 구조·상태 합·루트 기준 경로·넘겨받은 기록")


# ---------------------------------------------------------------- G
def check_g_server_ui_docs() -> None:
    d = tempfile.mkdtemp(prefix="iu240g_")
    httpd = None
    try:
        root = d + "/tree"
        _skew(root, heavy=40, sub=8)
        httpd = SV.serve(os.path.join(d, "data"), host="127.0.0.1", port=0, enable_scan=True)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        base = "http://127.0.0.1:%d" % httpd.server_address[1]
        ctl = httpd.RequestHandlerClass.controller
        hdr = {"Content-Type": "application/json", "X-Requested-With": "isilon-usage"}

        def get(path):
            with urllib.request.urlopen(base + path, timeout=30) as r:
                return json.loads(r.read().decode())

        assert get("/api/scan/dist")["ok"] is False                                         # G1 번호 없음
        assert get("/api/scan/dist?scan=999") == {"ok": True, "scan_id": 999, "running": False, "dist": None}
        with _Slow(0.01):
            req = urllib.request.Request(base + "/api/scan/start", headers=hdr,
                                         data=json.dumps({"path": root, "engine": "pscan"}).encode())
            with urllib.request.urlopen(req, timeout=30) as r:
                sid = json.loads(r.read().decode())["scan_id"]
            seen = None
            end = time.time() + 120
            while time.time() < end:
                j = get("/api/scan/dist?scan=%d" % sid)
                if j["running"] and j["dist"]:
                    seen = j
                if not j["running"] and sid not in get("/api/scans")["running"]:
                    break
                time.sleep(0.2)
        assert seen and seen["dist"]["procs"] >= 1 and "tops" in seen["dist"] and "at" in seen["dist"], seen   # G2
        j = get("/api/scan/dist?scan=%d" % sid)
        assert j["running"] is False                                                        # G3 끝나면 '도는 중' 아님
        row = [s for s in get("/api/scans")["scans"] if s["id"] == sid][0]
        assert row["status"] == "done", row["status"]
        assert ctl.scan_dist(None)["ok"] is False
    finally:
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()
        shutil.rmtree(d, ignore_errors=True)
    dash, css, en = _read("dashboard.html"), _read("theme.css"), _read("i18n_en.js")
    for needle in ('id="distCard"', 'id="distBody"', 'id="distBadge"', "function renderDistCard", "/api/scan/dist?scan=",
                   "아직 열지 않은 폴더", "방금 넘겨받은 일", "쉬는 워커 없음", 'translate="no"'):
        assert needle in dash, needle                                                       # G4 화면
    assert dash.count("runningProgressScan()") >= 3        # 진행 패널과 분배 카드가 같은 스캔을 따른다(단일 정책)
    assert ".dkpis{" in css and ".dkpis{" in dash and ".dkpis{" in _read("portal.html")    # 테마 동기화
    for needle in ('"하위 폴더별 작업 분배"', '"아직 열지 않은 폴더"', '"방금 넘겨받은 일"', '"쉬는 워커 없음"'):
        assert needle in en, needle
    assert tuple(int(x) for x in __version__.split(".")[:2]) >= (2, 4) and SCHEMA_VERSION == 17   # G5 버전
    assert 'ensure_column(conn, "pscan_units", "parent", "INTEGER")' in _read("db.py")   # 기존 DB 에도 열 추가
    with open(os.path.join(REPO, "CHANGELOG.md"), encoding="utf-8") as fh:
        ch = fh.read()
    assert "## [2.4.0]" in ch and "작업 분배" in ch
    with open(os.path.join(REPO, "docs", "USER_GUIDE.md"), encoding="utf-8") as fh:
        guide = fh.read()
    for needle in ("하위 폴더별 작업 분배", "/api/scan/dist"):
        assert needle in guide, needle
    print("[G1~G5] OK  서버 API·화면·영문 사전·테마·문서·버전")


# ---------------------------------------------------------------- H
def check_h_failover_regive() -> None:
    """마운트 하나가 깊은 곳의 s1 폴더에서 EIO 를 내면 그 단위는 기본 경로로 다시 훑는다. 첫 시도에서 넘긴 폴더 E 가
    있는데 다시 훑는 동안 E 의 조상 D 를 새로 넘기면, D 를 맡은 단위도 E 를 건너뛰어야 한다(2.4.0 리뷰 — 고치기 전
    6회 중 2~3회 합계가 늘었다)."""
    d = tempfile.mkdtemp(prefix="iu240h_")
    real = os.scandir
    try:
        root = os.path.join(d, "store", "proj")

        def mk(p, depth, br=3):
            os.makedirs(p, exist_ok=True)
            for i in range(4):
                with open(os.path.join(p, "f%d" % i), "w") as fh:
                    fh.write("x" * (i + depth))
            if depth:
                for i in range(br):
                    mk(os.path.join(p, "s%d" % i), depth - 1, br)
        for t in range(3):
            mk(os.path.join(root, "t%d" % t), 3)
        mk(os.path.join(root, "big"), 6)
        nps = []
        for i in range(1, 4):
            m = os.path.join(d, "n%d" % i)
            os.symlink(os.path.join(d, "store"), m)
            nps.append(os.path.join(m, "proj"))
        plain = pscan.parallel_scan(root, processes=4, size_mode="apparent", spill_secs=0)
        bad = nps[1].rstrip("/") + "/"

        def sc(p="."):
            time.sleep(0.002)
            s_ = str(p)
            if s_.startswith(bad) and os.path.basename(s_) == "s1" and s_.count("/") > len(bad.split("/")):
                raise OSError(errno.EIO, "eio")
            return real(p)
        os.scandir = sc
        fo = 0
        for sp in (0.01,) * 9 + (pscan.GIVE_MIN_SECS,):      # 고치기 전 코드는 0.01초에서 회당 약 1/3 이 틀렸다
            r = pscan.parallel_scan(root, processes=6, size_mode="apparent", node_mounts=nps, spill_secs=sp)
            assert _tot(r) == _tot(plain), (sp, _tot(r)[:3], _tot(plain)[:3])                        # H1 합계 동일
            fo += r["mount_failovers"]
        assert fo > 0, fo                                                                            # H2 재시도가 실제로 일어남
    finally:
        os.scandir = real
        shutil.rmtree(d, ignore_errors=True)
    src = _read("pscan.py")
    assert "_gave_under(upath)" in src and "bisect.insort(gave_sorted, lp)" in src                    # H3 누가 넘겼든 아래 것 전부
    print("[H1~H3] OK  마운트 재시도 + 넘기기 — 넘긴 폴더의 조상을 다시 넘겨도 합계 동일(10회)")


SECTIONS = [check_b_give_unit, check_c_gave_skip, check_a_totals, check_e_crafted_resume, check_d_stop_resume,
            check_h_failover_regive, check_f_dist_snapshot, check_g_server_ui_docs]


def main() -> int:
    for fn in SECTIONS:
        fn()
    print("모든 테스트 통과 ✅")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
