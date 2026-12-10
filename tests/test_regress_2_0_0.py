"""2.0.0 회귀 테스트 — 분산 마운트(같은 저장소를 다른 노드로 마운트한 경로들에 스캔을 나눈다).

  A. mounts.py(단일 소스): 입력 정리·검사, 같은 폴더 확인(same_dir), 스캔 루트에 대응하는 경로 찾기(equivalents —
     마운트 지점이든 같은 폴더든), 엉뚱한 저장소·없는 경로는 사유와 함께 제외, 응답 없는 마운트는 제한 시간 뒤 제외.
  B. 엔진(pscan): 마운트 1개와 여러 개의 합계가 같다(하드링크·제외 규칙 포함), 확인 안 된 마운트는 쓰지 않는다,
     경로는 모두 스캔 루트 기준, 마운트별 처리 합 = 전체.
  C. 장애: 마운트가 단위 루트를 못 읽거나 전송 오류(EIO 등)가 나면 기본 경로로 다시 훑어 합계가 같고, 3번 확인되면
     (다시 확인해도 안 되면) 그 마운트를 쓰지 않는다. 중지 순간 도착한 실패 값은 '완료'로 저장하지 않는다.
  D. 하드링크 키: 마운트마다 장치 번호가 달라도 같은 파일이면 한 번만 센다(dev_alias).
  E. 중지 → 재개: 합계가 같고 마운트별 처리량이 이어진다(pscan_units.mount, 스키마 16).
  F. 서버: 설정 검사·정리, 이번 스캔에 쓸 수(pick_mounts), 시작 결과·기록(opt_mounts·mount_stats), threads 는 쓰지 않음,
     /api/mounts/check 는 로그인 필요.
  G. CLI·화면.
  H. 다시 나누기(롱테일 분할): 일이 끝난 프로세스가 생기면 아직 도는 단위의 안 연 하위 폴더를 나눠 받고, 나뉜 단위도
     오래 돌면 또 나뉜다. 기다리는 시간 기본 2초(예전 20초 — 그동안 프로세스가 놀았다), 단위가 많아지면 늘어난다.
직접 실행: python3 tests/test_regress_2_0_0.py
"""

import errno
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
HERE = os.path.join(REPO, "isilon_usage")

from isilon_usage import mounts as MM, pscan, server as SV, manager as M, db as DB, settings as ST  # noqa: E402
from isilon_usage import SCHEMA_VERSION, __version__  # noqa: E402


def _read(name):
    with open(os.path.join(HERE, name), encoding="utf-8") as fh:
        return fh.read()


def _store(d, tops=10, subs=5, files=8):
    """d/store/proj 아래 트리 + 서로 다른 1단계 폴더에 걸친 하드링크 → (스캔 루트, 마운트 4개, 엉뚱한 폴더)."""
    root = os.path.join(d, "store", "proj")
    for a in range(tops):
        for b in range(subs):
            p = os.path.join(root, "t%02d" % a, "s%d" % b)
            os.makedirs(p)
            for f in range(files):
                with open(os.path.join(p, "f%d" % f), "w") as fh:
                    fh.write("x" * (10 + a + f))
    for i in range(12):
        src = os.path.join(root, "t00", "s0", "big%d" % i)
        with open(src, "w") as fh:
            fh.write("y" * 4000)
        os.link(src, os.path.join(root, "t%02d" % (1 + i % (tops - 1)), "s%d" % min(1, subs - 1), "lnk%d" % i))
    with open(os.path.join(root, "rootfile"), "w") as fh:
        fh.write("r" * 77)
    ms = []
    for i in range(1, 5):                      # '마운트' = 저장소를 가리키는 다른 이름(마운트 지점 수준)
        m = os.path.join(d, "n%d" % i)
        os.symlink(os.path.join(d, "store"), m)
        ms.append(m)
    other = os.path.join(d, "other")           # 다른 저장소(같은 이름의 폴더가 있어도 같은 폴더가 아니다)
    os.makedirs(os.path.join(other, "proj", "t00"))
    return root, ms, other


def _tot(r):
    """마운트 수와 무관해야 하는 값 — 합계와 1단계 폴더별 파일·폴더 수(하드링크 용량이 어느 폴더 몫인지는 끝난 순서에 따른다)."""
    return (r["total_bytes"], r["total_files"], r["total_dirs"], r["error_count"], r["excluded_dirs"],
            sorted((t["path"], t["files"], t["dirs"]) for t in r["per_top"]))


class _Slow:
    """os.scandir 에 지연을 넣어 NAS 왕복을 흉내 낸다(fork 로 뜬 워커도 물려받는다)."""

    def __init__(self, lat):
        self.lat, self.real = lat, os.scandir

    def __enter__(self):
        lat, real = self.lat, self.real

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
                return next(self._it)

            def close(self):
                self._it.close()
        os.scandir = lambda p=".": _It(p)
        return self

    def __exit__(self, *a):
        os.scandir = self.real


def check_a_mounts_module() -> None:
    assert MM.normalize(" /mnt/n1/ \n\n#x\n/mnt/n2\n/mnt/n1") == ["/mnt/n1", "/mnt/n2"]                # A1
    assert MM.normalize(["/a\n/b", 3, "/a"]) == ["/a", "/b"] and MM.normalize(7) == []
    assert MM.validate(["/mnt/n1"]) is None and MM.validate(None) is None
    for bad in (["rel/x"], ["/"], 5, ["/a", 3], ["/x"] * 1 + ["/m%d" % i for i in range(MM.MAX_MOUNTS)]):
        assert MM.validate(bad), bad                                                                    # A2
    d = tempfile.mkdtemp(prefix="iu20a_")
    try:
        root, ms, other = _store(d, tops=3, subs=2, files=2)
        assert MM.same_dir(root, os.path.join(ms[0], "proj")) == (True, "")                             # A3
        ok, why = MM.same_dir(root, os.path.join(other, "proj"))
        assert not ok and "다른 폴더" in why, why
        assert not MM.same_dir(root, os.path.join(d, "nope"))[0]
        assert not MM.same_dir(os.path.join(root, "rootfile"), root)[0]                                 # 폴더가 아님
        eq = MM.equivalents(root, ms + [other, os.path.join(d, "nope"), ms[0]])
        assert [e["mount"] for e in eq["use"]] == ms, eq                                                # A4 마운트 지점 수준
        assert all(e["path"] == os.path.join(e["mount"], "proj") for e in eq["use"])
        assert {x["mount"]: x["reason"] for x in eq["dropped"]} == {
            other: "이 마운트 안에서 같은 폴더를 찾지 못함", os.path.join(d, "nope"): "마운트 경로가 없거나 폴더가 아님"}, eq["dropped"]
        assert eq["distinct"] == 1 and eq["use"][1]["same_conn_as"] == ms[0]                             # 같은 장치 = 같은 연결
        ex = MM.equivalents(root, [os.path.join(ms[1], "proj")])                                        # A5 같은 폴더를 직접 줘도
        assert [e["path"] for e in ex["use"]] == [os.path.join(ms[1], "proj")]
        lim = MM.equivalents(root, ms, limit=2)                                                         # A6 사용할 수
        assert [e["mount"] for e in lim["use"]] == ms[:2] and len(lim["dropped"]) == 2
        assert MM.equivalents(root, ms, limit=0)["use"] == [] and MM.equivalents(root, [])["use"] == []
        assert MM.nested_mounts(root) == []
        # A7 응답 없는 마운트 — 제한 시간 뒤 '응답 없음'으로 빠지고, 다른 마운트 확인은 그대로
        real = MM.same_dir
        MM.same_dir = lambda a, b, sample=MM.SAMPLE: (time.sleep(30) if "/n2/" in b + "/" else None) or real(a, b, sample)
        try:
            t0 = time.time()
            hung = MM.equivalents(root, ms[:3], timeout=0.6)
            assert time.time() - t0 < 5, time.time() - t0
            assert [e["mount"] for e in hung["use"]] == [ms[0], ms[2]], hung
            assert hung["dropped"][0]["mount"] == ms[1] and "응답 없음" in hung["dropped"][0]["reason"]
            pm = MM.probe_many(root, [os.path.join(ms[0], "proj"), os.path.join(ms[1], "proj")], timeout=0.6)
            assert pm[0][0] is True and pm[1][0] is False and "응답 없음" in pm[1][1], pm
            # 멈춘 확인이 살아 있는 동안은 같은 마운트에 새 스레드를 띄우지 않는다(확인할 때마다 쌓이지 않게)
            n0 = sum(1 for t in threading.enumerate() if t.name == "mount-probe")
            t0 = time.time()
            again = MM.equivalents(root, [ms[1]], timeout=5.0)
            assert time.time() - t0 < 2 and "응답 없음" in again["dropped"][0]["reason"], (time.time() - t0, again)
            assert sum(1 for t in threading.enumerate() if t.name == "mount-probe") == n0
            # 확인 함수의 예외는 '응답 없음'이 아니라 오류로 알린다
            MM.same_dir = lambda a, b, sample=MM.SAMPLE: (_ for _ in ()).throw(RuntimeError("boom")) if "/n3/" in b + "/" else real(a, b, sample)
            er = MM.equivalents(root, [ms[2]], timeout=2.0)
            assert er["use"] == [] and "확인 중 오류" in er["dropped"][0]["reason"], er
        finally:
            MM.same_dir = real
        # A8 스냅샷 안의 경로는 번호가 같아 보여도 쓰지 않는다
        sn = MM.equivalents(root, ["/ifs/.snapshot/daily/data"])
        assert sn["use"] == [] and "스냅샷" in sn["dropped"][0]["reason"], sn
        assert "스냅샷" in MM.probe_many(root, [os.path.join(d, ".snapshot", "x")])[0][1]
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("[A1~A8] OK  mounts — 정리·검사·같은 폴더 확인·대응 경로 찾기·사용할 수·응답 없는 마운트 제한 시간(스레드 재사용)·스냅샷 거부")


def check_b_engine_same_totals() -> None:
    d = tempfile.mkdtemp(prefix="iu20b_")
    try:
        root, ms, other = _store(d)
        nps = [os.path.join(m, "proj") for m in ms]
        one = pscan.parallel_scan(root, processes=4, size_mode="apparent")
        multi = pscan.parallel_scan(root, processes=4, size_mode="apparent", node_mounts=nps)
        assert _tot(one) == _tot(multi), (_tot(one)[:5], _tot(multi)[:5])                               # B1 합계 동일
        assert one["hardlink_cross_unit_bytes"] == multi["hardlink_cross_unit_bytes"] > 0               # 하드링크 한 번만
        assert all(t["path"].startswith(root + "/") for t in multi["per_top"])                          # B2 경로는 루트 기준
        st = multi["mounts"]
        assert [m["path"] for m in st] == nps and sum(1 for m in st if m["units"]) >= 2, st             # B3 실제로 나눠 훑음
        assert sum(m["files"] for m in st) + multi["primary"]["files"] + 1 == multi["total_files"]      # 마운트별 합 + 루트 파일 1
        assert multi["primary"]["units"] == 0 and multi["mount_failovers"] == 0 and multi["mounts_dropped"] == []
        assert one["mounts"] == [] and one["primary"]["units"] > 0                                      # 분산을 안 쓰면 전부 기본 경로
        # B4 확인되지 않은 마운트는 엔진이 쓰지 않는다(다른 저장소를 주면 다른 트리를 세게 된다)
        bad = pscan.parallel_scan(root, processes=4, size_mode="apparent",
                                  node_mounts=[os.path.join(other, "proj"), nps[0], nps[0]])
        assert _tot(bad) == _tot(one)
        assert [x["path"] for x in bad["mounts_dropped"]] == [os.path.join(other, "proj")], bad["mounts_dropped"]
        assert [m["path"] for m in bad["mounts"]] == [nps[0]]                                           # 같은 경로는 한 번만
        # B5 제외 규칙(절대 경로·이름)·스레드판도 마운트 수와 무관
        rules = [os.path.join(root, "t03"), "s4"]
        for tpp in (1, 4):
            a = pscan.parallel_scan(root, processes=3, size_mode="apparent", exclude=rules, threads_per_proc=tpp)
            b = pscan.parallel_scan(root, processes=3, size_mode="apparent", exclude=rules, threads_per_proc=tpp,
                                    node_mounts=nps[:3])
            assert _tot(a) == _tot(b) and a["excluded_dirs"] > 0, (tpp, _tot(a)[:5], _tot(b)[:5])
            assert sorted(b["excluded_paths"]) == sorted(a["excluded_paths"])                           # 제외 기록도 루트 기준
        # B6 진행 보고의 현재 경로도 루트 기준(마운트 경로가 화면·기록에 새지 않는다) — 단위가 길어야 도는 중 보고가 잡힌다
        big = os.path.join(d, "store", "big")
        for a in range(4):
            for b in range(800):
                os.makedirs(os.path.join(big, "u%d" % a, "d%03d" % b))
        bnp = [os.path.join(m, "big") for m in ms[:2]]
        seen = []
        with _Slow(0.002):
            br = pscan.parallel_scan(big, processes=1, size_mode="apparent", node_mounts=bnp, spill_secs=0,
                                     on_progress=lambda p: seen.extend(w["dir"] for w in p["workers"]) or
                                     seen.append(("M", [m["path"] for m in p["mounts"]])))
        assert br["total_dirs"] == 1 + 4 * 801 and sum(m["units"] for m in br["mounts"]) == 4, br["mounts"]
        dirs = [x for x in seen if isinstance(x, str)]
        assert dirs and all(x == big or x.startswith(big + "/") for x in dirs), [x for x in dirs if not x.startswith(big)][:3]
        assert any(isinstance(x, tuple) and x[1] == bnp for x in seen)
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("[B1~B6] OK  엔진 — 마운트 1개=여러 개 합계·하드링크·경로는 루트 기준·실제 분산·확인 안 된 마운트 제외·제외 규칙")


def check_c_failover() -> None:
    assert pscan._mount_trouble(OSError(errno.EIO, "x")) and pscan._mount_trouble(OSError(errno.ETIMEDOUT, "x"))
    assert not pscan._mount_trouble(OSError(errno.EACCES, "x")) and not pscan._mount_trouble(OSError(errno.ENOENT, "x"))
    assert not pscan._mount_trouble(OSError(errno.ESTALE, "x")) and not pscan._mount_trouble(ValueError("x"))
    d = tempfile.mkdtemp(prefix="iu20c_")
    orig, real_probe, real_scandir = pscan._remap, MM.probe_many, os.scandir
    try:
        root, ms, _ = _store(d)
        nps = [os.path.join(m, "proj") for m in ms]
        one = pscan.parallel_scan(root, processes=4, size_mode="apparent")
        brk = nps[1]                                # 확인은 통과했지만 스캔 중 읽지 못하게 된 마운트
        pscan._remap = lambda child, r, nm: ("/nonexistent/zz" + child) if nm == brk else orig(child, r, nm)
        # 빼기 전에 다시 확인해도 안 되는 마운트(진짜 끊김) → 3번 확인 뒤 뺀다
        MM.probe_many = lambda r, ps, timeout=MM.PROBE_TIMEOUT: ([(False, "응답 없음", None)] if list(ps) == [brk]
                                                                 else real_probe(r, ps, timeout))
        fo = pscan.parallel_scan(root, processes=4, size_mode="apparent", node_mounts=nps)
        assert _tot(fo) == _tot(one), (_tot(fo)[:5], _tot(one)[:5])                                    # C1 합계 동일(오류 수도)
        bm = [m for m in fo["mounts"] if m["path"] == brk][0]
        assert bm["units"] == 0 and bm["dead"] and "쓰지 않음" in bm["dead"], bm                        # C2 그 마운트는 빠짐
        assert fo["mount_failovers"] >= 3 and fo["primary"]["units"] == fo["mount_failovers"], fo["primary"]
        assert all(m["dead"] is None and m["units"] > 0 for m in fo["mounts"] if m["path"] != brk)
        # 다시 확인하면 멀쩡한 마운트(잠깐 끊김)는 바로 버리지 않는다 — 합계는 그대로
        MM.probe_many = real_probe
        rv = pscan.parallel_scan(root, processes=4, size_mode="apparent", node_mounts=nps)
        assert _tot(rv) == _tot(one) and rv["mount_failovers"] >= 3, rv["mount_failovers"]              # C2b
        pscan._remap = orig
        # C3 기본 경로로도 못 읽는 폴더(권한 등)는 마운트 탓이 아니다 — 마운트를 빼지 않고 오류로 센다
        gone = os.path.join(root, "t05")
        real_sub = pscan.scan_subtree
        pscan.scan_subtree = _gone_subtree                # 어느 경로로든 t05 단위 루트는 읽기 실패
        try:
            g = pscan.parallel_scan(root, processes=1, size_mode="apparent", node_mounts=nps[:2])
        finally:
            pscan.scan_subtree = real_sub
        assert all(m["dead"] is None for m in g["mounts"]) and g["mount_failovers"] == 0, g["mounts"]
        assert g["error_count"] >= 1 and gone in [t["path"] for t in g["per_top"]]
        # C4 단위 '안쪽'에서 전송 오류(EIO)가 난 마운트 — 그 단위의 작은 값을 받아들이지 않고 기본 경로로 다시(합계 동일)
        bad_mount = nps[2].rstrip("/") + "/"

        def _eio_scandir(p="."):
            if str(p).startswith(bad_mount) and os.path.basename(str(p)) == "s2":     # 단위 루트가 아닌 하위 폴더
                raise OSError(errno.EIO, "Input/output error")
            return real_scandir(p)
        os.scandir = _eio_scandir
        try:
            r = pscan.scan_subtree(os.path.join(nps[2], "t01"), "apparent")
            assert r[10] is True and r[4] >= 1, r[:5]                       # 루트는 읽혔지만 '마운트 문제' 표시
            assert pscan.scan_subtree(os.path.join(nps[2], "t01"), "apparent", 0, 4)[10] is True
            assert pscan.scan_subtree(os.path.join(nps[0], "t01"), "apparent")[10] is False
            e = pscan.parallel_scan(root, processes=4, size_mode="apparent", node_mounts=nps)
        finally:
            os.scandir = real_scandir
        assert _tot(e) == _tot(one) and e["error_count"] == 0 and e["mount_failovers"] >= 1, (_tot(e)[:5], e["mount_failovers"])
        # C5 중지 순간 도착한 '마운트 실패' 값은 완료로 저장하지 않는다 — 재개하면 그 폴더를 다시 훑어 합계가 같다
        db = os.path.join(d, "stop.db")
        DB.init_db(db)
        ck = {"db": db, "run_id": 1}
        ev = threading.Event()
        pscan._remap = lambda child, r, nm: "/nonexistent/zz" + child       # 모든 마운트가 읽기 실패
        MM.probe_many = lambda r, ps, timeout=MM.PROBE_TIMEOUT: ([(True, "", None)] if len(list(ps)) == 1
                                                                 else real_probe(r, ps, timeout))
        with _Slow(0.02):
            s1 = pscan.parallel_scan(root, processes=4, size_mode="apparent", node_mounts=nps, checkpoint=ck,
                                     stop_event=ev, spill_secs=0, on_progress=lambda p: ev.set())
        pscan._remap, MM.probe_many = orig, real_probe
        assert s1["stopped"], s1["units"]
        c = DB.connect(db)
        zero_done = c.execute("SELECT COUNT(*) FROM pscan_units WHERE state='done' AND files=0 AND dirs<=1 AND errors>0").fetchone()[0]
        c.close()
        assert zero_done == 0, zero_done                                    # 빈 값이 '완료'로 남지 않았다
        s2 = pscan.parallel_scan(root, processes=4, size_mode="apparent", node_mounts=nps, checkpoint=ck, spill_secs=0)
        assert s2["resumed"] and _tot(s2) == _tot(one), (_tot(s2)[:5], _tot(one)[:5])
    finally:
        pscan._remap, MM.probe_many, os.scandir = orig, real_probe, real_scandir
        shutil.rmtree(d, ignore_errors=True)
    print("[C1~C5] OK  장애 — 못 읽은 단위는 기본 경로로 다시(합계 동일)·다시 확인해도 안 되면 제외·안쪽 전송 오류·중지 순간 값 미저장")


_REAL_SUBTREE = pscan.scan_subtree


def _gone_subtree(path, *a, **k):
    """t05 단위는 어느 마운트로 가든 루트를 읽지 못한 것처럼 돌려준다(권한 없음 흉내) — 모듈 수준(피클 가능)."""
    if os.path.basename(path.rstrip("/")) == "t05":
        return (path, 0, 0, 1, 1, {}, [], 0.0, 0, [], True)
    return _REAL_SUBTREE(path, *a, **k)


class _St:
    def __init__(self, dev, ino, nlink=2):
        self.st_dev, self.st_ino, self.st_nlink = dev, ino, nlink


def check_d_hardlink_dev_alias() -> None:
    plain = pscan._HardLinks()
    assert plain.bytes_for(_St(5, 100), 10) == 10 and plain.bytes_for(_St(9, 100), 10) == 10            # 별칭 없으면 다른 파일
    al = pscan._HardLinks({9: 5})
    assert al.bytes_for(_St(5, 100), 10) == 10 and al.bytes_for(_St(9, 100), 10) == 0                   # D1 같은 파일
    assert list(al.open().keys()) == [] and list(pscan._HardLinks({9: 5}).seen.keys()) == []
    h = pscan._HardLinks({9: 5})
    h.bytes_for(_St(9, 7, nlink=3), 4)
    assert list(h.open().keys()) == [(5, 7)]                                                            # D2 키는 기본 경로의 장치 번호
    d = tempfile.mkdtemp(prefix="iu20d_")
    try:
        os.makedirs(os.path.join(d, "u", "x"))
        os.makedirs(os.path.join(d, "v"))
        src = os.path.join(d, "u", "x", "a")
        with open(src, "w") as fh:
            fh.write("z" * 100)
        os.link(src, os.path.join(d, "v", "b"))
        dev = os.stat(src).st_dev
        for th in (1, 4):                                   # D3 직렬·스레드·얕은 단위 모두 별칭을 쓴다
            r = pscan.scan_subtree(os.path.join(d, "u"), "apparent", 0, th, True, 0.0, {"dev_alias": {dev: 777}})
            assert list(r[5].keys()) == [(777, os.stat(src).st_ino)], (th, r[5])
        r = pscan.scan_subtree(os.path.join(d, "v"), "apparent", 0, 1, False, 0.0, {"dev_alias": {dev: 777}})
        assert list(r[5].keys()) == [(777, os.stat(src).st_ino)] and r[10] is False
        assert pscan.scan_subtree(os.path.join(d, "nope"), "apparent")[10] is True                      # D4 단위 루트를 못 읽음
        assert pscan.scan_subtree(os.path.join(d, "nope"), "apparent", 0, 4)[10] is True
        assert pscan.scan_subtree(os.path.join(d, "nope"), "apparent", 0, 1, False)[10] is True
    finally:
        shutil.rmtree(d, ignore_errors=True)
    src_ = _read("pscan.py")
    assert 'o["dev_alias"] = dev_alias' in src_ and "dev_alias[_dev] = _rdev" in src_
    print("[D1~D4] OK  하드링크 — 마운트마다 장치 번호가 달라도 같은 파일은 한 번(dev_alias)·단위 루트 실패 표시")


def check_e_stop_resume() -> None:
    assert SCHEMA_VERSION >= 16
    d = tempfile.mkdtemp(prefix="iu20e_")
    try:
        root, ms, _ = _store(d, tops=14, subs=6, files=6)
        nps = [os.path.join(m, "proj") for m in ms[:3]]
        plain = pscan.parallel_scan(root, processes=3, size_mode="apparent")
        db = os.path.join(d, "s.db")
        DB.init_db(db)
        ck = {"db": db, "run_id": 1}
        ev = threading.Event()
        with _Slow(0.01):
            r1 = pscan.parallel_scan(root, processes=3, size_mode="apparent", node_mounts=nps, checkpoint=ck,
                                     stop_event=ev, spill_secs=0,
                                     on_progress=lambda p: ev.set() if p["done"] >= 6 else None)
        assert r1["stopped"] and 0 < sum(m["units"] for m in r1["mounts"]) < 14, r1["mounts"]
        c = DB.connect(db)
        got = {r[0] for r in c.execute("SELECT DISTINCT mount FROM pscan_units WHERE state='done'")}
        c.close()
        assert got and got <= set(nps), got                                                             # E1 단위마다 마운트 기록
        r2 = pscan.parallel_scan(root, processes=3, size_mode="apparent", node_mounts=nps, checkpoint=ck, spill_secs=0)
        assert r2["resumed"] and not r2["stopped"] and _tot(r2) == _tot(plain), (_tot(r2)[:5], _tot(plain)[:5])   # E2
        assert sum(m["units"] for m in r2["mounts"]) + r2["primary"]["units"] == r2["units"], (r2["mounts"], r2["units"])  # E3 이어짐
        assert sum(m["files"] for m in r2["mounts"]) + 1 == r2["total_files"]
        # E4 재개를 마운트 없이 하면 이전 몫은 '재개 전'으로 남는다(합계는 그대로)
        DB.init_db(os.path.join(d, "t.db"))
        ck2 = {"db": os.path.join(d, "t.db"), "run_id": 1}
        ev2 = threading.Event()
        with _Slow(0.01):
            pscan.parallel_scan(root, processes=3, size_mode="apparent", node_mounts=nps, checkpoint=ck2,
                                stop_event=ev2, spill_secs=0, on_progress=lambda p: ev2.set() if p["done"] >= 6 else None)
        r3 = pscan.parallel_scan(root, processes=3, size_mode="apparent", checkpoint=ck2, spill_secs=0)
        assert _tot(r3) == _tot(plain) and r3["mounts"] and all(m.get("prior") for m in r3["mounts"]), r3["mounts"]
        assert r3["primary"]["units"] > 0
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("[E1~E4] OK  중지→재개 — 합계 동일·단위마다 마운트 기록(스키마 16)·마운트별 처리량 이어짐")


def check_f_server() -> None:
    assert ST.sanitize({"node_mounts": "/mnt/n1\nrel\n/\n/mnt/n2"})["node_mounts"] == ["/mnt/n1", "/mnt/n2"]   # F1
    assert ST.sanitize({"node_mounts": 5})["node_mounts"] == [] and ST.DEFAULTS["node_mounts"] == []
    d = tempfile.mkdtemp(prefix="iu20f_")
    try:
        root, ms, other = _store(d)
        ctl = SV.ScanController(os.path.join(d, "edge"))
        bad = ctl.update_settings({"node_mounts": ["rel/x"]})
        assert not bad["ok"] and "전체 경로" in bad["reason"], bad                                        # F2 저장 전 검사
        assert ctl.update_settings({"node_mounts": ms + [other]})["ok"]
        reg = ms + [other]
        assert ctl.pick_mounts(None) == reg and ctl.pick_mounts("") == reg and ctl.pick_mounts(True) == reg     # F3
        assert ctl.pick_mounts(0) == [] and ctl.pick_mounts(False) == [] and ctl.pick_mounts([]) == []
        assert ctl.pick_mounts(2) == ms[:2] and ctl.pick_mounts("3") == ms[:3] and ctl.pick_mounts(99) == reg
        assert ctl.pick_mounts([ms[2], "/etc", ms[0]]) == [ms[0], ms[2]]                                 # 등록된 것만
        assert ctl.pick_mounts(float("nan")) == [] and ctl.pick_mounts(-3) == []

        def wait():
            t = time.time()
            while ctl.running_ids() and time.time() - t < 90:
                time.sleep(0.1)
        a = ctl.start_scan(root, engine="pscan", size_mode="apparent", mounts=0)
        wait()
        b = ctl.start_scan(root, engine="pscan", size_mode="apparent")
        wait()
        c = ctl.start_scan(root, engine="pscan", size_mode="apparent", mounts=2)
        wait()
        t = ctl.start_scan(root, engine="threads", size_mode="apparent")
        wait()
        assert a["mounts"] is None and a["mounts_note"] is None                                         # F4 시작 결과
        assert b["mounts"]["use"] == ms and [x["mount"] for x in b["mounts"]["dropped"]] == [other], b["mounts"]
        assert c["mounts"]["use"] == ms[:2] and c["mounts"]["dropped"] == []
        assert t["mounts"] is None and "빠른 병렬 스캔에서만" in t["mounts_note"], t                       # threads 는 쓰지 않음
        mc = DB.connect(M.manager_db_path(os.path.join(d, "edge")))
        try:
            rows = {r["id"]: dict(r) for r in mc.execute("SELECT * FROM scans")}
            tot = {(rows[x["scan_id"]]["total_files"], rows[x["scan_id"]]["scanned_bytes"]) for x in (a, b, c, t)}
            assert len(tot) == 1, tot                                                                   # F5 네 스캔 합계 동일
            assert rows[a["scan_id"]]["mount_stats"] is None and json.loads(rows[a["scan_id"]]["opt_mounts"]) == []
            sb = json.loads(rows[b["scan_id"]]["mount_stats"])
            assert [m["mount"] for m in sb["mounts"]] == ms and sb["registered"] == 5 and sb["failovers"] == 0   # F6 기록
            assert [x["mount"] for x in sb["dropped"]] == [other] and sb["primary"]["units"] == 0
            assert sum(m["files"] for m in sb["mounts"]) + 1 == rows[b["scan_id"]]["total_files"]
            assert json.loads(rows[b["scan_id"]]["opt_mounts"]) == reg and json.loads(rows[c["scan_id"]]["opt_mounts"]) == ms[:2]
            assert rows[t["scan_id"]]["mount_stats"] is None
        finally:
            mc.close()
        # 개요(roots)에는 마운트별 처리량이 객체로 실린다(홈 진행 카드)
        mc = DB.connect(M.manager_db_path(os.path.join(d, "edge")))
        try:
            M.update_scan(mc, t["scan_id"], mount_stats=json.dumps({"mounts": [{"mount": "/m", "units": 1}]}))
            mc.commit()
            assert M.overall_capacity(mc)["roots"][0]["mount_stats"]["mounts"][0]["mount"] == "/m"
        finally:
            mc.close()
    finally:
        shutil.rmtree(d, ignore_errors=True)
    src = _read("server.py")
    assert "resume=_ck, exclude=r_excl, mounts=r_mounts" in src and 'mounts=ar_cfg.get("mounts")' in src   # F7 재개·반복도 같은 목록
    assert "r_mounts = [m_ for m_ in r_mounts if m_ in _reg]" in src                  # 그 사이 설정에서 뺀 마운트는 재개에 쓰지 않는다
    rows = SV._slim_scan_rows([{"id": 1, "mount_stats": json.dumps({"mounts": [{"mount": "/a"}, None, {"mount": "/b"}]})},
                               {"id": 2, "mount_stats": None}, {"id": 3, "mount_stats": "{bad"}])
    assert [(r["id"], r["mount_count"], "mount_stats" in r) for r in rows] == [(1, 2, False), (2, 0, False), (3, 0, False)]
    assert '"/api/mounts/check",' in src
    # F8 /api/mounts/check — 로그인(설정 권한) 필요, 로그인하면 결과
    d = tempfile.mkdtemp(prefix="iu20f8_")
    try:
        root, ms, other = _store(d, tops=2, subs=1, files=1)
        httpd = SV.serve(os.path.join(d, "data"), host="127.0.0.1", port=0, enable_scan=True)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        base = "http://127.0.0.1:%d" % httpd.server_address[1]

        def post(path, body, tok=None):
            h = {"Content-Type": "application/json", "X-Requested-With": "isilon-usage"}
            if tok:
                h["X-Op-Token"] = tok
            try:
                r = urllib.request.urlopen(urllib.request.Request(base + path, data=json.dumps(body).encode(), headers=h))
                return r.status, json.loads(r.read().decode())
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read().decode())
        try:
            code, j = post("/api/mounts/check", {"path": root, "mounts": ms})
            assert code == 401 and j.get("need_setup"), (code, j)
            tok = post("/api/op-setup", {"password": "pw-123456"})[1]["token"]
            code, j = post("/api/mounts/check", {"path": root, "mounts": ms + [other]}, tok)
            assert code == 200 and j["ok"] and [e["mount"] for e in j["use"]] == ms and len(j["dropped"]) == 1, j
            assert post("/api/mounts/check", {"path": "", "mounts": ms}, tok)[0] == 400
            assert post("/api/mounts/check", {"path": root, "mounts": ["rel"]}, tok)[0] == 400
            assert post("/api/mounts/check", {"path": os.path.join(d, "nope"), "mounts": ms}, tok)[0] == 400

            def get(path):
                return json.loads(urllib.request.urlopen(base + path).read().decode())
            st = get("/api/settings")["settings"]
            code, j = post("/api/settings", dict(st, node_mounts=ms), tok)
            assert code == 200 and j["ok"], j
            code, j = post("/api/scan/start", {"path": root, "engine": "pscan", "size_mode": "apparent", "mounts": 3})
            assert code == 200 and j["mounts"]["use"] == ms[:3], j
            sid = j["scan_id"]
            ctl = httpd.RequestHandlerClass.controller
            t0 = time.time()
            while ctl.running_ids() and time.time() - t0 < 60:
                time.sleep(0.1)
            sc = get("/api/scans")
            row = [x for x in sc["scans"] if x["id"] == sid][0]
            assert row["mount_count"] == 3 and "mount_stats" not in row, row                  # F9 목록에는 수만
            assert len(sc["overall"]["roots"][0]["mount_stats"]["mounts"]) == 3              # 최신 스캔은 개요에 값
            ms_ = get("/api/mountstats?scan=%d" % sid)
            assert ms_["ok"] and [m["mount"] for m in ms_["mount_stats"]["mounts"]] == ms[:3], ms_
            assert get("/api/mountstats?scan=99999")["mount_stats"] is None and get("/api/mountstats")["mount_stats"] is None
        finally:
            httpd.shutdown()
            httpd.server_close()
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("[F1~F9] OK  서버 — 설정 검사·정리, 사용할 수, 시작 결과·기록, threads 는 미사용, 재개·반복 전달, 확인 API 는 로그인 필요, 목록엔 수만")


def check_g_cli_ui() -> None:
    d = tempfile.mkdtemp(prefix="iu20g_")
    try:
        root, ms, other = _store(d, tops=6, subs=3, files=4)
        env = dict(os.environ, PYTHONPATH=REPO)

        def run(*args):
            return subprocess.run([sys.executable, "-m", "isilon_usage", "pscan", root, "--size-mode", "apparent"] + list(args),
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, cwd=d, universal_newlines=True)
        a = json.loads(run("--json").stdout)
        nm = []
        for m in ms[:3] + [other]:
            nm += ["--node-mount", m]
        r = run("--json", *nm)
        b = json.loads(r.stdout)
        assert (a["total_files"], a["total_bytes"], a["total_dirs"]) == (b["total_files"], b["total_bytes"], b["total_dirs"])   # G1
        assert len(b["mounts"]) == 3 and "쓰지 않습니다" in r.stderr and other in r.stderr, r.stderr          # 마운트 지점을 받아 확인
        t = run(*nm[:6])
        assert "분산 마운트 3개" in t.stdout and "분산 마운트별 처리" in t.stdout and "파일/초" in t.stdout, t.stdout   # G2
        rl = run("--node-mount", "rel/x")                  # 상대 경로도 받는다 — 없는 경로면 쓰지 않고 마운트 하나로 진행
        assert rl.returncode == 0 and "쓰지 않습니다" in rl.stderr, (rl.returncode, rl.stderr)
    finally:
        shutil.rmtree(d, ignore_errors=True)
    # G4 거대 디렉터리 측정 도구(tools/bench_flatdir.py) — 읽기 전용, 같은 폴더로 확인된 마운트만 사용
    d = tempfile.mkdtemp(prefix="iu20g4_")
    try:
        flat = os.path.join(d, "flat")
        os.makedirs(os.path.join(flat, "sub"))
        for i in range(900):
            with open(os.path.join(flat, "f%04d" % i), "w") as fh:
                fh.write("x")
        os.symlink(flat, os.path.join(d, "alias"))
        before = sorted(os.listdir(flat))
        tool = os.path.join(REPO, "tools", "bench_flatdir.py")

        def bench(*args):
            return subprocess.run([sys.executable, tool] + list(args), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  cwd=d, universal_newlines=True)
        r = bench(flat, "--processes", "3", "--seq", "100", "--sample", "500", "--chunk", "100", "--list-all",
                  "--mount", os.path.join(d, "alias"), "--mount", d)
        assert r.returncode == 0, r.stderr
        for t in ("① 이름만 읽기        : 901개", "② 지금 방식(차례로)  : 100개", "③ 나눠 훑기          : 500개",
                  "마운트 2개", "결과: 나눠 훑기는 지금 방식의", "전체 901개 예상"):
            assert t in r.stdout, (t, r.stdout)
        assert "쓰지 않습니다" in r.stderr and sorted(os.listdir(flat)) == before        # 다른 폴더는 제외·아무것도 안 바꿈
        assert bench(os.path.join(d, "nope")).returncode == 2
        small = bench(os.path.join(flat, "sub"))
        assert small.returncode == 0 and "잴 것이 없습니다" in small.stdout
    finally:
        shutil.rmtree(d, ignore_errors=True)
    dh, css, js = _read("dashboard.html"), _read("theme.css"), _read("i18n_en.js")
    for s in ('id="setNodeMounts"', 'id="setNodeMountsCheck"', 'id="optMounts"', 'id="mountCard"', "function mountStatsHtml(ms, running)",
              "function mountStatsOf(r)", "function fillOptMounts(n)", "mounts: optMountsValue(),", "${mountRunBox(r)}",
              '"/api/mounts/check"', "node_mounts: $(\"setNodeMounts\")", '"slowCard", "mountCard", "secTree"', "renderMountCard();",
              '"/api/mountstats?scan="', "r.mount_count ?"):
        assert s in dh, s                                                                               # G3 화면
    assert dh.count("mountStatsHtml(") >= 3                    # 정의 + 진행 카드 + 분석 카드(같은 표 — 단일 소스)
    assert ".mnttable" in css and ".mntbox" in css
    assert '"분산 마운트별 처리": ' in js
    assert __version__.split(".")[0] == "2"
    print("[G1~G4] OK  CLI(마운트 지점을 받아 확인·합계 동일·마운트별 출력)·거대 디렉터리 측정 도구·화면(설정·새 스캔·진행 카드·분석 카드)")


def check_h_respill() -> None:
    import inspect
    # H1 기본 대기 — 2.0.0 은 2초(예전 20초), 2.4.0 작업 분배는 0.1초(넘기는 워커가 멈추지 않고 가장 큰 것만 절반까지 넘겨
    # 단위가 덜 불어난다). 단위 수에 따라 늘리는 규칙은 그대로(코디네이터가 판단).
    assert inspect.signature(pscan.parallel_scan).parameters["spill_secs"].default == pscan.GIVE_MIN_SECS == 0.1
    assert 'age_min = opts["spill_secs"] * (1.0 + len(units) / 5000.0)' in _read("pscan.py")            # 단위 수에 따라 늘림
    d = tempfile.mkdtemp(prefix="iu20h_")
    try:
        root = os.path.join(d, "root")          # 1단계 40개(처음부터 더 깊이 나누지 않는 수) 중 A 만 무겁다
        for i in range(39):
            os.makedirs(os.path.join(root, "t%02d" % i, "x"))
        for i in range(30):
            os.makedirs(os.path.join(root, "A", "AB", "b%02d" % i))
        for k in ("AA1", "AA2"):
            for i in range(120):
                p = os.path.join(root, "A", "AA", k, "d%03d" % i)
                os.makedirs(p)
                with open(os.path.join(p, "f"), "w") as fh:
                    fh.write("x" * 7)
        plain = pscan.parallel_scan(root, processes=6, size_mode="apparent", spill_secs=0)
        db = os.path.join(d, "s.db")
        DB.init_db(db)
        with _Slow(0.02):                       # A 는 혼자 훑으면 약 5.5초
            t0 = time.time()
            r = pscan.parallel_scan(root, processes=6, size_mode="apparent", checkpoint={"db": db, "run_id": 1})
            took = time.time() - t0
        assert _tot(r) == _tot(plain), (_tot(r)[:5], _tot(plain)[:5])                                   # H2 합계 동일
        assert r["spilled_dirs"] > 5 and r["units"] > 45 and r["dist"]["moves"] > 0, (r["spilled_dirs"], r["units"])  # 실제로 나뉨
        c = DB.connect(db)
        paths = [os.path.relpath(DB.fs_text(x[0]), root) for x in c.execute("SELECT path FROM pscan_units")]
        c.close()
        deep = [p for p in paths if p.startswith("A/AA/") and p.count("/") >= 3]
        assert "A" in paths and deep, paths[:8]            # H3 A 의 단위가 나뉘고, 그 아래(AA 안쪽)도 다시 단위가 된다
        # (소요 시간은 단언하지 않는다 — 실행 환경에 따라 달라진다. 예전 기본 20초면 이 트리는 아예 나뉘지 않았다.)
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("[H1~H3] OK  다시 나누기(작업 분배) — 기본 0.1초·단위 수에 따라 증가, A 의 하위가 되풀이해 나뉨(합계 동일, %.1f초)" % took)


SECTIONS = [check_h_respill, check_a_mounts_module, check_b_engine_same_totals, check_c_failover, check_d_hardlink_dev_alias,
            check_e_stop_resume, check_f_server, check_g_cli_ui]


def main() -> int:
    for fn in SECTIONS:
        fn()
    print("모든 테스트 통과 ✅")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
