"""2.0.1 회귀 테스트 — 스캔 중 건너뛰기(사용자 요청: 한 폴더가 너무 커서 오래 걸리거나 멈췄을 때 그 폴더를 건너뛴다).

  A. 엔진: 목록을 읽던 폴더를 건너뛰면 그 폴더에서 센 값·하위·하드링크를 모두 버린다 → 합계가 '처음부터 그 폴더를 제외한
     스캔'과 같다(직렬·스레드판·시간 제한 자동). 아직 열지 않은 폴더·기다리는 단위도 건너뛴다. 스캔 경로 밖 요청은 무시.
  B. 처음 작업을 나눌 때 코디네이터가 거대 폴더의 목록을 끝까지 읽지 않는다(항목 수·시간 상한 — 워커에게 맡긴다).
  C. 재개: 멈춘 뒤 제외 규칙에 든 단위는 다시 훑지 않는다(강제 건너뛰기 = 중지 → 규칙 추가 → 재개의 바탕).
  D. 서버: 요청(skip_dir)·강제·자동(시간 제한)·응답 없음 감지, 기록(skipped·opt_exclude), 거절 조건,
     건너뛴 폴더를 따로 스캔하면 저장소 합계에 더해진다.
  E. API·설정·화면.
  F. 리뷰 반영: 이름에 * ? [ 가 든 폴더(규칙이 글자 그대로 맞아야 한다), 이미 목록을 다 읽은 폴더는 건너뛰지 않음
     (하위만 빠져 일부만 세어지지 않게), 건너뛴 사실을 단위가 끝나기 전에 기록, 워커별 '지금 연 폴더', 동시에 도는
     스캔끼리 섞이지 않음, 사용자가 멈춘 스캔을 강제 건너뛰기가 되살리지 않음.
  G. 2차 리뷰 반영: 비 UTF-8 이름의 폴더도 기록된다, '노는 프로세스' 신호가 스캔별로 묶인다, 응답 없는 워커의 폴더를
     먼저 보인다, 서버 종료 중에는 되살리지 않는다, 직속 파일만 세는 단위를 강제로 건너뛰면 직속 파일만 빠진다,
     단위가 예외로 끝나도 워커 칸이 비워진다, 칸을 쓰는 순간에 읽어도 값이 섞이지 않는다(CI 에서 발견).
  H. 글꼴(사용자 요청: The.DVC 가 쓰는 글꼴로): Pretendard 원본 파일(고치지 않음)과 라이선스 전문이 패키지에 있고,
     엣지·포탈이 직접 내려주며(외부 사이트 없음), 포탈→엣지 번들·릴리스 압축본·업그레이드 설치에 모두 실린다.
     목록에 없는 주소는 내려주지 않는다.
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

    def __init__(self, lat=0.002, hang=False, names=("big",)):
        self.lat, self.hang, self.names = lat, hang, tuple(names)

    def __enter__(self):
        lat, hang, names = self.lat, self.hang, self.names

        class _It:
            def __init__(self, p):
                self._big = os.path.basename(str(p).rstrip("/")) in names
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


def _wait_force_skip(sid, t=180) -> None:
    """강제 건너뛰기(멈춤 → 제외 규칙 기록 → 재개) 스레드가 끝날 때까지 기다린다. 그 사이 잠깐 ‘도는 스캔 없음’이 되어,
    running_ids() 만 보면 느린 CI 에서 재개 전에 판정한다(2.20.5 CI 에서 한 번: discovering · 0 —
    재개를 0.6초 늦추면 매번 재현). 강제가 아니면 그런 스레드가 없어 바로 돌아온다."""
    t0 = time.time()
    while time.time() - t0 < t and any(th.name == "skip-%d" % sid and th.is_alive() for th in threading.enumerate()):
        time.sleep(0.05)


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
            if str(p) == big:
                time.sleep(0.6)                          # 목록이 늦게 오는 폴더(응답이 느린 저장소)를 흉내 낸다
            return _REAL_SCANDIR(p)
        os.scandir = _count
        try:
            # 시간 상한: 엿보는 스레드가 상한 안에 다 읽지 못한 폴더는 펼치지 않는다. 예전에는 상한을 0초로 두고 ‘큰 폴더는 못 읽는다’고
            # 기대했는데, 그것은 스레드가 도는 차례에 기댄 것이었다 — 프로세서가 꽉 찬 서버에서는 본 스레드가 밀리는 사이에 엿보는
            # 스레드가 큰 폴더도 다 읽어(=상한 안에 읽음) 펼쳤다(옳은 동작). 큰 폴더의 목록을 실제로 느리게 해서 본다(2.16.1 부하 시험)
            pscan.SPLIT_LIST_SECS, _s = 0.05, pscan.SPLIT_LIST_SECS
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
            again = ctl.skip_dir(b["scan_id"], big, force=True)          # 처리 중(또는 이미 멈추는 중·끝남)이면 거절
            assert again["ok"] is False and any(k in again["reason"] for k in ("이미", "멈추는 중", "실행 중인 스캔이 아닙니다")), again
            time.sleep(1.0)
            _wait_force_skip(b["scan_id"])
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
    assert 'self.skip_dir(scan_id, sl["dir"], force=True, reason="hang")' in src and "skip_ctl=skip_ctl, skip_dir_secs=dir_secs" in src
    assert "if dir_secs and tpp == 1:" in src                       # 스레드가 여럿이면 어느 폴더인지 확실하지 않다 — 감지 안 함
    ps = _read("pscan.py")
    assert "sk.enter(d)" in ps and "hb = _t + 0.5" in ps            # 지금 여는 폴더(워커 칸)·0.5초마다 확인
    assert "current_stale_secs" in dh and "const stuck = stale > 15;" in dh                     # 강제 버튼은 서버가 잰 값으로
    print("[E1~E3] OK  API(/api/scan/skip·개요·제외 목록)·설정·화면(건너뛰기 버튼·강제·건너뛴 폴더 표시)")


def check_f_review() -> None:
    from isilon_usage import excludes as E
    # F1 글자 그대로 맞는 규칙
    for name in ("a[1]", "proj*", "q?x", "plain"):
        p = "/data/" + name
        m = E.Matcher([E.literal_path_rule(p)])
        assert m.which(p) is not None and m.which_under("/data", p + "/sub") is not None, name
        assert not any(m.which(x) for x in ("/data/a1", "/data/projB", "/data/qzx", "/data/plainX")), name
    d = tempfile.mkdtemp(prefix="iu201f_")
    try:
        root = os.path.join(d, "root")
        odd = os.path.join(root, "b[1]*g")              # 감싸지 않으면 패턴 — 자기 자신엔 안 맞고 'b1xg' 에 맞는다
        sib = os.path.join(root, "b1xg")
        for p, n in ((odd, 900), (sib, 30)):
            os.makedirs(p)
            for f in range(n):
                with open(os.path.join(p, "f%04d" % f), "w") as fh:
                    fh.write("z" * 10)
        for i in range(8):
            p = os.path.join(root, "t%02d" % i)
            os.makedirs(p)
            with open(os.path.join(p, "f"), "w") as fh:
                fh.write("a")
        data = os.path.join(d, "edge")
        ctl = SV.ScanController(data)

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
        rule = E.literal_path_rule(odd)
        base = ctl.start_scan(root, engine="pscan", size_mode="apparent", exclude=[rule])
        wait()
        want = (row(base["scan_id"])["total_files"], row(base["scan_id"])["scanned_bytes"])
        assert want[0] == 38, want                      # 형제 b1xg(30) + t(8) 는 센다
        with _SlowBig(0.003, names=("b[1]*g",)):
            for force in (False, True):
                a = ctl.start_scan(root, engine="pscan", size_mode="apparent", exclude=[])
                time.sleep(0.8)
                assert ctl.skip_dir(a["scan_id"], odd, force=force)["ok"]
                time.sleep(1.0)
                _wait_force_skip(a["scan_id"])
                wait()
                time.sleep(0.4)
                wait()
                r = row(a["scan_id"])
                assert r["status"] == "done" and (r["total_files"], r["scanned_bytes"]) == want, (force, r["status"], r["total_files"])
                assert json.loads(r["opt_exclude"]) == [rule], (force, r["opt_exclude"])       # 감싼 규칙
                assert [x["path"] for x in json.loads(r["skipped"])] == [odd]
    finally:
        os.scandir = _REAL_SCANDIR
        shutil.rmtree(d, ignore_errors=True)
    # F2 이미 목록을 다 읽은 폴더(지금은 그 하위를 훑는 중)는 건너뛰지 않는다 · F3 건너뛴 사실은 단위가 끝나기 전에 알린다
    # · F4 워커 칸이 '지금 연 폴더'를 가리킨다
    d = tempfile.mkdtemp(prefix="iu201f2_")
    try:
        root = os.path.join(d, "root")
        par = os.path.join(root, "p")                   # p 는 금방 읽힌다 — 그 아래 big·big2 가 차례로 느리다
        for nm in ("big", "big2"):
            os.makedirs(os.path.join(par, nm))
            for f in range(700):
                with open(os.path.join(par, nm, "f%04d" % f), "w") as fh:
                    fh.write("y" * 10)
        with open(os.path.join(par, "direct"), "w") as fh:
            fh.write("d" * 99)
        for i in range(4):
            os.makedirs(os.path.join(root, "t%d" % i))
        ctl2 = _Ctl()
        state = {"asked": None, "t_skip_seen": None, "slot_dirs": set()}

        def prog(p):
            for sl in p.get("slots") or []:
                state["slot_dirs"].add(sl["dir"])
                if state["asked"] is None and os.path.basename(sl["dir"]) in ("big", "big2") and sl["in_secs"] > 0.3:
                    ctl2.push(par)                      # 이미 읽은 상위 폴더 — 효과가 없어야 한다
                    state["asked"] = sl["dir"]
                    threading.Timer(0.6, ctl2.push, args=(sl["dir"],)).start()   # 0.6초 뒤 지금 읽는 폴더를 건너뛴다
            if p.get("skipped") and state["t_skip_seen"] is None:
                state["t_skip_seen"] = time.time()
                state["skipped_then"] = [x["path"] for x in p["skipped"]]
        # 각각 약 5.6초 — 요청이 닿기까지(관찰 최대 0.8초 + 타이머 0.6초 + 코디네이터 전달·워커 확인 각 최대 0.5초)보다
        # 넉넉히 길어야 한다. 예전 2.1초는 느린 CI 에서 그 폴더가 먼저 끝나 건너뛸 것이 없었다(2.0.1 CI 실패).
        with _SlowBig(0.008, names=("big", "big2")):
            r = pscan.parallel_scan(root, processes=1, size_mode="apparent", skip_ctl=ctl2, on_progress=prog, spill_secs=0)
        t_end = time.time()
        first = state["asked"]
        assert first and os.path.basename(first) in ("big", "big2"), state
        assert [x["path"] for x in r["skipped"]] == [first], r["skipped"]                       # F2 상위 p 요청은 효과 없음
        want2 = pscan.parallel_scan(root, processes=1, size_mode="apparent", exclude=[first])
        assert _tot(r) == _tot(want2) and r["total_files"] == 701, (_tot(r), _tot(want2))       # p 의 직속 파일·다른 폴더는 센다
        assert state["t_skip_seen"] and t_end - state["t_skip_seen"] > 1.0, (t_end, state["t_skip_seen"])   # F3 단위가 끝나기 전
        assert state["skipped_then"] == [first]
        assert first in state["slot_dirs"] and all(x == root or x.startswith(root + "/") for x in state["slot_dirs"])   # F4
    finally:
        os.scandir = _REAL_SCANDIR
        shutil.rmtree(d, ignore_errors=True)
    # F5 동시에 도는 두 스캔 — 건너뛰기 요청·워커 칸이 섞이지 않는다
    d = tempfile.mkdtemp(prefix="iu201f5_")
    try:
        roots, bigs = [], []
        for k in ("A", "B"):
            rt = os.path.join(d, k)
            os.makedirs(os.path.join(rt, "big"))
            for f in range(600):
                with open(os.path.join(rt, "big", "f%04d" % f), "w") as fh:
                    fh.write("q" * 10)
            for i in range(4):
                os.makedirs(os.path.join(rt, "t%d" % i))
            roots.append(rt)
            bigs.append(os.path.join(rt, "big"))
        ctls, out = [_Ctl(), _Ctl()], [None, None]

        def run(i):
            out[i] = pscan.parallel_scan(roots[i], processes=2, size_mode="apparent", skip_ctl=ctls[i], spill_secs=0)
        with _SlowBig(0.003):                           # 각 big 약 1.8초
            ths = [threading.Thread(target=run, args=(i,)) for i in (0, 1)]
            ths[0].start()
            time.sleep(0.3)
            ths[1].start()
            time.sleep(0.5)
            ctls[0].push(bigs[0])                       # A 만 건너뛴다
            for t in ths:
                t.join()
        assert [x["path"] for x in out[0]["skipped"]] == [bigs[0]] and out[0]["total_files"] == 0, out[0]["skipped"]
        assert out[1]["skipped"] == [] and out[1]["total_files"] == 600, (out[1]["skipped"], out[1]["total_files"])
        assert pscan._SKIP_REG == {}                    # 끝나면 등록부에서 빠진다
    finally:
        os.scandir = _REAL_SCANDIR
        shutil.rmtree(d, ignore_errors=True)
    # F6 강제 건너뛰기 도중 사용자가 멈추면 되살리지 않는다 · 멈추는 중인 스캔은 요청을 받지 않는다 · 처리 표시는 풀린다
    d = tempfile.mkdtemp(prefix="iu201f6_")
    try:
        root, big = _tree(d)
        data = os.path.join(d, "edge")
        ctl = SV.ScanController(data)
        with _SlowBig(0.003):
            a = ctl.start_scan(root, engine="pscan", size_mode="apparent", exclude=[])
            time.sleep(0.8)
            with ctl._lock:
                rec = ctl._scans[a["scan_id"]]
            assert ctl.skip_dir(a["scan_id"], big, force=True)["ok"]
            ctl.stop_scan(a["scan_id"])                 # 사용자가 멈춤
            rej = ctl.skip_dir(a["scan_id"], big)
            assert rej["ok"] is False, rej
            t0 = time.time()
            while (ctl.running_ids() or rec.get("forcing")) and time.time() - t0 < 60:
                time.sleep(0.1)
            time.sleep(1.0)
        mc = DB.connect(M.manager_db_path(data))
        try:
            st = dict(M.get_scan(mc, a["scan_id"]))["status"]
        finally:
            mc.close()
        assert st == "paused" and not ctl.running_ids() and rec.get("forcing") is False, (st, ctl.running_ids(), rec.get("forcing"))
    finally:
        os.scandir = _REAL_SCANDIR
        shutil.rmtree(d, ignore_errors=True)
    print("[F1~F6] OK  리뷰 반영 — 특수문자 폴더명·이미 읽은 폴더는 건너뛰지 않음·즉시 기록·워커 칸·동시 스캔 분리·사용자 중지 존중")


def check_g_review2() -> None:
    import multiprocessing
    # G1 비 UTF-8 이름(EUC-KR 등) 폴더를 건너뛰어도 기록·규칙이 저장된다(대리 문자 때문에 DB 저장이 실패했다)
    d = tempfile.mkdtemp(prefix="iu201g_")
    try:
        root = os.path.join(d, "root")
        name = os.fsdecode(b"big_\xc7\xd1\xb1\xdb")
        odd = os.path.join(root, name)
        os.makedirs(os.fsencode(odd))
        for f in range(900):
            with open(os.fsencode(os.path.join(odd, "f%04d" % f)), "w") as fh:
                fh.write("k" * 10)
        for i in range(8):
            p = os.path.join(root, "t%02d" % i)
            os.makedirs(p)
            with open(os.path.join(p, "f"), "w") as fh:
                fh.write("a")
        data = os.path.join(d, "edge")
        ctl = SV.ScanController(data)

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
        with _SlowBig(0.003, names=(name,)):
            for force in (False, True):
                a = ctl.start_scan(root, engine="pscan", size_mode="apparent", exclude=[])
                time.sleep(0.8)
                assert ctl.skip_dir(a["scan_id"], odd, force=force)["ok"]
                time.sleep(1.0)
                _wait_force_skip(a["scan_id"])
                wait()
                time.sleep(0.4)
                wait()
                r = row(a["scan_id"])
                assert r["status"] == "done" and r["total_files"] == 8, (force, r["status"], r["total_files"])
                assert [x["path"] for x in json.loads(r["skipped"])] == [odd], (force, r["skipped"])
                assert json.loads(r["opt_exclude"]) == [odd], (force, r["opt_exclude"])
    finally:
        os.scandir = _REAL_SCANDIR
        shutil.rmtree(d, ignore_errors=True)
    # G2 작업 분배 칸(2.4.0 — 예전 '노는 프로세스' 신호)도 스캔별 등록부에 들어간다(다시 나누기를 쓰는 스캔)
    d = tempfile.mkdtemp(prefix="iu201g2_")
    try:
        root, big = _tree(d, big_files=50)
        seen = []
        pscan.parallel_scan(root, processes=2, size_mode="apparent",
                            on_progress=lambda p: seen.extend("useq" in v and "ask" in v and "q" in v
                                                              for v in pscan._SKIP_REG.values()))
        assert seen and all(seen), seen
        assert pscan._SKIP_REG == {}
        # G5 직속 파일만 세는 단위를 강제로 건너뛴 경우 — 재개가 그 단위(직속 파일)만 빼고 하위 폴더 단위는 훑는다
        full = pscan.parallel_scan(root, processes=8, size_mode="apparent", spill_secs=0)
        dirs = [os.path.join(root, n) for n in sorted(os.listdir(root))]
        plan = pscan._split_units(dirs, 8)              # 프로세스 8개 기준 — big 은 펼친 부모(직속 파일만) + 하위 단위
        byp = {p_: rec for p_, _t, rec in plan}
        assert byp[big] is False and byp[os.path.join(big, "sub0")] is True, byp

        def fresh(name):
            """모든 단위가 미완료인 저장분(중지 직후 상태)을 만든다."""
            db_ = os.path.join(d, name)
            DB.init_db(db_)
            ck_ = pscan._Checkpoint({"db": db_, "run_id": 1})
            ck_.init(os.stat(root).st_size, 0, 0, 0, set(), plan)
            ck_.close()
            return {"db": db_, "run_id": 1}
        base = pscan.parallel_scan(root, processes=8, size_mode="apparent", checkpoint=fresh("b.db"), spill_secs=0)
        assert base["resumed"] and _tot(base) == _tot(full), (_tot(base), _tot(full))          # 만든 저장분이 전체 스캔과 같다
        r1 = pscan.parallel_scan(root, processes=8, size_mode="apparent", checkpoint=fresh("s.db"), spill_secs=0,
                                 skip_direct=[big])
        assert r1["resumed"] and r1["skipped"] == [{"path": big, "reason": "hang", "direct": True}], r1["skipped"]
        # 직속 파일 50개와 big 자신만 빠진다(하드링크 f00000 의 용량은 다른 링크가 갖는다) — 하위 sub0~2 는 센다
        assert r1["total_files"] == full["total_files"] - 50 and r1["total_dirs"] == full["total_dirs"] - 1, (
            r1["total_files"], full["total_files"], r1["total_dirs"], full["total_dirs"])
        slots = []
        with _SlowBig(0.02):                            # 직속 파일만 세는 단위가 big 을 읽는 동안 칸에 direct 로 보인다
            pscan.parallel_scan(root, processes=8, size_mode="apparent", checkpoint=fresh("t.db"), spill_secs=0,
                                on_progress=lambda p: slots.extend(p.get("slots") or []))
        assert any(x["dir"] == big and x["direct"] is True for x in slots), [x for x in slots if x["dir"] == big][:3]
        # '직속'으로 보이는 칸은 펼친 부모(직속 파일만 세는 단위)뿐이다. big 말고 tNN 도 펼친 부모라, 그 단위가 도는
        # 0.2ms 남짓 사이에 보고가 걸리면 tNN 이 직속으로 보이는 게 맞다 — 예전 검사('big 만')는 그때마다 실패했다
        # (2.1.0 작업 중 측정: 변경 전 코드 10번 중 2번, 변경 후 10번 중 3번 — 제품 결함이 아니라 검사의 전제가 틀렸다).
        shallow = {p_ for p_, _t, rec_ in plan if rec_ is False}
        assert big in shallow and all(x["dir"] in shallow for x in slots if x["direct"]), (
            [x for x in slots if x["direct"] and x["dir"] not in shallow][:3])
    finally:
        os.scandir = _REAL_SCANDIR
        shutil.rmtree(d, ignore_errors=True)
    # G7 칸을 쓰는 순간에 읽어도 값이 섞이지 않는다 — 길이가 같은 두 경로(직속 여부가 다름)를 다른 프로세스가 번갈아 쓴다.
    # 예전 코드는 길이만 견줘 '옛 경로 + 새 직속 표시'를 한 묶음으로 돌려줬다(G5 의 CI 실패 원인).
    ctx7 = multiprocessing.get_context("fork")
    sh7 = pscan._skip_shared(ctx7, 1)
    sh7["pids"][0] = 1
    stop7 = ctx7.Event()

    def _writer7():
        while not stop7.is_set():
            pscan._slot_write(sh7, 0, b"/r/big", True)
            pscan._slot_write(sh7, 0, b"/r/t00", False)
            pscan._slot_write(sh7, 0, None)
    w7 = ctx7.Process(target=_writer7)
    w7.start()
    try:
        seen7, bad7, t7 = set(), [], time.time()
        while time.time() - t7 < 1.5:
            for x in pscan._slots_snapshot(sh7):
                seen7.add(x["dir"])
                if (x["dir"] == "/r/big") != x["direct"] or x["in_secs"] > 1.0:
                    bad7.append(x)
    finally:
        stop7.set()
        w7.join(10)
    assert not bad7, bad7[:3]
    assert seen7 == {"/r/big", "/r/t00"}, seen7
    assert sh7["seq"][0] % 2 == 0                       # 끝나면 짝수(쓰는 중 아님)
    sh7["seq"][0] += 1                                  # 쓰는 중(홀수)인 칸은 읽지 않는다
    assert pscan._slots_snapshot(sh7) == []
    # G6 단위가 예외로 끝나도 워커 칸이 비워진다(남으면 노는 워커가 멈춘 것으로 보인다)
    ctx = multiprocessing.get_context("fork")
    sh = pscan._skip_shared(ctx, 1)
    pscan._SKIP_REG["tok-g6"] = sh
    pscan._MY_SLOT["tok-g6"] = 0
    real_unit = pscan._scan_unit
    try:
        sh["plen"][0] = 5

        def _boom(*a, **k):
            raise RuntimeError("boom")
        pscan._scan_unit = _boom
        try:
            pscan.scan_subtree("/nonexistent", "apparent", 0, 1, True, 0.0, {"skip_token": "tok-g6"})
        except RuntimeError:
            pass
        assert sh["plen"][0] == 0
    finally:
        pscan._scan_unit = real_unit
        pscan._SKIP_REG.pop("tok-g6", None)
        pscan._MY_SLOT.pop("tok-g6", None)
    # G3·G4·G6b (서버 흐름 — 코드로 확인) + stop_all 이 '되살리지 않음' 표시를 남긴다
    src, ps = _read("server.py"), _read("pscan.py")
    assert "_stuck = [x for x in slots if float(x.get(\"stale_secs\") or 0) > 15]" in src
    assert "opt_exclude=json.dumps(rules))" in src and "opt_exclude=json.dumps(rules), skipped=json.dumps(sk))" in src
    assert 'direct = any(sl.get("dir") == path and sl.get("direct") for sl in (rec.get("slots") or []))' in src
    # 공유 칸(작업 분배 포함)은 풀을 만들기 전에 등록한다 — fork 된 워커가 물려받게(2.4.0: '노는 프로세스' 신호 대신)
    assert ps.index("skip_sh = _skip_shared(ctx, procs)") < ps.index("ex = ProcessPoolExecutor(max_workers=procs, mp_context=ctx)")
    assert "_drain()                   # 방금 도착한 '건너뜀' 알림을 받아 둔다" in ps
    d = tempfile.mkdtemp(prefix="iu201g4_")
    try:
        root, big = _tree(d)
        ctl = SV.ScanController(os.path.join(d, "edge"))
        with _SlowBig(0.003):
            a = ctl.start_scan(root, engine="pscan", size_mode="apparent", exclude=[])
            time.sleep(0.5)
            with ctl._lock:
                rec = ctl._scans[a["scan_id"]]
            ctl.stop_all()
            assert rec.get("user_stop") is True and rec["stop"].is_set()
            t0 = time.time()
            while ctl.running_ids() and time.time() - t0 < 60:
                time.sleep(0.05)
    finally:
        os.scandir = _REAL_SCANDIR
        shutil.rmtree(d, ignore_errors=True)
    print("[G1~G7] OK  2차 리뷰 반영 — 비 UTF-8 이름 기록·신호 스캔별 묶음·멈춘 워커 우선 표시·종료 중 되살리지 않음·직속 파일만·칸 정리·칸 읽기 섞임 없음")


# 공식 배포본(npm pretendard 1.3.9 의 dist/web/variable/woff2/PretendardVariable.woff2)과 같은 파일인지 — 2026-12-03 대조.
_FONT_SHA256 = "9599f12fd42fc0bce1cd50b47a0c022e108d7aa64dd0d1bb0ed44f3282d900b4"


def check_h_font() -> None:
    import hashlib
    import io
    import re
    import tarfile
    from isilon_usage import pkgfiles, upgrade
    from isilon_usage.portal import serve_portal, agent_bundle_bytes
    # H1 원본 그대로 + 라이선스 전문(저작권 표시·예약된 글꼴 이름·OFL 1.1)
    with open(os.path.join(HERE, "fonts", "PretendardVariable.woff2"), "rb") as fh:
        font = fh.read()
    assert hashlib.sha256(font).hexdigest() == _FONT_SHA256, "글꼴 파일이 공식 배포본과 다름(고치면 'Pretendard' 이름을 쓸 수 없다)"
    with open(os.path.join(HERE, "fonts", "Pretendard-OFL.txt"), encoding="utf-8") as fh:
        lic = fh.read()
    for must in ("Copyright (c) 2021, Kil Hyung-jin", "Reserved Font Name Pretendard", "SIL OPEN FONT LICENSE Version 1.1"):
        assert must in lic, must
    # H2 테마: 글꼴 선언이 우리 서버 주소만 가리키고(외부 사이트 없음) 본문 글꼴 첫 자리에 온다 — 두 화면에 같은 선언
    css = _read("theme.css")
    face = re.search(r"@font-face\{[^}]*\}", css).group(0)
    assert 'font-family:"Pretendard Variable"' in face and 'url("/fonts/PretendardVariable.woff2?v=1.3.9")' in face
    assert "font-display:swap" in face and "font-weight:45 920" in face
    assert not re.search(r"url\(\s*[\"']?(https?:)?//", css), "테마가 외부 주소를 부른다(폐쇄망에서 안 됨)"
    assert re.search(r'--sans:"Pretendard Variable","Pretendard",', css)
    for page in ("dashboard.html", "portal.html"):
        h = _read(page)
        assert h.count(face) == 1, page
        assert not re.search(r"(href|src)=[\"'](https?:)?//", h), page + ": 외부 주소에서 받는 파일"
    assert 'ctx.font = "600 12px " + _uiFont();' in _read("dashboard.html")          # 캔버스 글자도 같은 글꼴
    # H3 목록(단일 소스)·번들·포장
    ship = pkgfiles.shipped_files()
    assert "fonts/PretendardVariable.woff2" in ship and "fonts/Pretendard-OFL.txt" in ship
    assert "server.py" in ship and "theme.css" in ship and "pkgfiles.py" in ship
    assert pkgfiles.static_file("/fonts/../__init__.py") is None and pkgfiles.static_file("/server.py") is None
    bundle = agent_bundle_bytes()
    names = tarfile.open(fileobj=io.BytesIO(bundle), mode="r:gz").getnames()
    assert "isilon_usage/fonts/PretendardVariable.woff2" in names and "isilon_usage/fonts/Pretendard-OFL.txt" in names
    assert sorted(names) == sorted("isilon_usage/" + r for r in ship)
    with open(os.path.join(REPO, "setup.cfg"), encoding="utf-8") as fh:
        assert "fonts/*.woff2, fonts/*.txt" in fh.read()
    with open(os.path.join(REPO, "tools", "build_synology_spk.py"), encoding="utf-8") as fh:
        assert "mod.shipped_files(PKG_DIR)" in fh.read()
    d = tempfile.mkdtemp(prefix="iu201h_")
    cwd = os.getcwd()
    servers = []
    try:
        # H4 업그레이드 설치: 묶음의 하위 폴더 파일(fonts/…)도 그대로 깔린다
        members = upgrade._tar_members_from_bytes(bundle)
        assert members["fonts/PretendardVariable.woff2"] == font and not upgrade.missing_members(members)
        code = os.path.join(d, "code")
        os.makedirs(code)
        upgrade.apply_package(members, code)
        with open(os.path.join(code, "isilon_usage", "fonts", "PretendardVariable.woff2"), "rb") as fh:
            assert fh.read() == font
        assert os.path.isfile(os.path.join(code, "isilon_usage", "fonts", "Pretendard-OFL.txt"))
        # H5 릴리스 압축본에도 실린다
        sys.path.insert(0, os.path.join(REPO, "tools"))
        import make_release
        out = os.path.join(d, "rel")
        os.makedirs(out)
        made = make_release.build_from(REPO, "9.9.9", out)
        tgz = [p for p in (made if isinstance(made, (list, tuple)) else [made]) if str(p).endswith(".tar.gz")]
        tgz = tgz[0] if tgz else os.path.join(out, "isilon_usage-9.9.9.tar.gz")
        rel_names = tarfile.open(tgz, mode="r:gz").getnames()
        assert "isilon_usage-9.9.9/isilon_usage/fonts/PretendardVariable.woff2" in rel_names
        assert "isilon_usage-9.9.9/isilon_usage/fonts/Pretendard-OFL.txt" in rel_names
        # H6 엣지·포탈이 직접 내려준다(같은 내용·형식·보관 시간), 목록 밖 주소는 404
        os.chdir(d)
        servers.append(SV.serve(os.path.join(d, "edge"), host="127.0.0.1", port=0, enable_scan=False))
        servers.append(serve_portal(os.path.join(d, "hq"), host="127.0.0.1", port=0))
        for h in servers:
            threading.Thread(target=h.serve_forever, daemon=True).start()
            base = "http://127.0.0.1:%d" % h.server_address[1]
            r = urllib.request.urlopen(base + "/fonts/PretendardVariable.woff2?v=1.3.9", timeout=20)
            assert r.status == 200 and r.headers["Content-Type"] == "font/woff2"
            assert "max-age=604800" in r.headers["Cache-Control"] and r.headers["X-Content-Type-Options"] == "nosniff"
            assert r.read() == font
            r = urllib.request.urlopen(base + "/fonts/Pretendard-OFL.txt", timeout=20)
            assert r.status == 200 and r.headers["Content-Type"].startswith("text/plain") and b"SIL OPEN FONT LICENSE" in r.read()
            for bad in ("/fonts/other.woff2", "/fonts/../__init__.py", "/fonts/", "/fonts/..%2fserver.py"):
                try:
                    urllib.request.urlopen(base + bad, timeout=20)
                    raise AssertionError("목록 밖 주소가 열림: " + bad)
                except urllib.error.HTTPError as e:
                    assert e.code in (400, 404), (bad, e.code)
            page = urllib.request.urlopen(base + "/", timeout=20).read().decode("utf-8")
            assert 'url("/fonts/PretendardVariable.woff2?v=1.3.9")' in page
    finally:
        for h in servers:
            h.shutdown()
        os.chdir(cwd)
        shutil.rmtree(d, ignore_errors=True)
    print("[H1~H6] OK  글꼴 — 공식 원본 그대로·라이선스 전문 동봉, 엣지·포탈 직접 제공(외부 주소 없음), 번들·압축본·업그레이드 설치에 포함")


SECTIONS = [check_h_font, check_g_review2, check_f_review, check_a_engine_skip, check_b_split_cap, check_c_resume_drops_excluded_units, check_d_server, check_e_api_ui]


def main() -> int:
    for fn in SECTIONS:
        fn()
    print("모든 테스트 통과 ✅")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
