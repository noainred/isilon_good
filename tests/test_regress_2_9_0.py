#!/usr/bin/env python3
"""2.9.0 회귀 — 찾은 목록을 서버의 디스크에 저장(내려받지 않고)
(사용자 요청: "서버 로컬에 export 하는 기능 추가").

A 저장 함수(findsave) — 이름(만든 때 · 겹치면 번호 · 압축 꼬리) · 스캔마다의 하위 폴더 · 쓴 내용이 그대로 · 실행 권한 없음 ·
   있는 파일을 덮어쓰지 않는다 · 읽다 실패/디스크가 참/그만두기/서버 내림 때 쓰던 파일(.part)이 남지 않는다 ·
   한 번에 하나 · 없어진 파일 표시 · 기억하는 결과 수의 상한 · 감사 기록 · 빈 곳이 하한 아래면 쓰지 않는다 ·
   작업 스레드를 못 띄우거나 감사 기록이 실패해도 저장이 막히거나 결과가 바뀌지 않는다
B 서버 — 로그인 필요(그만두기·상태는 아님) · 네 형식 × (압축 없음·zip·gz) × 옵션으로 저장한 파일이 내려받은 것과 같다 ·
   내려받기와 같은 거절 사유(쓰지 않는다) · 도는 중의 진행·겹침 거절·그만두기 · 지운 기록 · 목록 폴더가 없으면 404(내려받기도) ·
   설정(내보내기 폴더)·폴더 확인 · 본문 값의 꼴 검사 · 빈 곳 하한 · 찾은 목록 저장 폴더 안쪽은 거절
C 화면·문서·버전
직접 실행: python3 tests/test_regress_2_9_0.py
"""
import errno
import gzip
import io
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
import zipfile

HERE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "isilon_usage")
REPO = os.path.dirname(HERE)
sys.path.insert(0, REPO)

from isilon_usage import server as SV  # noqa: E402
from isilon_usage import audit as AU, findfiles as FF, findexport as FX, findsave as FS  # noqa: E402
from isilon_usage import SCHEMA_VERSION, __version__  # noqa: E402


def _read(name, base=HERE):
    with open(os.path.join(base, name), encoding="utf-8") as f:
        return f.read()


def _plan(chunks, name="found_scan7.csv", pack=None, fmt="csv", head=b""):
    """저장 함수에 넘기는 계획(findexport.plan 과 같은 모양). chunks: 바이트 조각들 또는 부르면 조각을 주는 함수."""
    return {"name": name, "ctype": "text/csv", "pack": pack, "fmt": fmt, "head": head,
            "open": chunks if callable(chunks) else (lambda: iter(chunks))}


def _wait(sv, fdir, states=("done", "cancelled", "error"), secs=20.0):
    end = time.time() + secs
    while time.time() < end:
        s = sv.status(fdir)
        if s and s["state"] in states:
            return s
        time.sleep(0.005)
    raise AssertionError("저장이 끝나지 않음: %r" % (sv.status(fdir),))


# ---------------------------------------------------------------- A
def check_a_unit() -> None:
    d = tempfile.mkdtemp(prefix="iu290a_")
    keep0, write0, link0 = FS.KEEP_LAST, FS._write_all, os.link
    every0, free0, tstart0 = FS.CHECK_FREE_EVERY, FS.free_bytes, threading.Thread.start
    try:
        # ---- 이름: 만든 때를 넣고, 겹치면 번호, 압축하면 꼬리
        st = "20261211-101500"
        assert FS.disk_name("found_scan12.csv", None, st) == "found_scan12_20261211-101500.csv"
        assert FS.disk_name("found_scan12_rm.sh", "gz", st) == "found_scan12_rm_20261211-101500.sh.gz"
        assert FS.disk_name("found_scan12_paths0.txt", "zip", st, 3) == "found_scan12_paths0_20261211-101500-3.txt.zip"
        assert FS.disk_name("deleted_scan12.csv", None, st, 2) == "deleted_scan12_20261211-101500-2.csv"
        assert FS.disk_name("noext", None, st) == "noext_20261211-101500"
        # ---- 하위 폴더: 목록 폴더와 같은 이름. 이름이 이상하면 scan<번호>(고른 폴더 밖으로 나가지 않는다)
        assert FS.sub_dir("/e", "/data/found/0012_2026-12-11", 12) == "/e/0012_2026-12-11"
        assert FS.sub_dir("/e", "/data/found/0012_2026-12-11/", 12) == "/e/0012_2026-12-11"
        for odd in ("", "/", "/x/..", "/x/.", "/x/한글", "/x/a b", "/x/" + "a" * 100, "/x/-rf", "/x/.hidden"):
            assert FS.sub_dir("/e", odd, 12) == "/e/scan12", odd
        # ---- 임시 파일 만들기: 있는 이름(제 이름·임시 이름·링크)은 건드리지 않고 다음 번호로
        cd = d + "/create"
        os.makedirs(cd)
        with open(cd + "/found_scan7_S.csv", "wb") as fh:
            fh.write(b"old")
        os.symlink(d + "/elsewhere", cd + "/found_scan7_S-2.csv.part")       # 임시 이름 자리에 링크(가리키는 곳 없음)
        final, tmp, fd = FS._create(cd, "found_scan7.csv", None, "S")
        os.close(fd)
        assert final == cd + "/found_scan7_S-3.csv" and tmp == final + FS.PART_EXT, final
        assert open(cd + "/found_scan7_S.csv", "rb").read() == b"old" and not os.path.exists(d + "/elsewhere")
        assert os.path.islink(cd + "/found_scan7_S-2.csv.part")
        os.unlink(tmp)
        # ---- 제 이름으로 내놓기: 그 사이 같은 이름이 생겼으면 덮어쓰지 않고 실패한다
        pd = d + "/publish"
        os.makedirs(pd)

        def mk(name, body):
            with open(pd + "/" + name, "wb") as fh:
                fh.write(body)
            return pd + "/" + name
        FS._publish(mk("a.part", b"new"), pd + "/a")
        assert open(pd + "/a", "rb").read() == b"new" and not os.path.exists(pd + "/a.part")
        mk("b", b"theirs")
        try:
            FS._publish(mk("b.part", b"mine"), pd + "/b")
            raise AssertionError("덮어썼다")
        except FileExistsError:
            pass
        assert open(pd + "/b", "rb").read() == b"theirs"

        def no_link(*a, **k):
            raise OSError(errno.EPERM, "Operation not permitted")
        os.link = no_link                                   # 하드 링크를 못 쓰는 저장소 — 없을 때만 이름을 바꾼다
        try:
            FS._publish(mk("c.part", b"new"), pd + "/c")
            assert open(pd + "/c", "rb").read() == b"new" and not os.path.exists(pd + "/c.part")
            mk("e", b"theirs")
            try:
                FS._publish(mk("e.part", b"mine"), pd + "/e")
                raise AssertionError("덮어썼다")
            except FileExistsError:
                pass
            assert open(pd + "/e", "rb").read() == b"theirs"
        finally:
            os.link = link0

        # ---- 저장 한 번: 내용 그대로 · 이름 · 실행 권한 없음 · 임시 파일이 남지 않는다
        audits = []
        sv = FS.Saver(audit=lambda a, ok, detail="", ip="": audits.append((a, ok, detail, ip)))
        chunks = [b"line%05d\r\n" % i * 20 for i in range(200)]
        raw = b"".join(chunks)
        out = d + "/out/0007_2026-12-11"                    # 아직 없는 폴더 — 저장이 만든다
        r = sv.start(scan_id=7, found_dir="/f/7", what="list", plan=_plan(chunks), out_dir=out, scope="/mnt/x", ip="10.0.0.9")
        # (작은 목록은 답을 만들기 전에 이미 끝나 있을 수 있다 — 프로세서가 꽉 찬 서버에서 그랬다. 2.16.1 부하 시험)
        assert r["ok"] and r["save"]["state"] in ("running", "done") and r["save"]["id"].startswith("save-7-"), r
        s = _wait(sv, "/f/7")
        assert s["state"] == "done" and s["bytes"] == len(raw) and s["err"] is None and s["gone"] is False, s
        assert s["dir"] == out and os.path.dirname(s["file"]) == out and s["what"] == "list" and s["fmt"] == "csv", s
        assert re.match(r"^found_scan7_\d{8}-\d{6}\.csv$", os.path.basename(s["file"])), s["file"]
        assert open(s["file"], "rb").read() == raw and os.listdir(out) == [os.path.basename(s["file"])]
        assert os.stat(s["file"]).st_mode & 0o111 == 0                       # 스크립트라도 실행 권한을 주지 않는다
        assert sv.active() is None and sv.other("/f/8") is None
        # 압축: 풀면 그대로, 이름에 꼬리
        for pack, opener in (("gz", lambda b: gzip.decompress(b)),
                             ("zip", lambda b: zipfile.ZipFile(io.BytesIO(b)).read("found_scan7_rm.sh"))):
            r = sv.start(scan_id=7, found_dir="/f/7", what="list", plan=_plan(chunks, "found_scan7_rm.sh", pack, "sh"),
                         out_dir=out)
            assert r["ok"], r
            s = _wait(sv, "/f/7")
            assert s["state"] == "done" and s["pack"] == pack and s["file"].endswith(".sh" + FX.PACK_SUFFIX[pack]), s
            body = open(s["file"], "rb").read()
            assert opener(body) == raw and s["bytes"] == len(body) < len(raw) and os.stat(s["file"]).st_mode & 0o111 == 0
        # 잇달아 여러 번 — 같은 초에 만들어도 서로 다른 파일이다(덮어쓰지 않는다)
        before = set(os.listdir(out))
        made = []
        for _ in range(4):
            assert sv.start(scan_id=7, found_dir="/f/7", what="list", plan=_plan(chunks), out_dir=out)["ok"]
            made.append(_wait(sv, "/f/7")["file"])
        assert len(set(made)) == 4 and not (set(os.path.basename(m) for m in made) & before), made
        assert all(open(m, "rb").read() == raw for m in made)
        assert not [n for n in os.listdir(out) if n.endswith(FS.PART_EXT)]
        # 없어진 파일 — 저장한 뒤 옮기거나 지웠으면 있다고 보이지 않는다
        os.unlink(made[-1])
        assert sv.status("/f/7")["gone"] is True and sv.status("/f/7")["state"] == "done"

        # ---- 실패하면 쓰던 파일을 지운다: 목록을 읽다 오류 · 디스크가 참 · 폴더를 만들 수 없음
        def boom():
            yield b"a" * 1000
            yield b"b" * 1000
            raise RuntimeError("조각을 읽지 못함")
        o2 = d + "/out/err"
        assert sv.start(scan_id=8, found_dir="/f/8", what="list", plan=_plan(boom), out_dir=o2)["ok"]
        s = _wait(sv, "/f/8")
        assert s["state"] == "error" and "목록을 읽다 실패" in s["err"] and "조각을 읽지 못함" in s["err"], s
        assert s["file"] is None and os.listdir(o2) == [] and "gone" not in s, (s, os.listdir(o2))
        for code, word in ((errno.ENOSPC, "빈 곳이 없습니다"), (getattr(errno, "EDQUOT", None), "할당량")):
            if code is None:
                continue
            n = [0]

            def full(fd, b, _code=code, _n=n):
                _n[0] += 1
                if _n[0] >= 3:
                    raise OSError(_code, os.strerror(_code))
                write0(fd, b)
            FS._write_all = full
            try:
                assert sv.start(scan_id=8, found_dir="/f/8", what="list", plan=_plan(chunks), out_dir=o2)["ok"]
                s = _wait(sv, "/f/8")
            finally:
                FS._write_all = write0
            assert s["state"] == "error" and word in s["err"] and "지웠습니다" in s["err"] and s["bytes"] > 0, s
            assert os.listdir(o2) == [], os.listdir(o2)
        with open(d + "/afile", "wb") as fh:
            fh.write(b"x")
        assert sv.start(scan_id=8, found_dir="/f/8", what="list", plan=_plan(chunks), out_dir=d + "/afile/sub")["ok"]
        s = _wait(sv, "/f/8")
        assert s["state"] == "error" and "파일을 쓰지 못했습니다" in s["err"] and open(d + "/afile", "rb").read() == b"x", s

        # ---- 한 번에 하나 · 그만두기 → 쓰던 파일을 지운다
        gate = threading.Event()

        def slow():
            yield b"a" * 1000
            gate.wait(20)
            yield b"b" * 1000
        o3 = d + "/out/slow"
        r = sv.start(scan_id=9, found_dir="/f/9", what="list", plan=_plan(slow), out_dir=o3)
        assert r["ok"], r
        end = time.time() + 10
        while time.time() < end and sv.status("/f/9")["bytes"] < 1000:
            time.sleep(0.005)
        s = sv.status("/f/9")
        assert s["state"] == "running" and s["bytes"] == 1000 and s["file"] is None, s
        assert [n for n in os.listdir(o3) if n.endswith(FS.PART_EXT)] and len(os.listdir(o3)) == 1   # 임시 이름으로만 있다
        busy = sv.start(scan_id=9, found_dir="/f/9", what="list", plan=_plan(chunks), out_dir=o3)
        assert busy["ok"] is False and busy["_status"] == 409 and busy["busy"] == {"scan_id": 9, "state": "running"}, busy
        busy = sv.start(scan_id=10, found_dir="/f/10", what="list", plan=_plan(chunks), out_dir=o3)
        assert busy["ok"] is False and busy["_status"] == 409, busy
        assert sv.other("/f/10") == {"scan_id": 9, "state": "running"} and sv.other("/f/9") is None
        assert sv.cancel("save-0-0-0")["ok"] is False                        # 다른 작업의 번호로는 멈추지 않는다
        assert sv.cancel(r["save"]["id"], ip="10.0.0.7")["ok"]
        gate.set()
        s = _wait(sv, "/f/9")
        assert s["state"] == "cancelled" and s["file"] is None and os.listdir(o3) == [], (s, os.listdir(o3))
        assert sv.cancel()["ok"] is False and sv.active() is None            # 돌고 있지 않으면 그렇게 답한다
        # 서버를 내릴 때 — 쓰던 것을 멈추고 임시 파일을 지운다
        gate.clear()
        assert sv.start(scan_id=9, found_dir="/f/9", what="list", plan=_plan(slow), out_dir=o3)["ok"]
        end = time.time() + 10
        while time.time() < end and not os.listdir(o3):
            time.sleep(0.005)
        assert len(os.listdir(o3)) == 1
        threading.Timer(0.1, gate.set).start()
        sv.stop_all(10.0)
        assert sv.status("/f/9")["state"] == "cancelled" and os.listdir(o3) == []
        sv.stop_all(1.0)                                                      # 돌고 있지 않아도 된다

        # ---- 감사 기록: 시작 · 끝(상태별). 실패만 ok=False
        acts = [a[0] for a in audits]
        for a in ("find_export_save", "find_export_save_done", "find_export_save_cancelled", "find_export_save_error"):
            assert a in acts, (a, acts)
        assert all(ok is (a != "find_export_save_error") for a, ok, _d, _ip in audits), audits
        first = audits[0]
        assert first[0] == "find_export_save" and "scan=7" in first[2] and out in first[2] and first[3] == "10.0.0.9", first
        assert [a for a in audits if a[0] == "find_export_save_cancelled"][0][3] == "10.0.0.7"   # 멈춘 사람의 주소

        # ---- 마지막 결과는 목록 폴더마다, 정한 수까지만 기억한다
        FS.KEEP_LAST = 3
        sv2 = FS.Saver()
        for k in range(5):
            assert sv2.start(scan_id=k + 1, found_dir="/k/%d" % k, what="deleted",
                             plan=_plan([b"x"], "deleted_scan%d.csv" % (k + 1)), out_dir=d + "/out/keep")["ok"]
            assert _wait(sv2, "/k/%d" % k)["what"] == "deleted"
        assert [sv2.status("/k/%d" % k) is not None for k in range(5)] == [False, False, True, True, True]
        assert sv2.status("/none") is None
        FS.KEEP_LAST = keep0

        # ---- 빈 곳 하한: 아래면 쓰지 않는다 · 쓰는 동안 아래로 내려가면 멈추고 쓰던 파일을 지운다
        assert FS.low_space_why(None, 100) is None and FS.low_space_why(100, 100) is None and FS.low_space_why(5, 0) is None
        assert "빈 곳이 256 MB 아래" in FS.low_space_why(10 << 20, 256 << 20) and "지금 10 MB" in FS.low_space_why(10 << 20, 256 << 20)
        assert isinstance(FS.free_bytes(d + "/not/yet/there"), int) and FS.free_bytes(d + "/not/yet/there") > 0   # 없는 폴더는 윗폴더로
        o5 = d + "/out/low"
        sv3 = FS.Saver()
        assert sv3.start(scan_id=11, found_dir="/f/11", what="list", plan=_plan(chunks), out_dir=o5, min_free=1 << 62)["ok"]
        s = _wait(sv3, "/f/11")
        assert s["state"] == "error" and "빈 곳이" in s["err"] and "지웠습니다" in s["err"] and s["bytes"] == 0, s
        assert os.listdir(o5) == []
        calls = [0]

        def shrinking(path):                                 # 처음 두 번은 넉넉하고 그 뒤로는 모자라다
            calls[0] += 1
            return (1 << 40) if calls[0] <= 2 else 1000
        FS.free_bytes, FS.CHECK_FREE_EVERY = shrinking, 1500
        try:
            assert sv3.start(scan_id=11, found_dir="/f/11", what="list", plan=_plan(chunks), out_dir=o5, min_free=1 << 20)["ok"]
            s = _wait(sv3, "/f/11")
        finally:
            FS.free_bytes, FS.CHECK_FREE_EVERY = free0, every0
        assert s["state"] == "error" and "빈 곳이" in s["err"] and 0 < s["bytes"] < len(raw), s
        assert os.listdir(o5) == [], os.listdir(o5)
        assert sv3.start(scan_id=11, found_dir="/f/11", what="list", plan=_plan(chunks), out_dir=o5, min_free=1)["ok"]
        assert _wait(sv3, "/f/11")["state"] == "done"                    # 하한 위면 그대로 저장한다

        # ---- 작업 스레드를 못 띄워도 '도는 중'으로 남지 않는다(남으면 다음 저장을 모두 막는다)
        def no_thread(self):
            raise RuntimeError("can't start new thread")
        threading.Thread.start = no_thread
        try:
            r = sv3.start(scan_id=11, found_dir="/f/11", what="list", plan=_plan(chunks), out_dir=o5)
        finally:
            threading.Thread.start = tstart0
        assert r["ok"] is False and r["_status"] == 500 and "시작하지 못했습니다" in r["reason"], r
        assert sv3.active() is None and sv3.status("/f/11")["state"] == "error"
        assert sv3.start(scan_id=11, found_dir="/f/11", what="list", plan=_plan(chunks), out_dir=o5)["ok"]
        assert _wait(sv3, "/f/11")["state"] == "done"

        # ---- 감사 기록이 실패해도 저장은 그대로 끝나고 결과도 그대로다
        def bad_audit(*a, **k):
            raise RuntimeError("감사 기록 실패")
        sv4 = FS.Saver(audit=bad_audit)
        assert sv4.start(scan_id=12, found_dir="/f/12", what="list", plan=_plan(chunks), out_dir=d + "/out/aud")["ok"]
        s = _wait(sv4, "/f/12")
        assert s["state"] == "done" and s["err"] is None and open(s["file"], "rb").read() == raw, s
        assert sv4.active() is None
    finally:
        FS.KEEP_LAST, FS._write_all, os.link = keep0, write0, link0
        FS.CHECK_FREE_EVERY, FS.free_bytes, threading.Thread.start = every0, free0, tstart0
        shutil.rmtree(d, ignore_errors=True)
    print("A 저장 함수: 이름·하위 폴더 · 내용 그대로 · 덮어쓰지 않음 · 실패·그만두기·내림 때 쓰던 파일 없음 · 한 번에 하나 · "
          "없어진 파일 표시 · 감사 기록 · 빈 곳 하한 · 스레드·감사 실패에도 막히지 않음 OK")


# ---------------------------------------------------------------- B
def _tree(root):
    for top in ("a", "b", "c"):
        for sub in ("x", "y"):
            dd = "%s/%s/%s" % (root, top, sub)
            os.makedirs(dd)
            for k in range(50):
                with open("%s/f%02d.%s" % (dd, k, "log" if k % 5 else "dat"), "w") as fh:
                    fh.write("x" * (10 + k))
    for nm in ("띄어 쓴 이름.log", "it's \"quoted\".log", "한글,쉼표.log", "=수식.log", "$var `cmd`.log"):
        with open(root + "/a/x/" + nm, "w") as fh:
            fh.write("odd")


def check_b_server() -> None:
    d = tempfile.mkdtemp(prefix="iu290b_")
    httpd = None
    write0, minfree0 = FS._write_all, FF.MIN_FREE_BYTES
    try:
        root = d + "/mnt/nas01/projects"
        _tree(root)
        data = os.path.join(d, "data")
        httpd = SV.serve(data, host="127.0.0.1", port=0, enable_scan=True)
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
                with urllib.request.urlopen(base + path, timeout=60) as r:
                    return r.status, r.headers, r.read()
            except urllib.error.HTTPError as e:
                return e.code, e.headers, e.read()

        def getj(path):
            return json.loads(get(path)[2].decode())

        def wait_done(sid):
            end = time.time() + 60
            while time.time() < end:
                sc = getj("/api/scans")
                if [s for s in sc["scans"] if s["id"] == sid and s["status"] == "done"] and sid not in sc["running"]:
                    return
                time.sleep(0.05)
            raise AssertionError("스캔이 끝나지 않음")

        def scan(find):
            st, j = post("/api/scan/start", {"path": root, "engine": "pscan", "find": find})
            assert st == 200 and j["ok"], (st, j)
            wait_done(j["scan_id"])
            return j["scan_id"]

        def status(sid):
            return getj("/api/find/export/save/status?scan=%d" % sid)

        def wait_save(sid, states=("done", "cancelled", "error")):
            end = time.time() + 30
            while time.time() < end:
                s = status(sid)
                if s["save"] and s["save"]["state"] in states:
                    return s["save"]
                time.sleep(0.01)
            raise AssertionError("저장이 끝나지 않음: %r" % (status(sid),))

        def unpack(b, pack, name):
            if pack == "gz":
                return gzip.decompress(b)
            if pack == "zip":
                with zipfile.ZipFile(io.BytesIO(b)) as zf:
                    assert zf.testzip() is None and zf.namelist() == [name], zf.namelist()
                    return zf.read(name)
            return b

        def query(args):
            return "".join("&%s=%s" % (k, urllib.request.quote(("1" if v else "0") if isinstance(v, bool) else str(v)))
                           for k, v in args.items())

        stamp = re.compile(rb"\xeb\xa7\x8c\xeb\x93\xa0 \xeb\x95\x8c \d{4}-\d\d-\d\d \d\d:\d\d:\d\d")   # '만든 때 <시각>'

        def norm(b):
            return stamp.sub(b"T", b)

        def files(folder):
            return sorted(os.listdir(folder)) if os.path.isdir(folder) else []

        sid = scan({"patterns": ["*.log", "*.dat"]})
        fdir = getj("/api/find/summary?scan=%d" % sid)["find"]["dir"]
        exp = os.path.join(data, "export", os.path.basename(fdir))           # 기본 폴더 아래, 목록 폴더와 같은 이름

        # ---- 로그인이 있어야 시작한다(쓰는 작업). 상태 보기·그만두기는 누구나
        st, j = post("/api/find/export/save", {"scan_id": sid})
        assert st == 401 and not j.get("ok"), (st, j)                         # 비밀번호를 아직 만들지 않았다
        ctl.setup_op_password("test1234")
        tok = ctl.unlock("test1234")["token"]
        st, j = post("/api/find/export/save", {"scan_id": sid})
        assert st == 401 and j.get("reason") == "locked", (st, j)
        st, j = post("/api/find/export/save", {"scan_id": sid}, "wrong-token")
        assert st == 401, (st, j)
        assert files(exp) == []                                               # 거절하면 아무것도 쓰지 않는다
        st, j = post("/api/find/export/save/cancel", {})
        assert st == 400 and j["ok"] is False and "돌고 있지 않습니다" in j["reason"], (st, j)
        s0 = status(sid)
        assert s0["ok"] and s0["save"] is None and s0["save_other"] is None and s0["save_can"] is True, s0
        assert s0["save_dir"] == exp and isinstance(s0["save_free"], int) and s0["save_free"] > 0, s0

        # ---- 네 형식 × (압축 없음·zip·gz) × 옵션 — 저장한 파일(을 푼 것)이 내려받은 것과 같다
        n_saved = 0
        optsets = ({}, {"path": root + "/a", "pi": 0}, {"prefix": "/ifs/data/projects", "todo": False, "files": False})
        for fmt in FX.FORMATS:
            for opts in optsets + (({"rm": "rf", "guard": False},) if fmt == "sh" else ()):
                plain = get("/api/find/export?scan=%d&fmt=%s%s" % (sid, fmt, query(opts)))
                assert plain[0] == 200 and plain[2], (fmt, opts, plain[0])
                name = "found_scan%d%s" % (sid, FX.SUFFIX[fmt])
                for pack in (None, "zip", "gz"):
                    body = dict(opts, scan_id=sid, fmt=fmt)
                    if pack:
                        body["compress"] = pack
                    st, j = post("/api/find/export/save", body, tok)
                    # (작은 목록은 답을 만들기 전에 이미 끝나 있을 수 있다 — 느린 서버에서 그랬다. 2.16.1 부하 시험)
                    assert st == 200 and j["ok"] and j["save"]["state"] in ("running", "done"), (fmt, opts, pack, st, j)
                    v = wait_save(sid)
                    assert v["state"] == "done" and v["fmt"] == fmt and v["pack"] == pack and v["what"] == "list", v
                    assert v["id"] == j["save"]["id"] and v["gone"] is False and v["dir"] == exp, v
                    stem, ext = name.rsplit(".", 1)
                    pat = r"^%s_\d{8}-\d{6}(-\d+)?\.%s%s$" % (re.escape(stem), ext, re.escape(FX.PACK_SUFFIX.get(pack, "")))
                    assert os.path.dirname(v["file"]) == exp and re.match(pat, os.path.basename(v["file"])), v["file"]
                    on_disk = open(v["file"], "rb").read()
                    assert v["bytes"] == len(on_disk) and os.stat(v["file"]).st_mode & 0o111 == 0, v
                    assert norm(unpack(on_disk, pack, name)) == norm(plain[2]), (fmt, opts, pack)
                    n_saved += 1
        assert len(files(exp)) == n_saved and not [n for n in files(exp) if n.endswith(FS.PART_EXT)]   # 하나도 덮어쓰지 않았다
        assert files(os.path.join(data, "export")) == [os.path.basename(fdir)]    # 고른 폴더 바로 아래에는 파일을 두지 않는다
        # 본문의 값은 참/거짓·숫자·글자 어느 꼴이어도 내려받기의 주소 인자와 같은 뜻이다
        plain = get("/api/find/export?scan=%d&fmt=paths&todo=1&files=0" % sid)[2]
        for todo, only in ((True, False), (1, 0), ("1", "0"), ("true", "off")):
            st, j = post("/api/find/export/save", {"scan_id": sid, "fmt": "paths", "todo": todo, "files": only}, tok)
            assert st == 200, (todo, only, j)
            assert open(wait_save(sid)["file"], "rb").read() == plain, (todo, only)
        n_saved += 4

        # ---- 내려받기와 같은 거절(같은 준비 함수) — 사유로 답하고 아무것도 쓰지 않는다
        last = status(sid)["save"]
        for body, code, why in (
                ({"scan_id": sid, "fmt": "xls"}, 400, "fmt 는"),
                ({"scan_id": sid, "compress": "rar"}, 400, FX.PACK_WHY),
                ({"scan_id": sid, "what": "deleted", "compress": "7z"}, 400, FX.PACK_WHY),
                ({"scan_id": sid, "what": "everything"}, 400, "what 은"),
                ({"scan_id": sid, "prefix": "relative/x"}, 400, "절대 경로"),
                ({"scan_id": sid, "prefix": "/a/../b"}, 400, ".."),
                ({"scan_id": sid, "fmt": "sh", "rm": "rfv"}, 400, "rm 은"),
                ({"scan_id": sid, "path": "/etc"}, 400, "스캔 경로 밖"),
                ({"scan_id": sid, "path": 5}, 400, "path 는"),
                # 값의 꼴이 다르면 조용히 기본값으로 바꾸지 않는다(리뷰: 목록·소수가 기본값으로 저장됐다)
                ({"scan_id": sid, "fmt": ["sh"]}, 400, "fmt 는 글자"),
                ({"scan_id": sid, "compress": ["zip"]}, 400, "compress 는 글자"),
                ({"scan_id": sid, "prefix": 5}, 400, "prefix 는 글자"),
                ({"scan_id": sid, "fmt": "sh", "rm": {"x": 1}}, 400, "rm 는 글자"),
                ({"scan_id": sid, "fmt": "sh", "todo": 0.0}, 400, "todo 는 참/거짓"),
                ({"scan_id": sid, "fmt": "sh", "guard": [False]}, 400, "guard 는 참/거짓"),
                ({"scan_id": sid, "files": {}}, 400, "files 는 참/거짓"),
                ({"scan_id": sid, "what": "deleted", "compress": 1}, 400, "compress 는 글자"),
                ({"scan_id": sid, "pi": 9}, 400, "pi("),
                ({"scan_id": "1"}, 400, "scan_id 는"),
                ({"scan_id": True}, 400, "scan_id 는"),
                ({}, 400, "scan_id 는"),
                ({"scan_id": 99999}, 404, "그 스캔이 없습니다")):
            st, j = post("/api/find/export/save", body, tok)
            assert st == code and j["ok"] is False and why in j["reason"], (body, st, j)
        sid_c = scan({"patterns": ["*.log"], "list": False})                 # 목록 없이 센 스캔
        st, j = post("/api/find/export/save", {"scan_id": sid_c}, tok)
        assert st == 409 and j["reason"] == FF.COUNT_ONLY_WHY, (st, j)
        sid_n = scan(False)                                                   # 찾기를 하지 않은 스캔
        st, j = post("/api/find/export/save", {"scan_id": sid_n}, tok)
        assert st == 404 and "파일 찾기를 하지 않았습니다" in j["reason"], (st, j)
        assert "save_dir" not in status(sid_n)                                # 찾기가 없으면 저장 값도 없다(다른 찾기 조회와 같다)
        sid_p = scan({"period": {"basis": "m", "start": 1, "end": None}})     # 기간만 — 스캔 경로 전체의 스크립트는 막는다
        st, j = post("/api/find/export/save", {"scan_id": sid_p, "fmt": "sh", "compress": "gz"}, tok)
        assert st == 403 and j["reason"] == FF.BULK_ROOT_WHY, (st, j)
        assert status(sid_p)["save"] is None and files(status(sid_p)["save_dir"]) == []
        st, j = post("/api/find/export/save", {"scan_id": sid_p, "fmt": "sh", "path": root + "/a"}, tok)   # 하위 폴더는 된다
        assert st == 200 and wait_save(sid_p)["state"] == "done", (st, j)
        assert status(sid)["save"] == last and len(files(exp)) == n_saved    # 거절은 앞의 결과·파일을 건드리지 않았다

        # ---- 도는 중: 진행이 보이고(.part), 겹치는 시작은 거절, 그만두면 쓰던 파일을 지운다
        gate = threading.Event()

        def held(fd, b):
            gate.wait(20)
            write0(fd, b)
        FS._write_all = held
        try:
            st, j = post("/api/find/export/save", {"scan_id": sid, "fmt": "csv"}, tok)
            assert st == 200 and j["ok"], (st, j)
            v = status(sid)["save"]
            assert v["state"] == "running" and v["file"] is None and v["bytes"] == 0 and "gone" not in v, v
            end = time.time() + 10
            while time.time() < end and len(files(exp)) == n_saved:
                time.sleep(0.01)
            parts = [n for n in files(exp) if n.endswith(FS.PART_EXT)]
            assert len(parts) == 1 and len(files(exp)) == n_saved + 1, parts   # 임시 이름으로만 있다
            st, j2 = post("/api/find/export/save", {"scan_id": sid, "fmt": "paths"}, tok)
            assert st == 409 and j2["busy"] == {"scan_id": sid, "state": "running"} and "이미 돌고" in j2["reason"], (st, j2)
            st, j2 = post("/api/find/export/save", {"scan_id": sid_p, "fmt": "csv"}, tok)
            assert st == 409, (st, j2)
            so = status(sid_p)
            assert so["save_other"] == {"scan_id": sid, "state": "running"} and so["save"]["state"] == "done", so
            assert status(sid)["save_other"] is None
            st, j2 = post("/api/find/export/save/cancel", {"job": "save-0-0-0"})
            assert st == 400 and j2["ok"] is False, (st, j2)                  # 다른 번호로는 멈추지 않는다
            st, j2 = post("/api/find/export/save/cancel", {"job": j["save"]["id"]})   # 그만두기는 로그인 없이
            assert st == 200 and j2["ok"], (st, j2)
        finally:
            gate.set()
        v = wait_save(sid)
        FS._write_all = write0
        assert v["state"] == "cancelled" and v["file"] is None, v
        assert len(files(exp)) == n_saved and not [n for n in files(exp) if n.endswith(FS.PART_EXT)]
        st, j = post("/api/find/export/save", {"scan_id": sid, "fmt": "csv", "compress": "gz"}, tok)   # 그 뒤 다시 된다
        assert st == 200 and wait_save(sid)["state"] == "done", (st, j)
        n_saved += 1
        # 없어진 파일 — 저장한 뒤 지웠으면 상태가 그렇게 답한다
        v = status(sid)["save"]
        os.unlink(v["file"])
        n_saved -= 1
        assert status(sid)["save"]["gone"] is True

        # ---- 지운 기록(줄별 결과)도 같은 길로 — 내려받은 것과 같다
        ctl.settings["find_delete"] = True
        st, j = post("/api/find/delete/prepare", {"scan_id": sid, "path": root + "/b", "limit": 30, "workers": 2}, tok)
        assert st == 200 and j["ok"], (st, j)
        end = time.time() + 30
        job = None
        while time.time() < end:
            job = getj("/api/find/delete/status?scan=%d" % sid)["job"]
            if job and job["state"] == "ready":
                break
            time.sleep(0.05)
        assert job and job["state"] == "ready" and job["count"] == 30, job
        st, j = post("/api/find/delete/start", {"scan_id": sid, "job": job["id"], "count": 30}, tok)
        assert st == 200 and j["ok"], (st, j)
        end = time.time() + 30
        while time.time() < end:
            job = getj("/api/find/delete/status?scan=%d" % sid)["job"]
            if job["state"] == "done":
                break
            time.sleep(0.05)
        assert job["state"] == "done" and job["deleted"] == 30, job
        rec = get("/api/find/delete/export?scan=%d" % sid)[2]
        assert rec.count(b"\r\n") == 31
        for pack in (None, "zip", "gz"):
            body = {"scan_id": sid, "what": "deleted", "fmt": "sh", "path": "/etc"}      # 지운 기록은 compress 만 본다
            if pack:
                body["compress"] = pack
            st, j = post("/api/find/export/save", body, tok)
            assert st == 200 and j["ok"], (pack, st, j)
            v = wait_save(sid)
            assert v["state"] == "done" and v["what"] == "deleted" and v["fmt"] == "csv" and v["pack"] == pack, v
            assert re.match(r"^deleted_scan%d_\d{8}-\d{6}(-\d+)?\.csv%s$" % (sid, re.escape(FX.PACK_SUFFIX.get(pack, ""))),
                            os.path.basename(v["file"])), v["file"]
            assert unpack(open(v["file"], "rb").read(), pack, "deleted_scan%d.csv" % sid) == rec, pack
            n_saved += 1
        for opts in ({"fmt": "csv"}, {"fmt": "sh", "todo": True}, {"fmt": "paths", "todo": True}):   # 지운 뒤의 목록도 같다
            st, j = post("/api/find/export/save", dict(opts, scan_id=sid), tok)
            assert st == 200, (opts, j)
            assert norm(open(wait_save(sid)["file"], "rb").read()) == norm(
                get("/api/find/export?scan=%d%s" % (sid, query(opts)))[2]), opts
            n_saved += 1
        assert len(files(exp)) == n_saved

        # ---- 감사 기록에 남는다(누가·무엇을·어디에)
        ev = [e for e in AU.tail(data, 2000) if str(e.get("action", "")).startswith("find_export_save")]
        acts = set(e["action"] for e in ev)
        assert {"find_export_save", "find_export_save_done", "find_export_save_cancelled"} <= acts, acts
        assert any(exp in (e.get("detail") or "") for e in ev), ev[:2]

        # ---- 설정: 내보내기 폴더 — 절대 경로 + 실제로 쓸 수 있어야 저장된다
        for bad, why in (("relative/x", "절대 경로"), (5, "문자열"), (d + "/mnt/nas01/projects/a/x/f00.dat/sub", "쓸 수 없습니다")):
            st, j = post("/api/settings", {"settings": {"find_export_dir": bad}}, tok)
            assert st == 400 and j["ok"] is False and why in j["reason"], (bad, st, j)
        custom = d + "/custom export"
        st, j = post("/api/settings", {"settings": {"find_export_dir": custom}}, tok)
        assert st == 200 and j["ok"] and j["settings"]["find_export_dir"] == custom and not j.get("note"), (st, j)
        sj = getj("/api/settings")
        assert sj["server"]["find_export_base"] == custom and sj["server"]["find_export_default"] == os.path.join(data, "export")
        assert status(sid)["save_dir"] == os.path.join(custom, os.path.basename(fdir))
        st, j = post("/api/find/export/save", {"scan_id": sid, "fmt": "csv"}, tok)
        v = wait_save(sid)
        assert v["state"] == "done" and os.path.dirname(v["file"]) == os.path.join(custom, os.path.basename(fdir)), v
        assert open(v["file"], "rb").read() == get("/api/find/export?scan=%d&fmt=csv" % sid)[2]
        assert len(files(exp)) == n_saved                                    # 예전 폴더에는 더 쓰지 않는다
        # 폴더 확인(설정 화면의 단추) — 로그인 필요, kind=export 는 지금의 내보내기 폴더를 본다
        assert post("/api/find/probe", {"kind": "export"})[0] == 401
        st, j = post("/api/find/probe", {"kind": "export"}, tok)
        assert st == 200 and j["ok"] and j["dir"] == custom and j["free_bytes"] > 0, (st, j)
        st, j = post("/api/find/probe", {}, tok)
        assert st == 200 and j["dir"] == os.path.join(data, "found"), (st, j)
        st, j = post("/api/find/probe", {"kind": "export", "dir": "rel"}, tok)
        assert st == 400 and j["ok"] is False, (st, j)
        # 스캔 경로 안쪽도 받는다 — 다만 알린다(그 경로의 용량·찾은 목록에 들어간다)
        st, j = post("/api/settings", {"settings": {"find_export_dir": root + "/_export"}}, tok)
        assert st == 200 and j["ok"] and "내보내기 폴더가 스캔 경로" in j.get("note", ""), (st, j)
        st, j = post("/api/settings", {"settings": {"find_export_dir": ""}}, tok)     # 비우면 기본 폴더로
        assert st == 200 and status(sid)["save_dir"] == exp and not j.get("note"), (st, j)
        # 저장하는 순간 폴더를 쓸 수 없으면 사유로 답한다(작업을 만들지 않는다)
        ctl.settings["find_export_dir"] = root + "/a/x/f00.dat/sub"          # 파일 아래 — 만들 수 없는 폴더
        last = status(sid)["save"]
        st, j = post("/api/find/export/save", {"scan_id": sid}, tok)
        assert st == 400 and "내보내기 폴더(" in j["reason"] and status(sid)["save"] == last, (st, j)
        ctl.settings["find_export_dir"] = ""
        # 디스크의 빈 곳이 하한(찾은 목록 저장과 같은 값) 아래면 시작하지 않는다 — 화면도 같은 사유를 보인다
        FF.MIN_FREE_BYTES = 1 << 62
        try:
            st, j = post("/api/find/export/save", {"scan_id": sid}, tok)
            assert st == 507 and "빈 곳이" in j["reason"] and status(sid)["save"] == last, (st, j)
            sj = status(sid)
            # 사유에 '지금의 빈 곳'이 들어 있어 두 번 물으면 숫자가 다를 수 있다 — 글자 전체가 아니라 같은 종류의 사유인지를 본다
            assert sj["save_can"] is False and "빈 곳이" in sj["save_why"] and "저장하지 않습니다" in sj["save_why"], sj
        finally:
            FF.MIN_FREE_BYTES = minfree0
        assert status(sid)["save_can"] is True and status(sid)["save_why"] is None
        # 찾은 목록 저장 폴더 안쪽에는 내보내지 않는다(프로그램이 관리하는 폴더에 섞인다) — 설정 저장도, 저장 시작도 거절
        fbase = os.path.join(data, "found")
        for inner in (fbase, fbase + "/sub", fdir):
            st, j = post("/api/settings", {"settings": {"find_export_dir": inner}}, tok)
            assert st == 400 and "찾은 목록 저장 폴더" in j["reason"], (inner, st, j)
            ctl.settings["find_export_dir"] = inner                          # 설정 검사를 건너뛰어 들어온 값이어도
            st, j = post("/api/find/export/save", {"scan_id": sid}, tok)
            assert st == 400 and "찾은 목록 저장 폴더" in j["reason"] and status(sid)["save"] == last, (inner, st, j)
            assert status(sid)["save_can"] is False and "찾은 목록 저장 폴더" in status(sid)["save_why"]
            ctl.settings["find_export_dir"] = ""
        st, j = post("/api/settings", {"settings": {"find_dir": d + "/lists", "find_export_dir": d + "/lists/out"}}, tok)
        assert st == 400 and "찾은 목록 저장 폴더" in j["reason"], (st, j)         # 같이 바꾸는 값으로 본다
        assert sorted(n for n in os.listdir(fdir) if not FF.is_ours(n)) == []     # 목록 폴더에는 아무것도 쓰지 않았다

        # ---- 목록 폴더가 없으면(지워졌거나 마운트가 풀림) 404 와 사유 — 머리말만 든 빈 파일을 만들지 않는다(내려받기도 같다)
        sid_m = scan({"patterns": ["*.dat"]})
        fdir_m = getj("/api/find/summary?scan=%d" % sid_m)["find"]["dir"]
        assert get("/api/find/export?scan=%d&fmt=csv" % sid_m)[0] == 200
        shutil.rmtree(fdir_m)
        why = FX.NO_DIR_WHY % fdir_m
        for body in ({"scan_id": sid_m}, {"scan_id": sid_m, "what": "deleted"}):
            st, j = post("/api/find/export/save", body, tok)
            assert st == 404 and j["reason"] == why, (body, st, j)
        for q in ("/api/find/export?scan=%d&fmt=csv", "/api/find/export?scan=%d&fmt=sh&compress=zip",
                  "/api/find/delete/export?scan=%d"):
            st, h, b = get(q % sid_m)
            assert st == 404 and json.loads(b.decode())["reason"] == why, (q, st, b[:80])
        assert files(status(sid_m)["save_dir"]) == []
    finally:
        FS._write_all, FF.MIN_FREE_BYTES = write0, minfree0
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()
        shutil.rmtree(d, ignore_errors=True)
    print("B 서버: 로그인 필요 · 네 형식 × 압축 × 옵션이 내려받기와 같음 · 같은 거절 사유 · 진행·겹침 거절·그만두기 · 지운 기록 · "
          "없는 목록 폴더 404 · 설정·폴더 확인 · 값의 꼴·빈 곳 하한·목록 폴더 안쪽 거절 OK (저장 %d번)" % n_saved)


# ---------------------------------------------------------------- C
def check_c_ui_docs() -> None:
    html = _read("dashboard.html")
    for s in ('id="foundSave"', 'data-fexp="save"', 'id="foundExpSave"', 'data-fexp="save-deleted"', 'data-fexp="save-cancel"',
              'data-fexp="save-copy"', '"/api/find/export/save"', '"/api/find/export/save/cancel"',
              '"/api/find/export/save/status?scan="', "function foundSaveStart(", "function _foundExpErr(", "v.gone",
              'id="setFindExportDir"', 'id="setFindExportDirCheck"', "find_export_dir:",
              '_findDirCheck("setFindExportDirCheck", "setFindExportDir", "setFindExportDirOut", "export")'):
        assert s in html, s
    assert len(re.findall(r'id="foundSave"', html)) == 1 and len(re.findall(r'id="setFindExportDir"', html)) == 1
    en = _read("i18n_en.js")
    for s in ("서버에 저장", "서버에 저장하는 중", "서버에 저장했습니다", "저장을 그만뒀습니다", "서버에 저장하지 못했습니다",
              "서버에 저장을 시작하지 못했습니다", "경로 복사", "저장 위치", "빈 곳", "찾은 목록", "지운 기록",
              "이 파일은 지금 그 자리에 없습니다 — 저장한 뒤 옮겼거나 지웠습니다.",
              "내보내기 폴더(찾은 목록을 서버에 저장) — 비우면"):
        assert ('"%s":' % s) in en, s
    src = _read("server.py")
    # 내려받기와 서버에 저장이 준비 함수 하나를 쓴다 — 서버에 따로 둔 인자 검사가 없다
    assert src.count("findexpmod.plan(") == 2 and src.count("findexpmod.plan_deleted(") == 2, "준비 함수 호출"
    assert "def _pack_arg(" not in src and "def _send_csv_stream(" not in src
    assert "/api/find/export/save" in SV.OP_PROTECTED_POSTS, "로그인 필요 목록"
    assert "/api/find/export/save/cancel" not in SV.OP_PROTECTED_POSTS      # 멈추는 쪽은 막지 않는다
    assert src.count("self.findsave.stop_all(") == 2                          # 내릴 때·다시 켤 때
    fx = _read("findexport.py")
    assert "def plan(" in fx and "def plan_deleted(" in fx and "def pack_arg(" in fx and "NO_DIR_WHY" in fx
    fs = _read("findsave.py")
    assert "O_EXCL" in fs and "O_NOFOLLOW" in fs and "os.fsync(" in fs and "os.link(" in fs
    assert "min_free=findmod.MIN_FREE_BYTES" in src and "def find_export_why(" in src      # 하한은 찾은 목록 저장과 같은 값
    assert "else if (s.save_other) _fd.stimer = setTimeout(foundSaveLoad" in html           # 다른 스캔의 저장이 끝나면 단추가 풀린다
    st = _read("settings.py")
    assert '"find_export_dir": ""' in st
    v = tuple(int(x) for x in __version__.split(".")[:2])
    assert v >= (2, 9) and SCHEMA_VERSION == 17, (__version__, SCHEMA_VERSION)                   # 스키마는 그대로
    ch = _read("CHANGELOG.md", REPO)
    assert "## [2.9.0]" in ch and "서버에 저장" in ch and "find_export_dir" in ch and "/api/find/export/save" in ch, "CHANGELOG"
    ug = _read(os.path.join("docs", "USER_GUIDE.md"), REPO)
    assert "/api/find/export/save" in ug and "서버에 저장" in ug and "내보내기 폴더" in ug, "USER_GUIDE"
    assert "서버에 저장" in _read("README.md", REPO), "README"
    assert "2.9.0" in _read(os.path.join("docs", "PROMPT_HISTORY.md"), REPO)
    print("C 화면·문서·버전 OK (%s)" % __version__)


def main() -> int:
    check_a_unit()
    check_b_server()
    check_c_ui_docs()
    print("\n2.9.0 회귀: 전부 통과")
    return 0


if __name__ == "__main__":
    sys.exit(main())
