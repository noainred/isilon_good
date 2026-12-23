#!/usr/bin/env python3
"""2.24.1 회귀 — 실제 NFS(리눅스 커널 NFS 서버·클라이언트, v3 · v4.2)에서 검증하다 찾은 '응답 없는 NFS' 버그들.

NFS 서버를 멈추면(hard 마운트) 그 경로를 건드린 호출은 오류 없이 서버가 돌아올 때까지 기다린다. 여기서는 그것을 흉내 낸다:
정한 경로 아래의 statvfs · scandir · stat 만 이벤트가 풀릴 때까지 멈추게 한다(다른 경로는 그대로).

  A  mounts — 제한 시간 있는 호출(timed_call) · 답하는지(responds): 제한 시간 · 멈춘 확인은 다시 띄우지 않음 · 예외 그대로 ·
     부를 때의 제한 시간 · 문장('N초', 최소 1)
  B  서버 — 멈춘 경로의 스캔 시작이 잠금을 쥔 채 기다리지 않음(건강한 경로의 시작이 막히지 않는다) · 경로 확인 · 폴더 탐색 ·
     생성 시각 확인 · 튜닝 점검이 제한 시간 안에 '답하지 않음'으로 끝남
  C  기본 엔진(native) — 서버가 멈춘 채 '중지'하면 멈춘 탐색 워커를 ABANDON_SECS 뒤 두고 멈춤 → 풀린 뒤 재개하면 정답과 같음
  D  pscan 분산 마운트 — 노드 하나가 답하지 않으면 그 마운트로 정해진 단위가 기본 경로로 넘어가 스캔이 서지 않음 ·
     도중의 EINVAL(막힌 노드에 다시 연결할 때 실측)도 마운트 장애로 보고 다시 훑어 합계가 같음 · 결과의 hung_n
  E  끝맺음의 사용량 재측정(native)이 멈춘 statvfs 를 기다리지 않음 · 화면 · 영어 · 버전 · 문서
"""
import errno
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, REPO)

from isilon_usage import __version__                    # noqa: E402
from isilon_usage import mounts as MM                   # noqa: E402
from isilon_usage import pscan                          # noqa: E402
from isilon_usage import scanner as SC                  # noqa: E402
from isilon_usage import server as SV                   # noqa: E402

_REAL = {"statvfs": os.statvfs, "scandir": os.scandir, "stat": os.stat}


class _Hang:
    """prefix 아래 경로의 statvfs · scandir · stat 을 release() 때까지 멈춘다(멈춘 NFS 흉내). calls: 멈춘 호출 수."""

    def __init__(self, prefixes, funcs=("statvfs", "scandir", "stat")):
        self.prefixes = [os.path.abspath(p) for p in prefixes]
        self.ev = threading.Event()
        self.calls = 0
        self.funcs = funcs

    def _hit(self, p) -> bool:
        try:
            p = os.path.abspath(os.fsdecode(p))
        except (TypeError, ValueError):
            return False
        return any(p == x or p.startswith(x + "/") for x in self.prefixes)

    def __enter__(self):
        def wrap(name):
            real = _REAL[name]

            def f(p, *a, **k):
                if not isinstance(p, int) and self._hit(p):
                    self.calls += 1
                    self.ev.wait(120)
                return real(p, *a, **k)
            return f
        for n in self.funcs:
            setattr(os, n, wrap(n))
        return self

    def release(self):
        self.ev.set()

    def __exit__(self, *exc):
        for n in self.funcs:
            setattr(os, n, _REAL[n])
        self.ev.set()


def _tree(root, tops=12, files=15):
    for a in range(tops):
        for sub in ("", "s"):
            p = os.path.join(root, "t%02d" % a, sub)
            os.makedirs(p, exist_ok=True)
            for f in range(files):
                with open(os.path.join(p, "f%d" % f), "w") as fh:
                    fh.write("x" * (10 + a * 3 + f))


def check_a_mounts() -> None:
    d = tempfile.mkdtemp(prefix="iu2241a_")
    old = MM.PROBE_TIMEOUT
    try:
        hung = os.path.join(d, "hung")
        ok = os.path.join(d, "ok")
        os.makedirs(hung)
        os.makedirs(ok)
        MM.PROBE_TIMEOUT = 0.4                        # 부를 때 읽는다(예전엔 기본 인자로 굳어 시험에서 바꿀 수 없었다)
        with _Hang([hung], funcs=("statvfs",)) as h:
            t0 = time.time()
            r = MM.responds(hung)
            el = time.time() - t0
            assert r[0] is False and 0.3 <= el < 1.5, (r, el)                                     # A1 제한 시간
            assert "1초 안에 답하지 않습니다" in r[1] and hung in r[1], r                          # A2 문장(0초가 아니라 최소 1)
            n0 = sum(1 for t in threading.enumerate() if t.name == "mount-probe")
            t0 = time.time()
            r2 = MM.responds(hung)
            assert r2[0] is False and time.time() - t0 < 0.2, time.time() - t0                    # A3 멈춘 확인은 다시 띄우지 않음
            assert sum(1 for t in threading.enumerate() if t.name == "mount-probe") == n0
            assert MM.responds(ok) == (True, None)                                                # A4 다른 경로는 그대로
            assert MM.responds(os.path.join(d, "none"))[0] is True                                # 없는 경로도 '답한 것'
            assert h.calls == 1, h.calls
        t0 = time.time()
        while MM.responds(hung)[0] is False and time.time() - t0 < 5:                             # A5 풀리면 다시 답함
            time.sleep(0.05)
        assert MM.responds(hung) == (True, None)
        assert MM.timed_call(lambda: 7) == (True, 7)                                              # A6 값 · 예외 그대로
        try:
            MM.timed_call(lambda: (_ for _ in ()).throw(ValueError("boom")))
            raise AssertionError("예외가 사라짐")
        except ValueError as e:
            assert str(e) == "boom"
        assert "8초" in MM.unresponsive_text("/x", 8.0) and "1초" in MM.unresponsive_text("/x", 0.01)
    finally:
        MM.PROBE_TIMEOUT = old
        shutil.rmtree(d, ignore_errors=True)
    print("[A] OK  mounts — 제한 시간 · 멈춘 확인 재사용 · 풀리면 다시 답함 · 값/예외 · 문장(최소 1초)")


def _serve(d):
    httpd = SV.serve(os.path.join(d, "data"), host="127.0.0.1", port=0, enable_scan=True)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = "http://127.0.0.1:%d" % httpd.server_address[1]
    return httpd, base, httpd.RequestHandlerClass.controller


def _get(base, path):
    req = urllib.request.Request(base + path, headers={"X-Requested-With": "isilon-usage"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode())


def _scan_row(base, sid):
    return [s for s in _get(base, "/api/scans")["scans"] if s["id"] == sid][0]


def _running(base):
    return _get(base, "/api/scans")["running"]


def check_b_server() -> None:
    d = tempfile.mkdtemp(prefix="iu2241b_")
    old = MM.PROBE_TIMEOUT
    httpd = None
    try:
        hung = os.path.join(d, "nas_hung")
        ok = os.path.join(d, "nas_ok")
        _tree(hung, tops=2, files=2)
        _tree(ok, tops=3, files=3)
        httpd, base, ctl = _serve(d)
        MM.PROBE_TIMEOUT = 0.8
        with _Hang([hung]):
            res = {}

            def bad():
                t0 = time.time()
                res["bad"] = (ctl.start_scan(hung), time.time() - t0)
            th = threading.Thread(target=bad, daemon=True)
            th.start()
            time.sleep(0.1)                           # 멈춘 경로의 시작이 먼저 들어가 있다
            t0 = time.time()
            good = ctl.start_scan(ok)
            el_good = time.time() - t0
            th.join(10)
            assert good.get("ok") and el_good < 0.7, (good, el_good)                              # B1 건강한 경로는 막히지 않음
            b, el_b = res["bad"]
            assert b.get("ok") is False and b.get("unresponsive") and "답하지 않습니다" in b["reason"], b
            assert el_b < 3, el_b                                                                 # B2 멈춘 경로는 제한 시간 뒤 거절
            t0 = time.time()
            assert ctl.start_scan(hung).get("unresponsive") and time.time() - t0 < 0.3            # 다시 해도 바로(멈춘 확인 재사용)
            ok_, why = ctl.path_allowed(hung)
            assert ok_ is False and "답하지 않습니다" in why, why                                  # B3 경로 확인
            ok_, err = ctl.scan_path_check(hung)
            assert ok_ is False and err.get("unresponsive"), err
            t0 = time.time()
            j = _get(base, "/api/browse?path=" + urllib.parse.quote(os.path.join(hung, "t00")))
            assert j.get("ok") is False and j.get("unresponsive") and "초 안에 답하지 않습니다" in j["reason"], j
            assert time.time() - t0 < 3                                                           # B4 폴더 탐색
            j = _get(base, "/api/find/times?path=" + urllib.parse.quote(hung))
            assert j.get("ok") is False and j.get("unresponsive"), j                              # B5 생성 시각 확인
            t0 = time.time()
            st = ctl.systune_check(scan_root=hung)
            assert time.time() - t0 < 3 and "대상 경로 응답" in json.dumps(st, ensure_ascii=False), st   # B6 튜닝 점검
            assert ctl.path_allowed(ok) == (True, None)
        end = time.time() + 30
        while good["scan_id"] in _running(base) and time.time() < end:
            time.sleep(0.1)
        assert _scan_row(base, good["scan_id"])["status"] == "done"
    finally:
        MM.PROBE_TIMEOUT = old
        if httpd is not None:
            httpd.shutdown()
        shutil.rmtree(d, ignore_errors=True)
    print("[B] OK  서버 — 멈춘 경로 시작이 다른 시작을 막지 않음 · 경로 확인 · 탐색 · 생성 시각 · 튜닝 점검이 제한 시간 안에")


def check_c_native_stop() -> None:
    d = tempfile.mkdtemp(prefix="iu2241c_")
    old = (SC.ABANDON_SECS, MM.PROBE_TIMEOUT)
    httpd = None
    try:
        root = os.path.join(d, "nas")
        _tree(root, tops=30, files=20)
        httpd, base, ctl = _serve(d)
        ref = ctl.start_scan(root, engine="threads")
        end = time.time() + 60
        while ref["scan_id"] in _running(base) and time.time() < end:
            time.sleep(0.1)
        rr = _scan_row(base, ref["scan_id"])
        assert rr["status"] == "done" and rr["total_files"] == 30 * 2 * 20, rr
        SC.ABANDON_SECS = 1.0
        MM.PROBE_TIMEOUT = 0.5
        with _Hang([os.path.join(root, "t05")], funcs=("scandir",)) as h:
            j = ctl.start_scan(root, engine="threads")
            sid = j["scan_id"]
            end = time.time() + 20
            while h.calls == 0 and time.time() < end:
                time.sleep(0.02)
            assert h.calls >= 1, "멈춘 폴더에 닿지 않음"
            time.sleep(0.3)
            t0 = time.time()
            ctl.stop_scan(sid)
            while sid in _running(base) and time.time() - t0 < 20:
                time.sleep(0.05)
            el = time.time() - t0
            assert sid not in _running(base) and el < 6, el                                      # C1 두고 멈춤(예전엔 풀릴 때까지)
            assert _scan_row(base, sid)["status"] == "paused"
            h.release()                               # 서버가 돌아옴 — 두고 온 워커는 중지를 보고 DB 를 건드리지 않고 끝난다
            time.sleep(0.5)
        r = ctl.resume_scan(sid)
        assert r.get("ok"), r
        end = time.time() + 60
        time.sleep(0.2)
        while sid in _running(base) and time.time() < end:
            time.sleep(0.1)
        rs = _scan_row(base, sid)
        assert rs["status"] == "done" and (rs["total_files"], rs["scanned_bytes"]) == (rr["total_files"], rr["scanned_bytes"]), \
            (rs["status"], rs["total_files"], rs["scanned_bytes"], rr["total_files"], rr["scanned_bytes"])   # C2 재개 = 정답
    finally:
        SC.ABANDON_SECS, MM.PROBE_TIMEOUT = old
        if httpd is not None:
            httpd.shutdown()
        shutil.rmtree(d, ignore_errors=True)
    print("[C] OK  기본 엔진 — 서버가 멈춘 채 중지하면 멈춘 워커를 두고 멈춤 · 풀린 뒤 재개하면 정답과 같음")


def _tot(r):
    return (r["total_bytes"], r["total_files"], r["total_dirs"], r["error_count"],
            sorted((t["path"], t["files"], t["dirs"], t["bytes"]) for t in r["per_top"]))


def check_d_pscan_hung_node() -> None:
    d = tempfile.mkdtemp(prefix="iu2241d_")
    old = (pscan.HUNG_PROBE_SECS, pscan.HUNG_PROBE_TIMEOUT)
    try:
        root = os.path.join(d, "store", "proj")
        _tree(root, tops=24, files=10)
        ms = []
        for i in range(1, 4):                         # '마운트' = 저장소를 가리키는 다른 이름(2.0.0 시험과 같은 흉내)
            m = os.path.join(d, "n%d" % i)
            os.symlink(os.path.join(d, "store"), m)
            ms.append(os.path.join(m, "proj"))
        one = pscan.parallel_scan(root, processes=4, size_mode="apparent")
        assert errno.EINVAL in pscan._MOUNT_ERRNOS                                                 # D1 EINVAL 도 마운트 장애
        pscan.HUNG_PROBE_SECS, pscan.HUNG_PROBE_TIMEOUT = 0.1, 0.3
        real_scandir = os.scandir
        bad_sub = os.path.join(d, "n3", "proj", "t04", "s")

        slow = (os.path.join(d, "n1") + "/", os.path.join(d, "n3") + "/")

        def scandir_einval(p="."):                    # 노드 3: 도중의 하위 폴더 하나가 EINVAL(실측: 막힌 노드에 다시 연결할 때)
            if isinstance(p, str) and os.path.abspath(p) == bad_sub:
                raise OSError(errno.EINVAL, "Invalid argument", p)
            if isinstance(p, str) and p.startswith(slow):
                time.sleep(0.05)                      # 스캔이 감시 주기보다 오래 걸리게(감시도 시험한다)
            return real_scandir(p)
        # 노드 2: 스캔 시작 확인(같은 폴더인지 — stat)은 통과하고 그 뒤로 답하지 않는다(statvfs 만 멈춤 = 단위 시작 확인)
        with _Hang([os.path.join(d, "n2")], funcs=("statvfs",)):
            os.scandir = scandir_einval
            try:
                t0 = time.time()
                multi = pscan.parallel_scan(root, processes=4, size_mode="apparent", node_mounts=ms)
                el = time.time() - t0
            finally:
                os.scandir = real_scandir
        assert el < 30, el                                                                         # D2 서지 않음
        assert _tot(multi) == _tot(one), (_tot(one), _tot(multi))                                   # D3 합계 같음(빠짐·겹침 없음)
        st = {m["path"]: m for m in multi["mounts"]}
        assert st[ms[1]]["files"] == 0, st[ms[1]]                                                   # D4 답하지 않은 노드의 값은 쓰지 않음
        assert multi["mount_failovers"] >= 2, multi["mount_failovers"]                              # 노드 2 · 노드 3 단위를 기본 경로로
        assert st[ms[0]]["files"] > 0 and st[ms[2]]["files"] > 0
        assert st[ms[1]]["hung_n"] >= 1 and st[ms[0]]["hung_n"] == 0, multi["mounts"]               # D5 감시가 알아챔(결과의 hung_n)
        print("     (분산 스캔 %.1f초 · 넘김 %d · 노드2 hung_n=%d)" % (el, multi["mount_failovers"], st[ms[1]]["hung_n"]))
    finally:
        pscan.HUNG_PROBE_SECS, pscan.HUNG_PROBE_TIMEOUT = old
        shutil.rmtree(d, ignore_errors=True)
    print("[D] OK  pscan 분산 — 답하지 않는 노드의 단위는 기본 경로로 · 도중 EINVAL 도 다시 훑음 · 합계 같음 · hung_n")


def _read(*p) -> str:
    with open(os.path.join(REPO, *p), encoding="utf-8") as fh:
        return fh.read()


def check_e_finish_ui_docs() -> None:
    d = tempfile.mkdtemp(prefix="iu2241e_")
    old = MM.PROBE_TIMEOUT
    try:
        root = os.path.join(d, "nas")
        _tree(root, tops=2, files=2)
        db = os.path.join(d, "s.db")
        MM.PROBE_TIMEOUT = 0.5
        from isilon_usage import db as dbmod
        dbmod.init_db(db)
        sc = SC.Scanner(db, root, workers=2)
        orig_finish = sc._finish
        box = {}

        def finish(conn, status):                     # 끝맺음 순간에만 NFS 서버가 멈춘다
            with _Hang([root], funcs=("statvfs",)):
                t0 = time.time()
                orig_finish(conn, status)
                box["el"] = time.time() - t0
        sc._finish = finish
        sc.run()
        assert box["el"] < 3, box                                                                  # E1 끝맺음이 기다리지 않음
        import sqlite3
        c = sqlite3.connect(db)
        st, tf = c.execute("SELECT status, total_files FROM scan_runs").fetchone()
        assert st == "done" and tf == 2 * 2 * 2, (st, tf)                                          # 값은 그대로 · 시작 때 사용량 유지
        c.close()
    finally:
        MM.PROBE_TIMEOUT = old
        shutil.rmtree(d, ignore_errors=True)
    h = _read("isilon_usage", "dashboard.html")
    assert "응답 없음 — 새 작업을 보내지 않음" in h and "m.hung_n" in h                              # E2 화면
    assert '"응답 없음 — 새 작업을 보내지 않음":' in _read("isilon_usage", "i18n_en.js")             # 영어
    v = tuple(int(x) for x in __version__.split(".")[:3])
    assert v >= (2, 24, 1), __version__                                                             # E3 버전 · 문서
    ch = _read("CHANGELOG.md")
    assert "## [2.24.1]" in ch and "NFS" in ch.split("## [2.24.1]")[1].split("## [")[0]
    assert "답하지 않" in _read("docs", "USER_GUIDE.md")
    assert "2.24.1" in _read("docs", "PROMPT_HISTORY.md")
    print("[E] OK  끝맺음 재측정이 멈춘 statvfs 를 기다리지 않음 · 화면 · 영어 · 버전 · 문서")


SECTIONS = [check_a_mounts, check_b_server, check_c_native_stop, check_d_pscan_hung_node, check_e_finish_ui_docs]

if __name__ == "__main__":
    for f in SECTIONS:
        f()
    print("모든 테스트 통과 ✅")
