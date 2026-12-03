"""2.0.1 회귀 테스트 — 스캔 중 건너뛰기(사용자 요청: 한 폴더가 너무 커서 오래 걸리거나 멈췄을 때 그 폴더를 건너뛴다).

  A. 엔진: 목록을 읽던 폴더를 건너뛰면 그 폴더에서 센 값·하위·하드링크를 모두 버린다 → 합계가 '처음부터 그 폴더를 제외한
     스캔'과 같다(직렬·스레드판·시간 제한 자동). 아직 열지 않은 폴더·기다리는 단위도 건너뛴다. 스캔 경로 밖 요청은 무시.
  B. 처음 작업을 나눌 때 코디네이터가 거대 폴더의 목록을 끝까지 읽지 않는다(항목 수·시간 상한 — 워커에게 맡긴다).
  C. 재개: 멈춘 뒤 제외 규칙에 든 단위는 다시 훑지 않는다(강제 건너뛰기 = 중지 → 규칙 추가 → 재개의 바탕).
  D. 서버: 요청(skip_dir)·강제·자동(시간 제한)·응답 없음 감지, 기록(skipped·opt_exclude), 거절 조건,
     건너뛴 폴더를 따로 스캔하면 저장소 합계에 더해진다.
  E. API·설정·화면.
직접 실행: python3 tests/test_regress_2_0_1.py
"""

import json
import os
import shutil
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
HERE = os.path.join(REPO, "isilon_usage")

from isilon_usage import pscan, server as SV, manager as M, db as DB, settings as ST  # noqa: E402

_REAL_SCANDIR = os.scandir


def _read(name):
    with open(os.path.join(HERE, name), encoding="utf-8") as fh:
        return fh.read()


class _SlowBig:
    """이름이 'big' 인 폴더만 항목 하나마다 지연(느린 NAS 의 거대 폴더). hang=True 면 그 폴더를 여는 순간 멈춘다
    (커널 안에서 응답을 기다리는 워커 흉내 — 보고도 건너뛰기 확인도 못 한다)."""

    def __init__(self, lat=0.002, hang=False):
        self.lat, self.hang = lat, hang

    def __enter__(self):
        lat, hang = self.lat, self.hang

        class _It:
            def __init__(self, p):
                self._big = os.path.basename(str(p).rstrip("/")) == "big"
                if self._big and hang:
                    time.sleep(600)
                self._it = _REAL_SCANDIR(p)

            def __enter__(self):
                return self

            def __exit__(self, *a):
                self._it.close()

            def __iter__(self):
                return self

            def __next__(self):
                if self._big:
                    time.sleep(lat)
                return next(self._it)

            def close(self):
                self._it.close()
        os.scandir = lambda p=".": _It(p)
        return self

    def __exit__(self, *a):
        os.scandir = _REAL_SCANDIR


class _Ctl:
    def __init__(self):
        self.q, self.lock = [], threading.Lock()

    def push(self, p):
        with self.lock:
            self.q.append(p)

    def take(self):
        with self.lock:
            out, self.q = self.q, []
        return out


def _tree(d, big_files=1200):
    """root/t00..t07(작음) + root/big(파일 많음 + 하위 폴더 3) + big 과 t00 에 걸친 하드링크."""
    root = os.path.join(d, "root")
    for i in range(8):
        p = os.path.join(root, "t%02d" % i, "x")
        os.makedirs(p)
        for f in range(5):
            with open(os.path.join(p, "f%d" % f), "w") as fh:
                fh.write("a" * 10)
    big = os.path.join(root, "big")
    os.makedirs(big)
    for f in range(big_files):
        with open(os.path.join(big, "f%05d" % f), "w") as fh:
            fh.write("b" * 20)
    for k in range(3):
        p = os.path.join(big, "sub%d" % k)
        os.makedirs(p)
        with open(os.path.join(p, "g"), "w") as fh:
            fh.write("c" * 30)
    os.link(os.path.join(big, "f00000"), os.path.join(root, "t00", "x", "lnk"))
    return root, big


def _tot(r):
    return (r["total_bytes"], r["total_files"], r["total_dirs"], r["error_count"], r["excluded_dirs"])


def check_a_engine_skip() -> None:
    d = tempfile.mkdtemp(prefix="iu201a_")
    try:
        root, big = _tree(d)
        want = pscan.parallel_scan(root, processes=2, size_mode="apparent", exclude=[big])      # 처음부터 제외
        full = pscan.parallel_scan(root, processes=2, size_mode="apparent")
        assert full["total_files"] > want["total_files"] + 1000 and full["skipped"] == []
        with _SlowBig(0.002):                                                                   # big 은 약 2.4초
            for label, kw in (("serial", {}), ("threaded", {"threads_per_proc": 2})):
                ctl = _Ctl()
                threading.Timer(0.8, ctl.push, args=(big,)).start()
                t0 = time.time()
                r = pscan.parallel_scan(root, processes=2, size_mode="apparent", skip_ctl=ctl, **kw)
                assert _tot(r) == _tot(want), (label, _tot(r), _tot(want))                      # A1 처음부터 제외한 것과 같다
                assert r["skipped"] == [{"path": big, "reason": "manual", "direct": False}], (label, r["skipped"])
                assert [big, big] in r["excluded_paths"] and time.time() - t0 < 2.3, (label, time.time() - t0)
            r = pscan.parallel_scan(root, processes=2, size_mode="apparent", skip_ctl=_Ctl(), skip_dir_secs=0.7)
            assert _tot(r) == _tot(want) and r["skipped"] == [{"path": big, "reason": "timeout", "direct": False}], r["skipped"]  # A2
            # A3 아직 열지 않은 폴더(시작하자마자 요청) — 열지 않는다. 스캔 경로 밖·루트 자신 요청은 무시.
            ctl = _Ctl()
            for p in (big, root, "/etc", os.path.join(d, "elsewhere")):
                ctl.push(p)
            r = pscan.parallel_scan(root, processes=1, size_mode="apparent", skip_ctl=ctl)
            assert _tot(r) == _tot(want) and [x["path"] for x in r["skipped"]] == [big], r["skipped"]
        # A4 직속 파일만 세는 단위(펼친 부모)를 건너뛰면 '직속 파일만'으로 남는다 — 하위는 따로 단위
        with _SlowBig(0.002):
            t = pscan._scan_shallow(big, "apparent", 0.0, {"dir_secs": 0.4})
        assert t[1:5] == (0, 0, 0, 0) and t[11] == [(big, "timeout:direct")], (t[1:5], t[11])
        # A5 건너뛴 폴더에서 처음 본 하드링크는 없던 일로(다른 링크가 용량을 갖는다) — rollback
        hl = pscan._HardLinks()

        class _St:
            def __init__(self, ino, nlink=2):
                self.st_dev, self.st_ino, self.st_nlink = 1, ino, nlink
        assert hl.bytes_for(_St(1), 10) == 10
        hl.begin()
        assert hl.bytes_for(_St(2), 20) == 20 and hl.bytes_for(_St(1), 10) == 0
        hl.rollback()
        assert list(hl.seen.keys()) == [(1, 1)] and hl.seen[(1, 1)][1] == 1 and hl.bytes_for(_St(2), 20) == 20
        # A6 건너뛰기를 쓰지 않으면(통로 없음) 결과는 예전과 같다
        assert _tot(pscan.parallel_scan(root, processes=2, size_mode="apparent", skip_ctl=_Ctl())) == _tot(full)
    finally:
        os.scandir = _REAL_SCANDIR
        shutil.rmtree(d, ignore_errors=True)
    print("[A1~A6] OK  엔진 — 읽던 폴더를 건너뛰면 처음부터 제외한 것과 같은 합계(직렬·스레드·시간 제한)·안 연 폴더·직속 파일만·하드링크")


def check_b_split_cap() -> None:
    d = tempfile.mkdtemp(prefix="iu201b_")
    lim = pscan.SPLIT_LIST_MAX
    try:
        root, big = _tree(d, big_files=900)
        plain = pscan.parallel_scan(root, processes=2, size_mode="apparent", spill_secs=0)
        dirs = [os.path.join(root, n) for n in sorted(os.listdir(root))]
        pscan.SPLIT_LIST_MAX = 100                       # big(항목 903개)은 상한을 넘는다
        plan = pscan._split_units(dirs, 8)
        byp = {p: rec for p, _top, rec in plan}
        assert byp[big] is True and not any(p.startswith(big + "/") for p in byp), [p for p in byp if "big" in p]   # B1 펼치지 않음
        assert byp[os.path.join(root, "t00")] is False and byp[os.path.join(root, "t00", "x")] is True               # 작은 폴더는 예전처럼
        r = pscan.parallel_scan(root, processes=2, size_mode="apparent", spill_secs=0)
        assert _tot(r) == _tot(plain)                                                           # B2 합계는 그대로
        pscan.SPLIT_LIST_MAX = lim
        calls = []

        def _count(p="."):
            calls.append(str(p))
            return _REAL_SCANDIR(p)
        os.scandir = _count
        try:
            pscan.SPLIT_LIST_SECS, _s = 0.0, pscan.SPLIT_LIST_SECS     # 시간 상한: 256항목마다 보므로 큰 폴더만 걸린다
            plan = pscan._split_units(dirs, 8)
        finally:
            pscan.SPLIT_LIST_SECS = _s
            os.scandir = _REAL_SCANDIR
        assert {p: rec for p, _t, rec in plan}[big] is True and big in calls                    # B3 시간 상한으로도 펼치지 않음
    finally:
        pscan.SPLIT_LIST_MAX = lim
        os.scandir = _REAL_SCANDIR
        shutil.rmtree(d, ignore_errors=True)
    print("[B1~B3] OK  처음 나누기 — 항목이 많거나 오래 걸리는 폴더는 코디네이터가 끝까지 읽지 않고 워커에게(합계 동일)")


def check_c_resume_drops_excluded_units() -> None:
    d = tempfile.mkdtemp(prefix="iu201c_")
    try:
        root, big = _tree(d, big_files=600)
        want = pscan.parallel_scan(root, processes=2, size_mode="apparent", exclude=[big])
        db = os.path.join(d, "s.db")
        DB.init_db(db)
        ck = {"db": db, "run_id": 1}
        ev = threading.Event()
        with _SlowBig(0.01):                             # big 은 약 6초 — 그 전에 멈춘다(big 단위는 미완료로 남는다)
            threading.Timer(1.0, ev.set).start()
            r1 = pscan.parallel_scan(root, processes=2, size_mode="apparent", checkpoint=ck, stop_event=ev, spill_secs=0)
        assert r1["stopped"]
        c = DB.connect(db)
        pend = [DB.fs_text(x[0]) for x in c.execute("SELECT path FROM pscan_units WHERE state!='done'")]
        c.close()
        assert big in pend, pend
        calls = []

        def _count(p="."):
            calls.append(str(p))
            return _REAL_SCANDIR(p)
        os.scandir = _count
        try:   # 재개하면서 big 을 제외 규칙에 넣는다 — 단위의 루트가 규칙에 들면 훑지 않는다(같은 폴더에서 또 멈추지 않게)
            r2 = pscan.parallel_scan(root, processes=2, size_mode="apparent", checkpoint=ck, exclude=[big], spill_secs=0)
        finally:
            os.scandir = _REAL_SCANDIR
        assert r2["resumed"] and not r2["stopped"] and _tot(r2) == _tot(want), (_tot(r2), _tot(want))   # C1
        assert big not in calls and not any(p.startswith(big + "/") for p in calls), [p for p in calls if "big" in p]   # C2 열지도 않음
        assert [big, big] in r2["excluded_paths"]
        c = DB.connect(db)
        assert c.execute("SELECT COUNT(*) FROM pscan_units WHERE state!='done'").fetchone()[0] == 0     # 미완료로 남지 않는다
        assert c.execute("SELECT COUNT(*) FROM excluded_paths WHERE path=?", (DB.db_text(big),)).fetchone()[0] == 1
        c.close()
    finally:
        os.scandir = _REAL_SCANDIR
        shutil.rmtree(d, ignore_errors=True)
    print("[C1~C2] OK  재개 — 멈춘 뒤 제외 규칙에 든 단위는 다시 훑지 않는다(합계는 처음부터 제외한 것과 같다)")


def check_d_server() -> None:
    assert ST.sanitize({"skip_dir_minutes": "30"})["skip_dir_minutes"] == 30 and ST.DEFAULTS["skip_dir_minutes"] == 0
    assert ST.sanitize({"skip_dir_minutes": -5})["skip_dir_minutes"] == 0
    d = tempfile.mkdtemp(prefix="iu201d_")
    try:
        root, big = _tree(d)
        data = os.path.join(d, "edge")
        ctl = SV.ScanController(data)
        assert ctl._skip_dir_secs() == 0.0

        def wait(t=120):
            t0 = time.time()
            while ctl.running_ids() and time.time() - t0 < t:
                time.sleep(0.05)

        def row(sid):
            mc = DB.connect(M.manager_db_path(data))
            try:
                return dict(M.get_scan(mc, sid))
            finally:
                mc.close()
        base = ctl.start_scan(root, engine="pscan", size_mode="apparent", exclude=[big])
        wait()
        want = (row(base["scan_id"])["total_files"], row(base["scan_id"])["scanned_bytes"])

        def check(sid, reason, forced):
            r = row(sid)
            assert r["status"] == "done" and (r["total_files"], r["scanned_bytes"]) == want, (r["status"], r["total_files"], want)
            sk = json.loads(r["skipped"])
            assert [(x["path"], x["reason"], bool(x.get("forced"))) for x in sk] == [(big, reason, forced)], sk
            assert json.loads(r["opt_exclude"]) == [big] and r["excluded_dirs"] == 1, (r["opt_exclude"], r["excluded_dirs"])
        with _SlowBig(0.003):                            # big 은 약 3.6초
            a = ctl.start_scan(root, engine="pscan", size_mode="apparent", exclude=[])           # D1 요청
            time.sleep(0.8)
            assert not ctl.skip_dir(a["scan_id"], root)["ok"] and not ctl.skip_dir(a["scan_id"], "/etc")["ok"]
            assert not ctl.skip_dir(a["scan_id"], "")["ok"] and not ctl.skip_dir(99999, big)["ok"]
            res = ctl.skip_dir(a["scan_id"], big)
            assert res["ok"] and res["forced"] is False and res["path"] == big, res
            wait()
            check(a["scan_id"], "manual", False)
            b = ctl.start_scan(root, engine="pscan", size_mode="apparent", exclude=[])           # D2 강제(중지 → 제외 → 재개)
            time.sleep(0.8)
            res = ctl.skip_dir(b["scan_id"], big, force=True)
            assert res["ok"] and res["forced"] is True, res
            assert "이미" in ctl.skip_dir(b["scan_id"], big, force=True).get("reason", "이미")
            time.sleep(1.0)
            wait()
            time.sleep(0.5)
            wait()
            check(b["scan_id"], "manual", True)
            ctl._skip_dir_secs = lambda: 0.9             # D3 자동(시간 제한) — 느리지만 살아 있는 폴더는 워커가 스스로
            c = ctl.start_scan(root, engine="pscan", size_mode="apparent", exclude=[])
            wait()
            check(c["scan_id"], "timeout", False)
        with _SlowBig(hang=True):                        # D4 응답 없음(워커가 폴더를 여는 순간 멈춤) → 감지해 강제로
            ctl._skip_dir_secs = lambda: 1.5
            h = ctl.start_scan(root, engine="pscan", size_mode="apparent", exclude=[])
            t0 = time.time()
            while time.time() - t0 < 60:
                r = row(h["scan_id"])
                if r["status"] == "done" and not ctl.running_ids():
                    break
                time.sleep(0.2)
            check(h["scan_id"], "hang", True)
        ctl._skip_dir_secs = lambda: 0.0
        f = ctl.start_scan(root, engine="threads", size_mode="apparent", exclude=[])             # D5 자세히 스캔은 안내
        rr = ctl.skip_dir(f["scan_id"], big)
        wait()
        assert rr["ok"] is False and "빠른 병렬 스캔에서만" in rr["reason"]
        # D6 건너뛴 폴더를 따로 스캔하면 저장소 합계에 더해진다(제외한 폴더와 같은 흐름)
        g = ctl.start_scan(root, engine="pscan", size_mode="apparent", exclude=[big])            # 이 루트의 최신 = big 을 뺀 스캔
        wait()
        s2 = ctl.start_scan(big, engine="pscan", size_mode="apparent", exclude=[big], excluded_folder=True)
        assert s2["ok"], s2
        wait()
        mc = DB.connect(M.manager_db_path(data))
        try:
            ov = M.overall_capacity(mc)
            rows = {r["root_path"]: r for r in ov["roots"]}
            assert rows[big]["excluded_from"] == root and rows[big]["capacity_files"] > 1000, rows[big]
            assert ov["total_capacity_files"] == rows[root]["capacity_files"] + rows[big]["capacity_files"]
            assert rows[root]["skipped"] == [] and isinstance(rows[big]["skipped"], list)
        finally:
            mc.close()
        assert row(g["scan_id"])["skipped"] is None
    finally:
        os.scandir = _REAL_SCANDIR
        shutil.rmtree(d, ignore_errors=True)
    print("[D1~D6] OK  서버 — 요청·강제·자동(시간 제한)·응답 없음 감지, 기록(skipped·제외 규칙), 거절 조건, 따로 스캔하면 합계에 더함")


def check_e_api_ui() -> None:
    d = tempfile.mkdtemp(prefix="iu201e_")
    try:
        root, big = _tree(d)
        httpd = SV.serve(os.path.join(d, "data"), host="127.0.0.1", port=0, enable_scan=True)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        base = "http://127.0.0.1:%d" % httpd.server_address[1]
        ctl = httpd.RequestHandlerClass.controller

        def post(path, body):
            h = {"Content-Type": "application/json", "X-Requested-With": "isilon-usage"}
            try:
                r = urllib.request.urlopen(urllib.request.Request(base + path, data=json.dumps(body).encode(), headers=h))
                return r.status, json.loads(r.read().decode())
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read().decode())

        def get(path):
            return json.loads(urllib.request.urlopen(base + path).read().decode())
        try:
            assert post("/api/scan/skip", {"scan_id": "x", "path": big})[0] == 400              # E1 입력 검사
            assert post("/api/scan/skip", {"scan_id": 12345, "path": big})[0] == 400
            with _SlowBig(0.003):
                code, j = post("/api/scan/start", {"path": root, "engine": "pscan", "size_mode": "apparent"})
                assert code == 200 and j["ok"], j
                sid = j["scan_id"]
                time.sleep(0.8)
                code, j = post("/api/scan/skip", {"scan_id": sid, "path": big})
                assert code == 200 and j["ok"] and j["forced"] is False, j
                t0 = time.time()
                while ctl.running_ids() and time.time() - t0 < 60:
                    time.sleep(0.05)
            sc = get("/api/scans")
            rt = sc["overall"]["roots"][0]
            assert [(x["path"], x["reason"]) for x in rt["skipped"]] == [(big, "manual")], rt["skipped"]   # E2 개요에 실림
            ex = get("/api/excluded?scan=%d" % sid)
            assert [x["path"] for x in ex["paths"]] == [big] and ex["skipped"][0]["path"] == big and ex["rules"] == [big], ex
        finally:
            httpd.shutdown()
            httpd.server_close()
    finally:
        os.scandir = _REAL_SCANDIR
        shutil.rmtree(d, ignore_errors=True)
    dh = _read("dashboard.html")
    for s in ('id="setSkipMin"', "skip_dir_minutes: $(\"setSkipMin\")", "function skipBtnHtml(r)", "function skippedLine(r)",
              'fetch("/api/scan/skip"', "data-skipdir=", "응답 없음 — 강제로 건너뛰기", "스캔 중 건너뜀", "${skippedLine(r)}",
              "(isPs && r.current_dir) ? skipBtnHtml(r)"):
        assert s in dh, s                                                                       # E3 화면
    src = _read("server.py")
    assert 'self.skip_dir(scan_id, w["dir"], force=True, reason="hang")' in src and "skip_ctl=skip_ctl, skip_dir_secs=dir_secs" in src
    ps = _read("pscan.py")
    assert "_report_dir(path, files, total_bytes, d)" in ps and "hb = _t + 0.5" in ps           # 지금 여는 폴더·0.5초마다 확인
    print("[E1~E3] OK  API(/api/scan/skip·개요·제외 목록)·설정·화면(건너뛰기 버튼·강제·건너뛴 폴더 표시)")


SECTIONS = [check_a_engine_skip, check_b_split_cap, check_c_resume_drops_excluded_units, check_d_server, check_e_api_ui]


def main() -> int:
    for fn in SECTIONS:
        fn()
    print("모든 테스트 통과 ✅")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
