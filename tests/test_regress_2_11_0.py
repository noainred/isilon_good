"""2.11.0 회귀 테스트 — 회차로 나눠 지우기(사용자 요청: "5천만개 이상의 파일을 지워야 될 수 있어, 한번에 모두 실행할 수
없으니 구현 가능한 방법을 제안해줘" → 제안을 "반영해줘").

승인은 한 번(전체 수 입력), 실행은 계획 안에서 여러 회차로. 파일시스템을 직접 보고 '계획이 멈추라고 한 뒤로는 하나도 더
지우지 않는다'와 '끝까지 가면 빠짐·겹침 없이 다 지운다'를 확인한다. 시간대는 시계(FD._wall)를 바꿔 끼워 본다.

  A. 계획: 정리(normalize_plan)·허용 시간대 계산(자정을 넘는 시간대, 끝 시각은 밖)·이어 할 시각(due_at).
  B. 끝난 것 넘기기: 넘겨 읽은 결과가 예전 읽기와 같다(순서·줄 번호·코드) · 끝난 조각은 열지 않는다 · 센 수가 같다 ·
     경계를 자리(조각·줄)로도 지킨다(수가 어긋나도 그 뒤는 지우지 않는다) · 예전 형식의 멈춘 작업은 예전 방식으로 이어 한다.
  C. 회차: 파일 수 상한(정확히 그 수) · 시간 상한 · 허용 시간대가 끝나면 서고 다음 시간대에 스스로 이어 함 ·
     시간대 밖의 승인은 기다림(아무것도 지우지 않음) · 속도 상한 · 기다리는 작업 멈춤·그만두기 · 도는 중 계획 바꾸기 ·
     스스로 멈춘 작업은 스스로 이어 하지 않음.
  D. 다시 시작: 승인 때 켠 작업만 다시 올린다(기다리던 것 · 내릴 때 멈춘 것) · 켜지 않은 작업은 멈춤으로 보이고 사람이
     이어 한다 · 지우는 중에 죽은 작업은 올리지 않는다 · 망가진 작업 파일은 올리지 않는다.
  E. 서버: 계획 받기(start·resume·plan)·검사·로그인, 주기 확인(_finddel_tick)이 사람이 이어 할 때와 같은 조건을 본다,
     설정을 끄면 기다리는 작업도 멈춤, 지우는 중에는 자동 업그레이드를 미룬다, 다시 켠 서버가 작업을 다시 올린다,
     끝·스스로 멈춤만 알린다, 포탈로 가는 요약.
  F. 화면·영문 사전·문서·패키지.
  G. 독립 리뷰에서 나온 것: 회차가 끝나는 순간에 들어온 멈춤·그만두기가 사라지지 않는다 · 서는 중이던 작업도 설정을 끄면
     멈춤 · 예전 작업이 지우지 못한 줄을 **모든 회차에서** 다시 시도하되 이 작업이 시도한 줄은 한 번만(멈춤·한도·다시 시작을
     섞어 여러 번) · 깨진 작업 파일(무한대 시각·모르는 이름·틀린 값)이 조회·다시 올리기를 깨지 않는다 · 묶음마다 시계를 본다 ·
     한 줄도 못 다루는 회차가 이어지면 멈춘다 · 내리는 중에는 회차를 시작하지 않는다 · 시각은 아스키 숫자만.
직접 실행: python3 tests/test_regress_2_11_0.py
"""

import errno
import json
import os
import random
import re
import shutil
import sys
import tempfile
import threading
import time
import types
import urllib.error
import urllib.request

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
HERE = os.path.join(REPO, "isilon_usage")

from isilon_usage import pscan, server as SV, upgrade as UPG  # noqa: E402
from isilon_usage import findfiles as FF, finddelete as FD, pkgfiles  # noqa: E402
from isilon_usage import notify as NT, portal as PT  # noqa: E402
from isilon_usage import __version__  # noqa: E402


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


def _scan(root, fdir, pats, **kw):
    r = pscan.parallel_scan(root, processes=2, find={"spec": _spec(pats, **kw), "dir": fdir})
    assert r["find"]["ok"], r["find"]
    return r


def _flat(root, n_dirs=12, per=50):
    """폴더 n_dirs 개에 지울 파일(*.tmp) per 개씩 + 남길 파일 하나씩."""
    for a in range(n_dirs):
        for k in range(per):
            _mk("%s/g%02d/n%03d.tmp" % (root, a, k), 2)
        _mk("%s/g%02d/keep.dat" % (root, a), 2)


def _files(root):
    """트리의 모든 파일·링크 경로 모음."""
    out = set()
    for dp, _dn, fn in os.walk(root):
        for f in fn:
            out.add(os.path.join(dp, f))
    return out


def _tmps(root):
    n = 0
    for _dp, _dn, fn in os.walk(root):
        n += sum(1 for f in fn if f.endswith(".tmp"))
    return n


def _keeps(root):
    n = 0
    for _dp, _dn, fn in os.walk(root):
        n += sum(1 for f in fn if f == "keep.dat")
    return n


def _at(h, m=0, day=10):
    """서버 시각으로 2026-03-<day> h:m 의 시각(초)."""
    return time.mktime((2026, 3, day, h, m, 0, 0, 0, -1))


class _Clock:
    """FD._wall 을 바꿔 끼운다 — 허용 시간대·회차 시간 상한이 보는 시계."""

    def __init__(self, t):
        self.t = t

    def __enter__(self):
        self.real = FD._wall
        FD._wall = lambda: self.t
        return self

    def __exit__(self, *a):
        FD._wall = self.real


class _SlowUnlink:
    """지우기를 느리게(느린 NAS 흉내) — 도는 중에 멈춤·시간대 끝을 걸어 본다."""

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


class _M:
    """관리자 + 감사 기록 + 끝 알림 모음 + 상태 기다리기."""

    def __init__(self):
        self.audit = []
        self.ended = []
        self.m = FD.Manager(audit=lambda a, ok, det, ip: self.audit.append((a, ok, det, ip)),
                            ended=lambda job, state, hold: self.ended.append((state, hold, job["done"])))

    def wait(self, states, t=30):
        end = time.time() + t
        j = None
        while time.time() < end:
            j = self.m.current()
            if j is not None and j.state in states:
                th = j._thread
                if th is not None and j.state not in ("counting", "running", "pausing"):
                    th.join(30)
                time.sleep(0.02)
                return j.public()
            time.sleep(0.01)
        raise AssertionError("시간 초과: %s" % (j and j.state))

    def ready(self, **kw):
        res = self.m.prepare(**kw)
        assert res["ok"], res
        j = self.wait(("ready", "empty", "error"))
        assert j["state"] == "ready", j
        return j

    def start(self, j, plan=None, **kw):
        pl = None
        if plan is not None:
            pl, err = FD.normalize_plan(plan)
            assert err is None, err
        res = self.m.start(j["id"], j["count"], ip="10.0.0.9", plan=pl, **kw)
        assert res["ok"], res
        return res["job"]


def _plan(**kw):
    pl, err = FD.normalize_plan(kw)
    assert err is None, err
    return pl


# ---------------------------------------------------------------- A
def check_a_plan() -> None:
    # A1 정리 — 없으면 조건 없음, 시간대는 글·분 둘 다, 값의 범위
    assert FD.normalize_plan(None) == (dict(FD.NO_PLAN), None)
    assert FD.normalize_plan({}) == (dict(FD.NO_PLAN), None)
    pl, err = FD.normalize_plan({"win": "22:00-06:00", "per": 3000000, "secs": 21600, "rate": 500, "auto": True})
    assert err is None and pl == {"win": [1320, 360], "per": 3000000, "secs": 21600, "rate": 500, "auto": True}, pl
    assert FD.normalize_plan({"win": [540, 1080]})[0]["win"] == [540, 1080]
    assert FD.normalize_plan({"win": "9:05~18:30"})[0]["win"] == [545, 1110]
    assert FD.normalize_plan({"win": "", "per": None, "rate": ""})[0] == dict(FD.NO_PLAN)
    for bad in ("x", [1], {"win": "22:00"}, {"win": "25:00-06:00"}, {"win": "22:00-22:00"}, {"win": "22:60-23:00"},
                {"win": [1, 2, 3]}, {"win": [-1, 5]}, {"win": [0, 1440]}, {"win": [True, 5]}, {"win": 5},
                {"per": 0}, {"per": "100"}, {"per": True}, {"per": 1.5}, {"per": FD.PLAN_PER_MAX + 1},
                {"secs": 59}, {"secs": FD.PLAN_SECS_MAX + 1}, {"rate": 0}, {"rate": FD.PLAN_RATE_MAX + 1},
                {"auto": "yes"}, {"auto": 1}):
        pl, err = FD.normalize_plan(bad)
        assert pl is None and err, (bad, pl, err)
    assert FD.plan_text(_plan(win="22:00-06:00", per=100, rate=5, auto=True)) == \
        "시간대 22:00~06:00 · 회차 100개 · 초당 5개 · 다시 시작해도 이어 함"
    assert FD.plan_text(dict(FD.NO_PLAN)) == "계획 없음"
    # A2 허용 시간대 — 자정을 넘는 시간대, 끝 시각은 밖이다
    night, day = [1320, 360], [540, 1080]
    for h, m, want in ((21, 59, False), (22, 0, True), (23, 30, True), (0, 0, True), (5, 59, True), (6, 0, False),
                       (12, 0, False)):
        assert FD.in_window(night, _at(h, m)) is want, (h, m)
    for h, m, want in ((8, 59, False), (9, 0, True), (17, 59, True), (18, 0, False), (23, 0, False)):
        assert FD.in_window(day, _at(h, m)) is want, (h, m)
    assert FD.in_window(None, _at(3)) is True
    assert FD.win_secs(night) == 8 * 3600 and FD.win_secs(day) == 9 * 3600 and FD.win_secs(None) is None
    # A3 다음에 시작·끝나는 시각 — 시간대 안이어도 '다음 시작'은 내일이다
    assert FD.next_open(night, _at(21)) == _at(22)
    assert FD.next_open(night, _at(22)) == _at(22, day=11)          # 지금 막 시작했다 — 다음 시작은 내일
    assert FD.next_open(night, _at(23)) == _at(22, day=11)
    assert FD.next_open(night, _at(3)) == _at(22)
    assert FD.next_close(night, _at(23)) == _at(6, day=11) and FD.next_close(night, _at(3)) == _at(6)
    assert FD.next_close(None, _at(3)) is None and FD.next_open(None, _at(3)) == _at(3)
    # A4 기다리는 작업이 이어 할 시각
    j = FD.Job(None, "/nonexistent", id="x", plan=_plan(win="22:00-06:00"), state="waiting", hold="window",
               held_at=_at(6, day=11))
    assert j.due_at(_at(10, day=11)) == _at(22, day=11)             # 시간대 밖 — 오늘 밤
    assert j.due_at(_at(23, day=11)) == _at(23, day=11)             # 시간대 안 — 지금
    j.hold, j.held_at = "round", _at(23)                             # 어젯밤 23시에 회차 한도를 채웠다
    assert j.due_at(_at(23, 30)) == _at(22, day=11)                 # 같은 시간대 안에서는 다시 시작하지 않는다
    assert j.due_at(_at(5, day=11)) == _at(22, day=11)
    assert j.due_at(_at(22, 5, day=11)) == _at(22, 5, day=11)       # 새 시간대가 시작됐다 — 지금
    assert j.due_at(_at(7, day=12)) == _at(22, day=12)              # 서버가 꺼져 있어 한 밤을 놓쳤다 — 다음 시간대
    j.plan = _plan()                                                 # 시간대가 없으면 늘 지금
    j.hold = "window"
    assert j.due_at(_at(7, day=12)) == _at(7, day=12)
    print("[A1~A4] OK  계획 정리 · 허용 시간대(자정을 넘는 시간대·끝 시각은 밖) · 다음 시작/끝 · 이어 할 시각")


# ---------------------------------------------------------------- B
def _mark(fdir, part, lines, code):
    path = FD.status_path(fdir, part)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        for i in lines:
            os.pwrite(fd, bytes((code,)), i)
    finally:
        os.close(fd)


def _expand(fdir, path, pidx, fast):
    """범위의 항목을 (조각, 줄, 종류, 코드) 로 — 넘긴 조각은 ("skip", 조각, 수) 로."""
    out = []
    for f, i, _d, name, _sz, _mt, _uid, typ, code in FD.scope_items(fdir, path, pidx, None, fast=fast):
        out.append(("skip", f, code) if i is None else (f, i, typ, code, name is not None))
    return out


def check_b_skip() -> None:
    d = tempfile.mkdtemp(prefix="iu2110b_")
    try:
        root, fdir = d + "/tree", d + "/found"
        _flat(root, n_dirs=8, per=40)
        for a in range(8):
            _mk("%s/g%02d/!Readme.txt" % (root, a), 5)
        os.symlink("n000.tmp", root + "/g07/link.tmp")              # 목록에 링크 줄이 하나 든다(지우지 않는 줄)
        _scan(root, fdir, ["*.tmp", "!Readme.txt"])
        man = FF.read_manifest(fdir)
        parts = [e["f"] for e in man if e.get("f")]
        assert len(parts) == 8, parts
        lines = {e["f"]: sum(e["n"]) for e in man}
        # B1 손댄 것이 없을 때 — 넘겨 읽기와 예전 읽기가 같다
        plain = _expand(fdir, root, None, False)
        assert _expand(fdir, root, None, True) == plain and len(plain) == 8 * 41 + 1
        # B2 조각 셋을 여러 모양으로: 전부 끝남 · 일부 끝남 · 끝난 줄과 지우지 못한 줄이 섞임
        _mark(fdir, parts[0], range(lines[parts[0]]), FD.DELETED)
        _mark(fdir, parts[1], range(0, 30), FD.GONE)
        _mark(fdir, parts[2], range(lines[parts[2]]), FD.DELETED)
        _mark(fdir, parts[2], (3, 17), FD.FAILED)
        _mark(fdir, parts[3], (0, 1, 2), FD.CHANGED)
        _mark(fdir, parts[3], (5,), FD.PENDING)
        # 손으로 '끝남'이라 적은 줄의 파일은 실제로는 남아 있다 — 어떤 작업도 이 파일들을 지우면 안 된다
        final = ({(parts[0], i) for i in range(lines[parts[0]])} | {(parts[1], i) for i in range(30)}
                 | {(parts[2], i) for i in range(lines[parts[2]]) if i not in (3, 17)} | {(parts[3], i) for i in (0, 1, 2)})
        protected = {os.path.join(r[2], r[3]) for r in FF.iter_found(fdir, root) if (r[0], r[1]) in final}
        assert len(protected) == 41 + 30 + 39 + 3
        plain = _expand(fdir, root, None, False)
        fast = _expand(fdir, root, None, True)
        assert ("skip", parts[0], lines[parts[0]]) in fast and sum(1 for x in fast if x[0] == "skip") == 1, fast[:3]
        # 넘긴 조각을 풀어 견준다 — 순서·줄 번호·코드가 같고, 끝난 줄만 이름 없이(풀지 않고) 온다
        flat = []
        for x in fast:
            if x[0] == "skip":
                flat += [p[:4] for p in plain if p[0] == x[1]]
                assert all(p[3] == FD.DELETED for p in plain if p[0] == x[1])
            else:
                flat.append(x[:4])
                assert x[4] is (x[3] in FD.RETRY), x           # 이름이 있다 ⇔ 아직 다룰 줄(끝난 줄은 풀지 않았다)
        assert flat == [p[:4] for p in plain]
        # 지울 수 있는 줄(다시 손댈 줄)의 모음이 같다
        todo = lambda rows: [(r[0], r[1]) for r in rows if r[0] != "skip" and r[2] == "f" and r[3] in FD.RETRY]  # noqa: E731
        assert todo(fast) == todo(plain) and len(todo(plain)) == 8 * 41 - 41 - 30 - 39 - 3
        # B3 찾는 이름 하나로 좁히면 줄을 풀어야 그 이름인지 안다 — 줄마다 넘기지는 않되, 다 끝난 조각은 그래도 넘긴다
        p1 = _expand(fdir, root, 1, True)
        assert p1[0] == ("skip", parts[0], 1) and all(x[4] for x in p1[1:]) and len(p1) == 8, p1
        assert [x[:4] for x in p1[1:]] == [x[:4] for x in _expand(fdir, root, 1, False)[1:]]
        # 폴더 하나로 좁힌 범위(단위 전체가 범위 안)도 같다
        sub = root + "/g01"
        assert [x[:4] for x in _expand(fdir, sub, None, True)] == [x[:4] for x in _expand(fdir, sub, None, False)]
        # B4 끝난 조각은 열지 않는다(목록 파일을 읽지 않는다)
        opened = []
        real = FF._part_items

        def spy(path, *a, **k):
            opened.append(os.path.basename(path))
            return real(path, *a, **k)
        FF._part_items = spy
        try:
            list(FD.scope_items(fdir, root, None, None, fast=True))
        finally:
            FF._part_items = real
        assert parts[0] not in opened and sorted(opened) == sorted(parts[1:]), opened
        # B5 세기 — 넘겨 세도 예전과 같은 수(지울 것·이미 끝난 것·링크·경계)
        t = _M()
        j = t.ready(scan_id=5, root=root, found_dir=fdir, path=root)
        assert t.m.current().walk == FD.WALK and t.m.current().edge == "end"
        ref = FD.Job(None, fdir, id="ref", root=root, path=root)       # 예전 방식(walk 0)으로 센 값
        ref._count()
        assert ref.walk == 0 and ref.edge is None
        for k in ("count", "bytes", "skip_type", "already", "span"):
            assert j.get(k, getattr(t.m.current(), k)) == getattr(ref, k), (k, getattr(t.m.current(), k), getattr(ref, k))
        assert j["count"] == 8 * 41 - 41 - 30 - 39 - 3 and j["skip_type"] == 1 and j["already"] == 41 + 30 + 39 + 3
        assert "edge" not in j and "walk" not in j                    # 화면으로는 보내지 않는다
        assert t.m.cancel(j["id"])["ok"]
        # B6 '먼저 N개만' — 경계가 자리(조각·줄)로 남고, 수(span)가 아무리 커져도 그 자리 뒤는 지우지 않는다
        before = len(_files(root))
        t = _M()
        j = t.ready(scan_id=5, root=root, found_dir=fdir, path=root, limit=25)
        job = t.m.current()
        # 앞에서부터 다시 손댈 줄 25개: 둘째 조각 11 + 셋째 조각 2(지우지 못함) + 넷째 조각의 줄 3~14(12개)
        assert job.edge == [parts[3], 14] and job.count == 25, job.edge
        job.span = 10 ** 9                                             # 수로 적은 경계가 망가졌다고 치자
        t.start(j)
        done = t.wait(("done", "paused", "error"))
        assert done["state"] == "done" and done["deleted"] == 25 and len(_files(root)) == before - 25, done
        # 거꾸로 — 자리는 끝까지인데 수로 적은 경계가 작으면 그 수에서 멈춘다(둘 중 먼저 닿는 쪽)
        t = _M()
        j = t.ready(scan_id=5, root=root, found_dir=fdir, path=root)
        job = t.m.current()
        left = job.count
        job.span = job.already + 1 + 10                                # 범위의 앞 (끝난 것 + 링크 … ) 조금만
        t.start(j)
        done = t.wait(("done", "paused", "error"))
        assert done["state"] == "done" and 0 < done["deleted"] < left and len(_files(root)) == before - 25 - done["deleted"], done
        # B7 경계의 조각이 목록에 없으면(작업 파일이 망가짐) 지우지 않는다
        t = _M()
        j = t.ready(scan_id=5, root=root, found_dir=fdir, path=root, limit=5)
        t.m.current().edge = ["u999.jsonl.gz", 3]
        n0 = len(_files(root))
        t.start(j)
        done = t.wait(("done", "paused", "error"))
        assert done["state"] == "error" and "경계" in done["err"] and len(_files(root)) == n0, done
        t = _M()
        j = t.ready(scan_id=5, root=root, found_dir=fdir, path=root, limit=5)
        t.m.current().edge = None
        t.start(j)
        done = t.wait(("done", "paused", "error"))
        assert done["state"] == "error" and "경계" in done["err"] and len(_files(root)) == n0, done
        # B8 예전 형식(2.10.0 까지)의 멈춘 작업 — 경계의 자리가 없다. 예전 방식으로 읽어 이어 하고, 끝까지 간다
        t = _M()
        j = t.ready(scan_id=5, root=root, found_dir=fdir, path=root)
        with _SlowUnlink(0.004):
            t.start(j)
            time.sleep(0.15)
            assert t.m.pause(j["id"])["ok"]
            jp = t.wait(("paused", "done"))
        assert jp["state"] == "paused" and 0 < jp["done"] < jp["count"], jp
        raw = json.load(open(os.path.join(fdir, FF.DEL_JOB)))
        for k in ("plan", "hold", "held_at", "rounds", "edge", "walk"):
            raw.pop(k, None)
        json.dump(raw, open(os.path.join(fdir, FF.DEL_JOB), "w"))
        t2 = _M()                                                      # 서버가 다시 시작됐다
        res = t2.m.resume(j["id"], found_dir=fdir, scan_id=5, root=root)
        assert res["ok"], res
        assert t2.m.current().walk == 0 and t2.m.current().edge is None
        done = t2.wait(("done", "paused", "error"))
        assert done["state"] == "done", done
        # 남은 것은 정확히: 손으로 '끝남'이라 적어 둔 줄의 파일 + 남길 파일 + 링크(다른 것은 다 지워졌고, 이것들은 하나도 안 지워졌다)
        keep = {"%s/g%02d/keep.dat" % (root, a) for a in range(8)} | {root + "/g07/link.tmp"}
        assert _files(root) == protected | keep, (len(_files(root)), len(protected | keep))
        assert os.path.islink(root + "/g07/link.tmp")
        print("[B1~B8] OK  끝난 것 넘기기 — 읽은 결과·센 수가 예전과 같음 · 끝난 조각은 열지 않음 · 경계를 자리로도 지킴 · 예전 작업 이어 하기")
    finally:
        shutil.rmtree(d, ignore_errors=True)


# ---------------------------------------------------------------- C
def check_c_rounds() -> None:
    d = tempfile.mkdtemp(prefix="iu2110c_")
    try:
        root, fdir = d + "/tree", d + "/found"
        _flat(root, n_dirs=12, per=50)                                 # 지울 파일 600개
        _scan(root, fdir, ["*.tmp"])
        # C1 회차의 파일 수 상한(시간대 없음) — 정확히 그 수만 하고 멈춘다. 이어 하면 다음 회차
        t = _M()
        j = t.ready(scan_id=7, root=root, found_dir=fdir, path=root, workers=3)
        assert j["count"] == 600
        job = t.start(j, {"per": 250})
        assert job["plan"]["per"] == 250 and job["round"] == 1
        p = t.wait(("paused", "done", "error"))
        assert p["state"] == "paused" and p["hold"] == "round" and p["done"] == 250 and p["deleted"] == 250, p
        assert _tmps(root) == 350 and p["rounds"][-1] == dict(p["rounds"][-1], no=1, done=250, deleted=250, why="round")
        assert t.m.due() is None                                       # 시간대가 없으면 스스로 이어 하지 않는다
        assert t.m.resume(j["id"])["ok"]
        p = t.wait(("paused", "done", "error"))
        assert p["state"] == "paused" and p["done"] == 500 and _tmps(root) == 100 and p["round"] == 2, p
        assert t.m.resume(j["id"])["ok"]
        p = t.wait(("paused", "done", "error"))
        assert p["state"] == "done" and p["done"] == 600 and p["deleted"] == 600 and _tmps(root) == 0, p
        assert [r["done"] for r in p["rounds"]] == [250, 250, 100] and [r["why"] for r in p["rounds"]] == \
            ["round", "round", "done"] and p["hold"] is None, p["rounds"]
        assert _keeps(root) == 12
        assert t.ended == [("paused", "round", 250), ("paused", "round", 500), ("done", None, 600)], t.ended
        # 상한이 남은 수와 꼭 같으면 '끝남'이다(더 지울 것이 없는데 멈춤으로 서지 않는다)
        _flat(root, n_dirs=12, per=50)
        shutil.rmtree(fdir)
        _scan(root, fdir, ["*.tmp"])
        t = _M()
        j = t.ready(scan_id=7, root=root, found_dir=fdir, path=root, limit=120)
        t.start(j, {"per": 120})
        p = t.wait(("paused", "done", "error"))
        assert p["state"] == "done" and p["done"] == 120 and _tmps(root) == 480, p

        # C2 허용 시간대 — 시간대 밖의 승인은 '기다림'(아무것도 지우지 않는다). 때가 되면 스스로 시작한다
        with _Clock(_at(20)) as ck:
            t = _M()
            j = t.ready(scan_id=7, root=root, found_dir=fdir, path=root, workers=3)
            assert j["count"] == 480
            job = t.start(j, {"win": "22:00-06:00", "per": 200})
            assert job["state"] == "waiting" and job["hold"] == "window" and job["next_at"] == _at(22), job
            assert job["round"] == 0 and job["in_window"] is False and job["started_at"]
            time.sleep(0.2)
            assert _tmps(root) == 480 and t.m.due() is None
            assert t.m.wake(j["id"])["ok"] is False                    # 때가 아니면 깨워도 돌지 않는다
            assert t.m.busy() is not None and t.m.working() is None    # 다른 작업은 막고, 업그레이드는 막지 않는다
            assert not t.m.prepare(scan_id=8, root=root, found_dir=fdir, path=root)["ok"]
            ck.t = _at(22, 1)
            assert t.m.due() is t.m.current()
            assert t.m.wake(j["id"])["ok"]
            p = t.wait(("waiting", "paused", "done", "error"))
            # C3 회차 한도를 채우면 기다린다 — 같은 시간대 안에서는 다시 시작하지 않고 다음 날 시간대에
            assert p["state"] == "waiting" and p["hold"] == "round" and p["done"] == 200 and _tmps(root) == 280, p
            assert p["next_at"] == _at(22, day=11) and t.m.due() is None
            ck.t = _at(5, day=11)
            assert t.m.due() is None
            ck.t = _at(22, 0, day=11)
            assert t.m.due() is not None and t.m.wake(j["id"])["ok"]
            p = t.wait(("waiting", "paused", "done", "error"))
            assert p["state"] == "waiting" and p["done"] == 400 and _tmps(root) == 80 and p["round"] == 2, p
            # 사람이 지금 이어 하게 할 수도 있다 — 시간대 안일 때만
            ck.t = _at(23, 0, day=11)
            assert t.m.due() is None
            assert t.m.resume(j["id"])["ok"]
            p = t.wait(("waiting", "paused", "done", "error"))
            assert p["state"] == "done" and p["deleted"] == 480 and _tmps(root) == 0 and p["round"] == 3, p
            assert [a for a, _ok, det, _ip in t.audit if a == "find_delete_resume" and "스스로" in det] and \
                sum(1 for a, *_ in t.audit if a == "find_delete_resume") == 3
        assert _keeps(root) == 12

        # C4 도는 중에 허용 시간대가 끝난다 — 0.5초쯤 안에 서고, 그 뒤로는 하나도 지우지 않는다. 다음 시간대에 이어 끝낸다
        _flat(root, n_dirs=12, per=50)
        shutil.rmtree(fdir)
        _scan(root, fdir, ["*.tmp"])
        with _Clock(_at(5, 50)) as ck:
            t = _M()
            j = t.ready(scan_id=7, root=root, found_dir=fdir, path=root, workers=2)
            with _SlowUnlink(0.004):
                job = t.start(j, {"win": "22:00-06:00"})
                assert job["state"] == "running" and job["win_end"] == _at(6) and job["in_window"] is True, job
                time.sleep(0.3)
                ck.t = _at(6, 0)                                       # 06:00 — 시간대의 끝(끝 시각은 밖이다)
                p = t.wait(("waiting", "paused", "done", "error"), t=10)
            assert p["state"] == "waiting" and p["hold"] == "window" and 0 < p["done"] < 600, p
            assert p["next_at"] == _at(22) and p["rounds"][-1]["why"] == "window"
            left = _tmps(root)
            assert left == 600 - p["done"] and p["deleted"] == p["done"]
            time.sleep(0.4)
            assert _tmps(root) == left                                 # 선 뒤로는 하나도 더 지우지 않는다
            # 사람이 시간대 밖에서 이어 하기를 눌러도 지우지 않는다 — 기다림 그대로
            res = t.m.resume(j["id"])
            assert res["ok"] and res["job"]["state"] == "waiting" and _tmps(root) == left, res
            # C5 기다리는 작업을 멈추면 스스로 이어 하지 않는다 · 이어 하기를 누르면 (시간대 밖이니) 다시 기다린다
            assert t.m.pause(j["id"])["ok"]
            p = t.m.current().public()
            assert p["state"] == "paused" and p["hold"] == "user" and p["next_at"] is None, p
            ck.t = _at(22, 30)
            assert t.m.due() is None and _tmps(root) == left
            ck.t = _at(12)
            res = t.m.resume(j["id"])
            assert res["ok"] and res["job"]["state"] == "waiting" and res["job"]["hold"] == "window", res
            ck.t = _at(22, 30)
            assert t.m.due() is not None and t.m.wake(j["id"])["ok"]
            p = t.wait(("waiting", "paused", "done", "error"))
            assert p["state"] == "done" and p["deleted"] == 600 and _tmps(root) == 0, p
        assert t.ended[0][:2] == ("waiting", "window") and t.ended[-1][:2] == ("done", None), t.ended

        # C6 회차의 시간 상한 — 시간대가 있으면 기다림, 없으면 멈춤
        _flat(root, n_dirs=12, per=50)
        shutil.rmtree(fdir)
        _scan(root, fdir, ["*.tmp"])
        for win, want in (("21:00-05:00", "waiting"), (None, "paused")):
            with _Clock(_at(23)) as ck:
                t = _M()
                j = t.ready(scan_id=7, root=root, found_dir=fdir, path=root, workers=2, limit=200)
                n0 = _tmps(root)
                with _SlowUnlink(0.02):                                # 200개 ÷ (일꾼 2 ÷ 0.02초) = 2초쯤 걸린다
                    t.start(j, {"win": win, "secs": 3600})
                    time.sleep(0.25)
                    assert t.m.current().state == "running"
                    ck.t = _at(23) + 3599
                    time.sleep(0.7)
                    assert t.m.current().state == "running"            # 아직 한 시간이 안 됐다
                    ck.t = _at(23) + 3600
                    p = t.wait(("waiting", "paused", "done", "error"), t=10)
                assert p["state"] == want and p["hold"] == "round" and 0 < p["done"] < 200, (win, p)
                assert _tmps(root) == n0 - p["done"]
                assert t.m.cancel(j["id"])["ok"] and t.m.current().state == "cancelled"
                assert t.m.busy() is None

        # C7 속도 상한 — 초당 수를 넘기지 않는다(일꾼이 여럿이어도). 적은 수는 하나씩, 많은 수는 묶음으로 차례를 잡는다
        _flat(root, n_dirs=12, per=50)
        shutil.rmtree(fdir)
        _scan(root, fdir, ["*.tmp"])
        for rate, n, lo in ((40, 60, 1.2), (200, 400, 1.6)):
            t = _M()
            j = t.ready(scan_id=7, root=root, found_dir=fdir, path=root, workers=4, limit=n)
            t0 = time.time()
            t.start(j, {"rate": rate})
            p = t.wait(("paused", "done", "error"), t=30)
            took = time.time() - t0
            assert p["state"] == "done" and p["deleted"] == n, p
            assert lo <= took <= lo * 3 + 2, (rate, n, took)          # 60개/40 = 1.5초, 400개/200 = 2초(첫 묶음은 바로)
        # 속도 상한으로 기다리는 사이에도 멈춤을 곧바로 듣는다(남은 줄은 손대지 않는다)
        t = _M()
        j = t.ready(scan_id=7, root=root, found_dir=fdir, path=root, workers=2, limit=100)
        n0 = _tmps(root)
        t.start(j, {"rate": 2})
        time.sleep(1.2)
        t0 = time.time()
        assert t.m.pause(j["id"])["ok"]
        p = t.wait(("paused", "done"), t=10)
        assert p["state"] == "paused" and time.time() - t0 < 2.0 and 1 <= p["done"] <= 8, (p, time.time() - t0)
        assert _tmps(root) == n0 - p["done"]
        # C8 도는 중에 계획을 바꾼다 — 속도를 풀면 곧 끝난다
        assert t.m.resume(j["id"])["ok"]
        time.sleep(0.3)
        res = t.m.set_plan(j["id"], _plan(rate=5000))
        assert res["ok"] and res["job"]["plan"]["rate"] == 5000, res
        p = t.wait(("paused", "done", "error"), t=15)
        assert p["state"] == "done" and p["deleted"] == 100, p
        assert [a for a, *_ in t.audit if a == "find_delete_plan"]
        # 끝난 작업·모르는 작업의 계획은 바꿀 수 없다
        assert t.m.set_plan(j["id"], _plan(rate=5))["ok"] is False and t.m.set_plan("nope", _plan())["ok"] is False
        # 도는 중에 '지금은 밖'인 시간대를 넣으면 곧 선다 · 기다리는 중에 시간대를 빼면 곧 이어 할 수 있다
        _flat(root, n_dirs=12, per=50)
        shutil.rmtree(fdir)
        _scan(root, fdir, ["*.tmp"])
        with _Clock(_at(12)) as ck:
            t = _M()
            j = t.ready(scan_id=7, root=root, found_dir=fdir, path=root, workers=2)
            n0 = _tmps(root)
            with _SlowUnlink(0.004):
                t.start(j)
                time.sleep(0.2)
                assert t.m.set_plan(j["id"], _plan(win="22:00-06:00"))["ok"]
                p = t.wait(("waiting", "paused", "done", "error"), t=10)
            assert p["state"] == "waiting" and p["hold"] == "window" and 0 < p["done"] < n0, p
            left = _tmps(root)
            assert left == n0 - p["done"] and t.m.due() is None
            assert t.m.set_plan(j["id"], _plan(per=30))["ok"]            # 시간대를 뺐다
            assert t.m.due() is not None and t.m.wake(j["id"])["ok"]
            p = t.wait(("waiting", "paused", "done", "error"), t=10)
            assert p["state"] == "paused" and p["hold"] == "round" and _tmps(root) == left - 30, p
            # 회차 한도로 기다리던 작업에서 시간대를 빼면 '멈춤'이 된다(기다릴 때가 없다 — 사람이 다음 회차를 시작한다)
            assert t.m.set_plan(j["id"], _plan(win="22:00-06:00", per=30))["ok"]
            ck.t = _at(23)
            assert t.m.resume(j["id"])["ok"]
            p = t.wait(("waiting", "paused", "done", "error"), t=10)
            assert p["state"] == "waiting" and p["hold"] == "round" and _tmps(root) == left - 60, p
            res = t.m.set_plan(j["id"], _plan(per=30))
            assert res["job"]["state"] == "paused" and res["job"]["hold"] == "round" and t.m.due() is None, res
            assert t.m.cancel(j["id"])["ok"]

        # C9 스스로 멈춘 작업(처음 200개를 하나도 못 지움)은 스스로 이어 하지 않는다 — 사람이 봐야 한다
        _flat(root, n_dirs=12, per=50)
        shutil.rmtree(fdir)
        _scan(root, fdir, ["*.tmp"])
        for a in range(12):
            for k in range(50):
                os.utime("%s/g%02d/n%03d.tmp" % (root, a, k), (1, 1))  # 모두 달라졌다 — 하나도 지워지지 않는다
        with _Clock(_at(23)) as ck:
            t = _M()
            j = t.ready(scan_id=7, root=root, found_dir=fdir, path=root, workers=1)
            t.start(j, {"win": "22:00-06:00"})
            p = t.wait(("waiting", "paused", "done", "error"))
            assert p["state"] == "paused" and p["hold"] == "trip" and p["tripped"] and "하나도 지우지 못해" in p["note"], p
            assert _tmps(root) == 600 and t.m.due() is None
            ck.t = _at(22, 30, day=11)
            assert t.m.due() is None                                   # 다음 시간대가 와도 그대로
            assert t.ended[-1][:2] == ("paused", "trip")
            # 사람이 '그래도 계속'을 고른 것은 그 회차까지다. 그 회차도 하나도 못 지웠으면 그 수를 이어서 센다 —
            # 스스로 시작한 다음 회차는 (회차 한도가 200개보다 작아도) 잇달아 200개를 못 지운 데서 다시 스스로 멈춘다
            assert t.m.set_plan(j["id"], _plan(win="22:00-06:00", per=150))["ok"]
            assert t.m.resume(j["id"])["ok"]
            p = t.wait(("waiting", "paused", "done", "error"))
            assert p["state"] == "waiting" and p["hold"] == "round" and p["tripped"] and p["done"] == 350, p
            assert p["changed"] == 350 and t.m.current().barren == 150
            ck.t = _at(22, 30, day=12)
            assert t.m.wake(j["id"])["ok"]
            p = t.wait(("waiting", "paused", "done", "error"))
            assert p["state"] == "paused" and p["hold"] == "trip" and 400 <= p["done"] < 500 and _tmps(root) == 600, p
            assert "잇달아" in p["note"] and "하나도 지우지 못해" in p["note"] and t.m.due() is None
            assert t.m.cancel(j["id"])["ok"]
        # 지운 것이 있는 회차 뒤에는 0 부터 다시 센다(못 지운 줄이 드문드문 있는 것은 멈출 일이 아니다)
        for a in range(6, 12):
            for k in range(50):
                _mk("%s/g%02d/n%03d.tmp" % (root, a, k), 2)                # 뒤쪽 300개는 지울 수 있게(목록과 같게) 되돌린다
        shutil.rmtree(fdir)
        _scan(root, fdir, ["*.tmp"])
        for a in range(0, 3):
            for k in range(50):
                os.utime("%s/g%02d/n%03d.tmp" % (root, a, k), (7, 7))     # 앞쪽 150개만 (목록을 만든 뒤에) 달라졌다
        with _Clock(_at(23)) as ck:
            t = _M()
            j = t.ready(scan_id=7, root=root, found_dir=fdir, path=root, workers=1)
            t.start(j, {"win": "22:00-06:00", "per": 150})
            p = t.wait(("waiting", "paused", "done", "error"))
            assert p["state"] == "waiting" and p["changed"] == 150 and t.m.current().barren == 150, p
            ck.t = _at(22, 30, day=11)
            assert t.m.wake(j["id"])["ok"]
            p = t.wait(("waiting", "paused", "done", "error"))
            assert p["state"] == "waiting" and p["deleted"] == 150 and t.m.current().barren == 0 and not p["tripped"], p
            assert t.m.cancel(j["id"])["ok"]
        print("[C1~C9] OK  회차 — 파일 수·시간 상한 · 시간대 밖 승인은 기다림 · 시간대 끝에 서고 다음 시간대에 이어 함 · 속도 상한 · "
              "계획 바꾸기 · 스스로 멈춘 작업은 사람이")
    finally:
        shutil.rmtree(d, ignore_errors=True)


# ---------------------------------------------------------------- D
def check_d_restart() -> None:
    d = tempfile.mkdtemp(prefix="iu2110d_")
    try:
        root, fdir = d + "/tree", d + "/found"
        _flat(root, n_dirs=12, per=50)
        _scan(root, fdir, ["*.tmp"])
        jobfile = os.path.join(fdir, FF.DEL_JOB)
        with _Clock(_at(12)) as ck:
            # D1 기다리던 작업 — 승인 때 켜지 않았으면 다시 올리지 않는다. 멈춤으로 보이고 사람이 이어 한다
            t = _M()
            j = t.ready(scan_id=9, root=root, found_dir=fdir, path=root, workers=2)
            job = t.start(j, {"win": "22:00-06:00", "per": 150})
            assert job["state"] == "waiting" and json.load(open(jobfile))["state"] == "waiting"
            t.m.shutdown()                                             # 기다리는 작업은 내릴 때 할 일이 없다
            assert json.load(open(jobfile))["state"] == "waiting"
            t2 = _M()                                                  # 서버가 다시 시작됐다
            assert FD.adoptable(fdir, 9) is None
            assert t2.m.adopt(scan_id=9, root=root, found_dir=fdir)["ok"] is False and t2.m.current() is None
            st = t2.m.status(fdir)["job"]
            assert st["state"] == "paused" and st["hold"] == "restart" and "다시 시작" in st["note"], st
            assert st["plan"] == _plan(win="22:00-06:00", per=150) and "edge" not in st and "walk" not in st
            ck.t = _at(22, 30)
            assert t2.m.due() is None and _tmps(root) == 600
            # 사람이 이어 한다 — 계획을 바꿔서(‘다시 시작해도 이어 하기’를 켠다)
            res = t2.m.resume(j["id"], found_dir=fdir, scan_id=9, root=root,
                              plan=_plan(win="22:00-06:00", per=150, auto=True))
            assert res["ok"] and res["job"]["state"] == "running", res
            p = t2.wait(("waiting", "paused", "done", "error"))
            assert p["state"] == "waiting" and p["hold"] == "round" and p["done"] == 150 and _tmps(root) == 450, p
            # D2 켠 작업 — 기다리던 것은 다시 올린다(기다림 그대로). 지우기는 때가 돼야 시작한다
            assert FD.adoptable(fdir, 9) is not None and FD.adoptable(fdir, 10) is None
            t3 = _M()
            assert t3.m.adopt(scan_id=10, root=root, found_dir=fdir)["ok"] is False      # 다른 스캔의 것이 아니다
            res = t3.m.adopt(scan_id=9, root=root, found_dir=fdir)
            assert res["ok"] and res["job"]["state"] == "waiting" and res["job"]["hold"] == "round", res
            assert res["job"]["done"] == 150 and res["job"]["next_at"] == _at(22, day=11)
            assert [a for a, *_ in t3.audit if a == "find_delete_adopt"]
            time.sleep(0.2)
            assert _tmps(root) == 450 and t3.m.due() is None           # 같은 밤에는 다시 시작하지 않는다
            ck.t = _at(22, 10, day=11)
            assert t3.m.due() is not None and t3.m.wake(j["id"])["ok"]
            # D3 지우는 중에 서버를 내린다 — 깨끗이 멈추고(shutdown), 켠 작업은 다시 올려 이어 한다
            time.sleep(0.05)
            with _SlowUnlink(0.004):
                t3.m.shutdown()
            p = t3.m.current().public()
            raw = json.load(open(jobfile))
            if p["state"] == "paused":                                 # 한도를 채우기 전에 내렸다
                assert raw["state"] == "paused" and raw["hold"] == "shutdown", raw
            else:                                                      # 그새 회차 한도를 채웠다(빠른 디스크)
                assert raw["state"] == "waiting" and raw["hold"] == "round", raw
            left = _tmps(root)
            assert left == 600 - raw["done"] and FD.adoptable(fdir, 9) is not None
            t4 = _M()
            res = t4.m.adopt(scan_id=9, root=root, found_dir=fdir)
            assert res["ok"] and res["job"]["state"] == "waiting", res
            ck.t = _at(22, 10, day=12)
            assert t4.m.due() is not None and t4.m.wake(j["id"])["ok"]
            p = t4.wait(("waiting", "paused", "done", "error"))
            assert p["state"] == "waiting" and _tmps(root) == left - 150, p
            # D4 지우는 중에 죽은 작업(파일에 '지우는 중')은 켰어도 올리지 않는다 — 수가 마지막 저장 시점의 값이다
            raw = json.load(open(jobfile))
            raw["state"] = "running"
            json.dump(raw, open(jobfile, "w"))
            assert FD.adoptable(fdir, 9) is None and _M().m.adopt(scan_id=9, root=root, found_dir=fdir)["ok"] is False
            assert FD.load_job(fdir)["state"] == "interrupted"
            # D5 망가진 작업 파일은 올리지 않는다(계획 · 경계의 자리 · 범위)
            for key, val in (("plan", {"win": "25:00-99:00", "auto": True}), ("edge", ["../x.jsonl.gz", 1]),
                             ("edge", None), ("span", -1), ("path", "/etc"), ("path", root + "/../x"),
                             ("count", "many")):
                bad = dict(raw, state="waiting")
                bad[key] = val
                json.dump(bad, open(jobfile, "w"))
                tx = _M()
                res = tx.m.adopt(scan_id=9, root=root, found_dir=fdir)
                assert res["ok"] is False and tx.m.current() is None, (key, val, res)
            # 내릴 때 멈춘 것이 아닌 멈춤(사람이 멈춤 · 스스로 멈춤)은 켰어도 올리지 않는다
            for hold in ("user", "trip", "error", "off", "round"):
                json.dump(dict(raw, state="paused", hold=hold), open(jobfile, "w"))
                assert FD.adoptable(fdir, 9) is None, hold
            json.dump(dict(raw, state="paused", hold="shutdown"), open(jobfile, "w"))
            assert FD.adoptable(fdir, 9) is not None
            # 스캔 경로는 작업 파일의 값이 아니라 스캔 기록의 값을 쓴다
            json.dump(dict(raw, state="waiting", root="/etc"), open(jobfile, "w"))
            tx = _M()
            res = tx.m.adopt(scan_id=9, root=root, found_dir=fdir)
            assert res["ok"] and tx.m.current().root == root, res
            assert tx.m.cancel(j["id"])["ok"]
        assert _keeps(root) == 12
        print("[D1~D5] OK  다시 시작 — 승인 때 켠 작업만 다시 올림(기다리던 것·내릴 때 멈춘 것) · 죽은 작업·망가진 파일은 올리지 않음")
    finally:
        shutil.rmtree(d, ignore_errors=True)


# ---------------------------------------------------------------- E
def _serve(data):
    httpd = SV.serve(data, host="127.0.0.1", port=0, enable_scan=True)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, "http://127.0.0.1:%d" % httpd.server_address[1], httpd.RequestHandlerClass.controller


def _down(httpd, ctl):
    ctl._rate_stop.set()                    # 주기 확인 스레드를 끝낸다(같은 프로세스에 두 서버가 겹치지 않게)
    try:
        ctl.stop_all()
    except Exception:  # noqa: BLE001
        pass
    httpd.shutdown()
    httpd.server_close()


def check_e_server() -> None:
    d = tempfile.mkdtemp(prefix="iu2110e_")
    root, data = d + "/tree", os.path.join(d, "data")
    _flat(root, n_dirs=12, per=50)
    tick0, send0, mail0 = SV.FINDDEL_TICK_SECS, NT.send, NT.send_email
    SV.FINDDEL_TICK_SECS = 3600.0           # 주기 확인은 테스트가 직접 부른다(그 사이에 저절로 돌지 않게)
    httpd, base, ctl = _serve(data)
    notes = []
    ctl._finddel_notify = lambda job, state, hold, kind: notes.append((state, hold, kind, job.get("deleted")))
    hdr = {"Content-Type": "application/json", "X-Requested-With": "isilon-usage"}
    box = {"base": base}

    def post(path, body, tok=None):
        h = dict(hdr)
        if tok:
            h["X-Op-Token"] = tok
        req = urllib.request.Request(box["base"] + path, data=json.dumps(body).encode(), headers=h)
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.status, json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode() or "{}")

    def get(path):
        with urllib.request.urlopen(box["base"] + path, timeout=30) as r:
            return json.loads(r.read().decode())

    def status(sid):
        return get("/api/find/delete/status?scan=%d" % sid)

    def wait_job(sid, states, t=30):
        end = time.time() + t
        j = None
        while time.time() < end:
            j = status(sid)["job"]
            if j and j["state"] in states:
                return j
            time.sleep(0.03)
        raise AssertionError("작업 시간 초과: %s" % (j and j["state"]))

    def settle(sid, t=30):
        """한 회차가 끝나 설 때까지(지우는 중·멈추는 중이 아니게)."""
        return wait_job(sid, ("waiting", "paused", "done", "error", "cancelled"), t)

    try:
        st, j = post("/api/scan/start", {"path": root, "engine": "pscan", "find": {"patterns": ["*.tmp"]}})
        assert st == 200 and j["ok"], j
        sid = j["scan_id"]
        end = time.time() + 120
        while True:
            sc = get("/api/scans")
            row = [x for x in sc["scans"] if x["id"] == sid][0]
            if row["status"] in ("done", "paused", "error") and sid not in sc["running"]:
                break
            assert time.time() < end, "스캔 시간 초과"
            time.sleep(0.2)
        assert row["status"] == "done", row
        ctl.setup_op_password("test1234")
        tok = ctl.unlock("test1234")["token"]
        st, j = post("/api/settings", {"find_delete": True}, tok)
        assert st == 200 and j["settings"]["find_delete"] is True, (st, j)
        body = {"scan_id": sid, "path": root}
        # E1 상태 — 서버 시각·시간대 차이·계획 값의 한계(화면이 이 값으로 양식을 검사한다)
        s = status(sid)
        assert abs(s["now"] - time.time()) < 5 and s["tz_off"] == int(time.localtime().tm_gmtoff or 0), s
        assert s["plan_max"] == {"per": FD.PLAN_PER_MAX, "secs": [FD.PLAN_SECS_MIN, FD.PLAN_SECS_MAX],
                                 "rate": FD.PLAN_RATE_MAX}, s
        # E2 로그인·검사 — 계획 바꾸기도 로그인이 필요하다 · 잘못된 계획은 아무것도 시작하지 않는다
        st, j = post("/api/find/delete/plan", dict(body, job="x", plan={"per": 5}))
        assert st == 401 and j["reason"] == "locked", (st, j)
        st, j = post("/api/find/delete/prepare", dict(body, workers=2), tok)
        assert st == 200 and j["ok"], (st, j)
        job = wait_job(sid, ("ready",))
        assert job["count"] == 600
        for bad in ({"per": 0}, "x", {"win": "22:00"}, {"win": "22:00-22:00"}, {"rate": FD.PLAN_RATE_MAX + 1},
                    {"secs": 5}, {"auto": "yes"}):
            st, j = post("/api/find/delete/start", dict(body, job=job["id"], count=600, plan=bad), tok)
            assert st == 400 and j["reason"], (bad, st, j)
        st, j = post("/api/find/delete/plan", dict(body, job=job["id"]), tok)
        assert st == 400 and "plan" in j["reason"], (st, j)
        st, j = post("/api/find/delete/plan", dict(body, job=job["id"], plan={"per": 5}), tok)
        assert st == 400 and "바꿀 수 있는 작업이 아닙니다" in j["reason"], (st, j)      # 확인을 기다리는 작업
        assert status(sid)["job"]["state"] == "ready" and _tmps(root) == 600
        with _Clock(_at(12)) as ck:
            # E3 시간대 밖의 승인 — 기다림(아무것도 지우지 않는다). 기다리는 동안은 자동 업그레이드를 미루지 않는다
            st, j = post("/api/find/delete/start",
                         dict(body, job=job["id"], count=600, plan={"win": "22:00-06:00", "per": 150}), tok)
            assert st == 200 and j["ok"] and j["job"]["state"] == "waiting", (st, j)
            w = status(sid)["job"]
            assert w["hold"] == "window" and w["next_at"] == _at(22) and w["in_window"] is False, w
            assert w["plan"] == _plan(win="22:00-06:00", per=150) and w["round"] == 0 and _tmps(root) == 600, w
            assert ctl._upgrade_busy() == (False, None)
            ctl._finddel_tick()                                          # 아직 때가 아니다
            assert status(sid)["job"]["state"] == "waiting" and _tmps(root) == 600
            # E4 때가 됐어도 사람이 이어 할 때와 같은 조건을 본다 — 설정이 꺼져 있으면 기다린 채로 사유를 보인다
            ck.t = _at(22, 5)
            ctl.settings["find_delete"] = False
            ctl._finddel_tick()
            w = status(sid)["job"]
            assert w["state"] == "waiting" and "꺼져" in (w["wait_why"] or "") and _tmps(root) == 600, w
            ctl.settings["find_delete"] = True
            ctl._finddel_tick()                                          # 이제 된다 — 첫 회차
            w = settle(sid)
            assert w["state"] == "waiting" and w["hold"] == "round" and w["done"] == 150 and w["round"] == 1, w
            assert w["wait_why"] is None and w["next_at"] == _at(22, day=11) and _tmps(root) == 450, w
            assert len(w["rounds"]) == 1 and w["rounds"][0]["deleted"] == 150 and w["rounds"][0]["why"] == "round", w
            ctl._finddel_tick()                                          # 같은 밤에는 다시 시작하지 않는다
            time.sleep(0.1)
            assert status(sid)["job"]["state"] == "waiting" and _tmps(root) == 450
            # 포탈로 가는 요약 — 기다림·까닭·이어 할 시각·회차(경로 이름은 스캔 경로만)
            ov = {"roots": []}
            SV.find_delete_overall(ov, ctl.finddel)
            fd = ov["find_delete"]
            assert fd["state"] == "waiting" and fd["hold"] == "round" and fd["round"] == 1, fd
            assert fd["next_at"] == _at(22, day=11) and fd["root_path"] == root and set(fd) == set(SV.FIND_DELETE_KEYS) | {"root_path"}
            pv = PT._sanitize_find_delete(dict(fd, junk="<x>"))
            assert pv["state"] == "waiting" and pv["hold"] == "round" and pv["round"] == 1 and "junk" not in pv, pv
            assert pv["next_at"] == _at(22, day=11)
            assert PT._sanitize_find_delete(dict(fd, hold="<script>"))["hold"] is None
            assert PT._sanitize_find_delete(dict(fd, state="weird")) is None
            # E5 사람이 지금 이어 하기(허용 시간대 안) · 도는 작업의 계획 바꾸기
            st, j = post("/api/find/delete/resume", dict(body, job=job["id"]), tok)
            assert st == 200 and j["ok"], (st, j)
            w = settle(sid)
            assert w["state"] == "waiting" and w["done"] == 300 and w["round"] == 2 and _tmps(root) == 300, w
            st, j = post("/api/find/delete/plan",
                         dict(body, job=job["id"], plan={"win": "22:00-06:00", "per": 100, "auto": True}), tok)
            assert st == 200 and j["job"]["plan"] == _plan(win="22:00-06:00", per=100, auto=True), (st, j)
            st, j = post("/api/find/delete/plan", dict(body, job=job["id"], plan={"per": -1}), tok)
            assert st == 400, (st, j)
            assert status(sid)["job"]["plan"]["per"] == 100
            # E6 설정에서 끄면 기다리는 작업도 멈춤이 된다 — 다시 켜도 스스로 이어 하지 않는다
            st, j = post("/api/settings", {"find_delete": False}, tok)
            assert st == 200, (st, j)
            w = status(sid)["job"]
            assert w["state"] == "paused" and w["hold"] == "off", w
            st, j = post("/api/settings", {"find_delete": True}, tok)
            assert st == 200, (st, j)
            ck.t = _at(22, 10, day=11)
            assert ctl.finddel.due() is None
            ctl._finddel_tick()
            time.sleep(0.1)
            assert status(sid)["job"]["state"] == "paused" and _tmps(root) == 300
            st, j = post("/api/find/delete/resume", dict(body, job=job["id"]), tok)      # 계획은 그대로
            assert st == 200 and j["ok"], (st, j)
            w = settle(sid)
            assert w["state"] == "waiting" and w["done"] == 400 and w["plan"]["per"] == 100 and _tmps(root) == 200, w
            # E7 지우는 중에는 자동 업그레이드를 미룬다(스캔과 같은 정책) — 서면 미루지 않는다
            os.makedirs(d + "/watch")
            ctl.settings["upgrade_watch_dir"] = d + "/watch"
            ck.t = _at(22, 10, day=12)
            with _SlowUnlink(0.01):
                ctl._finddel_tick()
                assert status(sid)["job"]["state"] == "running"
                busy, why = ctl._upgrade_busy()
                us = ctl.upgrade_status()
                assert busy is True and "지우는 중" in why, (busy, why)
                assert us["scan_busy"] is True and us["auto_blocked"] is True and "지우는 중" in us["auto_reason"], us
                w = settle(sid)
            assert w["state"] == "waiting" and w["done"] == 500 and _tmps(root) == 100, w
            # 상태가 '기다림'으로 바뀐 직후에는 끝 처리(마지막 기록 · 다시 세기 — 2.16.1 의 _ending)가 잠깐 남아 그동안도 미룬다.
            # 그 틈을 기다린다(바로 보면 바쁜 러너에서 가끔 실패했다 — 2.18.1 CI)
            _t_end = time.time() + 10
            while ctl._upgrade_busy() != (False, None) and time.time() < _t_end:
                time.sleep(0.05)
            assert ctl._upgrade_busy() == (False, None) and "지우는 중" not in ctl.upgrade_status()["auto_reason"]
            ctl.settings["upgrade_watch_dir"] = ""
            assert UPG.auto_status_reason(source_mode="github", auto=True, available=True, busy=True,
                                          busy_why="X") == (True, "X")
            assert "스캔 중" in UPG.auto_status_reason(source_mode="github", auto=True, available=True, busy=True)[1]
            # 여기까지 — 회차가 끝나 기다리는 것 · 설정에서 끈 것은 알리지 않는다
            time.sleep(0.2)
            assert notes == [], notes
            # E8 서버를 다시 켠다 — 승인 때(또는 계획에서) ‘다시 시작해도 이어 하기’를 켠 작업을 기다림으로 다시 올린다
            _down(httpd, ctl)
            httpd, box["base"], ctl = _serve(data)
            ctl._finddel_notify = lambda job, state, hold, kind: notes.append((state, hold, kind, job.get("deleted")))
            end = time.time() + 20
            while ctl.finddel.current() is None:
                assert time.time() < end, "다시 올리지 않음"
                time.sleep(0.05)
            w = status(sid)["job"]
            assert w["state"] == "waiting" and w["hold"] == "round" and w["done"] == 500 and w["id"] == job["id"], w
            assert w["plan"] == _plan(win="22:00-06:00", per=100, auto=True) and _tmps(root) == 100, w
            ctl._finddel_tick()                                          # 같은 밤(22:10) — 한도를 채운 회차 뒤라 아직이다
            time.sleep(0.1)
            assert status(sid)["job"]["state"] == "waiting" and _tmps(root) == 100
            # E9 마지막 회차 — 다 끝나면 한 번 알린다
            ck.t = _at(22, 10, day=13)
            ctl._finddel_tick()
            w = wait_job(sid, ("done",))
            assert w["done"] == 600 and w["deleted"] == 600 and w["round"] >= 5 and _tmps(root) == 0, w
            end = time.time() + 5
            while not notes and time.time() < end:
                time.sleep(0.02)
            assert notes == [("done", "done", "done", 600)] or notes == [("done", None, "done", 600)], notes
        assert _keeps(root) == 12 and status(sid)["totals"]["deleted"] == 600
        # E10 알림 — 사람이 알아야 할 끝만(다 끝남 · 오류 · 스스로 멈춤). 내용에 파일 이름은 없다
        del notes[:]
        pub = dict(w, cur="/x/secret.tmp")
        for state, hold, want in (("paused", "user", None), ("paused", "off", None), ("paused", "round", None),
                                  ("paused", "shutdown", None), ("waiting", "window", None), ("waiting", "round", None),
                                  ("cancelled", None, None), ("paused", "trip", "stopped"), ("paused", "error", "stopped"),
                                  ("error", None, "stopped"), ("done", None, "done")):
            del notes[:]
            ctl._finddel_ended(pub, state, hold)
            time.sleep(0.15 if want is None else 0.0)
            end = time.time() + 5
            while want is not None and not notes and time.time() < end:
                time.sleep(0.02)
            assert [n[2] for n in notes] == ([want] if want else []), (state, hold, notes)
        sent, mails = [], []
        NT.send = lambda url, payload: sent.append((url, payload))
        NT.send_email = lambda settings, subject, text: mails.append((subject, text))
        real = type(ctl)._finddel_notify
        ctl.settings.update(notify_webhook="http://127.0.0.1:9/hook", notify_email="ops@example.com",
                            smtp_host="127.0.0.1", notify_on_done=True, notify_on_error=False)
        real(ctl, pub, "paused", "trip", "stopped")
        assert len(sent) == 1 and sent[0][0] == "http://127.0.0.1:9/hook", sent
        pay = sent[0][1]
        assert pay["event"] == "find_delete_finished" and pay["status"] == "paused" and pay["hold"] == "trip", pay
        assert pay["deleted"] == 600 and pay["count"] == 600 and pay["root_path"] == root and pay["scan_id"] == sid, pay
        assert "secret" not in json.dumps(pay) and mails == []           # ‘장애 발생시’를 꺼 두면 메일은 보내지 않는다
        ctl.settings["notify_on_error"] = True
        real(ctl, pub, "paused", "trip", "stopped")
        assert len(mails) == 1 and "멈춤(확인 필요)" in mails[0][0] and "secret" not in mails[0][1], mails
        real(ctl, pub, "done", None, "done")
        assert len(mails) == 2 and "지우기 완료" in mails[1][0] and "600" in mails[1][0], mails
        ctl.settings["notify_on_done"] = False
        real(ctl, pub, "done", None, "done")
        assert len(mails) == 2 and len(sent) == 4                         # 웹훅은 주소가 있으면 보낸다(스캔과 같다)
        print("[E1~E10] OK  서버 — 계획 받기·검사·로그인 · 주기 확인이 같은 조건을 봄 · 끄면 멈춤 · 지우는 중 업그레이드 미룸 · "
              "다시 켠 서버가 다시 올림 · 끝·스스로 멈춤만 알림 · 포탈 요약")
    finally:
        SV.FINDDEL_TICK_SECS, NT.send, NT.send_email = tick0, send0, mail0
        _down(httpd, ctl)
        shutil.rmtree(d, ignore_errors=True)


# ---------------------------------------------------------------- F
def check_f_ui_docs() -> None:
    dash, portal, en = _read("dashboard.html"), _read("portal.html"), _read("i18n_en.js")
    # F1 화면 — 계획 양식의 칸 · 기다림 상자의 단추 · 계획을 서버로 보내는 곳 · 적는 동안 다시 그리지 않기
    for needle in ('waiting: "기다림"', 'id="foundPlanFrom"', 'id="foundPlanTo"', 'id="foundPlanPer"', 'id="foundPlanHours"',
                   'id="foundPlanRate"', 'id="foundPlanAuto"', 'data-fdel="plan-open"', 'data-fdel="plan-save"',
                   'data-fdel="plan-close"', "지금 이어서 지우기", "기다리는 중", "다음 시작:", 'call("plan", {job: j.id, plan: pr.plan})',
                   "{job: j.id, count: v, plan: pr.plan}", "{job: j.id, plan: pr.plan}", "ae.dataset.fplan != null",
                   'ae.id === "foundDelCount"', "const hold = typing && el.dataset.st === stKey;", "if (hold) return;",
                   "_fdelSrvTime(j.next_at)", "s.plan_max", "tz_off", "회차 기록",
                   '"paused", "waiting"].includes(j.state)'):
        assert needle in dash, needle
    assert dash.count('id="foundDelLive"') == 1 and dash.count("_FDEL_PLAN_HELP[") == 3
    # 하나씩 고른 줄을 지울 때는 계획 양식을 내지 않는다(확인 상자 · 멈춤 상자)
    assert dash.count('j.n_picks ? "" : _fdelPlanForm(') == 2
    # F2 영문 사전 — 2.11.0 의 고정 라벨이 화면의 글과 글자 그대로 맞는다(한쪽만 고치면 번역이 조용히 빠진다)
    blk = en[en.index("회차로 나눠 지우기(2.11.0)"):en.index("포탈 파일 찾기 종합(2.3.0)")]
    keys = re.findall(r'^\s*"((?:[^"\\]|\\.)+)":', blk, flags=re.M) + re.findall(r', "((?:[^"\\]|\\.)+)":', blk)
    assert len(set(keys)) >= 40, len(set(keys))
    both = dash + portal
    for k in set(keys):
        probe = k[2:] if k.startswith("— ") else k
        assert probe in both, "영문 사전의 글이 화면에 없음: %s" % k
    for k in ("나눠 지우기", "허용 시간대", "계획 바꾸기", "계획 저장", "지금 이어서 지우기", "기다리는 중", "끝난 까닭",
              "지우기 기다림(다음 시간대)", "이 서버의 시각"):
        assert '"%s":' % k in blk, k
    assert '"초당":' not in en                      # 다른 표의 머리글 ‘초당’과 겹치지 않게 양식의 라벨은 ‘1초에’
    # F3 포탈 — 기다림·멈춘 까닭 표시, 엣지가 보낸 값은 아는 것만 받는다
    for needle in ('waiting:"지우기 기다림(다음 시간대)"', "FO_HOLD", '"다음 시작 "+fmtClock(fd.next_at)', '"회차 "+fmtNum(fd.round)'):
        assert needle in portal, needle
    assert "waiting" in PT.FIND_DEL_STATES and set(PT.FIND_DEL_HOLDS) >= {"user", "off", "trip", "error", "round", "window"}
    assert set(SV.FIND_DELETE_KEYS) >= {"hold", "next_at", "round"}
    assert "/api/find/delete/plan" in SV.OP_PROTECTED_POSTS
    # F4 문서·버전
    v = tuple(int(x) for x in __version__.split(".")[:2])
    assert v >= (2, 11), __version__

    def doc(*rel):
        with open(os.path.join(REPO, *rel), encoding="utf-8") as fh:
            return fh.read()
    ch = doc("CHANGELOG.md")
    assert "## [2.11.0]" in ch and "회차로 나눠 지우기" in ch and "find_delete_finished" in ch and "root squash" in ch, "CHANGELOG"
    ug = doc("docs", "USER_GUIDE.md")
    for needle in ("회차로 나눠 지우기", "허용 시간대", "서버가 다시 시작해도 스스로 이어 하기", "NFS root squash",
                   "sudo 로도 지워지지 않습니다", "실제 클러스터에서 확인하지 못한 문법", "자동 업그레이드를 미룹니다"):
        assert needle in ug, needle
    assert "회차로 나눠 지우기(2.11)" in doc("README.md") and "2.11.0" in doc("docs", "PROMPT_HISTORY.md")
    # F5 패키지 — 새 모듈은 없다(있던 파일만 바뀌었다). 릴리스 묶음에 들어가는 목록에 지우기 엔진과 화면이 있다
    names = {os.path.basename(f) for f in pkgfiles.shipped_files()}
    assert {"finddelete.py", "findfiles.py", "dashboard.html", "portal.html", "i18n_en.js"} <= names, names
    print("[F1~F5] OK  화면(계획 양식·기다림·입력 보호) · 영문 사전이 화면의 글과 맞음 · 포탈 · 문서·버전(%s) · 패키지" % __version__)


# ---------------------------------------------------------------- G. 독립 리뷰에서 나온 것

class _Unlinks:
    """os.unlink 를 바꿔 끼운다 — 어느 파일을 몇 번 지우려 했는지 세고, 고른 파일은 권한 오류로 실패시킨다(느리게도)."""

    def __init__(self, deny=None, lat=0.0):
        self.deny = deny or (lambda path: False)
        self.lat = lat
        self.calls = {}
        self.lock = threading.Lock()

    def __enter__(self):
        self.real = os.unlink
        me = self

        def fake(name, *a, dir_fd=None, **k):
            path = name if dir_fd is None else os.path.join(os.readlink("/proc/self/fd/%d" % dir_fd), name)
            with me.lock:
                me.calls[path] = me.calls.get(path, 0) + 1
            if me.lat:
                time.sleep(me.lat)
            if me.deny(path):
                raise PermissionError(errno.EACCES, "Permission denied")
            return me.real(name, *a, dir_fd=dir_fd, **k)
        os.unlink = fake
        return self

    def __exit__(self, *a):
        os.unlink = self.real


class _AtFinish:
    """목록을 읽던 쪽이 끝 상태를 정해 _finish 를 부른 바로 그 순간(잠금을 잡기 전)에 fn(job) 을 한 번 끼워 넣는다 —
    예전 코드에서 멈춤·그만두기가 사라지던 틈이다(끝 상태를 잠금 밖에서 먼저 정했다)."""

    def __init__(self, fn):
        self.fn = fn
        self.n = 0
        self.was = None

    def __enter__(self):
        self.real = FD.Job._finish
        me = self

        def hook(job, state, *a, **k):
            me.n += 1
            if me.n == 1:
                me.was = state
                me.fn(job)
            return me.real(job, state, *a, **k)
        FD.Job._finish = hook
        return self

    def __exit__(self, *a):
        FD.Job._finish = self.real


def _lines(fdir, root):
    """범위의 파일 줄 → [(조각, 줄, 경로)] (읽는 순서 그대로)."""
    return [(f, i, FF._join(d, name)) for f, i, d, name, _sz, _mt, _uid, typ, _c in
            FD.scope_items(fdir, root, None, None) if typ == "f"]


def _stress(seed: int) -> int:
    """예전 작업이 남긴 '지우지 못함·확인 못 함' 줄 + 이번에도 지워지지 않는 파일 + 멈춤·회차 한도·다시 시작을 섞는다.
    끝까지 가면: 지울 수 있는 줄을 **한 번씩만** 시도했고(다시 세지 않음) 빠진 줄이 없다. → 손대지 못한 줄 구간의 최대 수."""
    rnd = random.Random(seed)
    d = tempfile.mkdtemp(prefix="iu2110g%d_" % seed)
    try:
        root, fdir = d + "/tree", d + "/found"
        _flat(root, n_dirs=12, per=50)
        _scan(root, fdir, ["*.tmp"])
        lines = _lines(fdir, root)
        assert len(lines) == 600
        pick = rnd.sample(lines, 250)
        for k, (f, i, _p) in enumerate(pick[:200]):                    # 예전 작업이 지우지 못했거나 결과를 모르는 줄
            _mark(fdir, f, [i], FD.PENDING if k % 3 == 0 else FD.FAILED)
        final = set(p for _f, _i, p in pick[200:])                     # 예전에 끝난 줄(달라짐) — 손대지 않는다
        for f, i, _p in pick[200:]:
            _mark(fdir, f, [i], FD.CHANGED)
        want = set(p for _f, _i, p in lines) - final
        denied = set(p for p in want if p.endswith("7.tmp"))           # 이번에도 지워지지 않는 파일
        most = 0
        with _Unlinks(deny=lambda p: p.endswith("7.tmp"), lat=0.0004) as u:
            t = _M()
            j = t.ready(scan_id=5, root=root, found_dir=fdir, path=root, workers=rnd.choice([1, 2, 4]))
            assert j["count"] == 550, j
            caps = [None, None, 23, 61, 150]
            t.start(j, {"per": rnd.choice(caps)})
            for _step in range(400):
                if rnd.random() < 0.6:
                    time.sleep(rnd.random() * 0.04)
                    t.m.pause(j["id"])                                 # 도는 중이면 멈춘다(이미 섰으면 거절 — 그대로 둔다)
                p = t.wait(("paused", "done", "error"))
                assert p["done"] <= p["count"] and p["state"] != "error", p
                most = max(most, len(t.m.current().redo))
                if p["state"] == "done":
                    break
                pl = _plan(per=rnd.choice(caps))
                if rnd.random() < 0.3:                                 # 서버가 다시 시작됐다 — 파일에 남은 것으로 이어 한다
                    t = _M()
                    res = t.m.resume(j["id"], found_dir=fdir, scan_id=5, root=root, plan=pl)
                else:
                    res = t.m.resume(j["id"], plan=pl)
                assert res["ok"], res
            else:
                raise AssertionError("끝나지 않음")
        assert p["done"] == 550 and p["failed"] == len(denied) and p["deleted"] == 550 - len(denied), (seed, p)
        assert p["gone"] == 0 and p["changed"] == 0 and p["unsafe"] == 0 and not p["note"], (seed, p)
        assert set(u.calls) == want and set(u.calls.values()) == {1}, (seed, len(u.calls), max(u.calls.values()))
        left = set(x for x in _files(root) if x.endswith(".tmp"))
        assert left == final | denied, (seed, len(left))               # 끝난 줄과 지워지지 않는 파일만 남았다
        assert _keeps(root) == 12
        return most
    finally:
        shutil.rmtree(d, ignore_errors=True)


def _interleaved(tag: str, stage2, per2) -> None:
    """일꾼 여럿이 엇갈려 끝낸 것처럼 꾸민다(묶음마다 몇 줄까지 할지 정한다) — 손대지 못한 줄 구간 사이에 이 작업이 이미
    시도한 줄(지워지지 않는 파일)이 끼어 있는 모양. 그 뒤 회차들이 그 줄을 다시 시도하지 않는지(한 번씩만) 본다.
    회차 1: 묶음0 은 8줄만 · 묶음1 은 전부 · 묶음2 는 4줄만 · 묶음3 에서 멈춤. 회차 2: stage2(묶음 번호 → 줄 수)·per2. 회차 3: 끝까지."""
    d = tempfile.mkdtemp(prefix="iu2110g%s_" % tag)
    real = FD.Job._batch
    try:
        root, fdir = d + "/tree", d + "/found"
        for k in range(200):                                           # 한 폴더에 200개 — 목록 조각 하나에 묶음 여럿이 든다
            _mk("%s/big/n%03d.tmp" % (root, k), 2)
        _mk(root + "/big/keep.dat", 2)
        _flat(root, n_dirs=2, per=20)
        _scan(root, fdir, ["*.tmp"])
        lines = _lines(fdir, root)
        assert len(lines) == 240
        for f, i, _p in lines:
            _mark(fdir, f, [i], FD.FAILED)                             # 예전 작업이 모두 지우지 못했다
        pa = lines[0][0]
        first = [(i, p) for f, i, p in lines if f == pa]               # 첫 조각의 줄(읽는 순서)
        assert len(first) >= 80, len(first)
        denied = set(first[k][1] for k in (2, 9, 18, 21, 26, 34, 40, 53, 58, 70))    # 이번에도 지워지지 않는 파일
        b1 = set(first[k][0] for k in range(16, 32))                   # 회차 1 에서 전부 시도한 묶음1 의 줄
        stages = {1: {0: 8, 1: None, 2: 4, 3: 0}, 2: stage2}
        seq: dict = {}

        def staged(job, w, part, items):
            n = seq.get(job.runs, 0)
            seq[job.runs] = n + 1
            cut = stages.get(job.runs, {}).get(n)
            if cut is None:
                return real(job, w, part, items)
            if cut == 0:
                job._halt("paused", "user")
            else:
                real(job, w, part, items[:cut])
            job._skipped(part, items, cut)
        FD.Job._batch = staged
        with _Unlinks(deny=lambda p: p in denied) as u:
            t = _M()
            j = t.ready(scan_id=5, root=root, found_dir=fdir, path=root, workers=1)
            assert j["count"] == 240
            t.start(j)
            p = t.wait(("paused", "done", "error"))
            assert p["state"] == "paused" and p["done"] == 28 and p["failed"] == 5, p      # 8 + 16 + 4 · 못 지움 2·18·21·26·34
            job = t.m.current()
            assert job.redo[:2] == [[pa, first[8][0], first[15][0]], [pa, first[36][0], first[47][0]]], job.redo[:3]
            assert t.m.resume(j["id"], plan=_plan(per=per2))["ok"]
            p = t.wait(("paused", "done", "error"))
            assert p["state"] == "paused", p
            for rp, lo, hi in job.redo:                                # 남긴 구간에 이 작업이 이미 시도한 줄이 없다
                assert not (rp == pa and any(lo <= i <= hi for i in b1)), (tag, job.redo[:4])
            for _k in range(8):
                assert t.m.resume(j["id"])["ok"]
                p = t.wait(("paused", "done", "error"))
                if p["state"] == "done":
                    break
        assert p["state"] == "done" and p["done"] == 240 and p["failed"] == 10 and p["deleted"] == 230, (tag, p)
        assert len(u.calls) == 240 and set(u.calls.values()) == {1}, (tag, sorted(u.calls.values())[-3:])
        assert _tmps(root) == 10 and _keeps(root) == 3
    finally:
        FD.Job._batch = real
        shutil.rmtree(d, ignore_errors=True)


def check_g_review() -> None:
    d = tempfile.mkdtemp(prefix="iu2110g_")
    b0, f0, w0 = FD.BATCH, FD.FLUSH, FD._wall
    try:
        root, fdir = d + "/tree", d + "/found"
        _flat(root, n_dirs=12, per=50)
        _scan(root, fdir, ["*.tmp"])
        jobfile = os.path.join(fdir, FF.DEL_JOB)

        # G1 회차가 끝나는 순간(일꾼이 끝나고 끝 상태를 정하기 직전)에 들어온 멈춤 — '기다림'에 덮이지 않는다.
        #    덮이면 사람이 멈춘 작업이 다음 허용 시간에 스스로 이어 한다
        with _Clock(_at(23)) as ck:
            t = _M()
            j = t.ready(scan_id=3, root=root, found_dir=fdir, path=root, workers=2)
            with _AtFinish(lambda job: t.m.pause(job.id, ip="10.0.0.7")) as h:
                t.start(j, {"win": "22:00-06:00", "per": 100})
                p = t.wait(("waiting", "paused", "done", "error"))
            assert h.n == 1 and h.was == "waiting" and p["state"] == "paused" and p["hold"] == "user", (h.was, p)
            assert p["done"] == 100
            assert p["rounds"][-1]["why"] == "user" and json.load(open(jobfile))["hold"] == "user"
            ck.t = _at(22, 30, day=11)
            assert t.m.due() is None and t.m.wake(j["id"])["ok"] is False and _tmps(root) == 500
            # 그 순간의 그만두기도 같다
            with _AtFinish(lambda job: t.m.cancel(job.id)) as h:
                assert t.m.resume(j["id"])["ok"]
                p = t.wait(("waiting", "paused", "done", "cancelled", "error"))
            assert h.n == 1 and p["state"] == "cancelled" and p["hold"] is None and p["done"] == 200, p
            assert t.m.busy() is None and _tmps(root) == 400
            # 스스로 멈추는 중(지우지 못함이 많음 등)에 사람이 멈춤을 눌러도 까닭은 '스스로 멈춤'으로 남는다(알림이 간다)
            t = _M()
            j = t.ready(scan_id=3, root=root, found_dir=fdir, path=root, workers=2)

            def trip_then_pause(job):
                job._halt("paused", "trip")
                assert t.m.pause(job.id)["ok"]
            with _AtFinish(trip_then_pause):
                t.start(j, {"win": "22:00-06:00", "per": 100})
                p = t.wait(("waiting", "paused", "done", "error"))
            assert p["state"] == "paused" and p["hold"] == "trip" and t.ended[-1][:2] == ("paused", "trip"), p
            # G2 서는 중(시간대가 끝나 '기다림'으로 가던 중)에 설정을 끈다 — 멈춤이 된다(예전엔 거절돼 '기다림'으로 남았다)
            def halting_then_off(job):
                with job._lock:
                    job._want, job._hold, job.state = "waiting", "window", "pausing"
                    job._stop.set()
                res = t.m.pause(job.id, hold="off")
                assert res["ok"], res
            with _AtFinish(halting_then_off):
                assert t.m.resume(j["id"])["ok"]
                p = t.wait(("waiting", "paused", "done", "error"))
            assert p["state"] == "paused" and p["hold"] == "off" and t.m.due() is None, p
            # 그만두는 중이면 멈춤이 그것을 바꾸지 않는다

            def cancelling_then_pause(job):
                assert t.m.cancel(job.id)["ok"] and t.m.pause(job.id)["ok"]
            with _AtFinish(cancelling_then_pause):
                assert t.m.resume(j["id"])["ok"]
                p = t.wait(("waiting", "paused", "done", "cancelled", "error"))
            assert p["state"] == "cancelled", p
            # 시작하자마자 오류로 서는 길(스캔 경로가 바뀜)에서도 그만두기가 이긴다
            t = _M()
            j = t.ready(scan_id=3, root=root, found_dir=fdir, path=root, workers=2)
            t.start(j, {"per": 50})
            p = t.wait(("paused", "done", "error"))
            assert p["state"] == "paused" and p["done"] == 50, p
            t.m.current().root_id = [1, 2]
            with _AtFinish(lambda job: t.m.cancel(job.id)) as h:
                assert t.m.resume(j["id"])["ok"]
                p = t.wait(("paused", "cancelled", "error"))
            assert h.was == "paused" and p["state"] == "cancelled" and "다릅니다" in p["err"], (h.was, p)
        src = _read("server.py")
        assert '_dj.state in ("running", "pausing", "waiting")' in src and "self.finddel.reopen()" in src

        # G3 예전 작업이 지우지 못한 줄 — 회차로 나눠도 **모든 회차에서** 다시 시도한다(예전엔 첫 회차만 — 뒤 회차의 그런
        #    줄은 건너뛰고 '끝'이 됐다). root 소유 파일을 권한을 고친 뒤 다시 지우는 경우가 이것이다
        shutil.rmtree(d)
        _flat(root, n_dirs=12, per=50)
        _scan(root, fdir, ["*.tmp"])
        lines = _lines(fdir, root)
        for f, i, _p in lines:
            _mark(fdir, f, [i], FD.FAILED)                             # 예전 작업이 600개를 모두 지우지 못했다
        t = _M()
        j = t.ready(scan_id=4, root=root, found_dir=fdir, path=root, workers=3)
        assert j["count"] == 600 and j["already"] == 0, j
        t.start(j, {"per": 150})
        dones = []
        for _k in range(6):
            p = t.wait(("paused", "done", "error"))
            dones.append(p["done"])
            if p["state"] == "done":
                break
            assert p["state"] == "paused" and p["hold"] == "round", p
            assert t.m.resume(j["id"])["ok"]
        assert dones == [150, 300, 450, 600] and p["deleted"] == 600 and p["failed"] == 0 and not p["note"], (dones, p)
        assert _tmps(root) == 0 and _keeps(root) == 12
        assert t.m.totals(fdir)["failed"] == 0 and t.m.totals(fdir)["deleted"] == 600
        raw = json.load(open(jobfile))
        assert raw["mark"][1] >= 0 and raw["redo"] == [] and "mark" not in p and "redo" not in p   # 화면에는 내보내지 않는다

        # G4 멈춤·회차 한도·다시 시작을 섞어 여러 번 — 지울 수 있는 줄을 한 번씩만 시도하고 빠뜨리지 않는다.
        #    묶음을 작게 해 '넘겼지만 손대지 못한 줄' 구간이 많이 생기게 한다
        FD.BATCH, FD.FLUSH = 16, 4
        most = max(_stress(seed) for seed in (1, 2, 3, 4, 5, 6))
        assert most > 0, "손대지 못한 줄 구간이 한 번도 생기지 않았다(이 확인이 그 길을 지나지 않았다)"
        # 일꾼이 엇갈려 끝낸 모양을 꾸며서 — ① 다시 넘긴 묶음(두 구간에 걸침)을 또 버려도, 그 사이에 낀 '이미 시도한 줄'은
        # 구간에 들지 않는다 ② 회차 한도로 구간 한가운데서 그쳐도 넘긴 데까지는 구간에서 뺀다
        _interleaved("a", {0: 0}, None)
        _interleaved("b", {}, 32)

        # G5 묶음을 넘길 때마다 시계를 본다 — 조각이 바뀌지 않고 대기열이 차지 않아도 시간대 끝을 놓치지 않는다
        _flat(root, n_dirs=12, per=50)
        shutil.rmtree(fdir)
        _scan(root, fdir, ["*.tmp"])
        n = [0]
        real_clock = FD.Job._clock

        def counting(job):
            n[0] += 1
            return real_clock(job)
        FD.Job._clock = counting
        try:
            t = _M()
            j = t.ready(scan_id=6, root=root, found_dir=fdir, path=root, workers=4)
            t.start(j)
            p = t.wait(("paused", "done", "error"))
        finally:
            FD.Job._clock = real_clock
        assert p["state"] == "done" and p["deleted"] == 600 and n[0] >= 600 // FD.BATCH, (n[0], p)
        FD.BATCH, FD.FLUSH = b0, f0

        # G6 깨진 작업 파일 — 선 시각이 무한대·숫자 아님·터무니없는 값이어도 조회·다시 올리기가 예외 없이 돈다
        _flat(root, n_dirs=12, per=50)
        shutil.rmtree(fdir)
        _scan(root, fdir, ["*.tmp"])
        with _Clock(_at(12)):
            t = _M()
            j = t.ready(scan_id=9, root=root, found_dir=fdir, path=root, workers=2)
            assert t.start(j, {"win": "22:00-06:00", "auto": True})["state"] == "waiting"
            raw = json.load(open(jobfile))
            for bad in (float("inf"), float("nan"), 1e30, -5, True, "x", 10 ** 400):
                for hold in ("window", "round"):
                    with open(jobfile, "w") as fh:
                        json.dump(dict(raw, held_at=bad, hold=hold, started_at=bad, active_secs=bad), fh)
                    assert FD.adoptable(fdir, 9) == 0.0, bad
                    t2 = _M()
                    res = t2.m.adopt(scan_id=9, root=root, found_dir=fdir)
                    assert res["ok"] and res["job"]["state"] == "waiting", (bad, res)
                    json.dumps(res["job"], allow_nan=False)            # 화면 응답에 NaN·Infinity 가 없다
                    assert t2.m.due() is None                          # 예외 없이 — 12시는 시간대 밖이다
                    json.dumps(t2.m.status(fdir)["job"], allow_nan=False)
                    with open(jobfile, "w") as fh:                     # adopt 가 고쳐 쓴 것을 되돌리고, 올리지 않은 서버의 조회
                        json.dump(dict(raw, held_at=bad, hold=hold), fh)
                    assert _M().m.status(fdir)["job"]["held_at"] is None
            # 모르는 이름이 끼어 있어도(found_dir·mgr 등) 무시하고, 값이 틀리면(workers) 예외 없이 거절한다
            with open(jobfile, "w") as fh:
                json.dump(dict(raw, found_dir="/nowhere", mgr=1, bogus=[1], _lock=0), fh)
            t2 = _M()
            assert t2.m.adopt(scan_id=9, root=root, found_dir=fdir)["ok"] and t2.m.current().found_dir == fdir
            with open(jobfile, "w") as fh:
                json.dump(dict(raw, workers="x"), fh)
            res = _M().m.adopt(scan_id=9, root=root, found_dir=fdir)
            assert res["ok"] is False and "올바르지" in res["reason"], res
            with open(jobfile, "w") as fh:
                json.dump(dict(raw, state="paused", hold="user", workers="x"), fh)
            t2 = _M()
            res = t2.m.resume(j["id"], found_dir=fdir, scan_id=9, root=root)
            assert res["ok"] is False and "올바르지" in res["reason"] and t2.m.current() is None, res
            assert not t2.m.prepare(scan_id=9, root=root, found_dir=fdir, path=root)["ok"]   # 멈춘 작업이 남아 있다
            assert t2.m.cancel(j["id"], found_dir=fdir)["ok"]           # 그만두기는 된다 — 다시 준비할 수 있게
            assert json.load(open(jobfile))["state"] == "cancelled"
            assert t2.m.prepare(scan_id=9, root=root, found_dir=fdir, path=root)["ok"]
            t2.wait(("ready",))
            assert t2.m.cancel(t2.m.current().id)["ok"] and _tmps(root) == 600
        # 서버가 다시 올릴 작업을 찾을 때 — 스캔 하나의 작업 파일을 읽다 예외가 나도 나머지를 본다
        seen, logs = [], []
        rows = [{"id": 1, "status": "done", "root_path": root, "_fi": {"dir": d + "/broken"}},
                {"id": 2, "status": "done", "root_path": root, "_fi": {"dir": d + "/alsobad"}},
                {"id": 3, "status": "done", "root_path": root, "_fi": {"dir": fdir}}]

        class _Conn:
            def close(self):
                pass

        def adoptable(found_dir, scan_id=None):
            if found_dir.endswith("/broken"):
                raise ValueError("깨진 작업 파일")
            return 5.0 if found_dir.endswith("/alsobad") else 1.0

        def adopt(**kw):
            seen.append(kw["scan_id"])
            if kw["scan_id"] == 2:
                raise TypeError("값이 틀림")
            return {"ok": True}
        keep = (SV.mgrmod.list_scans, SV.mgrmod.find_info, SV.dbmod.connect, FD.adoptable)
        SV.mgrmod.list_scans = lambda conn, limit=1000: rows
        SV.mgrmod.find_info = lambda row: row["_fi"]
        SV.dbmod.connect = lambda path: _Conn()
        FD.adoptable = adoptable
        try:
            SV.ScanController._finddel_restore(types.SimpleNamespace(
                data_dir=d, find_delete_why=lambda row, fi: None, finddel=types.SimpleNamespace(adopt=adopt),
                _log=logs.append))
        finally:
            SV.mgrmod.list_scans, SV.mgrmod.find_info, SV.dbmod.connect, FD.adoptable = keep
        assert seen == [2, 3] and len(logs) == 3 and "읽지 못함" in logs[0] and "다시 올림" in logs[2], (seen, logs)

        # G7 한 줄도 다루지 못하는 회차가 이어지면(시간대가 목록을 읽는 시간보다 짧다 등) 기다리지 않고 멈춘다 — 알림이 간다.
        #    목록을 읽는 쪽에는 시간대가 이미 끝난 시각을 보여 준다(사람·주기 확인 쪽은 시간대 안)
        main = threading.current_thread()
        FD._wall = lambda: _at(22, 5) if threading.current_thread() is main else _at(6, 30, day=11)
        t = _M()
        j = t.ready(scan_id=9, root=root, found_dir=fdir, path=root, workers=2)
        job = t.start(j, {"win": "22:00-06:00"})
        assert job["state"] == "running", job
        for k in range(1, FD.IDLE_ROUNDS):
            p = t.wait(("waiting", "paused", "done", "error"))
            assert p["state"] == "waiting" and p["hold"] == "window" and p["done"] == 0 and t.m.current().idle == k, p
            assert t.m.due() is not None and t.m.wake(j["id"])["ok"]
        p = t.wait(("waiting", "paused", "done", "error"))
        assert p["state"] == "paused" and p["hold"] == "trip" and "잇달아" in p["note"] and p["done"] == 0, p
        assert t.ended[-1] == ("paused", "trip", 0) and t.m.due() is None and _tmps(root) == 600
        assert json.load(open(jobfile))["idle"] == FD.IDLE_ROUNDS
        assert t.m.resume(j["id"])["ok"]                               # 사람이 이어 하면 0 부터 다시 센다
        p = t.wait(("waiting", "paused", "done", "error"))
        assert p["state"] == "waiting" and t.m.current().idle == 1, p
        FD._wall = w0
        # 한 줄이라도 다룬 회차는 세지 않는다
        with _Clock(_at(23)):
            assert t.m.resume(j["id"], plan=_plan(win="22:00-06:00", per=50))["ok"]
            p = t.wait(("waiting", "paused", "done", "error"))
            assert p["state"] == "waiting" and p["done"] == 50 and t.m.current().idle == 0, p

            # G8 서버를 내리는 중에는 회차를 시작하지 않는다 — 주기 확인이 그 사이에 깨우면 묶음 중간에 죽어 '중단'이 된다
            assert t.m.pause(j["id"])["ok"]
            assert t.m.resume(j["id"], plan=_plan(win="22:00-06:00"))["ok"]
            with _SlowUnlink(0.01):
                end = time.time() + 20                                 # 첫 줄을 다룰 때까지(느린 장비에서도) 기다린 뒤 멈춘다
                while t.m.current().done <= 50 and time.time() < end:
                    time.sleep(0.01)
                assert t.m.pause(j["id"])["ok"]
            p = t.wait(("paused", "done", "error"))
            assert p["state"] == "paused" and 50 < p["done"] < 600, p
            with t.m.current()._lock:                                  # 때가 된 '기다림'으로 만든다
                t.m.current().state, t.m.current().hold = "waiting", "window"
            assert t.m.due() is not None
            left = _tmps(root)
            t.m.shutdown()
            assert t.m.due() is None
            for res in (t.m.wake(j["id"]), t.m.resume(j["id"]), t.m.adopt(scan_id=9, root=root, found_dir=fdir),
                        t.m.prepare(scan_id=9, root=root, found_dir=fdir, path=root),
                        t.m.start(j["id"], j["count"])):
                assert res["ok"] is False and "내리는 중" in res["reason"], res
            time.sleep(0.1)
            assert _tmps(root) == left and t.m.current().state == "waiting"
            t.m.reopen()                                               # 내리지 못하고 돌아왔다 — 다시 받는다
            assert t.m.due() is not None and t.m.wake(j["id"])["ok"]
            p = t.wait(("waiting", "paused", "done", "error"))
            assert p["state"] == "done" and _tmps(root) == 0 and _keeps(root) == 12, p

        # G9 시각은 아스키 숫자만 — ²·٢ 같은 글자가 예외(500)나 다른 시각이 되지 않고 거절된다
        assert FD._hhmm("22:00") == 1320 and FD._hhmm(" 7:05 ") == 425 and FD._hhmm("24:00") is None
        for bad in ("2²:00-06:00", "٢٢:٠٠-٠٦:٠٠", "２２:００-０６:００", ":00-06:00", "22:0-06:00", "22:000-06:00"):
            pl, err = FD.normalize_plan({"win": bad})
            assert pl is None and "22:00-06:00" in err, (bad, pl, err)
    finally:
        FD.BATCH, FD.FLUSH, FD._wall = b0, f0, w0
        shutil.rmtree(d, ignore_errors=True)
    print("[G1~G9] OK  끝나는 순간의 멈춤·그만두기 · 서는 중 설정 끔 · 지우지 못했던 줄을 모든 회차에서 한 번씩 · 깨진 작업 파일 · "
          "묶음마다 시계 · 헛도는 회차 %d번이면 멈춤 · 내리는 중 시작 안 함 · 아스키 시각" % FD.IDLE_ROUNDS)


def main() -> int:
    for fn in (check_a_plan, check_b_skip, check_c_rounds, check_d_restart, check_e_server, check_f_ui_docs,
               check_g_review):
        fn()
    print("모든 테스트 통과 ✅")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
