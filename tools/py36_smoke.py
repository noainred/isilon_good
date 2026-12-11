#!/usr/bin/env python3
"""지원 하한(Python 3.6)에서 실제로 돌려 보는 작은 확인 — CI 의 py36 작업이 실행한다.

테스트 파일(tests/)은 3.7+ 문법을 써서 3.6 에서 못 돈다. 그래서 '파이썬 판마다 동작이 다를 수 있는' 것만
여기서 3.6 문법으로 직접 돌린다. 압축해서 내려받기(2.8.0)의 포장 함수 — 표준 zipfile/gzip 이
되감을 수 없는 흐름에 쓰는 방식이 판마다 조금씩 다르다(3.6 은 끝 기록에 서명을 붙이지 않는다). 그리고 서버에 저장(2.9.0)
— 임시 이름으로 쓰고 제 이름으로 내놓는 길(새 파일로만 만들기 · 하드 링크 · 그만두기)을 실제 디스크에 써서 본다.
줄 수로 나눠 담기(2.10.0) — 경계 표시(빈 바이트의 하위 클래스)와 번호 붙인 이름으로 ZIP 하나에 담는 길도 여기서 돌린다.
회차로 나눠 지우기(2.11.0) — 서버 시각으로 시간대를 계산하는 길(time.localtime·mktime)과, 찾기→준비→회차 한도에서
멈춤→이어서 끝까지를 작은 트리에서 실제로 지워 본다.
제외할 이름 · 확장자별 합(2.12.0) — 제외가 든 조건으로 실제로 찾고, 스캔이 적은 확장자별 합과 예전 목록을 뒤에서 세는 길
(스레드·곁 파일)이 직접 센 값과 같은지 본다.
콘솔 삭제 전용 목록 · rmlist(2.13.0) — 내보낸 목록(그대로·gzip·나눈 ZIP·표)을 읽는 길(ZIP 안의 파일을 글 흐름으로 감싸
csv 로 읽기 등)과, 검증 → 긴급 중단 → 이어서 끝까지 지우기, 아스키 화면 그리기를 3.6 에서 실제로 돌린다.

직접 실행: python3 tools/py36_smoke.py
"""
import gzip
import io
import os
import shutil
import sys
import tempfile
import threading
import time
import zipfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from isilon_usage import findexport as fx  # noqa: E402
from isilon_usage import findsave as fs  # noqa: E402
from isilon_usage import finddelete as fd  # noqa: E402
from isilon_usage import findfiles as ff  # noqa: E402
from isilon_usage import findext as fe  # noqa: E402
from isilon_usage import pscan  # noqa: E402


def check_save(src, raw):
    """서버에 저장(2.9.0) — 쓴 내용이 그대로 · 실행 권한 없음 · 덮어쓰지 않음 · 그만두면 쓰던 파일이 남지 않는다."""
    d = tempfile.mkdtemp(prefix="iu36save_")
    try:
        out = os.path.join(d, "export", "0001_2026-12-11")
        sv = fs.Saver()

        def plan(chunks, pack=None):
            return {"name": "found_scan1.csv", "ctype": "text/csv", "pack": pack, "fmt": "csv", "head": b"",
                    "open": chunks if callable(chunks) else (lambda: iter(chunks))}

        def wait():
            end = time.time() + 30
            while time.time() < end:
                st = sv.status("/f/1")
                if st and st["state"] != "running":
                    return st
                time.sleep(0.01)
            raise AssertionError("저장이 끝나지 않음")

        made = []
        for pack, opener in ((None, lambda b: b), ("gz", gzip.decompress),
                             ("zip", lambda b: zipfile.ZipFile(io.BytesIO(b)).read("found_scan1.csv"))):
            r = sv.start(scan_id=1, found_dir="/f/1", what="list", plan=plan(src, pack), out_dir=out)
            assert r["ok"], r
            st = wait()
            assert st["state"] == "done" and st["gone"] is False, st
            with open(st["file"], "rb") as fh:
                assert opener(fh.read()) == raw, "저장한 내용(%s)" % pack
            assert os.stat(st["file"]).st_mode & 0o111 == 0, "실행 권한"
            made.append(st["file"])
        r = sv.start(scan_id=1, found_dir="/f/1", what="list", plan=plan(src), out_dir=out)     # 같은 초에 또 — 다른 이름
        assert r["ok"], r
        made.append(wait()["file"])
        assert len(set(made)) == 4 and sorted(os.listdir(out)) == sorted(os.path.basename(m) for m in made), os.listdir(out)

        gate = threading.Event()

        def slow():
            yield b"a" * 1000
            gate.wait(20)
            yield b"b" * 1000
        r = sv.start(scan_id=1, found_dir="/f/1", what="list", plan=plan(slow), out_dir=out)
        assert r["ok"], r
        end = time.time() + 10
        while time.time() < end and len(os.listdir(out)) == 4:
            time.sleep(0.01)
        assert len([n for n in os.listdir(out) if n.endswith(fs.PART_EXT)]) == 1, os.listdir(out)
        assert sv.start(scan_id=1, found_dir="/f/1", what="list", plan=plan(src), out_dir=out)["_status"] == 409
        assert sv.cancel(r["save"]["id"])["ok"]
        gate.set()
        assert wait()["state"] == "cancelled" and len(os.listdir(out)) == 4, os.listdir(out)
    finally:
        shutil.rmtree(d, ignore_errors=True)


def check_split():
    """줄 수로 나눠 담기(2.10.0) — 항목 N개마다 번호 붙인 파일로, 전부를 ZIP 하나에. 나눈 것을 이으면 그대로다."""
    assert isinstance(fx.NEXT, bytes) and not fx.NEXT and b"".join([b"a", fx.NEXT, b"b"]) == b"ab", "경계 표시"
    head = "\ufeffH,크기\r\n"
    rows = ["/mnt/nas01/p/파일%05d.log,%d\r\n" % (i, i) for i in range(2500)]
    chunks = list(fx.csv_chunks(iter([head] + rows), 1000))
    assert sum(1 for c in chunks if c is fx.NEXT) == 2, "경계 수"
    info = {}
    z = b"".join(fx.pack_zip(iter(chunks), "found_scan1.csv", head=head.encode("utf-8"), numbered=True, info=info))
    zf = zipfile.ZipFile(io.BytesIO(z))
    names = zf.namelist()
    assert names == ["found_scan1_0001.csv", "found_scan1_0002.csv", "found_scan1_0003.csv"] and zf.testzip() is None, names
    assert info == {"parts": 3}, info
    parts = [zf.read(n).decode("utf-8") for n in names]
    assert all(p.startswith(head) for p in parts), "파일마다 머리줄"
    assert [p.count("\r\n") - 1 for p in parts] == [1000, 1000, 500], "파일마다 줄 수"
    assert "".join(p[len(head):] for p in parts) == "".join(rows), "이은 내용"
    assert all(i.extract_version == 20 for i in zf.infolist()), "보통 형식(ZIP64 아님)"
    zf.close()
    try:                                # 파일 수 상한 — 넘으면 멈춘다
        b"".join(fx.pack_zip(iter(fx.csv_chunks(iter([head] + rows[:50]), 1)), "a.csv", numbered=True, max_parts=9))
        raise AssertionError("상한을 넘겼는데 멈추지 않음")
    except fx.TooManyParts:
        pass
    assert fx.split_arg("1000") == (1000, None) and fx.split_arg("1e3")[1] and fx.split_arg("")[0] == 0, "인자"
    assert fx.split_why(10 ** 6, True, 100) and fx.split_why(10 ** 6, True, 101) is None, "상한 사유"
    # 끝난 줄을 뺀 수(대부분 지운 목록의 남은 줄 내보내기) — 줄별 결과 파일의 바이트만 센다: 안 건드림 0 · 실패 4 · 확인 못 함 7 은 남은 줄
    units0, read0 = fx.ff._units_for, fx.fdel.read_status
    try:
        fx.ff._units_for = lambda d, p, pi: iter([({"f": "a", "n": [6, 4]}, True, 10), ({"f": "b", "n": [5]}, False, 5),
                                                  ({"f": "c", "n": [8]}, True, 3)])
        fx.fdel.read_status = lambda d, f: {"a": bytes([1, 2, 3, 6, 0, 4, 7]), "b": b"", "c": bytes([1] * 6)}[f]
        assert fx.split_left("/x", "/r", None) == (10 - 4) + 5 + 2, "끝난 줄을 뺀 수"
    finally:
        fx.ff._units_for, fx.fdel.read_status = units0, read0
    assert "끝난 줄을 빼고도" in fx.split_why(10 ** 6, False, 100, True), "뺀 수의 사유"
    # 계획대로 포장(내려받기·서버에 저장이 같이 쓰는 함수) — 디스크에 저장해도 같은 묶음
    d = tempfile.mkdtemp(prefix="iu36split_")
    try:
        plan = {"name": "found_scan1.csv", "ctype": "text/csv", "pack": "zip", "fmt": "csv", "head": head.encode("utf-8"),
                "lines": 1000, "open": lambda: fx.csv_chunks(iter([head] + rows), 1000)}
        sv = fs.Saver()
        r = sv.start(scan_id=1, found_dir=d, what="list", plan=plan, out_dir=os.path.join(d, "out"))
        assert r["ok"] and r["save"]["lines"] == 1000, r
        end = time.time() + 20
        while time.time() < end and sv.status(d)["state"] == "running":
            time.sleep(0.01)
        st = sv.status(d)
        assert st["state"] == "done" and st["parts"] == 3 and st["lines"] == 1000, st
        with zipfile.ZipFile(st["file"]) as zf:
            assert zf.namelist() == names and [zf.read(n).decode("utf-8") for n in names] == parts, "저장한 묶음"
    finally:
        shutil.rmtree(d, ignore_errors=True)


def check_node_scripts():
    """개수로 나눠 담기 · 노드별 지우기 스크립트(2.17.0) — 실제로 찾아서 K 조각으로 나누고, 조각을 sh 로 돌려 본다:
    찾은 파일만 지워지고, 경로가 틀리면 아무것도 하지 않고, 링크로 바뀐 폴더는 따라가지 않는다. 확인만(check)은 지우지 않고,
    다시 실행하면 앞에서 지운 줄은 건드리지 않고 ‘이미 지움’으로 센다."""
    import re
    import subprocess
    assert fx.part_sizes(10, 4) == [3, 3, 2, 2] and fx.part_sizes(2, 8) == [1, 1] and fx.part_sizes(0, 3) == [0]
    d = tempfile.mkdtemp(prefix="iu36node_")
    try:
        root, fdir, alias = d + "/mnt/nas/p", d + "/found", d + "/ifs/p"
        names = ["a.tmp", "it's.tmp", "sp ace.tmp", "$(touch PWNED).tmp", "-rf.tmp", "한글.tmp", "nl\nline.tmp"]
        for sub in ("x", "y", "z"):
            os.makedirs(root + "/" + sub)
            for nm in names:
                with open("%s/%s/%s" % (root, sub, nm), "wb") as fh:
                    fh.write(b"x")
            with open("%s/%s/keep.txt" % (root, sub), "wb") as fh:
                fh.write(b"k")
        os.makedirs(d + "/ifs")
        os.symlink(root, alias)                         # 다른 서버에서 보는 경로(같은 폴더)
        sp, err = ff.normalize_spec({"patterns": ["*.tmp"]})
        res = pscan.parallel_scan(root, processes=2, size_mode="apparent", find={"spec": sp, "dir": fdir})
        assert res["find"]["total"] == 21, res["find"]
        fi = dict(res["find"], dir=fdir, patterns=sp["patterns"])
        args = {"fmt": "sh", "compress": "zip", "parts": "4", "prefix": alias}
        plan, perr = fx.plan(1, root, fdir, fi, root, None, lambda k: args.get(k, ""))
        assert perr is None and plan["by_parts"] == 4 and plan["node"] is True, perr
        info = {}
        zf = zipfile.ZipFile(io.BytesIO(b"".join(fx.pack_plan(plan, info)[2])))
        assert info == {"parts": 4, "files": 4}, info
        assert sorted(zf.namelist()) == ["README.txt", "found_scan1_rm_0001.sh", "found_scan1_rm_0002.sh", "found_scan1_rm_0003.sh",
                                         "found_scan1_rm_0004.sh", "run_node.sh"], zf.namelist()
        un = d + "/scripts"
        zf.extractall(un)
        # 끝의 요약 → 끝 코드 · 다룬 줄 · 전체 줄 · 지움(확인만이면 ‘있음’) · 이미 지움 · 없음 · 건너뜀 · 지우지 못함
        done = re.compile(r"finished rc=(\d+): lines (\d+)/(\d+) (?:deleted|found) (\d+) already (\d+) missing (\d+) skipped (\d+) "
                          r"failed (\d+)")

        def run(script, *extra):
            r = subprocess.run(["sh", script] + list(extra), stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=d)
            return r.returncode, r.stdout.decode("utf-8", "replace"), r.stderr.decode("utf-8", "replace")
        # 스캔 뒤 폴더 하나가 밖을 가리키는 링크로 바뀌었다 — 그 폴더의 줄은 건너뛴다(밖의 파일은 그대로)
        os.makedirs(d + "/outside")
        for nm in names:
            with open(d + "/outside/" + nm, "wb") as fh:
                fh.write(b"o")
        shutil.rmtree(root + "/z")
        os.symlink(d + "/outside", root + "/z")
        def sweep(*extra):
            tot = [0, 0, 0]                             # 지움(있음) · 이미 지움 · 건너뜀
            for k in (1, 2, 3, 4):
                rc, out, err = run("%s/found_scan1_rm_%04d.sh" % (un, k), *extra)
                m = done.search(out)
                assert rc == 0 and m and m.group(1) == "0" and m.group(6) == "0" and m.group(8) == "0", (k, rc, out, err)
                assert (" check finished" in out) == bool(extra), out
                tot = [tot[0] + int(m.group(4)), tot[1] + int(m.group(5)), tot[2] + int(m.group(7))]
            return tot
        assert sweep("check") == [14, 0, 7]             # 확인만: 지우지 않는다 · 기록도 잠금도 남기지 않는다
        assert len(os.listdir(root + "/x")) == 8 and sorted(os.listdir(un)) == sorted(zf.namelist()), os.listdir(un)
        assert sweep() == [14, 0, 7]
        assert sorted(os.listdir(d + "/outside")) == sorted(names) and not os.path.exists(d + "/PWNED")
        assert os.listdir(root + "/x") == ["keep.txt"] and os.listdir(root + "/y") == ["keep.txt"]
        with open(root + "/x/a.tmp", "wb"):             # 다시 실행: 지운 줄은 건드리지 않는다(같은 이름으로 다시 생긴 파일도)
            pass
        assert sweep() == [0, 14, 7] and os.path.isfile(root + "/x/a.tmp")
        assert sweep("check") == [1, 13, 7]             # 지운 뒤의 확인만 = 검증: 디스크에서 본다(다시 생긴 하나는 ‘있음’)
        os.remove(root + "/x/a.tmp")
        assert sweep("check") == [0, 14, 7]
        # 경로가 없는 곳에서는 아무것도 하지 않는다 · STOP 이 있으면 시작하지 않는다 · 도우미는 번호로 조각을 고른다
        os.remove(alias)
        rc, out, err = run(un + "/found_scan1_rm_0001.sh")
        assert rc == 2 and out == "" and "no such folder" in err, (rc, out, err)
        os.symlink(root, alias)
        with open(un + "/STOP", "wb"):
            pass
        assert run(un + "/found_scan1_rm_0001.sh")[0] == 3
        os.remove(un + "/STOP")
        rc, out, err = run(un + "/run_node.sh", "2")
        assert rc == 0 and "running part 2" in out and os.path.isfile(un + "/found_scan1_rm_0002.log"), (rc, out, err)
        assert run(un + "/run_node.sh", "9")[0] == 0 and run(un + "/run_node.sh", "x")[0] == 64
        rc, out, err = run(un + "/run_node.sh", "2", "check")
        assert rc == 0 and "check only" in out and os.path.isfile(un + "/found_scan1_rm_0002.check.log"), (rc, out, err)
        hint = fx.prefix_hint("/mnt/nas/p/a", [{"device": "nas:/ifs/data", "mount": "/mnt/nas"}])
        assert hint and hint["prefix"] == "/ifs/data/p/a" and hint["ifs"] is True, hint
    finally:
        shutil.rmtree(d)


def check_rounds():
    """회차로 나눠 지우기(2.11.0) — 계획 정리·허용 시간대 계산, 그리고 실제로: 회차 한도에서 멈추고 이어서 끝까지."""
    pl, err = fd.normalize_plan({"win": "22:00-06:00", "per": 7, "rate": 500, "auto": True})
    assert err is None and pl == {"win": [1320, 360], "per": 7, "secs": None, "rate": 500, "auto": True}, (pl, err)
    assert fd.normalize_plan({"win": "22:00-22:00"})[0] is None
    t23 = time.mktime((2026, 3, 10, 23, 0, 0, 0, 0, -1))
    t12 = time.mktime((2026, 3, 10, 12, 0, 0, 0, 0, -1))
    assert fd.in_window(pl["win"], t23) is True and fd.in_window(pl["win"], t12) is False
    assert fd.next_open(pl["win"], t12) == time.mktime((2026, 3, 10, 22, 0, 0, 0, 0, -1))
    assert fd.next_close(pl["win"], t23) == time.mktime((2026, 3, 11, 6, 0, 0, 0, 0, -1))
    d = tempfile.mkdtemp(prefix="iu36rounds_")
    try:
        root, fdir = d + "/tree", d + "/found"
        for a in range(3):
            os.makedirs("%s/g%d" % (root, a))
            for k in range(6):
                with open("%s/g%d/n%d.tmp" % (root, a, k), "wb") as fh:
                    fh.write(b"xx")
            with open("%s/g%d/keep.dat" % (root, a), "wb") as fh:
                fh.write(b"k")
        spec, err = ff.normalize_spec({"patterns": ["*.tmp"]})
        assert err is None, err
        r = pscan.parallel_scan(root, processes=2, find={"spec": spec, "dir": fdir})
        assert r["find"]["ok"], r["find"]
        mgr = fd.Manager()

        def wait(states):
            end = time.time() + 60
            while time.time() < end:
                j = mgr.status(fdir)["job"]
                if j and j["state"] in states:
                    return j
                time.sleep(0.02)
            raise AssertionError("회차 시간 초과: %r" % (mgr.status(fdir)["job"],))

        def left():
            return sum(1 for _dp, _dn, fn in os.walk(root) for f in fn if f.endswith(".tmp"))

        res = mgr.prepare(scan_id=1, root=root, found_dir=fdir, path=root, workers=2)
        assert res["ok"], res
        j = wait(("ready", "empty", "error"))
        assert j["state"] == "ready" and j["count"] == 18, j
        res = mgr.start(j["id"], 18, plan=fd.normalize_plan({"per": 7})[0])
        assert res["ok"], res
        p = wait(("paused", "done", "error"))
        assert p["state"] == "paused" and p["hold"] == "round" and p["done"] == 7 and left() == 11, p
        res = mgr.resume(j["id"], found_dir=fdir, scan_id=1, root=root, plan=dict(fd.NO_PLAN))
        assert res["ok"], res
        p = wait(("paused", "done", "error"))
        assert p["state"] == "done" and p["deleted"] == 18 and p["round"] == 2 and left() == 0, p
        assert sum(1 for _dp, _dn, fn in os.walk(root) for f in fn if f == "keep.dat") == 3
        # 예전 작업이 지우지 못한 줄 — 회차로 나눠도 뒤 회차에서 다시 시도한다(첫 회차만이 아니라)
        for a in range(3):
            for k in range(6):
                with open("%s/g%d/n%d.tmp" % (root, a, k), "wb") as fh:
                    fh.write(b"xx")
        shutil.rmtree(fdir)
        r = pscan.parallel_scan(root, processes=2, find={"spec": spec, "dir": fdir})
        assert r["find"]["ok"], r["find"]
        for f, i, _d, _name, _sz, _mt, _uid, typ, _code in list(fd.scope_items(fdir, root, None, None)):
            if typ == "f":
                h = os.open(fd.status_path(fdir, f), os.O_RDWR | os.O_CREAT, 0o600)
                try:
                    os.pwrite(h, bytes((fd.FAILED,)), i)
                finally:
                    os.close(h)
        mgr = fd.Manager()
        res = mgr.prepare(scan_id=1, root=root, found_dir=fdir, path=root, workers=2)
        assert res["ok"], res
        j = wait(("ready", "empty", "error"))
        assert j["state"] == "ready" and j["count"] == 18, j
        assert mgr.start(j["id"], 18, plan=fd.normalize_plan({"per": 7})[0])["ok"]
        p = wait(("paused", "done", "error"))
        assert p["state"] == "paused" and p["done"] == 7 and left() == 11, p
        assert mgr.resume(j["id"], plan=fd.normalize_plan({"per": 7})[0])["ok"]
        p = wait(("paused", "done", "error"))
        assert p["state"] == "paused" and p["done"] == 14 and left() == 4, p
        assert mgr.resume(j["id"], plan=dict(fd.NO_PLAN))["ok"]
        p = wait(("paused", "done", "error"))
        assert p["state"] == "done" and p["deleted"] == 18 and p["failed"] == 0 and left() == 0, p
    finally:
        shutil.rmtree(d, ignore_errors=True)


def check_exclude_ext():
    """제외할 이름 · 확장자별 합(2.12.0) — 실제로 찾아서: 제외가 지켜지고, 확장자별 합(새 목록·예전 목록)이 직접 센 값과 같다."""
    import json
    d = tempfile.mkdtemp(prefix="iu36ext_")
    try:
        root, fdir = d + "/tree", d + "/found"
        names = ["a.log", "b.LOG", "c.dat", "d.tar.gz", "e.001", "noext", ".hidden", "f.JPG", "g.jpg", "Thumbs.db"]
        want, n = {}, 0
        for g in range(3):
            for sub in ("x", "y/z"):
                dd = "%s/g%d/%s" % (root, g, sub)
                os.makedirs(dd)
                for k, nm in enumerate(names):
                    with open(dd + "/" + nm, "wb") as fh:
                        fh.write(b"x" * (k + 1))
                    if nm.lower().endswith(".log") or nm.lower() == "thumbs.db":
                        continue
                    a = want.setdefault(ff.ext_of(nm), [0, 0])
                    a[0] += 1
                    a[1] += k + 1
                    n += 1
        assert sorted(want) == ["", "#", "dat", "gz", "jpg"], sorted(want)
        sp, err = ff.normalize_spec({"period": {"basis": "m", "start": 1}, "exclude": "*.log\nTHUMBS.DB"})
        assert err is None and sp["exclude"] == ["*.log", "THUMBS.DB"], (sp, err)
        assert ff.normalize_spec({"patterns": [], "exclude": ["*.log"]})[0] is None
        res = pscan.parallel_scan(root, processes=2, size_mode="apparent", find={"spec": sp, "dir": fdir})
        assert res["find"]["total"] == n and res["find"]["exclude"] == sp["exclude"], res["find"]
        r = fe.rollup(fdir, root)
        assert dict((x["ext"], [x["n"], x["b"]]) for x in r["rows"]) == want and r["total"][0] == n, r
        assert r["old"] is False and not os.path.exists(os.path.join(fdir, fe.SIDE))
        assert [x["kind"] for x in r["rows"] if x["ext"] == "jpg"] == ["image"]
        # 예전 목록(확장자별 합이 적혀 있지 않음) — 뒤에서 세어 곁 파일에 남긴다
        lines = [json.loads(x) for x in open(os.path.join(fdir, ff.MANIFEST), encoding="ascii")]
        with open(os.path.join(fdir, ff.MANIFEST), "w", encoding="ascii") as fh:
            for e in lines:
                e.pop("y", None)
                fh.write(json.dumps(e) + "\n")
        for nm in os.listdir(fdir):
            if nm.endswith(ff.PART_EXT):
                out = []
                with gzip.open(os.path.join(fdir, nm), "rb") as g:
                    for raw in g.read().split(b"\n"):
                        if raw[:1] == b"{":
                            h = json.loads(raw.decode("ascii"))
                            h.pop("y", None)
                            raw = json.dumps(h).encode("ascii")
                        out.append(raw)
                with gzip.open(os.path.join(fdir, nm), "wb") as g:
                    g.write(b"\n".join(out))
        fe._CACHE.clear()
        end = time.time() + 30
        while True:
            r = fe.rollup(fdir, root)
            if r["building"] is None or time.time() > end:
                break
            time.sleep(0.05)
        assert dict((x["ext"], [x["n"], x["b"]]) for x in r["rows"]) == want and r["old"] is True, r
        assert os.path.isfile(os.path.join(fdir, fe.SIDE))
        sub = root + "/g1/y"
        r = fe.rollup(fdir, sub)
        assert r["total"][0] == len(names) - 3 and r["counted"] == r["total"], r
    finally:
        fe.stop_all(2.0)
        shutil.rmtree(d, ignore_errors=True)


def check_rmlist():
    """콘솔 삭제 전용 목록과 rmlist(2.13.0) — 실제로 찾아 내보내고, 그 목록으로 검증·지우기(중간에 긴급 중단 → 이어 하기)."""
    import argparse
    import signal
    from isilon_usage import rmlist as rm
    from isilon_usage import rmlistui as ui
    d = tempfile.mkdtemp(prefix="iu36rm_")
    try:
        root, fdir, out = d + "/tree", d + "/found", d + "/exp"
        os.makedirs(out)
        names = [b"plain.log", "한글 이름.txt".encode("utf-8"), b"tab\there.dat", b"new\nline.log", b"back\\slash.bak", b"latin-\xe9.bin"]
        files = set()
        for g in range(6):
            dd = os.fsencode("%s/g%d/sub" % (root, g))
            os.makedirs(dd)
            for k in range(60):
                nm = names[k] if k < len(names) else b"f%03d.dat" % k
                with open(dd + b"/" + nm, "wb") as fh:
                    fh.write(b"x" * (k + 1))
                files.add(dd + b"/" + nm)
        sp, err = ff.normalize_spec({"period": {"basis": "m", "start": 1}})
        assert sp and not err, err
        pscan.parallel_scan(root, processes=2, size_mode="apparent", find={"spec": sp, "dir": fdir})

        def export(fmt, pack=None, every=0):
            if fmt == "csv":
                chunks, head = fx.csv_chunks(fx.iter_csv(fdir, root, root), every), fx.part_head("csv", fdir)
            else:
                chunks = fx.iter_bytes(fdir, root, root, fmt=fmt, every=every, title="t")
                head = fx.part_head(fmt, fdir, "t", {"root_out": root, "scope_out": root, "every": every})
            nm, _ct, ch = fx.pack(chunks, "found_scan1" + fx.SUFFIX[fmt], pack, head=head if pack == "zip" else b"", numbered=bool(every))
            with open(os.path.join(out, nm), "wb") as fh:
                for c in ch:
                    fh.write(c)
            return os.path.join(out, nm)

        def entries(path):
            _f, srcs = rm.expand([path])
            return srcs, [e for s in srcs for ch in rm.iter_chunks(s) for e in ch]
        # 읽기: 전용 목록(그대로·gzip·나눈 ZIP)과 표(나눈 ZIP — ZIP 안의 파일을 글 흐름으로 감싸 csv 로)
        for pack, every in ((None, 0), ("gz", 0), ("zip", 70)):
            srcs, ents = entries(export("rmlist", pack, every))
            assert {rm.untsv(e.split(b"\t", 3)[3]) for e in ents} == files and all(s["root"] == root for s in srcs), (pack, len(ents))
        srcs, ents = entries(export("csv", "zip", 70))
        assert len(ents) == len(files) and len(srcs) == -(-len(files) // 70) and all(len(e) >= 4 for e in ents)
        srcs, ents = entries(export("paths0", "gz"))
        assert set(ents) == files
        # 검증 → 지우기(100번째에서 긴급 중단) → 이어서 끝까지: 줄마다 한 번만 지운다
        p = argparse.ArgumentParser()
        rm.add_arguments(p)
        lst = export("rmlist", "zip", 70)
        args = p.parse_args([lst, "--workers", "3", "--lang", "ko"])
        sd = rm._state_dir(args)
        os.makedirs(sd)
        ui.set_lang("ko")
        ctx = rm._prepare(args, sd)
        assert ctx.root == root
        old = dict((s, signal.getsignal(s)) for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP))

        def run(mode, hook=None):
            eng = rm.Engine(sd, rm.make_job(ctx, mode))
            if hook:
                hook(eng)
            try:
                return eng.run(), eng
            finally:
                for s, h in old.items():
                    signal.signal(s, h)
        rc, _e = run("dry")
        assert rc == 0 and rm.read_json(sd + "/dry.json")["c"]["ok"] == len(files), rm.read_json(sd + "/dry.json")
        calls, box, lock, orig = [0], [], threading.Lock(), fd.unlink_one

        def counting(dfd, name):
            # (부른 횟수를 센다. 예전에는 (폴더 fd, 이름)을 열쇠로 세었는데, 폴더마다 같은 이름이 있고 fd 번호는 다시 쓰여
            #  열쇠가 겹쳤다 — 그러면 100번째를 늦게 알아채, 일꾼들이 도는 순서에 따라 이 검사가 가끔 실패했다)
            r = orig(dfd, name)
            with lock:
                calls[0] += 1
                if calls[0] == 100 and box:
                    box[0].why = "user"
                    box[0].stop.set()
            return r
        fd.unlink_one = counting
        try:
            rc, _e = run("del", box.append)
            rec = rm.read_json(sd + "/del.json")
            done = sum(rec["c"].values())
            assert rc == 3 and rec["status"] == "stopped" and 100 <= done <= 103, (rc, rec)
            assert rec["pos"] + sum(b - a for a, b in rec["ranges"]) == done
            del box[:]
            rc, _e = run("del")
        finally:
            fd.unlink_one = orig
        rec = rm.read_json(sd + "/del.json")
        assert rc == 0 and rec["status"] == "done" and rec["c"]["deleted"] == len(files) and rec["c"]["gone"] == 0, rec
        left = [os.path.join(dp, n) for dp, _d, ns in os.walk(os.fsencode(root)) for n in ns]
        assert not left, left[:3]
        # 화면: 한글·영어, 줄마다 제 폭
        v = rm.build_view(ctx)
        for lang in ("ko", "en"):
            ui.set_lang(lang)
            for lines in (ui.menu_lines(v, 96, 40), ui.monitor_lines(v, 96, 40, True, True), ui.confirm_lines(v, 5, "x", "12", 80),
                          ui.text_lines("t", rm.report_lines({"lists": [lst], "sources": ctx.sources}, v["count"], v["del"], sd), 100, 30)):
                for ln in lines:
                    plain = ln
                    while "\x1b[" in plain:
                        i = plain.index("\x1b[")
                        j = i + 2
                        while plain[j] in "0123456789;?":
                            j += 1
                        plain = plain[:i] + plain[j + 1:]
                    assert ui.width(plain) in (96, 80, 100), (lang, ui.width(plain), plain)
        ui.set_lang("ko")
        assert ui.parse_keys("9900\r\x1b[Aㄴ") == ["9", "9", "0", "0", "enter", "s"]
    finally:
        shutil.rmtree(d, ignore_errors=True)


def check_contentcheck():
    """내용 점검(2.14.0) — 글 판정 · 압축을 끝까지 풀어 보기 · 암호 · 작업 한 번(확장자별 수·목록·CSV)."""
    import bz2
    import lzma
    import tarfile
    from isilon_usage import contentcheck as cc
    body = b"".join(b"line %05d value=%d\n" % (i, i * 7) for i in range(3000))
    rnd = os.urandom(20000)
    gz, b2, xz = gzip.compress(body), bz2.compress(body), lzma.compress(body)
    zb = io.BytesIO()
    with zipfile.ZipFile(zb, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("a.txt", body)
    zp = zb.getvalue()
    tb = io.BytesIO()
    with tarfile.open(fileobj=tb, mode="w") as t:
        ti = tarfile.TarInfo("a.txt")
        ti.size = len(body)
        t.addfile(ti, io.BytesIO(body))
    tr = tb.getvalue()
    lz = bytearray(zp)
    lz[6] |= 1
    lz[lz.find(b"PK\x01\x02") + 8] |= 1
    files = {"ok__a.txt": "한글 글월입니다.\n".encode("utf-8") * 200, "ok__b.log": "완성형 글\n".encode("cp949") * 300,
             "ok__c.csv": b"\xff\xfe" + "이름,값\r\n".encode("utf-16-le") * 300, "ok__a.gz": gz, "ok__a.bz2": b2, "ok__a.xz": xz,
             "ok__a.zip": zp, "ok__a.tar": tr, "dmg__t.gz": gz[:len(gz) // 2], "dmg__t.bz2": b2[:len(b2) // 2],
             "dmg__t.xz": xz[:-40], "dmg__t.zip": zp[:-60], "dmg__t.tar": tr[:2000], "lock__p.zip": bytes(lz),
             "enc__r.txt": rnd, "enc__r.gz": rnd, "mis__g.txt": gz, "dmg__n.log": body[:3000] + b"\0" * 5000,
             "scr__x.lck3": rnd, "enc__report.xlsx.lck3": rnd, "empty__z.gz": b""}
    d = tempfile.mkdtemp(prefix="iu36cc_")
    try:
        root = d + "/tree"
        os.makedirs(root + "/sub")
        want = {}
        for i, (nm, data) in enumerate(sorted(files.items())):
            with open("%s/%s%s" % (root, "sub/" if i % 2 else "", nm), "wb") as fh:
                fh.write(data)
            v = nm.split("__")[0]
            want[v] = want.get(v, 0) + 1
            got = cc.judge(lambda off, n, b=data: b[off:off + n], len(data), ff.ext_of(nm), nm, cc.DEEP, cc.DEFAULT_CAP,
                           fobj=lambda b=data: io.BytesIO(b), tools={})
            assert got[0] == v, (nm, got)
        os.symlink("/etc/passwd", root + "/link.txt")
        r = cc.Runner(d + "/runs")
        res = r.start(root=root, depth=cc.DEEP, workers=3, tools={})
        assert res.get("ok"), res
        assert r.active().join(60)
        out = r.result(res["id"])
        n = out["n"]
        assert out["state"] == "done" and n["seen"] == n["checked"] == len(files), n
        assert dict((v, n[v]) for v in cc.VERDICTS if n[v]) == want, (n, want)
        assert out["suspect"] == want["enc"] + want["mis"] + want["dmg"] == r.files(res["id"], "suspect")["total"]
        csv = "".join(r.iter_csv(res["id"], "lock"))
        assert csv.startswith("\ufeff") and "lock__p.zip" in csv and csv.count("\r\n") == 2
        assert r.summary()["suspect"] == out["suspect"] and r.runs()[0]["diff"] == {"first": True}
    finally:
        shutil.rmtree(d)


def check_checkxlsx():
    """내용 점검의 엑셀 보고서(2.15.0) — 표준 라이브러리만으로 xlsx 를 쓰고(zip 항목에 흘려 쓰기), 다시 열어 짜임을 본다."""
    import xml.etree.ElementTree as ET
    from isilon_usage import checkxlsx as cx
    from isilon_usage import contentcheck as cc
    d = tempfile.mkdtemp(prefix="iu36cx_")
    try:
        root = d + "/tree"
        os.makedirs(root + "/sub")
        rnd = os.urandom(6000)
        for nm, data in (("ok.txt", b"hello\n" * 50), ("enc.txt", rnd), ("sub/dmg.gz", gzip.compress(b"x" * 9000)[:40]),
                         ("sub/report.xlsx.lck3", rnd), ("sub/=sum(1).log", b"\0" * 4000)):
            with open(os.path.join(root, nm), "wb") as fh:
                fh.write(data)
        with open(os.fsencode(root) + b"/sub/bad\xe9\x01.csv", "wb") as fh:
            fh.write(rnd)
        r = cc.Runner(d + "/runs")
        res = r.start(root=root, depth=cc.DEEP, tools={})
        assert res.get("ok") and r.active().join(60), res
        b = io.BytesIO()
        st = cx.build(r, res["id"], b)
        assert st["sheets"] == 11 and st["files"] == 5, st
        z = zipfile.ZipFile(io.BytesIO(b.getvalue()))
        assert z.testzip() is None
        for n in z.namelist():
            ET.fromstring(z.read(n))
        ns = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
        wb = ET.fromstring(z.read("xl/workbook.xml"))
        assert [s.get("name") for s in wb.find("m:sheets", ns)][:4] == ["요약", "확장자별", "종류별", "의심 파일"]
        files = z.read("xl/worksheets/sheet4.xml").decode("utf-8")
        assert "=sum(1).log" in files and "<f>" not in files and "bad\ufffd\ufffd.csv" in files
        assert "xl/charts/chart1.xml" in z.namelist()
        fh = cx.open_report(r, res["id"], tmp_dir=d)
        assert b"".join(cx.chunks(fh))[:2] == b"PK" and fh.closed and sorted(os.listdir(d)) == ["runs", "tree"]
        # 2.16.0 — 끝난 점검의 보고서를 서버에 저장(설정 check_report_save) · 끝남 메일에 붙이기(check_report_mail)
        from isilon_usage import notify as nt
        from isilon_usage import settings as stg
        cfg = stg.sanitize({})
        assert cfg["check_report_save"] is True and cfg["check_report_mail"] is True and cfg["check_report_mail_mb"] == 10
        info = cx.save_report(r, res["id"], d + "/export")
        name = cx.file_name(res["id"])
        assert info["path"] == d + "/export/content_check/" + name and info["bytes"] > 5000, info
        assert os.listdir(d + "/export/content_check") == [name]            # 쓰다 만 이름(.part)이 남지 않는다
        with open(info["path"], "rb") as fh:
            data = fh.read()
        assert zipfile.ZipFile(io.BytesIO(data)).testzip() is None
        got = []

        class FakeSmtp:
            def __init__(self, host, port, timeout=None):
                pass

            def send_message(self, msg):
                got.append(msg)

            def quit(self):
                pass
        smtp0 = nt.smtplib.SMTP
        nt.smtplib.SMTP = FakeSmtp
        try:
            assert nt.send_email({"notify_email": "a@example.com", "smtp_host": "127.0.0.1", "smtp_port": 25, "smtp_tls": False},
                                 "내용 점검 완료", "본문", attachments=[(name, data, "application", cx.MIME.split("/")[1])]) is True
        finally:
            nt.smtplib.SMTP = smtp0
        att = list(got[0].iter_attachments())
        assert len(att) == 1 and att[0].get_filename() == name and att[0].get_content_type() == cx.MIME
        assert att[0].get_payload(decode=True) == data
    finally:
        shutil.rmtree(d)


def main():
    src = [b"".join(b"/mnt/nas01/p/file%07d.log,123\r\n" % (i * 10 + k) for k in range(10)) for i in range(400)]
    raw = b"".join(src)

    # gzip — 풀면 그대로
    g = b"".join(fx.pack_gzip(iter(src), "found_scan1.csv"))
    assert gzip.decompress(g) == raw, "gzip"

    # ZIP — 파일 하나, 보통 형식(ZIP64 아님), 풀면 그대로
    z = b"".join(fx.pack_zip(iter(src), "found_scan1.csv"))
    zf = zipfile.ZipFile(io.BytesIO(z))
    assert zf.namelist() == ["found_scan1.csv"] and zf.testzip() is None, zf.namelist()
    info = zf.infolist()[0]
    assert zf.read(info) == raw and info.file_size == len(raw), "zip 내용"
    assert info.extract_version == 20 and info.flag_bits & 0x08, (info.extract_version, info.flag_bits)
    zf.close()

    # 크면 이어 담는다 — 줄이 걸치지 않고, 이어 담는 파일은 첫머리로 시작한다
    head = b"HEAD\r\n"
    z = b"".join(fx.pack_zip(iter(src), "found_scan1.csv", head=head, part_bytes=30000))
    zf = zipfile.ZipFile(io.BytesIO(z))
    names = zf.namelist()
    assert len(names) > 3 and names[1] == "found_scan1_2.csv" and zf.testzip() is None, names[:3]
    parts = [zf.read(n) for n in names]
    assert all(p.startswith(head) for p in parts[1:]) and all(p.endswith(b"\r\n") for p in parts), "첫머리·줄 끝"
    assert parts[0] + b"".join(p[len(head):] for p in parts[1:]) == raw, "이은 내용"
    zf.close()

    # 내용이 없어도 열린다
    zf = zipfile.ZipFile(io.BytesIO(b"".join(fx.pack_zip(iter([]), "e.csv"))))
    assert zf.namelist() == ["e.csv"] and zf.read("e.csv") == b"", "빈 zip"
    zf.close()
    assert gzip.decompress(b"".join(fx.pack_gzip(iter([]), "e.csv"))) == b"", "빈 gzip"

    # 끝까지 가지 못하면 열리지 않는다
    def broken():
        for b in src[:5]:
            yield os.urandom(70000)
        raise RuntimeError("x")

    for fn, opener in ((lambda c: fx.pack_zip(c, "r.bin"), lambda b: zipfile.ZipFile(io.BytesIO(b)).testzip()),
                       (lambda c: fx.pack_gzip(c, "r.bin"), gzip.decompress)):
        got = []
        try:
            for b in fn(broken()):
                got.append(b)
            raise AssertionError("오류가 밖으로 나오지 않음")
        except RuntimeError:
            pass
        try:
            opener(b"".join(got))
            raise AssertionError("끊긴 파일이 열림")
        except (zipfile.BadZipFile, EOFError, OSError):
            pass

    check_save(src, raw)
    check_split()
    check_node_scripts()
    check_rounds()
    check_exclude_ext()
    check_rmlist()
    check_contentcheck()
    check_checkxlsx()

    # 받은 ZIP 을 파일로 남긴다(인자로 경로를 주면) — 밖의 압축 도구로 열어 보는 데 쓴다
    if len(sys.argv) > 1:
        with open(sys.argv[1], "wb") as fh:
            fh.write(b"".join(fx.pack_zip(iter(src), "found_scan1.csv", head=head, part_bytes=30000)))
    print("py36 smoke OK — Python %s · zip %d → %d바이트 · gzip %d바이트 · 서버에 저장 · 줄 수로 나눠 담기 · 노드별 지우기 스크립트 · 회차로 나눠 지우기 · 제외할 이름·확장자별 합 · 콘솔 삭제 전용 목록과 rmlist 확인" % (
        sys.version.split()[0], len(raw), len(z), len(g)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
