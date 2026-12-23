#!/usr/bin/env python3
"""2.13.0 회귀 — 콘솔 삭제 전용 내보내기(rmlist 형식) · 내보낸 목록으로 지우기(rmlist 명령) · 아스키 화면.

  A  내보내기: 전용 목록의 줄 모양·머리말·나눠 담기 · 어떤 이름도 바이트 그대로 · 준비 함수(plan)
  B  목록 읽기: 형식·압축·분할·폴더 · 줄 세기 · 끝이 잘린 줄 · 받지 않는 것
  C  확인과 지우기: 형식마다 직접 센 값과 같음 · 이미 없음/달라짐/일반 파일 아님/범위 밖/링크로 바뀐 폴더 · 기준 시각
  D  긴급 중단과 이어 하기: 줄마다 한 번만 · 멈춘 자리가 정확함 · 먼저 N개 · 처음부터 다시 · 죽은 뒤 이어 하기
  E  스스로 멈춤 · 지우지 못한 줄만 다시 돌리는 목록 · 검증 없이는 지우지 않음
  F  명령(실제 프로세스): 범위 추천 · 검증 → 확인 수 → 지우기 · 상태 · 다른 터미널의 긴급 중단 · 일시정지 · 화면을 닫아도 계속
  G  화면: 줄 폭 · 깨는 이름 · 글쇠 · 영어 · 가상 터미널에서 메뉴
  H  문서·버전·화면 안내
"""
import argparse
import gzip
import io
import json
import os
import random
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, REPO)

from isilon_usage import __version__  # noqa: E402
from isilon_usage import finddelete as FD  # noqa: E402
from isilon_usage import findexport as FX  # noqa: E402
from isilon_usage import findfiles as FF  # noqa: E402
from isilon_usage import pscan  # noqa: E402
from isilon_usage import rmlist as RM  # noqa: E402
from isilon_usage import rmlistui as UI  # noqa: E402

PERIOD = {"basis": "m", "start": 1}             # 1970년 이후 — 모든 파일이 기간 안
ROOT_USER = os.geteuid() == 0
# 깨기 쉬운 이름들(바이트) — 빈칸·한글·줄표로 시작·탭·역슬래시·줄바꿈·따옴표·UTF-8 이 아닌 바이트·# 으로 시작·쉼표·끝의 빈칸
NASTY = [b"plain.log", b"with space.dat", "한글 파일.txt".encode("utf-8"), b"-dash-first.tmp", b"tab\there.csv",
         b"back\\slash.bak", b"back\\n-not-newline.bak", b"new\nline.log", b"cr\rname.log", b"quote'\"s.txt",
         b"latin1-\xe9\xff.bin", b"#hash.txt", b"trailing ", b"comma,inside.csv", b"=formula.csv"]


def _read(name, base=None):
    with open(os.path.join(base or os.path.join(REPO, "isilon_usage"), name), encoding="utf-8") as fh:
        return fh.read()


def _tree(root, dirs=6, per=40, nasty=True):
    """{경로(바이트): 크기} — 세 깊이의 폴더에 파일을 놓는다. nasty 면 깨기 쉬운 이름도 넣는다."""
    files = {}
    rb = os.fsencode(root)
    k = 0
    for i in range(dirs):
        d = rb + b"/team%d/run_%03d/out" % (i % 3, i)
        os.makedirs(d)
        names = [b"f%03d_%04d.dat" % (i, j) for j in range(per)] + (NASTY if nasty and i < 2 else [])
        for nm in names:
            k += 1
            size = 20 + (k * 37) % 700
            with open(d + b"/" + nm, "wb") as fh:
                fh.write(b"x" * size)
            t = 1700000000 + k * 61
            os.utime(d + b"/" + nm, (t, t))
            files[d + b"/" + nm] = size
    return files


def _left(root):
    """지금 남아 있는 일반 파일(바이트 경로)의 모음 — 링크는 따라가지 않는다."""
    out = set()
    for d, _dirs, names in os.walk(os.fsencode(root)):
        for nm in names:
            p = d + b"/" + nm
            if os.path.isfile(p) and not os.path.islink(p):
                out.add(p)
    return out


def _scan(root, fdir):
    sp, err = FF.normalize_spec({"period": PERIOD})
    assert sp and not err, err
    pscan.parallel_scan(root, processes=2, size_mode="apparent", find={"spec": sp, "dir": fdir})


def _export(fdir, root, out, fmt, pack=None, every=0, name=None, prefix=None):
    """실제 내보내기 함수로 목록 파일 하나를 만든다 → 경로."""
    base = name or ("found_scan1" + FX.SUFFIX[fmt])
    if fmt == "csv":
        chunks = FX.csv_chunks(FX.iter_csv(fdir, root, root, prefix=prefix), every)
        head = FX.part_head("csv", fdir)
    else:
        chunks = FX.iter_bytes(fdir, root, root, fmt=fmt, every=every, title="스캔 #1 " + root, prefix=prefix)
        rml = {"root_out": prefix or root, "scope_out": prefix or root, "every": every}
        head = FX.part_head(fmt, fdir, "스캔 #1 " + root, rml)
    nm, _ct, ch = FX.pack(chunks, base, pack, head=head if pack == "zip" else b"", numbered=bool(every))
    p = os.path.join(out, nm)
    with open(p, "wb") as fh:
        for c in ch:
            fh.write(c)
    return p


_P = argparse.ArgumentParser()
RM.add_arguments(_P)


def _ctx(lists, *extra, sdir=None):
    args = _P.parse_args(list(lists) + list(extra) + ["--lang", "ko"])
    sd = sdir or RM._state_dir(args)
    os.makedirs(sd, exist_ok=True)
    UI.set_lang("ko")
    return RM._prepare(args, sd)


def _run(ctx, mode, limit=None, restart=False, hook=None):
    """작업 프로세스가 하는 일을 이 프로세스 안에서 돌린다 → (종료 코드, 엔진)."""
    job = RM.make_job(ctx, mode, limit, restart)
    sigs = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
    old = {s: signal.getsignal(s) for s in sigs}
    try:
        eng = RM.Engine(ctx.sdir, job)
        if hook:
            hook(eng)
        rc = eng.run()
    finally:
        for s, h in old.items():
            signal.signal(s, h)
    return rc, eng


def _rec(ctx, mode):
    return RM.read_json(os.path.join(ctx.sdir, RM.REC[mode]))


def _c(ctx, mode):
    return dict((_rec(ctx, mode) or {}).get("c") or {})


def _entries(path, fmt=None):
    """목록 파일을 읽어 줄(읽은 그대로)을 한 줄기로."""
    _files, srcs = RM.expand([path], fmt)
    out = []
    for s in srcs:
        for ch in RM.iter_chunks(s):
            out.extend((s["fmt"], e) for e in ch)
    return srcs, out


# ---------------------------------------------------------------- A
def check_a_export() -> None:
    d = tempfile.mkdtemp(prefix="iu2130a_")
    try:
        root = d + "/nas"
        files = _tree(root)
        fdir = d + "/found"
        _scan(root, fdir)
        out = d + "/exp"
        os.makedirs(out)
        # 줄 모양: 크기<탭>수정 시각(초)<탭>소유자<탭>경로 — 어떤 이름도 원래 바이트로 되돌아온다
        p = _export(fdir, root, out, "rmlist")
        raw = open(p, "rb").read()
        lines = raw.split(b"\n")
        assert lines[0] == FX.RMLIST_MAGIC == b"#rmlist 1" and lines[1] == b"#root=" + os.fsencode(root), lines[:2]
        assert raw.endswith(b"\n") and lines[-1] == b""
        head = [x for x in lines if x.startswith(b"#")]
        body = [x for x in lines if x and not x.startswith(b"#")]
        assert len(head) >= 8 and all(lines.index(h) < len(head) for h in head), "머리말은 맨 앞에만"
        assert any("쓰는 법".encode("utf-8") in h for h in head) and sum(b"isilon_usage rmlist" in h for h in head) == 4
        got = {}
        for ln in body:
            size, mtime, uid, pb = ln.split(b"\t", 3)
            got[RM.untsv(pb)] = (int(size), int(mtime), int(uid))
        assert set(got) == set(files), (len(got), len(files), sorted(set(files) - set(got))[:3])
        for pb, size in files.items():
            st = os.lstat(pb)
            assert got[pb] == (size, int(st.st_mtime), st.st_uid), pb
        # 경로 칸 바꾸기 — 역슬래시·줄바꿈만, 되돌리면 같다(역슬래시 뒤의 n 이 줄바꿈으로 읽히지 않는다)
        for b in NASTY + [b"\\", b"\\\\n", b"a\\\nb", b"\r\n", b"x\\", b"\\r\\n\\\\"]:
            t = FX.tsv_path(b)
            assert b"\n" not in t and b"\r" not in t and RM.untsv(t) == b, (b, t)
        assert FX.tsv_path(b"plain/path") == b"plain/path" and RM.untsv(b"a\\qb") == b"a\\qb"
        # 나눠 담기: 파일마다 머리말(범위)로 시작하고 항목 수가 맞다. 담긴 순서 = 목록의 순서
        z = _export(fdir, root, out, "rmlist", pack="zip", every=50)
        with zipfile.ZipFile(z) as zf:
            names = zf.namelist()
            assert names == ["found_scan1_rmlist_%04d.tsv" % (i + 1) for i in range(len(names))] and len(names) == -(-len(files) // 50)
            seq = []
            for nm in names:
                part = zf.read(nm).split(b"\n")
                assert part[0] == FX.RMLIST_MAGIC and part[1].startswith(b"#root="), nm
                rows = [x for x in part if x and not x.startswith(b"#")]
                assert len(rows) == 50 or nm == names[-1], (nm, len(rows))
                seq += rows
            assert seq == body
        g = _export(fdir, root, out, "rmlist", pack="gz")
        # 만든 때 줄만 다를 수 있다 — 줄 번호가 아니라 내용으로 찾는다(#scope= 가 더해진 뒤 5번째 줄이 아니게 되어, 두 내보내기가
        # 다른 초에 만들어지면 실패하던 시험이었다 — 느린 CI 에서 가끔, 2.24.0 에 고침)
        gzb = gzip.open(g, "rb").read()
        mi = [i for i, x in enumerate(lines) if x.startswith("# 만든 때 ".encode("utf-8"))]
        assert len(mi) == 1 and gzb.split(b"\n")[mi[0]].startswith("# 만든 때 ".encode("utf-8")), mi
        assert gzb == raw.replace(lines[mi[0]], gzb.split(b"\n")[mi[0]])
        # 경로 앞부분 바꾸기 — 머리말의 범위도 바뀐 값
        px = _export(fdir, root, out, "rmlist", name="px_rmlist.tsv", prefix="/ifs/data/proj")
        pl = open(px, "rb").read().split(b"\n")
        assert pl[1] == b"#root=/ifs/data/proj" and all(x.split(b"\t", 3)[3].startswith(b"/ifs/data/proj/") for x in pl
                                                       if x and not x.startswith(b"#"))
        # 준비 함수: 형식·이름·종류, 기간만으로 찾은 스캔 경로 전체도 내보낸다(표시를 남긴다) — 지우기 스크립트는 그대로 거절
        fi = {"dir": fdir, "patterns": [], "period": PERIOD, "period_only": True}

        def plan(**kw):
            return FX.plan(7, root, fdir, fi, kw.pop("sub", root), None, lambda k: kw.get(k, ""))
        pl1, err = plan(fmt="rmlist")
        assert err is None and pl1["name"] == "found_scan7_rmlist.tsv" and pl1["fmt"] == "rmlist"
        assert pl1["ctype"].startswith("text/tab-separated-values")
        first = b"".join(pl1["open"]())
        assert b"\n#bulk=1\n" in first and "기간만으로".encode("utf-8") in first
        sub = os.fsdecode(sorted(files)[0].rsplit(b"/", 2)[0])
        pl2, err = plan(fmt="rmlist", sub=sub)
        assert err is None and b"#bulk=1" not in b"".join(pl2["open"]()) and b"#scope=" + os.fsencode(sub) in b"".join(pl2["open"]())
        assert b"".join(pl2["open"]()).split(b"\n")[1] == b"#root=" + os.fsencode(root), "범위는 고른 폴더가 아니라 스캔 경로"
        _none, err = plan(fmt="sh")
        assert err and err[0] == 403 and err[1] == FF.BULK_ROOT_WHY
        pl3, err = plan(fmt="rmlist", compress="zip", lines="30")
        assert err is None and pl3["lines"] == 30 and pl3["head"].startswith(FX.RMLIST_MAGIC + b"\n#root=") and "이어지는".encode() in pl3["head"]
        _none, err = plan(fmt="rmlist", compress="gz", lines="30")
        assert err and err[1] == FX.SPLIT_ZIP_WHY
        _none, err = plan(fmt="nope")
        assert err and "rmlist" in err[1]
        # 값이 깨진 줄은 내보내지 않는다(확인할 값이 없는 줄을 지우기 목록에 넣지 않는다)
        info = {}
        items = [("/r/a", "f1", 10, 20, 30, 0, "f", 0), ("/r/a", "f2", "x", 20, 30, 0, "f", 0), ("/r/a", "f3", 10, True, 30, 0, "f", 0)]
        orig = FX.iter_items
        FX.iter_items = lambda *a, **k: iter(items)
        try:
            data = b"".join(FX.iter_bytes(fdir, "/r", "/r", fmt="rmlist", info=info))
        finally:
            FX.iter_items = orig
        assert [x for x in data.split(b"\n") if x and not x.startswith(b"#")] == [b"10\t20\t30\t/r/a/f1"] and info == {"lines": 1, "skipped": 2}
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("A 내보내기: 줄 모양 · 머리말(범위·쓰는 법) · 어떤 이름도 되돌아옴 · 나눠 담기 · 앞부분 바꾸기 · 준비 함수 · 깨진 줄은 빼기 OK")


# ---------------------------------------------------------------- B
def check_b_read() -> None:
    d = tempfile.mkdtemp(prefix="iu2130b_")
    try:
        root = d + "/nas"
        files = _tree(root)
        fdir = d + "/found"
        _scan(root, fdir)
        out = d + "/exp"
        os.makedirs(out)
        n = len(files)
        plain_names = {p for p in files if b"\n" not in p and b"\r" not in p}
        want = {"rmlist": set(files), "paths0": set(files), "paths": plain_names}

        def paths_of(ents):
            got = set()
            for fmt, e in ents:
                assert type(e) is not tuple, e
                got.add(RM.untsv(e.split(b"\t", 3)[3]) if fmt == "rmlist" else e)
            return got
        for fmt in ("rmlist", "paths0", "paths"):
            for pack, every in ((None, 0), ("gz", 0), ("zip", 0), ("zip", 37)):
                p = _export(fdir, root, out, fmt, pack=pack, every=every, name="e%s%s_%s" % (pack or "", every, "x" + FX.SUFFIX[fmt]))
                srcs, ents = _entries(p)
                assert {s["fmt"] for s in srcs} == {fmt}, (fmt, pack, srcs[0])
                assert len(ents) == len(want[fmt]) and paths_of(ents) == want[fmt], (fmt, pack, every, len(ents))
                assert len(srcs) == (1 if not every else -(-len(want[fmt]) // 37)), (fmt, every, len(srcs))
                if fmt == "rmlist":
                    assert all(s["root"] == root for s in srcs)
        # 표: 머리줄은 줄로 세지 않는다(나눈 파일마다 있다). 따옴표·쉼표·줄바꿈이 든 이름도 칸 하나
        for pack, every in ((None, 0), ("zip", 37)):
            p = _export(fdir, root, out, "csv", pack=pack, every=every, name="c%s.csv" % (every,))
            srcs, ents = _entries(p)
            assert len(ents) == n and all(len(e) >= 4 and e[0] != RM.CSV_HEAD0 for _f, e in ents), len(ents)
            assert {e[0] for _f, e in ents} == {FF.safe_text(os.fsdecode(x)) for x in files}
        # 서버에 저장할 때의 이름(만든 때가 붙는다) · 이름으로 모르면 내용으로
        for nm, fmt in (("found_scan1_rmlist_20261211-101500.tsv", "rmlist"), ("found_scan1_paths0_20261211-101500.txt", "paths0"),
                        ("found_scan1_paths_20261211-101500.txt", "paths"), ("found_scan1_paths_0003.txt", "paths"),
                        ("found_scan1_20261211-101500.csv", "csv"), ("found_scan1_rmlist_0012.tsv.gz", "rmlist")):
            assert RM._fmt_of_name(nm) == fmt, nm
        assert RM._sniff(b"#rmlist 1\n#root=/x\n") == "rmlist" and RM._sniff(b"\xef\xbb\xbf" + "경로,크기".encode()) == "csv"
        assert RM._sniff(b"/a/b\0/c/d\0") == "paths0" and RM._sniff(b"/a/b\n/c/d\n") == "paths" and RM._sniff(b"#!/bin/sh\n") == "sh"
        shutil.copy(_export(fdir, root, out, "rmlist", name="t_rmlist.tsv"), out + "/noname.dat")
        assert _entries(out + "/noname.dat")[0][0]["fmt"] == "rmlist"
        # 받지 않는 것
        for bad, why in ((_export(fdir, root, out, "sh"), "스크립트"), (out + "/none.txt", "없습니다")):
            try:
                RM.expand([bad])
                raise AssertionError("받으면 안 된다: " + bad)
            except RM.ListError as e:
                assert why in str(e), e
        with open(out + "/v9_rmlist.tsv", "wb") as fh:
            fh.write(b"#rmlist 9\n#root=/x\n1\t2\t3\t/x/a\n")
        with open(out + "/cut.zip", "wb") as fh:
            fh.write(open(_export(fdir, root, out, "paths", pack="zip", name="z_paths.txt"), "rb").read()[:-40])
        for bad in ("/v9_rmlist.tsv", "/cut.zip"):
            try:
                RM.expand([out + bad])
                raise AssertionError(bad)
            except RM.ListError:
                pass
        try:
            RM.expand([p], "tsv")
            raise AssertionError("모르는 형식")
        except RM.ListError:
            pass
        # 손으로 만든 목록: CRLF · BOM · 빈 줄 · 끝 표시 없는 마지막 줄(끝이 잘린 줄 — 지우지 않고 센다)
        with open(out + "/hand_paths.txt", "wb") as fh:
            fh.write(b"\xef\xbb\xbf/r/a\r\n\r\n/r/b\n\n/r/c with space \n/r/cut-off")
        _s, ents = _entries(out + "/hand_paths.txt")
        assert [e for _f, e in ents] == [b"/r/a", b"/r/b", b"/r/c with space ", ("bad", "끝이 잘린 줄", b"/r/cut-off")], ents
        with open(out + "/hand_paths0.txt", "wb") as fh:
            fh.write(b"/r/a\0/r/b\nwith-newline\0/r/half")
        _s, ents = _entries(out + "/hand_paths0.txt")
        assert [e for _f, e in ents] == [b"/r/a", b"/r/b\nwith-newline", ("bad", "끝이 잘린 줄", b"/r/half")]
        with open(out + "/hand_rmlist.tsv", "wb") as fh:
            fh.write(b"#rmlist 1\n#root=/r\n# note\n1\t2\t3\t/r/a\n#mid comment\n\n4\t5\t6\t/r/#b\n7\t8\t9\t/r/cut")
        srcs, ents = _entries(out + "/hand_rmlist.tsv")
        assert [e for _f, e in ents] == [b"1\t2\t3\t/r/a", b"4\t5\t6\t/r/#b", ("bad", "끝이 잘린 줄", b"7\t8\t9\t/r/cut")] and srcs[0]["root"] == "/r"
        # 줄이 읽는 덩어리(1MiB)의 경계에 걸려도 같다 — 덩어리를 작게 해서 본다
        big = _export(fdir, root, out, "rmlist", name="blk_rmlist.tsv")
        ref = [e for _f, e in _entries(big)[1]]
        old = RM.READ_BLOCK
        try:
            for blk in (1, 7, 64, 1000):
                RM.READ_BLOCK = blk
                assert [e for _f, e in _entries(big)[1]] == ref, blk
                assert [e for _f, e in _entries(out + "/hand_paths.txt")[1]][:3] == [b"/r/a", b"/r/b", b"/r/c with space "], blk
        finally:
            RM.READ_BLOCK = old
        # ZIP 은 담긴 순서로(이름 순서가 아니다 — _2 … _10). 폴더는 이름의 수 순서로
        with zipfile.ZipFile(out + "/order.zip", "w") as zf:
            for k in (1, 2, 10, 3):
                zf.writestr("p_paths%s.txt" % ("" if k == 1 else "_%d" % k), ("/r/f%d\n" % k).encode())
        assert [e for _f, e in _entries(out + "/order.zip")[1]] == [b"/r/f1", b"/r/f2", b"/r/f10", b"/r/f3"]
        os.makedirs(out + "/parts")
        for k in (1, 2, 10, 3):
            with open(out + "/parts/p_paths_%d.txt" % k, "wb") as fh:
                fh.write(("/r/f%d\n" % k).encode())
        with open(out + "/parts/.hidden_paths.txt", "wb") as fh:
            fh.write(b"/r/hidden\n")
        with open(out + "/parts/readme.md", "wb") as fh:
            fh.write(b"/r/readme\n")
        os.makedirs(out + "/parts/x.rmlist")
        assert [e for _f, e in _entries(out + "/parts")[1]] == [b"/r/f1", b"/r/f2", b"/r/f3", b"/r/f10"]
        # 지문: 목록 파일이 바뀌면 다른 목록
        f1, _s = RM.expand([big])
        os.utime(big, (1, 1))
        f2, _s = RM.expand([big])
        assert RM.fingerprint(f1, None) != RM.fingerprint(f2, None) and RM.fingerprint(f1, None) == RM.fingerprint(list(f1), None)
        # 범위: 머리말에서(전용 목록) · 추천(경로 목록) · 쓸 수 없는 곳
        assert RM.suggest_root(RM.expand([_export(fdir, root, out, "paths", name="s_paths.txt")])[1])[0] == root
        os.symlink("/etc", d + "/to-etc")                  # 링크로 돌아가는 시스템 폴더 · 맨 앞의 // (normpath 가 그대로 둔다)
        for bad in ("/", "/etc", "relative/x", "/proc/1", d + "/no-such-dir", "//", "//etc", "//proc/1", "///", d + "/to-etc"):
            try:
                RM.check_root(bad)
                raise AssertionError(bad)
            except RM.ListError:
                pass
        assert RM.check_root(root + "/") == root and RM.check_root("//" + root.lstrip("/")) == root
        # 이름이 같은 항목이 둘인 ZIP — 담긴 차례대로 제 것을 읽는다(이름으로 열면 마지막 것만 두 번 읽힌다)
        import warnings
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            with zipfile.ZipFile(out + "/dup.zip", "w") as zf:
                zf.writestr("a_paths.txt", b"/r/first\n")
                zf.writestr("a_paths.txt", b"/r/second\n")
        assert [e for _f, e in _entries(out + "/dup.zip")[1]] == [b"/r/first", b"/r/second"]
        # 끝 표시가 하나도 없는 큰 파일(형식을 잘못 준 경우) — 메모리에 쌓지 않고 사유와 함께 거절한다
        with open(out + "/noeol_paths.txt", "wb") as fh:
            fh.write(b"/r/" + b"x" * 5000)
        old_max, old_blk = RM.MAX_LINE, RM.READ_BLOCK
        try:
            RM.MAX_LINE, RM.READ_BLOCK = 1000, 256
            _entries(out + "/noeol_paths.txt")
            raise AssertionError("긴 줄을 받았다")
        except RM.ListError as e:
            assert "너무 깁니다" in str(e), e
        finally:
            RM.MAX_LINE, RM.READ_BLOCK = old_max, old_blk
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("B 목록 읽기: 형식 4가지 × 그대로·gzip·ZIP·나눈 ZIP = 같은 줄 · 이름·내용으로 형식 알기 · 끝이 잘린 줄 · 덩어리 경계 · 순서 · 받지 않는 것 OK")


# ---------------------------------------------------------------- C
def _scenario(d, fmt, pack=None, every=0):
    """나무 → 스캔 → 내보내기 → (목록, 스캔 경로, {경로: 크기})."""
    root = d + "/nas"
    files = _tree(root)
    fdir = d + "/found"
    _scan(root, fdir)
    out = d + "/exp"
    os.makedirs(out)
    return _export(fdir, root, out, fmt, pack=pack, every=every), root, files


def check_c_engine() -> None:
    # (1) 형식마다: 검증 = 직접 센 값, 지우기 = 목록의 일반 파일을 정확히
    for fmt, pack, every in (("rmlist", "zip", 45), ("rmlist", "gz", 0), ("csv", None, 0), ("paths0", "zip", 45), ("paths", None, 0)):
        d = tempfile.mkdtemp(prefix="iu2130c_")
        try:
            lst, root, files = _scenario(d, fmt, pack, every)
            ctx = _ctx([lst]) if fmt == "rmlist" else _ctx([lst], "--root", root)
            assert ctx.root == root and RM.level_of(ctx.sources) == ("meta" if fmt in ("rmlist", "csv") else "path")
            if fmt == "csv":                 # 표는 UTF-8 이 아닌 이름을 바꾼 글자로 적는다 — 그 줄은 지우지 않는다
                keep = {p for p in files if b"\xff" in p}
            elif fmt == "paths":             # 줄바꿈이 든 이름은 목록에 없다
                keep = {p for p in files if b"\n" in p or b"\r" in p}
            else:
                keep = set()
            listed = len(files) - (len(keep) if fmt == "paths" else 0)
            rc, _e = _run(ctx, "dry")
            c = _c(ctx, "dry")
            assert rc == 0 and c["ok"] == len(files) - len(keep) and c["bad"] == (len(keep) if fmt == "csv" else 0), (fmt, c)
            assert sum(c.values()) == listed == _rec(ctx, "dry")["total"] and _left(root) == set(files), fmt
            assert _rec(ctx, "dry")["bytes"] == sum(s for p, s in files.items() if p not in keep)
            rc, _e = _run(ctx, "del")
            c = _c(ctx, "del")
            assert rc == 0 and c["deleted"] == len(files) - len(keep) and _left(root) == keep, (fmt, c, len(_left(root)))
            assert _rec(ctx, "del")["status"] == "done" and _rec(ctx, "del")["pos"] == listed
            # 폴더는 지우지 않는다
            assert all(os.path.isdir(os.path.dirname(p)) for p in files)
            rep = open(os.path.join(ctx.sdir, RM.REPORT["del"]), encoding="utf-8").read()
            assert "지우기 결과" in rep and ("%s" % UI.num(c["deleted"])) in rep
        finally:
            shutil.rmtree(d, ignore_errors=True)

    # (2) 스캔 뒤에 바뀐 것들 — 전용 목록·표는 가려내고, 경로 목록은 일반 파일인지만 본다
    for fmt in ("rmlist", "csv", "paths0"):
        d = tempfile.mkdtemp(prefix="iu2130c2_")
        try:
            root = d + "/nas"
            files = _tree(root, nasty=False)
            outside = d + "/outside"
            ps = sorted(files)
            fdir = d + "/found"
            _scan(root, fdir)
            os.makedirs(d + "/exp")
            lst = _export(fdir, root, d + "/exp", fmt)
            ctx = _ctx([lst], "--root", root)
            gone, grown, touched = ps[0:3], ps[3:5], ps[5:7]
            as_dir, as_link = ps[7], ps[8]
            for p in gone:
                os.unlink(p)
            for p in grown:
                st = os.lstat(p)
                with open(p, "ab") as fh:
                    fh.write(b"more")
                os.utime(p, (st.st_mtime, st.st_mtime))          # 수정 시각은 그대로, 크기만 다르다
            for p in touched:
                st = os.lstat(p)
                os.utime(p, (st.st_mtime + 3600, st.st_mtime + 3600))
            os.unlink(as_dir)
            os.mkdir(as_dir)
            os.unlink(as_link)
            os.symlink(ps[9], as_link)                           # 링크는 지우지 않고, 가리키는 파일도 그 줄로는 지우지 않는다
            chowned = []
            if ROOT_USER:
                chowned = [ps[10]]
                st = os.lstat(ps[10])
                os.chown(ps[10], 54321, -1)
                os.utime(ps[10], (st.st_mtime, st.st_mtime))
            # 폴더 하나를 스캔 경로 밖을 가리키는 링크로 바꾼다 — 밖의 같은 이름(크기·시각·소유자까지 같은) 파일은 남아야 한다
            team = os.path.dirname(os.path.dirname(os.path.dirname(ps[-1])))     # …/team2
            moved = [p for p in ps if p.startswith(team + b"/")]
            shutil.copytree(os.fsdecode(team), outside, symlinks=True)
            for p in moved:
                st = os.lstat(p)
                os.utime(os.fsencode(outside) + p[len(team):], (st.st_mtime, st.st_mtime))
            os.rename(team, team + b".real")
            os.symlink(outside, team)
            before = _left(root) | _left(outside)
            rc, _e = _run(ctx, "dry")
            cd = _c(ctx, "dry")
            assert _left(root) | _left(outside) == before, "검증은 아무것도 지우지 않는다"
            rc, _e = _run(ctx, "del")
            c = _c(ctx, "del")
            exact = fmt in ("rmlist", "csv")
            n_changed = (len(grown) + len(touched) + len(chowned)) if exact else 0
            skipped = len(gone) + 2 + len(moved) + n_changed
            assert c["gone"] == len(gone) and c["notfile"] == 2 and c["unsafe"] == len(moved), (fmt, c)
            assert c["changed"] == n_changed and c["deleted"] == len(files) - skipped and c["failed"] == 0, (fmt, c)
            assert cd["ok"] == c["deleted"] and cd["gone"] == c["gone"] and cd["unsafe"] == c["unsafe"], (cd, c)
            left = _left(root) | _left(outside)
            assert {os.fsencode(outside) + p[len(team):] for p in moved} <= left, "스캔 경로 밖의 파일이 지워졌다"
            assert {team + b".real" + p[len(team):] for p in moved} <= left and os.path.islink(as_link) and os.path.isdir(as_dir)
            assert ps[9] not in left, "링크가 가리키던 파일은 제 줄로 지워진다"
            if exact:
                assert set(grown + touched + chowned) <= left, "달라진 파일이 지워졌다"
            else:
                assert not (set(grown + touched) & left), "경로 목록은 달라진 것을 모른다(그래서 --mtime-before)"
            skip = open(os.path.join(ctx.sdir, RM.SKIP["del"]), "rb").read().split(b"\n")
            kinds = {}
            for ln in skip:
                if ln:
                    k, why, _p = ln.split(b"\t", 2)
                    kinds.setdefault(k.decode(), set()).add(why.decode())
            assert "gone" not in kinds and kinds["notfile"] == {"폴더", "링크"}, kinds
            assert any("링크로 바뀜" in w for w in kinds["unsafe"]), kinds
            if exact:
                assert kinds["changed"] >= {"크기나 소유자가 목록과 다름", "수정 시각이 목록과 다름"}, kinds
            rs = {(r[0], r[1]): r[2] for r in _rec(ctx, "del")["reasons"]}
            assert rs[("unsafe", "폴더가 아님(링크로 바뀜)")] == len(moved) and rs[("notfile", "폴더")] == 1, rs
        finally:
            shutil.rmtree(d, ignore_errors=True)

    # (3) 손으로 만든 줄: 범위 밖 · '..' · 상대 경로 · 칸이 모자람 · 숫자가 아님 · 깨진 표시 — 지우지 않고 까닭을 남긴다
    d = tempfile.mkdtemp(prefix="iu2130c3_")
    try:
        root = d + "/nas"
        os.makedirs(root + "/a")
        os.makedirs(d + "/out")
        for p in (root + "/a/keep1", root + "/a/keep2", root + "/a/ok", d + "/out/victim", root + "/top"):
            with open(p, "w") as fh:
                fh.write("12345")
            os.utime(p, (1700000000, 1700000000))
        uid = os.getuid()
        rows = ["5\t1700000000\t%d\t%s/a/ok" % (uid, root), "5\t1700000000\t%d\t%s/top" % (uid, root),
                "5\t1700000000\t%d\t%s/out/victim" % (uid, d), "5\t1700000000\t%d\t%s/a/../../out/victim" % (uid, root),
                "5\t1700000000\t%d\ta/keep1" % uid, "5\t1700000000\t%s/a/keep1" % root, "x\t1700000000\t%d\t%s/a/keep1" % (uid, root),
                "5\t1700000000.5\t%d\t%s/a/keep2" % (uid, root), "5\t1700000000\t%d\t%s/a/" % (uid, root),
                "5\t1700000000\t%d\t%s//a/keep2" % (uid, root), "5\t1700000000\t%d\t%s" % (uid, root)]
        with open(d + "/hand_rmlist.tsv", "w") as fh:
            fh.write("#rmlist 1\n#root=%s\n" % root + "\n".join(rows) + "\n")
        ctx = _ctx([d + "/hand_rmlist.tsv"])
        cnt_before = _left(root) | _left(d + "/out")
        _run(ctx, "dry")
        assert _c(ctx, "dry")["ok"] == 2 and _left(root) | _left(d + "/out") == cnt_before
        _run(ctx, "del")
        c = _c(ctx, "del")
        assert c["deleted"] == 2 and c["unsafe"] == 5 and c["bad"] == 4 and c["gone"] == 0, c
        assert _left(root) | _left(d + "/out") == cnt_before - {os.fsencode(root + "/a/ok"), os.fsencode(root + "/top")}
        cnt = RM.read_json(os.path.join(ctx.sdir, RM.COUNT))
        assert cnt["total"] == len(rows) and cnt["outside"] == 3 and cnt["bad"] == 0, cnt     # 미리 세는 값(가볍게): 범위 밖 3줄
    finally:
        shutil.rmtree(d, ignore_errors=True)

    # (4) --mtime-before: 이 시각 이후에 수정된 파일은 지우지 않는다(모든 형식). 검증 때 건 값이 지울 때도 그대로
    for fmt in ("paths", "rmlist"):
        d = tempfile.mkdtemp(prefix="iu2130c4_")
        try:
            lst, root, files = _scenario(d, fmt)
            ps = sorted(p for p in files if fmt == "rmlist" or (b"\n" not in p and b"\r" not in p))    # 목록에 든 것
            cut = 1700000000 + 61 * 100                              # _tree 가 준 수정 시각의 가운데쯤
            new = {p for p in ps if os.lstat(p).st_mtime >= cut}
            assert 10 < len(new) < len(ps) - 10
            when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(cut))
            ctx = _ctx([lst], "--root", root, "--mtime-before", when)
            assert ctx.before == cut
            _run(ctx, "dry")
            assert _c(ctx, "dry")["changed"] == len(new) and _c(ctx, "dry")["ok"] == len(ps) - len(new)
            ctx2 = _ctx([lst], "--root", root)                      # 다시 부를 때 주지 않아도 검증 때의 값
            assert ctx2.before == cut and RM.gate(RM.build_view(ctx2)) is None
            _run(ctx2, "del")
            assert _c(ctx2, "del")["changed"] == len(new) and new <= _left(root) and not ((set(ps) - new) & _left(root))
            ctx3 = _ctx([lst], "--root", root, "--mtime-before", "none")    # 조건을 바꾸면 검증부터 다시
            assert ctx3.before is None and RM.gate(RM.build_view(ctx3)) is not None
        finally:
            shutil.rmtree(d, ignore_errors=True)
    for bad in ("yesterday", "2026-13-40", "12:00"):
        try:
            RM.parse_when(bad)
            raise AssertionError(bad)
        except RM.ListError:
            pass
    assert RM.parse_when("none") is None and RM.parse_when("") is None and RM.parse_when("2025-01-01") == time.mktime((2025, 1, 1, 0, 0, 0, 0, 0, -1))

    # (5) 표의 수정 시각은 글자다 — 다른 시간대에서 돌리면 전부 '달라짐'이고(지우지 않는다) 까닭을 알린다. 전용 목록은 상관없다
    d = tempfile.mkdtemp(prefix="iu2130c5_")
    tz0 = os.environ.get("TZ")
    try:
        root = d + "/nas"
        files = _tree(root, dirs=2, per=30, nasty=False)
        fdir = d + "/found"
        _scan(root, fdir)
        os.makedirs(d + "/exp")
        os.environ["TZ"] = "Asia/Seoul"
        time.tzset()
        lc = _export(fdir, root, d + "/exp", "csv")
        lr = _export(fdir, root, d + "/exp", "rmlist")
        os.environ["TZ"] = "UTC"
        time.tzset()
        ctx = _ctx([lc], "--root", root)
        _run(ctx, "dry")
        rec = _rec(ctx, "dry")
        assert rec["c"]["changed"] == len(files) and rec["c"]["ok"] == 0 and rec["tz"] == {"-32400": len(files)}, rec["tz"]
        rep = "\n".join(RM.report_lines(RM.read_json(os.path.join(ctx.sdir, RM.JOB)), None, rec, ctx.sdir))
        assert "시간대(TZ)" in rep and "-9시간" in rep, rep
        assert "지울 수 있는 파일이 하나도 없었습니다" in RM.gate(RM.build_view(ctx))
        ctx = _ctx([lr])
        _run(ctx, "dry")
        assert _c(ctx, "dry")["ok"] == len(files) and not _rec(ctx, "dry")["tz"]
    finally:
        if tz0 is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = tz0
        time.tzset()
        shutil.rmtree(d, ignore_errors=True)
    print("C 확인과 지우기: 형식 5가지 = 직접 센 값 · 이미 없음·크기·시각·소유자·폴더·링크 · 링크로 바뀐 폴더 밖은 그대로 · 범위 밖·깨진 줄 · 기준 시각 · 시간대 OK")


# ---------------------------------------------------------------- D
def _counting(box, stop_at=None, slow=0.0):
    """지우는 호출을 센다 — stop_at 번째에서 긴급 중단(파일 하나마다 본다는 것을 본다)."""
    calls, lock = {}, threading.Lock()
    orig = FD.unlink_one
    state = {"n": 0, "dfd": {}}

    def wrap(dfd, name):
        if slow:
            time.sleep(slow)
        r = orig(dfd, name)
        with lock:
            calls[name] = calls.get(name, 0) + 1
            state["n"] += 1
            if stop_at and state["n"] == stop_at and box:
                box[0].why = "user"
                box[0].stop.set()
        return r
    FD.unlink_one = wrap
    return calls, lambda: setattr(FD, "unlink_one", orig)


def check_d_stop_resume() -> None:
    # 끝난 구간 다루기 — 아무렇게나 끝나는 묶음들을 넣어도 직접 센 모음과 같다
    rnd = random.Random(2130)
    for _ in range(300):
        eng = RM.Engine.__new__(RM.Engine)
        eng.pos, eng.ranges = 0, []
        total = rnd.randint(1, 60)
        cuts = sorted(rnd.sample(range(1, total), min(total - 1, rnd.randint(0, 8)))) if total > 1 else []
        parts = list(zip([0] + cuts, cuts + [total]))
        rnd.shuffle(parts)
        done = set()
        for a, b in parts[:rnd.randint(0, len(parts))]:
            k = rnd.randint(a, b)                       # 묶음의 앞부분만 끝난 경우(멈춤)도
            eng._mark(a, k) if k > a else None
            done |= set(range(a, k))
            flat = set(range(eng.pos)) | {i for s, e in eng.ranges for i in range(s, e)}
            assert flat == done and all(s > eng.pos and s < e for s, e in eng.ranges), (parts, eng.pos, eng.ranges)
            assert all(eng.ranges[i][1] < eng.ranges[i + 1][0] for i in range(len(eng.ranges) - 1))
        lo, hi = sorted((rnd.randint(0, total), rnd.randint(0, total)))
        got = [i for x, y in RM._outside(lo, hi, [list(r) for r in eng.ranges]) for i in range(x, y)]
        assert got == [i for i in range(lo, hi) if not any(s <= i < e for s, e in eng.ranges)]

    for workers, fmt in ((4, "rmlist"), (1, "paths0"), (3, "csv")):
        d = tempfile.mkdtemp(prefix="iu2130d_")
        try:
            root = d + "/nas"
            files = _tree(root, dirs=12, per=100, nasty=False)
            fdir = d + "/found"
            _scan(root, fdir)
            os.makedirs(d + "/exp")
            lst = _export(fdir, root, d + "/exp", fmt, pack="zip", every=170)
            ctx = _ctx([lst], "--root", root, "--workers", str(workers))
            total = len(files)
            _run(ctx, "dry")
            assert _c(ctx, "dry")["ok"] == total
            v = RM.build_view(ctx)
            assert RM.gate(v) is None and RM.need_of(v) == total and RM.need_of(v, 100) == 100 and not v["del_resume"]
            # 먼저 N개: 정확히 그만큼
            box = []
            calls, undo = _counting(box)
            try:
                rc, _e = _run(ctx, "del", limit=100, hook=box.append)
                rec = _rec(ctx, "del")
                assert rc == 0 and rec["status"] == "stopped" and rec["why"] == "limit" and rec["c"]["deleted"] == 100, rec
                assert len(_left(root)) == total - 100 and rec["pos"] == 100 and rec["ranges"] == []
                v = RM.build_view(ctx)
                assert v["del_resume"] and v["del_next"] == 101 and v["left"] == total - 100 and RM.need_of(v, 250) == 250
                # 긴급 중단: 파일 하나마다 본다 — 멈춘 뒤 지운 수는 일꾼 수보다 많이 넘지 않고, 적힌 자리와 남은 파일이 맞는다
                del box[:]
                undo()
                calls2, undo = _counting(box, stop_at=300)
                rc, _e = _run(ctx, "del", hook=box.append)
                rec = _rec(ctx, "del")
                done = sum(rec["c"].values())
                assert rc == 3 and rec["status"] == "stopped" and rec["why"] == "user", rec
                assert 400 <= done <= 400 + workers and rec["c"]["deleted"] == done, (done, rec["c"])
                assert len(_left(root)) == total - done
                assert rec["pos"] + sum(b - a for a, b in rec["ranges"]) == done and rec["pos"] <= done
                if workers > 1:
                    assert rec["pos"] < done or rec["ranges"] == []
                # 이어 하기: 남은 줄만, 줄마다 한 번만
                del box[:]
                rc, _e = _run(ctx, "del", hook=box.append)
                rec = _rec(ctx, "del")
                assert rc == 0 and rec["status"] == "done" and rec["c"]["deleted"] == total and rec["c"]["gone"] == 0, rec["c"]
                assert rec["pos"] == total and rec["ranges"] == [] and not _left(root) and rec["runs"] == 3
                allc = dict(calls)
                for k, n in calls2.items():
                    allc[k] = allc.get(k, 0) + n
                assert len(allc) == total and set(allc.values()) == {1}, "지우는 호출은 줄마다 한 번"
            finally:
                undo()
            # 다 끝난 목록: 남은 줄이 없다고 알린다. --restart 면 처음부터(전부 '이미 없음' — 스스로 멈춤에 걸린다)
            v = RM.build_view(ctx)
            assert v["left"] == 0 and "남은 줄이 없습니다" in RM.gate(v) and not v["del_resume"]
            rc, _e = _run(ctx, "del", restart=True)
            rec = _rec(ctx, "del")
            assert rc == 3 and rec["why"] == "break" and rec["c"]["deleted"] == 0 and rec["c"]["gone"] >= FD.BREAK_AFTER, rec
        finally:
            shutil.rmtree(d, ignore_errors=True)

    # 프로세스가 죽은 경우 — 끝난 구간을 모르는 채(pos 만) 이어 하면 그 줄을 다시 보지만 '이미 없음'일 뿐, 다시 지우지 않는다
    d = tempfile.mkdtemp(prefix="iu2130d2_")
    try:
        root = d + "/nas"
        files = _tree(root, dirs=10, per=100, nasty=False)
        fdir = d + "/found"
        _scan(root, fdir)
        os.makedirs(d + "/exp")
        lst = _export(fdir, root, d + "/exp", "rmlist")
        ctx = _ctx([lst], "--workers", "4")
        _run(ctx, "dry")
        box = []
        calls, undo = _counting(box, stop_at=500, slow=0.0005)
        try:
            _run(ctx, "del", hook=box.append)
            rp = os.path.join(ctx.sdir, RM.REC["del"])
            rec = RM.read_json(rp)
            done0 = sum(rec["c"].values())
            # 지난번에 상태를 적지 못한 채 죽은 것처럼 — 적힌 자리를 300줄 앞으로 되돌리고, 끝난 구간도 알 수 없게 한다
            rec["pos"] = max(0, rec["pos"] - 300)
            lost = done0 - rec["pos"]
            rec["ranges"] = [[5, 3], "junk", [rec["pos"] + 10, rec["pos"] + 20]]     # 하나라도 이상하면 전부 버린다
            RM.write_json(rp, rec)
            assert RM.ranges_of(rec, len(files)) == [] and RM.build_view(ctx)["left"] == len(files) - rec["pos"]
            assert RM.run_worker(ctx.sdir, nonce="someone-else") == 5 and RM.read_json(rp)["pos"] == rec["pos"]
            assert lost >= 300 > FD.BREAK_AFTER
            _run(ctx, "del")                                  # 다시 보는 줄은 '이미 없음' — 스스로 멈춤에 걸리지 않는다
            rec2 = _rec(ctx, "del")
            assert rec2["status"] == "done" and rec2["c"]["deleted"] == len(files) and rec2["c"]["gone"] == lost, (rec2["c"], lost)
            assert not _left(root) and set(calls.values()) == {1} and len(calls) == len(files)
        finally:
            undo()
        # 이어 하는 중에 마운트가 풀려 있으면(전부 '이미 없음') 그래도 멈춘다 — 다만 처음부터 할 때보다 늦게(RESUME_GRACE 줄)
        root_b = d + "/nas_b"
        files_b = _tree(root_b, dirs=12, per=100, nasty=False)
        fdir_b = d + "/found_b"
        _scan(root_b, fdir_b)
        lst_b = _export(fdir_b, root_b, d + "/exp", "rmlist", name="b_rmlist.tsv")
        ctx_b = _ctx([lst_b], "--workers", "2")
        _run(ctx_b, "dry")
        _run(ctx_b, "del", limit=50)
        os.rename(root_b, root_b + ".away")
        os.makedirs(root_b)
        old_grace = RM.RESUME_GRACE
        try:
            RM.RESUME_GRACE = 600
            rc, _e = _run(ctx_b, "del")
            rb = _rec(ctx_b, "del")
            assert rc == 3 and rb["why"] == "break" and rb["c"]["deleted"] == 50, rb
            assert 600 <= rb["c"]["gone"] <= 600 + 2 * RM.BATCH and len(_left(root_b + ".away")) == len(files_b) - 50
        finally:
            RM.RESUME_GRACE = old_grace
        # 목록 파일이 바뀌면(다른 지문) 지난 검증·진행은 없는 것으로 본다
        os.utime(lst, (5, 5))
        ctx2 = _ctx([lst])
        v = RM.build_view(ctx2)
        assert ctx2.fid != ctx.fid and v["dry"] is None and v["del"] is None and v["total"] is None and RM.gate(v) is not None
        # 다른 범위로 부르면 마찬가지
        os.makedirs(d + "/other")
        ctx3 = _ctx([lst], "--root", d + "/other")
        assert RM.gate(RM.build_view(ctx3)) is not None
    finally:
        shutil.rmtree(d, ignore_errors=True)

    # 끊긴·깨진 압축 목록은 명령을 받을 때(작은 목록)나 세는 단계에서 걸린다 — 한 줄도 지우기 전에
    d = tempfile.mkdtemp(prefix="iu2130d3_")
    try:
        root = d + "/nas"
        files = _tree(root, dirs=30, per=100, nasty=False)
        fdir = d + "/found"
        _scan(root, fdir)
        os.makedirs(d + "/exp")
        lst = _export(fdir, root, d + "/exp", "rmlist", pack="gz")
        raw = open(lst, "rb").read()
        assert len(gzip.decompress(raw)) > 2 * 65536, len(gzip.decompress(raw))
        with open(d + "/tiny_rmlist.tsv.gz", "wb") as fh:
            fh.write(raw[:200])
        try:
            _ctx([d + "/tiny_rmlist.tsv.gz"])
            raise AssertionError("끊긴 목록을 받았다")
        except RM.ListError as e:
            assert "끝까지 읽지 못했습니다" in str(e), e
        with open(d + "/cut_rmlist.tsv.gz", "wb") as fh:
            fh.write(raw[:len(raw) * 4 // 5])
        ctx = _ctx([d + "/cut_rmlist.tsv.gz"])
        rc, eng = _run(ctx, "dry")
        assert rc == 1 and eng.final == "error" and eng.total is None and _rec(ctx, "dry") is None and _left(root) == set(files)
        assert "끝까지 읽지 못했습니다" in eng.error and "cut_rmlist.tsv.gz" in eng.error, eng.error
        bad = bytearray(raw)
        for i in range(len(raw) // 2, len(raw) // 2 + 64):
            bad[i] ^= 0xFF
        with open(d + "/bad_rmlist.tsv.gz", "wb") as fh:
            fh.write(bytes(bad))
        ctx = _ctx([d + "/bad_rmlist.tsv.gz"])
        rc, eng = _run(ctx, "dry")
        assert rc == 1 and eng.final == "error" and _left(root) == set(files), eng.error
        lv = RM.read_json(os.path.join(ctx.sdir, RM.LIVE))
        assert lv["status"] == "error" and lv["error"], lv
        # 센 뒤에 목록이 바뀌면(같은 크기·시각으로 바꿔치기) 줄 수가 달라 멈춘다
        ctx = _ctx([lst])
        _run(ctx, "dry")
        cp = os.path.join(ctx.sdir, RM.COUNT)
        cnt = RM.read_json(cp)
        cnt["per"][0] -= 3
        cnt["total"] -= 3
        RM.write_json(cp, cnt)
        rc, eng = _run(ctx, "dry", restart=True)
        assert rc == 1 and "센 때와 다릅니다" in eng.error, eng.error
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("D 긴급 중단·이어 하기: 끝난 구간 다루기(무작위 300번) · 먼저 100개 · 파일 하나마다 멈춤 · 줄마다 한 번만(일꾼 1·3·4) · 죽은 뒤 · 바뀐 목록 · 끊긴 압축 OK")


# ---------------------------------------------------------------- E
def check_e_break_retry() -> None:
    d = tempfile.mkdtemp(prefix="iu2130e_")
    try:
        # (1) 마운트가 풀린 것처럼 — 범위 폴더는 있는데 파일이 하나도 없다: 처음 200줄에서 멈춘다
        root = d + "/nas"
        files = _tree(root, dirs=14, per=100, nasty=True)
        fdir = d + "/found"
        _scan(root, fdir)
        os.makedirs(d + "/exp")
        lst = _export(fdir, root, d + "/exp", "rmlist", pack="gz")
        total = len(files)
        ctx = _ctx([lst])
        _run(ctx, "dry")
        os.rename(root, root + ".away")
        os.makedirs(root)
        rc, eng = _run(ctx, "del")
        rec = _rec(ctx, "del")
        assert rc == 3 and rec["why"] == "break" and "하나도 지우지 못해" in rec["note"] and rec["c"]["deleted"] == 0, rec
        assert FD.BREAK_AFTER <= sum(rec["c"].values()) <= FD.BREAK_AFTER + 4 * RM.BATCH and rec["c"]["gone"] == sum(rec["c"].values())
        ctx_k = _ctx([lst], "--keep-going")
        rc, _e = _run(ctx_k, "del", restart=True)
        assert rc == 0 and _c(ctx_k, "del")["gone"] == total
        os.rmdir(root)
        os.rename(root + ".away", root)
        # (2) 지우지 못함이 절반을 넘으면 멈춘다(앞의 300개는 지워져서 첫 규칙에는 걸리지 않는다)
        orig = FD.unlink_one
        n, lock = [0], threading.Lock()

        def some(dfd, name):
            with lock:
                n[0] += 1
                ok = n[0] <= 300
            return orig(dfd, name) if ok else (FD.FAILED, "PermissionError: Permission denied")
        FD.unlink_one = some
        try:
            rc, _e = _run(ctx, "del", restart=True)
            rec = _rec(ctx, "del")
            assert rc == 3 and rec["why"] == "break" and "절반을 넘어" in rec["note"] and rec["c"]["deleted"] == 300, rec
            assert FD.BREAK_FAILS <= rec["c"]["failed"] <= FD.BREAK_FAILS + 4 * RM.BATCH and len(_left(root)) == total - 300
            assert rec["reasons"][0][:2] == ["failed", "PermissionError: Permission denied"] and rec["reasons"][0][2] == rec["c"]["failed"]
            # --keep-going 이면 끝까지 간다 · 지우지 못한 줄은 같은 형식의 목록으로 남는다(처음부터 다시 하면 새로 쓴다)
            FD.unlink_one = lambda dfd, name: (FD.FAILED, "PermissionError: Permission denied")
            rc, _e = _run(ctx_k, "del", restart=True)
            c = _c(ctx_k, "del")
            assert rc == 0 and c["failed"] == total - 300 and c["gone"] == 300 and len(_left(root)) == total - 300, c
        finally:
            FD.unlink_one = orig
        keep = _left(root)
        retry = os.path.join(ctx.sdir, RM.RETRY_TSV)
        srcs, ents = _entries(retry)
        assert srcs[0]["fmt"] == "rmlist" and srcs[0]["root"] == root and len(ents) == total - 300
        assert {RM.untsv(e.split(b"\t", 3)[3]) for _f, e in ents} == keep
        skip = open(os.path.join(ctx.sdir, RM.SKIP["del"]), "rb").read()
        assert skip.count(b"\n") == total - 300 and skip.startswith(b"failed\tPermissionError: Permission denied\t/")
        rctx = _ctx([retry])
        _run(rctx, "dry")
        rc, _e = _run(rctx, "del")
        assert rc == 0 and _c(rctx, "del")["deleted"] == total - 300 and not _left(root)
    finally:
        shutil.rmtree(d, ignore_errors=True)

    # (3) 표·경로 목록의 다시 시도할 목록도 제 형식으로 — 깨기 쉬운 이름 그대로
    for fmt, name in (("csv", RM.RETRY_CSV), ("paths0", RM.RETRY_P0)):
        d = tempfile.mkdtemp(prefix="iu2130e3_")
        try:
            lst, root, files = _scenario(d, fmt)
            ctx = _ctx([lst], "--root", root, "--keep-going")
            _run(ctx, "dry")
            ok = _c(ctx, "dry")["ok"]
            orig = FD.unlink_one
            FD.unlink_one = lambda dfd, name: (FD.FAILED, "OSError: Stale file handle")
            try:
                _run(ctx, "del")
            finally:
                FD.unlink_one = orig
            assert _c(ctx, "del")["failed"] == ok
            rctx = _ctx([os.path.join(ctx.sdir, name)], "--root", root)
            _run(rctx, "dry")
            assert _c(rctx, "dry")["ok"] == ok
            _run(rctx, "del")
            assert _c(rctx, "del")["deleted"] == ok and len(_left(root)) == len(files) - ok
        finally:
            shutil.rmtree(d, ignore_errors=True)

    # (4) 건너뛴 기록의 상한 — 넘는 것은 수만 센다
    d = tempfile.mkdtemp(prefix="iu2130e4_")
    old = RM.SKIP_LOG_MAX
    try:
        root = d + "/nas"
        os.makedirs(root)
        with open(d + "/x_paths.txt", "w") as fh:
            fh.write("".join("relative/%d\n" % i for i in range(1000)))
        RM.SKIP_LOG_MAX = 300
        ctx = _ctx([d + "/x_paths.txt"], "--root", root)
        _run(ctx, "dry")
        rec = _rec(ctx, "dry")
        assert rec["c"]["bad"] == 1000 and rec["logged"] == 300 and rec["log_dropped"] == 700
        assert open(os.path.join(ctx.sdir, RM.SKIP["dry"]), "rb").read().count(b"\n") == 300
        assert "300" in "\n".join(RM.report_lines({"lists": [], "sources": ctx.sources}, None, rec, ctx.sdir))
    finally:
        RM.SKIP_LOG_MAX = old
        shutil.rmtree(d, ignore_errors=True)

    # (5) 검증 없이는 지우지 않는다 — 화면을 거치지 않고 작업 프로세스의 일을 바로 시켜도
    d = tempfile.mkdtemp(prefix="iu2130e5_")
    try:
        lst, root, files = _scenario(d, "rmlist")
        ctx = _ctx([lst])
        rc, eng = _run(ctx, "del")
        assert rc == 1 and "먼저 검증" in eng.error and _left(root) == set(files)
        _run(ctx, "dry", limit=10)                                   # 앞의 10줄만 검증해도 된다 — 그 사실을 확인 화면이 알린다
        v = RM.build_view(ctx)
        assert _rec(ctx, "dry")["why"] == "limit" and RM.gate(v) is None
        assert UI.num(len(files)) in UI.part_text(v) and "10줄만" in UI.part_text(v), UI.part_text(v)
        assert any("10줄만" in ln for ln in UI.confirm_lines(v, len(files), "x", "", 100))
        dp = os.path.join(ctx.sdir, RM.REC["dry"])
        good = RM.read_json(dp)
        RM.write_json(dp, dict(good, status="error"))               # 오류로 끝난 검증은 인정하지 않는다(화면도 작업 프로세스도)
        assert "오류로 끝났습니다" in RM.gate(RM.build_view(ctx))
        rc, eng = _run(ctx, "del")
        assert rc == 1 and "먼저 검증" in eng.error and _left(root) == set(files)
        RM.write_json(dp, good)
        # 확인받은 줄 수와 작업 프로세스가 실제로 처리할 줄 수가 다르면(그 사이 상태가 바뀜) 지우지 않는다
        job = RM.make_job(ctx, "del", None, False, need=len(files) - 1)
        eng = RM.Engine(ctx.sdir, job)
        old = {x: signal.getsignal(x) for x in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)}
        try:
            rc = eng.run()
        finally:
            for x, h in old.items():
                signal.signal(x, h)
        assert rc == 1 and "확인한 줄 수" in eng.error and _left(root) == set(files), eng.error
        assert RM.Engine(ctx.sdir, dict(job, rate=50)).batch == 12 and RM.Engine(ctx.sdir, dict(job, rate=2)).batch == 1
        assert RM.Engine(ctx.sdir, dict(job, rate=None)).batch == RM.BATCH
        os.chmod(lst, 0o600)
        # 상태를 적지 못하면 멈춘다(어디까지 했는지 모르게 되므로)
        orig = RM.write_json
        n = [0]

        def flaky(path, obj, sync=False):
            if path.endswith(RM.REC["del"]):
                n[0] += 1
                if n[0] >= 1:
                    raise OSError(28, "No space left on device")
            return orig(path, obj, sync)
        slow_orig = FD.unlink_one
        FD.unlink_one = lambda dfd, name: (time.sleep(0.004), slow_orig(dfd, name))[1]
        RM.write_json = flaky
        try:
            rc, eng = _run(ctx, "del")
        finally:
            RM.write_json = orig
            FD.unlink_one = slow_orig
        assert rc == 1 and eng.final == "error" and "상태를 적지 못해" in eng.error and len(_left(root)) > 0, (rc, eng.error)
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("E 스스로 멈춤(풀린 마운트 · 절반 넘게 실패) · --keep-going · 다시 시도할 목록(형식 3가지) · 기록 상한 · 검증 없이는 안 지움 · 상태를 못 적으면 멈춤 OK")


# ---------------------------------------------------------------- F
def _cli(*args, timeout=120, env=None):
    e = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONPATH=REPO)
    e.update(env or {})
    p = subprocess.run([sys.executable, "-m", "isilon_usage", "rmlist"] + list(args) + ["--lang", "ko"], cwd=REPO, env=e,
                       stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
    return p.returncode, p.stdout.decode("utf-8", "replace"), p.stderr.decode("utf-8", "replace")


def _status(lst):
    rc, out, err = _cli(lst, "--status", "--json")
    assert rc == 0, (rc, err)
    return json.loads(out)


def _wait(cond, secs=30.0, step=0.05):
    t0 = time.monotonic()
    while time.monotonic() - t0 < secs:
        v = cond()
        if v:
            return v
        time.sleep(step)
    raise AssertionError("기다리다 시간이 지남")


def check_f_cli() -> None:
    d = tempfile.mkdtemp(prefix="iu2130f_")
    try:
        root = d + "/nas"
        files = _tree(root, dirs=20, per=150, nasty=False)
        total = len(files)
        fdir = d + "/found"
        _scan(root, fdir)
        os.makedirs(d + "/exp")
        lst = _export(fdir, root, d + "/exp", "rmlist", pack="gz")
        lp = _export(fdir, root, d + "/exp", "paths")
        sdir = lst + ".rmlist"
        # 범위: 경로 목록은 주지 않으면 추천하고 끝낸다 · 전용 목록은 머리말에서
        rc, out, err = _cli(lp, "--dry-run")
        assert rc == 2 and "--root" in err and ("--root '%s'" % root) in err and not os.path.exists(lp + ".rmlist/" + RM.JOB), err
        rc, out, err = _cli(lst, "--delete", "--confirm", str(total))
        assert rc == 2 and "먼저 검증" in err and _left(root) == set(files)
        # 추천해 주는 --root 는 셸에 그대로 붙여 넣어도 그 폴더 이름일 뿐이다(폴더 이름은 NAS 를 쓰는 누구나 짓는다)
        evil = d + "/evil'$(touch " + d + "/PWNED)`id`/sub"
        os.makedirs(evil)
        with open(d + "/evil_paths.txt", "wb") as fh:
            fh.write(os.fsencode(evil) + b"/a\n" + os.fsencode(evil) + b"/b\n")
        rc, out, err = _cli(d + "/evil_paths.txt", "--dry-run")
        arg = err.split("--root ", 2)[-1].strip()
        assert rc == 2 and arg.startswith("'"), err
        echoed = subprocess.run(["sh", "-c", "printf %s " + arg], stdout=subprocess.PIPE, cwd=d).stdout
        assert echoed == os.fsencode(evil) and not os.path.exists(d + "/PWNED"), (arg, echoed)
        ctl = d + "/ctl\x1b[2J\x07dir"
        os.makedirs(ctl)
        with open(d + "/ctl_paths.txt", "wb") as fh:
            fh.write(os.fsencode(ctl) + b"/a\n")
        rc, out, err = _cli(d + "/ctl_paths.txt", "--dry-run")
        assert rc == 2 and "적을 수 없는 글자" in err and "\x1b" not in err and "\x07" not in err, repr(err)
        assert subprocess.run(["sh", "-c", "printf %s " + RM.shq("a'b $(x) `y` \\ \n!")], stdout=subprocess.PIPE).stdout == b"a'b $(x) `y` \\ \n!"
        # 보기만 하는 명령은 아무것도 만들지 않는다 · 할 일 없이 --detach 만 주면 안내하고 끝낸다
        rc, out, err = _cli("--state", d + "/nothing-here", "--status")
        assert rc == 3 and "아직 시작한 작업이 없습니다" in err and not os.path.exists(d + "/nothing-here")
        assert not RM.is_running(d + "/exp") and not os.path.exists(d + "/exp/" + RM.LOCK)
        rc, out, err = _cli(lst, "--detach")
        assert rc == 2 and "--dry-run" in out
        rc, out, err = _cli(lst)                                           # 터미널이 아니면 메뉴 대신 안내
        assert rc == 2 and "--dry-run" in out
        rc, out, err = _cli(lst, "--dry-run", "--delete")
        assert rc == 2
        # 검증 → 상태 → 틀린 확인 수 → 먼저 100개 → 전부
        rc, out, err = _cli(lst, "--dry-run", "--no-tui", "--interval", "1")
        assert rc == 0 and "검증 결과" in out and ("지울 수 있음" in out) and UI.num(total) in out, (rc, out[-400:], err)
        st = _status(lst)
        assert st["total"] == total and st["dry"]["c"]["ok"] == total and st["can_delete"] and not st["running"] and st["root"] == root
        rc, out, err = _cli(lst, "--status")
        assert rc == 0 and "끝남" in out and "검증 결과" in out
        for bad in ([], ["--confirm", "5"], ["--confirm", str(total + 1)]):
            rc, out, err = _cli(lst, "--delete", *bad)
            assert rc == 2 and ("--confirm %d" % total) in err and _left(root) == set(files), (bad, err)
        rc, out, err = _cli(lst, "--delete", "--limit", "100", "--confirm", "100", "--no-tui")
        assert rc == 0 and "정한 수만큼" in out and len(_left(root)) == total - 100, (rc, out[-300:], err)
        assert _status(lst)["left"] == total - 100
        # 다른 터미널의 긴급 중단 · 일시정지 — 속도 상한을 걸어 도는 동안에
        left = total - 100
        rc, out, err = _cli(lst, "--delete", "--confirm", str(left), "--rate", "400", "--detach")
        assert rc == 0 and "--stop" in out and RM.is_running(sdir), (rc, out, err)
        rc, out, err = _cli(lst, "--delete", "--confirm", str(left), "--detach")      # 도는 중에 또 시작하지 않는다(0 이 아님)
        assert rc == 3 and "이미 작업이 돌고 있습니다" in err and "--stop" not in out
        _wait(lambda: _status(lst)["live"]["done"] >= 300)
        rc, out, err = _cli(lst, "--pause")
        assert rc == 0
        _wait(lambda: _status(lst)["live"]["status"] == "paused")
        time.sleep(0.6)                                     # 손에 든 묶음이 끝나고 나면 더 나아가지 않는다
        a = _status(lst)["live"]["done"]
        time.sleep(1.2)
        assert _status(lst)["live"]["done"] == a and RM.is_running(sdir)
        rc, out, err = _cli(lst, "--unpause")
        _wait(lambda: _status(lst)["live"]["done"] > a)
        t0 = time.monotonic()
        rc, out, err = _cli(lst, "--stop")
        took = time.monotonic() - t0
        assert rc == 0 and "멈췄습니다" in out and not RM.is_running(sdir) and took < 10, (rc, out, took)
        st = _status(lst)
        done = st["live"]["done"]
        assert st["live"]["status"] == "stopped" and st["live"]["why"] == "user" and 400 < done < total, st["live"]
        assert len(_left(root)) == total - done and st["left"] == total - done and st["del"]["c"]["deleted"] == done
        rc, out, err = _cli(lst, "--stop")
        assert rc == 3 and "돌고 있는 작업이 없습니다" in err
        # 화면(명령)을 죽여도 작업은 계속 돈다 · 작업 프로세스가 신호로 서면 '멈춤', 강제로 죽으면 '끊김'으로 보이고 이어 할 수 있다
        left = total - done
        e = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONPATH=REPO)
        front = subprocess.Popen([sys.executable, "-m", "isilon_usage", "rmlist", lst, "--delete", "--confirm", str(left),
                                  "--rate", "400", "--no-tui", "--lang", "ko"], cwd=REPO, env=e, stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        _wait(lambda: RM.is_running(sdir) and (_status(lst)["live"] or {}).get("pid"))
        pid = _status(lst)["live"]["pid"]
        front.kill()
        front.wait()
        d0 = _status(lst)["live"]["done"]
        _wait(lambda: _status(lst)["live"]["done"] > d0 + 100)
        assert RM.is_running(sdir)
        os.kill(pid, signal.SIGTERM)
        _wait(lambda: not RM.is_running(sdir))
        st = _status(lst)
        assert st["live"]["status"] == "stopped" and st["live"]["why"] == "signal" and len(_left(root)) == st["left"], st["live"]
        rc, out, err = _cli(lst, "--delete", "--confirm", str(st["left"]), "--rate", "400", "--detach")
        pid = _wait(lambda: (_status(lst)["live"] or {}).get("pid") if RM.is_running(sdir) else None)
        _wait(lambda: _status(lst)["live"]["done"] > st["live"]["done"] + 150)
        os.kill(pid, signal.SIGKILL)
        _wait(lambda: not RM.is_running(sdir))
        st = _status(lst)
        UI.set_lang("ko")
        assert st["live"]["status"] in RM.ACTIVE and UI.status_of(st)[0] == "??" and not st["running"], st["live"]["status"]
        remain = len(_left(root))
        assert 0 < remain <= st["left"] <= remain + 4 * RM.BATCH, (remain, st["left"])
        rc, out, err = _cli(lst, "--delete", "--confirm", str(st["left"]), "--no-tui", "--keep-going")
        st2 = _status(lst)
        assert rc == 0 and not _left(root) and st2["live"]["status"] == "done", (rc, out[-300:], err)
        c = st2["del"]["c"]
        # 강제로 죽기 직전(마지막으로 상태를 적은 뒤)에 지운 줄은 '지움'으로 적히지 못했다 — 이어 할 때 '이미 없음'으로 세어진다.
        # 다시 지우는 것은 없고, 두 수의 합이 목록의 줄 수다
        assert c["deleted"] + c["gone"] == total and c["gone"] == st["left"] - remain and c["failed"] == 0, c
        log = [json.loads(x) for x in open(os.path.join(sdir, RM.RUNLOG), encoding="ascii")]
        assert [x["event"] for x in log].count("start") >= 5 and log[-1]["status"] == "done" and log[-1]["by"].endswith("(uid %d)" % os.geteuid())
        assert oct(os.stat(sdir).st_mode & 0o777) == "0o700"
        # 폴더로 주기 · 여러 개 주기 · 상태 폴더만 주기
        os.makedirs(d + "/many")
        root2 = d + "/nas2"
        files2 = _tree(root2, dirs=4, per=60, nasty=True)
        fdir2 = d + "/found2"
        _scan(root2, fdir2)
        z = _export(fdir2, root2, d + "/many", "rmlist", pack="zip", every=40)
        with zipfile.ZipFile(z) as zf:
            zf.extractall(d + "/many")
        os.unlink(z)
        rc, out, err = _cli(d + "/many", "--dry-run", "--no-tui")
        assert rc == 0 and _status(d + "/many")["nsrc"] == -(-len(files2) // 40), (rc, err)
        rc, out, err = _cli("--state", d + "/many.rmlist", "--delete", "--confirm", str(len(files2)), "--no-tui")
        assert rc == 0 and not _left(root2), (rc, out[-300:], err)
        # 영어(터미널이 한글을 못 쓸 때) — 한글이 섞이지 않는다
        e2 = {"LANG": "C", "LC_ALL": "C"}
        p = subprocess.run([sys.executable, "-m", "isilon_usage", "rmlist", lst, "--status"], cwd=REPO, stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, env=dict(os.environ, PYTHONPATH=REPO, PYTHONIOENCODING="ascii", **e2))
        assert p.returncode == 0 and b"finished" in p.stdout and not re.search(rb"[^\x00-\x7f]", p.stdout), p.stdout[-300:]
    finally:
        try:
            for nm in os.listdir(d + "/exp"):
                if nm.endswith(".rmlist") and RM.is_running(os.path.join(d, "exp", nm)):
                    RM.send_ctl(os.path.join(d, "exp", nm), "stop")
        except OSError:
            pass
        shutil.rmtree(d, ignore_errors=True)
    print("F 명령: 범위 추천 · 검증 먼저 · 확인 수 · 먼저 100개 · 다른 터미널의 일시정지·긴급 중단 · 명령이 죽어도 계속 · 신호·강제 종료 뒤 이어 하기 · 폴더·상태 폴더 · 영어 OK")


# ---------------------------------------------------------------- G
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def _dw(s):
    """글의 표시 폭 — 화면 모듈의 계산과 따로(한글·전각은 두 칸)."""
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in s)


def _view(mode="del", status="running", **kw):
    lv = {"mode": mode, "status": status, "why": kw.pop("why", None), "total": 100000000, "done": 42712345, "secs": 5025,
          "c": {"deleted": 41998201, "ok": 41998201, "gone": 612004, "changed": 98110, "notfile": 12, "unsafe": 826,
                "failed": 1204, "bad": 0}, "bytes": 4200000000000, "rate": 2481, "avg": 2390, "eta": 23100,
          "hist": [100 + (i * 37) % 2400 for i in range(60)], "workers": 4, "rate_cap": None, "limit": None,
          "cur": "/mnt/nas01/projects/team1/run_0042/out/result_00012345.dat", "src": {"i": 41, "n": 100},
          "count": {"src": 3, "nsrc": 100, "n": 3999999},
          "reasons": [["failed", "PermissionError: Permission denied", 1180, "/mnt/nas01/projects/x/y/z.dat"],
                      ["unsafe", "폴더가 아님(링크로 바뀜)", 826, "/mnt/nas01/projects/q/w.tmp"]]}
    lv.update(kw.pop("live", {}))
    v = {"version": "2.13.0", "sdir": "/data/export/0012/found_scan12_rmlist.tsv.gz.rmlist", "lists_label": "found_scan12_rmlist.tsv.gz",
         "nsrc": 100, "total": 100000000, "root": "/mnt/nas01/projects", "level": "meta", "before_text": "", "by": "root(uid 0)",
         "running": status in RM.ACTIVE, "live": lv, "count": {"total": 100000000},
         "dry": {"status": "done", "updated": 1796000000, "c": {"ok": 99870112, "gone": 100, "changed": 129788}},
         "del": {"status": "stopped", "updated": 1796000000, "pos": 42712345, "c": lv["c"]}, "can_delete": True,
         "del_resume": True, "del_next": 42712346, "left": 57287655, "quick": 100, "trial": 100, "bulk": False,
         "files": {"sdir": "/data/export/x.rmlist", "skip": "/data/export/x.rmlist/del_skipped.tsv", "runlog": "/data/export/x.rmlist/run.log"}}
    v.update(kw)
    return v


def check_g_ui() -> None:
    nasty = ["/mnt/한글 폴더/파일 이름이 아주 긴 것" + "가나다" * 80 + ".dat", "/mnt/a\x1b[2Jb\x07c\r\nd\te", "/mnt/é​‮/x",
             "/mnt/" + "w" * 500, "/mnt/\udcff\udce9/bad-bytes", ""]
    frames = 0
    for lang in ("ko", "en"):
        UI.set_lang(lang)
        for cols in (40, 64, 72, 80, 96, 100, 132, 250):
            w = UI.screen_width(cols)
            assert UI.MIN_W <= w <= UI.MAX_W
            for rows in (20, 24, 30, 50):
                for color in (False, True):
                    screens = []
                    for st, why in (("running", None), ("paused", None), ("stopping", None), ("counting", None), ("starting", None),
                                    ("done", None), ("error", None), ("stopped", "user"), ("stopped", "break"), ("stopped", "limit")):
                        for mode in ("del", "dry"):
                            for cur in nasty[:3] if color else nasty:
                                v = _view(mode, st, why=why, root=cur or "/mnt/nas01/projects", lists_label=cur or "x_rmlist.tsv",
                                          live={"cur": cur, "note": (nasty[0] if st == "stopped" else None),
                                                "error": ("OSError: boom " * 20 if st == "error" else None),
                                                "reasons": [["failed", "OSError: " + cur, 7, cur]]})
                                screens.append(UI.monitor_lines(v, cols, rows, color, color))
                                screens.append(UI.monitor_lines(v, cols, rows, color, color, "logs"))
                    dead = _view("del", "running")
                    dead["running"] = False
                    screens.append(UI.monitor_lines(dead, cols, rows, color, color))
                    for v in (_view(), _view(dry=None, can_delete=False, total=None, **{"del": None}), _view(level="path", before_text="2025-01-01 00:00:00"),
                              _view(level="mixed", del_resume=False, bulk=True)):
                        for msg in (None, RM.gate({"count": None, "dry": None}), nasty[1], "x" * 400):
                            screens.append(UI.menu_lines(v, cols, rows, color, color, msg))
                        screens.append(UI.confirm_lines(v, 57287655, "이어서 지우기", "5728", cols, color, color, None))
                        screens.append(UI.confirm_lines(v, 100, nasty[0], "", cols, color, color, nasty[1]))
                    screens.append(UI.text_lines("결과와 기록", [nasty[0], "", "a" * 300] + ["line %d" % i for i in range(80)], cols, rows, color, color))
                    for lines in screens:
                        frames += 1
                        for ln in lines:
                            plain = _ANSI.sub("", ln)
                            assert _dw(plain) == w, (lang, cols, rows, _dw(plain), w, plain)
                            assert plain[0] in "+|" and plain[-1] in "+|" and not re.search(r"[\x00-\x1f\x7f]", plain), repr(plain)
                            if not color:
                                assert ln == plain
                        assert len(lines) <= 60
    # 틀과 화면의 말에는 폭이 모호한 글자(가운뎃점·줄표·화살표·선 그리기)를 쓰지 않는다 — 터미널마다 한 칸 또는 두 칸이다
    UI.set_lang("ko")
    texts = list(UI.EN) + list(UI.BANNER) + [UI.RAMP] + list(UI.WHY.values()) + [x[1] for x in UI.LABELS]
    framed = [k for k in UI.EN if not k.startswith("--") and "python3 -m" not in k]
    # 가운뎃점이 든 말은 틀 밖에 한 줄로 찍는 것 둘뿐이다(명령의 거절 사유)
    assert sorted(k for k in UI.EN if "·" in k) == sorted(k for k in UI.EN if ".txt · .csv" in k or "paths · paths0" in k)
    plain_screens = (UI.monitor_lines(_view(), 100, 40) + UI.menu_lines(_view(bulk=True), 100, 40) + UI.confirm_lines(_view(bulk=True), 5, "x", "", 100)
                     + UI.monitor_lines(_view("dry", "stopped", why="break", live={"note": RM.gate({"count": 1, "dry": {"c": {}}})}), 100, 40))
    for t in plain_screens + [k for k in framed if "·" not in k]:
        amb = [ch for ch in t if unicodedata.east_asian_width(ch) == "A"]
        assert not amb, (t, amb)
    for t in texts:
        assert not any(0x2500 <= ord(ch) <= 0x259F for ch in t), t
    # 영어: 화면의 말은 모두 옮겨지고(한글이 남지 않는다) 아스키뿐이다
    UI.set_lang("en")
    for lines in (UI.monitor_lines(_view(), 100, 40), UI.monitor_lines(_view("dry", "stopped", why="break"), 100, 40),
                  UI.menu_lines(_view(bulk=True), 100, 40), UI.confirm_lines(_view(bulk=True), 5, UI.T("전부 지우기"), "", 100),
                  UI.monitor_lines(_view(), 100, 40, False, False, "logs")):
        for ln in lines:
            assert not re.search(r"[^\x20-\x7e]", ln), ln
    UI.set_lang("ko")
    for f in ("rmlist.py", "rmlistui.py"):
        src = _read(f)
        for m in re.finditer(r'\bT\(\s*((?:"(?:[^"\\]|\\.)*"\s*)+)', src):
            lit = "".join(json.loads(x) for x in re.findall(r'"(?:[^"\\]|\\.)*"', m.group(1)))
            assert lit in UI.EN or not re.search("[가-힣]", lit), "영어 문구 없음: " + lit
    for ko, en in UI.EN.items():
        assert ko.count("%") == en.count("%") and re.findall(r"%[sd]", ko) == re.findall(r"%[sd]", en), ko
    for key, ko, _s in UI.LABELS:
        assert ko in UI.EN and key in RM.KEYS
    for w in ("크기나 소유자가 목록과 다름", "수정 시각이 목록과 다름", "기준 시각 뒤에 수정됨", "폴더", "링크", "특수 파일", "칸이 모자람",
              "크기나 소유자 값이 숫자가 아님", "절대 경로가 아님", "끝이 잘린 줄", "나타낼 수 없는 이름(표에는 바꾼 글자로 적힘)"):
        assert w in UI.EN and ('"%s"' % w) in _read("rmlist.py"), w
    UI.set_lang("en")
    assert UI.why_text("폴더가 아님(링크로 바뀜): team2") == "not a directory (became a link): team2"
    assert UI.why_text("PermissionError: Permission denied") == "PermissionError: Permission denied"
    UI.set_lang("ko")
    # 글자 폭 · 자르기 · 수
    assert UI.width("가a나") == 5 and UI.clip("가나다라", 5) in ("가..", "가나.") and UI.width(UI.clip("가나다라마바사", 7)) <= 7
    assert UI.tail("/a/b/c/파일.dat", 9).endswith(".dat") and UI.width(UI.tail("/a/b/c/파일.dat", 9)) <= 9 and UI.tail("abc", 10) == "abc"
    assert UI.clean("a\x1b[2J\tb́\udcff") == "a?[2J?b??" and UI.wrap("가나다라마", 4) == ["가나", "다라", "마"]
    assert UI.num(1234567) == "1,234,567" and UI.size_text(1536) == "1.50 KiB" and UI.size_text(5) == "5 B" and UI.clock(90061) == "1일 01:01:01"
    assert UI.dur_text(23100) == "6시간 25분" and UI.dur_text(59) == "59초" and UI.dur_text(None) == "-"
    assert UI.bar(0, 10) == ("", "." * 10) and UI.bar(1, 10) == ("#" * 10, "") and UI.bar(0.001, 10)[0] == "#" and UI.bar(0.9999, 10)[0] == "#" * 9
    assert UI.spark([0, 5, 10], 10) == " =#" and UI.spark([], 5) == "" and len(UI.spark(list(range(100)), 40)) == 40
    # 글쇠: 한꺼번에 들어온 수(붙여넣기) · 화살표 버리기 · 한글 자판
    assert UI.parse_keys("9900\r") == ["9", "9", "0", "0", "enter"] and UI.parse_keys("\x1b[A\x1b[1;5Cq\x1bOPs") == ["q", "s"]
    assert UI.parse_keys("\x1b") == ["esc"] and UI.parse_keys("ㄴㅔㅂㅡㅣ") == ["s", "p", "q", "m", "l"] and UI.parse_keys("S\x7f\x03") == ["s", "bs", "ctrl-c"]
    # 작은 터미널에서도 맨 아래의 글쇠 안내(긴급 중단)가 잘리지 않는다 — 줄 수에 맞춰 덜어 낸다
    for lang in ("ko", "en"):
        UI.set_lang(lang)
        for rows in (24, 25, 28, 30, 31, 32, 40):
            for v in (_view(), _view("del", "stopped", why="break", live={"note": "x" * 300}), _view("dry", "paused")):
                for panel in (None, "logs"):
                    lines = UI.monitor_lines(v, 100, rows, False, False, panel)
                    assert len(lines) <= rows - 1, (lang, rows, panel, len(lines))
                    assert ("[S]" in lines[-3] or "[M]" in lines[-2]) and lines[-1].startswith("+="), lines[-3:]
            assert len(UI.menu_lines(_view(), 100, rows)) <= rows - 1 and len(UI.confirm_lines(_view(bulk=True), 5, "x", "", 100, rows=rows)) <= rows - 1
    UI.set_lang("ko")
    assert len(UI.monitor_lines(_view(), 100, 50)) > len(UI.monitor_lines(_view(), 100, 24)) and "|_| \\_\\_|" in "".join(UI.menu_lines(_view(), 100, 40))
    assert UI.num(float("inf")) == "-" and UI.num(float("nan")) == "-" and UI.clock(float("inf")) == "--:--:--" and UI.num("abc") == "-"
    buf = io.StringIO()
    real, sys.stdout = sys.stdout, buf
    try:
        RM.say("a\x1b[2Jb\x07c\nnext\tline")
    finally:
        sys.stdout = real
    assert buf.getvalue() == "a?[2Jb?c\nnext?line\n", repr(buf.getvalue())
    items = UI.menu_items(_view(can_delete=False))
    assert [i[0] for i in items] == ["1", "2", "3", "4", "5", "0"] and [i[3] for i in items] == [True, True, False, False, True, True]
    assert UI.menu_items(_view())[3][1] == "이어서 지우기" and UI.menu_items(_view(del_resume=False))[3][1] == "전부 지우기"

    # 가상 터미널에서 실제로: 메뉴 → 1(검증) → 끝남 → 메뉴 → 0. 화면을 켜고 끈 뒤 터미널을 되돌린다
    import pty
    import select
    d = tempfile.mkdtemp(prefix="iu2130g_")
    try:
        lst, root, files = _scenario(d, "rmlist", pack="gz")
        env = dict(os.environ, PYTHONPATH=REPO, LANG="C.UTF-8", LC_ALL="C.UTF-8", TERM="xterm", COLUMNS="100", LINES="40")
        pid, fd = pty.fork()
        if pid == 0:
            os.chdir(REPO)
            os.execvpe(sys.executable, [sys.executable, "-m", "isilon_usage", "rmlist", lst, "--lang", "ko"], env)
        buf = [b""]

        def pump(until, secs=40.0):
            t0 = time.monotonic()
            while time.monotonic() - t0 < secs:
                r, _, _ = select.select([fd], [], [], 0.2)
                if r:
                    try:
                        chunk = os.read(fd, 65536)
                    except OSError:
                        chunk = b""
                    if not chunk:
                        break
                    buf[0] += chunk
                if until.encode("utf-8") in buf[0].split(b"\x1b[H")[-1] or (until == "EXIT" and b"\x1b[?1049l" in buf[0]):
                    return True
            raise AssertionError("화면에 나오지 않음: %s\n%s" % (until, _ANSI.sub("", buf[0].decode("utf-8", "replace"))[-1500:]))
        pump("번호를 누르세요")
        assert b"\x1b[?1049h" in buf[0] and b"|_| \\_\\_|" in buf[0]
        os.write(fd, b"3")                                  # 검증 전에는 지우기를 고를 수 없다
        pump("먼저 검증")
        os.write(fd, b"1")
        pump("[M] 메뉴")
        assert "끝남".encode() in buf[0].split(b"\x1b[H")[-1]
        os.write(fd, b"m")
        pump("번호를 누르세요")
        os.write(fd, b"4")
        pump("을(를) 입력하고")
        os.write(fd, b"12\x7f\x7f" + str(len(files)).encode() + b"\r")      # 지우고 다시 친 수 — 한꺼번에
        pump("[M] 메뉴")
        assert "지움".encode() in buf[0].split(b"\x1b[H")[-1]
        os.write(fd, b"q")
        pump("EXIT")
        _p, st = os.waitpid(pid, 0)
        assert os.WIFEXITED(st) and os.WEXITSTATUS(st) == 0 and b"\x1b[?25h" in buf[0], st
        assert not _left(root)
        os.close(fd)
        # 지운 작업 프로세스가 마무리(기록 · 보고서)를 끝내고 잠금을 놓을 때까지 — 아직 돌면 다음 화면은 메뉴 대신 그 모니터를
        # 연다(rmlist.tui — 의도한 동작). 기다리지 않아 바쁜 CI 러너에서 가끔 실패했다(2.18.0 때 CI)
        _wait(lambda: not any(RM.is_running(os.path.join(d, "exp", nm)) for nm in os.listdir(d + "/exp") if nm.endswith(".rmlist")))
        # 끝내라는 신호를 받아도 화면과 터미널을 되돌려 놓고 끝난다
        pid, fd = pty.fork()
        if pid == 0:
            os.chdir(REPO)
            os.execvpe(sys.executable, [sys.executable, "-m", "isilon_usage", "rmlist", lst, "--lang", "ko"], env)
        buf[0] = b""
        pump("번호를 누르세요")
        import termios
        os.kill(pid, signal.SIGTERM)
        pump("EXIT")
        _p, st = os.waitpid(pid, 0)
        assert os.WIFEXITED(st) and os.WEXITSTATUS(st) == 128 + signal.SIGTERM and b"\x1b[?25h" in buf[0], st
        assert termios.tcgetattr(fd)[3] & termios.ICANON and termios.tcgetattr(fd)[3] & termios.ECHO, "터미널이 줄 단위로 되돌아와야 한다"
        os.close(fd)
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("G 화면: %d장의 모든 줄이 제 폭(한글·영어 × 폭 8가지 × 색) · 깨는 이름 · 폭이 모호한 글자 없음 · 영어에 한글 없음 · 글쇠 · 가상 터미널의 메뉴 흐름 OK" % frames)


# ---------------------------------------------------------------- H
def check_h_docs() -> None:
    assert tuple(int(x) for x in __version__.split(".")[:2]) >= (2, 13), __version__
    cli = _read("cli.py")
    assert 'sub.add_parser("rmlist"' in cli and "rmlistmod.cli_main" in cli
    rm = _read("rmlist.py")
    for s in ("fdel.check_one(", "fdel.unlink_one(", "fdel.lstat_one(", "fdel._Walker(", "start_new_session=True", "fcntl.flock(",
              "fdel.BREAK_AFTER", "fdel.BREAK_FAILS", "os.fsync" if False else "sync=True"):
        assert s in rm, s
    assert "os.unlink(" not in rm.replace("os.unlink(os.path.join(self.sdir, name))", ""), "파일을 지우는 곳은 finddelete.unlink_one 하나"
    fd = _read("finddelete.py")
    assert "def lstat_one(" in fd and "def unlink_one(" in fd and "return unlink_one(dfd, name)" in fd
    fx = _read("findexport.py")
    for s in ('FORMATS = ("csv", "paths", "paths0", "sh", "rmlist")', "def rmlist_head(", "def tsv_path(", 'RMLIST_MAGIC = b"#rmlist 1"', "bulk"):
        assert s in fx, s
    dash = _read("dashboard.html")
    for s in ('radio("rmlist", "콘솔 삭제 전용"', "콘솔에서 지우는 순서", "function _foundRmCmd(", 'data-fexp="save-copycmd"',
              "python3 -m isilon_usage rmlist", "_fd.save.app_dir", "function _shq("):
        assert s in dash, s
    en = _read("i18n_en.js")
    for s in ("콘솔 삭제 전용", "콘솔에서 지우는 순서", "명령 복사", "콘솔에서 지우기", "<저장한 파일>"):
        assert ('"%s"' % s) in en, s
    assert '"app_dir"' in _read("server.py")
    docs = os.path.join(REPO, "docs")
    guide = _read("USER_GUIDE.md", docs)
    for s in ("rmlist", "콘솔 삭제 전용", "--dry-run", "--stop", "긴급 중단", "10GB"):
        assert s in guide, s
    log = _read("CHANGELOG.md", REPO)
    assert "## [2.13.0]" in log and "rmlist" in log and "콘솔 삭제 전용" in log
    assert "rmlist" in _read("PROMPT_HISTORY.md", docs) and "rmlist" in _read("README.md", REPO)
    assert "check_rmlist" in _read("py36_smoke.py", os.path.join(REPO, "tools"))
    print("H 문서·버전·화면 안내: 명령 등록 · 같은 확인 함수 · 내보내기 형식 · 화면의 순서 안내와 명령 · 영어 사전 · 안내서 · 변경 기록 · %s OK" % __version__)


def main() -> int:
    check_a_export()
    check_b_read()
    check_c_engine()
    check_d_stop_resume()
    check_e_break_retry()
    check_f_cli()
    check_g_ui()
    check_h_docs()
    print("\n2.13.0 회귀: 전부 통과")
    return 0


if __name__ == "__main__":
    sys.exit(main())
