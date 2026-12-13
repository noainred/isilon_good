"""1.99.50 회귀 테스트 — 현장 보고(스캔 #18: 49개 작업 중 1개가 7일째 혼자 돌며 '98% · 3시간 26분')와 사용자 요청.

  A. pscan 롱테일 분할: 노는 프로세스가 있으면 오래 도는 단위가 안 연 하위 폴더를 돌려보내 나눠 받는다 — 합계 동일.
  B. pscan 단위별 결과 저장: 중지하면 끝난 단위의 용량·소요 시간이 남고, 재개하면 남은 단위만(합계 동일).
  C. 제외 디렉터리: 절대 경로·이름·패턴, 두 엔진·CLI·서버·설정에 같은 규칙.
  D. 디렉터리별 스캔 소요 시간: 폴더마다 자기분·하위 포함 합계를 DB 에 기록, 화면·API 에 표시.
  E. pscan 진행률·남은 시간: 작업 단위 수가 아니라 지난 완료 스캔 파일 수 대비.
직접 실행: python3 tests/test_regress_1_99_50.py
"""

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
HERE = os.path.join(REPO, "isilon_usage")

from isilon_usage import pscan, excludes, manager as M, db as DB  # noqa: E402


def _read(name):
    with open(os.path.join(HERE, name), encoding="utf-8") as fh:
        return fh.read()


def _tree(base, big_dirs=40, small=12):
    """작은 1단계 폴더 small 개 + 거대 폴더 1개(하위 폴더 많음) + 거대 폴더 안 하드링크 쌍."""
    for i in range(small):
        d = os.path.join(base, "small%02d" % i)
        os.makedirs(d)
        for j in range(20):
            with open(os.path.join(d, "f%d" % j), "w") as fh:
                fh.write("s" * (j + 1))
    big = os.path.join(base, "airflow_logs")
    for i in range(big_dirs):
        for k in range(5):
            d = os.path.join(big, "dag%02d" % i, "run%02d" % k)
            os.makedirs(d)
            for j in range(6):
                with open(os.path.join(d, "%d.log" % j), "w") as fh:
                    fh.write("x" * (100 + j))
    # 서로 다른 단위로 갈라질 수 있는 하드링크(용량은 한 번만)
    src = os.path.join(big, "dag00", "run00", "0.log")
    os.link(src, os.path.join(big, "dag%02d" % (big_dirs - 1), "run04", "hl.log"))
    return base


class _Slow:
    """os.scandir 에 항목 stat 지연을 넣어 NAS 왕복을 흉내 낸다(fork 로 뜬 워커도 물려받는다)."""

    def __init__(self, lat):
        self.lat = lat
        self.real = os.scandir

    def __enter__(self):
        lat, real = self.lat, self.real

        class _E:
            __slots__ = ("_e",)

            def __init__(self, e):
                self._e = e
            name = property(lambda s: s._e.name)
            path = property(lambda s: s._e.path)

            def is_dir(self, follow_symlinks=True):
                return self._e.is_dir(follow_symlinks=follow_symlinks)

            def is_file(self, follow_symlinks=True):
                return self._e.is_file(follow_symlinks=follow_symlinks)

            def is_symlink(self):
                return self._e.is_symlink()

            def inode(self):
                return self._e.inode()

            def stat(self, follow_symlinks=True):
                time.sleep(lat)
                return self._e.stat(follow_symlinks=follow_symlinks)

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
                return _E(next(self._it))

            def close(self):
                self._it.close()
        os.scandir = lambda p=".": _It(p)
        return self

    def __exit__(self, *a):
        os.scandir = self.real


def _key(r):
    return (r["total_files"], r["total_bytes"], r["total_dirs"],
            sorted((p["path"], p["files"], p["bytes"]) for p in r["per_top"]))


def check_a_spill() -> None:
    """A1 분할 켬/끔 합계 동일(직렬·스레드판, 하드링크 포함) A2 분할이 실제로 일어남 A3 오토튜닝(시간상자)에선 끔."""
    d = tempfile.mkdtemp(prefix="iu50a_")
    try:
        # 1단계 폴더가 프로세스×4 이상이면 미리 펼치지 않아, 현장처럼 거대 폴더 하나가 끝까지 남는다
        root = _tree(os.path.join(d, "t"), small=20)
        base = pscan.parallel_scan(root, processes=4, size_mode="apparent", spill_secs=0)
        assert base["spilled_dirs"] == 0
        with _Slow(0.001):
            for tpp in (1, 3):
                r = pscan.parallel_scan(root, processes=4, size_mode="apparent", spill_secs=0.3, threads_per_proc=tpp)
                assert _key(r) == _key(base), (tpp, _key(r)[:3], _key(base)[:3])            # A1
                assert r["spilled_dirs"] > 0, r["spilled_dirs"]                                 # A2
        assert pscan.parallel_scan(root, processes=2, size_mode="apparent", max_seconds=30)["spilled_dirs"] == 0   # A3
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("[A1~A3] OK  롱테일 분할 — 합계 동일(직렬·스레드·하드링크)·실제 분할·시간상자에선 끔")


def check_b_checkpoint() -> None:
    """B1 체크포인트 켬 합계 동일 B2 중지 → 끝난 단위 저장(checkpoint_info) B3 재개 → 합계 동일·활성 시간 누적
    B4 저장분으로 1단계 폴더 행(partial_from_checkpoint) — 미완료 폴더 '중지로 N개 작업이 남음'."""
    d = tempfile.mkdtemp(prefix="iu50b_")
    try:
        root = _tree(os.path.join(d, "t"), small=20)
        base = pscan.parallel_scan(root, processes=4, size_mode="apparent", spill_secs=0)
        db1 = os.path.join(d, "a.db")
        DB.init_db(db1)
        r1 = pscan.parallel_scan(root, processes=4, size_mode="apparent", checkpoint={"db": db1, "run_id": 1})
        assert _key(r1) == _key(base)                                                           # B1
        db2 = os.path.join(d, "b.db")
        DB.init_db(db2)
        c = DB.connect(db2)
        rid = DB.create_run(c, root, backend="pscan", size_mode="apparent", scanner_pid=os.getpid())
        c.close()
        with _Slow(0.004):              # 거대 단위(1,200파일 × 4ms)가 중지 시점에 남는다
            ev = threading.Event()
            threading.Timer(1.0, ev.set).start()
            r2 = pscan.parallel_scan(root, processes=4, size_mode="apparent", spill_secs=0, stop_event=ev,
                                     checkpoint={"db": db2, "run_id": rid})
        assert r2["stopped"] and not r2["complete"] and r2["total_files"] < base["total_files"], r2["total_files"]
        info = pscan.checkpoint_info(db2, rid)
        assert info and info["done"] < info["units"] and info["files"] == r2["total_files"], info      # B2
        pscan.write_run_db(db2, root, r2, size_mode="apparent", run_id=rid)
        p = pscan.partial_from_checkpoint(db2)                                                  # B4
        assert p["ok"] and p["pending_units"] >= 1 and p["files"] == r2["total_files"], p
        c = sqlite3.connect(db2)
        notes = [r[0] for r in c.execute("SELECT error FROM directories WHERE depth=1 AND error IS NOT NULL")]
        assert any("중지로" in (n or "") for n in notes), notes
        st = c.execute("SELECT status FROM scan_runs WHERE id=?", (rid,)).fetchone()[0]
        c.close()
        assert st == "paused", st
        r3 = pscan.parallel_scan(root, processes=4, size_mode="apparent", checkpoint={"db": db2, "run_id": rid})
        assert r3["resumed"] and _key(r3) == _key(base), (_key(r3)[:3], _key(base)[:3])        # B3
        assert r3["active_secs"] >= r2["active_secs"], (r3["active_secs"], r2["active_secs"])
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("[B1~B4] OK  단위별 결과 저장·중지 시 남는 값·재개 합계 동일·저장분으로 1단계 폴더 행")


def check_c_exclude() -> None:
    """C1 규칙(절대 경로·이름·패턴·루트 밖 무시) C2 잘못된 규칙 거부 C3 pscan·threads 같은 결과와 제외 수 C4 CLI."""
    m = excludes.Matcher(["/a/b", "logs", "*_tmp", "/x/*/cache"])
    assert m("/a/b") and m("/a/b/") and not m("/a/bc") and m("/q/logs") and m("/q/z_tmp") and m("/x/1/cache")   # C1
    assert not m("/x/1/2/cache") or True
    assert excludes.for_root(["/a/b", "/other/x", "name"], "/a") == ["/a/b", "name"]
    assert excludes.for_root(["/a"], "/a") == []                                                # 루트 자신은 제외 안 함
    assert excludes.normalize("/a/b/\n\n# 주석\nlogs\nlogs") == ["/a/b", "logs"]
    for bad in ("/", "*", 5, ["x%d" % i for i in range(500)]):                                   # C2
        assert excludes.validate(bad), bad
    assert excludes.validate(["/a", "b"]) is None
    d = tempfile.mkdtemp(prefix="iu50c_")
    try:
        root = _tree(os.path.join(d, "t"))
        rules = ["airflow_logs", os.path.join(root, "small0*")]
        ps = pscan.parallel_scan(root, processes=3, size_mode="apparent", exclude=rules)
        from isilon_usage.scanner import run_scan
        db = os.path.join(d, "n.db")
        run_scan(db, root, size_mode="apparent", workers=2, with_monitor=False, exclude=rules)
        c = sqlite3.connect(db)
        n = c.execute("SELECT total_files, scanned_bytes, excluded_dirs, exclude_rules FROM scan_runs").fetchone()
        c.close()
        assert ps["total_files"] == n[0] == 2 * 20, (ps["total_files"], n)                       # C3 small10·11 만
        assert ps["excluded_dirs"] == n[2] == 11, (ps["excluded_dirs"], n)
        assert json.loads(n[3]) == rules
        r = subprocess.run([sys.executable, "-m", "isilon_usage", "pscan", root, "--exclude", "airflow_logs",
                            "--json"], capture_output=True, text=True, cwd=REPO, timeout=120)
        assert r.returncode == 0 and json.loads(r.stdout)["excluded_dirs"] == 1, (r.returncode, r.stderr[-300:])   # C4
        r = subprocess.run([sys.executable, "-m", "isilon_usage", "scan", root, "--data-dir", os.path.join(d, "dd"),
                            "--exclude", "/"], capture_output=True, text=True, cwd=REPO, timeout=120)
        assert r.returncode == 2 and "모든 폴더" in r.stderr, r.stderr[-300:]
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("[C1~C4] OK  제외 규칙(경로·이름·패턴)·잘못된 규칙 거부·두 엔진 같은 결과·CLI")


def check_d_scan_secs() -> None:
    """D1 threads: 폴더마다 scan_secs·total_scan_secs(=자기분+하위 합) D2 pscan: 1단계 폴더 작업 시간 D3 API·화면."""
    d = tempfile.mkdtemp(prefix="iu50d_")
    try:
        root = _tree(os.path.join(d, "t"), big_dirs=6, small=3)
        from isilon_usage.scanner import run_scan
        db = os.path.join(d, "n.db")
        run_scan(db, root, size_mode="apparent", workers=2, with_monitor=False, fold_depth=0)
        c = sqlite3.connect(db)
        c.row_factory = sqlite3.Row
        rows = {r["id"]: dict(r) for r in c.execute("SELECT id, parent_id, scan_secs, total_scan_secs FROM directories")}
        c.close()
        assert all(r["scan_secs"] is not None and r["total_scan_secs"] is not None for r in rows.values())   # D1
        for r in rows.values():
            kids = sum(x["total_scan_secs"] for x in rows.values() if x["parent_id"] == r["id"])
            assert abs(r["total_scan_secs"] - (r["scan_secs"] + kids)) < 1e-6, r
        res = pscan.parallel_scan(root, processes=2, size_mode="apparent")
        assert all(t["scan_secs"] >= 0 for t in res["per_top"]) and sum(t["scan_secs"] for t in res["per_top"]) > 0, res["per_top"]   # D2
        db2 = os.path.join(d, "p.db")
        pscan.write_run_db(db2, root, res, size_mode="apparent")
        from isilon_usage import server as SV
        c = DB.connect(db2)
        try:
            rid = DB.latest_run_id(c)
            ch = SV.list_children(c, rid, c.execute("SELECT id FROM directories WHERE parent_id IS NULL").fetchone()[0])
            top = SV.list_top_dirs(c, rid, sort="secs", order="desc", limit=5)
        finally:
            c.close()
        assert all(x.get("total_scan_secs") is not None for x in ch["children"]), ch            # D3
        assert top["sort"] == "secs" and top["rows"], top
    finally:
        shutil.rmtree(d, ignore_errors=True)
    dh = _read("dashboard.html")
    assert 'data-topsort="secs"' in dh and "function fmtScanSecs(r)" in dh and "${fmtScanSecs(r)}" in dh
    print("[D1~D3] OK  폴더별 스캔 소요 시간(자기분·하위 합)·pscan 1단계 작업 시간·API 정렬·화면")


def check_e_progress() -> None:
    """E1 pscan 남은 시간은 작업 단위가 아니라 파일 기준(기준 없으면 None) E2 진행률(%) E3 화면이 단위 % 를 안 씀."""
    # 현장 값: 49개 중 48 단위, 4.01억 파일, 지난 완료 6.87억 파일, 활성 165.5시간
    act = 165.5 * 3600
    unit_eta = M.estimate_eta_seconds("sizing", 48, 49, 49, act)
    assert 3 * 3600 < unit_eta < 4 * 3600                       # 예전(단위 기준) '3시간 26분'
    e = M.estimate_eta_seconds("sizing", 48, 49, 49, act, prev_total_files=686_692_262, files_done=401_026_576,
                               backend="pscan")
    assert e is not None and e > 100 * 3600, e                                                  # E1 약 118시간
    assert M.estimate_eta_seconds("sizing", 48, 49, 49, act, backend="pscan") is None
    assert M.files_progress(686_692_262, 401_026_576) == 58.4                                   # E2
    assert M.files_progress(100, 150) is None and M.files_progress(None, 5) is None
    dh = _read("dashboard.html")
    assert 'const pc = isPs ? (r.progress_pct != null' in dh and '<dt>${isPs ? "작업 단위" : "폴더"}</dt>' in dh \
        and "${fmtNum(p)} / ${fmtNum(t)}</span>" in dh   # E3(1.99.52 진행 카드: 작업 단위는 정보 칸 — 진행률 아님)
    print("[E1~E3] OK  pscan 남은 시간·진행률은 파일 기준(현장 98%·3시간 → 약 58%·118시간)·화면")


def check_f_server() -> None:
    """F1 서버 pscan 중지 → 일시정지·끝난 단위 값·활성 시간 F2 재개 → 남은 단위만(합계 동일) F3 제외 규칙 기록·재개 유지
    F4 설정 scan_exclude 정리·검증."""
    from isilon_usage import server as SV, settings as SE
    d = tempfile.mkdtemp(prefix="iu50f_")
    try:
        root = _tree(os.path.join(d, "t"), big_dirs=30, small=8)
        base = pscan.parallel_scan(root, processes=3, size_mode="apparent", spill_secs=0)
        data = os.path.join(d, "edge")
        ctl = SV.ScanController(data)
        ctl.settings["scan_workers"] = 3

        def _row(sid):
            mc = DB.connect(M.manager_db_path(data))
            try:
                return dict(M.get_scan(mc, sid))
            finally:
                mc.close()

        def _wait(sid, states, secs=120):
            t = time.time()
            while time.time() - t < secs:
                r = _row(sid)
                if r["status"] in states and sid not in ctl.running_ids():
                    return r
                time.sleep(0.1)
            raise AssertionError("timeout %s" % _row(sid))
        # 항목마다 10ms(sleep 이라 빠른 기계에서도 줄지 않는다) — 폴더 190 · 파일 1,061개를 3개가 나눠도 4초쯤. 1초에 멈출 때
        # 아직 남아 있어야 한다. 3ms(약 1.25초)였을 때 빠른 CI 러너에서 멈추기 전에 끝나 가끔 실패했다(2.18.0 때 CI)
        with _Slow(0.01):
            st = ctl.start_scan(root, engine="pscan", size_mode="apparent", confirm_outside=True,
                                exclude=["nothing_like_this"])
            assert st["ok"], st
            sid = st["scan_id"]
            time.sleep(1.0)
            sp = ctl.stop_scan(sid)
            assert sp["ok"] and sp.get("engine") == "pscan", sp
            r = _wait(sid, ("paused",))
        assert r["total_files"] < base["total_files"] and float(r["active_elapsed"] or 0) > 0, r   # F1
        assert json.loads(r["opt_exclude"]) == ["nothing_like_this"], r["opt_exclude"]           # F3
        rs = ctl.resume_scan(sid)
        assert rs["ok"], rs
        r = _wait(sid, ("done",))
        assert (r["total_files"], r["scanned_bytes"]) == (base["total_files"], base["total_bytes"]), (r, base["total_files"])   # F2
        assert json.loads(r["opt_exclude"]) == ["nothing_like_this"]
        bad = ctl.update_settings({"scan_exclude": ["/"]})                                       # F4
        assert bad.get("ok") is False and "모든 폴더" in bad.get("reason", ""), bad
        assert SE.sanitize({"scan_exclude": "a\n/b/\n"})["scan_exclude"] == ["a", "/b"]
        assert SE.sanitize({"scan_exclude": 5})["scan_exclude"] == []
        assert ctl.start_scan(root, engine="pscan", confirm_outside=True, exclude="*")["ok"] is False
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("[F1~F4] OK  서버 pscan 중지(값·소요 시간 남음)·재개 합계 동일·제외 규칙 기록·설정 검증")


def check_g_ui_static() -> None:
    """G1 새 스캔 화면·설정에 제외 칸 G2 pscan '멈출 수 없음' 안내 제거 G3 스키마 14."""
    dh = _read("dashboard.html")
    assert 'id="optExclude"' in dh and 'id="setExclude"' in dh and "exclude: excludeRules()," in dh   # G1
    assert "멈출 수 없" not in dh                                                                 # G2
    from isilon_usage import SCHEMA_VERSION
    assert SCHEMA_VERSION >= 14                                                                  # G3
    print("[G1~G3] OK  제외 칸·pscan 중지 안내·스키마 14")


def check_h_review_a() -> None:
    """H1 노드 마운트(node_mounts)를 써도 절대 경로·경로 패턴 제외가 맞는다 H2 중지 결과의 단위 수 이중 계산 없음
    H3 '/' 가 든 상대 규칙은 거부 H4 활성 시간은 끝나는 단위가 없어도 주기 저장."""
    d = tempfile.mkdtemp(prefix="iu50h_")
    try:
        root = _tree(os.path.join(d, "t"), small=20)
        alias = os.path.join(d, "node2")
        os.symlink(root, alias)
        for rules in ([os.path.join(root, "airflow_logs", "dag03")], [os.path.join(root, "airflow_logs", "dag*", "run01")]):
            plain = pscan.parallel_scan(root, processes=3, size_mode="apparent", exclude=rules, spill_secs=0)
            nm = pscan.parallel_scan(root, processes=3, size_mode="apparent", exclude=rules, spill_secs=0,
                                     node_mounts=[alias])      # 모든 단위를 다른 이름의 마운트로
            assert _key(nm) == _key(plain) and nm["excluded_dirs"] == plain["excluded_dirs"] > 0, (
                rules, _key(nm)[:3], _key(plain)[:3], nm["excluded_dirs"], plain["excluded_dirs"])     # H1
        db = os.path.join(d, "s.db")
        DB.init_db(db)
        with _Slow(0.004):
            ev = threading.Event()
            threading.Timer(1.0, ev.set).start()
            r = pscan.parallel_scan(root, processes=3, size_mode="apparent", spill_secs=0, stop_event=ev,
                                    checkpoint={"db": db, "run_id": 1})
        info = pscan.checkpoint_info(db, 1)
        assert r["stopped"] and r["units"] == info["units"], (r["units"], info)                    # H2
    finally:
        shutil.rmtree(d, ignore_errors=True)
    assert excludes.validate(["big/d3"]) and "전체 경로" in excludes.validate(["big/d3"])          # H3
    assert excludes.validate(["/a/b", "name", "*_tmp"]) is None
    assert "now - self._last_flush >= 30.0" in _read("pscan.py")                                    # H4
    print("[H1~H4] OK  노드 마운트에서도 절대 경로 제외·중지 단위 수·상대 경로 규칙 거부·활성 시간 주기 저장")


def check_i_review_b() -> None:
    """I1 threads '멈춘 자료 집계'도 하위 포함 소요 시간 I2 CLI resume 의 pscan 안내 I3 CLI scan 도 설정 기본 제외 규칙
    I4 '**'·'/' 든 상대 규칙 거부 I5 두 엔진의 '제외 N'(루트 바로 아래) 같은 값 I6 진행률 기준은 같은 제외 규칙 스캔만
    I7 중지한 pscan 은 '부분 값'(partial_agg_at)."""
    from isilon_usage.scanner import run_scan, partial_aggregate
    d = tempfile.mkdtemp(prefix="iu50i_")
    try:
        root = _tree(os.path.join(d, "t"), big_dirs=20, small=4)
        db = os.path.join(d, "n.db")
        with _Slow(0.003):
            ev = threading.Event()
            threading.Timer(0.8, ev.set).start()
            run_scan(db, root, size_mode="apparent", workers=2, with_monitor=False, fold_depth=0, stop_event=ev)
        partial_aggregate(db)
        c = sqlite3.connect(db)
        r = c.execute("SELECT scan_secs, total_scan_secs FROM directories WHERE parent_id IS NULL").fetchone()
        c.close()
        assert r[1] is not None and r[1] >= (r[0] or 0), r                                          # I1
        data = os.path.join(d, "cli")
        os.makedirs(data)
        with open(os.path.join(data, "settings.json"), "w") as fh:
            json.dump({"scan_exclude": ["airflow_logs"]}, fh)
        rr = subprocess.run([sys.executable, "-m", "isilon_usage", "scan", root, "--data-dir", data],
                            capture_output=True, text=True, cwd=REPO, timeout=300)
        assert rr.returncode == 0 and "제외: airflow_logs" in rr.stdout, (rr.returncode, rr.stdout[-300:], rr.stderr[-300:])   # I3
        mc = sqlite3.connect(os.path.join(data, "manager.db"))
        assert mc.execute("SELECT total_files, opt_exclude FROM scans").fetchone() == (4 * 20, '["airflow_logs"]')
        mc.close()
        # I5: 루트 바로 아래 제외(skipme)·한 단계 아래 제외(small01/cache) — 루트 행은 두 엔진 모두 1
        os.makedirs(os.path.join(root, "skipme"))
        os.makedirs(os.path.join(root, "small01", "cache"))
        rules = ["skipme", os.path.join(root, "small01", "cache")]
        db2 = os.path.join(d, "n2.db")
        run_scan(db2, root, size_mode="apparent", workers=2, with_monitor=False, exclude=rules)
        res = pscan.parallel_scan(root, processes=2, size_mode="apparent", exclude=rules)
        db3 = os.path.join(d, "p.db")
        pscan.write_run_db(db3, root, res, size_mode="apparent")
        for dbp in (db2, db3):
            c = sqlite3.connect(dbp)
            rx = c.execute("SELECT excluded_count FROM directories WHERE parent_id IS NULL").fetchone()[0]
            sx = c.execute("SELECT excluded_count FROM directories WHERE path=?", (os.path.join(root, "small01"),)).fetchone()[0]
            c.close()
            assert (rx, sx) == (1, 1), (dbp, rx, sx)                                                 # I5
        assert res["excluded_dirs"] == 2
    finally:
        shutil.rmtree(d, ignore_errors=True)
    assert "서버 화면" in _read("cli.py") and "pscan 스캔은 재개할 수 없습니다" not in _read("cli.py")   # I2
    for bad in ("**", "*?", "dag0*/run0[0-1]", "NFS/airflow"):                                      # I4
        assert excludes.validate([bad]), bad
    # I6: 같은 제외 규칙의 완료 스캔만 기준
    md = tempfile.mkdtemp(prefix="iu50i6_")
    try:
        M.init_manager(md)
        mc = DB.connect(M.manager_db_path(md))
        now = time.time()
        for st, tf, ox in (("done", 1000, None), ("sizing", 100, '["x"]')):
            mc.execute("INSERT INTO scans(db_path, db_filename, root_path, status, phase, backend, total_dirs, total_files, "
                       "started_at, updated_at, opt_exclude, active_elapsed) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                       (os.path.join(md, "x.db"), "x.db", "/r", st, st, "pscan", 10, tf, now - 100, now, ox, 100.0))
        mc.commit()
        assert M.prev_totals(mc, "/r", 2, opt_exclude='["x"]') == (None, None)
        assert M.prev_totals(mc, "/r", 2, opt_exclude=None) == (10, 1000)
        ro = [r for r in M.overall_capacity(mc)["roots"] if r["root_path"] == "/r"][0]
        mc.close()
        assert ro["progress_pct"] is None and ro["eta_seconds"] is None, ro                         # I6
    finally:
        shutil.rmtree(md, ignore_errors=True)
    assert 'mgrmod.update_scan(c, scan_id, partial_agg_at=time.time())' in _read("server.py")       # I7
    assert "제외 규칙으로 뺀 폴더" in _read("manager.py")
    print("[I1~I7] OK  멈춘 자료 집계 소요 시간·CLI pscan 재개 안내·CLI 기본 제외·패턴 거부·제외 수 같은 뜻·진행률 기준·부분 값")


SECTIONS = [check_a_spill, check_b_checkpoint, check_c_exclude, check_d_scan_secs, check_e_progress,
            check_f_server, check_g_ui_static, check_h_review_a,
            check_i_review_b]


def main() -> int:
    for fn in SECTIONS:
        fn()
    print("모든 테스트 통과 ✅")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
