#!/usr/bin/env python3
"""2.19.0 회귀 — 찾기만: 용량 · 폴더 집계 없이 파일만 빨리 찾고, 찾은 파일을 지운다.

사용자 요청: "디렉터리 사용량, 파일 크기 등등 모든 기능 제외하고 파일만 최대한 빨리 찾는 기능 만들어줘, 찾은 파일 지워야됨".

먼저 잼(개발 서버 · 로컬 디스크): 지금의 찾기는 용량을 세려고 파일마다 stat 한다 — 한 프로세스 고리에서 파일마다 stat 하면
1.204초, 이름을 먼저 견주고 맞은 것만 stat 하면 0.211초(40만 개 중 1% 맞음). 그래서 '찾기만'은 이름이 맞은 파일만 stat 하고
폴더 stat · 하드링크 중복 차감 · 용량 합계를 건너뛴다. 찾은 목록은 지금과 같은 형식 — 지우기 · 내려받기 · 노드별 스크립트가 그대로.

  A  엔진: 찾기만의 찾은 목록이 지금 방식과 줄마다 같다(단위 · 스레드판 · 펼친 부모의 직속 파일 · 루트 직속 파일 · 기간 ·
     제외할 이름 · 대소문자 · 링크) · 훑은 파일 수 같음 · 용량 0 · stat 은 이름이 맞은 파일만(센다)
  B  서버: 시작(이름 없으면 거부 · 엔진은 pscan) · 끝 상태 'found'(용량 스캔 'done' 과 다르다) · 홈 용량에 끼지 않음(찾기만
     루트는 '세지 않음', 용량 스캔이 있으면 그 값 그대로) · 기본 분석 스캔 · 보존 정리가 용량 스캔을 지키고 · 복제에서 빠지고 ·
     부분 집계 · 재개 거부 · 메일 · 반복 · 찾은 파일 지우기(실제로 지워진다)
  C  화면 · 포탈 · 영어
  D  문서
  E  (테스트 중 발견) 스캔 시작의 설정 저장이 그 사이 화면에서 바꾼 설정을 되돌리지 않는다
"""
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, REPO)

from isilon_usage import __version__                    # noqa: E402
from isilon_usage import findfiles as F                 # noqa: E402
from isilon_usage import manager as M                   # noqa: E402
from isilon_usage import pscan                          # noqa: E402
from isilon_usage import server as SV                   # noqa: E402
from isilon_usage import db as DB                       # noqa: E402


def _read(name, base=None) -> str:
    with open(os.path.join(base or os.path.join(REPO, "isilon_usage"), name), encoding="utf-8") as fh:
        return fh.read()


def _tree(root):
    """단위(하위 폴더) · 거대 폴더(펼쳐지는 부모) · 루트 직속 파일 · 링크 · 오래된 파일."""
    for a in range(3):
        for b in range(4):
            dd = "%s/a%d/b%d" % (root, a, b)
            os.makedirs(dd)
            for k in range(50):
                with open("%s/f%d.%s" % (dd, k, ("tmp", "log", "dat", "TMP")[k % 4]), "wb") as fh:
                    fh.write(b"x" * k)
    for k in range(30):
        with open("%s/top%d.%s" % (root, k, ("tmp", "dat")[k % 2]), "wb") as fh:
            fh.write(b"y" * k)
    os.makedirs(root + "/big")
    for k in range(3000):
        open("%s/big/g%d.%s" % (root, k, ("tmp", "dat", "log")[k % 3]), "wb").close()
    os.symlink(root + "/a0/b0/f0.tmp", root + "/link.tmp")
    old = time.time() - 40 * 86400
    for k in range(0, 50, 8):
        os.utime("%s/a1/b1/f%d.%s" % (root, k, ("tmp", "log", "dat", "TMP")[k % 4]), (old, old))


def _items(fd, root):
    return {(x[2], x[3], x[4], x[5], x[6], x[7], x[8]) for x in F.iter_found(fd, root)}


class _CountStat:
    """os.scandir 의 항목이 stat 을 몇 번 부르는지 센다(fork 된 워커도 물려받는다 — 공유 메모리 칸)."""

    def __init__(self):
        import multiprocessing
        self.n = multiprocessing.get_context("fork").Value("i", 0)      # 잠금 있는 칸 — 워커 여럿이 함께 더한다("q" 는 3.6 이 모른다)
        self.real = os.scandir

    def __enter__(self):
        n, real = self.n, self.real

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
                with n.get_lock():
                    n.value += 1
                return self._e.stat(follow_symlinks=follow_symlinks)

        class _It:
            def __init__(self, p):
                self._it = real(p)

            def __enter__(self):
                return self

            def __exit__(self, *a):
                self._it.close()

            def __iter__(self):
                return (_E(e) for e in self._it)

            def close(self):
                self._it.close()
        os.scandir = _It
        return self

    def __exit__(self, *a):
        os.scandir = self.real


# ───────────────────────────── A ─────────────────────────────

def check_a_engine() -> None:
    d = tempfile.mkdtemp(prefix="iu2190a_")
    try:
        root = d + "/r"
        _tree(root)
        cases = [({"patterns": ["*.tmp"]}, {}),
                 ({"patterns": ["*.tmp", "*.log"], "case": False, "exclude": ["f1*"]}, {}),
                 ({"patterns": ["*.tmp"], "period": {"basis": "m", "end": time.time() - 30 * 86400}}, {}),
                 ({"patterns": ["*.tmp"]}, {"threads_per_proc": 3}),
                 ({"patterns": ["g1*"], "mode": "exact"}, {"processes": 2})]
        for spec_raw, kw in cases:
            spec, err = F.normalize_spec(spec_raw)
            assert not err, err
            out = []
            for only in (False, True):
                fd = tempfile.mkdtemp(prefix="fd_", dir=d)
                kw2 = dict({"processes": 3}, **kw)
                r = pscan.parallel_scan(root, size_mode="apparent", spill_secs=0, find={"spec": spec, "dir": fd},
                                        find_only=only, **kw2)
                out.append((r, _items(fd, root)))
            (r0, i0), (r1, i1) = out
            assert r1["find_only"] is True and r0["find_only"] is False, (r0["find_only"], r1["find_only"])
            assert r1["total_bytes"] == 0 and r0["total_bytes"] > 0
            assert r1["total_files"] == r0["total_files"], (r1["total_files"], r0["total_files"])
            assert r1["find"]["total"] == r0["find"]["total"] == len(i0) > 0, (r1["find"]["total"], r0["find"]["total"], len(i0))
            assert r1["find"]["bytes"] == r0["find"]["bytes"]
            assert i0 == i1, sorted(i0 ^ i1)[:4]                 # 줄마다 같다(경로 · 크기 · 시각 · 소유자 · 이름 번호 · 종류)
        # 찾기가 없으면 '찾기만'은 무시한다(보통 스캔)
        r = pscan.parallel_scan(root, processes=2, size_mode="apparent", spill_secs=0, find_only=True)
        assert r["find_only"] is False and r["total_bytes"] > 0
        # stat 은 이름이 맞은 파일만 — 지금 방식은 파일마다
        n_tmp = sum(1 for dp, _dn, fn in os.walk(root) for f in fn if f.endswith(".tmp"))
        spec, _ = F.normalize_spec({"patterns": ["*.tmp"]})
        counts = []
        for only in (False, True):
            fd = tempfile.mkdtemp(prefix="fd_", dir=d)
            with _CountStat() as cs:
                r = pscan.parallel_scan(root, processes=3, size_mode="apparent", spill_secs=0,
                                        find={"spec": spec, "dir": fd}, find_only=only)
            counts.append((cs.n.value, r["total_files"]))
        (n0, f0), (n1, f1) = counts
        assert n0 >= f0 and n1 == n_tmp and f1 == f0, (n0, f0, n1, n_tmp, f1)
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("A 엔진: 찾은 목록이 지금 방식과 줄마다 같음(5가지) · 훑은 수 같음 · 용량 0 · stat %d번 → %d번(이름이 맞은 파일만)"
          % (n0, n1))


# ───────────────────────────── B ─────────────────────────────

def check_b_server() -> None:
    from isilon_usage import notify as NT
    d = tempfile.mkdtemp(prefix="iu2190b_")
    root = d + "/nas/proj"
    for a in range(5):
        for b in range(4):
            dd = "%s/a%d/b%d" % (root, a, b)
            os.makedirs(dd)
            for k in range(30):
                with open("%s/f%d.%s" % (dd, k, "tmp" if k % 10 == 0 else "dat"), "wb") as fh:
                    fh.write(b"z" * (k + 1))
    data = d + "/data"
    httpd = SV.serve(data, host="127.0.0.1", port=0, enable_scan=True)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = "http://127.0.0.1:%d" % httpd.server_address[1]
    ctl = httpd.RequestHandlerClass.controller
    hdr = {"Content-Type": "application/json", "X-Requested-With": "isilon-usage"}
    mails = []
    o_mail = NT.send_email
    NT.send_email = lambda settings, subject, body, *a, **k: mails.append((subject, body)) or True

    def post(path, body, tok=None):
        h = dict(hdr)
        if tok:
            h["X-Op-Token"] = tok
        req = urllib.request.Request(base + path, data=json.dumps(body).encode(), headers=h)
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.status, json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode() or "{}")

    def get(path):
        with urllib.request.urlopen(base + path, timeout=60) as r:
            return json.loads(r.read().decode())

    def wait(sid, t=120):
        end = time.time() + t
        while time.time() < end:
            sc = get("/api/scans")
            row = [s for s in sc["scans"] if s["id"] == sid]
            if row and sid not in sc["running"] and row[0]["status"] not in ("discovering", "sizing"):
                return row[0], sc
            time.sleep(0.1)
        raise AssertionError("스캔 시간 초과")

    def wait_job(sid, states, t=30):
        end = time.time() + t
        j = None
        while time.time() < end:
            j = get("/api/find/delete/status?scan=%d" % sid)["job"]
            if j and j["state"] in states:
                return j
            time.sleep(0.05)
        raise AssertionError("작업 시간 초과: %s" % (j and j["state"]))

    def tmps():
        return sum(1 for dp, _dn, fn in os.walk(root) for f in fn if f.endswith(".tmp"))
    try:
        ctl.settings.update({"notify_email": "a@example.com", "smtp_host": "127.0.0.1"})
        # B1 이름 없이 '찾기만'은 거부 · 엔진은 pscan(‘꼼꼼하게’를 골라도)
        st, j = post("/api/scan/start", {"path": root, "find_only": True})
        assert st == 400 and "찾을 이름" in j["reason"], (st, j)
        st, j = post("/api/scan/start", {"path": root, "engine": "threads", "find_only": True, "find": {"patterns": ["*.tmp"]}})
        assert st == 200 and j["ok"] and j["engine"] == "pscan" and j["find_only"] is True and j["find"]["only"] is True, j
        sid1 = j["scan_id"]
        row, sc = wait(sid1)
        # B2 끝 상태 found · 용량 0(세지 않음) · 목록 행 표시 · 홈: 찾기만 루트는 용량 없음
        assert row["status"] == "found" and row["scanned_bytes"] == 0 and row["total_files"] == 600, row
        assert row["find_only"] is True and row["find_total"] == 60 and row.get("partial_agg_at") is None, row
        ov = sc["overall"]
        rr = [r for r in ov["roots"] if r["root_path"] == root][0]
        assert rr["find_only"] is True and rr["capacity_none"] is True and rr["capacity_bytes"] == 0, rr
        assert ov["total_capacity_bytes"] == 0 and "찾기만 한 루트 1개는 용량을 세지 않음" in ov["capacity_caveat"], ov
        assert "완료 스캔이 없는" not in ov["capacity_caveat"]
        mc = DB.connect(M.manager_db_path(data))
        try:
            assert M.find_only(dict(M.get_scan(mc, sid1))) is True
            assert M.pick_default_scan(mc) == sid1                    # 찾기만밖에 없으면 그것
        finally:
            mc.close()
        # 메일: 제목 '찾기 끝남' · 본문 '세지 않음(찾기만)' · 찾은 수
        m = [x for x in mails if "찾기 끝남" in x[0]]
        assert m and "세지 않음(찾기만)" in m[-1][1] and "0 B" not in m[-1][1].split("조사 용량")[1].split("\n")[0], mails[-1:]
        # B3 재개 · 부분 집계 거부 · 비교(diff)에 끼지 않음
        st, j = post("/api/scan/resume", {"scan_id": sid1})
        assert not j.get("ok") and "멈춘" in j.get("reason", ""), j
        # B4 용량 스캔 뒤 다시 찾기만 — 홈 용량은 용량 스캔 값 그대로, 최신 스캔 표시만 찾기만
        st, j = post("/api/scan/start", {"path": root, "engine": "pscan"})
        assert st == 200 and j["ok"], j
        sid2 = j["scan_id"]
        row2, _ = wait(sid2)
        assert row2["status"] == "done" and row2["scanned_bytes"] > 0 and row2["find_only"] is False, row2
        st, j = post("/api/scan/start", {"path": root, "find_only": True, "find": {"patterns": ["*.tmp"]}})
        sid3 = j["scan_id"]
        row3, sc = wait(sid3)
        assert row3["status"] == "found"
        rr = [r for r in sc["overall"]["roots"] if r["root_path"] == root][0]
        assert rr["scan_id"] == sid3 and rr["find_only"] is True and rr["capacity_none"] is False, rr
        assert rr["capacity_scan_id"] == sid2 and rr["capacity_bytes"] == row2["scanned_bytes"] and not rr["capacity_partial"], rr
        assert sc["overall"]["total_capacity_bytes"] == row2["scanned_bytes"]
        mc = DB.connect(M.manager_db_path(data))
        try:
            assert M.pick_default_scan(mc) == sid2                    # 분석 화면 기본은 용량 스캔
        finally:
            mc.close()
        # 복제(포탈로 보내는 DB)에 찾기만은 빠진다
        with urllib.request.urlopen(base + "/api/dbexport?since=0", timeout=60) as r:
            import io
            import tarfile
            tf = tarfile.open(fileobj=io.BytesIO(r.read()), mode="r:gz")
            meta = json.loads(tf.extractfile("meta.json").read().decode())
        ids = [s["id"] for s in meta["scans"]]
        assert sid2 in ids and sid1 not in ids and sid3 not in ids, ids
        # 비교(diff): 찾기만 스캔은 끼지 않는다
        st, j = post("/api/scan/start", {"path": root + "/a0", "find_only": True, "find": {"patterns": ["*.tmp"]}})
        wait(j["scan_id"])
        with urllib.request.urlopen(base + "/api/diff?base=%d&target=%d" % (sid2, sid3), timeout=60) as r:
            dj = json.loads(r.read().decode())
        assert dj.get("ok") is False and dj.get("find_only") is True and "찾기만" in dj["reason"], dj
        # B5 보존 정리(경로마다 1개)는 마지막 용량 스캔을 지킨다 — 찾기만이 최신이어도
        res = M.prune_scans(data, keep_per_root=1)
        mc = DB.connect(M.manager_db_path(data))
        try:
            left = {int(r["id"]) for r in mc.execute("SELECT id FROM scans").fetchall()}
        finally:
            mc.close()
        assert sid2 in left and sid3 in left and sid1 not in left, (left, res)
        # B6 반복: 찾기만으로 끝나면 같은 조건 · 찾기만으로 다시
        st, j = post("/api/scan/start", {"path": root + "/a1", "find_only": True, "auto_restart": True,
                                         "find": {"patterns": ["*.tmp"]}})
        sid4 = j["scan_id"]
        wait(sid4)
        end = time.time() + 60
        nxt = None
        while time.time() < end:
            rows = [s for s in get("/api/scans")["scans"] if s["root_path"] == root + "/a1" and s["id"] > sid4]
            nxt = rows[0] if rows else None
            # 스캔 행은 시작 옵션(찾기 조건 · 제외 규칙)보다 몇 ms 먼저 생긴다 — 옵션이 기록된 뒤에 판정한다
            # (CI 에서 그 틈에 읽어 find_only=False · opt_exclude=None 을 본 적이 있다, 2026-12-18)
            if nxt is not None and nxt.get("opt_exclude") is not None:
                break
            time.sleep(0.1)
        assert nxt is not None and nxt["find_only"] is True, nxt
        ctl.stop_scan(nxt["id"])
        # 반복을 끝까지 멈춘다 — 그새 끝나 다음 회차가 또 시작됐을 수 있다(작은 나무라 1초 안에 끝난다)
        quiet = time.time()
        while time.time() - quiet < 1.5:
            with ctl._lock:
                ctl._auto_restart.clear()
            busy = [x for x in ctl.running_ids()]
            for x in busy:
                ctl.stop_scan(x)
            if busy:
                quiet = time.time()
            time.sleep(0.1)
        r_n, _ = wait(nxt["id"])
        if r_n["status"] == "paused":                              # 멈춘 찾기만 — 부분 값 표시 없음 · 부분 집계 거부
            assert r_n.get("partial_agg_at") is None, r_n
            pa = ctl.partial_aggregate_scan(nxt["id"])
            assert not pa["ok"] and "찾기만" in pa["reason"], pa
        # B6b (리뷰) 반복의 다음 회차처럼 find_soft 인데 저장 폴더를 못 쓰면 — 보통 스캔으로 바꿔 돌지 않고 거부
        from isilon_usage import findfiles as _FM
        _probe0 = _FM.probe_dir
        _FM.probe_dir = lambda *a, **k: {"ok": False, "error": "쓸 수 없음(시험)"}
        try:
            r6 = ctl.start_scan(root + "/a2", find={"patterns": ["*.tmp"]}, find_only=True, find_soft=True,
                                confirm_outside=True)
        finally:
            _FM.probe_dir = _probe0
        assert r6["ok"] is False and "찾기만을 할 수 없습니다" in r6["reason"], r6
        # B6c (리뷰) 목록 쓰기를 준비하지 못해 엔진이 보통 스캔으로 셌으면 — 찾기만 표시를 지워 용량 스캔으로 남긴다
        _ps0 = pscan.parallel_scan

        def _no_fo(*a, **k):
            k["find_only"] = False
            return _ps0(*a, **k)
        pscan.parallel_scan = _no_fo
        try:
            st, j = post("/api/scan/start", {"path": root + "/a3", "find_only": True, "find": {"patterns": ["*.tmp"]}})
            r7, _ = wait(j["scan_id"])
        finally:
            pscan.parallel_scan = _ps0
        assert r7["status"] == "done" and r7["find_only"] is False and r7["scanned_bytes"] > 0, r7
        # B7 찾은 파일 지우기 — 찾기만의 목록으로 실제로 지운다
        ctl.setup_op_password("test1234")
        tok = ctl.unlock("test1234")["token"]
        st, j = post("/api/settings", {"find_delete": True}, tok)
        assert st == 200, (st, j)
        s = get("/api/find/delete/status?scan=%d" % sid3)
        assert s["can"] is True and s["why"] is None, s
        before = tmps()
        st, j = post("/api/find/delete/prepare", {"scan_id": sid3, "path": root}, tok)
        assert st == 200 and j["ok"], (st, j)
        job = wait_job(sid3, ("ready",))
        assert job["count"] == 60, job
        st, j = post("/api/find/delete/start", {"scan_id": sid3, "job": job["id"], "count": 60}, tok)
        assert st == 200 and j["ok"], (st, j)
        job = wait_job(sid3, ("done",))
        assert job["deleted"] == 60 and tmps() == before - 60 == 0, (job, before, tmps())
    finally:
        NT.send_email = o_mail
        httpd.shutdown()
        httpd.server_close()
        shutil.rmtree(d, ignore_errors=True)
    print("B 서버: 이름 없으면 거부 · 엔진 pscan · 끝 상태 found · 홈 용량(찾기만 루트는 세지 않음, 용량 스캔이 있으면 그 값) · "
          "기본 분석 스캔 · 복제 · 비교 · 보존 정리 · 재개 · 메일 · 반복(찾기가 빠지면 거부) · 목록 쓰기 실패면 용량 스캔으로 · "
          "찾은 파일 60개를 실제로 지움")


# ───────────────────────────── E ─────────────────────────────

def check_e_settings_race() -> None:
    """스캔 시작이 '마지막 스캔'을 기억하려고 설정 전체를 복사해 저장하는 사이에 화면이 바꾼 설정이 되돌려지지 않는다.
    (2.19.0 테스트 중 발견 — 반복 스캔이 도는 동안 켠 '찾은 파일 지우기'가 꺼져 있었다.) 매번 재현되게 끼워 넣는다."""
    from isilon_usage import settings as setmod
    d = tempfile.mkdtemp(prefix="iu2190e_")
    real = setmod.save
    try:
        root = d + "/t"
        os.makedirs(root + "/a")
        open(root + "/a/x", "w").close()
        ctl = SV.ScanController(d + "/data")
        seen = {}

        def slow_save(data_dir, merged):
            if "last_scan" in merged and not seen:
                seen["in"] = True
                t = threading.Thread(target=lambda: seen.update(ok=ctl.update_settings({"find_delete": True}).get("ok")))
                t.start()
                t.join(0.5)                  # 다른 요청이 이 사이에 끝나면(잠금이 없으면) 아래 저장이 옛 복사본으로 덮는다
                seen["joined_early"] = not t.is_alive()
            return real(data_dir, merged)
        setmod.save = slow_save
        r = ctl.start_scan(root, engine="pscan", confirm_outside=True)
        end = time.time() + 10
        while "ok" not in seen and time.time() < end:
            time.sleep(0.05)
        setmod.save = real
        assert r["ok"] and seen.get("ok") is True, (r, seen)
        assert seen["joined_early"] is False                 # 화면 저장은 스캔 시작의 저장이 끝날 때까지 기다렸다
        assert ctl.settings.get("find_delete") is True and setmod.load(d + "/data").get("find_delete") is True
        assert ctl.settings.get("last_scan", {}).get("path") == root        # 스캔 시작의 기억도 남는다
        end = time.time() + 30
        while ctl.running_ids() and time.time() < end:
            time.sleep(0.1)
    finally:
        setmod.save = real
        shutil.rmtree(d, ignore_errors=True)
    print("E 설정: 스캔 시작의 저장 사이에 바꾼 설정이 되돌려지지 않음(읽기~저장을 한 잠금으로)")


# ───────────────────────────── C ─────────────────────────────

def check_c_screen() -> None:
    h = _read("dashboard.html")
    assert 'id="findOnly"' in h and "찾기만 — 용량·폴더 집계 없이 파일만 빨리 찾기" in h
    assert "find_only: findOnlyOn()," in h
    assert "function isFindOnly(s) { return !!(s && s.find_only); }" in h      # 단일 기준(서버가 준 표시)
    assert 'found:"찾기 끝남"' in h
    assert "scanBytesHtml(r)" in h and "r.capacity_none" in h
    assert "_foSel" in h and "data-gofound" in h
    assert '"▶ 파일만 찾기 시작"' in h and "‘찾기만’은 찾을 이름이나 기간 · 크기 · 소유자를 적어야 합니다" in h   # 2.23.0 문구
    # (리뷰) 찾기만이면 ‘자동 추천’ 측정을 하지 않는다(측정 뒤 보통 스캔이 돌아 찾기만이 빠졌다) · 찾기 끝남 배지 모양
    assert 'const useAuto = $("optAutotune") && $("optAutotune").checked && !findOnlyOn()' in h   # 2.20.0 에서 뒤에 조건이 더 붙는다
    assert ".badge.done,.badge.found," in h and ".badge.done,.badge.found," in _read("theme.css") and ".badge.done,.badge.found," in _read("portal.html")
    # 설명 문장은 한 줄씩(영어 사전은 줄 단위로 맞춘다)
    en = _read("i18n_en.js")
    for k in ("찾기만 — 용량·폴더 집계 없이 파일만 빨리 찾기", "▶ 파일만 찾기 시작", "찾기 끝남", "세지 않음(찾기만)",
              "개발 서버(로컬 디스크)에서 같은 찾기가 약 3배 빨랐습니다 — NAS 에서는 재지 못했습니다."):
        assert '"%s":' % k in en, k
        if k.startswith("개발"):
            assert "<span>" + k + "</span>" in h
    p = _read("portal.html")
    assert 'if(r.status==="found") return "✅ 찾기 끝남";' in p and 'x.status==="found"' in p and "r.capacity_none" in p
    pp = _read("portal.py")
    assert '"find_only", "capacity_none"' in pp and '"capacity_none": bool(r.get("capacity_none"))' in pp
    print("C 화면 · 포탈 · 영어: 찾기만 체크 · 요청 · 단일 기준(isFindOnly) · 찾기 끝남 · 세지 않음 · 분석 안내 · 포탈 표시")


# ───────────────────────────── D ─────────────────────────────

def check_d_docs() -> None:
    assert tuple(int(v) for v in __version__.split(".")[:2]) >= (2, 19), __version__
    ch = _read("CHANGELOG.md", REPO)
    sec = ch.split("## [2.19.0]", 1)[1].split("\n## [", 1)[0]
    for w in ("찾기만", "1.204", "0.211", "3.1", "2.8", "found", "NAS"):
        assert w in sec, w
    ug = _read("docs/USER_GUIDE.md", REPO)
    assert "찾기만 — 용량·폴더 집계 없이 파일만 빨리 찾기(2.19)" in ug and "`found`" in ug and "NAS 에서는 재지 못했습니다" in ug
    assert re.search(r"2\.19\.0", _read("docs/PROMPT_HISTORY.md", REPO))
    assert "찾기만" in _read("README.md", REPO)
    print("D 문서: CHANGELOG(측정값) · 사용 설명서 · 요청 기록 · README")


def main() -> int:
    check_c_screen()
    check_a_engine()
    check_b_server()
    check_e_settings_race()
    check_d_docs()
    print("\n2.19.0 회귀: 전부 통과")
    return 0


if __name__ == "__main__":
    sys.exit(main())
