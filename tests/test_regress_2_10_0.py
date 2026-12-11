#!/usr/bin/env python3
"""2.10.0 회귀 — 찾은 목록을 줄 수로 나눠, 나눈 파일 전부를 ZIP 하나로 내보내기(내려받기 · 서버에 저장)

사용자 요청: "파일을 사용자가 지정한 라인 단위로 분할해서, 전체 분할된 파일을 압축해서 export 하는 기능 추가".

A. 포장 함수 — 경계 표시(NEXT)는 빈 바이트라 뜻을 모르는 곳에 가도 아무것도 쓰이지 않는다 · 항목 N개마다(다음 항목이 있을
   때만) 파일을 나눈다 · 이름은 처음부터 네 자리 번호 · 나눈 파일마다 첫머리 · 크기 상한과 함께 쓰여도 줄이 두 파일에 걸치지
   않는다 · 파일 수 상한을 넘으면 끝 기록 없이 멈춘다 · 나누지 않을 때는 예전과 같다 · 인자 읽기 · 상한 사유
B. 서버 — 네 형식 × 옵션에서 나눈 것을 이으면 나누지 않은 것과 같다 · check=1 의 수가 실제와 같다 · 거절(ZIP 아님 · 잘못된
   값 · 파일 수 상한 · 지운 기록) · 서버에 저장한 묶음이 내려받은 묶음과 같다 · 값의 꼴 · 결과·감사 기록 · 상한을 지나친 경우
   쓰던 파일이 남지 않는다 · 풀어서 번호 순서대로 돌리면 목록 전체가 지워진다(실제 실행)
C. 화면·문서·버전 문자열
"""
import gzip
import io
import json
import os
import re
import shutil
import subprocess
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
from isilon_usage import audit as AU, finddelete as FD, findfiles as FF, findexport as FX, findsave as FS  # noqa: E402
from isilon_usage import SCHEMA_VERSION, __version__  # noqa: E402
from isilon_usage import upgrade as UP  # noqa: E402


def _read(name, base=HERE):
    with open(os.path.join(base, name), encoding="utf-8") as f:
        return f.read()


def _zip(b):
    zf = zipfile.ZipFile(io.BytesIO(b))
    assert zf.testzip() is None
    return zf


# ---------------------------------------------------------------- A
def check_a_unit() -> None:
    # ---- 경계 표시: 빈 바이트 — 뜻을 모르는 곳(그대로 잇기 · gzip)에 가도 아무것도 쓰이지 않는다
    assert isinstance(FX.NEXT, bytes) and FX.NEXT == b"" and not FX.NEXT and len(FX.NEXT) == 0
    assert b"".join([b"a\n", FX.NEXT, b"b\n"]) == b"a\nb\n"
    assert gzip.decompress(b"".join(FX.pack_gzip(iter([b"a\n", FX.NEXT, b"b\n"]), "x.txt"))) == b"a\nb\n"

    # ---- 표: 머리줄을 뺀 항목 N개마다, 다음 항목이 있을 때만 나눈다
    def csv(n, every):
        return list(FX.csv_chunks(iter(["H\r\n"] + ["r%d\r\n" % i for i in range(n)]), every))

    def shape(chunks):
        return ["|" if c is FX.NEXT else c.count(b"\r\n") for c in chunks]

    assert shape(csv(25, 10)) == [11, "|", 10, "|", 5]
    assert shape(csv(20, 10)) == [11, "|", 10]                  # 딱 떨어지면 빈 파일을 만들지 않는다
    assert shape(csv(10, 10)) == [11] and shape(csv(1, 10)) == [2] and shape(csv(0, 10)) == [1]
    assert shape(csv(3, 1)) == [2, "|", 1, "|", 1]
    assert shape(csv(25, 0)) == [26] and not any(c is FX.NEXT for c in csv(25, 0))     # 나누지 않으면 예전 그대로
    assert b"".join(csv(25, 10)) == b"".join(csv(25, 0))        # 내용은 같다(경계 표시는 빈 바이트)
    big = ["H\r\n"] + [("r%07d," % i) + "x" * 300 + "\r\n" for i in range(4000)]   # 조각(256KB)보다 큰 묶음에서도
    ch = list(FX.csv_chunks(iter(big), 1500))
    assert sum(1 for c in ch if c is FX.NEXT) == 2 and b"".join(ch) == "".join(big).encode()

    # ---- ZIP: 이름은 처음부터 네 자리 번호, 둘째 파일부터 첫머리, 담은 파일 수를 알려 준다
    info: dict = {}
    zf = _zip(b"".join(FX.pack_zip(iter(csv(25, 10)), "found_scan7.csv", head=b"H\r\n", numbered=True, info=info)))
    assert zf.namelist() == ["found_scan7_0001.csv", "found_scan7_0002.csv", "found_scan7_0003.csv"] and info == {"parts": 3}
    assert zf.read("found_scan7_0001.csv") == b"H\r\n" + b"".join(b"r%d\r\n" % i for i in range(10))
    assert zf.read("found_scan7_0002.csv") == b"H\r\n" + b"".join(b"r%d\r\n" % i for i in range(10, 20))
    assert zf.read("found_scan7_0003.csv") == b"H\r\n" + b"".join(b"r%d\r\n" % i for i in range(20, 25))
    assert all(zi.file_size < (1 << 32) and (zi.external_attr >> 16) == 0o644 for zi in zf.infolist())
    assert _zip(b"".join(FX.pack_zip(iter(csv(20, 10)), "a.csv", head=b"H\r\n", numbered=True))).namelist() == [
        "a_0001.csv", "a_0002.csv"]
    one = _zip(b"".join(FX.pack_zip(iter(csv(0, 10)), "a.csv", head=b"H\r\n", numbered=True)))      # 머리줄뿐
    assert one.namelist() == ["a_0001.csv"] and one.read("a_0001.csv") == b"H\r\n"
    info = {}
    empty = _zip(b"".join(FX.pack_zip(iter([]), "a_paths.txt", numbered=True, info=info)))          # 내용이 없어도 파일 하나
    assert empty.namelist() == ["a_paths_0001.txt"] and empty.read("a_paths_0001.txt") == b"" and info == {"parts": 1}
    assert FX.split_name("a.csv", 1) == "a_0001.csv" and FX.split_name("a_rm.sh", 12) == "a_rm_0012.sh"
    assert FX.split_name("noext", 3) == "noext_0003" and FX.split_name("a.csv", 9999) == "a_9999.csv"
    names = [FX.split_name("f_rm.sh", k) for k in (1, 2, 10, 100, 999, 1000, 9999)]
    assert names == sorted(names)                               # 이름 순서 = 목록의 순서(번호를 네 자리로 맞춘 까닭)

    # ---- 크기 상한과 함께: 한 파일이 상한보다 커지면 줄 수가 차기 전에 다음 번호로 — 줄은 두 파일에 걸치지 않는다
    rows = ["H\r\n"] + [("%05d," % i) + "x" * 90 + "\r\n" for i in range(3000)]

    def small_chunks(lines, every):                              # 조각을 잘게(행마다) — 크기 상한이 줄 수보다 먼저 걸리게
        n = -1
        for ln in lines:
            if every and n > 0 and n % every == 0:
                yield FX.NEXT
            n += 1
            yield ln.encode()
    info = {}
    zf = _zip(b"".join(FX.pack_zip(small_chunks(rows, 1000), "f.csv", head=b"H\r\n", numbered=True, part_bytes=40000,
                                   info=info)))
    names = zf.namelist()
    assert names == [FX.split_name("f.csv", k) for k in range(1, len(names) + 1)] and info["parts"] == len(names) > 3
    got = []
    for n in names:
        body = zf.read(n)
        assert body.startswith(b"H\r\n") and body.endswith(b"\r\n") and len(body) <= 40000 + 200, n
        part = body[3:].split(b"\r\n")[:-1]
        assert 0 < len(part) <= 1000 and all(len(x) == 96 for x in part), (n, len(part))        # 온전한 줄만
        got += part
    assert got == [r[:-2].encode() for r in rows[1:]]            # 빠진 줄·겹친 줄 없이 순서대로
    cuts = [int(zf.read(n)[3:8]) for n in names]                 # 파일마다 첫 줄의 번호 — 1000·2000 에서는 반드시 새 파일
    assert 1000 in cuts and 2000 in cuts, cuts

    # ---- 파일 수 상한: 넘으면 멈추고 끝 기록을 내보내지 않는다(받은 것은 ZIP 으로 열리지 않는다)
    out = []
    try:
        for b in FX.pack_zip(iter(csv(50, 1)), "a.csv", numbered=True, max_parts=5):
            out.append(b)
        raise AssertionError("상한을 넘겼는데 멈추지 않음")
    except FX.TooManyParts as e:
        assert "5개" in str(e) and "줄 수를 늘려" in str(e)
    try:
        zipfile.ZipFile(io.BytesIO(b"".join(out)))
        raise AssertionError("끊긴 ZIP 이 열림")
    except zipfile.BadZipFile:
        pass
    assert isinstance(FX.TooManyParts("x"), ValueError)
    assert len(_zip(b"".join(FX.pack_zip(iter(csv(5, 1)), "a.csv", numbered=True, max_parts=5))).namelist()) == 5   # 딱 상한까지는 된다
    assert FX.SPLIT_MAX_PARTS == 9999 and len("%04d" % FX.SPLIT_MAX_PARTS) == 4      # 번호 자릿수와 상한이 맞는다

    # ---- 나누지 않을 때는 예전과 같다(이름에 번호 없음 · 크기로 이어 담을 때는 _2, _3)
    assert _zip(b"".join(FX.pack_zip(iter([b"a\n", b"b\n"]), "a.csv"))).namelist() == ["a.csv"]
    assert _zip(b"".join(FX.pack_zip(iter([b"a" * 60, b"b" * 60]), "a.csv", part_bytes=100))).namelist() == ["a.csv", "a_2.csv"]
    info = {}
    b"".join(FX.pack_zip(iter([b"a" * 60, b"b" * 60]), "a.csv", part_bytes=100, info=info))
    assert info == {"parts": 2}

    # ---- pack · pack_plan: 계획에 lines 가 있으면 번호 붙인 이름, 없으면 예전 그대로
    def plan(pack, lines):
        return {"name": "found_scan7.csv", "ctype": "text/csv", "pack": pack, "fmt": "csv", "head": b"H\r\n", "lines": lines,
                "open": lambda: iter(csv(25, lines))}
    info = {}
    name, ctype, chunks = FX.pack_plan(plan("zip", 10), info)
    assert (name, ctype) == ("found_scan7.csv.zip", "application/zip")
    assert len(_zip(b"".join(chunks)).namelist()) == 3 and info == {"parts": 3}
    name, ctype, chunks = FX.pack_plan(plan("zip", 0))
    assert _zip(b"".join(chunks)).namelist() == ["found_scan7.csv"]
    name, ctype, chunks = FX.pack_plan(plan(None, 0))
    assert (name, ctype) == ("found_scan7.csv", "text/csv") and b"".join(chunks) == b"".join(csv(25, 0))
    name, ctype, chunks = FX.pack_plan(plan("gz", 0))
    assert (name, ctype) == ("found_scan7.csv.gz", "application/gzip")

    # ---- 인자 읽기
    for v, want in (("", 0), (None, 0), ("0", 0), (" 0 ", 0), ("1", 1), ("100", 100), (" 2500 ", 2500),
                    (str(FX.SPLIT_MAX_LINES), FX.SPLIT_MAX_LINES)):
        assert FX.split_arg(v) == (want, None), v
    for v in ("abc", "-1", "1.5", "1e3", "1,000", "+5", "0x10", "²", "１２", "12 3", str(FX.SPLIT_MAX_LINES + 1), "9" * 11, "00"):
        n, why = FX.split_arg(v)
        assert n == 0 and why == FX.SPLIT_WHY, (v, n, why)

    # ---- 파일 수 상한의 사유: 상한까지는 되고, 넘으면 얼마로 하면 되는지 알려 준다(그 값으로는 된다)
    cap = FX.SPLIT_MAX_PARTS
    assert FX.split_why(0, True, 1) is None and FX.split_why(cap, True, 1) is None and FX.split_why(cap * 7, True, 7) is None
    for most, every in ((cap + 1, 1), (cap * 7 + 1, 7), (123456789, 1000), (10 ** 9, 50000)):
        why = FX.split_why(most, True, every)
        need = -(-most // cap)
        assert why and format(most, ",") in why and ("%s 이상" % format(need, ",")) in why and "많으면" not in why, why
        assert FX.split_why(most, True, need) is None and FX.split_why(most, True, need - 1) is not None, (most, need)
    why = FX.split_why(cap * 5 + 1, False, 5)
    assert "많으면" in why and "넉넉히" in why, why

    # ---- 항목 수: 시간 안에 세면 그 값(정확), 못 세면 그 범위에 걸친 단위의 합(넉넉히 — 정확하지 않음으로 알린다)
    roll0, units0 = FF.rollup, FF._units_for
    try:
        FF.rollup = lambda d, p, pi=None: {"total": [120, 0], "partial": False}
        assert FX.split_count("/x", "/r", None) == (120, True)
        FF.rollup = lambda d, p, pi=None: {"total": [7, 0], "partial": True}
        FF._units_for = lambda d, p, pi: iter([({}, True, 300), ({}, False, 45)])
        assert FX.split_count("/x", "/r", None) == (345, False)
    finally:
        FF.rollup, FF._units_for = roll0, units0
    print("A 포장 함수: 경계 표시 · 항목 N개마다 · 번호 붙인 이름·첫머리 · 크기 상한과 함께 · 파일 수 상한 · 나누지 않으면 예전 그대로 · "
          "인자·사유 OK")


# ---------------------------------------------------------------- B
def _tree(root):
    for top in ("a", "b", "c"):
        for sub in ("x", "y"):
            dd = "%s/%s/%s" % (root, top, sub)
            os.makedirs(dd)
            for k in range(50):
                with open("%s/f%02d.%s" % (dd, k, "log" if k % 5 else "dat"), "w") as fh:
                    fh.write("x" * (10 + k))
    for nm in ("띄어 쓴 이름.log", "it's \"quoted\".log", "한글,쉼표.log", "=수식.log", "$var `cmd`.log", "줄\n바꿈.log"):
        with open(root + "/a/x/" + nm, "w") as fh:
            fh.write("odd")


def _found(root):
    return sorted(os.path.join(dp, f) for dp, _dn, fn in os.walk(root) for f in fn if f.endswith((".log", ".dat")))


def check_b_server() -> None:
    d = tempfile.mkdtemp(prefix="iu2100b_")
    httpd = None
    cap0, count0 = FX.SPLIT_MAX_PARTS, FX.split_count
    try:
        root = d + "/mnt/nas01/projects"
        _tree(root)
        total = len(_found(root))
        assert total == 306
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

        def wait_done(sid):
            end = time.time() + 60
            while time.time() < end:
                sc = getj("/api/scans")[1]
                if [s for s in sc["scans"] if s["id"] == sid and s["status"] == "done"] and sid not in sc["running"]:
                    return
                time.sleep(0.05)
            raise AssertionError("스캔이 끝나지 않음")

        def wait_save(sid, states=("done", "cancelled", "error")):
            end = time.time() + 30
            while time.time() < end:
                s = getj("/api/find/export/save/status?scan=%d" % sid)[1]
                if s["save"] and s["save"]["state"] in states:
                    return s["save"]
                time.sleep(0.01)
            raise AssertionError("저장이 끝나지 않음")

        def query(args):
            return "".join("&%s=%s" % (k, urllib.request.quote(("1" if v else "0") if isinstance(v, bool) else str(v)))
                           for k, v in args.items())

        stamp = re.compile(rb"\xeb\xa7\x8c\xeb\x93\xa0 \xeb\x95\x8c \d{4}-\d\d-\d\d \d\d:\d\d:\d\d")   # '만든 때 <시각>'

        def norm(b):
            return stamp.sub(b"T", b)

        def files(folder):
            return sorted(os.listdir(folder)) if os.path.isdir(folder) else []

        st, j = post("/api/scan/start", {"path": root, "engine": "pscan", "find": {"patterns": ["*.log", "*.dat"]}})
        assert st == 200 and j["ok"], (st, j)
        sid = j["scan_id"]
        wait_done(sid)
        st, sm = getj("/api/find/summary?scan=%d" % sid)
        assert sm["find"]["total"] == total, sm["find"]
        assert sm["split"] == {"max_lines": FX.SPLIT_MAX_LINES, "max_parts": FX.SPLIT_MAX_PARTS}, sm.get("split")
        fdir = sm["find"]["dir"]
        exp = os.path.join(data, "export", os.path.basename(fdir))
        q = "/api/find/export?scan=%d" % sid

        def items(fmt, body, first):
            """파일 하나의 내용 → (첫머리, 항목들). first: 묶음의 첫 파일인가(스크립트는 첫 파일의 머리말이 더 길다)."""
            if fmt == "csv":
                head, rest = body.split(b"\r\n", 1)
                rows = rest.split(b"\r\n")
                assert rows[-1] == b""
                return head + b"\r\n", rows[:-1]
            if fmt == "paths0":
                rows = body.split(b"\0")
                assert rows[-1] == b""
                return b"", rows[:-1]
            if fmt == "paths":
                rows = body.split(b"\n")
                assert rows[-1] == b""
                return b"", rows[:-1]
            # sh — 명령 한 줄이 줄바꿈이 든 이름 때문에 여러 줄일 수 있다: 주석이 아닌 부분을 통째로 본다
            lines = body.split(b"\n")
            k = 0
            while k < len(lines) and (lines[k].startswith(b"#")):
                k += 1
            tail = len(lines)
            while tail > k and (lines[tail - 1] == b"" or lines[tail - 1].startswith(b"# \xeb\x81\x9d")):   # '# 끝'
                tail -= 1
            cmds = re.findall(rb"(?:\[ -f .*?\] && \[ ! -h .*?\] && )?rm -r?f -- '(?:[^']|'\\'')*'\n",
                              b"\n".join(lines[k:tail]) + b"\n", re.S)
            return b"\n".join(lines[:k]) + b"\n", cmds

        # ---- 네 형식 × 옵션 × 줄 수: 나눈 것을 이으면 나누지 않은 것과 같고, 파일마다 항목이 N개(마지막만 그보다 적다)
        n_checked = 0
        for fmt, opts in (("csv", {}), ("csv", {"files": True, "prefix": "/ifs/data/projects"}),
                          ("paths", {}), ("paths0", {}), ("paths0", {"todo": False, "files": False}),
                          ("sh", {}), ("sh", {"rm": "rf", "guard": False}), ("sh", {"prefix": "/ifs/data/p", "guard": True})):
            whole = get(q + "&fmt=%s%s" % (fmt, query(opts)))[2]
            _h0, all_items = items(fmt, whole, True)
            want = total - 1 if fmt == "paths" else total        # 줄바꿈이 든 이름 하나는 '줄마다 하나' 형식에 담지 못한다
            assert len(all_items) == want, (fmt, opts, len(all_items))
            for every in (1000, 306, 305, 100, 7):
                st, h, b = get(q + "&fmt=%s&compress=zip&lines=%d%s" % (fmt, every, query(opts)))
                assert st == 200 and h["Content-Type"] == "application/zip", (fmt, every, st)
                stem = "found_scan%d%s" % (sid, FX.SUFFIX[fmt])
                assert h["Content-Disposition"] == 'attachment; filename="%s.zip"' % stem
                zf = _zip(b)
                names = zf.namelist()
                assert names == [FX.split_name(stem, k) for k in range(1, -(-want // every) + 1)], (fmt, every, names)
                got = []
                for k, n in enumerate(names):
                    head, part = items(fmt, zf.read(n), k == 0)
                    assert len(part) == (every if k < len(names) - 1 else want - every * (len(names) - 1)), (fmt, every, n)
                    if fmt == "csv":
                        assert head == whole.split(b"\r\n", 1)[0] + b"\r\n" and head.startswith(b"\xef\xbb\xbf")   # 파일마다 머리줄
                    elif fmt == "sh":
                        assert head.startswith(b"#!/bin/sh\n"), n                                                # 파일마다 첫 줄
                        text = head.decode()
                        if k == 0:
                            assert ("명령 %d줄마다 파일을 나눠 담았습니다" % every) in text and "되살릴 수 없습니다" in text
                        else:
                            assert "이어지는 부분" in text and "번호 순서대로 모두 실행" in text
                    else:
                        assert head == b""
                    got += part
                assert got == all_items, (fmt, opts, every)       # 빠진 것·겹친 것 없이 순서대로
                if fmt == "sh":
                    last = zf.read(names[-1]).decode()
                    assert ("끝 — 명령 %d줄(나눠 담은 파일 전체의 합)" % want) in last
                n_checked += 1
        # 하위 폴더 · 이름 하나로 좁혀도 같다
        sub = urllib.request.quote(root + "/a")
        whole = get(q + "&path=%s&pi=0&fmt=csv" % sub)[2]
        n_sub = len(items("csv", whole, True)[1])
        assert n_sub == 86, n_sub                                   # a 아래의 *.log: 80개 + 이름이 별난 6개
        zf = _zip(get(q + "&path=%s&pi=0&fmt=csv&compress=zip&lines=30" % sub)[2])
        assert [len(items("csv", zf.read(n), False)[1]) for n in zf.namelist()] == [30, 30, n_sub - 60]

        # ---- check=1: 파일을 만들지 않고, 되는지·몇 개로 나뉘는지를 답한다(수는 실제 항목 수와 같다)
        st, j = getj(q + "&fmt=csv&compress=zip&lines=100&check=1")
        assert st == 200 and j["ok"] and (j["lines"], j["most"], j["exact"], j["parts"]) == (100, total, True, 4), j
        assert j["name"] == "found_scan%d.csv.zip" % sid and j["compress"] == "zip" and j["fmt"] == "csv", j
        st, j = getj(q + "&path=%s&pi=0&fmt=sh&compress=zip&lines=30&check=1" % sub)
        assert j["ok"] and (j["most"], j["parts"]) == (n_sub, 3), j
        st, j = getj(q + "&fmt=paths&check=1")                       # 나누지 않는 요청도 같은 검사
        assert st == 200 and j["ok"] and j["lines"] == 0 and j["parts"] is None and j["name"].endswith("_paths.txt"), j
        st, j = getj(q + "&fmt=csv&compress=zip&lines=%d&check=1" % (total + 5))
        assert j["ok"] and j["parts"] == 1, j

        # ---- 거절: ZIP 이 아니면 · 잘못된 값 — 파일이 아니라 사유를 준다(check 여부와 상관없이 같은 사유)
        for extra in ("", "&check=1"):
            for comp in ("", "&compress=gz", "&compress=none"):
                st, j = getj(q + "&fmt=csv&lines=100%s%s" % (comp, extra))
                assert st == 400 and j["reason"] == FX.SPLIT_ZIP_WHY, (comp, st, j)
            for bad in ("abc", "-1", "1.5", "1e3", "1%2C000", "99999999999"):
                st, j = getj(q + "&fmt=csv&compress=zip&lines=%s%s" % (bad, extra))
                assert st == 400 and j["reason"] == FX.SPLIT_WHY, (bad, st, j)
            st, j = getj(q + "&fmt=nope&compress=zip&lines=10" + extra)             # 형식이 먼저
            assert st == 400 and "fmt" in j["reason"], j
        for none in ("", "0"):                                       # 비우거나 0 이면 나누지 않는다(압축과 상관없이)
            st, h, b = get(q + "&fmt=csv&lines=" + none)
            assert st == 200 and b == get(q + "&fmt=csv")[2], none
        st, j = getj("/api/find/delete/export?scan=%d&compress=zip&lines=10" % sid)   # 지운 기록은 나눠 담지 않는다
        assert st == 400 and j["reason"] == FX.SPLIT_DELETED_WHY, (st, j)
        assert get("/api/find/delete/export?scan=%d&compress=zip&lines=0" % sid)[0] == 200

        # ---- 파일 수 상한: 넘을 요청은 만들기 전에 사유와 함께 거절 — 알려 준 줄 수로는 된다
        FX.SPLIT_MAX_PARTS = 3
        st, j = getj(q + "&fmt=csv&compress=zip&lines=100&check=1")
        assert st == 400 and "306개" in j["reason"] and "3개를 넘습니다" in j["reason"] and "102 이상" in j["reason"], j
        st, h, b = get(q + "&fmt=csv&compress=zip&lines=100")
        assert st == 400 and h["Content-Type"].startswith("application/json"), (st, h["Content-Type"])
        st, h, b = get(q + "&fmt=csv&compress=zip&lines=102")
        assert st == 200 and len(_zip(b).namelist()) == 3
        # 준비 단계의 수가 실제보다 적었던 드문 경우(묶음을 읽다 오류) — 만들다 멈춘다: 받은 것은 ZIP 으로 열리지 않는다
        FX.split_count = lambda found_dir, path, pidx=None: (0, True)
        st, h, b = get(q + "&fmt=csv&compress=zip&lines=10")
        assert st == 200
        try:
            zipfile.ZipFile(io.BytesIO(b))
            raise AssertionError("상한을 넘긴 ZIP 이 열림")
        except zipfile.BadZipFile:
            pass

        # ---- 서버에 저장: 로그인 필요 · 상한을 지나친 경우 실패로 끝나고 쓰던 파일이 남지 않는다
        st, j = post("/api/find/export/save", {"scan_id": sid, "fmt": "csv", "compress": "zip", "lines": 10})
        assert st == 401, (st, j)
        ctl.setup_op_password("test1234")
        tok = ctl.unlock("test1234")["token"]
        end0, seen = FS.SaveRun._end, []

        def spy(self, state, *a, **k):          # 끝났다고 알리는 순간 폴더에 남은 쓰던 파일(.part)
            seen.append((state, [f for f in files(self.dir) if f.endswith(FS.PART_EXT)]))
            return end0(self, state, *a, **k)

        FS.SaveRun._end = spy
        try:
            st, j = post("/api/find/export/save", {"scan_id": sid, "fmt": "csv", "compress": "zip", "lines": 10}, tok)
            assert st == 200 and j["ok"] and j["save"]["lines"] == 10 and j["save"]["parts"] is None, (st, j)
            v = wait_save(sid)
            assert v["state"] == "error" and "3개를 넘습니다" in v["err"] and "쓰던 파일은 지웠습니다" in v["err"], v
            assert v["file"] is None and v["parts"] is None and files(exp) == [], (v, files(exp))
            # 쓰던 파일을 치운 뒤에 '실패'를 알린다(먼저 알리면 사유의 '지웠습니다' 가 그 순간 참이 아니다 — 3.6 에서 드러난 순서)
            assert seen == [("error", [])], seen
            # 그만둘 때도 같은 순서
            del seen[:]
            gate, sv = threading.Event(), FS.Saver()

            def slow():
                yield b"x" * 10
                gate.wait(20)
                yield b"y"

            r = sv.start(scan_id=9, found_dir=d + "/fd9", what="list", out_dir=d + "/out9", plan={
                "name": "x.csv", "ctype": "text/csv", "pack": None, "fmt": "csv", "head": b"", "lines": 0, "open": slow})
            assert r["ok"], r
            end = time.time() + 10
            while time.time() < end and not [f for f in files(d + "/out9") if f.endswith(FS.PART_EXT)]:
                time.sleep(0.005)
            assert len(files(d + "/out9")) == 1, files(d + "/out9")          # 쓰는 중 — .part 하나
            assert sv.cancel()["ok"]
            gate.set()
            end = time.time() + 10
            while time.time() < end and sv.status(d + "/fd9")["state"] == "running":
                time.sleep(0.005)
            assert sv.status(d + "/fd9")["state"] == "cancelled" and seen == [("cancelled", [])] and files(d + "/out9") == [], (
                sv.status(d + "/fd9"), seen, files(d + "/out9"))
        finally:
            FS.SaveRun._end = end0
        FX.SPLIT_MAX_PARTS, FX.split_count = cap0, count0

        # ---- 서버에 저장: 저장한 묶음 = 내려받은 묶음(이름·수·내용) · 결과에 줄 수와 나눈 파일 수
        n_saved = 0
        for body in ({"fmt": "csv", "lines": 100}, {"fmt": "csv", "lines": "50", "files": True},
                     {"fmt": "paths", "lines": 64}, {"fmt": "paths0", "lines": 1000},
                     {"fmt": "sh", "lines": 77}, {"fmt": "sh", "lines": 120, "rm": "rf", "guard": False, "prefix": "/ifs/p"},
                     {"fmt": "csv", "lines": 30, "path": root + "/a", "pi": 0}):
            st, j = post("/api/find/export/save", dict(body, scan_id=sid, compress="zip"), tok)
            assert st == 200 and j["ok"], (body, st, j)
            v = wait_save(sid)
            assert v["state"] == "done" and v["pack"] == "zip" and v["lines"] == int(body["lines"]), v
            za = _zip(open(v["file"], "rb").read())
            zb = _zip(get(q + query(dict(body, compress="zip")))[2])
            assert za.namelist() == zb.namelist() and v["parts"] == len(za.namelist()), (body, za.namelist())
            assert all(norm(za.read(n)) == norm(zb.read(n)) for n in za.namelist()), body
            assert re.match(r"^found_scan%d(_[a-z0-9]+)?_\d{8}-\d{6}(-\d+)?\.(csv|txt|sh)\.zip$" % sid,
                            os.path.basename(v["file"])), v["file"]
            assert os.stat(v["file"]).st_mode & 0o111 == 0
            n_saved += 1
        assert len(files(exp)) == n_saved and not [f for f in files(exp) if f.endswith(FS.PART_EXT)]
        st, j = post("/api/find/export/save", {"scan_id": sid, "fmt": "csv", "compress": "zip"}, tok)   # 나누지 않으면 예전 그대로
        assert st == 200 and j["save"]["lines"] == 0, j
        v = wait_save(sid)
        assert v["state"] == "done" and v["lines"] == 0 and v["parts"] == 1, v
        assert _zip(open(v["file"], "rb").read()).namelist() == ["found_scan%d.csv" % sid]
        n_saved += 1

        # ---- 서버에 저장의 거절: 값의 꼴 · ZIP 아님 · 잘못된 값 · 지운 기록 — 아무것도 쓰지 않는다
        for bad in (True, False, 1.5, [100], {"n": 1}):
            st, j = post("/api/find/export/save", {"scan_id": sid, "fmt": "csv", "compress": "zip", "lines": bad}, tok)
            assert st == 400 and j["reason"] == "lines 는 정수여야 합니다.", (bad, st, j)
        for bad in ("x", "-3", "1.5", 0 - 5, FX.SPLIT_MAX_LINES + 1):
            st, j = post("/api/find/export/save", {"scan_id": sid, "fmt": "csv", "compress": "zip", "lines": bad}, tok)
            assert st == 400 and j["reason"] == FX.SPLIT_WHY, (bad, st, j)
        for body in ({"fmt": "csv", "lines": 100}, {"fmt": "csv", "lines": 100, "compress": "gz"}):
            st, j = post("/api/find/export/save", dict(body, scan_id=sid), tok)
            assert st == 400 and j["reason"] == FX.SPLIT_ZIP_WHY, (body, st, j)
        for n, why in ((5, FX.SPLIT_DELETED_WHY), ("5", FX.SPLIT_DELETED_WHY), (True, "lines 는 정수여야 합니다.")):   # 값의 꼴이 먼저
            st, j = post("/api/find/export/save", {"scan_id": sid, "what": "deleted", "compress": "zip", "lines": n}, tok)
            assert st == 400 and j["reason"] == why, (n, st, j)
        st, j = post("/api/find/export/save", {"scan_id": sid, "fmt": "csv", "lines": 0}, tok)          # 0 은 나누지 않음
        assert st == 200 and j["save"]["lines"] == 0 and j["save"]["pack"] is None, j
        assert wait_save(sid)["state"] == "done"
        n_saved += 1
        assert len(files(exp)) == n_saved

        # ---- 감사 기록: 시작에 '줄마다 나눔', 끝에 나눈 파일 수
        ev = [e for e in AU.tail(data, 2000) if str(e.get("action", "")).startswith("find_export_save")]
        assert any(e["action"] == "find_export_save" and "100줄마다 나눔" in (e.get("detail") or "") for e in ev), ev[:3]
        assert any(e["action"] == "find_export_save_done" and "100줄마다 나눠 파일 4개" in (e.get("detail") or "") for e in ev)
        assert any(e["action"] == "find_export_save_error" and "3개를 넘습니다" in (e.get("detail") or "") for e in ev)

        # ---- 리뷰 반영: 대부분 지운 목록의 남은 줄 내보내기 — 빼기 전의 수로는 상한을 넘어도, 끝난 줄을 빼면 되는 요청은 받는다
        units = [e for e in FF.read_manifest(fdir) if e.get("f")]
        assert sum(sum(e["n"]) for e in units) == total and len(units) >= 2, [(e["p"], e["n"]) for e in units]
        keep, variety = 140, [FD.DELETED, FD.GONE, FD.CHANGED, FD.UNSAFE]
        sizes = [sum(e["n"]) for e in units]
        ks = [n // 3 for n in sizes]                                 # 단위마다 남길 줄 수 — 합이 keep 이 되게 앞 단위부터 채운다
        for ui, n in enumerate(sizes):
            ks[ui] += min(n - ks[ui], keep - sum(ks))
        quota = keep - sum(ks)
        for ui, e in enumerate(units):                               # 단위마다 앞쪽 줄을 '끝남'으로 — 남길 줄은 뒤쪽에 둔다
            n, k = sizes[ui], ks[ui]
            body = bytes(variety[i % 4] for i in range(n - k))
            if ui % 3 == 0:                                          # 남은 줄을 적은 결과 파일(다시 할 줄: 안 건드림·실패·확인 못 함)
                body += bytes((FD.UNTOUCHED, FD.FAILED, FD.PENDING)[i % 3] for i in range(k))
            with open(FD.status_path(fdir, e["f"]), "wb") as fh:     # 그 밖은 결과 파일이 짧다 — 뒤쪽 줄은 아직 안 건드린 줄
                fh.write(body)
        assert quota == 0, quota

        def left_now(path, pidx):
            return sum(1 for _ in FX.iter_items(fdir, path, pidx, True, True))

        assert left_now(root, None) == keep and FX.split_count(fdir, root, None) == (total, True)
        assert FX.split_left(fdir, root, None) == keep               # 범위 전체에서는 실제 남은 수와 같다
        for path, pidx in ((root, 0), (root, 1), (root + "/a", None), (root + "/a/x", 0), (root + "/c/y", 1), (root + "/a/x/f01.log", None)):
            bound, real, most = FX.split_left(fdir, path, pidx), left_now(path, pidx), FX.split_count(fdir, path, pidx)[0]
            assert real <= bound, (path, pidx, real, bound)         # 좁힌 범위에서는 클 수 있어도 작지는 않다
            assert bound <= sum(c for _e, _w, c in FF._units_for(fdir, path, pidx)), (path, pidx, bound, most)
        FX.SPLIT_MAX_PARTS = 3                                       # (경로 형식은 줄바꿈이 든 이름을 빼므로 NUL 구분으로 센다)
        st, j = getj(q + "&fmt=paths0&compress=zip&lines=50&check=1")  # 306 > 150 이지만 남은 줄 140 ≤ 150
        assert st == 200 and j["ok"] and j["left"] is True and j["exact"] is False and j["most"] == keep and j["parts"] == 3, j
        zf = _zip(get(q + "&fmt=paths0&compress=zip&lines=50")[2])
        assert [zf.read(n).count(b"\0") for n in zf.namelist()] == [50, 50, 40], zf.namelist()
        st, j = getj(q + "&fmt=paths0&compress=zip&lines=46&check=1")  # 남은 줄로도 넘으면 그 수로 사유를 적는다
        assert st == 400 and "끝난 줄을 빼고도" in j["reason"] and "140개" in j["reason"] and "47 이상" in j["reason"], j
        zf = _zip(get(q + "&fmt=paths0&compress=zip&lines=47")[2])    # 알려 준 줄 수로는 된다
        assert [zf.read(n).count(b"\0") for n in zf.namelist()] == [47, 47, 46]
        st, j = getj(q + "&fmt=csv&compress=zip&lines=50&check=1")    # 표는 끝난 줄도 담는다(todo 꺼짐) — 빼지 않은 수로 거절
        assert st == 400 and "306개" in j["reason"] and "끝난 줄을 빼고도" not in j["reason"] and "많으면" not in j["reason"], j
        st, j = getj(q + "&fmt=csv&todo=1&compress=zip&lines=50&check=1")
        assert st == 200 and j["left"] is True and j["most"] == keep, j
        zf = _zip(get(q + "&fmt=csv&todo=1&compress=zip&lines=50")[2])
        assert [zf.read(n).count(b"\r\n") - 1 for n in zf.namelist()] == [50, 50, 40]
        st, j = getj(q + "&fmt=paths0&todo=0&compress=zip&lines=50&check=1")   # 끝난 줄을 빼지 않겠다면 빼지 않은 수
        assert st == 400 and "306개" in j["reason"] and "끝난 줄을 빼고도" not in j["reason"], j
        st, j = getj(q + "&fmt=paths0&compress=zip&lines=102&check=1")  # 빼기 전의 수로 되는 요청은 결과 파일을 읽지 않는다
        assert st == 200 and j["left"] is False and j["exact"] is True and j["most"] == total and j["parts"] == 3, j
        left0 = FX.split_left
        try:
            def boom(*a, **k):
                raise AssertionError("빼기 전의 수로 되는 요청에서 결과 파일을 읽음")
            FX.split_left = boom
            assert getj(q + "&fmt=paths0&compress=zip&lines=102&check=1")[0] == 200
            assert getj(q + "&fmt=csv&compress=zip&lines=50&check=1")[0] == 400          # todo 가 꺼진 요청도 읽지 않는다
        finally:
            FX.split_left = left0
        st, j = post("/api/find/export/save", {"scan_id": sid, "fmt": "paths0", "compress": "zip", "lines": 50}, tok)
        assert st == 200 and j["ok"], (st, j)
        v = wait_save(sid)
        assert v["state"] == "done" and v["parts"] == 3 and v["lines"] == 50, v
        n_saved += 1
        with open(os.path.join(exp, v["file"]), "rb") as fh:
            zf = _zip(fh.read())
        assert [zf.read(n).count(b"\0") for n in zf.namelist()] == [50, 50, 40] and len(files(exp)) == n_saved
        for e in units:                                              # 되돌린다 — 아래 실행 확인은 목록 전체로 한다
            os.remove(FD.status_path(fdir, e["f"]))
        FX.SPLIT_MAX_PARTS = cap0
        assert left_now(root, None) == total

        # ---- 실제 실행: 묶음을 풀어 이름 순서대로 돌리면 목록 전체가 지워진다(다른 곳에 옮긴 사본에서 — 원본은 그대로)
        copy = d + "/copy tree"
        shutil.copytree(root, copy)
        assert len(_found(copy)) == total
        b = get(q + "&fmt=sh&compress=zip&lines=70&prefix=%s" % urllib.request.quote(copy))[2]
        zpath, outdir = d + "/rm.zip", d + "/unzipped"
        with open(zpath, "wb") as fh:
            fh.write(b)
        r = subprocess.run([sys.executable, "-m", "zipfile", "-e", zpath, outdir], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        assert r.returncode == 0, r.stderr                           # unzip 이 없는 서버에서도 파이썬으로 풀 수 있다
        scripts = sorted(os.listdir(outdir))
        assert scripts == [FX.split_name("found_scan%d_rm.sh" % sid, k) for k in range(1, 6)], scripts
        left = [total]
        for s in scripts:                                            # 이름 순서 = 번호 순서
            r = subprocess.run(["sh", os.path.join(outdir, s)], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            assert r.returncode == 0 and r.stderr == b"", (s, r.stderr)
            left.append(len(_found(copy)))
        assert left == [total, total - 70, total - 140, total - 210, total - 280, 0], left
        assert len(_found(root)) == total                            # 원본은 손대지 않았다
        tool = ""
        if shutil.which("unzip"):                                    # 흔한 도구로도 열린다
            r = subprocess.run(["unzip", "-t", zpath], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            assert r.returncode == 0 and b"No errors detected" in r.stdout, r.stdout[-300:]
            tool = " · unzip -t 통과"
        print("B 서버: 네 형식 × 옵션 × 줄 수 %d가지에서 이으면 그대로 · check 의 수가 실제와 같음 · 거절 사유 · 파일 수 상한 · "
              "저장한 묶음 = 내려받은 묶음 · 값의 꼴 · 감사 기록 · 풀어서 번호 순서대로 실행하면 전부 지워짐%s OK (저장 %d번)" % (
                  n_checked, tool, n_saved + 1))
    finally:
        FX.SPLIT_MAX_PARTS, FX.split_count = cap0, count0
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()
        shutil.rmtree(d, ignore_errors=True)


# ---------------------------------------------------------------- C
def check_c_ui_docs() -> None:
    html = _read("dashboard.html")
    for s in ('data-fexpk="lines"', 'id="foundExpLines"', 'id="foundExpSplitMsg"', 'id="foundExpPack"', 'id="foundExpPackHint"',
              "function _foundExpLines(", "function _foundExpPack(", "function _foundExpCheck(", "function _foundExpSplitErr(",
              "function _foundExpWait(", '"&lines=" + n', 'href + "&check=1"', "body.lines = _foundExpLines()",
              "pack = _foundExpPack()", "_fd.sum.split.max_lines", "v.lines ?", "v.parts ?",
              'k === "prefix" || k === "lines"', "_foundExpErr() || _foundExpWait()",
              # 리뷰 반영: 답이 없는 확인 요청의 시간 제한 · 다시 그려도 치던 칸의 커서 유지 · 끝난 줄을 뺀 수라는 표시
              "ac.abort()", "{signal: ac.signal}", "n.setSelectionRange(keep.a, keep.b)", 'c.left ? "끝난 줄을 뺀 항목 수"'):
        assert s in html, s
    for i in ("foundExpLines", "foundExpSplitMsg", "foundExpPack", "foundExpPackHint"):
        assert len(re.findall(r'id="%s"' % i, html)) == 1, i
    en = _read("i18n_en.js")
    for s in ("나눠 담기", "나누지 않음", "줄마다", "나눌 줄 수는 1 이상의 정수여야 합니다.", "나눌 수 있는지 확인하는 중…",
              "이 범위의 항목 수", "끝난 줄을 뺀 항목 수", "나눌 파일 수", "전부를 ZIP 하나에 담습니다.", "파일마다 줄 수", "나눈 파일 수",
              "줄 수로 나누면 ZIP 으로 묶습니다 — 나눈 파일 여럿을 하나에 담는 형식입니다."):
        assert ('"%s":' % s) in en and s in html, s
    src = _read("server.py")
    # 내려받기와 서버에 저장이 준비도 포장도 한 곳을 쓴다 — 서버에 따로 둔 인자 검사·포장이 없다
    assert src.count("findexpmod.plan(") == 2 and src.count("findexpmod.pack_plan(") == 1 and "findexpmod.pack(" not in src
    assert "fx.pack_plan(" in _read("findsave.py") and "fx.pack(" not in _read("findsave.py")
    assert '_arg("check")' in src and 'base["split"]' in src and '"lines 는 정수여야 합니다."' in src
    assert 'left=bool(plan.get("left"))' in src
    fx = _read("findexport.py")
    for s in ("def split_arg(", "def split_count(", "def split_why(", "def split_name(", "def pack_plan(", "class TooManyParts(",
              "SPLIT_MAX_PARTS = 9999", "SPLIT_ZIP_WHY", "SPLIT_DELETED_WHY", "NEXT = _Next()", "def split_left(",
              "if todo and most > every * SPLIT_MAX_PARTS:"):
        assert s in fx, s
    assert "check_split" in _read(os.path.join("..", "tools", "py36_smoke.py")), "3.6 확인"
    # 버전 — 2.10.0 은 2.9.0 보다 새 버전으로 읽혀야 한다(글자로 견주면 "2.10" < "2.9" — 자동 업그레이드가 수로 견준다)
    v = tuple(int(x) for x in __version__.split(".")[:2])
    assert v >= (2, 10) and SCHEMA_VERSION == 17, (__version__, SCHEMA_VERSION)                  # 스키마는 그대로
    assert UP.parse_version("2.10.0") > UP.parse_version("2.9.0") and "2.10.0" < "2.9.0"
    with open(os.path.join(REPO, "download", "versions.json"), encoding="utf-8") as f:
        vj = json.load(f)
    assert UP.parse_version(vj["latest"]) >= (2, 10, 0), vj["latest"]
    ch = _read("CHANGELOG.md", REPO)
    assert "## [2.10.0]" in ch and "lines=" in ch and "_0001" in ch and "check=1" in ch, "CHANGELOG"
    assert ch.index("## [2.10.0]") < ch.index("## [2.9.0]")
    ug = _read(os.path.join("docs", "USER_GUIDE.md"), REPO)
    assert "lines=" in ug and "나눠 담기" in ug and "_0001" in ug and "python3 -m zipfile -e" in ug, "USER_GUIDE"
    assert "나눠 담기" in _read("README.md", REPO), "README"
    assert "2.10.0" in _read(os.path.join("docs", "PROMPT_HISTORY.md"), REPO)
    print("C 화면·문서·버전 OK (%s)" % __version__)


def main() -> int:
    check_a_unit()
    check_b_server()
    check_c_ui_docs()
    print("\n2.10.0 회귀: 전부 통과")
    return 0


if __name__ == "__main__":
    sys.exit(main())
