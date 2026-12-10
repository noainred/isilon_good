"""2.2.0 회귀 테스트 — 찾은 파일 지우기(사용자 요청: "찾은 파일을 삭제 하는 기능", "목록만 저장, 삭제 안전장치 반영").

이 프로그램이 스캔 대상에 쓰는 유일한 기능이라, '지워야 할 것만 지운다'와 '지우면 안 되는 것은 어떤 경우에도 남는다'를
파일시스템을 직접 보고 확인한다.

  A. 기본 흐름: 준비(세기) → 입력한 수가 맞아야 시작 → 목록의 파일만 지워진다(다른 파일·폴더는 그대로). 결과가 줄마다 남는다.
  B. 지우면 안 되는 것: 그 사이 달라진 파일(크기·수정 시각·소유자), 같은 이름의 폴더·링크로 바뀐 것, 폴더가 링크로
     바뀐 경로(링크가 가리키는 곳의 파일), 목록의 링크·특수 파일, 스캔 경로 밖을 가리키는 줄, 이미 없는 파일.
     특수문자·UTF-8 이 아닌 이름도 정확히 그 파일만 지운다.
  C. 작업 제어: '먼저 N개만', 일시정지 → 이어하기(겹침·빠짐 없음), 그만두기, 확인 시간 만료, 한 번에 하나, 처음 200개를
     하나도 못 지우면 스스로 멈춤, 지우지 못한 줄은 다음 작업에서 다시 시도, 서버가 죽은 뒤(파일에 '지우는 중')는
     이어 하지 않음 · 깨끗이 멈춘 작업은 다시 시작한 뒤에도 이어 함(스캔 경로는 스캔 기록의 값으로).
  D. 기록: 줄별 결과·누적 수·지운 기록 CSV·작업 기록. 지운 기록이 있는 폴더는 새 스캔이 덮어쓰지 않고 스캔 기록을
     지워도 남는다. 고른 줄만 지우기.
  E. 서버: 기본 꺼짐(403), 로그인 필요(멈춤은 로그인 없이), 끝난 스캔만, 범위·형식 검사, 수 입력 확인, 목록에 결과 표시,
     끄면 지우는 중인 작업도 멈춤, 지우는 중인 스캔은 삭제 불가, 감사 로그.
  F. 설정·화면·문서·패키지.
직접 실행: python3 tests/test_regress_2_2_0.py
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

from isilon_usage import pscan, server as SV, settings as ST  # noqa: E402
from isilon_usage import findfiles as FF, finddelete as FD, pkgfiles  # noqa: E402


def _read(name):
    with open(os.path.join(HERE, name), encoding="utf-8") as fh:
        return fh.read()


def _mk(p, size=3):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "wb") as fh:
        fh.write(b"x" * size)


def _spec(pats, **kw):
    sp, err = FF.normalize_spec(dict({"patterns": pats}, **kw))
    assert err is None and sp is not None, err
    return sp


def _files(root):
    """트리의 모든 항목(파일·링크) 경로 모음 — 지우기 전후를 견준다."""
    out = set()
    for dp, dn, fn in os.walk(root):
        for f in fn:
            out.add(os.path.join(dp, f))
        for x in dn:
            if os.path.islink(os.path.join(dp, x)):
                out.add(os.path.join(dp, x))
    return out


def _dirs(root):
    return {dp for dp, _dn, _fn in os.walk(root)}


def _scan(root, fdir, pats, **kw):
    r = pscan.parallel_scan(root, processes=2, find={"spec": _spec(pats, **kw), "dir": fdir})
    assert r["find"]["ok"], r["find"]
    return r


def _listed(fdir, root):
    """찾은 목록의 일반 파일 경로 모음."""
    return {os.path.join(r[2], r[3]) for r in FF.iter_found(fdir, root) if r[8] == "f"}


class _M:
    """관리자 + 감사 기록 모음 + 상태 기다리기."""

    def __init__(self):
        self.audit = []
        self.m = FD.Manager(audit=lambda a, ok, det, ip: self.audit.append((a, ok, det, ip)))

    def wait(self, states, t=30):
        end = time.time() + t
        j = None
        while time.time() < end:
            j = self.m.current()
            if j is not None and j.state in states:
                # 끝 상태를 남기고(작업 파일 저장·기록·집계) 정리할 때까지 기다린다 — 상태는 메모리에서 먼저 바뀌고 저장은
                # 그 뒤라, 정해진 시간(0.02초)만 쉬면 저장(fsync)이 느린 곳에서 '저장 전' 파일을 읽었다(CI 에서 드물게 실패)
                th = j._thread
                if th is not None and j.state not in ("counting", "running", "pausing"):
                    th.join(30)
                time.sleep(0.02)
                return j.public()
            time.sleep(0.01)
        raise AssertionError("시간 초과: %s" % (j and j.state))

    def run(self, **kw):
        """준비 → (센 수 그대로 입력해) 시작 → 끝 상태까지. 지울 것이 없으면 empty 를 돌려준다."""
        res = self.m.prepare(**kw)
        assert res["ok"], res
        j = self.wait(("ready", "empty", "error"))
        if j["state"] != "ready":
            return j
        res = self.m.start(j["id"], j["count"], ip="10.0.0.9")
        assert res["ok"], res
        return self.wait(("done", "paused", "error", "cancelled"))


def _tree(root, tops=6, subs=5):
    for a in range(tops):
        for b in range(subs):
            dd = "%s/t%02d/s%d" % (root, a, b)
            for k in range(3):
                _mk("%s/keep%d.dat" % (dd, k), 3)
            _mk(dd + "/!Readme.txt", 5)
    _mk(root + "/!Readme.txt", 5)                       # 스캔 루트 직속


# ---------------------------------------------------------------- A
def check_a_basic() -> None:
    d = tempfile.mkdtemp(prefix="iu220a_")
    try:
        root, fdir = d + "/tree", d + "/found"
        _tree(root)
        _scan(root, fdir, ["!Readme.txt"])
        before, dirs0 = _files(root), _dirs(root)
        want = _listed(fdir, root)
        assert len(want) == 31 and want <= before
        t = _M()
        # A1 준비만으로는 아무것도 지우지 않는다. 센 수 = 목록의 일반 파일 수
        res = t.m.prepare(scan_id=3, root=root, found_dir=fdir, path=root, ip="10.0.0.9")
        assert res["ok"] and res["job"]["state"] in ("counting", "ready")
        j = t.wait(("ready",))
        assert j["count"] == 31 and j["bytes"] == 31 * 5 and j["skip_type"] == 0 and j["already"] == 0, j
        assert _files(root) == before and not FF.has_delete_records(fdir)
        # A2 입력한 수가 다르면 시작하지 않는다(빈 값·글자·하나 차이). 쉼표가 든 수는 받는다
        for bad in (None, "", "abc", 30, 32, "31개", -31, 31.5):
            r2 = t.m.start(j["id"], bad)
            assert not r2["ok"] and r2.get("mismatch"), (bad, r2)
        assert _files(root) == before and t.m.current().state == "ready"
        assert not t.m.start("no-such-job", 31)["ok"]
        r2 = t.m.start(j["id"], "31", ip="10.0.0.9")
        assert r2["ok"], r2
        j = t.wait(("done",))
        # A3 목록의 파일만 사라졌다 — 다른 파일·폴더는 그대로
        assert _files(root) == before - want and _dirs(root) == dirs0
        assert (j["done"], j["deleted"], j["deleted_bytes"]) == (31, 31, 155), j
        assert j["gone"] == j["changed"] == j["failed"] == j["unsafe"] == 0 and j["finished_at"]
        # A4 결과가 줄마다 남는다 · 누적 수 · 다시 준비하면 지울 것이 없다
        rows = FF.list_found(fdir, root, None, 0, 100)
        FD.status_of(fdir, rows)
        assert len(rows) == 31 and all(r["del"] == FD.DELETED for r in rows)
        assert t.m.totals(fdir) == {"deleted": 31, "gone": 0, "changed": 0, "failed": 0, "unsafe": 0, "pending": 0}
        assert FD.count_status(fdir)["deleted"] == 31 and FF.has_delete_records(fdir)
        j2 = t.run(scan_id=3, root=root, found_dir=fdir, path=root)
        assert j2["state"] == "empty" and j2["count"] == 0 and j2["already"] == 31, j2
        assert not t.m.start(j2["id"], 0)["ok"]                          # 0개는 시작할 수 없다
        # A5 감사 기록 · 작업 기록(접속 주소·범위·수)
        acts = [a[0] for a in t.audit]
        assert acts.count("find_delete_prepare") == 2 and "find_delete_done" in acts
        assert [a for a in t.audit if a[0] == "find_delete_start" and a[1]][0][3] == "10.0.0.9"
        assert sum(1 for a in t.audit if a[0] == "find_delete_start" and not a[1]) == 8      # 틀린 입력도 남는다
        ev = [json.loads(x) for x in open(os.path.join(fdir, FF.DEL_LOG), encoding="ascii")]
        assert [e["event"] for e in ev][:4] == ["prepare", "counted", "start", "done"], [e["event"] for e in ev]
        assert ev[2]["count"] == 31 and ev[2]["ip"] == "10.0.0.9" and ev[3]["deleted"] == 31
        # A6 폴더 하나로 좁혀 지우기 · 이름 하나로 좁혀 지우기
        shutil.rmtree(d)
        _tree(root)
        for a in range(6):
            _mk("%s/t%02d/s0/x%d.locked" % (root, a, a), 9)
        _scan(root, fdir, ["!Readme.txt", "*.locked"])
        before = _files(root)
        j = t.run(scan_id=4, root=root, found_dir=fdir, path=root + "/t01")
        sub = {p for p in _listed(fdir, root) if p.startswith(root + "/t01/")}
        assert j["state"] == "done" and j["deleted"] == len(sub) == 6 and _files(root) == before - sub
        j = t.run(scan_id=4, root=root, found_dir=fdir, path=root, pi=1, pattern="*.locked")
        locked = {p for p in before if p.endswith(".locked")}
        assert j["deleted"] == 5 and j["already"] == 1, j              # t01 의 것은 앞에서 지웠다 — 끝난 줄로 세고 건너뛴다
        assert _files(root) == before - sub - locked
        assert t.m.totals(fdir)["deleted"] == 11
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("[A1~A6] OK  준비만으로는 지우지 않음 · 수 입력 확인 · 목록의 파일만 지움 · 줄별 결과 · 폴더/이름으로 좁히기")


# ---------------------------------------------------------------- B
def check_b_must_not_delete() -> None:
    d = tempfile.mkdtemp(prefix="iu220b_")
    try:
        root, fdir, out = d + "/tree", d + "/found", d + "/outside"
        _tree(root, tops=10)
        # 특수문자·공백·UTF-8 이 아닌 이름
        odd = [" !Readme.txt ", "!Readme.txt;rm -rf", "!Readme.txt\n2", "$(x)!Readme.txt", "'q'\"!Readme.txt"]
        for nm in odd:
            _mk(os.path.join(root, "t00", "s0", nm), 4)
        raw = os.path.join(os.fsencode(root), b"t00", b"s1", b"bad-\xff\xfe!Readme.txt")
        with open(raw, "wb") as fh:
            fh.write(b"zz")
        os.symlink("keep0.dat", root + "/t00/s2/L!Readme.txt")          # 목록에 링크로 실린다
        os.mkfifo(root + "/t00/s3/F!Readme.txt")                         # 특수 파일
        _scan(root, fdir, ["!Readme.txt"], mode="contains")
        before = _files(root)
        want = _listed(fdir, root)
        assert len(want) == 51 + len(odd) + 1 and os.fsdecode(raw) in want
        # 스캔 뒤에 달라진 것들
        keep = set()
        p = root + "/t01/s0/!Readme.txt"                                 # B1 크기가 달라짐
        with open(p, "ab") as fh:
            fh.write(b"+")
        keep.add(p)
        p = root + "/t01/s1/!Readme.txt"                                 # B2 크기는 같고 수정 시각만 달라짐
        os.utime(p, (1_000_000_000, 1_000_000_000))
        keep.add(p)
        p = root + "/t01/s2/!Readme.txt"                                 # B3 같은 이름의 폴더로 바뀜
        os.unlink(p)
        os.mkdir(p)
        _mk(p + "/inner.txt")
        p = root + "/t01/s3/!Readme.txt"                                 # B4 같은 이름의 링크로 바뀜(가리키는 파일은 크기·시각이 같다)
        st = os.stat(p)
        _mk(out + "/victim1", 5)
        os.utime(out + "/victim1", (st.st_atime, st.st_mtime))
        os.unlink(p)
        os.symlink(out + "/victim1", p)
        keep.add(p)
        # B5 폴더가 링크로 바뀜 — 링크가 가리키는 폴더에 이름·크기·시각이 같은 파일이 있다
        p = root + "/t02/s0"
        st = os.stat(p + "/!Readme.txt")
        _mk(out + "/elsewhere/!Readme.txt", 5)
        os.utime(out + "/elsewhere/!Readme.txt", (st.st_atime, st.st_mtime))
        shutil.rmtree(p)
        os.symlink(out + "/elsewhere", p)
        # B6 윗폴더가 링크로 바뀜
        os.rename(root + "/t03", out + "/t03moved")
        os.symlink(out + "/t03moved", root + "/t03")
        os.unlink(root + "/t04/s0/!Readme.txt")                          # B7 이미 없음
        if os.geteuid() == 0:                                            # B8 소유자가 달라짐(root 로 돌 때만 바꿀 수 있다)
            p = root + "/t05/s0/!Readme.txt"
            st = os.stat(p)
            os.chown(p, 12345, -1)
            os.utime(p, (st.st_atime, st.st_mtime))
            keep.add(p)
        now = _files(root)
        out0 = _files(out)
        t = _M()
        j = t.run(scan_id=5, root=root, found_dir=fdir, path=root, workers=3)
        assert j["state"] == "done" and j["skip_type"] == 2, j           # 링크·특수 파일은 세지도 지우지도 않는다
        gone_now = now - _files(root)
        # 지워진 것은 모두 '목록에 있고 달라지지 않은 일반 파일'이다
        untouched = {x for x in want if x in now and x not in keep
                     and not x.startswith(root + "/t02/s0/") and not x.startswith(root + "/t03/")
                     and x != root + "/t01/s2/!Readme.txt"}
        assert gone_now == untouched, (sorted(gone_now - untouched)[:5], sorted(untouched - gone_now)[:5])
        assert _files(out) == out0                                       # 스캔 경로 밖은 하나도 건드리지 않았다
        assert os.path.exists(out + "/elsewhere/!Readme.txt") and os.path.exists(out + "/victim1")
        assert os.path.isdir(root + "/t01/s2/!Readme.txt") and os.path.exists(root + "/t01/s2/!Readme.txt/inner.txt")
        assert os.path.islink(root + "/t00/s2/L!Readme.txt") and os.path.exists(root + "/t00/s3/F!Readme.txt")
        assert all(not os.path.exists(os.path.join(root, "t00", "s0", nm)) for nm in odd) and not os.path.exists(raw)
        assert all(os.path.exists(os.path.join(root, "t00", "s0", "keep%d.dat" % k)) for k in range(3))
        n_keep = len(keep)
        assert j["deleted"] == len(untouched) and j["gone"] == 1 and j["unsafe"] == 1 + 5, j
        assert j["changed"] == n_keep + 1 and j["failed"] == 0, (j, n_keep)       # +1 = 폴더로 바뀐 것
        assert j["done"] == j["count"] == j["deleted"] + j["gone"] + j["changed"] + j["unsafe"]
        assert "링크" in (j["err_sample"] or ""), j["err_sample"]
        # 달라진 줄·경로가 바뀐 줄은 끝난 줄이다 — 다시 준비해도 대상이 아니다(새로 스캔해야 한다)
        j2 = t.run(scan_id=5, root=root, found_dir=fdir, path=root)
        assert j2["state"] == "empty" and j2["already"] == j["count"]
        # B9 목록이 스캔 경로 밖·'..'·'/' 가 든 이름을 가리켜도(목록 파일이 손상·조작된 경우) 지우지 않는다
        assert FD._components("/a/b", "/a/b/c/d") == ["c", "d"] and FD._components("/a/b", "/a/b") == []
        assert FD._components("/", "/x/y") == ["x", "y"] and FD._components("/a/b/", "/a/b/c") == ["c"]
        for bad in ("/a/bc", "/a", "/x", "/a/b/../c", "/a/b//c", "/a/b/./c", "a/b/c"):
            assert FD._components("/a/b", bad) is None, bad
        _mk(out + "/v2", 5)
        st = os.stat(out + "/v2")
        rfd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            for nm in ("../outside/v2", "/" + out.lstrip("/") + "/v2", "..", ".", "", "t00/s0/keep0.dat"):
                assert FD.remove_one(rfd, nm, 5, int(st.st_mtime), st.st_uid)[0] == FD.UNSAFE, nm
            w = FD._Walker(rfd, root)
            assert w.enter(d + "/outside")[1] == FD.UNSAFE and w.enter(root + "/../outside")[1] == FD.UNSAFE
            assert w.enter(root + "/t02/s0")[1] == FD.UNSAFE and w.enter(root + "/nope/x")[1] == FD.GONE
            fd1 = w.enter(root + "/t00/s0")[0]
            assert fd1 is not None and w.enter(root + "/t00/s0")[0] == fd1 and w.enter(root)[0] == rfd
            w.close()
        finally:
            os.close(rfd)
        assert os.path.exists(out + "/v2") and os.path.exists(root + "/t00/s0/keep0.dat")
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("[B1~B9] OK  달라진 파일 · 폴더/링크로 바뀐 것 · 링크로 바뀐 경로 · 링크·특수 파일 · 경로 밖 — 하나도 지우지 않음")


# ---------------------------------------------------------------- C
class _SlowUnlink:
    """지우기를 느리게(느린 NAS 흉내) — 멈춤·그만두기를 도는 중에 걸어 본다."""

    def __init__(self, lat):
        self.lat = lat

    def __enter__(self):
        self.real = os.unlink
        real, lat = self.real, self.lat

        def slow(*a, **k):
            time.sleep(lat)
            return real(*a, **k)
        os.unlink = slow
        return self

    def __exit__(self, *a):
        os.unlink = self.real


def _flat(root, n_dirs=20, per=40):
    for a in range(n_dirs):
        for k in range(per):
            _mk("%s/g%02d/n%03d.tmp" % (root, a, k), 2)
        _mk("%s/g%02d/keep.dat" % (root, a), 2)


def check_c_control() -> None:
    d = tempfile.mkdtemp(prefix="iu220c_")
    try:
        root, fdir = d + "/tree", d + "/found"
        _flat(root)
        _scan(root, fdir, ["*.tmp"])
        total = 800
        t = _M()
        # C1 먼저 N개만 — 정확히 그 수만 지운다. 입력할 수도 그 수다
        j = t.run(scan_id=6, root=root, found_dir=fdir, path=root, limit=100)
        assert (j["count"], j["deleted"], j["state"]) == (100, 100, "done"), j
        assert len([p for p in _files(root) if p.endswith(".tmp")]) == total - 100
        # C2 한 번에 하나 — 확인 대기·지우는 중·멈춤 상태의 작업이 있으면 새로 준비할 수 없다
        res = t.m.prepare(scan_id=6, root=root, found_dir=fdir, path=root, workers=2)
        j = t.wait(("ready",))
        assert j["count"] == 700 and j["already"] == 100, j
        r2 = t.m.prepare(scan_id=6, root=root, found_dir=fdir, path=root)
        assert not r2["ok"] and r2["busy"]["state"] == "ready", r2
        # C3 일시정지 → 이어하기: 겹침·빠짐 없이 정확히 다 지운다
        with _SlowUnlink(0.002):
            assert t.m.start(j["id"], 700)["ok"]
            time.sleep(0.25)
            assert t.m.pause(j["id"])["ok"]
            jp = t.wait(("paused",))
            assert 0 < jp["done"] < 700 and jp["deleted"] == jp["done"], jp
            left = len([p for p in _files(root) if p.endswith(".tmp")])
            assert left == 700 - jp["done"], (left, jp["done"])          # 센 수 = 실제로 지워진 수
            time.sleep(0.2)
            assert len([p for p in _files(root) if p.endswith(".tmp")]) == left   # 멈춘 동안 더 지우지 않는다
            assert not t.m.prepare(scan_id=6, root=root, found_dir=fdir, path=root)["ok"]   # 멈춘 작업이 있어도 막는다
            assert not t.m.start(j["id"], 700)["ok"]                     # 멈춘 작업은 '시작'이 아니라 '이어하기'
            assert t.m.resume(j["id"])["ok"]
            jd = t.wait(("done",))
        assert (jd["done"], jd["deleted"]) == (700, 700), jd
        assert not [p for p in _files(root) if p.endswith(".tmp")]
        assert len([p for p in _files(root) if p.endswith("keep.dat")]) == 20
        assert t.m.totals(fdir)["deleted"] == 800
        ev = [json.loads(x)["event"] for x in open(os.path.join(fdir, FF.DEL_LOG), encoding="ascii")]
        assert ev[-4:] == ["start", "paused", "resume", "done"], ev
        # C4 그만두기 — 세는 중·확인 대기·지우는 중·멈춤 어디서든. 그만둔 뒤에는 더 지우지 않는다
        shutil.rmtree(d)
        _flat(root)
        _scan(root, fdir, ["*.tmp"])
        t = _M()
        t.m.prepare(scan_id=6, root=root, found_dir=fdir, path=root)
        j = t.wait(("ready",))
        assert t.m.cancel(j["id"])["ok"] and t.m.current().state == "cancelled"
        assert not t.m.start(j["id"], 800)["ok"] and not FF.has_delete_records(fdir)
        t.m.prepare(scan_id=6, root=root, found_dir=fdir, path=root, workers=2)
        j = t.wait(("ready",))
        with _SlowUnlink(0.002):
            t.m.start(j["id"], 800)
            time.sleep(0.2)
            assert t.m.cancel(j["id"])["ok"]
            jc = t.wait(("cancelled",))
        left = len([p for p in _files(root) if p.endswith(".tmp")])
        assert 0 < jc["done"] < 800 and left == 800 - jc["deleted"], (jc, left)
        assert not t.m.resume(j["id"])["ok"] and not t.m.cancel(j["id"])["ok"]
        # C5 확인 시간이 지나면 시작할 수 없다(다시 준비)
        t.m.prepare(scan_id=6, root=root, found_dir=fdir, path=root)
        j = t.wait(("ready",))
        t.m.current().ready_at -= FD.CONFIRM_TTL + 5
        r2 = t.m.start(j["id"], j["count"])
        assert not r2["ok"] and t.m.current().state == "expired", r2
        assert len([p for p in _files(root) if p.endswith(".tmp")]) == left
        # C6 스캔 경로가 준비할 때와 다르면(마운트가 바뀜) 시작하자마자 멈춘다 — 하나도 지우지 않는다
        t.m.prepare(scan_id=6, root=root, found_dir=fdir, path=root)
        j = t.wait(("ready",))
        os.rename(root, root + ".old")
        shutil.copytree(root + ".old", root)                            # 같은 내용의 다른 폴더(다른 inode)
        n0 = len(_files(root))
        t.m.start(j["id"], j["count"])
        je = t.wait(("error",))
        assert "다릅니다" in je["err"] and je["done"] == 0 and len(_files(root)) == n0, je
        shutil.rmtree(root)
        os.rename(root + ".old", root)
    finally:
        shutil.rmtree(d, ignore_errors=True)
    # C7 처음 200개를 하나도 못 지우면 스스로 멈춘다(마운트가 풀려 빈 폴더가 된 경우) — 이어 하면 계속한다
    d = tempfile.mkdtemp(prefix="iu220c2_")
    try:
        root, fdir = d + "/tree", d + "/found"
        _flat(root, n_dirs=30, per=40)
        _scan(root, fdir, ["*.tmp"])
        os.rename(root, root + ".away")
        os.mkdir(root)                                                   # 마운트가 풀린 것처럼 — 빈 폴더
        t = _M()
        t.m.prepare(scan_id=7, root=root, found_dir=fdir, path=root, workers=1)
        j = t.wait(("ready",))
        t.m.start(j["id"], 1200)
        jp = t.wait(("paused",))
        assert jp["deleted"] == 0 and FD.BREAK_AFTER <= jp["done"] <= FD.BREAK_AFTER + FD.BATCH, jp
        assert "하나도 지우지 못해" in jp["note"] and jp["tripped"]
        assert t.m.resume(j["id"])["ok"]                                 # 사람이 계속하라고 하면 끝까지 간다
        jd = t.wait(("done",))
        assert jd["gone"] == 1200 and jd["deleted"] == 0 and jd["note"] is None, jd
        assert len([p for p in _files(root + ".away") if p.endswith(".tmp")]) == 1200
    finally:
        shutil.rmtree(d, ignore_errors=True)
    # C8 지우지 못한 줄(권한)은 다음 작업에서 다시 시도한다 · 실패가 절반을 넘으면 멈춘다(문턱을 낮춰 확인)
    d = tempfile.mkdtemp(prefix="iu220c3_")
    try:
        root, fdir = d + "/tree", d + "/found"
        _flat(root, n_dirs=4, per=30)
        _scan(root, fdir, ["*.tmp"])
        real = os.unlink
        deny = {"on": True}

        def picky(name, *a, **k):
            if deny["on"] and str(name).startswith("n00"):
                raise PermissionError(13, "Permission denied")
            return real(name, *a, **k)
        os.unlink = picky
        try:
            t = _M()
            j = t.run(scan_id=8, root=root, found_dir=fdir, path=root, workers=2)
            assert j["state"] == "done" and j["failed"] == 40 and j["deleted"] == 80, j
            assert "Permission" in j["err_sample"] and t.m.totals(fdir) == {
                "deleted": 80, "gone": 0, "changed": 0, "failed": 40, "unsafe": 0, "pending": 0}
            deny["on"] = False
            j = t.run(scan_id=8, root=root, found_dir=fdir, path=root)
            assert j["count"] == 40 and j["deleted"] == 40 and j["already"] == 80, j
            assert t.m.totals(fdir) == {"deleted": 120, "gone": 0, "changed": 0, "failed": 0, "unsafe": 0, "pending": 0}
        finally:
            os.unlink = real
        assert not [p for p in _files(root) if p.endswith(".tmp")]
        shutil.rmtree(d)
        _flat(root, n_dirs=4, per=30)
        _scan(root, fdir, ["*.tmp"])
        os.unlink = lambda name, *a, **k: (_ for _ in ()).throw(PermissionError(13, "Permission denied"))
        saved = (FD.BREAK_AFTER, FD.BREAK_FAILS, FD.BATCH)
        FD.BREAK_AFTER, FD.BREAK_FAILS, FD.BATCH = 10 ** 9, 20, 8
        try:
            t = _M()
            t.m.prepare(scan_id=8, root=root, found_dir=fdir, path=root, workers=1)
            j = t.wait(("ready",))
            t.m.start(j["id"], 120)
            jp = t.wait(("paused",))
            assert "절반을 넘어" in jp["note"] and 20 <= jp["failed"] < 120 and jp["deleted"] == 0, jp
            t.m.cancel(j["id"])
        finally:
            os.unlink = real
            FD.BREAK_AFTER, FD.BREAK_FAILS, FD.BATCH = saved
    finally:
        shutil.rmtree(d, ignore_errors=True)
    # C9 서버가 죽은 뒤 · 깨끗이 멈춘 뒤 다시 시작
    d = tempfile.mkdtemp(prefix="iu220c4_")
    try:
        root, fdir = d + "/tree", d + "/found"
        _flat(root)
        _scan(root, fdir, ["*.tmp"])
        t = _M()
        t.m.prepare(scan_id=9, root=root, found_dir=fdir, path=root, workers=2)
        j = t.wait(("ready",))
        with _SlowUnlink(0.002):
            t.m.start(j["id"], 800)
            time.sleep(0.2)
            t.m.shutdown()                                               # 서버를 내릴 때 — 묶음을 끝내고 멈춘다
        jp = t.m.current().public()
        assert jp["state"] == "paused" and 0 < jp["done"] < 800, jp
        left = len([p for p in _files(root) if p.endswith(".tmp")])
        assert left == 800 - jp["done"]
        t2 = _M()                                                        # 새 프로세스(메모리에 작업이 없다)
        st = t2.m.status(fdir)
        assert st["job"]["state"] == "paused" and st["job"]["done"] == jp["done"] and st["totals"]["deleted"] == jp["done"]
        time.sleep(0.3)
        assert len([p for p in _files(root) if p.endswith(".tmp")]) == left      # 스스로 이어 하지 않는다
        # 이어하기는 스캔 기록의 경로로 — 파일에 적힌 경로가 바뀌어 있어도 그쪽을 지우지 않는다
        jf = os.path.join(fdir, FF.DEL_JOB)
        dd = json.load(open(jf))
        other = d + "/other"
        shutil.copytree(root, other)
        n_other = len(_files(other))
        dd["root"], dd["path"] = other, other
        json.dump(dd, open(jf, "w"))
        r2 = t2.m.resume(j["id"], found_dir=fdir, scan_id=9, root=root)
        assert not r2["ok"] and "밖" in r2["reason"], r2
        dd["path"] = root
        json.dump(dd, open(jf, "w"))
        assert not t2.m.resume(j["id"], found_dir=fdir)["ok"]            # 스캔 기록의 경로 없이는 이어 하지 않는다
        assert t2.m.resume(j["id"], found_dir=fdir, scan_id=9, root=root)["ok"]
        jd = t2.wait(("done",))
        assert jd["done"] == 800 and jd["root"] == root and len(_files(other)) == n_other, jd
        assert not [p for p in _files(root) if p.endswith(".tmp")]
        # 파일에 '지우는 중'으로 남은 작업(강제 종료) — 이어 할 수 없고, 다시 준비해야 한다
        shutil.rmtree(d)
        _flat(root)
        _scan(root, fdir, ["*.tmp"])
        t = _M()
        j = t.run(scan_id=9, root=root, found_dir=fdir, path=root, limit=50)
        dd = json.load(open(jf))
        dd["state"], dd["count"] = "running", 800
        json.dump(dd, open(jf, "w"))
        t3 = _M()
        st = t3.m.status(fdir)
        assert st["job"]["state"] == "interrupted" and "다시 준비" in st["job"]["note"], st["job"]
        assert not t3.m.resume(j["id"], found_dir=fdir, scan_id=9, root=root)["ok"]
        assert len([p for p in _files(root) if p.endswith(".tmp")]) == 750
        j = t3.run(scan_id=9, root=root, found_dir=fdir, path=root)
        assert j["count"] == 750 and j["already"] == 50 and j["deleted"] == 750, j
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("[C1~C9] OK  먼저 N개만 · 한 번에 하나 · 일시정지/이어하기 · 그만두기 · 확인 만료 · 마운트 바뀜 · 스스로 멈춤 · "
          "다시 시도 · 다시 시작한 뒤")


# ---------------------------------------------------------------- D
def check_d_records() -> None:
    d = tempfile.mkdtemp(prefix="iu220d_")
    try:
        root, fdir = d + "/tree", d + "/found"
        _tree(root, tops=4)
        _mk(root + "/t00/s0/=cmd!Readme.txt", 5)
        _scan(root, fdir, ["!Readme.txt"], mode="contains")
        rows = FF.list_found(fdir, root, None, 0, 100)
        assert len(rows) == 22
        # D1 고른 줄만 지우기 — 그 줄의 파일만. 없는 조각 이름·범위 밖 줄 번호는 무시한다
        pick = [(r["part"], r["line"]) for r in rows[3:8]]
        t = _M()
        j = t.run(scan_id=10, root=root, found_dir=fdir, path=root, picks=pick + [("u999999.jsonl.gz", 0),
                                                                                    (rows[0]["part"], 10 ** 6)])
        assert j["count"] == 5 and j["deleted"] == 5 and j["n_picks"] == 7, j
        rows = FF.list_found(fdir, root, None, 0, 100)
        FD.status_of(fdir, rows)
        assert [i for i, r in enumerate(rows) if r["del"] == FD.DELETED] == [3, 4, 5, 6, 7]
        for r in rows:
            assert os.path.exists(os.path.join(r["dir"], r["name"])) == (r["del"] == 0), r
        # D2 지운 기록 CSV — 결과가 있는 줄만, 수식으로 읽힐 칸은 막는다
        os.unlink(os.path.join(rows[0]["dir"], rows[0]["name"]))
        j = t.run(scan_id=10, root=root, found_dir=fdir, path=root)
        assert j["deleted"] == 16 and j["gone"] == 1, j
        csv = "".join(FD.iter_result_csv(fdir))
        lines = csv.strip("\r\n").split("\r\n")
        assert lines[0].startswith("﻿경로,") and lines[0].endswith(",결과") and len(lines) == 23
        assert sum(1 for x in lines if x.endswith(",지움")) == 21 and sum(1 for x in lines if x.endswith(",이미 없음")) == 1
        assert any("/=cmd!Readme.txt," in x for x in lines) and not any(x.startswith("=") for x in lines)
        assert t.m.totals(fdir) == {"deleted": 21, "gone": 1, "changed": 0, "failed": 0, "unsafe": 0, "pending": 0}
        # D3 지운 기록이 있는 폴더: 새 스캔이 덮어쓰지 않고(찾기 없이 스캔만), 스캔 기록을 지워도 남는다
        names0 = sorted(os.listdir(fdir))
        r = pscan.parallel_scan(root, processes=2, find={"spec": _spec(["*.dat"]), "dir": fdir})
        assert r["ok"] and r["find"]["ok"] is False and "지운 기록" in r["find"]["err"], r["find"]
        assert sorted(os.listdir(fdir)) == names0
        assert FF.remove_run_dir(fdir) is False and sorted(os.listdir(fdir)) == names0
        # 지운 적이 없는 폴더는 예전처럼 정리된다(작업 상태·기록 파일까지)
        f2 = d + "/found2"
        _scan(root, f2, ["keep0.dat"])
        t.m.prepare(scan_id=11, root=root, found_dir=f2, path=root)
        j = t.wait(("ready",))
        t.m.cancel(j["id"])
        assert {FF.DEL_JOB, FF.DEL_LOG} <= set(os.listdir(f2)) and not FF.has_delete_records(f2)
        assert FF.remove_run_dir(f2) is True and not os.path.exists(f2)
        # D4 우리 파일 이름 규칙 — 정리가 남의 파일을 지우지 않는다
        for nm in ("u1.del", "s12.del", "root.del", FF.DEL_JOB, FF.DEL_LOG, FF.DEL_JOB + ".tmp"):
            assert FF.is_ours(nm), nm
        for nm in ("x.del", "u1.del.bak", "notes.del", "delete_log.jsonl.old", "u.del"):
            assert not FF.is_ours(nm), nm
        # D5 결과를 남기지 못하면(목록 폴더에 쓸 수 없음) 더 지우지 않는다
        root2, f3 = d + "/tree2", d + "/found3"
        _flat(root2, n_dirs=10, per=60)
        _scan(root2, f3, ["*.tmp"])
        t = _M()
        t.m.prepare(scan_id=12, root=root2, found_dir=f3, path=root2, workers=1)
        j = t.wait(("ready",))
        real = os.pwrite
        calls = {"n": 0}

        def bad(fd, data, off):
            calls["n"] += 1
            if calls["n"] > 5:
                raise OSError(28, "No space left on device")
            return real(fd, data, off)
        os.pwrite = bad
        try:
            t.m.start(j["id"], 600)
            jp = t.wait(("paused", "done"))
        finally:
            os.pwrite = real
        left = len([p for p in _files(root2) if p.endswith(".tmp")])
        assert jp["state"] == "paused" and "결과를 남기지 못해" in jp["err"], jp
        assert left >= 600 - 5 - 1, left                                 # 기록 못 한 뒤로는 그 줄 하나 말고 더 지우지 않았다
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("[D1~D5] OK  고른 줄만 · 지운 기록 CSV · 기록이 있는 폴더 보호 · 이름 규칙 · 기록을 못 남기면 멈춤")


# ---------------------------------------------------------------- E
def check_e_server() -> None:
    d = tempfile.mkdtemp(prefix="iu220e_")
    root = d + "/tree"
    _flat(root, n_dirs=12, per=50)
    for a in range(12):
        _mk("%s/g%02d/!Readme.txt" % (root, a), 5)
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
        with urllib.request.urlopen(base + path, timeout=30) as r:
            b = r.read()
            return b if raw else json.loads(b.decode())

    def wait_scan(sid, t=120):
        end = time.time() + t
        while time.time() < end:
            sc = get("/api/scans")
            row = [s for s in sc["scans"] if s["id"] == sid][0]
            if row["status"] in ("done", "paused", "error") and sid not in sc["running"]:
                return row
            time.sleep(0.2)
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
        return len([p for p in _files(root) if p.endswith(".tmp")])

    try:
        st, j = post("/api/scan/start", {"path": root, "engine": "pscan",
                                         "find": {"patterns": ["*.tmp", "!Readme.txt"]}})
        assert st == 200 and j["ok"], j
        sid = j["scan_id"]
        wait_scan(sid)
        ctl.setup_op_password("test1234")
        tok = ctl.unlock("test1234")["token"]
        body = {"scan_id": sid, "path": root}
        # E1 기본 꺼짐 — 상태에 사유, 준비는 403(로그인해도)
        s = get("/api/find/delete/status?scan=%d" % sid)
        assert s["ok"] and s["enabled"] is False and s["can"] is False and "꺼져" in s["why"] and s["job"] is None, s
        assert s["trial"] == 100 and s["totals"] == {"deleted": 0, "gone": 0, "changed": 0, "failed": 0, "unsafe": 0, "pending": 0}
        st, j = post("/api/find/delete/prepare", body, tok)
        assert st == 403 and "꺼져" in j["reason"], (st, j)
        # E2 켜는 것도 로그인이 필요하다 · 형식 검사
        st, j = post("/api/settings", {"find_delete": True})
        assert st == 401, (st, j)
        st, j = post("/api/settings", {"find_delete": "yes"}, tok)
        assert st == 400 and "find_delete" in j["reason"], (st, j)
        st, j = post("/api/settings", {"find_delete": True}, tok)
        assert st == 200 and j["settings"]["find_delete"] is True, (st, j)
        assert ST.load(os.path.join(d, "data"))["find_delete"] is True
        # E3 로그인 없이는 준비·시작·이어하기·그만두기를 할 수 없다
        for op in ("prepare", "start", "resume", "cancel"):
            st, j = post("/api/find/delete/" + op, dict(body, job="x", count=1))
            assert st == 401 and j["reason"] == "locked", (op, st, j)
        assert tmps() == 600
        # E4 범위·형식 검사
        for bad, code in (({"scan_id": "x"}, 400), ({"scan_id": 99999}, 404), ({"scan_id": True}, 400),
                          (dict(body, path="/etc"), 400), (dict(body, path=root + "/../x"), 400),
                          (dict(body, path=root + "x"), 400), (dict(body, pi=9), 400), (dict(body, pi="0"), 400),
                          (dict(body, limit=0), 400), (dict(body, limit="100"), 400), (dict(body, workers=99), 400),
                          (dict(body, items=[]), 400), (dict(body, items=[["../x.jsonl.gz", 0]]), 400),
                          (dict(body, items=[["u1.jsonl.gz", -1]]), 400), (dict(body, items="all"), 400),
                          (dict(body, items=[["u1.jsonl.gz", 0]] * 1001), 400), ({"scan_id": 2 ** 64}, 400),
                          ({"scan_id": 0}, 400), ({"scan_id": -3}, 400)):
            st, j = post("/api/find/delete/prepare", bad, tok)
            assert st == code and not j["ok"], (bad if len(str(bad)) < 200 else "…", st, j)
        assert get("/api/find/delete/status?scan=%d" % sid)["job"] is None
        # E5 준비 → 수 입력 → 지우기(먼저 100개만) — 화면이 쓰는 그대로
        s = get("/api/find/delete/status?scan=%d" % sid)
        assert s["can"] is True and s["why"] is None, s
        st, j = post("/api/find/delete/prepare", dict(body, pi=0, limit=100, workers=2), tok)
        assert st == 200 and j["ok"], (st, j)
        job = wait_job(sid, ("ready",))
        assert job["count"] == 100 and job["limit"] == 100 and job["pattern"] == "*.tmp" and job["expires_at"], job
        assert "picks" not in job and "root_id" not in job
        st, j = post("/api/find/delete/start", {"scan_id": sid, "job": job["id"], "count": 99}, tok)
        assert st == 400 and j["mismatch"] and tmps() == 600, (st, j)
        st, j = post("/api/find/delete/start", {"scan_id": sid, "job": job["id"], "count": 100}, tok)
        assert st == 200 and j["ok"], (st, j)
        job = wait_job(sid, ("done",))
        assert job["deleted"] == 100 and tmps() == 500, job
        # E6 목록에 줄마다 결과가 붙는다 · 지운 기록 CSV
        l1 = get("/api/find/list?scan=%d&pi=0&limit=500" % sid)
        assert sum(1 for r in l1["rows"] if r["del"] == 1) == 100 and all("del" in r for r in l1["rows"])
        csv = get("/api/find/delete/export?scan=%d" % sid, raw=True).decode("utf-8")
        assert csv.count("\r\n") == 101 and csv.count(",지움\r\n") == 100
        s = get("/api/find/delete/status?scan=%d" % sid)
        assert s["totals"]["deleted"] == 100 and s["job"]["state"] == "done"
        # E6b 목록 내려받기 형식 — rm 스크립트(지운 100개는 뺌) · NUL 경로(앞부분 바꾸기) · CSV(예전처럼 전부 + 결과 칸) · 형식 검사
        with urllib.request.urlopen(base + "/api/find/export?scan=%d&fmt=sh&pi=0" % sid, timeout=30) as r:
            assert r.headers["Content-Type"].startswith("text/x-shellscript"), r.headers["Content-Type"]
            assert "found_scan%d_rm.sh" % sid in r.headers["Content-Disposition"]
            body_sh = r.read()
        assert body_sh.startswith(b"#!/bin/sh\n") and body_sh.count(b"&& rm -f -- '") == 500, body_sh.count(b"&& rm -f -- '")
        raw = get("/api/find/export?scan=%d&fmt=paths0&pi=0&todo=0&prefix=/ifs/x" % sid, raw=True)
        assert raw.count(b"\0") == 600 and raw.startswith(b"/ifs/x/") and os.fsencode(root) not in raw
        csv0 = get("/api/find/export?scan=%d" % sid, raw=True).decode("utf-8")
        assert csv0.count("\r\n") == 613 and csv0.count(",지움\r\n") == 100, csv0.count("\r\n")
        for q in ("fmt=xml", "fmt=sh&rm=x", "fmt=paths&prefix=relative", "fmt=paths&prefix=/a/../b"):
            try:
                urllib.request.urlopen(base + "/api/find/export?scan=%d&%s" % (sid, q), timeout=10)
                raise AssertionError(q)
            except urllib.error.HTTPError as e:
                assert e.code == 400, (q, e.code)
        # E7 멈춤은 로그인 없이 · 끄면 지우는 중인 작업도 멈추고, 켜기 전에는 이어 할 수 없다
        st, j = post("/api/find/delete/prepare", dict(body, pi=0, workers=1), tok)
        job = wait_job(sid, ("ready",))
        assert job["count"] == 500 and job["already"] == 100, job
        with _SlowUnlink(0.004):
            st, j = post("/api/find/delete/start", {"scan_id": sid, "job": job["id"], "count": "500"}, tok)
            assert st == 200, (st, j)
            time.sleep(0.25)
            st, j = post("/api/find/delete/pause", {"job": job["id"]})            # 토큰 없이
            assert st == 200 and j["ok"], (st, j)
            jp = wait_job(sid, ("paused",))
            assert 0 < jp["done"] < 500 and tmps() == 500 - jp["done"], jp
            st, j = post("/api/find/delete/resume", {"scan_id": sid, "job": job["id"]}, tok)
            assert st == 200 and j["ok"], (st, j)
            time.sleep(0.2)
            st, j = post("/api/settings", {"find_delete": False}, tok)
            assert st == 200, (st, j)
            jp = wait_job(sid, ("paused",))
        n_left = tmps()
        assert 0 < n_left < 500 and n_left == 500 - jp["done"], (n_left, jp)
        st, j = post("/api/find/delete/resume", {"scan_id": sid, "job": job["id"]}, tok)
        assert st == 403 and tmps() == n_left, (st, j)
        # E8 지우기 작업이 있는 스캔은 기록을 삭제할 수 없다 · 그만두기는 꺼져 있어도 된다
        st, j = post("/api/scan/delete", {"scan_id": sid}, tok)
        assert st == 400 and "지우기 작업" in j["reason"], (st, j)
        st, j = post("/api/find/delete/cancel", {"scan_id": sid, "job": job["id"]}, tok)
        assert st == 200 and j["job"]["state"] == "cancelled", (st, j)
        # E9 끝나지 않은(도는 중·멈춘) 스캔의 목록으로는 지울 수 없다
        post("/api/settings", {"find_delete": True}, tok)
        ev = threading.Event()
        real_scandir = os.scandir

        class _It:
            def __init__(self, p):
                self._it = real_scandir(p)

            def __enter__(self):
                return self

            def __exit__(self, *a):
                self._it.close()

            def __iter__(self):
                return self

            def __next__(self):
                time.sleep(0.004)
                return next(self._it)

            def close(self):
                self._it.close()
        os.scandir = lambda p=".": _It(p)
        try:
            st, j = post("/api/scan/start", {"path": root, "engine": "pscan", "find": {"patterns": ["!Readme.txt"]}})
            assert st == 200, j
            sid2 = j["scan_id"]
            time.sleep(0.5)
            s = get("/api/find/delete/status?scan=%d" % sid2)
            assert s["can"] is False and "끝난 스캔" in s["why"], s
            st, j = post("/api/find/delete/prepare", {"scan_id": sid2, "path": root}, tok)
            assert st == 403 and "끝난 스캔" in j["reason"], (st, j)
            post("/api/scan/stop", {"scan_id": sid2})
            row = wait_scan(sid2)
        finally:
            os.scandir = real_scandir
            del ev
        if row["status"] != "done":
            st, j = post("/api/find/delete/prepare", {"scan_id": sid2, "path": root}, tok)
            assert st == 403 and "끝난 스캔" in j["reason"], (st, j)
        # E10 고른 줄 지우기(화면의 체크 상자) → 스캔 기록을 지워도 지운 기록은 남는다
        l2 = get("/api/find/list?scan=%d&pi=1&limit=50" % sid)
        assert len(l2["rows"]) == 12 and all(r["del"] == 0 for r in l2["rows"])
        items = [[r["part"], r["line"]] for r in l2["rows"][:4]]
        st, j = post("/api/find/delete/prepare", {"scan_id": sid, "items": items}, tok)
        assert st == 200, (st, j)
        job = wait_job(sid, ("ready",))
        assert job["count"] == 4 and job["n_picks"] == 4, job
        st, j = post("/api/find/delete/start", {"scan_id": sid, "job": job["id"], "count": 4}, tok)
        job = wait_job(sid, ("done",))
        assert job["deleted"] == 4 and len([p for p in _files(root) if p.endswith("!Readme.txt")]) == 8
        fdir = get("/api/find/summary?scan=%d" % sid)["find"]["dir"]
        st, j = post("/api/scan/delete", {"scan_id": sid}, tok)
        assert st == 200 and j["ok"], (st, j)
        assert os.path.isdir(fdir) and FF.has_delete_records(fdir) and os.path.exists(os.path.join(fdir, FF.DEL_LOG))
        # E11 감사 로그 — 누가(주소) 무엇을 얼마나
        st, j = post("/api/audit", {}, tok)
        acts = [e["action"] for e in j["events"]]
        assert "find_delete_start" in acts and "find_delete_done" in acts and "find_delete_paused" in acts, acts[:20]
        e1 = [e for e in j["events"] if e["action"] == "find_delete_start" and e["ok"]][-1]
        assert e1["ip"] == "127.0.0.1" and "100개" in e1["detail"] and "*.tmp" in e1["detail"], e1
        # E12 API 토큰(포털이 쓰는 인증)만으로는 지울 수 없다 — 엣지 화면의 로그인 토큰이 있어야 한다
        assert "/api/find/delete/start" in SV.OP_PROTECTED_POSTS and "/api/find/delete/prepare" in SV.OP_PROTECTED_POSTS
        assert "/api/find/delete/resume" in SV.OP_PROTECTED_POSTS and "/api/find/delete/pause" not in SV.OP_PROTECTED_POSTS
        post("/api/settings", {"api_token": "portal-secret"}, tok)
        h = dict(hdr, **{"X-Auth-Token": "portal-secret"})
        req = urllib.request.Request(base + "/api/find/delete/prepare",
                                     data=json.dumps({"scan_id": sid2, "path": root}).encode(), headers=h)
        try:
            urllib.request.urlopen(req, timeout=10)
            raise AssertionError("API 토큰만으로 통과")
        except urllib.error.HTTPError as e:
            assert e.code == 401, e.code
    finally:
        try:
            ctl.stop_all()
        except Exception:  # noqa: BLE001
            pass
        httpd.shutdown()
        httpd.server_close()
        shutil.rmtree(d, ignore_errors=True)
    print("[E1~E12] OK  서버 — 기본 꺼짐 · 로그인 · 검사 · 수 입력 · 결과 표시 · 끄면 멈춤 · 끝난 스캔만 · 감사 로그 · 포털 토큰 불가")


# ---------------------------------------------------------------- G (2.2.0 리뷰에서 나온 것 — 고친 뒤 다시 생기지 않게)
def _tmps(root):
    return len([p for p in _files(root) if p.endswith(".tmp")])


def _codes(fdir):
    """목록 폴더의 줄별 결과 코드 → {코드: 수}(0 포함, 범위 안 줄 기준이 아니라 결과 파일 전체)."""
    out = {}
    for e in FF.read_manifest(fdir):
        st = FD.read_status(fdir, e["f"])
        n = sum(1 for _ in FF.iter_part(os.path.join(fdir, e["f"])))
        for i in range(n):
            c = st[i] if i < len(st) else 0
            out[c] = out.get(c, 0) + 1
    return out


def check_g_review() -> None:
    # G1 결과 기록이 묶음 중간에서 실패 — 그때까지 처리한 줄을 빠뜨리지 않고(수), 이어 해도 확인한 수(100)를 넘지 않는다.
    #    (고치기 전: 묶음의 수가 통째로 빠져 이어 하기가 '남은 수'를 크게 잡았고, 100개 확인에 129개를 지웠다 — 리뷰 재현)
    d = tempfile.mkdtemp(prefix="iu220g1_")
    saved = FD.BATCH
    try:
        root, fdir = d + "/tree", d + "/found"
        _flat(root, n_dirs=10, per=40)
        _scan(root, fdir, ["*.tmp"])
        t = _M()
        FD.BATCH = 50
        t.m.prepare(scan_id=20, root=root, found_dir=fdir, path=root, limit=100, workers=1)
        j = t.wait(("ready",))
        real = os.pwrite
        calls = {"n": 0}

        def bad(fd, data, off):
            calls["n"] += 1
            if calls["n"] == 30:                 # 15번째 줄의 '끝 결과' 기록(줄마다 두 번: 처리 중 → 끝 결과)
                raise OSError(5, "Input/output error")
            return real(fd, data, off)
        os.pwrite = bad
        try:
            t.m.start(j["id"], 100)
            jp = t.wait(("paused",))
        finally:
            os.pwrite = real
        assert jp["done"] == 15 and jp["deleted"] == 15 and jp["pending"] == 1, jp
        assert _tmps(root) == 400 - 15 and "결과를 남기지 못해" in jp["err"], jp
        assert _codes(fdir).get(FD.PENDING) == 1                       # 지웠지만 끝 결과를 못 남긴 줄은 '확인 못 함'
        assert t.m.resume(j["id"])["ok"]
        jd = t.wait(("done",))
        assert _tmps(root) == 300 and jd["done"] == 100 and jd["deleted"] == 100, (_tmps(root), jd)
        tot = t.m.totals(fdir)
        assert tot["deleted"] == 99 and tot["pending"] == 1, tot
        # G8 '확인 못 함' 줄은 다음 작업이 다시 확인한다(이미 지워졌으면 '이미 없음')
        j2 = t.run(scan_id=20, root=root, found_dir=fdir, path=root, limit=5)
        assert j2["count"] == 5 and j2["gone"] == 1 and j2["deleted"] == 4, j2
        assert t.m.totals(fdir)["pending"] == 0
    finally:
        FD.BATCH = saved
        shutil.rmtree(d, ignore_errors=True)
    # G2 지우지 못한 줄이 있는 채로 멈춤 → 이어 하기: 손대지 않은 줄을 빠뜨리지 않고, 수가 실제와 맞는다
    #    (고치기 전: 이어 할 때 지우지 못한 줄을 먼저 다시 보내 '남은 수'를 써 버려 44개가 손대지 않은 채 '끝남')
    d = tempfile.mkdtemp(prefix="iu220g2_")
    try:
        root, fdir = d + "/tree", d + "/found"
        _flat(root, n_dirs=6, per=50)
        _scan(root, fdir, ["*.tmp"])
        real = os.unlink

        def picky(name, *a, **k):
            time.sleep(0.002)
            if str(name).startswith("n00"):                            # 폴더마다 10개(n000~n009)는 권한 없음
                raise PermissionError(13, "Permission denied")
            return real(name, *a, **k)
        os.unlink = picky
        try:
            t = _M()
            t.m.prepare(scan_id=21, root=root, found_dir=fdir, path=root, workers=2)
            j = t.wait(("ready",))
            t.m.start(j["id"], 300)
            end = time.time() + 20
            while t.m.current().done < 120 and time.time() < end:
                time.sleep(0.005)
            t.m.pause(j["id"])
            jp = t.wait(("paused",))
            assert 0 < jp["done"] < 300, jp
            assert t.m.resume(j["id"])["ok"]
            jd = t.wait(("done",))
        finally:
            os.unlink = real
        assert jd["count"] == 300 and jd["done"] == 300 and jd["failed"] == 60 and jd["deleted"] == 240, jd
        assert _tmps(root) == 60 and jd["note"] is None, jd
        assert t.m.totals(fdir) == {"deleted": 240, "gone": 0, "changed": 0, "failed": 60, "unsafe": 0, "pending": 0}
        assert _codes(fdir).get(0, 0) == 0
    finally:
        shutil.rmtree(d, ignore_errors=True)
    # G3 목록의 깨진 줄(이름에 NUL·짝 없는 서로게이트, 숫자가 아닌 값) — 그 줄만 '경로가 바뀌어 건너뜀', 작업은 계속
    d = tempfile.mkdtemp(prefix="iu220g3_")
    try:
        fd = os.open(d, os.O_RDONLY)
        try:
            _mk(d + "/ok.tmp", 2)
            st = os.stat(d + "/ok.tmp")
            for args in (("a\0b", 2, int(st.st_mtime), st.st_uid), ("\udc00x", 2, int(st.st_mtime), st.st_uid),
                         ("ok.tmp", "2", int(st.st_mtime), st.st_uid), ("ok.tmp", 2, int(st.st_mtime), True),
                         (None, 2, 0, 0), ("ok.tmp", 2.0, int(st.st_mtime), st.st_uid)):
                code, _msg = FD.remove_one(fd, *args)
                assert code == FD.UNSAFE, (args, code)
            assert os.path.exists(d + "/ok.tmp")
            w = FD._Walker(fd, d)
            for bad in (d + "/x\0y", None, 5):
                assert w.enter(bad)[1] == FD.UNSAFE, bad
            w.close()
            assert FD.remove_one(fd, "ok.tmp", 2, int(st.st_mtime), st.st_uid)[0] == FD.DELETED
        finally:
            os.close(fd)
    finally:
        shutil.rmtree(d, ignore_errors=True)
    # G4 다른 스캔의 번호로 시작·이어 하기를 부르면 거절 · G5 멈춘 작업이 남은 목록은 새로 준비하지 않는다(덮어쓰지 않게)
    # G6 경계(span): 수가 어긋나도(파일이 깨져 done=0, count=백만) 센 범위 밖은 다루지 않는다
    d = tempfile.mkdtemp(prefix="iu220g4_")
    try:
        root, fdir = d + "/tree", d + "/found"
        _flat(root, n_dirs=10, per=30)
        _scan(root, fdir, ["*.tmp"])
        t = _M()
        t.m.prepare(scan_id=22, root=root, found_dir=fdir, path=root, limit=50, workers=1)
        j = t.wait(("ready",))
        r = t.m.start(j["id"], 50, scan_id=23)
        assert not r["ok"] and "이 스캔의 것이 아닙니다" in r["reason"], r
        r = t.m.start(j["id"], 50, scan_id=22, found_dir=d + "/other")
        assert not r["ok"] and _tmps(root) == 300, r
        with _SlowUnlink(0.01):
            assert t.m.start(j["id"], 50, scan_id=22, found_dir=fdir)["ok"]
            time.sleep(0.12)
            t.m.pause(j["id"])
            jp = t.wait(("paused",))
        assert 0 < jp["done"] < 50, jp
        r = t.m.resume(j["id"], scan_id=99)
        assert not r["ok"] and "이 스캔의 것이 아닙니다" in r["reason"], r
        # 서버가 다시 시작된 것처럼(새 관리자) — 멈춘 작업이 남은 목록은 새로 준비하지 않는다
        t2 = _M()
        r = t2.m.prepare(scan_id=22, root=root, found_dir=fdir, path=root)
        assert not r["ok"] and "멈춘 지우기 작업" in r["reason"], r
        # 파일의 수가 깨져도(지운 수 0, 지울 수 백만) 센 범위(50개) 밖은 다루지 않는다
        jf = FD.load_job(fdir)
        jf["done"], jf["count"] = 0, 10 ** 6
        with open(os.path.join(fdir, FF.DEL_JOB), "w") as fh:
            json.dump(jf, fh)
        assert t2.m.resume(j["id"], found_dir=fdir, scan_id=22, root=root)["ok"]
        jd = t2.wait(("done",))
        assert _tmps(root) == 250 and t2.m.totals(fdir)["deleted"] == 50, (_tmps(root), jd)
        # 경계가 없는(또는 깨진) 작업 기록은 이어 하지 않는다
        t2.m.prepare(scan_id=22, root=root, found_dir=fdir, path=root, limit=10, workers=1)
        j3 = t2.wait(("ready",))
        with _SlowUnlink(0.02):
            t2.m.start(j3["id"], 10)
            time.sleep(0.05)
            t2.m.pause(j3["id"])
            t2.wait(("paused", "done"))
        jf = FD.load_job(fdir)
        if jf["state"] == "paused":
            jf["span"] = None
            with open(os.path.join(fdir, FF.DEL_JOB), "w") as fh:
                json.dump(jf, fh)
            t3 = _M()
            r = t3.m.resume(j3["id"], found_dir=fdir, scan_id=22, root=root)
            assert not r["ok"] and "올바르지 않습니다" in r["reason"], r
        # G7 멈춤을 누른 사이에 다 끝났으면 '끝남'(멈춤으로 남아 다른 작업을 막지 않게)
        root5, f5 = d + "/tree5", d + "/found5"
        _flat(root5, n_dirs=1, per=5)
        _scan(root5, f5, ["*.tmp"])
        t4 = _M()
        jd = t4.run(scan_id=24, root=root5, found_dir=f5, path=root5)
        assert jd["state"] == "done" and jd["done"] == 5, jd
        job = t4.m.current()
        with job._lock:
            job.state = "running"
        job._finish("paused")
        assert job.state == "done", job.state
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("[G1~G8] OK  리뷰 지적 — 기록 실패해도 확인한 수를 넘지 않음 · 멈춘 뒤 이어 하기의 수 · 깨진 줄 · 다른 스캔 번호 · "
          "멈춘 작업 덮어쓰기 · 경계 · 끝에 누른 멈춤")


# ---------------------------------------------------------------- H 목록 내려받기(여러 형식) — 사용자 요청 "rm -rf 를 붙여서
# export 할지, path 를 export 할지 다양한 옵션". 스크립트는 실제로 sh 로 돌려서 '목록의 파일만' 지워지는지 본다.
NASTY = ["a b.tmp", "it's.tmp", "$(touch PWNED).tmp", "`touch PWNED2`.tmp", "-rf.tmp", "new\nline.tmp", "!Readme.tmp",
         "*.tmp", "semi;colon.tmp", "back\\slash.tmp", "한글 이름.tmp", "tab\tname.tmp", "  lead.tmp"]


def _nasty_tree(root):
    for i, nm in enumerate(NASTY):
        _mk(os.path.join(root, "d%02d" % (i % 3), nm), 2)
    bad = os.path.join(os.fsencode(root), b"d00", b"\xff\xfe-latin.tmp")      # UTF-8 이 아닌 이름
    with open(bad, "wb") as fh:
        fh.write(b"xx")
    for i in range(3):
        _mk(os.path.join(root, "d%02d" % i, "keep.dat"), 2)
    os.symlink("keep.dat", os.path.join(root, "d01", "link.tmp"))            # 링크(기본으로 빼야 한다)


def _all_bytes(root):
    out = set()
    for dp, dn, fn in os.walk(os.fsencode(root)):
        for f in fn:
            out.add(os.path.join(dp, f))
        for x in dn:
            if os.path.islink(os.path.join(dp, x)):
                out.add(os.path.join(dp, x))
    return out


def check_h_export() -> None:
    import subprocess
    from isilon_usage import findexport as FX
    d = tempfile.mkdtemp(prefix="iu220h_")
    try:
        root, fdir = d + "/tree", d + "/found"
        _nasty_tree(root)
        _scan(root, fdir, ["*.tmp"])
        before = _all_bytes(root)
        tmp_files = {p for p in before if p.endswith(b".tmp") and not os.path.islink(p)}
        assert len(tmp_files) == len(NASTY) + 1, len(tmp_files)
        # H1 경로만(NUL 구분) — 바이트 그대로, 일반 파일만(링크 뺌)
        raw = b"".join(FX.iter_bytes(fdir, root, root, fmt="paths0"))
        got = set(x for x in raw.split(b"\0") if x)
        assert got == tmp_files, (got ^ tmp_files)
        # H2 경로만(줄마다) — 줄바꿈이 든 이름은 뺀다(나타낼 수 없음), 나머지는 그대로
        info = {}
        raw = b"".join(FX.iter_bytes(fdir, root, root, fmt="paths", info=info))
        got = set(x for x in raw.split(b"\n") if x)
        assert got == {p for p in tmp_files if b"\n" not in p} and info == {"lines": len(tmp_files) - 1, "skipped": 1}, info
        # H3 경로 앞부분 바꾸기 · 범위(폴더 하나)
        raw = b"".join(FX.iter_bytes(fdir, root, root + "/d01", fmt="paths0", prefix="/ifs/data/x"))
        got = [x for x in raw.split(b"\0") if x]
        assert got and all(x.startswith(b"/ifs/data/x/d01/") for x in got), got
        assert FX.check_prefix("ifs/x")[1] and FX.check_prefix("/a/../b")[1] and FX.check_prefix("/a\nb")[1]
        assert FX.check_prefix("/ifs/data/")[0] == "/ifs/data" and FX.check_prefix("")[0] is None
        # H4 지우기 스크립트(rm -f, 검사 켬)를 실제로 sh 로 돌린다 — 목록의 일반 파일만 지워지고, 이상한 이름이 명령이 되지 않는다
        script = os.path.join(d, "rm.sh")
        with open(script, "wb") as fh:
            for b in FX.iter_bytes(fdir, root, root, fmt="sh", title="test"):
                fh.write(b)
        body = open(script, "rb").read()
        assert body.startswith(b"#!/bin/sh\n") and b"rm -f -- '" in body and b"[ -f '" in body
        # 스캔 뒤에 바뀐 것: 목록의 파일 하나는 폴더로(안에 파일), 하나는 링크로 — 검사가 건너뛴다
        victim_dir = os.path.join(root, "d01", "!Readme.tmp") if os.path.exists(os.path.join(root, "d01", "!Readme.tmp")) \
            else [p.decode() for p in tmp_files if p.endswith(b"!Readme.tmp")][0]
        os.unlink(victim_dir)
        os.mkdir(victim_dir)
        _mk(os.path.join(victim_dir, "inner.dat"), 2)
        victim_link = [p.decode() for p in tmp_files if p.endswith(b"a b.tmp")][0]
        os.unlink(victim_link)
        os.symlink("keep.dat", victim_link)
        work = os.path.join(d, "work")
        os.mkdir(work)
        r = subprocess.run(["sh", script], cwd=work, capture_output=True, timeout=60)
        assert r.returncode == 0, r.stderr
        after = _all_bytes(root)
        left_tmp = {p for p in after if p.endswith(b".tmp")}
        assert left_tmp == {os.fsencode(victim_link), os.path.join(os.fsencode(root), b"d01", b"link.tmp")}, left_tmp
        assert os.path.isfile(os.path.join(victim_dir, "inner.dat"))          # 폴더로 바뀐 것은 그대로
        assert all(os.path.exists(os.path.join(root, "d%02d" % i, "keep.dat")) for i in range(3))
        assert not os.listdir(work) and not any(b"PWNED" in p for p in _all_bytes(d))   # 이름이 명령으로 돌지 않았다
        # H5 rm -rf 에 검사를 끄면 경고 줄이 들어가고, 형식 검사
        txt = b"".join(FX.iter_bytes(fdir, root, root, fmt="sh", rm="rf", guard=False)).decode("utf-8", "replace")
        assert "rm -rf -- '" in txt and "검사가 꺼져" in txt and "[ -f" not in txt
        for bad in (dict(fmt="xml"), dict(fmt="sh", rm="r")):
            try:
                b"".join(FX.iter_bytes(fdir, root, root, **bad))
                raise AssertionError(bad)
            except ValueError:
                pass
        # H6 이미 끝난 줄 빼기(todo) — 지우기 기능의 결과를 따른다. CSV 는 결과 칸을 보여 준다(수식 칸은 막음)
        _mk(os.path.join(root, "d02", "=cmd.tmp"), 2)
        shutil.rmtree(fdir)
        _scan(root, fdir, ["*.tmp", "*.dat"])
        t = _M()
        j = t.run(scan_id=30, root=root, found_dir=fdir, path=root, pi=1)        # *.dat 를 지운다
        assert j["deleted"] >= 3, j
        all0 = set(x for x in b"".join(FX.iter_bytes(fdir, root, root, fmt="paths0", todo=False)).split(b"\0") if x)
        todo0 = set(x for x in b"".join(FX.iter_bytes(fdir, root, root, fmt="paths0")).split(b"\0") if x)
        assert all(x.endswith(b".dat") for x in all0 - todo0) and len(all0 - todo0) == j["deleted"], (all0 - todo0)
        csv = "".join(FX.iter_csv(fdir, root, root))
        lines = csv.split("\r\n")
        assert lines[0].endswith(",지우기 결과") and sum(1 for x in lines if x.endswith(",지움")) == j["deleted"]
        assert any("'=cmd.tmp" in x or "/=cmd.tmp" in x for x in lines) and not any(x.startswith("=") for x in lines)
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("[H1~H6] OK  목록 내려받기 — NUL·줄 단위 경로(바이트 그대로) · 앞부분 바꾸기 · rm 스크립트를 실제로 실행"
          "(이상한 이름·폴더/링크로 바뀐 것) · 끝난 줄 빼기 · CSV 결과 칸")


# ---------------------------------------------------------------- F
def check_f_settings_ui_docs() -> None:
    assert ST.DEFAULTS["find_delete"] is False
    d = tempfile.mkdtemp(prefix="iu220f_")
    try:
        for v, exp in ((True, True), (False, False), ("true", False), (1, False), (None, False)):
            assert ST.save(d, dict(ST.DEFAULTS, find_delete=v))["find_delete"] is exp, v
    finally:
        shutil.rmtree(d, ignore_errors=True)
    assert FD.supported()
    dash = _read("dashboard.html")
    for needle in ("/api/find/delete/status", '"/api/find/delete/" + op', 'data-fdel="prepare"', 'data-fdel="start"',
                   'data-fdel="pause"', 'data-fdel="resume"', 'data-fdel="cancel"',
                   "/api/find/delete/export", "setFindDelete", "foundDel", "먼저 ", "되살릴 수 없습니다"):
        assert needle in dash, needle
    en = _read("i18n_en.js")
    for needle in ("찾은 파일 지우기", "되살릴 수 없습니다"):
        assert needle in en, needle
    assert "finddelete.py" in pkgfiles.PACKAGE_FILES if hasattr(pkgfiles, "PACKAGE_FILES") else True
    with open(os.path.join(REPO, "docs", "USER_GUIDE.md"), encoding="utf-8") as fh:
        guide = fh.read()
    for needle in ("찾은 파일 지우기", "/api/find/delete/prepare", "find_delete"):
        assert needle in guide, needle
    with open(os.path.join(REPO, "CHANGELOG.md"), encoding="utf-8") as fh:
        assert "[2.2.0]" in fh.read()
    print("[F1~F4] OK  설정 기본값(꺼짐)·정리, 화면·영문 사전·문서·패키지")


def main() -> int:
    for fn in (check_a_basic, check_b_must_not_delete, check_c_control, check_d_records, check_e_server,
               check_g_review, check_h_export, check_f_settings_ui_docs):
        fn()
    print("모든 테스트 통과 ✅")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
