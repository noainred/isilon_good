#!/usr/bin/env python3
"""2.6.0 회귀 — 지우기 모의 실행(사용자 요청: "드라이런으로 전체 삭제 시간 추정하기") + 2.5.0 점검에서 나온 두 가지 고침.

A 표본 구간(plan_blocks) — 겹치지 않고, 범위 안이고, 요청한 수 이상을 고르게
B 추정(estimate) — 확인 속도·범위 전체로 늘린 결과, 실제로 지운 기록이 충분할 때만 그 속도로 계산
C 확인(check_one) — 지우지 않는다, 지우기(remove_one)와 같은 판정
D 모의 실행(Runner) — 전부·표본·폴더 하나·빈 범위·그만두기, 스캔 대상과 목록 폴더에 아무것도 쓰지 않음, 감사 기록
E 서버 — 로그인 필요, 잘못된 요청 거절, 지우기가 꺼져 있어도 · 기간만 목록의 전체 범위도 됨, 결과가 실제와 같음,
   실제로 지운 기록으로 추정, 지우는 중에는 거절, 지우기를 시작하면 모의 실행이 멈춤, 도는 동안 스캔 삭제 거절
F 경로 표기(scope_path) — 끝의 / · 겹친 / · . 정리, .. · 상대 경로 · 스캔 경로 밖 거절(예전엔 '0개'로 답함)
G 기간 끝 경계 — 끝 초의 마지막 나노초까지 든다(예전엔 실수 초로 견줘 마지막 약 120나노초가 빠짐)
H 화면·문서·버전
직접 실행: python3 tests/test_regress_2_6_0.py
"""
import json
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

from isilon_usage import pscan, server as SV  # noqa: E402
from isilon_usage import findfiles as FF, finddelete as FDEL, finddry as FD  # noqa: E402
from isilon_usage import SCHEMA_VERSION, __version__  # noqa: E402


def _read(name, base=HERE):
    with open(os.path.join(base, name), encoding="utf-8") as f:
        return f.read()


def _nfiles(root):
    return sum(len(fs) for _, _, fs in os.walk(root))


def _tree(root, tops=6, subs=4, per=25):
    """root 아래 tops×subs 폴더에 per 개씩 — 만든 파일 수."""
    n = 0
    for a in range(tops):
        for b in range(subs):
            dd = "%s/d%02d/s%d" % (root, a, b)
            os.makedirs(dd)
            for k in range(per):
                with open("%s/f%d.tmp" % (dd, k), "w") as fh:
                    fh.write("x" * 7)
                n += 1
    return n


def _find(root, fdir, raw):
    sp, err = FF.normalize_spec(raw)
    assert sp and not err, err
    return pscan.parallel_scan(root, processes=2, size_mode="apparent", find={"spec": sp, "dir": fdir})


class _Slow:
    """파일 하나 확인을 느리게(느린 NAS 흉내) — 도는 중인 상태를 붙잡으려고. with 로 쓰고 나면 되돌린다."""

    def __init__(self, secs):
        self.secs, self.orig = secs, None

    def __enter__(self):
        self.orig = FDEL.check_one
        orig, secs = self.orig, self.secs

        def slow(*a, **k):
            time.sleep(secs)
            return orig(*a, **k)
        FDEL.check_one = slow
        return self

    def __exit__(self, *a):
        FDEL.check_one = self.orig


# ---------------------------------------------------------------- A
def check_a_plan() -> None:
    for count, sample in ((0, 100), (50, 100), (1000, 0), (1000, 1000), (1000, 100), (10 ** 6, 5000), (300, 256),
                          (257, 256), (10 ** 6, 1000), (5000, 4999), (10 ** 9, 50000), (1, 100)):
        bl = FD.plan_blocks(count, sample)
        tot = sum(e - a for a, e in bl)
        assert all(0 <= a < e <= count for a, e in bl), (count, sample, bl[:3])
        assert all(bl[i][1] <= bl[i + 1][0] for i in range(len(bl) - 1)), (count, sample)      # 겹치지 않고 차례대로
        if count == 0:
            assert bl == [], bl
        elif sample <= 0 or sample >= count:
            assert tot == count, (count, sample, tot)                                           # 전부
        else:
            assert sample <= tot <= sample + FDEL.BATCH, (count, sample, tot)                   # 요청한 수 이상, 한 묶음 안쪽
            assert bl[0][0] == 0, bl[0]
            if count >= 2 * sample:                                                             # 여러 곳을 앞에서 뒤까지 고르게
                assert len(bl) >= 7 and bl[-1][0] >= count // 2, (count, sample, len(bl), bl[-1])
                gaps = set(bl[i + 1][0] - bl[i][0] for i in range(len(bl) - 1))
                assert max(gaps) - min(gaps) <= 1, (count, sample, sorted(gaps)[:4])
    assert FD.SAMPLES == (1000, 5000, 50000) and FD.DEFAULT_SAMPLE in FD.SAMPLES and FD.MIN_SAMPLE == 100
    assert max(FD.SAMPLES) <= FD.MAX_SAMPLE <= 10 ** 6, FD.MAX_SAMPLE        # 표본은 메모리에 모은다 — 상한을 크게 두지 않는다
    print("A 표본 구간: 겹침 없음 · 범위 안 · 요청한 수 이상 · 앞에서 끝까지 OK")


# ---------------------------------------------------------------- B
def check_b_estimate() -> None:
    d = {"count": 100000, "checked": 5000, "check_secs": 2.5, "ok": 4900, "gone": 50, "changed": 25, "failed": 20, "unsafe": 5}
    e = FD.estimate(d)
    assert e["check_rate"] == 2000.0 and e["check_secs"] == 50, e
    assert e["will"] == {"ok": 98000, "gone": 1000, "changed": 500, "failed": 400, "unsafe": 100}, e["will"]
    assert e["real_rate"] is None and e["real_secs"] is None and e["real_from"] is None, e       # 지운 기록이 없으면 추정 안 함
    # 실제로 지운 기록 — 충분할 때만
    e = FD.estimate(d, {"done": 100, "deleted": 100, "secs": 0.5, "workers": 4})
    assert e["real_rate"] == 200.0 and e["real_secs"] == 500 and e["real_from"]["workers"] == 4, e
    assert e["real_secs"] > e["check_secs"]                                                     # 이 예에서는 지우기가 확인보다 느림
    for hist in ({"done": 100, "deleted": 5, "secs": 0.5},        # 대부분 이미 없던 파일 — 지우는 호출이 빠진 속도
                 {"done": 10, "deleted": 10, "secs": 0.1},        # 너무 적음
                 {"done": 100, "deleted": 100, "secs": 0},        # 시간이 없음
                 {"done": "x", "deleted": None, "secs": "y"}, None, "bad", 7):
        assert FD.estimate(d, hist)["real_secs"] is None, hist
    assert FD.REAL_MIN == 20
    # 대상이 없거나 확인한 것이 없을 때
    assert FD.estimate({"count": 0, "checked": 0}) == {"check_rate": None, "check_secs": None, "real_rate": None,
                                                        "real_secs": None, "real_from": None, "will": None}
    e = FD.estimate({"count": 10, "checked": 0, "check_secs": 0})
    assert e["check_secs"] is None and e["will"] is None, e
    e = FD.estimate({"count": 1000, "checked": 1000, "check_secs": 0.0, "ok": 1000})            # 0초로 재져도 나눗셈 오류 없음
    assert e["check_secs"] == 1 and e["check_rate"] > 0, e
    print("B 추정: 확인 속도·늘린 결과 · 실제 기록은 충분할 때만 · 0 나눗셈 없음 OK")


# ---------------------------------------------------------------- C
def check_c_check_one() -> None:
    d = tempfile.mkdtemp(prefix="iu260c_")
    try:
        p = d + "/a.tmp"
        with open(p, "w") as fh:
            fh.write("12345")
        st = os.stat(p)
        size, mt, uid = st.st_size, int(st.st_mtime), st.st_uid
        os.symlink("a.tmp", d + "/l.tmp")
        os.mkdir(d + "/sub")
        dfd = os.open(d, os.O_RDONLY)
        try:
            assert FDEL.check_one(dfd, "a.tmp", size, mt, uid) == (FDEL.UNTOUCHED, None)
            assert os.path.exists(p), "확인은 지우지 않는다"
            assert FDEL.check_one(dfd, "a.tmp", size + 1, mt, uid)[0] == FDEL.CHANGED
            assert FDEL.check_one(dfd, "a.tmp", size, mt + 1, uid)[0] == FDEL.CHANGED
            assert FDEL.check_one(dfd, "a.tmp", size, mt, uid + 1)[0] == FDEL.CHANGED
            assert FDEL.check_one(dfd, "none.tmp", size, mt, uid)[0] == FDEL.GONE
            assert FDEL.check_one(dfd, "l.tmp", size, mt, uid)[0] == FDEL.CHANGED               # 링크는 따라가지 않는다
            assert FDEL.check_one(dfd, "sub", size, mt, uid)[0] == FDEL.CHANGED                 # 폴더
            for bad in ("", ".", "..", "x/y", "a\0b", None, 3):
                assert FDEL.check_one(dfd, bad, size, mt, uid)[0] == FDEL.UNSAFE, bad
            assert FDEL.check_one(dfd, "a.tmp", True, mt, uid)[0] == FDEL.UNSAFE                # 깨진 줄(bool)
            # 지우기는 같은 판정 뒤에만 지운다
            assert FDEL.remove_one(dfd, "a.tmp", size + 1, mt, uid)[0] == FDEL.CHANGED and os.path.exists(p)
            assert FDEL.remove_one(dfd, "a.tmp", size, mt, uid) == (FDEL.DELETED, None) and not os.path.exists(p)
            assert FDEL.remove_one(dfd, "a.tmp", size, mt, uid)[0] == FDEL.GONE
        finally:
            os.close(dfd)
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("C 확인(check_one): 지우지 않음 · 달라짐·없음·링크·폴더·깨진 줄 판정 · 지우기와 같은 판정 OK")


# ---------------------------------------------------------------- D
def check_d_runner() -> None:
    d = tempfile.mkdtemp(prefix="iu260d_")
    try:
        root, fdir = d + "/r", d + "/found"
        n = _tree(root, tops=30, subs=5, per=20)                  # 3,000개
        os.symlink("f0.tmp", root + "/d00/s0/link.tmp")
        r = _find(root, fdir, {"patterns": ["*.tmp"]})
        assert r["find"]["total"] == n + 1, r["find"]["total"]
        for k in range(5):                                        # 스캔 뒤에 바뀐 것: 5개 없어짐, 3개 달라짐
            os.remove("%s/d01/s0/f%d.tmp" % (root, k))
        for k in range(3):
            with open("%s/d02/s0/f%d.tmp" % (root, k), "w") as fh:
                fh.write("changed!")
        logs = []
        run = FD.Runner(audit=lambda *a, **k: logs.append((a, k)))

        def go(**kw):
            hist = kw.pop("hist", None)
            res = run.start(scan_id=1, root=root, found_dir=fdir, path=kw.pop("path", root), **kw)
            assert res["ok"], res
            end = time.time() + 60
            while run.active() is not None and time.time() < end:
                time.sleep(0.01)
            assert run.active() is None, "모의 실행이 끝나지 않음"
            return run.status(fdir, hist)

        ls0, n0 = sorted(os.listdir(fdir)), _nfiles(root)
        mt0 = {f: os.stat(os.path.join(fdir, f)).st_mtime_ns for f in ls0}
        assert run.status(fdir) is None and run.active() is None
        s = go(sample=0, workers=4)                               # 전부
        assert s["state"] == "done" and s["all"] and s["count"] == n and s["planned"] == n and s["checked"] == n, s
        assert (s["gone"], s["changed"], s["ok"], s["skip_type"], s["failed"], s["unsafe"]) == (5, 3, n - 8, 1, 0, 0), s
        assert s["bytes"] == n * 7 and s["ok_bytes"] == (n - 8) * 7, (s["bytes"], s["ok_bytes"])
        assert s["est"]["check_secs"] >= 1 and s["est"]["will"]["ok"] == n - 8 and s["est"]["real_secs"] is None, s["est"]
        s = go(sample=1000, workers=4)                            # 표본
        assert s["state"] == "done" and not s["all"] and s["count"] == n, s
        assert s["planned"] == s["checked"] and 1000 <= s["checked"] <= 1000 + FDEL.BATCH, s["checked"]
        w = s["est"]["will"]
        assert sum(w.values()) in range(n - 3, n + 4) and w["ok"] <= n, w                       # 표본 비율로 늘린 값(반올림 오차)
        s = go(sample=100, workers=1, path=root + "/d01")         # 폴더 하나 — 대상이 표본보다 적으면 전부
        assert s["count"] == 100 and s["checked"] == 100 and s["gone"] == 5 and s["all"], s
        s = go(sample=100, workers=2, path=root + "/d01", hist={"done": 100, "deleted": 100, "secs": 0.5, "workers": 2})
        assert s["est"]["real_rate"] == 200.0 and s["est"]["real_secs"] == 1, s["est"]
        s = go(sample=0, workers=2, path=root + "/d01/s0/none")   # 빈 범위
        assert s["state"] == "empty" and s["count"] == 0 and s["est"] is None, s                # 대상이 없으면 추정도 없다
        # 고른 줄만(조각, 줄) — 하나는 스캔 뒤에 없어진 파일
        rows = FF.list_found(fdir, root + "/d01/s0", None, 0, 100)
        assert len(rows) == 20, len(rows)
        gone1 = [r for r in rows if r["name"] == "f0.tmp"][0]
        keep3 = [r for r in rows if r["name"] in ("f10.tmp", "f11.tmp", "f12.tmp")]
        s = go(sample=0, workers=2, picks=[(r["part"], r["line"]) for r in [gone1] + keep3])
        assert (s["count"], s["checked"], s["gone"], s["ok"], s["n_picks"]) == (4, 4, 1, 3, 4), s
        # 스캔 대상·목록 폴더는 그대로
        assert _nfiles(root) == n0 and sorted(os.listdir(fdir)) == ls0, "모의 실행이 파일을 건드림"
        assert {f: os.stat(os.path.join(fdir, f)).st_mtime_ns for f in ls0} == mt0, "모의 실행이 목록 폴더에 씀"
        # 한 번에 하나 · 그만두기
        with _Slow(0.004):
            res = run.start(scan_id=1, root=root, found_dir=fdir, path=root, sample=0, workers=1)
            assert res["ok"] and res["dry"]["state"] in ("counting", "checking"), res
            rid = res["dry"]["id"]
            again = run.start(scan_id=2, root=root, found_dir=fdir, path=root, sample=0, workers=1)
            assert not again["ok"] and again["busy"]["scan_id"] == 1, again
            assert run.active() is not None and run.other(d + "/elsewhere") is not None and run.other(fdir) is None
            end = time.time() + 20
            while run.status(fdir)["state"] != "checking" and time.time() < end:
                time.sleep(0.01)
            time.sleep(0.15)
            assert not run.cancel("wrong-id", "t")["ok"]
            assert run.cancel(rid, "t")["ok"]
            end = time.time() + 20
            while run.active() is not None and time.time() < end:
                time.sleep(0.01)
            s = run.status(fdir)
            assert s["state"] == "cancelled" and 0 < s["checked"] < n, (s["state"], s["checked"])
            assert not run.cancel(rid, "t")["ok"]                 # 이미 끝난 것
            run.start(scan_id=1, root=root, found_dir=fdir, path=root, sample=0, workers=1)
            run.stop_all(10.0)                                    # 서버 종료·실제 지우기 시작 때 쓰는 길
            assert run.active() is None and run.status(fdir)["state"] == "cancelled"
        assert _nfiles(root) == n0
        # 일꾼에서 예상하지 못한 오류 — 조용히 죽어 끝없이 기다리지 않고 '오류'로 끝난다(리뷰에서 찾음: 큐가 차서 멈춤)
        orig_check = FDEL.check_one

        def boom(*a, **k):
            raise RuntimeError("boom")
        FDEL.check_one = boom
        try:
            res = run.start(scan_id=1, root=root, found_dir=fdir, path=root, sample=0, workers=1)
            assert res["ok"], res
            end = time.time() + 20
            while run.active() is not None and time.time() < end:
                time.sleep(0.01)
            s = run.status(fdir)
            assert run.active() is None and s["state"] == "error" and "boom" in (s["err"] or ""), (s["state"], s["err"])
        finally:
            FDEL.check_one = orig_check
        # 다 확인한 뒤에 온 '그만두기'는 '끝남'이다(그만둔 것으로 적지 않는다)
        orig_batch = FD.DryRun._batch

        def batch_then_stop(self, w, items):
            orig_batch(self, w, items)
            if self.checked >= self.planned:
                self._stop.set()
        FD.DryRun._batch = batch_then_stop
        try:
            s = go(sample=0, workers=1, path=root + "/d05")
            assert s["state"] == "done" and s["checked"] == s["count"] == 100, (s["state"], s["checked"])
        finally:
            FD.DryRun._batch = orig_batch
        assert _nfiles(root) == n0
        kinds = [str(a[0][0]) if a[0] else "" for a in logs]
        assert any(k == "find_delete_dry" for k in kinds) and any(k.startswith("find_delete_dry_") for k in kinds), kinds[:6]
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("D 모의 실행: 전부·표본·폴더 하나·빈 범위·그만두기 · 파일과 목록 폴더 그대로 · 감사 기록 OK")


# ---------------------------------------------------------------- E
def check_e_server() -> None:
    d = tempfile.mkdtemp(prefix="iu260e_")
    httpd = None
    try:
        root = d + "/mnt/nas01/projects"
        n = _tree(root, tops=6, subs=4, per=25)                   # 600개
        os.symlink("f0.tmp", root + "/d00/s0/l.tmp")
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

        def get(path):
            try:
                with urllib.request.urlopen(base + path, timeout=30) as r:
                    return json.loads(r.read().decode())
            except urllib.error.HTTPError as e:
                j = json.loads(e.read().decode() or "{}")
                j["_code"] = e.code
                return j

        def scan(find):
            st, j = post("/api/scan/start", {"path": root, "engine": "pscan", "find": find})
            assert st == 200 and j["ok"], (st, j)
            sid = j["scan_id"]
            end = time.time() + 60
            while time.time() < end:
                sc = get("/api/scans")
                if [s for s in sc["scans"] if s["id"] == sid and s["status"] == "done"] and sid not in sc["running"]:
                    return sid
                time.sleep(0.05)
            raise AssertionError("스캔이 끝나지 않음")

        def status(sid):
            return get("/api/find/delete/status?scan=%d" % sid)

        def wait_dry(sid, t=40):
            end = time.time() + t
            while time.time() < end:
                s = status(sid)
                if s["dry"] and s["dry"]["state"] not in ("counting", "checking"):
                    return s["dry"]
                time.sleep(0.03)
            raise AssertionError("모의 실행이 끝나지 않음")

        def wait_job(sid, states, t=40):
            end = time.time() + t
            while time.time() < end:
                j = status(sid)["job"]
                if j and j["state"] in states:
                    return j
                time.sleep(0.03)
            raise AssertionError("지우기 작업이 %s 가 되지 않음" % (states,))

        sid = scan({"patterns": ["*.tmp"]})
        s = status(sid)
        assert s["can"] is False and s["dry_can"] is True and s["dry"] is None and s["dry_other"] is None, s
        assert s["dry_samples"] == [1000, 5000, 50000] and s["dry_default"] == 5000, s
        # 로그인 필요(시작) — 그만두기는 로그인 없이도
        ctl.setup_op_password("test1234")
        st, j = post("/api/find/delete/dry", {"scan_id": sid})
        assert st == 401, (st, j)
        st, j = post("/api/find/delete/dry/cancel", {"scan_id": sid, "job": "x"})
        assert st == 400 and not j["ok"], (st, j)                 # 401 이 아니라 '도는 것이 없음'
        tok = ctl.unlock("test1234")["token"]
        for body, code in (({"sample": 5}, 400), ({"sample": "many"}, 400), ({"sample": True}, 400), ({"sample": -1}, 400),
                           ({"sample": 1.5}, 400), ({"sample": 0.0}, 400), ({"sample": FD.MAX_SAMPLE + 1}, 400), ({"sample": 10 ** 7}, 400),
                           ({"workers": 99}, 400), ({"workers": 0}, 400), ({"path": "/etc"}, 400),
                           ({"path": root + "/../x"}, 400), ({"pi": 5}, 400), ({"items": []}, 400)):
            st, j = post("/api/find/delete/dry", dict(body, scan_id=sid), tok)
            assert st == code and not j.get("ok"), (body, st, j)
        st, j = post("/api/find/delete/dry", {"scan_id": 999}, tok)
        assert st == 404, (st, j)
        fdir = get("/api/find/summary?scan=%d" % sid)["find"]["dir"]
        ls0 = sorted(os.listdir(fdir))
        for k in range(4):                                        # 스캔 뒤에 바뀐 것
            os.remove("%s/d03/s1/f%d.tmp" % (root, k))
        with open(root + "/d04/s0/f0.tmp", "w") as fh:
            fh.write("changed!!")
        n0 = _nfiles(root)
        # 지우기가 꺼져 있어도 모의 실행은 된다 — 결과는 실제와 같다
        st, j = post("/api/find/delete/dry", {"scan_id": sid, "sample": "all", "workers": 2}, tok)
        assert st == 200 and j["ok"] and j["dry"]["state"] in ("counting", "checking", "done"), (st, j)
        dry = wait_dry(sid)
        assert dry["state"] == "done" and dry["all"] and dry["workers"] == 2, dry
        assert (dry["count"], dry["checked"], dry["gone"], dry["changed"], dry["ok"], dry["skip_type"]) == (n, n, 4, 1, n - 5, 1), dry
        assert dry["est"]["check_secs"] >= 1 and dry["est"]["real_secs"] is None and dry["est"]["will"]["ok"] == n - 5, dry["est"]
        assert _nfiles(root) == n0 and sorted(os.listdir(fdir)) == ls0, "모의 실행이 무언가를 지우거나 씀"
        # 폴더 하나(끝에 / 를 붙인 경로) · sample 0 도 '전부'
        st, j = post("/api/find/delete/dry", {"scan_id": sid, "sample": 0, "path": root + "/d03/"}, tok)
        assert st == 200 and j["ok"], (st, j)
        dry = wait_dry(sid)
        assert (dry["count"], dry["checked"], dry["gone"]) == (100, 100, 4) and dry["path"] == root + "/d03", dry
        # 고른 이름 하나만(pi)
        st, j = post("/api/find/delete/dry", {"scan_id": sid, "pi": 0, "sample": 100, "path": root + "/d05"}, tok)
        assert st == 200 and j["ok"], (st, j)
        dry = wait_dry(sid)
        assert dry["count"] == 100 and dry["pi"] == 0 and dry["pattern"] == "*.tmp", dry
        # 기간만으로 찾은 목록의 스캔 경로 전체 — 지우기는 막지만 모의 실행은 된다(지우지 않으므로)
        sid2 = scan({"period": {"basis": "m", "start": 1, "end": None}})
        st, j = post("/api/settings", {"find_delete": True}, tok)
        assert st == 200, (st, j)
        st, j = post("/api/find/delete/prepare", {"scan_id": sid2, "path": root}, tok)
        assert st == 403 and not j["ok"], (st, j)
        st, j = post("/api/find/delete/dry", {"scan_id": sid2, "sample": 100}, tok)
        assert st == 200 and j["ok"], (st, j)
        dry2 = wait_dry(sid2)
        assert dry2["state"] == "done" and not dry2["all"] and 100 <= dry2["checked"] <= 100 + FDEL.BATCH, dry2
        assert dry2["count"] == n0 - 1 and status(sid)["dry"]["count"] == 100, "스캔마다 마지막 결과를 따로 기억"   # 링크 1개는 대상이 아님
        # 실제로 100개 지운 뒤에는 그 속도로도 추정한다
        st, j = post("/api/find/delete/prepare", {"scan_id": sid, "path": root, "limit": 100, "workers": 2}, tok)
        assert st == 200 and j["ok"], (st, j)
        job = wait_job(sid, ("ready",))
        st, j = post("/api/find/delete/start", {"scan_id": sid, "job": job["id"], "count": job["count"]}, tok)
        assert st == 200 and j["ok"], (st, j)
        job = wait_job(sid, ("done",))
        assert job["deleted"] == 100, job
        st, j = post("/api/find/delete/dry", {"scan_id": sid, "sample": "all", "workers": 2}, tok)
        dry = wait_dry(sid)
        e = dry["est"]
        assert dry["count"] == n - 100 and dry["already"] == 100, (dry["count"], dry["already"])
        assert e["real_secs"] is not None and e["real_from"]["deleted"] == 100 and e["real_from"]["workers"] == 2, e
        assert _nfiles(root) == n0 - 100
        # 도는 동안: 다른 시작 거절 · 그 스캔 삭제 거절 · 지우기를 시작하면 모의 실행이 멈춤 · 지우는 중에는 모의 실행 거절
        with _Slow(0.006):
            st, j = post("/api/find/delete/dry", {"scan_id": sid, "sample": "all", "workers": 1}, tok)
            assert st == 200 and j["ok"], (st, j)
            st2, j2 = post("/api/find/delete/dry", {"scan_id": sid2, "sample": "all"}, tok)
            assert st2 in (400, 409) and not j2["ok"], (st2, j2)
            assert status(sid2)["dry_other"]["scan_id"] == sid and status(sid)["dry_other"] is None
            st, j = post("/api/scan/delete", {"scan_id": sid}, tok)
            assert not j.get("ok") and "모의 실행" in j.get("reason", ""), (st, j)
            st, j = post("/api/find/delete/prepare", {"scan_id": sid, "path": root + "/d05", "workers": 1}, tok)   # d00 은 위에서 지움
            assert st == 200 and j["ok"], (st, j)
            job = wait_job(sid, ("ready",))
            assert status(sid)["dry"]["state"] in ("counting", "checking"), "세는 것만으로는 모의 실행을 멈추지 않는다"
            st, j = post("/api/find/delete/start", {"scan_id": sid, "job": job["id"], "count": job["count"]}, tok)
            assert st == 200 and j["ok"], (st, j)
            assert status(sid)["dry"]["state"] == "cancelled", status(sid)["dry"]["state"]      # 실제 지우기가 먼저다
            st, j = post("/api/find/delete/dry", {"scan_id": sid, "sample": "all"}, tok)
            assert st == 409 and "지우는 중" in j.get("reason", ""), (st, j)
            wait_job(sid, ("done",))
        # 그만두기(서버 길)
        with _Slow(0.006):
            st, j = post("/api/find/delete/dry", {"scan_id": sid, "sample": "all", "workers": 1}, tok)
            assert st == 200 and j["ok"], (st, j)
            st, j = post("/api/find/delete/dry/cancel", {"scan_id": sid, "job": j["dry"]["id"]})   # 로그인 없이
            assert st == 200 and j["ok"], (st, j)
            assert wait_dry(sid)["state"] == "cancelled"
        logs = []
        for dp, _, fs in os.walk(os.path.join(d, "data")):
            logs += [os.path.join(dp, f) for f in fs if "audit" in f]
        txt = ""
        for p in logs:
            with open(p, encoding="utf-8", errors="replace") as fh:
                txt += fh.read()
        assert "find_delete_dry" in txt and "find_delete_dry_done" in txt and "find_delete_dry_cancelled" in txt, "감사 로그"
    finally:
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()
        shutil.rmtree(d, ignore_errors=True)
    print("E 서버: 로그인·요청 검사 · 꺼져 있어도 됨 · 결과가 실제와 같음 · 실제 기록으로 추정 · 지우기와 겹치지 않음 OK")


# ---------------------------------------------------------------- F
def check_f_scope_path() -> None:
    root = "/mnt/nas01/projects"
    ok = {None: root, "": root, "   ": root, root: root, root + "/": root, root + "//": root, root + "/.": root,
          root + "/./": root, root + "/a": root + "/a", root + "/a/": root + "/a", root + "//a": root + "/a",
          root + "/a/./b": root + "/a/b", root + "/a//b/": root + "/a/b", "//mnt/nas01/projects/a": root + "/a",
          root + "/a b ": root + "/a b ", root + "/...": root + "/..."}
    for raw, want in ok.items():
        assert FF.scope_path(raw, root) == want, (raw, FF.scope_path(raw, root), want)
    for bad in ("/etc", "/mnt/nas01", "/mnt/nas01/projects2", root + "/..", root + "/a/../..", root + "/a/../b",
                "mnt/nas01/projects", "a", "./a", " " + root, root + " ", root + "/a\0b", 7, True, [root], {"p": root}):
        assert FF.scope_path(bad, root) is None, (bad, FF.scope_path(bad, root))
    assert FF.scope_path("/", "/") == "/" and FF.scope_path("/a/./b/", "/") == "/a/b"            # 스캔 경로가 / 일 때
    for raw in ("/a/b", "/a/b/", "/a/b/.", "//a//b/./", ""):       # 스캔 경로가 / 로 끝나 있어도 '스캔 경로 자신'은 그 글 그대로
        assert FF.scope_path(raw, "/a/b/") == "/a/b/", (raw, FF.scope_path(raw, "/a/b/"))
    assert FF.scope_path("/a/b/c/", "/a/b/") == "/a/b/c" and FF.scope_path("/a/bc", "/a/b/") is None
    src = _read("server.py")
    assert src.count("findmod.scope_path(") >= 2 and "def _find_scope(" in src, "목록·지우기·모의 실행이 같은 정리를 쓴다"
    print("F 경로 표기: 끝의 / · 겹친 / · . 정리 · .. · 상대 경로 · 밖은 거절 OK")


# ---------------------------------------------------------------- G
class _St:
    def __init__(self, m_ns, c_ns=0):
        self.st_mtime_ns, self.st_ctime_ns = m_ns, c_ns
        self.st_mtime, self.st_ctime = m_ns / 1e9, c_ns / 1e9


def check_g_ns_boundary() -> None:
    ns = 1000000000
    t0, t1 = 1700000000, 1700000059
    f = FF.time_filter({"basis": "m", "start": t0, "end": t1})
    cases = ((t0 * ns - 1, False), (t0 * ns, True), (t1 * ns, True), (t1 * ns + 999999999, True),
             (t1 * ns + 999999880, True), ((t1 + 1) * ns, False))                               # 끝 초의 마지막 나노초까지
    for m_ns, want in cases:
        got = f("/x", _St(m_ns))
        assert (got is not None) == want, (m_ns - t0 * ns, got, want)
    fc = FF.time_filter({"basis": "c", "start": None, "end": t1})
    assert fc("/x", _St(0, t1 * ns + 999999999)) == t1 and fc("/x", _St(0, (t1 + 1) * ns)) is None   # 둘째 시각 = 초
    orig = FF._ftimes.btime_ns
    try:
        for b_ns, want in ((t1 * ns + 999999999, True), ((t1 + 1) * ns, False), (t0 * ns, True), (t0 * ns - 1, False)):
            FF._ftimes.btime_ns = lambda p, v=b_ns: v
            got = FF.time_filter({"basis": "b", "start": t0, "end": t1})("/x", _St(0))
            assert (got is not None) == want, (b_ns, got)
        FF._ftimes.btime_ns = lambda p: None                      # 생성 시각을 모르는 파일
        assert FF.time_filter({"basis": "b", "start": t0, "end": t1})("/x", _St(t0 * ns)) is None
        assert FF.time_filter({"basis": "mb", "start": t0, "end": t1})("/x", _St(t1 * ns + 999999999)) == 0
    finally:
        FF._ftimes.btime_ns = orig
    # 끝에서 끝 — 실제 파일의 수정 시각을 나노초까지 정해 놓고 스캔으로 찾는다
    d = tempfile.mkdtemp(prefix="iu260g_")
    try:
        root, fdir = d + "/r", d + "/found"
        os.makedirs(root)
        want = set()
        for name, m_ns, inside in (("before", t0 * ns - 1, False), ("start", t0 * ns, True), ("last_ns", t1 * ns + 999999999, True),
                                   ("last_120", t1 * ns + 999999880, True), ("after", (t1 + 1) * ns, False)):
            p = "%s/%s.bin" % (root, name)
            with open(p, "w") as fh:
                fh.write("x")
            os.utime(p, ns=(m_ns, m_ns))
            if os.stat(p).st_mtime_ns != m_ns:
                print("G 건너뜀(끝에서 끝): 이 파일 시스템은 나노초 시각을 그대로 두지 않음")
                want = None
                break
            if inside:
                want.add(name + ".bin")
        if want is not None:
            r = _find(root, fdir, {"period": {"basis": "m", "start": t0, "end": t1}})
            got = set(x["name"] for x in FF.list_found(fdir, root, None, 0, 100))
            assert r["find"]["total"] == len(want) and got == want, (r["find"]["total"], got, want)
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("G 기간 끝 경계: 끝 초의 마지막 나노초까지 듦 · 다음 초는 빠짐(수정·변경·생성) OK")


# ---------------------------------------------------------------- H
def check_h_ui_docs() -> None:
    html = _read("dashboard.html")
    for s in ('data-fdel="open-dry"', 'data-fdel="dry-start"', 'data-fdel="dry-cancel"', "foundDrySample", "_fdryResult",
              "모의 실행(지우지 않음)…", "전부 지우는 데 걸리는 시간(추정)", 'call("dry", body)', 'call("dry/cancel"', "이보다 오래",
              "지우지 않고는 잴 수 없습니다", "그만두기 전까지"):
        assert s in html, s
    en = _read("i18n_en.js")
    for s in ("모의 실행(지우지 않음)…", "모의 실행 시작", "전부 지우는 데 걸리는 시간(추정)"):
        assert '"%s"' % s in en, s
    src = _read("server.py")
    assert '"/api/find/delete/dry"' in src and "finddry.stop_all" in src and "find_delete_why(row, fi, dry=True)" in src
    assert src.count("with self._dry_gate:") == 3, "모의 실행 시작과 지우기 시작·이어하기·스스로 이어 하기(2.11.0)가 같은 잠금을 잡는다"
    v = tuple(int(x) for x in __version__.split(".")[:2])
    assert v >= (2, 6) and SCHEMA_VERSION == 17, (__version__, SCHEMA_VERSION)                   # 스키마는 그대로
    ch = _read("CHANGELOG.md", REPO)
    assert "## [2.6.0]" in ch and "모의 실행" in ch and "/api/find/delete/dry" in ch and "나노초" in ch, "CHANGELOG"
    ug = _read(os.path.join("docs", "USER_GUIDE.md"), REPO)
    assert "모의 실행" in ug and "/api/find/delete/dry" in ug, "USER_GUIDE"
    assert "finddry.py" in _read("README.md", REPO), "README"
    assert "2.6.0" in _read(os.path.join("docs", "PROMPT_HISTORY.md"), REPO)
    print("H 화면·문서·버전 OK (%s)" % __version__)


def main() -> int:
    check_a_plan()
    check_b_estimate()
    check_c_check_one()
    check_d_runner()
    check_e_server()
    check_f_scope_path()
    check_g_ns_boundary()
    check_h_ui_docs()
    print("\n2.6.0 회귀: 전부 통과")
    return 0


if __name__ == "__main__":
    sys.exit(main())
