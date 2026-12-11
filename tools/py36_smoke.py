#!/usr/bin/env python3
"""지원 하한(Python 3.6)에서 실제로 돌려 보는 작은 확인 — CI 의 py36 작업이 실행한다.

테스트 파일(tests/)은 3.7+ 문법을 써서 3.6 에서 못 돈다. 그래서 '파이썬 판마다 동작이 다를 수 있는' 것만
여기서 3.6 문법으로 직접 돌린다. 압축해서 내려받기(2.8.0)의 포장 함수 — 표준 zipfile/gzip 이
되감을 수 없는 흐름에 쓰는 방식이 판마다 조금씩 다르다(3.6 은 끝 기록에 서명을 붙이지 않는다). 그리고 서버에 저장(2.9.0)
— 임시 이름으로 쓰고 제 이름으로 내놓는 길(새 파일로만 만들기 · 하드 링크 · 그만두기)을 실제 디스크에 써서 본다.
줄 수로 나눠 담기(2.10.0) — 경계 표시(빈 바이트의 하위 클래스)와 번호 붙인 이름으로 ZIP 하나에 담는 길도 여기서 돌린다.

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

    # 받은 ZIP 을 파일로 남긴다(인자로 경로를 주면) — 밖의 압축 도구로 열어 보는 데 쓴다
    if len(sys.argv) > 1:
        with open(sys.argv[1], "wb") as fh:
            fh.write(b"".join(fx.pack_zip(iter(src), "found_scan1.csv", head=head, part_bytes=30000)))
    print("py36 smoke OK — Python %s · zip %d → %d바이트 · gzip %d바이트 · 서버에 저장 · 줄 수로 나눠 담기 확인" % (
        sys.version.split()[0], len(raw), len(z), len(g)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
