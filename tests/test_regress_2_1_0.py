"""2.1.0 회귀 테스트 — 스캔하면서 파일 이름 찾기(사용자 요청: 디렉터리 용량 스캔에 '특정 파일 패턴 찾기'를 더한다.
대소문자 구분, !Readme.txt 처럼 특수문자가 든 이름도 찾고, 찾은 목록을 설정한 폴더에 저장하고, 진행을 보여 준다).

  A. 찾는 이름: 특수문자는 글자 그대로, * ? 만 와일드카드, 대소문자 구분(기본)/구분 안 함, '이름에 들어 있을 때',
     잘못된 입력(경로·모든 파일에 맞는 이름·너무 김)은 사유와 함께 거절.
  B. 엔진: 찾은 목록이 os.walk 로 직접 찾은 것과 같다(직렬·여러 프로세스·프로세스×스레드, 루트 직속 파일, 직속 파일만
     세는 단위, 심볼릭 링크). 찾기를 켜도 용량·파일 수는 같고, 찾기를 안 하면 아무것도 만들지 않는다.
  C. 다시 나누기·중지→재개에서 겹침·빠짐이 없다. 재개는 처음 조건으로 이어 가고, '끝남' 저장 직전에 멈춘 단위는 다시
     훑어 조각을 덮어쓴다. 임시 파일이 남지 않는다. 저장 폴더를 못 쓰면 스캔은 그대로 돌고 사유를 남긴다.
  D. 건너뛰기: 목록을 읽던 폴더를 건너뛰면 거기서 찾은 것도 버린다(이미 파일에 적은 줄 포함).
  E. 읽기: 폴더별 묶음의 합 = 하위 합, 쪽을 이어 붙이면 전체(겹침 없음), 이름별 좁히기, CSV(수식으로 읽힐 칸 막기),
     UTF-8 이 아닌 이름도 잃지 않는다.
  F. 서버: 시작·검사·엔진 전환 알림·설정의 기본 이름(예약·포털 스캔)·중지→재개·조회 API·스캔 삭제 시 목록도 삭제.
  G. 설정·화면·패키지.
  리뷰(2건) 지적: 별이 여럿인 이름의 견주기 폭증(되돌아가지 않는 방식으로), 장부의 끊긴 마지막 줄(다음 줄이 붙어 단위 하나가
  목록에서 빠짐), 저장 오류가 재개 뒤 사라짐, 예외로 끝난 단위의 임시 조각, 우리 것이 아닌 파일 삭제, 조회가 조각을 통째로
  읽음(머리줄만 읽기 + 시간 상한), 오토튜닝+찾기가 저장 폴더 문제로 조용히 끝남, 상태 응답에 큰 JSON, 설정 형식 검사.
직접 실행: python3 tests/test_regress_2_1_0.py
"""

import json
import os
import random
import re
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
HERE = os.path.join(REPO, "isilon_usage")

from isilon_usage import pscan, server as SV, manager as M, db as DB, settings as ST  # noqa: E402
from isilon_usage import findfiles as FF, pkgfiles  # noqa: E402

_REAL_SCANDIR = os.scandir


def _read(name):
    with open(os.path.join(HERE, name), encoding="utf-8") as fh:
        return fh.read()


class _Slow:
    """os.scandir 에 지연을 넣어 느린 NAS 를 흉내 낸다(fork 로 뜬 워커도 물려받는다). only: 그 이름의 폴더만 느리게."""

    def __init__(self, lat, only=None):
        self.lat, self.only = lat, only

    def __enter__(self):
        lat, only = self.lat, self.only

        class _It:
            def __init__(self, p):
                self._slow = only is None or os.path.basename(str(p).rstrip("/")) in only
                self._it = _REAL_SCANDIR(p)

            def __enter__(self):
                return self

            def __exit__(self, *a):
                self._it.close()

            def __iter__(self):
                return self

            def __next__(self):
                if self._slow:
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


def _mk(p, size=3):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "wb") as fh:
        fh.write(b"x" * size)


def _spec(pats, **kw):
    sp, err = FF.normalize_spec(dict({"patterns": pats}, **kw))
    assert err is None and sp is not None, err
    return sp


def _walk(root, spec, skip=()):
    """os.walk 로 직접 찾은 기준값 {경로: 이름 번호}."""
    m = FF.compile_matcher(spec)
    out = {}
    for dp, dn, fn in os.walk(root):
        if any(dp == s or dp.startswith(s + "/") for s in skip):
            continue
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


def _tmp_left(fdir):
    return [n for n in os.listdir(fdir) if n.endswith(".tmp")] if os.path.isdir(fdir) else []


# ---------------------------------------------------------------- A
def check_a_matcher() -> None:
    m = FF.compile_matcher(_spec(["!Readme.txt", "*.locked", "tmp_*", "a?c", "[x]*.t?p", "*mid*", "50%.txt",
                                  "a+b(c).txt", "^$.txt", "*.*.bak", "#DECRYPT_FILES#.html"]))
    for name, want in [("!Readme.txt", 0), ("!readme.txt", -1), ("x!Readme.txt", -1), ("x.locked", 1), (".locked", 1),
                       ("x.LOCKED", -1), ("tmp_1", 2), ("tmp_", 2), ("abc", 3), ("a.c", 3), ("ac", -1),
                       ("[x]1.tmp", 4), ("x1.tmp", -1), ("amidb", 5), ("mid", 5), ("50%.txt", 6), ("500.txt", -1),
                       ("a+b(c).txt", 7), ("aab(c).txt", -1), ("^$.txt", 8), ("a.b.bak", 9), ("a.bak", -1),
                       ("#DECRYPT_FILES#.html", 10), ("line\nbreak.locked", 1)]:
        assert m(name) == want, (name, m(name), want)                                           # A1 글자 그대로 + * ?
    mi = FF.compile_matcher(_spec(["!README.txt", "*.Locked", "A?c"], case=False))
    for name, want in [("!readme.TXT", 0), ("x.LOCKED", 1), ("aBC", 2), ("abcd", -1)]:
        assert mi(name) == want, (name, mi(name), want)                                         # A2 대소문자 구분 안 함
    mc = FF.compile_matcher(_spec(["ead", "a*z"], mode="contains"))
    for name, want in [("!Readme.txt", 0), ("xxaYYzxx", 1), ("READ", -1)]:
        assert mc(name) == want, (name, mc(name))                                               # A3 이름에 들어 있을 때
    for bad in (["*"], ["**"], ["a/b"], ["x" * 300], ["a\x00b"], ["ok", 5], ["n%d" % i for i in range(70)]):
        sp, err = FF.normalize_spec({"patterns": bad})
        assert sp is None and err, bad                                                          # A4 거절 + 사유
    assert FF.normalize_spec({"patterns": ["a"], "mode": "contains"})[1]
    assert FF.normalize_spec({"patterns": ["?"]})[0] is not None      # 한 글자 이름
    assert FF.normalize_spec({"patterns": []}) == (None, None) and FF.normalize_spec(None) == (None, None)
    assert FF.normalize_spec("x")[1] and FF.normalize_spec({"patterns": 7})[1]
    sp = FF.normalize_spec({"patterns": "  !Readme.txt \n\n*.locked\n!Readme.txt"})[0]
    assert sp == {"patterns": ["!Readme.txt", "*.locked"], "case": True, "mode": "exact"}, sp   # A5 정리·중복 제거·기본값
    # A6 와일드카드 견주기 = 정규식 기준과 같다(무작위 이름·찾는 이름, 두 기준 · 대소문자 두 가지)
    rnd = random.Random(20261210)
    for _ in range(1500):
        contains = rnd.random() < 0.4
        case = rnd.random() < 0.7
        pat = "".join(rnd.choice("aAb*?.") for _ in range(rnd.randint(1, 7)))
        sp, err = FF.normalize_spec({"patterns": [pat], "mode": "contains" if contains else "exact", "case": case})
        if sp is None:
            continue
        m = FF.compile_matcher(sp)
        body = "".join(".*" if c == "*" else "." if c == "?" else re.escape(c) for c in (pat if case else pat.lower()))
        ref = re.compile((".*" + body + ".*") if contains else body, re.S)
        for _n in range(30):
            name = "".join(rnd.choice("aAb.") for _ in range(rnd.randint(0, 9)))
            want = 0 if ref.fullmatch(name if case else name.lower()) else -1
            assert m(name) == want, (pat, contains, case, name, m(name), want)
    # A7 별이 여럿이어도 이름 길이에 비례한다 — 정규식(.*a.*a…)은 맞지 않는 긴 이름에서 한 번에 몇 초~몇 분이 걸렸다
    m = FF.compile_matcher(_spec(["*a*a*a*a*a*a*a*a*b", "*_*_*_*_*.tmp", "x**y***z"]))
    t0 = time.time()
    for _ in range(300):
        assert m("a" * 250) == -1 and m("_".join(["seg"] * 60) + ".tmq") == -1
    assert time.time() - t0 < 2.0, time.time() - t0
    assert m("aaaaaaaab") == 0 and m("a_b_c_d_e.tmp") == 1 and m("x1y2z") == 2 and m("xyz") == 2 and m("xy") == -1
    print("[A1~A7] OK  찾는 이름 — 특수문자 글자 그대로·* ?·대소문자·부분 일치·잘못된 입력 거절·별 여럿도 이름 길이에 비례")


# ---------------------------------------------------------------- B
def _tree_b(root):
    names = ["!Readme.txt", "#DECRYPT_FILES#.html", "a.locked", "normal.txt", "!readme.txt", "[x].tmp", "b?c", "bXc",
             "file with space.locked", "한글!파일.txt", "a*b"]
    for a in range(6):
        for b in range(5):
            for c in range(4):
                d = "%s/top%d/m%d/l%d" % (root, a, b, c)
                for i, nm in enumerate(names):
                    if (a + b + c + i) % 3 == 0:
                        _mk(d + "/" + nm, 10 + i)
                for k in range(12):
                    _mk(d + "/f%03d.dat" % k, 1)
    _mk(root + "/!Readme.txt", 7)                 # 루트 직속
    _mk(root + "/top0/!Readme.txt", 8)            # 펼친 부모의 직속 파일(직속 파일만 세는 단위)
    os.symlink("/etc/hostname", root + "/top1/x.locked")


def check_b_engine() -> None:
    d = tempfile.mkdtemp(prefix="iu210b_")
    try:
        root, fdir = d + "/tree", d + "/found"
        _tree_b(root)
        spec = _spec(["!Readme.txt", "#DECRYPT_FILES#.html", "*.locked", "[x].tmp", "b?c", "a*b", "한글!파일.txt"])
        exp = _walk(root, spec)
        base = pscan.parallel_scan(root, processes=4)
        assert base["find"] is None and not os.path.exists(fdir)                                # B1 안 하면 아무것도 없다
        for procs, tpp in ((1, 1), (4, 1), (4, 4)):
            shutil.rmtree(fdir, ignore_errors=True)
            r = pscan.parallel_scan(root, processes=procs, threads_per_proc=tpp, find={"spec": spec, "dir": fdir})
            got = _got(fdir, root)
            assert got == exp and r["find"]["ok"] and r["find"]["total"] == len(exp), (procs, tpp, len(got), len(exp))
            assert sum(r["find"]["n"]) == len(exp) and r["find"]["n"][0] == sum(1 for v in exp.values() if v == 0)
            assert (r["total_bytes"], r["total_files"], r["total_dirs"]) == (
                base["total_bytes"], base["total_files"], base["total_dirs"])                   # B2 용량 값은 그대로
            s = FF.read_summary(fdir)
            assert s["total"] == len(exp) and s["complete"] is True and not _tmp_left(fdir)
        assert root + "/!Readme.txt" in exp and root + "/top0/!Readme.txt" in exp               # B3 루트·펼친 부모 직속
        rows = FF.list_found(fdir, root, None, 0, 1000)
        lk = [x for x in rows if x["name"] == "x.locked"]
        assert lk and lk[0]["type"] == "l" and {x["type"] for x in rows} == {"f", "l"}          # B4 링크는 링크로 표시
        one = [x for x in rows if x["name"] == "!Readme.txt" and x["dir"] == root][0]
        assert one["size"] == 7 and one["uid"] == os.getuid() and one["mtime"] > 0
        # 대소문자: 구분(기본)이면 !readme.txt 는 안 맞고, 구분 안 하면 둘 다
        for case, both in ((True, False), (False, True)):
            shutil.rmtree(fdir, ignore_errors=True)
            sp = _spec(["!Readme.txt"], case=case)
            pscan.parallel_scan(root, processes=4, find={"spec": sp, "dir": fdir})
            g = _got(fdir, root)
            assert g == _walk(root, sp) and any(p.endswith("/!readme.txt") for p in g) is both, case   # B5
        shutil.rmtree(fdir, ignore_errors=True)
        sp = _spec(["DECRYPT", "eadme"], mode="contains")
        pscan.parallel_scan(root, processes=4, find={"spec": sp, "dir": fdir})
        assert _got(fdir, root) == _walk(root, sp)                                              # B6 부분 일치
        # 진행 보고에 지금까지 찾은 수가 실린다
        shutil.rmtree(fdir, ignore_errors=True)
        prog = []
        pscan.parallel_scan(root, processes=2, find={"spec": spec, "dir": fdir},
                            on_progress=lambda p: prog.append(p.get("find")))
        assert prog and all(isinstance(x, dict) and len(x["n"]) == 7 for x in prog) and prog[-1]["total"] <= len(exp)
        # 오토튜닝(시간상자) 측정에서는 찾지 않는다
        shutil.rmtree(fdir, ignore_errors=True)
        r = pscan.parallel_scan(root, processes=2, max_seconds=30, find={"spec": spec, "dir": fdir})
        assert r["find"] is None and not os.path.exists(fdir)                                   # B7
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("[B1~B7] OK  엔진 — 찾은 목록 = 직접 찾은 것(직렬·프로세스·스레드·루트 직속·링크), 용량 값 그대로, 대소문자·부분 일치")


# ---------------------------------------------------------------- C
def _tree_c(root, big_dirs=60, big_files=50):
    # 1단계 폴더를 프로세스×4(=16)개 넘게 둔다 — 그러면 미리 펼치지 않아 big 이 통째로 한 단위로 남는다. 그보다 적으면
    # 폴더가 나열되는 순서(파일시스템마다 다르다)에 따라 big 이 미리 펼쳐져 '다시 나누기'가 일어나지 않기도 한다
    # (CI 에서 실제로 그랬다 — 2.1.0 첫 푸시의 실패 원인).
    for a in range(20):
        for b in range(3):
            d = "%s/small%02d/s%d" % (root, a, b)
            for k in range(15):
                _mk("%s/f%d.dat" % (d, k), 1)
            _mk(d + "/!Readme.txt", 5)
    for a in range(big_dirs):
        d = "%s/big/d%02d" % (root, a)
        for k in range(big_files):
            _mk("%s/f%d.dat" % (d, k), 1)
        _mk(d + "/!Readme.txt", 5)
        _mk(d + "/x%d.locked" % a, 9)


def _new_run(dbp, root):
    for x in (dbp, dbp + "-wal", dbp + "-shm"):
        if os.path.exists(x):
            os.unlink(x)
    DB.init_db(dbp)
    c = DB.connect(dbp)
    rid = DB.create_run(c, root, backend="pscan", size_mode="disk", scanner_pid=os.getpid())
    c.close()
    return rid


def check_c_spill_stop_resume() -> None:
    d = tempfile.mkdtemp(prefix="iu210c_")
    try:
        root, fdir, dbp = d + "/tree", d + "/found", d + "/ck.db"
        _tree_c(root)
        spec = _spec(["!Readme.txt", "*.locked"])
        exp = _walk(root, spec)
        with _Slow(0.001):
            r = pscan.parallel_scan(root, processes=4, spill_secs=0.3, find={"spec": spec, "dir": fdir})
        assert r["spilled_dirs"] > 0, r["spilled_dirs"]
        assert _got(fdir, root) == exp and r["find"]["total"] == len(exp)                       # C1 다시 나눠도 같다
        # 중지 → 재개
        shutil.rmtree(fdir, ignore_errors=True)
        rid = _new_run(dbp, root)
        with _Slow(0.003):
            ev = threading.Event()
            threading.Timer(1.2, ev.set).start()
            r2 = pscan.parallel_scan(root, processes=4, spill_secs=0, stop_event=ev, find={"spec": spec, "dir": fdir},
                                     checkpoint={"db": dbp, "run_id": rid})
        assert r2["stopped"] and not r2["complete"]
        g2 = _got(fdir, root)
        s2 = FF.read_summary(fdir)
        assert r2["find"]["total"] == len(g2) < len(exp) and s2["complete"] is False, (r2["find"]["total"], len(g2))
        assert all(exp[p] == i for p, i in g2.items()) and not _tmp_left(fdir)                  # C2 멈춘 값 = 끝난 단위만
        r3 = pscan.parallel_scan(root, processes=4, checkpoint={"db": dbp, "run_id": rid},
                                 find={"spec": spec, "dir": fdir})
        assert r3["resumed"] and r3["find"]["total"] == len(exp) and _got(fdir, root) == exp    # C3 재개 — 겹침·빠짐 없음
        assert FF.read_summary(fdir)["complete"] is True and not _tmp_left(fdir)
        # 재개 때 다른 조건을 줘도 처음 조건으로 + '끝남' 저장 직전에 멈춘 단위(장부엔 있고 저장분엔 미완료)는 다시 훑는다
        shutil.rmtree(fdir, ignore_errors=True)
        rid = _new_run(dbp, root)
        with _Slow(0.003):
            ev = threading.Event()
            threading.Timer(1.2, ev.set).start()
            pscan.parallel_scan(root, processes=4, spill_secs=0, stop_event=ev, find={"spec": spec, "dir": fdir},
                                checkpoint={"db": dbp, "run_id": rid})
        c = sqlite3.connect(dbp)
        row = c.execute("SELECT id FROM pscan_units WHERE run_id=? AND state='done' AND files>0 "
                        "ORDER BY id DESC LIMIT 1", (rid,)).fetchone()
        assert row is not None
        c.execute("UPDATE pscan_units SET state='pending', bytes=0, files=0, dirs=0 WHERE id=?", (row[0],))
        c.commit()
        c.close()
        r5 = pscan.parallel_scan(root, processes=4, checkpoint={"db": dbp, "run_id": rid},
                                 find={"spec": _spec(["zzz", "!Readme.txt"]), "dir": fdir})
        assert r5["find"]["patterns"] == spec["patterns"], r5["find"]["patterns"]               # C4 처음 조건 유지
        assert _got(fdir, root) == exp and r5["find"]["total"] == len(exp)                      # C5 다시 훑은 단위도 한 번만
        # 이전 세션의 찾기 결과가 사라졌으면 일부만 찾았다고 알린다(끝난 단위는 다시 훑지 않으므로)
        rid = _new_run(dbp, root)
        shutil.rmtree(fdir, ignore_errors=True)
        with _Slow(0.003):
            ev = threading.Event()
            threading.Timer(1.2, ev.set).start()
            pscan.parallel_scan(root, processes=4, spill_secs=0, stop_event=ev, find={"spec": spec, "dir": fdir},
                                checkpoint={"db": dbp, "run_id": rid})
        shutil.rmtree(fdir, ignore_errors=True)
        r6 = pscan.parallel_scan(root, processes=4, checkpoint={"db": dbp, "run_id": rid},
                                 find={"spec": spec, "dir": fdir})
        assert r6["resumed"] and r6["find"]["err"] and r6["find"]["total"] <= len(exp)          # C6
        # 저장 폴더를 못 쓰면: 스캔은 그대로 돌고 사유를 남긴다
        r7 = pscan.parallel_scan(root, processes=2, find={"spec": spec, "dir": "/proc/nope/found"})
        assert r7["ok"] and r7["find"]["ok"] is False and r7["find"]["err"] and r7["total_files"] == r["total_files"]
        # C8 장부의 마지막 줄이 쓰다 끊겼어도(디스크 가득·강제 종료) 재개 뒤의 줄이 거기에 붙지 않는다
        rid = _new_run(dbp, root)                                                               # C7 ↑
        shutil.rmtree(fdir, ignore_errors=True)
        with _Slow(0.003):
            ev = threading.Event()
            threading.Timer(1.2, ev.set).start()
            pscan.parallel_scan(root, processes=4, spill_secs=0, stop_event=ev, find={"spec": spec, "dir": fdir},
                                checkpoint={"db": dbp, "run_id": rid})
        with open(os.path.join(fdir, FF.MANIFEST), "ab") as fh:
            fh.write(b'{"u": 424242, "p": "/half/written", "n": [1')
        r8 = pscan.parallel_scan(root, processes=4, checkpoint={"db": dbp, "run_id": rid},
                                 find={"spec": spec, "dir": fdir})
        assert r8["resumed"] and _got(fdir, root) == exp and r8["find"]["total"] == len(exp), (
            len(_got(fdir, root)), r8["find"]["total"], len(exp))
        # C9 조건 파일만 사라졌으면: 옛 장부를 이름 번호가 다를 수 있는 새 조건과 섞지 않는다(지우고 알린다)
        rid = _new_run(dbp, root)
        shutil.rmtree(fdir, ignore_errors=True)
        with _Slow(0.003):
            ev = threading.Event()
            threading.Timer(1.2, ev.set).start()
            pscan.parallel_scan(root, processes=4, spill_secs=0, stop_event=ev, find={"spec": spec, "dir": fdir},
                                checkpoint={"db": dbp, "run_id": rid})
        os.unlink(os.path.join(fdir, FF.SPEC))
        sp2 = _spec(["*.locked", "!Readme.txt"])                 # 이름 순서가 다른 새 조건
        r9 = pscan.parallel_scan(root, processes=4, checkpoint={"db": dbp, "run_id": rid},
                                 find={"spec": sp2, "dir": fdir})
        g9 = _got(fdir, root)
        exp2 = _walk(root, sp2)
        assert r9["find"]["err"] and r9["find"]["patterns"] == sp2["patterns"]
        assert r9["find"]["total"] == len(g9) and all(exp2[p] == i for p, i in g9.items()), (r9["find"]["total"], len(g9))
    finally:
        shutil.rmtree(d, ignore_errors=True)
    # C10 장부 쓰기(단위 테스트): 끊긴 줄 뒤에도 다음 단위가 읽힌다 · 저장 오류(목록에 못 남긴 수)가 재개 뒤에도 남는다 ·
    #     새 스캔이 저장 폴더의 남의 파일(*.tmp · *.jsonl.gz)을 지우지 않는다
    d = tempfile.mkdtemp(prefix="iu210c2_")
    try:
        spec = _spec(["a", "b"])
        for nm in ("precious.jsonl.gz", "notes.tmp", "other.st", "u1.jsonl.gz.bak"):
            _mk(d + "/" + nm)
        _mk(d + "/u77.jsonl.gz")                                 # 옛 스캔의 조각(우리 이름) — 새 스캔이면 지운다
        c1 = FF.Collector(spec, d, min_free=0)
        assert c1.start() and not os.path.exists(d + "/u77.jsonl.gz")
        assert all(os.path.exists(d + "/" + nm) for nm in ("precious.jsonl.gz", "notes.tmp", "other.st", "u1.jsonl.gz.bak"))
        st = os.stat(d).st_mode
        ws = c1.worker_spec()

        def unit(col, uid, n_items, fail=False):
            w = FF.UnitWriter(dict(ws, min_free=(1 << 62) if fail else 0), col.part_name(uid), "/r/u%d" % uid)
            w.add(None, "/r/u%d/x" % uid, [("a", 5, 1, 0, 0, st)] * n_items)
            res = w.close()
            col.accept(uid, "/r/u%d" % uid, "/r/u%d" % uid, True, res)
            return res
        unit(c1, 1, 3)
        bad = unit(c1, 2, 4, fail=True)                          # 여유 공간 부족 → 그 단위의 목록은 없다(수는 센다)
        assert bad["file"] is None and bad["lost"] == 4 and bad["err"] and bad["n"] == [4, 0]
        assert not os.path.exists(d + "/u2.jsonl.gz.tmp")
        assert c1.n == [7, 0] and c1.lost == 4 and c1.err
        c1._mf.write(b'{"u": 9, "p": "/r/torn", "n": [1')       # 쓰다 끊긴 줄(줄바꿈 없음)
        c1._mf.close()
        c1._mf = None
        c2 = FF.Collector(spec, d, min_free=0)
        assert c2.start({1, 2, 3}) and c2.n == [7, 0] and c2.lost == 4 and c2.err, (c2.n, c2.lost, c2.err)
        unit(c2, 3, 2)
        c2.finish(True)
        ents = {e["u"]: e for e in FF.read_manifest(d)}
        assert sorted(ents) == [1, 2, 3] and ents[2]["x"] == 4 and ents[2]["f"] is None and ents[3]["n"] == [2, 0], ents
        sm = FF.read_summary(d)
        assert sm["total"] == 9 and sm["lost"] == 4 and sm["err"] and len(list(FF.iter_found(d, "/r"))) == 5
        os.unlink(os.path.join(d, FF.SUMMARY))                   # 요약이 없어도(비정상 종료) 장부에서 같은 값
        sm = FF.read_summary(d)
        assert sm["total"] == 9 and sm["lost"] == 4 and sm["err"], sm
        # 장부에 쓰지 못한 줄은 다음 기회에 다시 적는다(줄부터 끝내고)
        c3 = FF.Collector(spec, d, min_free=0)
        assert c3.start({1, 2, 3})

        class _Bad:
            def write(self, data):
                raise OSError(28, "No space left on device")

            def close(self):
                pass
        good, c3._mf = c3._mf, _Bad()
        unit(c3, 4, 1)
        assert c3.err and len(c3._pending) == 1 and c3._torn
        c3._mf = good
        unit(c3, 5, 1)
        c3.finish(True)
        assert sorted(e["u"] for e in FF.read_manifest(d)) == [1, 2, 3, 4, 5]
        assert all(os.path.exists(d + "/" + nm) for nm in ("precious.jsonl.gz", "notes.tmp", "other.st"))
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("[C1~C10] OK  다시 나누기·중지→재개 — 겹침·빠짐 없음, 처음 조건 유지, 임시 파일 없음, 끊긴 장부·저장 오류 기록 유지")


# ---------------------------------------------------------------- D
def check_d_skip_discards_found() -> None:
    d = tempfile.mkdtemp(prefix="iu210d_")
    old_flush = FF.FLUSH_ITEMS
    try:
        # D1 단위 쓰기: 폴더(블록)를 버리면 센 수를 빼고, 이미 파일에 적은 줄도 닫을 때 걸러 낸다
        os.makedirs(d + "/w")
        spec = dict(_spec(["*.locked", "!Readme.txt"]), dir=d + "/w", min_free=0)
        w = FF.UnitWriter(spec, "u1", "/r/unit")
        st = os.stat(d).st_mode
        b1 = w.add(None, "/r/unit/keep", [("a.locked", 10, 1, 0, 0, st), ("!Readme.txt", 5, 1, 0, 1, st)])
        b2 = w.add(None, "/r/unit/drop", [("b.locked", 100, 1, 0, 0, st)])
        b2 = w.add(b2, "/r/unit/drop", [("c.locked", 100, 1, 0, 0, st)])
        assert b1 is not b2 and w.n == [3, 1] and w.b == [210, 5]
        w.cancel(b2)
        assert w.n == [1, 1] and w.b == [10, 5]
        res = w.close()
        assert res["n"] == [1, 1] and res["file"] == "u1.jsonl.gz.tmp" and res["err"] is None
        got = [(rel, nm) for rel, _i, nm, _s, _m, _u, _p, _t in FF.iter_part(os.path.join(d, "w", res["file"]))]
        assert got == [("keep", "a.locked"), ("keep", "!Readme.txt")], got
        assert sorted(os.listdir(d + "/w")) == ["u1.jsonl.gz.tmp"]      # 걸러 쓰던 임시 파일은 남지 않는다
        w.cancel(b2)                                                    # 두 번 버려도 한 번만 뺀다
        assert w.n == [1, 1]
        w0 = FF.UnitWriter(spec, "u2", "/r/unit")
        assert w0.close() is None and os.listdir(d + "/w") == ["u1.jsonl.gz.tmp"]               # 찾은 게 없으면 파일도 없다
        # D2 엔진: 목록을 읽던 거대 폴더를 건너뛰면 거기서 찾은 것은 목록에도 수에도 없다(한 폴더에서 많이 찾아 이미 적은 뒤에도)
        root, fdir = d + "/tree", d + "/found"
        for i in range(6):
            _mk("%s/t%02d/x/!Readme.txt" % (root, i), 4)
            _mk("%s/t%02d/x/k.locked" % (root, i), 4)
        big = root + "/big"
        for k in range(600):
            _mk("%s/f%04d.locked" % (big, k), 2)
        _mk(big + "/sub/!Readme.txt", 2)
        sp = _spec(["!Readme.txt", "*.locked"])
        FF.FLUSH_ITEMS = 40                       # 워커(fork)도 물려받는다 — 건너뛰기 전에 이미 여러 번 적게
        ctl = _Ctl()
        with _Slow(0.004, only=("big",)):
            threading.Timer(0.8, lambda: ctl.push(big)).start()
            r = pscan.parallel_scan(root, processes=4, skip_ctl=ctl, find={"spec": sp, "dir": fdir})
        assert [x["path"] for x in r["skipped"]] == [big], r["skipped"]
        exp = _walk(root, sp, skip=(big,))
        got = _got(fdir, root)
        assert got == exp and r["find"]["total"] == len(exp) == 12, (len(got), r["find"]["total"], len(exp))
        assert FF.rollup(fdir, root)["total"][0] == 12 and not _tmp_left(fdir)
        # D3 단위가 예외로 끝나면 쓰던 조각을 치운다(며칠 도는 스캔에서 실패한 단위의 임시 파일이 쌓이지 않게)
        os.makedirs(d + "/w3")
        real = pscan._scan_unit

        def boom(path, size_mode, per_file_work, threads, recursive, deadline, opts):
            fw = pscan._find_open(opts, path)
            fw.add(None, path, [("a.locked", 1, 1, 0, 0, st)])
            assert os.path.exists(d + "/w3/u5.jsonl.gz.tmp")
            raise RuntimeError("단위 실패")
        pscan._scan_unit = boom
        try:
            pscan.scan_subtree(root, opts={"find": dict(sp, dir=d + "/w3", min_free=0), "find_part": "u5"})
            raise AssertionError("예외가 삼켜졌다")
        except RuntimeError:
            pass
        finally:
            pscan._scan_unit = real
        assert os.listdir(d + "/w3") == [] and pscan._FIND_CUR[0] is None
    finally:
        FF.FLUSH_ITEMS = old_flush
        shutil.rmtree(d, ignore_errors=True)
    print("[D1~D3] OK  건너뛴 폴더에서 찾은 것은 버린다(이미 적은 줄 포함) · 예외로 끝난 단위의 조각은 치운다")


# ---------------------------------------------------------------- E
def check_e_read_side() -> None:
    d = tempfile.mkdtemp(prefix="iu210e_")
    try:
        root, fdir = d + "/tree", d + "/found"
        _tree_b(root)
        bad = os.path.join(os.fsencode(root), b"top2", b"bad\xff.locked")       # UTF-8 이 아닌 이름
        with open(bad, "wb") as fh:
            fh.write(b"zz")
        _mk(root + "/top3/=cmd.locked", 3)
        spec = _spec(["!Readme.txt", "*.locked", "#DECRYPT_FILES#.html", "@none"])
        exp = _walk(root, spec)
        r = pscan.parallel_scan(root, processes=4, find={"spec": spec, "dir": fdir})
        assert _got(fdir, root) == exp and os.fsdecode(bad) in exp                              # E1 이름을 잃지 않는다
        ro = FF.rollup(fdir, root)
        assert ro["total"][0] == len(exp) and ro["direct"][0] == 1
        assert sum(c["n"] for c in ro["children"]) + ro["direct"][0] == ro["total"][0]
        for ch in ro["children"]:                                                               # E2 묶음의 합 = 하위 합
            sub = FF.rollup(fdir, ch["path"])
            assert sub["total"][0] == ch["n"], (ch, sub["total"])
            for c2 in sub["children"]:
                assert FF.rollup(fdir, c2["path"])["total"][0] == c2["n"]
                assert c2["n"] == sum(1 for p in exp if p.startswith(c2["path"] + "/"))
        assert FF.rollup(fdir, root, 1)["total"][0] == sum(1 for v in exp.values() if v == 1)   # 이름별
        assert FF.rollup(fdir, root, 3)["total"][0] == 0
        rows, off = [], 0
        while True:                                                                             # E3 쪽을 이어 붙이면 전체
            pg = FF.list_found(fdir, root, None, off, 37)
            rows += pg
            off += len(pg)
            if len(pg) < 37:
                break
        assert len(rows) == len(exp) and len({(x["part"], x["line"]) for x in rows}) == len(exp)
        byline = {}
        for x in rows:                              # 줄 번호는 어느 읽기 방식으로도 같다(나중에 그 줄을 가리킬 수 있다)
            byline.setdefault(x["part"], {})[x["line"]] = x["name"]
        for part, want in byline.items():
            got_ = {i: FF.safe_text(nm) for _rel, i, nm, _s, _m, _u, _p, _t in FF.iter_part(os.path.join(fdir, part))}
            assert all(got_[i] == nm for i, nm in want.items()), part
        sub = root + "/top2/m1"
        assert len(FF.list_found(fdir, sub, None, 0, 1000)) == sum(1 for p in exp if p.startswith(sub + "/"))
        pg = FF.list_found(fdir, root, 2, 0, 1000)
        assert pg and all(x["pi"] == 2 for x in pg) and len(pg) == sum(1 for v in exp.values() if v == 2)
        json.dumps(rows).encode("utf-8")          # 화면으로 보낼 수 있다(UTF-8 이 아닌 이름은 바꿔서)
        csv = list(FF.iter_csv(fdir, root))
        assert len(csv) == len(exp) + 1 and csv[0].startswith("﻿경로,")                     # E4 CSV
        "".join(csv).encode("utf-8")
        assert FF.csv_cell("=1+1") == "'=1+1" and FF.csv_cell("@x") == "'@x" and FF.csv_cell('a,"b"') == '"a,""b"""'
        assert FF.csv_cell("-x") == "'-x" and FF.csv_cell("+x") == "'+x" and FF.csv_cell("/p/=x") == "/p/=x"
        # E8 화면 요청 하나가 읽는 시간에 상한이 있다 — 넘으면 '일부만'으로 답한다(장부만 보는 위쪽 폴더는 상관없다)
        deep = root + "/top2/m1"
        full = FF.rollup(fdir, deep)
        assert full["partial"] is False and full["total"][0] == sum(1 for p in exp if p.startswith(deep + "/"))
        FF._ROLL_CACHE.clear()
        part_ = FF.rollup(fdir, deep, None, budget=0)
        assert part_["partial"] is True and part_["total"][0] <= full["total"][0]
        FF._ROLL_CACHE.clear()
        assert FF.rollup(fdir, root, None, budget=0)["partial"] is False
        info = {}
        short = FF.list_found(fdir, deep, None, 0, 1000, budget=0, info=info)
        assert info.get("timeout") is True and len(short) < full["total"][0]
        info = {}
        assert len(FF.list_found(fdir, deep, None, 0, 1000, info=info)) == full["total"][0] and not info
        # E9 하위 폴더가 아주 많으면 찾은 수가 많은 순으로 앞쪽만 싣고 나머지는 합쳐 알린다(합계는 그대로)
        FF._ROLL_CACHE.clear()
        whole = FF.rollup(fdir, root)
        old_rows, old_kids = FF.MAX_CHILD_ROWS, FF.MAX_KIDS
        try:
            FF.MAX_CHILD_ROWS = 2
            FF._ROLL_CACHE.clear()
            cut = FF.rollup(fdir, root)
            assert len(cut["children"]) == 2 and cut["total"] == whole["total"] and cut["rest"][2] == len(whole["children"]) - 2
            assert cut["rest"][0] == sum(c["n"] for c in whole["children"][2:]) and cut["children"] == whole["children"][:2]
            FF.MAX_KIDS = 3
            FF._ROLL_CACHE.clear()
            cap = FF.rollup(fdir, root)
            assert cap["total"] == whole["total"] and cap["rest"][2] == -1 and cap["rest"][0] > 0
        finally:
            FF.MAX_CHILD_ROWS, FF.MAX_KIDS = old_rows, old_kids
            FF._ROLL_CACHE.clear()
        # 저장 폴더 확인: 절대 경로만, 스캔 경로 안쪽은 안 된다
        assert FF.probe_dir("rel/x")["ok"] is False and FF.probe_dir("")["ok"] is False
        assert FF.probe_dir(root + "/in", [root])["ok"] is False and not os.path.exists(root + "/in")
        ok = FF.probe_dir(d + "/newdir/x")
        assert ok["ok"] and ok["free_bytes"] > 0 and os.listdir(d + "/newdir/x") == []          # E5
        # 장부의 조각 이름은 그 폴더 안의 우리 파일만 읽는다(다른 경로를 가리키게 고쳐도 읽지 않는다)
        with open(os.path.join(fdir, FF.MANIFEST), "ab") as fh:
            fh.write((json.dumps({"u": 99999, "p": root + "/zz", "t": root + "/zz", "r": True,
                                  "f": "../../etc/passwd", "n": [5, 0, 0, 0], "b": [1, 0, 0, 0]}) + "\n").encode())
        assert not any(e["p"].endswith("/zz") for e in FF.read_manifest(fdir))                  # E6
        # 스캔 기록을 지울 때: 우리 파일만 지우고, 다른 파일이 있으면 폴더는 남긴다. 우리 폴더가 아니면 건드리지 않는다
        other = d + "/other"
        os.makedirs(other)
        _mk(other + "/keep.txt")
        assert FF.remove_run_dir(other) is False and os.path.exists(other + "/keep.txt")
        _mk(fdir + "/note.txt")
        assert FF.remove_run_dir(fdir) is False and os.listdir(fdir) == ["note.txt"]
        os.unlink(fdir + "/note.txt")
        pscan.parallel_scan(root, processes=2, find={"spec": spec, "dir": fdir})
        assert FF.remove_run_dir(fdir) is True and not os.path.exists(fdir)                     # E7
        assert r["find"]["dir"] == fdir
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("[E1~E9] OK  읽기 — 묶음 합·쪽 넘김·이름별·CSV(수식 칸 막기)·비 UTF-8 이름·저장 폴더 확인·정리·시간 상한·줄 수 상한")


# ---------------------------------------------------------------- F
def check_f_server() -> None:
    d = tempfile.mkdtemp(prefix="iu210f_")
    root = d + "/tree"
    for a in range(5):
        for b in range(6):
            dd = "%s/top%d/s%d" % (root, a, b)
            for k in range(10):
                _mk("%s/f%d.dat" % (dd, k), 1)
            _mk(dd + "/!Readme.txt", 5)
            if b % 2 == 0:
                _mk(dd + "/x%d.locked" % b, 9)
    for a in range(60):
        dd = "%s/big/d%02d" % (root, a)
        for k in range(50):
            _mk("%s/f%d.dat" % (dd, k), 1)
        _mk(dd + "/!Readme.txt", 5)
    _mk(root + "/!Readme.txt", 2)
    exp_n = 5 * 6 + 5 * 3 + 60 + 1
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

    def wait(sid, states=("done", "paused", "error"), t=120):
        end = time.time() + t
        row = None
        while time.time() < end:
            row = [s for s in get("/api/scans")["scans"] if s["id"] == sid][0]
            if row["status"] in states and sid not in get("/api/scans")["running"]:
                return row
            time.sleep(0.2)
        raise AssertionError("시간 초과: %s" % (row and row["status"]))

    try:
        # F1 잘못된 이름 → 400 + 사유(스캔은 시작하지 않는다)
        st, j = post("/api/scan/start", {"path": root, "engine": "pscan", "find": {"patterns": ["a/b"]}})
        assert st == 400 and "/" in j["reason"], (st, j)
        st, j = post("/api/scan/start", {"path": root, "engine": "pscan", "find": {"patterns": ["*"]}})
        assert st == 400 and get("/api/scans")["scans"] == [], (st, j)
        st, j = post("/api/scan/start", {"path": root, "engine": "pscan", "find": "x"})
        assert st == 400, (st, j)
        # F2 화면에서 직접 고른 찾기 + 꼼꼼하게(threads) → 빠른 병렬 스캔으로 바꾸고 알린다
        st, j = post("/api/scan/start", {"path": root, "engine": "threads",
                                         "find": {"patterns": ["!Readme.txt", "*.locked"]}})
        assert st == 200 and j["engine"] == "pscan" and j["find_note"], j
        assert j["find"]["dir"].startswith(os.path.join(d, "data", "found") + os.sep), j["find"]
        sid, fdir = j["scan_id"], j["find"]["dir"]
        assert os.path.basename(fdir).startswith("%04d_" % sid)                 # 스캔마다 따로
        row = wait(sid)
        assert row["status"] == "done" and row["find_total"] == exp_n, (row["status"], row.get("find_total"))
        assert "opt_find" not in row and "find_stats" not in row                # 목록 행은 가볍게(수만)
        r0 = [r for r in get("/api/scans")["overall"]["roots"] if r["scan_id"] == sid][0]
        assert r0["find"]["total"] == exp_n and r0["find"]["complete"] is True and r0["find"]["n"] == [exp_n - 15, 15]
        assert r0["find"]["patterns"] == ["!Readme.txt", "*.locked"] and r0["find"]["dir"] == fdir   # F3 단일 소스
        # F4 조회 API
        s = get("/api/find/summary?scan=%d" % sid)
        assert s["find"]["total"] == exp_n and s["running"] is False and s["root_path"] == root
        assert get("/api/find/summary")["scan_id"] == sid
        fs = get("/api/find/scans")["scans"]
        assert [x["scan_id"] for x in fs] == [sid] and fs[0]["total"] == exp_n
        tr = get("/api/find/tree?scan=%d" % sid)
        assert tr["total"][0] == exp_n and tr["direct"][0] == 1 and tr["parent"] is None
        assert tr["partial"] is False and tr["rest"] == [0, 0, 0]
        assert {c["name"]: c["n"] for c in tr["children"]} == dict({"big": 60}, **{"top%d" % i: 9 for i in range(5)})
        tr2 = get("/api/find/tree?scan=%d&path=%s&pi=1" % (sid, urllib.parse.quote(root + "/top1")))
        assert tr2["total"][0] == 3 and tr2["parent"] == root, tr2
        l1 = get("/api/find/list?scan=%d&limit=50" % sid)
        l2 = get("/api/find/list?scan=%d&limit=500&offset=50" % sid)
        assert len(l1["rows"]) == 50 and l1["more"] is True and len(l2["rows"]) == exp_n - 50 and l2["more"] is False
        assert l1["timeout"] is False
        assert len({(r["part"], r["line"]) for r in l1["rows"] + l2["rows"]}) == exp_n
        for bad_q, code in (("scan=%d&path=/etc" % sid, 400),
                            ("scan=%d&path=%s" % (sid, urllib.parse.quote(root + "/../../etc")), 400),   # .. 로 빠져나가기
                            ("scan=%d&path=%s" % (sid, urllib.parse.quote(root + "/top1/../top2")), 400),
                            ("scan=abc", 400), ("scan=999999", 404)):
            try:
                get("/api/find/tree?" + bad_q)
                raise AssertionError("받으면 안 되는 요청을 받았다: " + bad_q)
            except urllib.error.HTTPError as e:
                assert e.code == code, (bad_q, e.code)
        assert get("/api/find/tree?scan=%d&path=%s" % (sid, urllib.parse.quote(root + "/top1/")))["total"][0] == 9
        sm = get("/api/status?scan=%d" % sid)["scan_meta"]       # 상태 응답(1.5초마다)에 조건·통계 원문을 싣지 않는다
        assert "opt_find" not in sm and "find_stats" not in sm and sm["find_total"] == exp_n, sorted(sm)[:5]
        csv = get("/api/find/export?scan=%d" % sid, raw=True).decode("utf-8").strip().split("\r\n")
        assert len(csv) == exp_n + 1 and csv[0].startswith("﻿경로,"), len(csv)
        # F5 찾기를 안 한 스캔
        st, j = post("/api/scan/start", {"path": root, "engine": "pscan"})
        assert st == 200 and j["find"] is None and j["find_note"] is None, j
        row = wait(j["scan_id"])
        assert row["find_total"] is None and get("/api/find/summary?scan=%d" % j["scan_id"])["find"] is None
        try:                                                     # 찾기를 안 한 스캔의 내려받기는 빈 파일이 아니라 404
            get("/api/find/export?scan=%d" % j["scan_id"], raw=True)
            raise AssertionError("찾기를 안 한 스캔의 CSV 를 받았다")
        except urllib.error.HTTPError as e:
            assert e.code == 404
        r0 = [r for r in get("/api/scans")["overall"]["roots"] if r["scan_id"] == j["scan_id"]][0]
        assert r0["find"] is None
        # F6 설정: 검사·저장 폴더 확인(로그인 필요)·기본 이름 + '예약·포털·반복 스캔에서도 찾기'
        assert ctl.setup_op_password("test1234")["ok"]
        tok = ctl.unlock("test1234")["token"]
        st, j = post("/api/settings", {"find_patterns": ["a/b"]}, tok)
        assert st == 400 and j["reason"], (st, j)
        st, j = post("/api/settings", {"find_dir": "relative/dir"}, tok)
        assert st == 400, (st, j)
        for bad_set in ({"find_dir": 5}, {"find_case": "false"}, {"find_auto": "no"}, {"find_mode": "zzz"}):
            st, j = post("/api/settings", bad_set, tok)          # 잘못된 형식을 조용히 기본값으로 바꾸지 않는다
            assert st == 400 and j["reason"], (bad_set, st, j)
        st, j = post("/api/find/probe", {"dir": d + "/fx"})
        assert st == 401, st
        st, j = post("/api/find/probe", {"dir": d + "/fx"}, tok)
        assert st == 200 and j["ok"] and j["free_bytes"] > 0 and j["dir"] == d + "/fx", j
        st, j = post("/api/settings", {"find_patterns": ["*.locked"], "find_auto": True, "find_dir": d + "/fx"}, tok)
        assert st == 200 and j["settings"]["find_patterns"] == ["*.locked"], j.get("reason")
        sj = get("/api/settings")
        assert sj["server"]["find_base"] == d + "/fx" and sj["server"]["find_default"] == os.path.join(d, "data", "found")
        st, j = post("/api/scan/start", {"path": root, "engine": "pscan"})       # 지정 없이 시작(예약·포털과 같은 요청)
        assert st == 200 and j["find"]["spec"]["patterns"] == ["*.locked"] and j["find"]["dir"].startswith(d + "/fx/"), j
        auto_sid, auto_dir = j["scan_id"], j["find"]["dir"]
        assert wait(auto_sid)["find_total"] == 15
        st, j = post("/api/scan/start", {"path": root, "engine": "pscan", "find": False})   # 이번 스캔은 찾지 않음
        assert st == 200 and j["find"] is None
        wait(j["scan_id"])
        st, j = post("/api/scan/start", {"path": root, "engine": "threads"})     # 설정에서 온 찾기는 엔진을 바꾸지 않는다
        assert st == 200 and j["engine"] == "threads" and j["find"] is None and j["find_note"], j
        wait(j["scan_id"])
        # F7 저장 폴더가 스캔 경로 안쪽이면 거절(직접 고른 찾기) / 설정에서 온 찾기면 찾기만 건너뛰고 스캔은 한다
        st, j = post("/api/settings", {"find_dir": root + "/inside"}, tok)
        assert st == 200 and "안쪽" in j["note"], j.get("note")    # 저장은 받되 알린다(다른 경로 스캔에는 쓸 수 있다)
        st, j = post("/api/scan/start", {"path": root, "engine": "pscan", "find": {"patterns": ["x"]}})
        assert st == 400 and "안쪽" in j["reason"], j
        st, j = post("/api/scan/start", {"path": root, "engine": "pscan"})
        assert st == 200 and j["find"] is None and "안쪽" in j["find_note"], j
        wait(j["scan_id"])
        # 오토튜닝: 측정에 시간을 쓰기 전에 저장 폴더부터 확인한다(예전엔 측정을 다 하고 스캔 없이 조용히 끝났다)
        st, j = post("/api/autotune/start", {"path": root, "find": {"patterns": ["x"]}})
        assert st == 400 and "안쪽" in (j.get("error") or ""), (st, j)
        # 자동 반복의 다음 회차: 저장 폴더 문제로 반복을 끊지 않는다 — 찾기만 건너뛰고, 조건은 그 다음 회차에도 남긴다
        r = ctl.start_scan(root, engine="pscan", auto_restart=True, find={"patterns": ["!Readme.txt"]},
                           find_soft=True, confirm_outside=True)
        assert r["ok"] and r["find"] is None and "안쪽" in r["find_note"], r
        assert ctl._auto_restart[r["scan_id"]]["find"]["patterns"] == ["!Readme.txt"]
        ctl.stop_scan(r["scan_id"])
        wait(r["scan_id"], ("paused", "done", "error"))
        shutil.rmtree(root + "/inside", ignore_errors=True)
        post("/api/settings", {"find_dir": d + "/fx", "find_auto": False}, tok)
        # F8 중지 → 재개: 같은 폴더·같은 조건으로 이어서, 겹침 없음
        with _Slow(0.003):
            st, j = post("/api/scan/start", {"path": root, "engine": "pscan",
                                             "find": {"patterns": ["!Readme.txt", "*.locked"]}})
            assert st == 200, j
            sid2, fdir2 = j["scan_id"], j["find"]["dir"]
            time.sleep(1.5)
            live = [r for r in get("/api/scans")["overall"]["roots"] if r["scan_id"] == sid2][0]
            assert live["find"] is not None and live["find"]["complete"] is False      # 진행 중에도 요약이 실린다
            st, j = post("/api/scan/stop", {"scan_id": sid2})
            assert st == 200, j
            row = wait(sid2, ("paused", "done"))
        assert row["status"] == "paused", row["status"]
        part = get("/api/find/summary?scan=%d" % sid2)["find"]
        assert part["total"] < exp_n and part["complete"] is False, part
        st, j = post("/api/scan/resume", {"scan_id": sid2})
        assert st == 200, j
        row = wait(sid2, ("done", "error"))
        fin = get("/api/find/summary?scan=%d" % sid2)["find"]
        assert row["status"] == "done" and fin["total"] == exp_n and fin["complete"] is True and fin["dir"] == fdir2, fin
        assert len(_got(fdir2, root)) == exp_n
        # F9 스캔 기록을 지우면 그 스캔의 찾은 목록도 지운다(다른 스캔 것은 그대로)
        assert os.path.isdir(auto_dir)
        st, j = post("/api/scan/delete", {"scan_id": auto_sid}, tok)
        assert st == 200 and j["ok"], j
        assert not os.path.exists(auto_dir) and os.path.isdir(fdir2) and os.path.isdir(fdir)
        # F10 자동 반복: 직접 고른 조건은 다음 회차에도 그대로, 설정에서 온 것은 다음에도 설정을 다시 읽는다(None)
        r = ctl.start_scan(root, engine="pscan", auto_restart=True, find={"patterns": ["!Readme.txt"]},
                           confirm_outside=True)
        assert r["ok"] and ctl._auto_restart[r["scan_id"]]["find"]["patterns"] == ["!Readme.txt"]
        ctl.stop_scan(r["scan_id"])
        wait(r["scan_id"], ("paused", "done", "error"))
        r = ctl.start_scan(root, engine="pscan", auto_restart=True, confirm_outside=True)
        assert r["ok"] and ctl._auto_restart[r["scan_id"]]["find"] is None
        ctl.stop_scan(r["scan_id"])
        wait(r["scan_id"], ("paused", "done", "error"))
        r = ctl.start_scan(root, engine="pscan", auto_restart=True, find=False, confirm_outside=True)
        assert r["ok"] and ctl._auto_restart[r["scan_id"]]["find"] is False
        ctl.stop_scan(r["scan_id"])
        wait(r["scan_id"], ("paused", "done", "error"))
        # F11 오토튜닝으로 시작해도 찾을 이름을 먼저 검사한다(측정에 시간을 쓰기 전에)
        st, j = post("/api/autotune/start", {"path": root, "find": {"patterns": ["a/b"]}})
        assert st == 400 and "/" in (j.get("error") or ""), (st, j)
    finally:
        httpd.shutdown()
        httpd.server_close()
        shutil.rmtree(d, ignore_errors=True)
    print("[F1~F11] OK  서버 — 검사·엔진 전환 알림·조회 API(잘못된 인자 거절)·설정의 기본 이름·중지→재개·삭제 시 목록도·자동 반복·오토튜닝")


# ---------------------------------------------------------------- G
def check_g_settings_ui_package() -> None:
    s = ST.sanitize({})
    assert s["find_patterns"] == [] and s["find_case"] is True and s["find_mode"] == "exact"
    assert s["find_dir"] == "" and s["find_auto"] is False                                      # G1 기본값: 찾지 않는다
    for k in ("find_patterns", "find_case", "find_mode", "find_dir", "find_auto"):
        assert k in ST.EDITABLE_KEYS, k
    s = ST.sanitize({"find_patterns": ["ok", "a/b"], "find_mode": "zzz", "find_dir": "rel", "find_auto": "yes",
                     "find_case": 0})
    assert s["find_patterns"] == [] and s["find_mode"] == "exact" and s["find_dir"] == "" and s["find_auto"] is False
    s = ST.sanitize({"find_patterns": " !Readme.txt \n*.locked", "find_mode": "contains", "find_dir": "/a/b/../c",
                     "find_auto": True, "find_case": False})
    assert s["find_patterns"] == ["!Readme.txt", "*.locked"] and s["find_mode"] == "contains"
    assert s["find_dir"] == "/a/c" and s["find_auto"] is True and s["find_case"] is False       # G2 정리
    # 관리 DB: 열이 생기고, 요약(find_info)이 단일 소스
    d = tempfile.mkdtemp(prefix="iu210g_")
    try:
        M.init_manager(d)
        c = DB.connect(M.manager_db_path(d))
        cols = {r[1] for r in c.execute("PRAGMA table_info(scans)")}
        c.close()
        assert {"opt_find", "find_stats"} <= cols                                               # G3
    finally:
        shutil.rmtree(d, ignore_errors=True)
    assert M.find_info({}) is None and M.find_info({"opt_find": "{}"}) is None
    assert M.find_info({"opt_find": json.dumps({"spec": {"patterns": []}, "dir": "/x"})}) is None
    fi = M.find_info({"opt_find": json.dumps({"spec": {"patterns": ["a", "b"]}, "dir": "/x"})})
    assert fi["n"] == [0, 0] and fi["total"] == 0 and fi["complete"] is False and fi["dir"] == "/x"
    fi = M.find_info({"opt_find": json.dumps({"spec": {"patterns": ["a", "b"], "case": False}, "dir": "/x"}),
                      "find_stats": json.dumps({"n": [3, 4], "bytes": 70, "parts": 2, "complete": True, "lost": 2})})
    assert fi["n"] == [3, 4] and fi["total"] == 7 and fi["bytes"] == 70 and fi["complete"] and fi["case"] is False
    assert fi["lost"] == 2
    fi = M.find_info({"opt_find": json.dumps({"spec": {"patterns": ["a", "b"]}, "dir": "/x"}),
                      "find_stats": json.dumps({"n": [3], "complete": True})})      # 길이가 안 맞는 값은 쓰지 않는다
    assert fi["n"] == [0, 0]                                                                    # G4
    assert "/api/find/probe" in SV.OP_PROTECTED_POSTS
    # 화면
    h = _read("dashboard.html")
    for needle in ('class="navbtn" data-group="explore" data-view="found"', 'id="view-found"', 'id="foundScanSlot"',
                   'id="scanFind"', 'id="findNames"', 'id="findCase" checked', 'id="findMode"', 'id="findEngineNote"',
                   'id="setFindNames"', 'id="setFindDir"', 'id="setFindAuto"', 'id="setFindDirCheck"',
                   'found: "explore"', "function findSpec()", "function foundLoad(", "foundTick();",
                   'name === "analysis" || name === "report" || name === "found"', "${findRunLine(r)}",
                   "/api/find/export?", "find_patterns:", "find_auto:",
                   "const ended = !!(_fd.sum && _fd.sum.running && !s.running);", "if (changed || grew || ended)",
                   "${t.partial ?", "${l.timeout ?", "${f.lost ?", "j.find_note", "j.note ?"):
        assert needle in h, needle                                                              # G5
    assert h.count("find: findSpec()") == 2           # 바로 시작 + 오토튜닝 뒤 시작 — 둘 다 같은 조건을 보낸다
    assert h.count('id="scanSelectCard"') == 1        # 스캔 선택기는 하나(화면마다 복제하지 않는다)
    js = _read("i18n_en.js")
    for k in ('"찾은 파일"', '"파일 이름 찾기"', '"대소문자 구분"'):
        assert k in js, k                                                                       # G6
    assert "findfiles.py" in pkgfiles.shipped_files()                                           # G7 배포 파일에 포함
    src = _read("findfiles.py")
    assert ":=" not in src and "dataclass" not in src and "from __future__" not in src          # 파이썬 3.6 문법
    print("[G1~G7] OK  설정 기본값·정리, 관리 DB 열·요약 단일 소스, 화면·영문 사전·패키지")


SECTIONS = [check_a_matcher, check_b_engine, check_c_spill_stop_resume, check_d_skip_discards_found,
            check_e_read_side, check_f_server, check_g_settings_ui_package]


def main() -> int:
    for fn in SECTIONS:
        fn()
    print("모든 테스트 통과 ✅")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
