#!/usr/bin/env python3
"""2.17.0 회귀 — 개수로 나눠 담기 · 노드별 지우기 스크립트.

사용자 요청: "NFS 권한 문제로 마운트한 곳에서 삭제가 안 되어 아이실론 스토리지에 ssh 로 로그인해서 직접 삭제 … 경로를 변경해서
사용자가 분할할 수량만큼 잘라서 각각의 아이실론 노드에서 실행할 수 있도록".

  A  나누기: 조각 크기(고르게 · ±1) · 형식마다 K 조각 · 이으면 나누지 않은 것과 같음 · 항목이 적을 때 · 빼는 줄 · 거절 ·
     큰 조각은 같은 번호에 이어 담기 · 세는 사이에 목록이 바뀜
  B  노드용 스크립트를 실제 셸로: 특수한 이름 · 폴더·링크·없는 파일 · 경로 없음 · STOP(처음 · 도는 중) · 잇달아 실패 ·
     일부 실패 · 이미 도는 중 · 검사 끔(rm -rf) · 신호 · 빈칸이 든 폴더 · 링크로 바뀐 중간 폴더·스캔 경로 밖 ·
     **다시 실행**(앞에서 지운 줄은 건드리지 않고 ‘이미 지움’으로 · 실패했던 줄은 다시 · 갑자기 죽은 뒤 · 남의 기록·깨진 기록) ·
     **확인만**(check) — 있는 셸마다
  C  실행 도우미(run_node.sh — 번호 · 확인만 · 긴 노드 이름 · 끝 코드) · 안내문(README.txt)
  G  되풀이 실행의 성질(임의의 실패 · STOP · 신호 · 갑자기 죽음을 섞어 여러 번) — 기록이 지웠다고 적은 줄은 정말 지운 줄뿐
  D  서버: 내려받기 · 확인(check=1) · 서버에 저장 · 값 검사 · 경로 제안 · 끝에서 끝까지(받아서 풀고 ‘클러스터 경로’에서 실행)
  E  경로 제안(마운트 정보)
  F  화면 · 문서
"""
import io
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, REPO)
sys.path.insert(0, HERE)

from isilon_usage import __version__  # noqa: E402
from isilon_usage import findexport as FX  # noqa: E402
from isilon_usage import findfiles as FF  # noqa: E402
from isilon_usage import pscan  # noqa: E402
from isilon_usage import server as SV  # noqa: E402

# 있는 셸마다 돌린다 — sh 는 늘 있다. 아이실론(OneFS)의 sh 는 여기서 쓸 수 없어, 표준 문법만 쓰고 여러 셸로 확인한다
SHELLS = [("sh", ["sh"]), ("bash", ["bash"]), ("bash --posix", ["bash", "--posix"]), ("dash", ["dash"]),
          ("busybox sh", ["busybox", "sh"]), ("mksh", ["mksh"]), ("zsh(sh)", ["zsh", "--emulate", "sh"]), ("zsh", ["zsh"]),
          ("yash", ["yash"]), ("posh", ["posh"]), ("ksh", ["ksh"])]
HAVE = [(n, a) for n, a in SHELLS if shutil.which(a[0])]
REAL_RM = shutil.which("rm")
# 끝의 요약 한 줄 → (조각, 전체 조각, 끝 코드, 다룬 줄, 전체 줄, 지움(확인만이면 ‘있음’), 이미 지움, 없음, 건너뜀, 지우지 못함)
DONE = re.compile(r"^isilon_usage part (\d+)/(\d+)( check)? finished rc=(\d+): lines (\d+)/(\d+) (deleted|found) (\d+) already (\d+) "
                  r"missing (\d+) skipped (\d+) failed (\d+)$", re.M)


def _get(dct):
    return lambda k: dct.get(k, "")


def _zip(b) -> dict:
    z = zipfile.ZipFile(io.BytesIO(b))
    assert z.testzip() is None
    return dict((zi.filename, z.read(zi)) for zi in z.infolist())


def _build(plan) -> tuple:
    info: dict = {}
    name, ctype, chunks = FX.pack_plan(plan, info)
    return name, info, _zip(b"".join(chunks))


def _lines(body: bytes) -> list:
    """노드용 조각에서 지울 경로들(d '…' 줄 — 작은따옴표를 푼다). 줄바꿈이 든 이름도 한 항목이다."""
    out = []
    for m in re.finditer(rb"^d ('(?:[^']|'\\'')*')$", body, re.M | re.S):
        out.append(m.group(1)[1:-1].replace(b"'\\''", b"'"))
    return out


# ───────────────────────────── A ─────────────────────────────

def _tree(root) -> list:
    """찾을 파일 310개 — 특수한 이름 포함. 돌려주는 값: 찾을 파일의 경로(정렬)."""
    for top in ("a", "b", "c"):
        for sub in ("x", "y"):
            dd = "%s/%s/%s" % (root, top, sub)
            os.makedirs(dd)
            for k in range(50):
                with open("%s/f%02d.%s" % (dd, k, "tmp" if k % 5 else "keep"), "w") as fh:
                    fh.write("x" * (10 + k))
    odd = ["띄어 쓴 이름.tmp", "it's \"quoted\".tmp", "$(touch PWNED) `id`.tmp", "-rf.tmp", "*.tmp", "back\\slash.tmp",
           "줄\n바꿈.tmp", "; rm -rf ~ ;.tmp", "끝 공백 .tmp", "\tTab.tmp"]
    for nm in odd:
        with open(root + "/a/x/" + nm, "w") as fh:
            fh.write("odd")
    return sorted(os.path.join(dp, f) for dp, _dn, fn in os.walk(root) for f in fn if f.endswith(".tmp"))


def check_a_split() -> None:
    assert FX.part_sizes(10, 4) == [3, 3, 2, 2] and FX.part_sizes(9, 4) == [3, 2, 2, 2] and FX.part_sizes(8, 4) == [2, 2, 2, 2]
    assert FX.part_sizes(3, 8) == [1, 1, 1] and FX.part_sizes(0, 8) == [0] and FX.part_sizes(5, 1) == [5]
    for n in range(0, 60):
        for k in range(1, 12):
            z = FX.part_sizes(n, k)
            assert sum(z) == n and len(z) == max(1, min(k, n)) and max(z) - min(z) <= 1 and (n == 0 or min(z) >= 1), (n, k, z)
    assert FX.parts_arg("") == (0, None) and FX.parts_arg("0") == (0, None) and FX.parts_arg(" 8 ") == (8, None)
    for bad in ("x", "-1", "1.5", "10000", "99999999", "8;"):
        assert FX.parts_arg(bad) == (0, FX.PARTS_WHY), bad
    d = tempfile.mkdtemp(prefix="iu2170a_")
    items0 = FX.iter_items
    try:
        root = d + "/mnt/nas01/projects"
        want = _tree(root)
        fdir = d + "/found"
        sp, err = FF.normalize_spec({"patterns": ["*.tmp"]})
        res = pscan.parallel_scan(root, processes=2, size_mode="apparent", find={"spec": sp, "dir": fdir})
        fi = dict(res["find"], dir=fdir, patterns=sp["patterns"])
        n = len(want)
        assert res["find"]["total"] == n == 250

        def plan(args, sub=None):
            p, perr = FX.plan(7, root, fdir, fi, sub or root, None, _get(args))
            return p, perr
        # 형식마다: K 조각 · 고르게 · 이으면 나누지 않은 것과 같은 항목(같은 순서)
        whole = _lines(_build(plan({"fmt": "sh", "compress": "zip", "parts": "1"})[0])[2]["found_scan7_rm_0001.sh"])
        assert sorted(os.fsdecode(x) for x in whole) == want and len(whole) == n
        for k in (2, 3, 7, 8, 249, 250):
            p, perr = plan({"fmt": "sh", "compress": "zip", "parts": str(k)})
            assert perr is None and p["by_parts"] == k and p["parts"] == k and p["node"] is True and p["lines"] == 0, (k, perr)
            assert p["per"] == -(-n // k) and p["most"] == n and p["exact"] is True
            name, info, files = _build(p)
            assert name == "found_scan7_rm.sh.zip" and info == {"parts": k, "files": k}, (name, info)
            parts = ["found_scan7_rm_%04d.sh" % i for i in range(1, k + 1)]
            assert sorted(files) == sorted(parts + ["README.txt", "run_node.sh"]), sorted(files)[:4]
            got = [_lines(files[x]) for x in parts]
            assert [len(g) for g in got] == FX.part_sizes(n, k), [len(g) for g in got]
            assert [x for g in got for x in g] == whole                       # 순서대로 이어진 구간이다
            for i, x in enumerate(parts):                                     # 조각마다 혼자 실행되는 틀로 시작한다
                body = files[x]
                assert body.startswith(b"#!/bin/sh\n") and body.count(b"\ntrap report 0\n") == 1 and body.count(b"\nd() {\n") == 1
                assert ("\nPART=%d\nPARTS=%d\nTOTAL=%d\n" % (i + 1, k, len(got[i]))).encode() in body
                assert ("조각 %d / %d · 이 조각의 줄 수 %d" % (i + 1, k, len(got[i]))).encode() in body
        # 조각 수가 항목보다 많으면 항목 수만큼만(빈 조각을 만들지 않는다)
        p, _ = plan({"fmt": "sh", "compress": "zip", "parts": "9999"})
        name, info, files = _build(p)
        assert p["parts"] == n and info["parts"] == n and len([x for x in files if x.startswith("found_scan7_rm_")]) == n
        # 경로 앞부분 바꾸기: 조각의 경로와 확인할 폴더(ROOT)가 바뀐다
        p, _ = plan({"fmt": "sh", "compress": "zip", "parts": "4", "prefix": "/ifs/data/projects"})
        name, info, files = _build(p)
        body = files["found_scan7_rm_0001.sh"]
        assert b"\nROOT='/ifs/data/projects'\n" in body and all(x.startswith(b"/ifs/data/projects/") for x in _lines(body))
        assert ("경로 앞부분 %s → /ifs/data/projects" % root).encode() in body and root.encode() not in body.split(b"\nROOT=")[1]
        readme = files["README.txt"].decode("utf-8")
        assert "/ifs/data/projects" in readme and root in readme and "run_node.sh" in readme and "STOP" in readme
        assert "found_scan7_rm_0001.sh … found_scan7_rm_0004.sh" in readme and "확인하지 못했습니다" in readme
        assert b"stem='found_scan7_rm'\n" in files["run_node.sh"]
        # 하위 폴더만 · 찾는 이름으로 좁혀도
        p, _ = plan({"fmt": "sh", "compress": "zip", "parts": "3"}, sub=root + "/b")
        name, info, files = _build(p)
        got = [x for i in (1, 2, 3) for x in _lines(files["found_scan7_rm_%04d.sh" % i])]
        assert len(got) == 80 and all(x.startswith((root + "/b/").encode()) for x in got) and p["most"] == 80
        # 다른 형식: 그대로 K 조각으로(노드용 틀·안내문 없이) — 줄 수로 나눌 때와 같은 첫머리
        for fmt, cnt in (("csv", lambda b: b.count(b"\r\n") - 1), ("paths0", lambda b: b.count(b"\0")),
                         ("rmlist", lambda b: len([x for x in b.split(b"\n") if x and not x.startswith(b"#")]))):
            p, perr = plan({"fmt": fmt, "compress": "zip", "parts": "4", "todo": "1", "files": "1"})
            assert perr is None and p["node"] is False and "extras" not in p
            name, info, files = _build(p)
            assert info == {"parts": 4, "files": 4} and len(files) == 4, (fmt, sorted(files))
            assert [cnt(files[x]) for x in sorted(files)] == FX.part_sizes(n, 4), (fmt, [cnt(files[x]) for x in sorted(files)])
            if fmt == "csv":                                                  # 조각마다 머리줄로 시작한다
                assert all(files[x].startswith("﻿경로,".encode("utf-8")) for x in files)
        p, _ = plan({"fmt": "paths", "compress": "zip", "parts": "4"})        # 줄바꿈이 든 이름은 뺀다 — 뺀 뒤의 수로 고르게
        name, info, files = _build(p)
        assert [x.count(b"\n") for x in (files[k] for k in sorted(files))] == FX.part_sizes(n - 1, 4)
        # 거절
        for args, why in (({"fmt": "sh", "compress": "zip", "parts": "3", "lines": "10"}, FX.PARTS_BOTH_WHY),
                          ({"fmt": "sh", "parts": "3"}, FX.PARTS_ZIP_WHY), ({"fmt": "sh", "compress": "gz", "parts": "3"}, FX.PARTS_ZIP_WHY),
                          ({"fmt": "sh", "compress": "zip", "parts": "x"}, FX.PARTS_WHY),
                          ({"fmt": "sh", "compress": "zip", "parts": "10000"}, FX.PARTS_WHY)):
            p, perr = plan(args)
            assert p is None and perr == (400, why), (args, perr)
        assert FX.plan_deleted(7, fdir, _get({"parts": "3"}))[1] == (400, FX.PARTS_DELETED_WHY)
        p, perr = plan({"fmt": "sh", "compress": "zip", "parts": "0"})        # 0 · 빈 값은 나누지 않는다(예전 형식 그대로)
        assert perr is None and not p.get("by_parts") and not p.get("node")
        name, info, files = _build(p)
        assert list(files) == ["found_scan7_rm.sh"] and b"rm -f -- '" in files["found_scan7_rm.sh"] and b"\nd() {" not in files["found_scan7_rm.sh"]
        # 줄 수로 나누기는 예전 그대로(번호가 밀리는 방식 · 노드용 틀 아님)
        p, _ = plan({"fmt": "sh", "compress": "zip", "lines": "100"})
        name, info, files = _build(p)
        assert sorted(files) == ["found_scan7_rm_0001.sh", "found_scan7_rm_0002.sh", "found_scan7_rm_0003.sh"] and info["parts"] == 3
        assert b"\nd() {" not in files["found_scan7_rm_0001.sh"] and b"rm -f -- '" in files["found_scan7_rm_0002.sh"]

        # 큰 조각은 같은 번호에 _2, _3 … 으로 이어 담는다(다음 번호로 밀지 않는다) — 이어 담은 파일도 혼자 실행된다
        p, _ = plan({"fmt": "sh", "compress": "zip", "parts": "3", "prefix": "/ifs/p"})
        info = {}
        chunk0 = FX.CHUNK_BYTES
        FX.CHUNK_BYTES = 400                                                  # (조각 하나가 여러 덩어리로 나오게 — 실제로는 256KB 씩이다)
        try:
            chunks = FX.pack_zip(p["open"](), p["name"], p["head"], part_bytes=4000, numbered=True, info=info, stable=True,
                                 head_on_next=False, extras=p["extras"])
            files = _zip(b"".join(chunks))
        finally:
            FX.CHUNK_BYTES = chunk0
        names = sorted(x for x in files if x.startswith("found_scan7_rm_"))
        assert info["parts"] == 3 and info["files"] == len(names) > 3, (info, names)
        assert {x[:19] for x in names} == {"found_scan7_rm_0001", "found_scan7_rm_0002", "found_scan7_rm_0003"}, names
        assert "found_scan7_rm_0002_2.sh" in names and "found_scan7_rm_0004.sh" not in names
        for x in names:
            body = files[x]
            assert body.startswith(b"#!/bin/sh\n") and body.count(b"\ntrap report 0\n") == 1 and body.count(b"\nd() {\n") == 1, x
            no = int(x[15:19])
            assert ("\nPART=%d\n" % no).encode() in body
            if x.count("_") == 4:                                             # 이어 담은 파일
                assert "이어지는 부분".encode() in body and b"\nTOTAL=0\n" in body
        def order(x):                                                     # found_scan7_rm_0002.sh · found_scan7_rm_0002_3.sh
            m = re.match(r"found_scan7_rm_(\d{4})(?:_(\d+))?\.sh$", x)
            return int(m.group(1)), int(m.group(2) or 1)
        got = [y for x in sorted(names, key=order) for y in _lines(files[x])]
        assert sorted(got) == sorted(_swapped(whole, root, "/ifs/p")) and len(got) == n

        # 세는 사이에 목록이 바뀌어도 빠지거나 겹치지 않는다: 늘면 마지막 조각이 길어지고, 줄면 뒤 조각이 짧아진다
        calls = [0]

        def changing(mode):
            def it(found_dir, path, pidx=None, todo=True, files_only=True, extra=False):
                calls[0] += 1
                rows = list(items0(found_dir, path, pidx, todo, files_only, extra))
                if calls[0] == 1:                                             # 세는 회차
                    return iter(rows[:200] if mode == "grow" else rows)
                return iter(rows if mode == "grow" else rows[:200])           # 내는 회차
            return it
        for mode, sizes in (("grow", [50, 50, 50, 100]), ("shrink", [63, 63, 62, 12])):
            calls[0] = 0
            FX.iter_items = changing(mode)
            try:
                p, _ = plan({"fmt": "sh", "compress": "zip", "parts": "4"})
                name, info, files = _build(p)
            finally:
                FX.iter_items = items0
            got = [_lines(files["found_scan7_rm_%04d.sh" % i]) for i in range(1, 5)]
            assert [len(g) for g in got] == sizes and calls[0] == 2, (mode, [len(g) for g in got], calls)
            flat = [x for g in got for x in g]
            assert len(set(flat)) == len(flat) and flat == (whole if mode == "grow" else whole[:200])
    finally:
        FX.iter_items = items0
        shutil.rmtree(d, ignore_errors=True)
    print("A 나누기: 조각 크기(±1) · 형식마다 K 조각 · 이으면 같음 · 항목이 적을 때 · 경로 바꾸기 · 거절 · 큰 조각은 같은 번호에 "
          "이어 담기 · 세는 사이에 바뀐 목록")


def _swapped(paths, root, prefix) -> list:
    r = root.encode()
    return [prefix.encode() + x[len(r):] for x in paths]


# ───────────────────────────── B ─────────────────────────────

def _script(path, paths, root, part=1, parts=1, guard=True, rm="f", ident="t0-1-1") -> str:
    head = FX.node_head(part, parts, len(paths), root_out=root, cmd=FX.RM[rm], guard=guard, title="시험", scope=root, ident=ident)
    with open(path, "wb") as fh:
        fh.write(head + b"".join(b"d " + FX._q(os.fsencode(x)) + b"\n" for x in paths))
    return path


def _fake(folder, name, body) -> None:
    """PATH 앞에 둘 가짜 명령(rm · hostname) — 실패·멈춤을 정해진 자리에서 일으킨다."""
    os.makedirs(folder, exist_ok=True)
    p = os.path.join(folder, name)
    with open(p, "w") as fh:
        fh.write("#!/bin/sh\n" + body)
    os.chmod(p, 0o755)


_FAKE_OK = {}


def _fake_ok(shell) -> bool:
    """이 셸이 PATH 앞에 둔 가짜 명령(rm · hostname)을 쓰는가. busybox 를 ‘내장 명령 먼저’로 지은 것(Ubuntu 의 busybox-static —
    CI 에 깔려 있다)은 rm · hostname 을 PATH 에서 찾지 않고 제 안의 것으로 실행한다 — 그런 셸에서는 가짜 rm 으로 실패·멈춤을
    일으킬 수 없으니, 그것이 필요한 시나리오만 건너뛴다(스크립트의 동작은 같다 — 다른 시나리오는 그 셸에서도 돌린다)."""
    key = " ".join(shell)
    if key not in _FAKE_OK:
        d = tempfile.mkdtemp(prefix="iu2170p_")
        try:
            _fake(d, "rm", "echo IU-FAKE-RM\n")
            _fake(d, "hostname", "echo IU-FAKE-HOST\n")
            with open(d + "/probe.sh", "w") as fh:
                fh.write("rm --iu-probe\nhostname\n")
            e = dict(os.environ, PATH=d + os.pathsep + os.environ.get("PATH", ""))
            r = subprocess.run(list(shell) + [d + "/probe.sh"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=e, timeout=60)
            _FAKE_OK[key] = b"IU-FAKE-RM" in r.stdout and b"IU-FAKE-HOST" in r.stdout
        finally:
            shutil.rmtree(d, ignore_errors=True)
    return _FAKE_OK[key]


def _no_fake() -> str:
    names = [n for n, a in HAVE if not _fake_ok(a)]
    return (" (가짜 rm·hostname 을 쓰지 않는 셸 %s 은(는) 그것이 필요한 시나리오를 건너뜀)" % ", ".join(names)) if names else ""


def _run(shell, script, cwd=None, path_first=None, env=None, args=()):
    e = dict(os.environ)
    e.pop("STOP_FILE", None)
    if path_first:
        e["PATH"] = path_first + os.pathsep + e.get("PATH", "")
    if env:
        e.update(env)
    r = subprocess.run(list(shell) + [script] + list(args), stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=cwd, env=e, timeout=120)
    return r.returncode, r.stdout.decode("utf-8", "replace"), r.stderr.decode("utf-8", "replace")


def _fins(out, check=False) -> list:
    got = []
    for m in DONE.findall(out):
        assert (m[2] == " check") == check and m[6] == ("found" if check else "deleted"), m
        got.append(tuple(int(x) for x in m[:2] + m[3:6] + m[7:]))
    return got


def _fin(out, check=False) -> tuple:
    m = _fins(out, check)
    assert len(m) == 1, out
    return m[0]


def _reset(script) -> None:
    """조각 옆의 기록(지운 줄 · 잠금)을 치운다 — 처음 실행하는 것처럼."""
    for x in (script + ".state", script + ".state.new", script + ".state.new.m"):
        if os.path.isdir(x):
            shutil.rmtree(x)
        elif os.path.lexists(x):
            os.remove(x)
    if os.path.isdir(script + ".lock"):
        os.rmdir(script + ".lock")


def check_b_shells() -> None:
    assert HAVE and HAVE[0][0] == "sh"
    for sname, shell in HAVE:
        fake = _fake_ok(shell)                                              # PATH 의 가짜 rm 으로 실패·멈춤을 낼 수 있는 셸인가
        d = tempfile.mkdtemp(prefix="iu2170b_")
        try:
            root = d + "/ifs/data/proj"
            work = root + "/a b"
            os.makedirs(work)
            sdir = d + "/sc"
            os.makedirs(sdir)
            odd = ["x.tmp", "it's.tmp", "sp ace.tmp", "$(touch PWNED).tmp", "-rf.tmp", "한글.tmp", "nl\nline.tmp", "back\\slash.tmp",
                   "*.tmp", "`id`.tmp", "; echo HACK ;.tmp", "a\"b.tmp"]

            def fill(names=odd):
                for nm in names:
                    with open(work + "/" + nm, "wb") as fh:
                        fh.write(b"x")
            fill()
            os.mkdir(work + "/dir.tmp")                                       # 스캔 뒤 폴더로 바뀐 이름
            with open(work + "/dir.tmp/inside", "wb") as fh:
                fh.write(b"i")
            os.symlink(work + "/keep.txt", work + "/link.tmp")                # 링크로 바뀐 이름
            with open(work + "/keep.txt", "wb") as fh:
                fh.write(b"k")
            paths = [work + "/" + x for x in odd] + [work + "/dir.tmp", work + "/link.tmp", work + "/gone.tmp"]
            sc = _script(sdir + "/part_0001.sh", paths, root, 1, 3)
            everything = len(odd) + 3
            # 모르는 인자(check 의 오타 · --check · 둘 이상): 아무것도 하지 않는다(끝 코드 64) — 지우기로 넘어가지 않는다
            for extra in (["chek"], ["--check"], ["-n"], ["check", "x"], ["check", "check"], [""], ["CHECK"]):
                rc, out, err = _run(shell, sc, cwd=d, args=extra)
                assert rc == 64 and out == "" and "unknown argument" in err and "nothing was done" in err, (sname, extra, rc, out, err)
            assert len(os.listdir(work)) == everything and os.listdir(sdir) == ["part_0001.sh"], (sname, os.listdir(sdir))
            # ⓪ 확인만(check): 아무것도 지우지 않고 센다 — 기록도 잠금도 남기지 않는다
            rc, out, err = _run(shell, sc, cwd=d, args=["check"])
            assert rc == 0 and err == "" and _fin(out, check=True) == (1, 3, 0, 15, 15, 12, 0, 1, 2, 0), (sname, rc, out, err)
            assert len(os.listdir(work)) == everything and os.listdir(sdir) == ["part_0001.sh"], (sname, os.listdir(sdir))
            # ① 보통: 특수한 이름도 그 이름 그대로 지운다 · 폴더·링크는 건너뛴다 · 없는 것은 센다 · 다른 파일은 그대로
            rc, out, err = _run(shell, sc, cwd=d)
            assert rc == 0 and err == "", (sname, rc, out, err)
            assert _fin(out) == (1, 3, 0, 15, 15, 12, 0, 1, 2, 0), (sname, out)
            assert sorted(os.listdir(work)) == ["dir.tmp", "keep.txt", "link.tmp"] and os.path.isfile(work + "/dir.tmp/inside")
            assert not os.path.exists(d + "/PWNED") and "HACK" not in out and not os.path.exists(sc + ".lock"), sname
            with open(sc + ".state") as fh:                                   # 지운 줄의 기록: 표 한 줄 + 줄 번호의 구간
                assert fh.read() == "#t0-1-1\n1 12\n", sname
            # ② 다시 실행: 앞에서 지운 줄은 **건드리지 않고** 건너뛰며 already 로 센다 — 같은 이름으로 다시 생긴 파일도 지우지 않는다
            fill(odd[:3])
            rc, out, err = _run(shell, sc, cwd=d)
            assert rc == 0 and err == "" and _fin(out) == (1, 3, 0, 15, 15, 0, 12, 1, 2, 0), (sname, out, err)
            assert all(os.path.isfile(work + "/" + x) for x in odd[:3]), sname
            # 지운 뒤의 확인만 = 검증: 지운 기록이 있는 줄도 디스크에서 정말 없는지 본다 — 다시 생긴 3개는 found 로 세고 알린다
            rc, out, err = _run(shell, sc, cwd=d, args=["check"])
            assert rc == 0 and _fin(out, check=True) == (1, 3, 0, 15, 15, 3, 9, 1, 2, 0), (sname, out, err)
            assert "3 lines recorded as deleted exist again" in err and (sc + ".state") in err, (sname, err)
            for x in odd[:3]:
                os.remove(work + "/" + x)
            rc, out, err = _run(shell, sc, cwd=d, args=["check"])             # 치우면: 전부 already — 알림도 없다
            assert rc == 0 and err == "" and _fin(out, check=True) == (1, 3, 0, 15, 15, 0, 12, 1, 2, 0), (sname, out, err)
            fill(odd[:1])                                                     # 기록을 지우면 처음처럼 모든 줄을 본다(다시 생긴 것도 지운다)
            os.remove(sc + ".state")
            rc, out, err = _run(shell, sc, cwd=d)
            assert rc == 0 and _fin(out) == (1, 3, 0, 15, 15, 1, 0, 12, 2, 0) and not os.path.exists(work + "/" + odd[0]), (sname, out, err)
            # ③ 다른 묶음의 기록(표가 다르다)은 제 것으로 읽지 않는다 · 깨진 기록은 깨진 데까지만 쓴다
            fill()
            with open(sc + ".state", "w") as fh:
                fh.write("#other-1-1\n1 999\n")
            rc, out, err = _run(shell, sc, cwd=d)
            assert rc == 0 and _fin(out) == (1, 3, 0, 15, 15, 12, 0, 1, 2, 0), (sname, out, err)
            fill()
            with open(sc + ".state", "w") as fh:
                fh.write("#t0-1-1\n1 5\ngarbage here\n9 12\n")
            rc, out, err = _run(shell, sc, cwd=d)
            assert rc == 0 and _fin(out) == (1, 3, 0, 15, 15, 7, 5, 1, 2, 0), (sname, out, err)
            assert sorted(x for x in os.listdir(work) if x in odd) == sorted(odd[:5])
            with open(sc + ".state") as fh:
                assert fh.read() == "#t0-1-1\n1 12\n", sname                   # 이번에 지운 것까지 한 구간으로
            # 우리가 쓰지 않는 모양의 구간(0 으로 시작 · 터무니없이 긴 수)은 읽지 않는다 — 지우지 않은 줄을 ‘이미 지움’이라 하지 않게
            for junk, was in (("0 5\n", 0), ("05 08\n", 0), ("1 3\n5 99999999999999999999\n", 3), ("1 3\n00000000000000000004 9\n", 3)):
                fill()
                with open(sc + ".state", "w") as fh:
                    fh.write("#t0-1-1\n" + junk)
                rc, out, err = _run(shell, sc, cwd=d)
                assert rc == 0 and _fin(out) == (1, 3, 0, 15, 15, 12 - was, was, 1, 2, 0), (sname, junk, out, err)
                assert not [x for x in os.listdir(work) if x in odd[was:]], (sname, junk)
                for x in odd[:was]:
                    os.remove(work + "/" + x)
            # ④ 기록을 쓸 수 없으면 알리고 기록 없이 돈다(지우기는 한다)
            _reset(sc)
            fill()
            os.mkdir(sc + ".state.new")
            rc, out, err = _run(shell, sc, cwd=d)
            assert rc == 0 and "without a record" in err and _fin(out)[5] == 12 and not os.path.exists(sc + ".state"), (sname, out, err)
            _reset(sc)
            # ⑤ 경로가 없다(경로 앞부분을 잘못 바꿨다): 아무것도 하지 않고 끝 코드 2 — 요약도 찍지 않는다
            fill()
            bad = _script(sdir + "/bad_0001.sh", paths, d + "/ifs/없는 곳")
            for extra in ([], ["check"]):
                rc, out, err = _run(shell, bad, cwd=d, args=extra)
                assert rc == 2 and out == "" and "no such folder" in err and (d + "/ifs/없는 곳") in err, (sname, rc, out, err)
            assert len(os.listdir(work)) == everything and not os.path.exists(bad + ".lock") and not os.path.exists(bad + ".state")
            # ⑥ STOP 파일이 있으면 시작하지 않는다(끝 코드 3 — 확인만 할 때도) — 다른 자리를 보게 할 수 있다(STOP_FILE)
            with open(sdir + "/STOP", "w"):
                pass
            for extra in ([], ["check"]):
                rc, out, err = _run(shell, sc, cwd=d, args=extra)
                assert rc == 3 and out == "" and "STOP file exists" in err and len(os.listdir(work)) == everything, (sname, rc, err)
            rc, out, err = _run(shell, sc, cwd=d, env={"STOP_FILE": d + "/다른 곳/STOP"})
            assert rc == 0 and _fin(out)[5] == 12, (sname, out)
            os.remove(sdir + "/STOP")
            # ⑦ 이미 도는 중(잠금 폴더가 있다): 끝 코드 5 — 남의 잠금은 지우지 않는다. 확인만 하는 것은 잠금과 상관없이 된다
            _reset(sc)
            fill()
            os.mkdir(sc + ".lock")
            rc, out, err = _run(shell, sc, cwd=d)
            assert rc == 5 and out == "" and "already running" in err and os.path.isdir(sc + ".lock"), (sname, rc, err)
            assert len(os.listdir(work)) == everything
            rc, out, err = _run(shell, sc, cwd=d, args=["check"])
            assert rc == 0 and _fin(out, check=True)[5] == 12 and os.path.isdir(sc + ".lock"), (sname, out, err)
            os.rmdir(sc + ".lock")
            # ⑧ 빈칸이 든 폴더에서 · 상대 경로로 실행해도 STOP · 기록은 스크립트 옆에서 본다
            sp = d + "/my dir"
            os.makedirs(sp)
            sc2 = _script(sp + "/p 1.sh", paths, root)
            with open(sp + "/STOP", "w"):
                pass
            rc, out, err = _run(shell, "./my dir/p 1.sh", cwd=d)
            assert rc == 3 and "STOP file exists" in err, (sname, rc, err)
            os.remove(sp + "/STOP")
            rc, out, err = _run(shell, "./my dir/p 1.sh", cwd=d)
            assert rc == 0 and _fin(out)[5] == 12 and not os.path.exists(sc2 + ".lock") and os.path.isfile(sc2 + ".state"), (sname, out, err)

            # ⑨ 스캔 뒤 중간 폴더가 링크로 바뀌었다 · 경로가 스캔 경로 밖이다: 그 폴더의 줄은 건너뛴다 — 링크를 따라가 목록 밖의
            #    파일을 지우지 않는다(root 로 돌리는 스크립트라 중요하다). 폴더마다 한 번만 알린다. 검사를 꺼도 이 확인은 한다
            r2 = d + "/ifs/pr[o]j *x"                                         # 이름에 * [ ] 빈칸이 든 스캔 경로
            out_dir = d + "/outside"
            nl_dir = r2 + "/q\n"                                              # 이름 끝이 줄바꿈인 폴더(와 그것을 가리키는 링크)
            for dd in (r2 + "/ok", r2 + "/deep", out_dir + "/l2", d + "/elsewhere", nl_dir, d + "/ifs/pr[o]j *x2/x"):
                os.makedirs(dd)
            for x in (r2 + "/ok/a.tmp", r2 + "/ok/b.tmp", r2 + "/top.tmp", out_dir + "/f1.tmp", out_dir + "/f2.tmp", out_dir + "/l2/g.tmp",
                      d + "/elsewhere/x.tmp", nl_dir + "/f.tmp", d + "/ifs/pr[o]j *x2/x/y.tmp"):
                with open(x, "wb"):
                    pass
            os.symlink(out_dir, r2 + "/sub1")                                 # 스캔 때는 폴더였던 자리(지금은 밖을 가리키는 링크)
            os.symlink(out_dir, r2 + "/deep/l1")                              # 더 위쪽의 폴더가 링크로 바뀐 경우
            os.symlink(nl_dir, r2 + "/q")                                     # q → "q\n" (실제 위치의 끝 글자만 다르다)
            lst = [r2 + "/ok/a.tmp", r2 + "/sub1/f1.tmp", r2 + "/sub1/f2.tmp", r2 + "/deep/l1/l2/g.tmp", d + "/elsewhere/x.tmp",
                   r2 + "/ok/b.tmp", r2 + "/top.tmp", r2 + "/없는 폴더/z.tmp", r2 + "/q/f.tmp", d + "/ifs/pr[o]j *x2/x/y.tmp"]
            for guard, rm, name in ((True, "f", "link_0001.sh"), (False, "rf", "linkrf_0001.sh")):
                for x in (r2 + "/ok/a.tmp", r2 + "/ok/b.tmp", r2 + "/top.tmp"):
                    with open(x, "wb"):
                        pass
                sc4 = _script(sdir + "/" + name, lst, r2, guard=guard, rm=rm)
                rc, out, err = _run(shell, sc4, cwd=d)
                assert rc == 0 and _fin(out) == (1, 1, 0, 10, 10, 3, 0, 1, 6, 0), (sname, guard, rc, out, err)
                assert sorted(os.listdir(out_dir)) == ["f1.tmp", "f2.tmp", "l2"] and os.listdir(out_dir + "/l2") == ["g.tmp"], sname
                assert os.path.isfile(d + "/elsewhere/x.tmp") and os.listdir(r2 + "/ok") == [] and not os.path.exists(r2 + "/top.tmp")
                assert os.path.isfile(nl_dir + "/f.tmp") and os.path.isfile(d + "/ifs/pr[o]j *x2/x/y.tmp"), sname
                assert err.count("skipping a folder") == 5 and (r2 + "/sub1\n") in err and (d + "/elsewhere\n") in err, (sname, err)
            # 스캔 경로 자신이 링크여도(다른 이름으로 보이는 같은 폴더) 그 아래는 정상으로 지운다
            os.symlink(r2, d + "/ifs/alias")
            with open(r2 + "/ok/c.tmp", "wb"):
                pass
            sc5 = _script(sdir + "/alias_0001.sh", [d + "/ifs/alias/ok/c.tmp", d + "/ifs/alias/sub1/f1.tmp"], d + "/ifs/alias")
            rc, out, err = _run(shell, sc5, cwd=d)
            assert rc == 0 and _fin(out) == (1, 1, 0, 2, 2, 1, 0, 0, 1, 0) and os.path.isfile(out_dir + "/f1.tmp"), (sname, out, err)

            # ── 많은 줄(450) — 가짜 rm 으로 정해진 자리에서 일을 낸다
            big = root + "/big"
            os.makedirs(big)
            many = ["%s/f%03d%s.tmp" % (big, i, "deny" if i % 45 == 7 else "") for i in range(450)]

            def refill():
                for x in many:
                    with open(x, "wb"):
                        pass
            refill()
            scb = _script(sdir + "/big_0002.sh", many, root, 2, 3, ident="t0-2-1")
            rc, out, err = _run(shell, scb, cwd=d)
            assert rc == 0 and _fin(out) == (2, 3, 0, 450, 450, 450, 0, 0, 0, 0) and os.listdir(big) == [], (sname, out, err)
            with open(scb + ".state") as fh:                                  # 기록은 200줄마다 내려 둔다(구간이 거기서 끊긴다)
                assert fh.read() == "#t0-2-1\n1 200\n201 400\n401 450\n", sname
            if fake:
                # ⑩ 도는 중에 STOP: 250번째를 지울 때 STOP 이 생긴다 → 400줄을 마치고 멈춘다(200줄마다 본다) — 끝 코드 3 · 요약의
                #    ‘다룬 줄’은 정말 다룬 줄 수다
                _reset(scb)
                refill()
                fk = d + "/fake_stop"
                _fake(fk, "rm", 'case "$*" in *f249*) : > "$STOP_AT" ;; esac\nexec %s "$@"\n' % REAL_RM)
                rc, out, err = _run(shell, scb, cwd=d, path_first=fk, env={"STOP_AT": sdir + "/STOP"})
                assert rc == 3 and "STOP file found" in err and _fin(out) == (2, 3, 3, 400, 450, 400, 0, 0, 0, 0), (sname, rc, out, err)
                assert len(os.listdir(big)) == 50 and not os.path.exists(scb + ".lock")
                os.remove(sdir + "/STOP")
                #    … 이어서 다시 실행: 지운 400줄은 건너뛰고(already) 남은 50줄만 지운다 → 한 번 더 하면 전부 already
                rc, out, err = _run(shell, scb, cwd=d)
                assert rc == 0 and _fin(out) == (2, 3, 0, 450, 450, 50, 400, 0, 0, 0) and os.listdir(big) == [], (sname, out, err)
                rc, out, err = _run(shell, scb, cwd=d)
                assert rc == 0 and _fin(out) == (2, 3, 0, 450, 450, 0, 450, 0, 0, 0), (sname, out, err)
                # ⑪ 하나도 못 지운 채 실패 200번: 멈춘다(끝 코드 4)
                _reset(scb)
                refill()
                fk = d + "/fake_fail"
                _fake(fk, "rm", "exit 1\n")
                rc, out, err = _run(shell, scb, cwd=d, path_first=fk)
                assert rc == 4 and "all failed" in err and _fin(out) == (2, 3, 4, 200, 450, 0, 0, 0, 0, 200), (sname, rc, out, err)
                assert len(os.listdir(big)) == 450
                # ⑫ 일부만 실패: 끝까지 가고 끝 코드 1 · 실패한 수가 요약에 → 다시 실행하면 실패했던 줄만 다시 지운다
                fk = d + "/fake_some"
                _fake(fk, "rm", 'case "$*" in *deny*) echo "rm: denied" >&2; exit 1 ;; esac\nexec %s "$@"\n' % REAL_RM)
                rc, out, err = _run(shell, scb, cwd=d, path_first=fk)
                assert rc == 1 and _fin(out) == (2, 3, 1, 450, 450, 440, 0, 0, 0, 10) and len(os.listdir(big)) == 10, (sname, rc, out)
                assert err.count("rm: denied") == 10
                assert out.count("isilon_usage part") == 1                        # 진행 한 줄은 10,000줄마다 — 여기서는 끝의 한 줄만
                rc, out, err = _run(shell, scb, cwd=d)
                assert rc == 0 and _fin(out) == (2, 3, 0, 450, 450, 10, 440, 0, 0, 0) and os.listdir(big) == [], (sname, out, err)

            # ⑬ 검사 끔 + rm -rf: 폴더로 바뀐 이름은 통째로, 끊긴 링크도 지운다(머리말이 경고한다)
            fill()
            os.symlink(work + "/없는 대상", work + "/dangling.tmp")
            sc3 = _script(sdir + "/rf_0001.sh", paths + [work + "/dangling.tmp"], root, guard=False, rm="rf")
            with open(sc3, "rb") as fh:
                txt = fh.read()
            assert "rm -rf: 그 사이 같은 이름이 폴더로 바뀌었으면 폴더 전체를 지웁니다 — 검사가 꺼져 있습니다.".encode() in txt
            assert b'[ ! -f "$1" ]' not in txt and b'rm -rf -- "$1"' in txt and b'case "$dir" in' in txt
            rc, out, err = _run(shell, sc3, cwd=d)
            assert rc == 0 and _fin(out) == (1, 1, 0, 16, 16, 15, 0, 1, 0, 0), (sname, out, err)
            assert os.listdir(work) == ["keep.txt"]                           # (링크는 지워도 가리키던 파일은 남는다)
            # 끝이 / 인 줄(목록에는 없는 모양 — 폴더를 가리킨다)은 검사를 꺼도 건너뛴다
            os.makedirs(work + "/sub")
            with open(work + "/sub/in.txt", "wb"):
                pass
            sc6 = _script(sdir + "/slash_0001.sh", [work + "/sub/", work + "/keep.txt/"], root, guard=False, rm="rf")
            rc, out, err = _run(shell, sc6, cwd=d)
            assert rc == 0 and _fin(out) == (1, 1, 0, 2, 2, 0, 0, 0, 2, 0) and os.path.isfile(work + "/sub/in.txt"), (sname, out, err)
            shutil.rmtree(work + "/sub")
            # 스캔 경로에 // 나 끝의 / 가 있어도 줄의 경로와 맞는다(정리해서 적는다)
            with open(work + "/slash.tmp", "wb"):
                pass
            sc7 = _script(sdir + "/root_0001.sh", [work + "/slash.tmp"], root.replace("/ifs/", "//ifs//") + "/")
            rc, out, err = _run(shell, sc7, cwd=d)
            assert rc == 0 and _fin(out) == (1, 1, 0, 1, 1, 1, 0, 0, 0, 0) and not os.path.exists(work + "/slash.tmp"), (sname, out, err)

            if fake:
                # ⑭ 신호(끄기): 하던 파일만 끝내고 요약을 찍고 끝난다 — 잠금도 치우고 기록도 남긴다 → 다시 실행하면 이어서
                _reset(scb)
                refill()
                fk = d + "/fake_slow"
                _fake(fk, "rm", "sleep 0.05\nexec %s \"$@\"\n" % REAL_RM)
                e = dict(os.environ, PATH=fk + os.pathsep + os.environ.get("PATH", ""))
                p = subprocess.Popen(list(shell) + [scb], stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=d, env=e)
                time.sleep(1.0)
                p.send_signal(signal.SIGTERM)
                out, err = p.communicate(timeout=60)
                f = _fin(out.decode())
                # (신호를 받으면 하던 줄을 마저 세고 기록한 뒤에 멈춘다 — 지운 수 = 요약의 수 = 기록의 수)
                assert p.returncode == 130 and f[2] == 130 and 0 < f[5] < 450 and f[3] == f[5] and f[6:] == (0, 0, 0, 0), (
                    sname, p.returncode, out, err)
                assert 450 - len(os.listdir(big)) == f[5] == len(_claimed(scb)) and not os.path.exists(scb + ".lock"), (sname, f)
                rc, out, err = _run(shell, scb, cwd=d)
                g = _fin(out)
                assert rc == 0 and g[5:] == (450 - f[5], f[5], 0, 0, 0) and os.listdir(big) == [], (sname, f, g, err)
                # ⑮ 갑자기 죽었다(kill -9 — 요약도 정리도 없다): 잠금을 치우고 다시 실행하면 남은 기록(앞 실행 것 + 죽기 전에 내려 둔 것)을
                #    합쳐 이어 한다. 마지막 200줄쯤은 기록이 없어 missing 으로 셀 수 있다(지워지기는 했다)
                _reset(scb)
                refill()
                fk2 = d + "/fake_stop2"
                _fake(fk2, "rm", 'case "$*" in *f099*) : > "$STOP_AT" ;; esac\nexec %s "$@"\n' % REAL_RM)
                rc, out, err = _run(shell, scb, cwd=d, path_first=fk2, env={"STOP_AT": sdir + "/STOP"})
                assert rc == 3 and _fin(out) == (2, 3, 3, 200, 450, 200, 0, 0, 0, 0), (sname, out, err)      # 1~200 을 지우고 멈춤
                os.remove(sdir + "/STOP")
                p = subprocess.Popen(list(shell) + [scb], stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=d, env=e)
                end = time.time() + 30
                while time.time() < end and len(os.listdir(big)) > 240:           # 200줄째의 기록을 내려 둔 뒤 조금 더 간 때
                    time.sleep(0.02)
                p.kill()
                out, err = p.communicate(timeout=60)
                assert out == b"" and os.path.isdir(scb + ".lock") and os.path.isfile(scb + ".state.new"), (sname, out, err)
                killed_at = 450 - len(os.listdir(big))
                os.rmdir(scb + ".lock")
                rc, out, err = _run(shell, scb, cwd=d)
                g = _fin(out)
                assert rc == 0 and os.listdir(big) == [] and g[5] + g[6] + g[7] == 450 and g[8:] == (0, 0), (sname, g, err)
                assert g[6] >= 200 and g[7] <= killed_at - 200 + 1 and not os.path.exists(scb + ".state.new"), (sname, g, killed_at)
                rc, out, err = _run(shell, scb, cwd=d)
                h = _fin(out)
                assert rc == 0 and h[5] == 0 and h[6] == g[5] + g[6] and h[7] == g[7], (sname, g, h)
        finally:
            shutil.rmtree(d, ignore_errors=True)
    print("B 노드용 스크립트 — 셸 %d가지(%s): 확인만 · 특수한 이름 · 폴더·링크·없는 파일 · 다시 실행(이미 지운 줄은 건드리지 않음 · "
          "실패한 줄은 다시 · 남의 기록·깨진 기록 · 기록을 쓸 수 없을 때) · 경로 없음 · STOP(처음·도는 중) · 잇달아 실패 · 일부 실패 · "
          "이미 도는 중 · rm -rf · 링크로 바뀐 중간 폴더·스캔 경로 밖(검사를 꺼도) · 신호 · 갑자기 죽은 뒤 이어 하기%s" % (
              len(HAVE), ", ".join(n for n, _ in HAVE), _no_fake()))


# ───────────────────────────── C ─────────────────────────────

def check_c_runner() -> None:
    for sname, shell in HAVE:
        d = tempfile.mkdtemp(prefix="iu2170c_")
        try:
            root = d + "/ifs/p"
            sdir = d + "/s c"                                                 # 빈칸이 든 폴더
            os.makedirs(sdir)
            groups = {}
            for i in range(1, 5):
                os.makedirs("%s/g%d" % (root, i))
                groups[i] = ["%s/g%d/f%d%s.tmp" % (root, i, k, "deny" if k == 0 else "") for k in range(6)]
                for x in groups[i]:
                    with open(x, "wb"):
                        pass
                _script("%s/found_scan9_rm_%04d.sh" % (sdir, i), groups[i], root, i, 4, ident="t9-%d-1" % i)
            run = sdir + "/run_node.sh"
            with open(run, "wb") as fh:
                fh.write(FX.node_runner("found_scan9_rm", 4))

            def left(i):
                return len(os.listdir("%s/g%d" % (root, i)))

            def host(name):
                fk = d + "/fake_host_" + re.sub(r"\W", "_", name)
                _fake(fk, "hostname", "echo %s\n" % name)
                return fk

            def log(i, kind="log"):
                with open("%s/found_scan9_rm_%04d.%s" % (sdir, i, kind)) as fh:
                    return fh.read()
            if not _fake_ok(shell):
                # PATH 의 가짜 hostname · rm 을 쓰지 않는 셸 — 번호를 직접 주는 길만 본다(노드 이름 읽기는 다른 셸에서)
                rc, out, err = _run(shell, run, cwd=d, args=["3", "check"])
                assert rc == 0 and "running part 3 (check only)" in out and err == "", (sname, rc, out, err)
                assert [left(i) for i in (1, 2, 3, 4)] == [6, 6, 6, 6] and _fin(log(3, "check.log"), check=True)[5] == 6
                rc, out, err = _run(shell, run, cwd=d, args=["03"])
                assert rc == 0 and "running part 3 - log:" in out and [left(i) for i in (1, 2, 3, 4)] == [6, 6, 0, 6], (sname, out, err)
                rc, out, err = _run(shell, run, cwd=d, args=["9"])
                assert rc == 0 and out == "" and "no part 9 here" in err, (sname, rc, out, err)
                for arg in (["abc"], ["0"], ["123456789"], ["chek"], ["1", "4"], [""]):
                    rc, out, err = _run(shell, run, cwd=d, args=arg)
                    assert rc == 64 and [left(1), left(4)] == [6, 6], (sname, arg, rc, err)
                os.mkdir(sdir + "/found_scan9_rm_0001.sh.lock")                   # 이미 도는 중(5)
                rc, out, err = _run(shell, run, cwd=d, args=["1"])
                assert rc == 5 and left(1) == 6, (sname, rc, out, err)
                continue
            # 확인만: 노드 이름 끝의 숫자가 조각 번호다 — 지우지 않고 기록은 .check.log 에
            rc, out, err = _run(shell, run, cwd=d, path_first=host("mycluster-3"), args=["check"])
            assert rc == 0 and "running part 3 (check only)" in out and err == "", (sname, rc, out, err)
            assert [left(i) for i in (1, 2, 3, 4)] == [6, 6, 6, 6] and _fin(log(3, "check.log"), check=True) == (3, 4, 0, 6, 6, 6, 0, 0, 0, 0)
            assert not os.path.exists(sdir + "/found_scan9_rm_0003.log")
            # 실행 — 긴 노드 이름(cluster-3.example.com)도 된다
            rc, out, err = _run(shell, run, cwd=d, path_first=host("mycluster-3.corp.example.com"))
            assert rc == 0 and "running part 3 - log:" in out and err == "", (sname, rc, out, err)
            assert [left(i) for i in (1, 2, 3, 4)] == [6, 6, 0, 6] and _fin(log(3)) == (3, 4, 0, 6, 6, 6, 0, 0, 0, 0)
            # 번호를 직접(앞의 0 도 · 확인만과 함께도) — 조각이 없으면 할 일이 없다(끝 코드 0)
            rc, out, err = _run(shell, run, cwd=d, path_first=host("mycluster-3"), args=["02"])
            assert rc == 0 and "running part 2" in out and [left(i) for i in (1, 2, 3, 4)] == [6, 0, 0, 6], (sname, out, err)
            rc, out, err = _run(shell, run, cwd=d, path_first=host("mycluster-3"), args=["check", "2"])
            assert rc == 0 and _fin(log(2, "check.log"), check=True) == (2, 4, 0, 6, 6, 0, 6, 0, 0, 0), (sname, out, err)
            rc, out, err = _run(shell, run, cwd=d, path_first=host("mycluster-9"))
            assert rc == 0 and out == "" and "no part 9 here" in err and "nothing to do" in err, (sname, rc, out, err)
            # 이름에 번호가 없거나 번호가 이상하면 번호를 달라고 한다(끝 코드 64)
            for nm in ("storage", "node-a", "n3x"):
                rc, out, err = _run(shell, run, cwd=d, path_first=host(nm))
                assert rc == 64 and "cannot tell the part number" in err and [left(1), left(4)] == [6, 6], (sname, nm, rc, err)
            for arg in (["abc"], ["0"], ["000"], ["123456789"], ["-1"], ["chek"], ["1", "4"], ["1", "check", "4"], [""]):
                rc, out, err = _run(shell, run, cwd=d, path_first=host("x-1"), args=arg)
                assert rc == 64 and [left(1), left(4)] == [6, 6], (sname, arg, rc, err)
            # 기록 파일을 쓸 수 없으면 실행하지 않는다(끝 코드 64 — 셸마다 다른 코드로 끝나지 않게)
            os.mkdir(sdir + "/found_scan9_rm_0001.log")
            rc, out, err = _run(shell, run, cwd=d, path_first=host("x-1"))
            assert rc == 64 and "cannot write the log" in err and left(1) == 6, (sname, rc, out, err)
            os.rmdir(sdir + "/found_scan9_rm_0001.log")
            # 이어 담은 파일(_2 … _10)까지 번호 순서대로 실행한다 · 기록은 한 파일에
            for k in (2, 3, 10):
                os.makedirs("%s/g4_%d" % (root, k))
                more = ["%s/g4_%d/f%d.tmp" % (root, k, j) for j in range(k)]
                for x in more:
                    with open(x, "wb"):
                        pass
                _script("%s/found_scan9_rm_0004_%d.sh" % (sdir, k), more, root, 4, 4, ident="t9-4-%d" % k)
            rc, out, err = _run(shell, run, cwd=d, path_first=host("mycluster-4"))
            assert rc == 0 and left(4) == 0 and os.listdir(root + "/g4_2") == [] and os.listdir(root + "/g4_3") == [], (sname, rc, out, err)
            assert [x[5] for x in _fins(log(4))] == [6, 2, 3] and len(os.listdir(root + "/g4_10")) == 10   # _4 가 없어 _10 에는 닿지 않는다
            # 끝 코드는 실행한 것들 가운데 가장 큰 것: 조각은 이미 도는 중(5) · 이어 담은 것은 일부 실패(1) → 5
            with open(root + "/g1b.tmp", "wb"):
                pass
            os.makedirs(root + "/g1c")
            cont = [root + "/g1c/adeny.tmp", root + "/g1c/b.tmp"]
            for x in cont:
                with open(x, "wb"):
                    pass
            _script(sdir + "/found_scan9_rm_0001_2.sh", cont, root, 1, 4, ident="t9-1-2")
            os.mkdir(sdir + "/found_scan9_rm_0001.sh.lock")
            fk = d + "/fake_deny"
            _fake(fk, "rm", 'case "$*" in *deny*) exit 1 ;; esac\nexec %s "$@"\n' % REAL_RM)
            _fake(fk, "hostname", "echo c-1\n")
            rc, out, err = _run(shell, run, cwd=d, path_first=fk)
            assert rc == 5 and left(1) == 6 and os.listdir(root + "/g1c") == ["adeny.tmp"], (sname, rc, out, err)
            os.rmdir(sdir + "/found_scan9_rm_0001.sh.lock")
            rc, out, err = _run(shell, run, cwd=d, path_first=fk)             # 일부 실패(1) — 다시 하면 실패한 것만 남는다
            assert rc == 1 and left(1) == 1, (sname, rc, out, err)
            # 조각은 없는데 이어 담은 파일만 있다(묶음이 깨졌다): 그 파일을 조용히 빼먹지 않고 알린다
            os.remove(sdir + "/found_scan9_rm_0001.sh")
            rc, out, err = _run(shell, run, cwd=d, path_first=fk)
            assert rc == 64 and "is missing but" in err and os.listdir(root + "/g1c") == ["adeny.tmp"], (sname, rc, out, err)
        finally:
            shutil.rmtree(d, ignore_errors=True)
    # 안내문 — 순서 · 끝 코드 · 멈추기 · 다시 실행 · 확인만 · 확인하지 못한 것을 적는다
    txt = FX.node_readme("found_scan9_rm", 8, "/mnt/nas01/p", "/ifs/data/p", "/ifs/data/p/a", FX.RM["f"], True, "스캔 #9").decode("utf-8")
    for s in ("found_scan9_rm_0001.sh … found_scan9_rm_0008.sh", "스캔 경로   /mnt/nas01/p", "스크립트의 경로   /ifs/data/p",
              "(경로 앞부분을 바꿨습니다)", "ls -ld '/ifs/data/p'", "run_node.sh", "touch /ifs/<둔 곳>/STOP", "grep finished",
              'grep -m5 "^d " /ifs/<둔 곳>/found_scan9_rm_0001.sh', "sh /ifs/<둔 곳>/found_scan9_rm_0001.sh check",
              "0 끝까지 감(지우지 못한 것 없음) · 1 지우지 못한 것이 있음 · 2 경로 없음 · 3 STOP", "4 처음 200개를 하나도 지우지 못함",
              "5 이미 도는 중 · 64 실행하지 않음", "130 신호로 멈춤", "0 이어도 skipped · missing 을 보세요", "끝 코드 64",
              "run_node.sh check", "STOP_FILE=", "도우미(run_node.sh)만 죽여서는 멈추지 않습니다", "already 앞 실행에서 이미 지움", ".state", "건드리지", "실제 아이실론 클러스터에서 확인하지 못했습니다",
              "다시 스캔하면 맞춰집니다", ".lock", "같은 번호에 _2, _3"):
        assert s in txt, s
    assert "\r\n" in txt and "\n" not in txt.replace("\r\n", "") and "검사를 끈 묶음" not in txt     # 윈도우에서도 줄이 맞게
    txt = FX.node_readme("s", 2, "/mnt/a", "/mnt/a", "/mnt/a", FX.RM["rf"], False).decode("utf-8")
    assert "(바꾸지 않았습니다 — 스캔한 서버와 같은 경로로 보이는 곳에서만 됩니다)" in txt and "rm -rf · 검사: 없음" in txt
    assert "‘일반 파일일 때만’ 검사를 끈 묶음입니다" in txt and "그 폴더를 통째로 지웁니다(rm -rf)" in txt
    print("C 실행 도우미(run_node.sh) — 셸 %d가지: 확인만 · 노드 이름의 번호(긴 이름도) · 번호 직접 · 없는 조각 · 이상한 번호 · "
          "이어 담은 파일(번호 순서) · 끝 코드(가장 큰 것)%s / 안내문(README.txt)" % (len(HAVE), _no_fake()))


# ───────────────────────────── G ─────────────────────────────

def _claimed(script) -> set:
    """조각 옆의 기록(.state · 죽은 실행이 남긴 .state.new)이 ‘지웠다’고 적은 줄 번호들."""
    got = set()
    for x in (script + ".state", script + ".state.new"):
        if not os.path.isfile(x):
            continue
        with open(x) as fh:
            rows = fh.read().split("\n")
        assert rows[0].startswith("#"), (x, rows[:2])
        for row in rows[1:]:
            f = row.split()
            if len(f) == 2 and f[0].isdigit() and f[1].isdigit():
                got.update(range(int(f[0]), int(f[1]) + 1))
    return got


def check_g_property() -> None:
    """되풀이 실행의 성질 — 임의의 실패 · 임의의 자리의 STOP · 신호 · 갑자기 죽음을 섞어 여러 번 돌려도, 기록이 ‘지웠다’고 적은
    줄은 **정말 지운 줄뿐**이다(지우지 않은 줄을 ‘이미 지움’으로 건너뛰면 그 파일은 영영 남는다 — 이 틀에서 가장 나쁜 고장).
    죽지 않고 끝난 실행 뒤에는 기록이 지운 줄 전부와 같다. 씨(seed)를 정해 두어 언제나 같은 차례로 돈다."""
    import random
    n = 300
    runs = used = 0
    for si, (sname, shell) in enumerate(HAVE):
        if not _fake_ok(shell):                                               # 가짜 rm 으로 실패·멈춤을 낼 수 없는 셸
            continue
        used += 1
        for seed in (11, 12):
            rnd = random.Random(seed * 100 + si)
            d = tempfile.mkdtemp(prefix="iu2170g_")
            try:
                root, sdir, fk = d + "/ifs/p", d + "/sc", d + "/fk"
                paths = []
                for a in range(6):
                    os.makedirs("%s/d%d" % (root, a))
                    for k in range(n // 6):
                        paths.append("%s/d%d/f%03d.tmp" % (root, a, a * (n // 6) + k + 1))
                for x in paths:
                    with open(x, "wb"):
                        pass
                os.makedirs(sdir)
                sc = _script(sdir + "/prop_0001.sh", paths, root, ident="g%d-1-1" % seed)
                # 가짜 rm: 정해진 이름은 실패 · 정해진 파일을 지운 바로 뒤에 일을 낸다(STOP · 신호 · 죽임). 스크립트의 제 정리는 그대로
                _fake(fk, "rm", 'if [ "$2" != "--" ]; then exec %s "$@"; fi\ncase "$3" in $FAIL) exit 1 ;; esac\n'
                                '%s -f -- "$3" || exit 1\ncase "$3" in */f$TRIG.tmp)\n  case "$ACT" in stop) : > "$STOPF" ;; '
                                'term) kill -TERM $PPID ;; kill) kill -9 $PPID ;; esac ;;\nesac\nexit 0\n' % (REAL_RM, REAL_RM))
                kills = 0
                for i in range(5):
                    last = i == 4
                    act = "none" if last else rnd.choice(["stop", "term", "kill", "none"])
                    fail = "" if last else rnd.choice(["", "*[3].tmp", "*[05].tmp", "*[1-4]?.tmp"])
                    trig = "%03d" % rnd.randint(1, n)
                    if os.path.exists(sdir + "/STOP"):
                        os.remove(sdir + "/STOP")
                    if os.path.isdir(sc + ".lock"):                           # 죽은 실행이 남긴 잠금 — 안내문대로 지우고 다시
                        os.rmdir(sc + ".lock")
                    rc, out, err = _run(shell, sc, cwd=d, path_first=fk,
                                        env={"FAIL": fail, "ACT": act, "TRIG": trig, "STOPF": sdir + "/STOP"})
                    runs += 1
                    gone = set(k + 1 for k, x in enumerate(paths) if not os.path.exists(x))
                    said = _claimed(sc)
                    ctx = (sname, seed, i, act, fail, trig, rc, err[-300:])
                    assert said <= gone, ("지우지 않은 줄을 지웠다고 적음", sorted(said - gone)[:10], ctx)
                    if rc in (-9, 137):
                        kills += 1
                    else:
                        f = _fin(out)
                        # ‘다룬 줄’ = 센 것의 합(신호로 멈출 때도 — 하던 줄을 세고 기록한 뒤에 멈춘다)
                        assert f[2] == rc and f[5] + f[6] + f[7] + f[8] + f[9] == f[3], (f, ctx)
                        assert not os.path.exists(sc + ".state.new") and not os.path.exists(sc + ".lock"), ctx
                    # 죽지 않았으면 기록 = 지운 줄 전부. 죽은 적이 있으면 그때마다 마지막 200줄쯤의 기록을 잃을 수 있다
                    assert len(gone - said) <= 200 * kills, (len(gone - said), kills, ctx)
                    if last:
                        assert rc == 0 and len(gone) == n and f[5] + f[6] + f[7] == n and f[6] <= len(said), (f, ctx)
                rc, out, err = _run(shell, sc, cwd=d, args=["check"])         # 검증: 남은 것이 없다
                f = _fin(out, check=True)
                assert rc == 0 and f[5] == 0 and f[6] == len(_claimed(sc)) and f[6] + f[7] == n, (sname, seed, f, err)
            finally:
                shutil.rmtree(d, ignore_errors=True)
    print("G 되풀이 실행의 성질 — 셸 %d가지 × 씨 2개 · 실행 %d번(임의의 실패 · STOP · 신호 · 갑자기 죽음): 기록이 지웠다고 적은 줄은 "
          "정말 지운 줄뿐 · 죽지 않은 실행 뒤에는 기록 = 지운 줄 전부" % (used, runs))
    assert used >= 1 and runs >= 10, (used, runs)


# ───────────────────────────── D ─────────────────────────────

def check_d_server() -> None:
    d = tempfile.mkdtemp(prefix="iu2170d_")
    httpd = None
    from isilon_usage import systune as SY
    mounts0 = SY.parse_nfs_mounts
    try:
        root = d + "/mnt/nas01/projects"
        want = _tree(root)
        os.makedirs(d + "/ifs/data")
        os.symlink(root, d + "/ifs/data/projects")                            # ‘클러스터에서 보는 경로’ — 같은 파일을 다른 경로로
        cluster = d + "/ifs/data/projects"
        SY.parse_nfs_mounts = lambda: [{"device": "nas01.example:" + d + "/ifs/data", "mount": d + "/mnt/nas01", "fstype": "nfs",
                                        "options": {}}]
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
            st, _h, b = get(path)
            return st, json.loads(b.decode())
        st, j = post("/api/scan/start", {"path": root, "engine": "pscan", "find": {"patterns": ["*.tmp"]}})
        assert st == 200 and j["ok"], (st, j)
        sid = j["scan_id"]
        end = time.time() + 60
        while time.time() < end:
            sc = getj("/api/scans")[1]
            if [s for s in sc["scans"] if s["id"] == sid and s["status"] == "done"] and sid not in sc["running"]:
                break
            time.sleep(0.05)
        st, sm = getj("/api/find/summary?scan=%d" % sid)
        assert sm["find"]["total"] == len(want) == 250
        # 경로 제안: 마운트의 원본으로 본 서버 쪽 경로
        assert sm["prefix_hint"] == {"prefix": cluster, "device": "nas01.example:" + d + "/ifs/data", "mount": d + "/mnt/nas01",
                                     "ifs": False}, sm["prefix_hint"]
        q = "/api/find/export?scan=%d" % sid
        px = "&prefix=" + urllib.request.quote(cluster)
        # 확인(check=1): 조각 수 · 조각마다의 줄 수 · 노드용인가
        st, c = getj(q + "&fmt=sh&compress=zip&parts=4&check=1" + px)
        assert st == 200 and c["ok"] and c["by_parts"] == 4 and c["parts"] == 4 and c["per"] == 63 and c["node"] is True, c
        assert c["most"] == 250 and c["exact"] is True and c["lines"] == 0 and c["name"] == "found_scan%d_rm.sh.zip" % sid
        st, c = getj(q + "&fmt=csv&compress=zip&parts=4&check=1")
        assert c["ok"] and c["node"] is False and c["by_parts"] == 4
        st, c = getj(q + "&fmt=sh&compress=zip&lines=100&check=1")                       # 줄 수로 나눌 때는 예전 값 그대로
        assert c["ok"] and c["by_parts"] == 0 and c["node"] is False and c["lines"] == 100 and c["parts"] == 3
        for bad, why in (("&fmt=sh&compress=zip&parts=4&lines=10", FX.PARTS_BOTH_WHY), ("&fmt=sh&parts=4", FX.PARTS_ZIP_WHY),
                         ("&fmt=sh&compress=zip&parts=zz", FX.PARTS_WHY)):
            st, c = getj(q + bad + "&check=1")
            assert st == 400 and c["ok"] is False and c["reason"] == why, (bad, st, c)
            st, _h, b = get(q + bad)
            assert st == 400 and json.loads(b.decode())["reason"] == why
        # 내려받기 → 풀기 → ‘클러스터 경로’에서 조각마다 실행: 찾은 파일만 지워진다
        st, h, b = get(q + "&fmt=sh&compress=zip&parts=4" + px)
        assert st == 200 and h["Content-Type"] == "application/zip" and ("found_scan%d_rm.sh.zip" % sid) in h["Content-Disposition"]
        files = _zip(b)
        stem = "found_scan%d_rm" % sid
        assert sorted(files) == sorted(["%s_%04d.sh" % (stem, i) for i in range(1, 5)] + ["README.txt", "run_node.sh"])
        un = d + "/ifs/scripts"
        os.makedirs(un)
        for nm, body in files.items():
            with open(os.path.join(un, nm), "wb") as fh:
                fh.write(body)
        assert all(x.startswith(cluster.encode() + b"/") for i in range(1, 5) for x in _lines(files["%s_%04d.sh" % (stem, i)]))
        others = sorted(os.path.join(dp, f) for dp, _dn, fn in os.walk(root) for f in fn if not f.endswith(".tmp"))
        assert len(others) == 60
        ids = [re.search(rb"^ID='([0-9a-f]+)-(\d+)-1'$", files["%s_%04d.sh" % (stem, i)], re.M).groups() for i in range(1, 5)]
        assert len({x[0] for x in ids}) == 1 and len(ids[0][0]) == 22 and [x[1] for x in ids] == [b"1", b"2", b"3", b"4"], ids
        fk = d + "/fk"
        # 먼저 확인만(지우지 않는다) — 조각을 직접 · 도우미로
        rc, out, err = _run(["sh"], "%s/%s_0003.sh" % (un, stem), args=["check"])
        f = _fin(out, check=True)
        assert rc == 0 and f[:3] == (3, 4, 0) and f[5] == f[3] and f[6:] == (0, 0, 0, 0), (rc, out, err)
        num = (lambda k: []) if _fake_ok(["sh"]) else (lambda k: [str(k)])    # (가짜 hostname 을 쓰지 않는 sh 면 번호를 직접 준다)
        _fake(fk, "hostname", "echo isilon-2\n")
        rc, out, err = _run(["sh"], un + "/run_node.sh", path_first=fk, args=["check"] + num(2))
        assert rc == 0 and "check only" in out, (rc, out, err)
        assert len([1 for dp, _dn, fn in os.walk(root) for x in fn]) == 310
        done = 0
        for i in (3, 1):                                                      # 조각을 직접 · 아무 순서로
            rc, out, err = _run(["sh"], "%s/%s_%04d.sh" % (un, stem, i))
            f = _fin(out)
            assert rc == 0 and f[:3] == (i, 4, 0) and f[5] == f[3] and f[6:] == (0, 0, 0, 0), (rc, out, err)
            done += f[5]
        for k in (2, 4):                                                      # 도우미로(노드 이름의 번호)
            _fake(fk, "hostname", "echo isilon-%d\n" % k)
            rc, out, err = _run(["sh"], un + "/run_node.sh", path_first=fk, args=num(k))
            assert rc == 0, (rc, out, err)
            with open("%s/%s_%04d.log" % (un, stem, k)) as fh:
                f = _fin(fh.read())
            assert f[0] == k and f[6:] == (0, 0, 0, 0)
            done += f[5]
        assert done == 250
        left = sorted(os.path.join(dp, f) for dp, _dn, fn in os.walk(root) for f in fn)
        assert left == others and not os.path.exists(d + "/PWNED") and not os.path.exists(un + "/PWNED")
        # 다시 실행 · 확인만: 지운 줄은 건드리지 않고 ‘이미 지움’으로 센다(다시 생긴 같은 이름의 파일도 그대로 둔다)
        back = sorted(want)[0]
        with open(back, "wb"):
            pass
        def sweep(*extra):
            tot = [0, 0, ""]
            for i in range(1, 5):
                rc, out, err = _run(["sh"], "%s/%s_%04d.sh" % (un, stem, i), args=list(extra))
                f = _fin(out, check=bool(extra))
                assert rc == 0 and f[5] + f[6] == f[3] and f[7:] == (0, 0, 0), (i, extra, out, err)
                tot = [tot[0] + f[5], tot[1] + f[6], tot[2] + err]
            return tot
        assert sweep()[:2] == [0, 250] and os.path.isfile(back)               # 다시 실행: 전부 ‘이미 지움’ — 다시 생긴 파일은 그대로
        chk = sweep("check")                                                  # 검증: 디스크에서 본다 — 다시 생긴 하나를 알린다
        assert chk[:2] == [1, 249] and "1 lines recorded as deleted exist again" in chk[2], chk
        os.remove(back)
        assert sweep("check") == [0, 250, ""]
        # 서버에 저장도 같은 묶음(로그인 필요) · 상태에 조각 수
        st, j = post("/api/find/export/save", {"scan_id": sid, "fmt": "sh", "compress": "zip", "parts": 4, "prefix": cluster})
        assert st == 401, (st, j)
        ctl.setup_op_password("test1234")
        tok = ctl.unlock("test1234")["token"]
        for bad in (True, 1.5, [4], {"n": 4}):
            st, j = post("/api/find/export/save", {"scan_id": sid, "fmt": "sh", "compress": "zip", "parts": bad}, tok)
            assert st == 400 and j["reason"] == "parts 는 정수여야 합니다.", (bad, st, j)
        st, j = post("/api/find/export/save", {"scan_id": sid, "fmt": "sh", "compress": "zip", "parts": 4, "lines": 5}, tok)
        assert st == 400 and j["reason"] == FX.PARTS_BOTH_WHY
        st, j = post("/api/find/export/save", {"scan_id": sid, "fmt": "sh", "compress": "zip", "parts": 4, "prefix": cluster}, tok)
        assert st == 200 and j["ok"] and j["save"]["by_parts"] == 4, (st, j)
        end = time.time() + 30
        v = None
        while time.time() < end:
            v = getj("/api/find/export/save/status?scan=%d" % sid)[1]["save"]
            if v and v["state"] in ("done", "cancelled", "error"):
                break
            time.sleep(0.02)
        assert v["state"] == "done" and v["by_parts"] == 4 and v["parts"] == 4 and v["lines"] == 0 and v["pack"] == "zip", v
        with open(v["file"], "rb") as fh:
            saved = _zip(fh.read())
        assert sorted(saved) == sorted(files)
        # 내려받은 것과 같은 내용 — 만든 때와 묶음의 표(내보낼 때마다 다르다)만 다르다
        stamp = re.compile(rb"\xeb\xa7\x8c\xeb\x93\xa0 \xeb\x95\x8c \d{4}-\d\d-\d\d \d\d:\d\d:\d\d|^ID='[0-9a-f]+-", re.M)
        for nm in files:
            assert stamp.sub(b"T", saved[nm]) == stamp.sub(b"T", files[nm]), nm
        sid2 = re.search(rb"^ID='([0-9a-f]+)-1-1'$", saved["%s_0001.sh" % stem], re.M).group(1)
        assert sid2 != ids[0][0], (sid2, ids)                                 # 다른 묶음 → 앞 묶음의 기록을 제 것으로 읽지 않는다
    finally:
        SY.parse_nfs_mounts = mounts0
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()
        shutil.rmtree(d, ignore_errors=True)
    print("D 서버: 경로 제안 · 확인(check=1) · 거절 · 내려받아 풀고 ‘클러스터 경로’에서 확인만 → 실행(조각 직접 · 도우미) — 찾은 "
          "파일만 지움 → 다시 실행(이미 지움) · 서버에 저장(같은 묶음 · 조각 수 · 묶음마다 다른 표)")


# ───────────────────────────── E ─────────────────────────────

def check_e_hint() -> None:
    m = [{"device": "nas01.example:/ifs/data", "mount": "/mnt/nas01", "fstype": "nfs"},
         {"device": "nas01.example:/ifs/data/proj/deep", "mount": "/mnt/nas01/proj/deep", "fstype": "nfs4"},
         {"device": "10.0.0.5:/", "mount": "/mnt/v4", "fstype": "nfs4"},
         {"device": "[fe80::1]:/ifs/x\\040y", "mount": "/mnt/sp ace", "fstype": "nfs"},
         {"device": "weird-no-colon", "mount": "/mnt/odd", "fstype": "nfs"}]
    h = FX.prefix_hint
    assert h("/mnt/nas01/proj/a", m) == {"prefix": "/ifs/data/proj/a", "device": "nas01.example:/ifs/data", "mount": "/mnt/nas01", "ifs": True}
    assert h("/mnt/nas01", m)["prefix"] == "/ifs/data" and h("/mnt/nas01/", m)["prefix"] == "/ifs/data"
    assert h("/mnt/nas01/proj/deep/z", m)["prefix"] == "/ifs/data/proj/deep/z" and h("/mnt/nas01/proj/deep/z", m)["mount"] == "/mnt/nas01/proj/deep"
    assert h("/mnt/v4/home", m) is None and h("/mnt/v4", m) is None           # 서버:/ (NFSv4 의 가상 루트) — 실제 경로를 알 수 없다
    m2 = [{"device": "n1:/ifs/", "mount": "/mnt/s", "fstype": "nfs"}, {"device": "n1://ifs//d", "mount": "/mnt/t/", "fstype": "nfs"}]
    assert h("/mnt/s/a", m2)["prefix"] == "/ifs/a" and h("/mnt/t/a", m2)["prefix"] == "/ifs/d/a"   # 끝의 / · // 가 있어도
    assert FX.check_prefix("/ifs//data/") == ("/ifs/data", None) and FX.check_prefix("//ifs") == ("/ifs", None)
    assert h("/mnt/sp ace/q", m)["prefix"] == "/ifs/x y/q"                    # 마운트 표의 빈칸 표기(\040)
    for none in ("/data/local", "relative", "/mnt/nas011/x", "/mnt/odd/a", "", None):
        assert h(none, m) is None, none
    assert h("/mnt/nas01/a", []) is None and h("/mnt/nas01/a/../b", m) is None            # .. 이 든 경로는 제안하지 않는다
    assert FX.prefix_hint("/definitely/not/nfs") is None                      # 실제 마운트 표로도 오류 없이
    print("E 경로 제안: 가장 깊은 마운트 · 하위 경로 · 가상 루트(제안하지 않음) · 끝의 /·// · 빈칸 · 마운트가 아닌 경로")


# ───────────────────────────── F ─────────────────────────────

def _read(name, base=None) -> str:
    with open(os.path.join(base or os.path.join(REPO, "isilon_usage"), name), encoding="utf-8") as fh:
        return fh.read()


def check_f_docs() -> None:
    assert tuple(int(v) for v in __version__.split(".")[:2]) >= (2, 17), __version__
    html = _read("dashboard.html")
    for s in ('data-fexpk="parts"', 'id="foundExpParts"', 'id="foundExpNode"', "function _foundExpParts(", "function _foundExpSplit(",
              "function _foundNodeGuide(", '"&parts=" + k', "body.parts = _foundExpParts()", 'data-fexp="hint"', "s.prefix_hint",
              "_fd.sum.split.max_parts", "v.by_parts ?", 'k === "prefix" || k === "lines" || k === "parts"',
              "run_node.sh", "아이실론 노드에서 지우는 순서", "줄 수와 개수 가운데 하나만 적으세요."):
        assert s in html, s
    for i in ("foundExpParts", "foundExpNode", "foundExpLines"):
        assert len(re.findall(r'id="%s"' % i, html)) == 1, i
    en = _read("i18n_en.js")
    for s in ("개로", "나눌 개수는 1 이상의 정수여야 합니다.", "줄 수와 개수 가운데 하나만 적으세요.", "조각 수", "이 값 넣기",
              "아이실론 노드에서 지우는 순서", "노드마다 자기 몫을 실행합니다.", "마운트 정보로 본 서버 쪽 경로:"):
        assert ('"%s":' % s) in en and s in html, s
    src = _read("server.py")
    assert 'base["prefix_hint"] = findexpmod.prefix_hint(root)' in src and '"parts 는 정수여야 합니다."' in src
    assert 'by_parts=plan.get("by_parts") or 0' in src and src.count("findexpmod.plan(") == 2 and src.count("findexpmod.pack_plan(") == 1
    fx = _read("findexport.py")
    for s in ("def part_sizes(", "def node_head(", "def node_runner(", "def node_readme(", "def prefix_hint(", "def parts_arg(",
              "stable: bool = False", "head_on_next: bool = True", "count_only: bool = False"):
        assert s in fx, s
    docs = os.path.join(REPO, "docs")
    guide = _read("USER_GUIDE.md", docs)
    for s in ("parts=", "run_node.sh", "개수로 나눠", "노드별", "STOP", "prefix_hint", "확인하지 못했습니다"):
        assert s in guide, s
    log = _read("CHANGELOG.md", REPO)
    sec = log.split("## [2.17.0]")[1].split("## [2.16.1]")[0]
    for s in ("개수로 나눠", "노드", "run_node.sh", "경로 앞부분", "셸"):
        assert s in sec, s
    assert "2.17.0" in _read("PROMPT_HISTORY.md", docs) and "노드별" in _read("README.md", REPO)
    print("F 화면·문서: ‘개로’ 칸 · 경로 제안 · 노드 안내 · 영어 사전 · 서버 연결 · 문서")


def main() -> int:
    check_a_split()
    check_b_shells()
    check_c_runner()
    check_d_server()
    check_e_hint()
    check_f_docs()
    check_g_property()
    print("\n2.17.0 회귀: 전부 통과")
    return 0


if __name__ == "__main__":
    sys.exit(main())
