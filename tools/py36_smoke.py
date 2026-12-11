#!/usr/bin/env python3
"""지원 하한(Python 3.6)에서 실제로 돌려 보는 작은 확인 — CI 의 py36 작업이 실행한다.

테스트 파일(tests/)은 3.7+ 문법을 써서 3.6 에서 못 돈다. 그래서 '파이썬 판마다 동작이 다를 수 있는' 것만
여기서 3.6 문법으로 직접 돌린다. 지금은 압축해서 내려받기(2.8.0)의 포장 함수 — 표준 zipfile/gzip 이
되감을 수 없는 흐름에 쓰는 방식이 판마다 조금씩 다르다(3.6 은 끝 기록에 서명을 붙이지 않는다).

직접 실행: python3 tools/py36_smoke.py
"""
import gzip
import io
import os
import sys
import zipfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from isilon_usage import findexport as fx  # noqa: E402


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

    # 받은 ZIP 을 파일로 남긴다(인자로 경로를 주면) — 밖의 압축 도구로 열어 보는 데 쓴다
    if len(sys.argv) > 1:
        with open(sys.argv[1], "wb") as fh:
            fh.write(b"".join(fx.pack_zip(iter(src), "found_scan1.csv", head=head, part_bytes=30000)))
    print("py36 smoke OK — Python %s · zip %d → %d바이트 · gzip %d바이트" % (
        sys.version.split()[0], len(raw), len(z), len(g)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
