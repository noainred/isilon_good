#!/usr/bin/env python3
"""2.8.0 회귀 — 찾은 목록을 압축해서 내려받기(ZIP · gzip)
(사용자 요청: "검출 결과 파일 다운로드 할때 압축해서 다운로드 하는 기능 추가").

A 압축 함수 — 풀면 원래 내용과 같다 · ZIP 은 보통 형식(ZIP64 아님) · 크면 _2, _3 … 으로 이어 담고 줄이 걸치지 않는다 ·
   내용이 없어도 열린다 · 만들면서 내보낸다 · 끝까지 가지 못하면 끝 기록을 내보내지 않는다(받은 파일은 열리지 않는다)
B 서버 — 네 형식 모두 compress=zip|gz 로 받은 것을 풀면 압축하지 않은 것과 같다 · 이름·형식 머리말 · 잘못된 값 거절 ·
   목록 없이 센 스캔·찾기 없는 스캔은 예전처럼 사유로 답한다 · 지운 기록도 같다 · 서버를 거쳐도 나눠 담기가 맞다
C 화면·문서·버전
직접 실행: python3 tests/test_regress_2_8_0.py
"""
import gc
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
from isilon_usage import findfiles as FF, findexport as FX, finddelete as FD  # noqa: E402
from isilon_usage import SCHEMA_VERSION, __version__  # noqa: E402


def _read(name, base=HERE):
    with open(os.path.join(base, name), encoding="utf-8") as f:
        return f.read()


def _lines(n, tag=b"x"):
    """줄 단위 조각들(조각의 경계 = 줄의 경계) — 조각마다 여러 줄."""
    return [b"".join(b"/mnt/nas01/p/%s/file%06d.log,123\r\n" % (tag, i * 10 + k) for k in range(10)) for i in range(n)]


# ---------------------------------------------------------------- A
def check_a_pack() -> None:
    src = _lines(300)
    raw = b"".join(src)
    # gzip — 한 줄기, 풀면 그대로, 머리말에 원래 이름
    g = b"".join(FX.pack_gzip(iter(src), "found_scan7.csv"))
    assert gzip.decompress(g) == raw and len(g) < len(raw) // 5, (len(g), len(raw))
    assert g[:2] == b"\x1f\x8b" and g[3] & 0x08 and g[10:10 + len(b"found_scan7.csv") + 1] == b"found_scan7.csv\0", g[:30]
    # ZIP — 파일 하나, 보통 형식(ZIP64 를 쓰지 않는다 — 오래된 프로그램도 연다)
    z = b"".join(FX.pack_zip(iter(src), "found_scan7.csv"))
    with zipfile.ZipFile(io.BytesIO(z)) as zf:
        assert zf.namelist() == ["found_scan7.csv"] and zf.testzip() is None
        i = zf.infolist()[0]
        assert zf.read(i) == raw and i.file_size == len(raw) and i.compress_type == zipfile.ZIP_DEFLATED
        assert i.extract_version == 20 and i.flag_bits & 0x08 and i.date_time[0] >= 2026, (i.extract_version, i.flag_bits, i.date_time)
        assert (i.external_attr >> 16) & 0o777 == 0o644
    assert b"\x01\x00\x10\x00" not in z[:120]                       # 첫 머리말에 ZIP64 덧붙임 없음
    assert len(z) < len(raw) // 5
    # 크면 이어 담는다 — 조각 사이에서만 나눈다(줄이 두 파일에 걸치지 않는다), 이어 담는 파일은 첫머리로 시작한다
    head = b"HEAD,LINE\r\n"
    z = b"".join(FX.pack_zip(iter(src), "found_scan7.csv", head=head, part_bytes=20000))
    with zipfile.ZipFile(io.BytesIO(z)) as zf:
        names = zf.namelist()
        assert len(names) > 3 and names[:3] == ["found_scan7.csv", "found_scan7_2.csv", "found_scan7_3.csv"], names
        assert zf.testzip() is None
        parts = [zf.read(n) for n in names]
        assert not parts[0].startswith(head) and all(p.startswith(head) for p in parts[1:])
        assert all(p.endswith(b"\r\n") for p in parts) and all(len(p) <= 20000 for p in parts), [len(p) for p in parts]
        assert parts[0] + b"".join(p[len(head):] for p in parts[1:]) == raw
        chunks = set(src)                                           # 파일마다 온전한 조각들만 들어 있다
        for k, p in enumerate(parts):
            body = p if k == 0 else p[len(head):]
            assert len(body) % len(src[0]) == 0 and all(body[o:o + len(src[0])] in chunks
                                                         for o in range(0, len(body), len(src[0]))), k
    z = b"".join(FX.pack_zip(iter(src), "found_scan7_paths0.txt", part_bytes=50000))     # 첫머리 없이(경로 목록)
    with zipfile.ZipFile(io.BytesIO(z)) as zf:
        assert zf.namelist()[1] == "found_scan7_paths0_2.txt" and b"".join(zf.read(n) for n in zf.namelist()) == raw
    # 한 조각이 한도보다 커도 그 조각은 통째로 한 파일에(나누지 않는다)
    big = [b"a" * 5000 + b"\n", b"b" * 5000 + b"\n", b"c\n"]
    with zipfile.ZipFile(io.BytesIO(b"".join(FX.pack_zip(iter(big), "x.txt", part_bytes=100)))) as zf:
        assert [zf.read(n) for n in zf.namelist()] == big and zf.namelist() == ["x.txt", "x_2.txt", "x_3.txt"]
    # 내용이 없어도 열린다(빈 파일 하나) · 빈 조각은 건너뛴다
    with zipfile.ZipFile(io.BytesIO(b"".join(FX.pack_zip(iter([b"", b""]), "e.csv")))) as zf:
        assert zf.namelist() == ["e.csv"] and zf.read("e.csv") == b"" and zf.testzip() is None
    assert gzip.decompress(b"".join(FX.pack_gzip(iter([]), "e.csv"))) == b""
    # 시계가 맞지 않는 서버(1970년 · 2107년 뒤) — ZIP 은 1980~2107년만 적을 수 있다. 끊기지 않고 그 안의 날짜로 적는다
    real = FX.time
    for when, want in (((1970, 1, 1, 9, 0, 0, 3, 1, 0), (1980, 1, 1, 0, 0, 0)),
                       ((2110, 5, 5, 5, 5, 5, 0, 125, 0), (2107, 12, 31, 23, 59, 58))):
        class _Clock:
            def __getattr__(self, k):
                return getattr(real, k)

            def localtime(self, *a, _w=when):
                return real.struct_time(_w)
        FX.time = _Clock()
        try:
            z = b"".join(FX.pack_zip(iter(src[:3]), "f.csv"))
        finally:
            FX.time = real
        with zipfile.ZipFile(io.BytesIO(z)) as zf:
            assert zf.testzip() is None and zf.infolist()[0].date_time == want and zf.read("f.csv") == b"".join(src[:3])
    # 이름
    assert FX.part_name("a.csv", 1) == "a.csv" and FX.part_name("a_rm.sh", 3) == "a_rm_3.sh" and FX.part_name("noext", 2) == "noext_2"
    # 고르기 — 이름·형식
    n, ct, it = FX.pack(iter(src), "f.csv", "zip")
    assert (n, ct) == ("f.csv.zip", "application/zip") and zipfile.ZipFile(io.BytesIO(b"".join(it))).read("f.csv") == raw
    n, ct, it = FX.pack(iter(src), "f.csv", "gz")
    assert (n, ct) == ("f.csv.gz", "application/gzip") and gzip.decompress(b"".join(it)) == raw
    n, ct, it = FX.pack(iter(src), "f.csv", None)
    assert (n, ct) == ("f.csv", None) and b"".join(it) == raw
    # 만들면서 내보낸다(다 만든 뒤 한꺼번에가 아니다) — 압축이 잘 안 되는 내용으로 본다
    rnd = [os.urandom(65536) for _ in range(40)]
    for fn in (lambda c: FX.pack_zip(c, "r.bin"), lambda c: FX.pack_gzip(c, "r.bin")):
        seen = [0]

        def feed():
            for b in rnd:
                seen[0] += 1
                yield b
        it = fn(feed())
        next(it)
        assert seen[0] < 10, seen[0]
        it.close()
    # 끝까지 가지 못하면(조각을 만들다 오류) 끝 기록을 내보내지 않는다 — 받은 것은 열리지 않는다
    def broken():
        for b in rnd[:6]:
            yield b
        raise RuntimeError("목록을 읽다 실패")
    for fn, opener in ((lambda c: FX.pack_zip(c, "r.bin"), lambda b: zipfile.ZipFile(io.BytesIO(b)).testzip()),
                       (lambda c: FX.pack_gzip(c, "r.bin"), gzip.decompress)):
        got = []
        try:
            for b in fn(broken()):
                got.append(b)
            raise AssertionError("오류가 밖으로 나오지 않음")
        except RuntimeError:
            pass
        assert got, "끊기기 전까지의 조각은 나갔어야 한다"
        try:
            opener(b"".join(got))
            raise AssertionError("끊긴 파일이 온전한 것처럼 열림")
        except (zipfile.BadZipFile, EOFError, OSError):
            pass
    # 받는 쪽이 끊어도(중간에 그만 읽음) 정리하다 오류를 흘리지 않는다
    bad = []
    hook = getattr(sys, "unraisablehook", None)
    if hook is not None:
        sys.unraisablehook = lambda u: bad.append(u)
    try:
        for fn in (lambda c: FX.pack_zip(c, "r.bin"), lambda c: FX.pack_gzip(c, "r.bin")):
            it = fn(iter(rnd))
            next(it)
            del it
            gc.collect()
    finally:
        if hook is not None:
            sys.unraisablehook = hook
    assert not bad, [str(getattr(u, "exc_value", u)) for u in bad]
    print("A 압축 함수: 풀면 같음 · 보통 형식 ZIP · 이어 담기(줄이 걸치지 않음) · 빈 내용 · 만들면서 내보냄 · 끊기면 열리지 않음 OK")


# ---------------------------------------------------------------- B
def _tree(root):
    n = 0
    for top in ("a", "b", "c"):
        for sub in ("x", "y"):
            dd = "%s/%s/%s" % (root, top, sub)
            os.makedirs(dd)
            for k in range(50):
                with open("%s/f%02d.%s" % (dd, k, "log" if k % 5 else "dat"), "w") as fh:
                    fh.write("x" * (10 + k))
                n += 1
    for nm in ("띄어 쓴 이름.log", "it's \"quoted\".log", "한글,쉼표.log", "=수식.log", "$var `cmd`.log"):
        with open(root + "/a/x/" + nm, "w") as fh:
            fh.write("odd")
        n += 1
    return n


def check_b_server() -> None:
    d = tempfile.mkdtemp(prefix="iu280b_")
    httpd = None
    part0, chunk0 = FX.ZIP_PART_BYTES, FX.CHUNK_BYTES
    try:
        root = d + "/mnt/nas01/projects"
        _tree(root)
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
            """→ (상태, 머리말, 본문 바이트)"""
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

        def unzip1(b):
            with zipfile.ZipFile(io.BytesIO(b)) as zf:
                assert zf.testzip() is None
                return zf.namelist(), [zf.read(n) for n in zf.namelist()]

        stamp = re.compile(rb"\xeb\xa7\x8c\xeb\x93\xa0 \xeb\x95\x8c \d{4}-\d\d-\d\d \d\d:\d\d:\d\d")   # '만든 때 <시각>'

        def norm(b):
            return stamp.sub(b"T", b)

        sid = scan({"patterns": ["*.log", "*.dat"]})
        # ---- 네 형식 × (zip, gz) — 풀면 압축하지 않은 것과 같다
        sizes = {}
        for fmt in FX.FORMATS:
            for extra in ("", "&path=%s&pi=0" % urllib.request.quote(root + "/a"), "&prefix=/ifs/data/projects&todo=0&files=0"):
                q = "/api/find/export?scan=%d&fmt=%s%s" % (sid, fmt, extra)
                st, h, plain = get(q)
                assert st == 200 and plain and "attachment" in h["Content-Disposition"], (fmt, st)
                name = "found_scan%d%s" % (sid, FX.SUFFIX[fmt])
                assert ('filename="%s"' % name) in h["Content-Disposition"], h["Content-Disposition"]
                st, h, z = get(q + "&compress=zip")
                assert st == 200 and h["Content-Type"] == "application/zip" and h.get("Content-Encoding") is None, (st, dict(h))
                assert ('filename="%s.zip"' % name) in h["Content-Disposition"] and h["X-Content-Type-Options"] == "nosniff"
                names, bodies = unzip1(z)
                assert names == [name] and norm(bodies[0]) == norm(plain), (fmt, extra, names)
                st, h, g = get(q + "&compress=gz")
                assert st == 200 and h["Content-Type"] == "application/gzip" and h.get("Content-Encoding") is None, (st, dict(h))
                assert ('filename="%s.gz"' % name) in h["Content-Disposition"]
                assert norm(gzip.decompress(g)) == norm(plain), (fmt, extra)
                if not extra:
                    sizes[fmt] = (len(plain), len(z), len(g))
                    assert len(z) < len(plain) and len(g) < len(plain), sizes[fmt]
        csv_plain = get("/api/find/export?scan=%d&fmt=csv" % sid)[2]
        assert csv_plain.startswith(b"\xef\xbb\xbf") and "띄어 쓴 이름.log".encode() in csv_plain \
            and "=수식.log".encode() in csv_plain and '""quoted"".log'.encode() in csv_plain    # 특수한 이름도 그대로
        # 값 검사 — 대문자·빈 값은 되고, 모르는 값은 거절(파일을 내려보내지 않는다)
        st, h, z = get("/api/find/export?scan=%d&fmt=csv&compress=ZIP" % sid)
        assert st == 200 and h["Content-Type"] == "application/zip"
        st, h, b = get("/api/find/export?scan=%d&fmt=csv&compress=" % sid)
        assert st == 200 and b == csv_plain and h["Content-Type"].startswith("text/csv")
        for bad in ("rar", "7z", "zip64", "gzip", "1"):
            st, h, b = get("/api/find/export?scan=%d&fmt=csv&compress=%s" % (sid, bad))
            assert st == 400 and json.loads(b.decode())["reason"] == FX.PACK_WHY, (bad, st, b[:80])
            st, h, b = get("/api/find/delete/export?scan=%d&compress=%s" % (sid, bad))
            assert st == 400 and json.loads(b.decode())["reason"] == FX.PACK_WHY, (bad, st)
        # 다른 검사는 압축보다 먼저다 — 사유(JSON)로 답하고 압축 파일을 보내지 않는다
        st, h, b = get("/api/find/export?scan=%d&fmt=xls&compress=zip" % sid)
        assert st == 400 and b[:1] == b"{", (st, b[:40])
        sid_c = scan({"patterns": ["*.log"], "list": False})                 # 목록 없이 센 스캔
        for how in ("zip", "gz"):
            st, h, b = get("/api/find/export?scan=%d&fmt=csv&compress=%s" % (sid_c, how))
            assert st == 409 and json.loads(b.decode())["reason"] == FF.COUNT_ONLY_WHY, (st, b[:60])
        sid_n = scan(False)                                                   # 찾기를 하지 않은 스캔
        st, h, b = get("/api/find/export?scan=%d&fmt=csv&compress=zip" % sid_n)
        assert st == 404 and b[:1] == b"{", (st, b[:40])
        sid_p = scan({"period": {"basis": "m", "start": 1, "end": None}})     # 기간만 — 스캔 경로 전체의 스크립트는 막는다
        st, h, b = get("/api/find/export?scan=%d&fmt=sh&compress=zip" % sid_p)
        assert st == 403 and json.loads(b.decode())["reason"] == FF.BULK_ROOT_WHY, (st, b[:60])
        st, h, b = get("/api/find/export?scan=%d&fmt=csv&compress=zip" % sid_p)
        assert st == 200 and unzip1(b)[0] == ["found_scan%d.csv" % sid_p]
        # ---- 서버를 거친 이어 담기 — 표는 파일마다 머리줄, 스크립트는 파일마다 첫 줄. 이으면 전체와 같다
        FX.ZIP_PART_BYTES, FX.CHUNK_BYTES = 3000, 400              # 작은 값으로 — 나누는 자리는 늘 조각(줄) 사이다
        assert get("/api/find/export?scan=%d&fmt=csv" % sid)[2] == csv_plain      # 조각 크기는 내용을 바꾸지 않는다
        st, h, z = get("/api/find/export?scan=%d&fmt=csv&compress=zip" % sid)
        names, bodies = unzip1(z)
        head = FX.csv_head(FF.read_spec(getj("/api/find/summary?scan=%d" % sid)["find"]["dir"])).encode("utf-8")
        assert len(names) > 3 and names[1] == "found_scan%d_2.csv" % sid and all(b.startswith(head) for b in bodies), names[:4]
        assert head + b"".join(b[len(head):] for b in bodies) == csv_plain
        assert all(b.endswith(b"\r\n") for b in bodies)
        sh_plain = get("/api/find/export?scan=%d&fmt=sh" % sid)[2]
        st, h, z = get("/api/find/export?scan=%d&fmt=sh&compress=zip" % sid)
        names, bodies = unzip1(z)
        assert len(names) > 3 and names[1] == "found_scan%d_rm_2.sh" % sid and all(b.startswith(b"#!/bin/sh\n") for b in bodies)
        assert all("이어지는 부분".encode() in b.split(b"\n")[1] for b in bodies[1:])
        cmds = lambda b: [x for x in b.split(b"\n") if x and not x.startswith(b"#")]  # noqa: E731
        assert sum((cmds(b) for b in bodies), []) == cmds(sh_plain) and len(cmds(sh_plain)) >= 300
        for b in bodies:                                                      # 나눠 담은 파일도 저마다 올바른 스크립트다
            r = subprocess.run(["sh", "-n"], input=b, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            assert r.returncode == 0, r.stderr[:200]
        st, h, z = get("/api/find/export?scan=%d&fmt=paths0&compress=zip" % sid)
        names, bodies = unzip1(z)
        assert len(names) > 1 and b"".join(bodies) == get("/api/find/export?scan=%d&fmt=paths0" % sid)[2]
        st, h, g = get("/api/find/export?scan=%d&fmt=csv&compress=gz" % sid)   # gzip 은 늘 한 줄기
        assert gzip.decompress(g) == csv_plain
        FX.ZIP_PART_BYTES, FX.CHUNK_BYTES = part0, chunk0
        # ---- 지운 기록(줄별 결과) — 같은 인자로 압축
        ctl.setup_op_password("test1234")
        tok = ctl.unlock("test1234")["token"]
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
        st, h, plain = get("/api/find/delete/export?scan=%d" % sid)
        assert st == 200 and plain.count(b"\r\n") == 31 and plain.startswith(FD.RESULT_CSV_HEAD.encode("utf-8"))
        st, h, z = get("/api/find/delete/export?scan=%d&compress=zip" % sid)
        assert st == 200 and ('filename="deleted_scan%d.csv.zip"' % sid) in h["Content-Disposition"]
        assert unzip1(z) == (["deleted_scan%d.csv" % sid], [plain])
        st, h, g = get("/api/find/delete/export?scan=%d&compress=gz" % sid)
        assert st == 200 and ('filename="deleted_scan%d.csv.gz"' % sid) in h["Content-Disposition"] and gzip.decompress(g) == plain
        # 목록 내려받기의 '지우기 결과' 칸과 '이미 끝난 줄 빼기'도 압축과 상관없이 같다
        for extra in ("&fmt=csv", "&fmt=sh&todo=1", "&fmt=paths&todo=1"):
            q = "/api/find/export?scan=%d%s" % (sid, extra)
            assert norm(unzip1(get(q + "&compress=zip")[2])[1][0]) == norm(get(q)[2]), extra
        # ---- 이 장비의 압축 도구로도 열린다(있을 때만 — 없으면 건너뛴다)
        tools = []
        zp, gp = d + "/t.zip", d + "/t.csv.gz"
        with open(zp, "wb") as fh:
            fh.write(get("/api/find/export?scan=%d&fmt=csv&compress=zip" % sid)[2])
        with open(gp, "wb") as fh:
            fh.write(get("/api/find/export?scan=%d&fmt=csv&compress=gz" % sid)[2])
        if shutil.which("unzip"):
            r = subprocess.run(["unzip", "-t", zp], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            assert r.returncode == 0, r.stdout[-300:]
            r = subprocess.run(["unzip", "-p", zp], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            assert r.returncode == 0 and r.stdout == get("/api/find/export?scan=%d&fmt=csv" % sid)[2]
            tools.append("unzip")
        if shutil.which("gzip"):
            r = subprocess.run(["gzip", "-t", gp], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            assert r.returncode == 0, r.stderr[-300:]
            r = subprocess.run(["gzip", "-dc", gp], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            assert r.returncode == 0 and r.stdout == get("/api/find/export?scan=%d&fmt=csv" % sid)[2]
            tools.append("gzip")
    finally:
        FX.ZIP_PART_BYTES, FX.CHUNK_BYTES = part0, chunk0
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()
        shutil.rmtree(d, ignore_errors=True)
    print("B 서버: 네 형식 × zip·gz 를 풀면 그대로 · 이름·형식 · 잘못된 값 거절 · 사유가 먼저 · 이어 담기 · 지운 기록 OK"
          " (csv %d → zip %d · gz %d바이트, 도구: %s)" % (sizes["csv"] + (", ".join(tools) or "없음",)))


# ---------------------------------------------------------------- C
def check_c_ui_docs() -> None:
    html = _read("dashboard.html")
    for s in ('data-fexpk="pack"', '"&compress=" + pk', "iu_foundPack", "_foundPackSaved()", "압축해서 내려받기",
              'value="zip"', 'value="gz"', "&compress=zip", "_foundPackOk(x.pack)", "hasOwnProperty.call(_FOUND_PACKS"):
        assert s in html, s
    en = _read("i18n_en.js")
    for s in ("압축", "압축 안 함", "압축해서 내려받기", "압축(ZIP)"):
        assert '"%s"' % s in en, s
    src = _read("server.py")
    # compress 인자의 검사는 2.9.0 에서 준비 함수(findexport.pack_arg — 내려받기와 서버에 저장이 같이 쓴다)로 옮겼다
    assert "def pack_arg(" in _read("findexport.py") and "findexpmod.pack_plan(" in src and "Content-Encoding" in src
    v = tuple(int(x) for x in __version__.split(".")[:2])
    assert v >= (2, 8) and SCHEMA_VERSION == 17, (__version__, SCHEMA_VERSION)                   # 스키마는 그대로
    ch = _read("CHANGELOG.md", REPO)
    assert "## [2.8.0]" in ch and "compress" in ch and "ZIP" in ch and "gzip" in ch, "CHANGELOG"
    ug = _read(os.path.join("docs", "USER_GUIDE.md"), REPO)
    assert "compress=" in ug and "압축해서 내려받기" in ug, "USER_GUIDE"
    assert "압축해서 내려받기" in _read("README.md", REPO), "README"
    assert "2.8.0" in _read(os.path.join("docs", "PROMPT_HISTORY.md"), REPO)
    smoke = _read(os.path.join("tools", "py36_smoke.py"), REPO)
    assert "pack_zip" in smoke and "pack_gzip" in smoke
    assert "tools/py36_smoke.py" in _read(os.path.join(".github", "workflows", "ci.yml"), REPO)
    print("C 화면·문서·버전 OK (%s)" % __version__)


def main() -> int:
    check_a_pack()
    check_b_server()
    check_c_ui_docs()
    print("\n2.8.0 회귀: 전부 통과")
    return 0


if __name__ == "__main__":
    sys.exit(main())
