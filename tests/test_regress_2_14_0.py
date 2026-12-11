#!/usr/bin/env python3
"""2.14.0 회귀 — 내용 점검(확장자가 말하는 형식과 실제 내용이 같은가).

  A  규칙표: 형식·확장자 표의 일관성 · 종류 · 근거 표시
  B  글 판정: 인코딩(UTF-8·완성형·UTF-16/32, BOM 있음/없음)·가운데 표본의 잘린 글자 · 글이 아닌 것(암호문·이진·빈 바이트)
  C  파일 하나의 판정: 압축(gz·bz2·xz·zip·tar·7z)의 온전함·잘림·암호 · 문서·이미지 · 불일치·암호화 의심 · 규칙 없는 확장자
  D  깊이와 상한: 빠르게는 앞만 읽는다 · 크기 상한 · 바깥 검사 명령(있을 때만, 가짜 명령으로)
  E  폴더 훑기: 링크를 따라가지 않음 · 제외 규칙 · 일반 파일만
  F  작업: 확장자별 수가 직접 센 값과 같음 · 표본 · 멈춤/이어 하기/그만두기 · 기록·지난번과의 차이 · 목록·내려받기
  G  서버: 로그인 · 시작 검사 · 읽기 API · 자동 업그레이드 보류 · 포탈로 가는 값
  H  명령(check) · 화면 · 문서
  I  독립 리뷰에서 나온 것: 깨진 파일 하나가 묶음의 수를 잃게 하지 않음 · tar 의 음수 크기 · 기록 쓰기 · 나눠 담은 조각 …
"""
import base64
import bz2
import gzip
import io
import json
import lzma
import os
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.request
import zipfile
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, REPO)

from isilon_usage import __version__  # noqa: E402
from isilon_usage import contentcheck as CC  # noqa: E402
from isilon_usage import findext as FE  # noqa: E402
from isilon_usage import findfiles as FF  # noqa: E402
from isilon_usage import portal as PT  # noqa: E402
from isilon_usage import server as SV  # noqa: E402

# 7-Zip 16.02 · zstd 1.5.5 · lz4 1.9.4 로 만든 아주 작은 실물(base64) — 도구가 없는 곳에서도 같은 바이트로 확인한다.
# plain: 파일 여섯 개(목차가 눌려 있다) · pw: 같은 것에 암호 · pwh: 목차까지 암호 · store: 누르지 않은 파일 하나(목차가 그대로)
_FX64 = {
    "plain.7z": ("N3q8ryccAAQGGp0LvQAAAAAAAAAiAAAAAAAAAB9Fo77gAJsAIl0ANBlJ24VcYlwg03muiNXEKa0Siqy2uIFF7J28PcNwbMkbAAAA"
                "AIEzB64P0KYGvJ8/R0EED3ENEdFKeIICZvg+TAMiSl60YRLYKF35BLnTzs6d6QTbNEUnkkRv++eJAiCByAnlt5hk71SlV77ILDpb"
                "I9pnxsM8kfOokdFMG942qLLEOQbUUCyNOzKeDcN8Y2p4llEiuZO04ebLSi91pSJHIIRn1g/nDsMfKxiDgP6Px4YmwgQAAAAXBioB"
                "CYCTAAcLAQABIwMBAQVdABAAAAyBbgoBkOJTEgAA"),
    "pw.7z": ("N3q8ryccAAQYGD9j4QAAAAAAAAAiAAAAAAAAAMNIM3QvDy1SGXgLuiBRtMW11Ug6AOVSvWhitr0eUzV8uiLTCgfrYseQ2r5yt0hO"
             "nTPL39wAAIEzB64P0QDUPKCKabDjxAD69FhUvfE7zcMY+TAor5fy1cjrUhk2EOEFYjMfSqcqDhYzSVc8y5SisQ7FgSRaPS8xB7Fb"
             "vZ+skgEs0jz5e2fdjhImmuT75IuXIDjGL3rvRu8JDq7sEt2kKvkhx2tJxFWVHo8xqqi6Vh330PQYX7WXjrHLunyzGttw9YGrNT5o"
             "rETcWs2axHdAjwbu3NPJijEHp9EnBtcNMfrUriAAAAAXBjABCYCxAAcLAQABIwMBAQVdABAAAAyBjgoBeCkmMAAA"),
    "pwh.7z": ("N3q8ryccAAQeGIul8AAAAAAAAAA+AAAAAAAAACNyxeBNv4FuQ71evQ7mit4XF6uomnCoTV1Cxl+MQlAMjrXwvAZY8LPyCyGyJmSJ"
              "o8koKIfTaKfQwZ6U9/UvNPzwkjlJlOzn/jC1DKXe0MftUHP5ZdZN6SkomtpqtHlIdmSD3jo2mWYEVHQCNoU4ogC3VWukEjj+UOXb"
              "uS9OvPKvWrzbOOMm1HyctKjMHFdghpQzh/wnC87A0ldqBYo0HGMp9RniSDGAzGPL9VCIf7Ll2C/+7/z8CF+qBRMwIwojryTdAp8j"
              "keRkALFMP3S+NLBTu2IVchUFoXwa0eA0Al+zRsRGTuUEmzEuDO9rFhgTha+f3oQXBjABCYDAAAcLAQACJAbxBwESUw+VqNGynY8t"
              "kJW4g/sBBn51IwMBAQVdABAAAAEADICxgY4KAfMGpP8AAA=="),
    "store.7z": ("N3q8ryccAASImD/MGgAAAAAAAABaAAAAAAAAAGkyN/JoZWxsbyAxIGhlbGxvIGhlbGxvIGhlbGxvCgEEBgABCRoABwsBAAEBAAwa"
                "AAgKAWmT/4gAAAUBESUAZgBpAGwAZQBfAG4AdQBtAGIAZQByAF8AMQAuAHQAeAB0AAAAFAoBAGYzpB9kid0BFQYBACCApIEAAA=="),
    "a.zst": ("KLUv/SQajQAASGhlbGxvIDEgCgIAKQZsKFzRxCXF"),
    "a.lz4": ("BCJNGGRApxQAAACCaGVsbG8gMSAIAAMGAFBlbGxvCgAAAADy/OGW"),
}
FX = dict((k, base64.b64decode(v)) for k, v in _FX64.items())

KO = "가나다라마바사 한글 글월입니다. 설계 도면 검토 결과를 적습니다.\n"
BODY = "".join("line %05d value=%d name=item-%d\n" % (i, i * 7, i % 13) for i in range(4000)).encode()
RND = os.urandom(200000)


def J(name, data, depth=CC.DEEP, cap=CC.DEFAULT_CAP, tools=None, unknown=True, reads=None):
    """바이트를 파일인 것처럼 판정한다 → (판정, 까닭, 끝까지 못 봤는가). reads: 읽은 (자리, 길이)를 여기에 적는다."""
    def read(off, n):
        if reads is not None:
            reads.append((off, n))
        return data[off:off + n]
    return CC.judge(read, len(data), FF.ext_of(name), name, depth, cap, fobj=lambda: io.BytesIO(data), path=None,
                    tools=tools or {}, unknown=unknown)


def V(name, data, depth=CC.DEEP, **kw):
    return J(name, data, depth, **kw)[0]


def _zip(entries, method=zipfile.ZIP_DEFLATED) -> bytes:
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w", method) as z:
        for nm, dat in entries:
            z.writestr(nm, dat)
    return b.getvalue()


def _tar(entries, fmt=tarfile.USTAR_FORMAT, mode="w") -> bytes:
    b = io.BytesIO()
    with tarfile.open(fileobj=b, mode=mode, format=fmt) as t:
        for nm, dat in entries:
            ti = tarfile.TarInfo(nm)
            ti.size = len(dat)
            t.addfile(ti, io.BytesIO(dat))
    return b.getvalue()


def _png() -> bytes:
    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"\0\0\0\0")) + chunk(b"IEND", b""))


def _pdf(encrypt=False, eof=True) -> bytes:
    return (b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\n" + b"% filler\n" * 600 + b"xref\n0 2\ntrailer\n<< /Root 1 0 R"
            + (b" /Encrypt 5 0 R" if encrypt else b"") + b" >>\nstartxref\n9\n" + (b"%%EOF\n" if eof else b""))


def _ole(names) -> bytes:
    """옛 오피스 꼴(OLE)의 머리와 첫 목차 구역 — 안의 항목 이름만 채운다."""
    head = bytearray(512)
    head[:8] = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
    head[24:30] = struct.pack("<HHH", 0x3E, 3, 0xFFFE)
    head[30:32] = struct.pack("<H", 9)                  # 구역 크기 512
    head[48:52] = struct.pack("<I", 0)                  # 목차의 첫 구역
    d = bytearray(512 * 2)
    for i, nm in enumerate(names):
        raw = nm.encode("utf-16-le")
        d[i * 128:i * 128 + len(raw)] = raw
    return bytes(head) + bytes(d)


def _lock_zip() -> bytes:
    """항목에 ‘암호 걸림’ 표시가 선 zip(머리와 목차의 표시 비트)."""
    z = bytearray(_zip([("a.txt", b"secret" * 10)], zipfile.ZIP_STORED))
    z[6] |= 1
    cd = z.find(b"PK\x01\x02")
    z[cd + 8] |= 1
    return bytes(z)


# ───────────────────────────── A ─────────────────────────────

def check_a_rules() -> None:
    names = set(n for n, _, _, _ in CC._FORMATS)
    assert len(names) == len(CC._FORMATS), "형식 이름이 겹친다"
    for ext, rule in CC.RULES.items():
        assert ext == ext.lower() and rule and len(set(rule)) == len(rule), (ext, rule)
        assert FF.ext_of("x." + ext) == ext, ext                      # 스캔이 쓰는 확장자 이름과 같은 꼴
        for f in rule:
            assert f == "text" or f in names, (ext, f)
    assert CC.REAL <= (names | {"text"}), CC.REAL - names
    assert not (CC.NOJUDGE & set(CC.RULES)), CC.NOJUDGE & set(CC.RULES)
    for must in ("txt", "json", "csv", "log", "gz", "bz2", "xz", "zip", "tar", "7z", "pdf", "docx", "xlsx", "hwp", "png",
                 "jpg", "dwg"):
        assert must in CC.RULES, must
    assert CC.RULES["txt"] == ("text",) and CC.RULES["gz"] == ("gzip",) and CC.RULES["docx"] == ("zip",)
    # 여러 뜻으로 쓰이는 확장자는 넣지 않는다(틀린 손상 판정을 내느니 판단하지 않는다)
    for amb in ("dat", "bin", "db", "ts", "key", "o", "sys", "trc", "tmp", "bak"):
        assert amb not in CC.RULES, amb
    kinds = CC.kinds_with_rules()
    assert [k for k, _, _ in kinds] == [k for k in FE.KIND_ORDER if k in set(x[0] for x in kinds)]
    assert sum(n for _, _, n in kinds) == len(CC.RULES)
    tb = CC.rules_table()
    assert sum(len(r["exts"]) for r in tb) == len(CC.RULES) and tb[0]["fmt"] == "text" and tb[0]["real"] is True
    assert any(r["fmt"] == "rar" and r["real"] is False for r in tb)
    assert set(CC.SUSPECT) == {"enc", "mis", "dmg"} and len(CC.COLS) == CC.NCOL == 11
    print("A 규칙표: 형식 %d · 확장자 %d · 종류 %d · 여러 뜻의 확장자는 뺌 · 근거 표시" % (len(names), len(CC.RULES), len(kinds)))


# ───────────────────────────── B ─────────────────────────────

def check_b_text() -> None:
    tk = lambda b, **kw: CC.text_kind(b, **kw)[0]   # noqa: E731
    texts = {
        "utf-8": (KO * 200).encode("utf-8"), "utf-8 bom": b"\xef\xbb\xbf" + (KO * 200).encode("utf-8"),
        "cp949": (KO * 200).encode("cp949"), "utf-16le bom": b"\xff\xfe" + (KO * 200).encode("utf-16-le"),
        "utf-16be bom": b"\xfe\xff" + (KO * 200).encode("utf-16-be"),
        "utf-16le 영문(BOM 없음)": ("plain ascii text without bom\r\n" * 300).encode("utf-16-le"),
        "utf-16le 한글(BOM 없음)": (KO * 200).encode("utf-16-le"),
        "utf-16be 한글(BOM 없음)": (KO * 200).encode("utf-16-be"),
        "utf-32 bom": b"\xff\xfe\x00\x00" + (KO * 100).encode("utf-32-le"),
        "utf-32be(BOM 없음)": (KO * 100).encode("utf-32-be"),
        "latin-1": ("café déjà vu naïve façade\n" * 300).encode("latin-1"),
        "shift-jis": ("日本語のテキストです。設計図面の確認結果。\n" * 300).encode("shift_jis"),
        "gbk": ("这是中文文本,设计图纸检查结果。\n" * 300).encode("gbk"),
        "ansi 색": ("\x1b[32mOK\x1b[0m step\r\n" * 300).encode(), "iso-2022-kr": (b"\x1b$)C" + b"\x0e\x30\x21\x0f text\n" * 400),
        "한 글자": b"a", "짧은 글": b"ok\n", "탭·쪽 넘김": b"a\tb\x0cc\n" * 50,
    }
    for nm, b in texts.items():
        assert tk(b[:CC.HEAD]) == "text", (nm, CC.text_kind(b[:CC.HEAD]))
    # 가운데 표본 — 어느 바이트에서 잘라도(글자 중간이어도) 글이다
    for enc in ("utf-8", "cp949"):
        whole = (KO * 400).encode(enc)
        for off in range(0, 37):
            # (판정뿐 아니라 알아낸 인코딩도 — 잘린 글자 때문에 ‘인코딩 모름’으로 떨어지지 않는다)
            assert CC.text_kind(whole[1000 + off:1000 + off + CC.HEAD], mid=True)[:2] == ("text", enc), (enc, off)
            assert CC.text_kind(whole[:1500 + off])[:2] == ("text", enc), (enc, off, "끝이 잘림")
    wide = (KO * 400).encode("utf-16-le")
    for off in range(0, 40, 4):
        assert tk(wide[2000 + off:2000 + off + CC.HEAD], codec="utf-16-le", mid=True) == "text", off
    # 글이 아닌 것
    assert tk(RND[:CC.HEAD]) == "enc" and tk(RND[:300]) == "enc"
    assert tk(RND[:200]) == "bin"                                # 표본이 작으면 암호문이라고 하지 않는다
    assert tk(bytes(range(256)) * 2) == "enc"                    # 값이 고르게 섞였으면 암호문처럼 보인다
    assert tk(bytes([1, 2, 3, 4, 5, 0x80, 0x81]) * 200) == "bin"
    assert tk(b"\0" * 4096) == "nul" and tk(BODY[:3000] + b"\0" * 1096) == "nul"
    assert tk(BODY[:4000] + b"\0" * 20) == "text"                # 빈 바이트 몇 개는 글로 본다
    assert tk(b"\xff\xfe" + RND[:4094]) != "text" and tk(b"\xef\xbb\xbf" + RND[:4000]) == "enc"
    assert tk(b"\x7fELF" + bytes(range(1, 60)) * 30) == "bin"
    # 고른 정도: 암호문·글의 값과 표본 크기에 따른 문턱
    assert CC.entropy(b"") == 0.0 and CC.entropy(b"aaaa") == 0.0 and abs(CC.entropy(bytes(range(256))) - 8.0) < 1e-9
    assert CC.entropy(RND[:4096]) > 7.9 > CC.enc_threshold(4096) > 7.5 and 4.0 < CC.entropy(BODY[:4096]) < 5.5
    assert CC.enc_threshold(256) < CC.enc_threshold(1024) < CC.enc_threshold(4096) < 7.7
    for _ in range(200):                                         # 무작위 표본은 크기와 상관없이 글로 읽히지 않는다
        r = os.urandom(4096)
        for n in (300, 1000, 4096):
            assert tk(r[:n]) == "enc", n
            assert tk(r[:n], mid=True) == "enc" and tk(r[:n], codec="utf-16-le", mid=True) == "enc"
    print("B 글 판정: 인코딩 %d가지 · 가운데 표본의 잘린 글자 · 암호문/이진/빈 바이트 · 무작위 표본 600번" % len(texts))


# ───────────────────────────── C ─────────────────────────────

def check_c_formats() -> None:
    gz, b2, xz = gzip.compress(BODY), bz2.compress(BODY), lzma.compress(BODY)
    zp = _zip([("a.txt", BODY), ("d/r.bin", RND[:30000])])
    tr = _tar([("a.txt", BODY), ("x/" + "long" * 40 + ".bin", RND[:70000]), ("b.txt", b"hi")], tarfile.GNU_FORMAT)
    png = _png()
    flip = lambda b, i: b[:i] + bytes([b[i] ^ 0xFF]) + b[i + 1:]   # noqa: E731

    ok = {
        "a.txt": (KO * 300).encode(), "a.log": BODY, "a.csv": b"\xef\xbb\xbf" + "이름,값\n가,1\n".encode() * 500,
        "a.json": b'{"k": [1, 2, 3]}', "a.gz": gz, "multi.gz": gzip.compress(BODY[:5000]) + gzip.compress(BODY[5000:]),
        "pad.gz": gz + b"\0" * 512, "a.tgz": _tar([("a.txt", BODY)], mode="w:gz"), "a.bz2": b2, "a.xz": xz, "a.zip": zp,
        "empty.zip": _zip([]), "a.jar": zp, "a.docx": _zip([("[Content_Types].xml", "<x/>"), ("word/document.xml", "<y/>" * 900)]),
        "a.tar": tr, "pax.tar": _tar([("한글/" + "가" * 120 + ".txt", BODY)], tarfile.PAX_FORMAT),
        "notrailer.tar": _tar([("a.txt", b"x" * 512)])[:1024], "a.png": png, "a.pdf": _pdf(),
        "junk.pdf": b"\n\n" + _pdf(), "a.doc": _ole(["Root Entry", "WordDocument"]), "a.hwp": _ole(["Root Entry", "FileHeader"]),
        "old.hwp": b"HWP Document File V3.00 \x1a\1\2\3" + bytes(range(200)), "rtf.doc": b"{\\rtf1 hi}", "web.xls": b"<html><table></table></html>",
        "ld.so": b"/* GNU ld script */\nGROUP ( libc.so.6 )\n", "bin.so": b"\x7fELF\x02\x01\x01" + bytes(200),
        "msg.ko": "한국어 자료\n".encode(), "a.jpg": b"\xff\xd8\xff\xe0\x00\x10JFIF" + RND[:500], "a.gif": b"GIF89a" + RND[:200],
        "a.mp4": b"\0\0\0\x18ftypmp42" + RND[:300], "old.mov": b"\0\0\0\x08wide" + RND[:300], "a.sqlite": b"SQLite format 3\0" + bytes(500),
        "a.dwg": b"AC1032" + bytes(300), "a.exe": b"MZ" + bytes(300), "a.class": b"\xca\xfe\xba\xbe" + bytes(100),
        "a.mp3": b"ID3\x04" + RND[:300], "raw.mp3": b"\xff\xfb\x90\x00" + RND[:300], "a.wav": b"RIFF\x24\0\0\0WAVEfmt " + bytes(100),
        "a.pyc": b"\xcb\x0d\r\n" + bytes(100), "a.iso": bytes(32769) + b"CD001" + bytes(2048),
    }
    for nm, data in ok.items():
        for depth in CC.DEPTHS:
            r = J(nm, data, depth)
            assert r[0] == "ok", (nm, depth, r)
    for nm in ("plain.7z", "store.7z", "a.zst", "a.lz4"):                     # 실물(그 도구로 만든 것)
        for depth in CC.DEPTHS:
            assert V(nm, FX[nm], depth) == "ok", (nm, depth, J(nm, FX[nm], depth))

    # (이름, 내용, 빠르게, 앞·가운데·끝, 압축은 끝까지) — 깊이마다 기대하는 판정
    cases = [
        ("t.gz", gz[:len(gz) // 2], "ok", "ok", "dmg"), ("f.gz", flip(gz, len(gz) // 2), "ok", "ok", "dmg"),
        ("g.gz", gz + b"garbage-after-end", "ok", "ok", "dmg"), ("t.bz2", b2[:len(b2) // 2], "ok", "ok", "dmg"),
        ("t.xz", xz[:-40], "ok", "dmg", "dmg"), ("f.xz", flip(xz, len(xz) // 2), "ok", "ok", "dmg"),
        ("t.zip", zp[:-60], "ok", "dmg", "dmg"), ("c.zip", flip(zp, 60), "ok", "ok", "dmg"),
        ("l.zip", _lock_zip(), "lock", "lock", "lock"), ("t.tar", tr[:len(tr) // 2], "ok", "dmg", "dmg"),
        ("h.tar", flip(tr, 512 * ((len(BODY) + 511) // 512 + 1) + 10), "ok", "dmg", "dmg"),
        ("t.png", png[:-12], "ok", "dmg", "dmg"), ("t.pdf", _pdf(eof=False), "ok", "dmg", "dmg"),
        ("l.pdf", _pdf(encrypt=True), "ok", "lock", "lock"),
        ("l.docx", _ole(["Root Entry", "EncryptionInfo", "EncryptedPackage"]), "lock", "lock", "lock"),
        ("m.docx", _ole(["Root Entry", "WordDocument"]), "mis", "mis", "mis"),
        ("m.jpg", png, "mis", "mis", "mis"), ("h.jpg", b"<html><body>404 Not Found</body></html>\n" * 20, "mis", "mis", "mis"),
        ("m.pdf", zp, "mis", "mis", "mis"), ("m.txt", gz, "mis", "mis", "mis"), ("m.log", b"\x7fELF\x02\x01" + bytes(range(1, 250)) * 4, "mis", "mis", "mis"),
        ("m.gz", (KO * 50).encode(), "mis", "mis", "mis"),
        ("e.txt", RND[:50000], "enc", "enc", "enc"), ("e.json", RND[:600], "enc", "enc", "enc"), ("e.png", RND[:9000], "enc", "enc", "enc"),
        ("e.gz", RND[:9000], "enc", "enc", "enc"), ("e.zip", RND[:9000], "enc", "enc", "enc"), ("e.docx", RND[:9000], "enc", "enc", "enc"),
        ("e.dwg", RND[:9000], "enc", "enc", "enc"), ("s.txt", b"Salted__" + RND[:5000], "enc", "enc", "enc"),
        ("s.zip", b"Salted__" + RND[:5000], "enc", "enc", "enc"),
        ("d.txt", bytes(range(200)), "dmg", "dmg", "dmg"), ("n.log", BODY[:3000] + b"\0" * 5000, "dmg", "dmg", "dmg"),
        ("z.csv", b"\0" * 8192, "dmg", "dmg", "dmg"), ("z.png", b"\0" * 8192, "dmg", "dmg", "dmg"),
        ("b.csv", BODY[:20000] + bytes([1, 2, 3, 4, 5, 0x80, 0x81]) * 900, "ok", "dmg", "dmg"),      # 끝만 이진
        ("r.csv", BODY[:60000] + RND[:20000], "ok", "enc", "enc"),                                   # 끝만 암호문
        ("r.log", BODY[:60000] + RND[:20000] + BODY[:60000], "ok", "enc", "enc"),                    # 가운데만 암호문
        ("0.gz", b"", "empty", "empty", "empty"), ("0.txt", b"", "empty", "empty", "empty"),
        # 규칙이 없는 확장자
        ("x.lck3", RND[:9000], "scr", "scr", "scr"), ("x.dat9", b"Salted__" + RND[:5000], "scr", "scr", "scr"),
        ("report.xlsx.lck3", RND[:9000], "enc", "enc", "enc"), ("report.pdf.locked", RND[:9000], "enc", "enc", "enc"),
        ("x.gpg", RND[:9000], "ok", "ok", "ok"), ("jquery.min.js.br", RND[:9000], "ok", "ok", "ok"),
        ("x.bin", RND[:200], "ok", "ok", "ok"), ("x.weird", BODY[:500], "ok", "ok", "ok"), ("x.thing", png, "ok", "ok", "ok"),
        ("noext", RND[:9000], "scr", "scr", "scr"), ("report.pdf.001", RND[:9000], "scr", "scr", "scr"),
    ]
    for nm, data, *want in cases:
        got = [V(nm, data, d) for d in CC.DEPTHS]
        assert got == want, (nm, got, want, J(nm, data, CC.DEEP)[1])
    assert V("x.lck3", RND[:9000], unknown=False) == "ok" and V("report.xlsx.lck3", RND[:9000], unknown=False) == "ok"
    # 까닭 — 사람이 읽을 말로
    assert "잘림" in J("t.gz", gz[:999])[1] and "실제 내용은 PNG" in J("m.jpg", png)[1] and "글" in J("m.gz", b"plain text " * 50)[1]
    assert ".xlsx.lck3" in J("report.xlsx.lck3", RND[:9000])[1] and "openssl" in J("s.txt", b"Salted__" + RND[:5000])[1]
    assert "빈 바이트" in J("z.png", b"\0" * 8192)[1] and "가운데" in J("r.log", BODY[:60000] + RND[:20000] + BODY[:60000])[1]
    # 7z — 실물(7-Zip 으로 만든 것): 온전함 · 암호(목차가 눌려 있어도 풀어서 안다) · 잘림 · 머리 손상
    plain, pw, pwh = FX["plain.7z"], FX["pw.7z"], FX["pwh.7z"]
    assert J("a.7z", plain) == ("ok", "이 서버에 검사 명령이 없어 표지와 구조만 확인", True)                  # 명령이 없으면 구조만
    assert [V("p.7z", pw, d) for d in CC.DEPTHS] == ["ok", "lock", "lock"], J("p.7z", pw)
    assert J("p.7z", pw)[1] == "암호가 걸린 항목이 있음" and J("p.7z", pwh, CC.SPREAD) == ("lock", "목차까지 암호가 걸림", False)
    assert CC._7z_plain_header(lambda o, n: plain[o:o + n], len(plain), plain[32 + struct.unpack("<Q", plain[12:20])[0]:])[:1] == b"\x01"
    assert V("t.7z", plain[:150], CC.SPREAD) == "dmg" and J("f.7z", flip(plain, 20), CC.SPREAD) == ("dmg", "머리의 검사합이 맞지 않음", False)
    assert V("f.7z", flip(plain, len(plain) - 5), CC.SPREAD) == "dmg"                                   # 목차의 검사합
    # zip: 큰 꼴(zip64)의 목차 · 항목이 너무 많으면 목차만
    big = _zip([("f%05d" % i, b"") for i in range(66000)], zipfile.ZIP_STORED)
    assert CC._zip_dir(lambda o, n: big[o:o + n], len(big)) == (None, "", 66000)
    cap0 = CC.ZIP_ENTRY_CAP
    try:
        CC.ZIP_ENTRY_CAP = 1000
        r = J("big.zip", big)
        assert r[0] == "ok" and r[2] is True and "66,000" in r[1], r
    finally:
        CC.ZIP_ENTRY_CAP = cap0
    assert V("cnt.zip", zp.replace(b"PK\x05\x06\0\0\0\0\x02\0\x02\0", b"PK\x05\x06\0\0\0\0\x03\0\x03\0"), CC.SPREAD) == "dmg"
    print("C 파일 하나의 판정: 정상 %d가지 × 세 깊이 · 나쁜 것 %d가지(깊이마다 기대값) · 7z 실물 · zip64" % (len(ok), len(cases)))


# ───────────────────────────── D ─────────────────────────────

def check_d_depth_tools() -> None:
    gz = gzip.compress(BODY * 3)
    # 빠르게: 앞 4KB 한 번만 읽는다(파일이 얼마나 크든)
    for nm, data in (("a.gz", gz), ("a.txt", BODY * 3), ("a.zip", _zip([("a", BODY)])), ("a.tar", _tar([("a", BODY)])),
                     ("a.png", _png()), ("x.weird", BODY * 3)):
        reads = []
        assert V(nm, data, CC.QUICK, reads=reads) == "ok", nm
        assert reads == [(0, CC.HEAD)], (nm, reads)
    reads = []
    assert V("a.txt", BODY * 3, CC.SPREAD, reads=reads) == "ok" and len(reads) == 3 and sum(n for _, n in reads) == 3 * CC.HEAD
    reads = []
    assert V("a.txt", BODY[:5000], CC.SPREAD, reads=reads) == "ok" and len(reads) == 2      # 작은 파일은 앞과 끝만
    reads = []
    assert V("a.gz", gz, CC.SPREAD, reads=reads) == "ok" and reads == [(0, CC.HEAD)]        # gz 는 끝까지 풀어야만 안다
    # 크기 상한: 넘으면 끝까지 풀지 않고 ‘끝까지는 못 봄’으로 정상
    bad = gz[:len(gz) // 2]
    assert J("t.gz", bad)[0] == "dmg" and J("t.gz", bad, cap=100) == ("ok", "크기가 상한을 넘어 표지만 확인", True)
    assert J("t.gz", bad, cap=0)[0] == "dmg"                                                 # 0 = 상한 없음
    bomb = gzip.compress(b"\0" * (8 << 20))
    r = J("bomb.gz", bomb, cap=len(bomb) + 1)                                                # 푼 크기가 상한의 16배를 넘는다
    assert r[0] == "ok" and r[2] is True and "푼 크기" in r[1], r
    z = _zip([("a.txt", BODY)])
    assert J("c.zip", z[:60] + b"\xff" + z[61:], cap=10) == ("ok", "크기가 상한을 넘어 목차까지만 확인", True)
    # 그만두기: 큰 파일을 풀다가도 멈춘다
    try:
        CC.judge(lambda o, n: gz[o:o + n], len(gz), "gz", "a.gz", CC.DEEP, 0, fobj=lambda: io.BytesIO(gzip.compress(os.urandom(3 << 20))),
                 stop=lambda: True)
        raise AssertionError("멈추지 않았다")
    except CC._Stopped:
        pass

    # 바깥 검사 명령(zstd·lz4·7z) — 가짜 명령으로: 종료 코드와 출력이 판정이 된다
    d = tempfile.mkdtemp(prefix="iu214d_")
    try:
        def fake(name, body):
            p = os.path.join(d, name)
            with open(p, "w") as fh:
                fh.write("#!/bin/sh\n" + body + "\n")
            os.chmod(p, 0o755)
            return p
        zst = os.path.join(d, "a.zst")
        with open(zst, "wb") as fh:
            fh.write(b"\x28\xb5\x2f\xfd" + RND[:500])
        chk = lambda tools, depth=CC.DEEP, cap=CC.DEFAULT_CAP: CC.check_path(zst, depth, cap, tools=tools)[1:]   # noqa: E731
        assert chk({}) == ("ok", "이 서버에 검사 명령이 없어 표지와 구조만 확인", True)
        assert chk({"zstd": fake("ok", "exit 0")}) == ("ok", "", False)
        r = chk({"zstd": fake("bad", "echo 'a.zst : Read error (39) : premature end'; exit 1")})
        assert r[0] == "dmg" and "종료 코드 1" in r[1] and "premature end" in r[1], r
        assert chk({"zstd": fake("pw", "echo 'ERROR: Data Error in encrypted file. Wrong password? : a'; exit 2")})[0] == "lock"
        assert chk({"zstd": os.path.join(d, "없는 명령")})[2] is True                      # 띄우지 못하면 표지만
        assert chk({"zstd": fake("never", "exit 1")}, CC.SPREAD) == ("ok", "", False)        # 끝까지가 아니면 부르지 않는다
        assert chk({"zstd": fake("never2", "exit 1")}, cap=10)[2] is True                    # 상한을 넘으면 부르지 않는다
        argf = os.path.join(d, "args")
        chk({"zstd": fake("args", 'printf "%%s\\n" "$@" > %s; exit 0' % argf)})
        with open(argf) as fh:
            assert fh.read().split("\n")[:4] == ["-t", "-q", "--", zst]
        slow = fake("slow", "sleep 30")                                                      # 그만두면 명령을 죽인다
        t0 = time.time()
        try:
            CC._tool_test("zstd", slow, zst, lambda: time.time() - t0 > 0.3)
            raise AssertionError("멈추지 않았다")
        except CC._Stopped:
            assert time.time() - t0 < 5
        real = CC.find_tools()
        assert set(real) <= set(CC._TOOLS) and all(os.path.isabs(p) for p in real.values())
        for fmt, nm in (("zstd", "a.zst"), ("lz4", "a.lz4"), ("7z", "plain.7z")):          # 진짜 명령이 있는 곳에서는 실물로도
            if fmt in real:
                p = os.path.join(d, "real_" + nm)
                with open(p, "wb") as fh:
                    fh.write(FX[nm])
                assert CC.check_path(p, CC.DEEP, tools=real)[1:] == ("ok", "", False), (fmt, CC.check_path(p, CC.DEEP, tools=real))
                with open(p, "wb") as fh:
                    fh.write(FX[nm][:len(FX[nm]) - 9] if fmt != "7z" else FX[nm][:40] + b"\xff" + FX[nm][41:])
                assert CC.check_path(p, CC.DEEP, tools=real)[1] == "dmg", (fmt, CC.check_path(p, CC.DEEP, tools=real))
        if "7z" in real:
            p = os.path.join(d, "real_pw.7z")
            with open(p, "wb") as fh:
                fh.write(FX["pw.7z"])
            assert CC.check_path(p, CC.DEEP, tools=real)[1] == "lock"
    finally:
        shutil.rmtree(d)
    print("D 깊이와 상한: 빠르게는 앞 4KB 한 번 · 표본 수 · 크기 상한 · 푼 크기 상한 · 풀다가 멈춤 · 가짜 검사 명령(정상/깨짐/암호/없음/죽임)")


# ───────────────────────────── E·F ─────────────────────────────

def _tree(root) -> dict:
    """판정을 아는 파일들을 만든다(이름이 ‘판정__…’) → {확장자: {판정: 수}} — 작업의 결과와 견줄 값."""
    gz = gzip.compress(BODY)
    zp = _zip([("a.txt", BODY)])
    made = {
        "a/ok__1.txt": (KO * 30).encode(), "a/ok__2.txt": BODY[:900], "a/enc__3.txt": RND[:5000], "a/dmg__4.txt": bytes(range(200)),
        "a/mis__5.txt": gz, "a/ok__1.gz": gz, "a/dmg__2.gz": gz[:len(gz) // 2], "a/enc__3.gz": RND[:5000],
        "a/empty__4.gz": b"", "b/c/ok__1.zip": zp, "b/c/lock__2.zip": _lock_zip(), "b/c/dmg__3.zip": zp[:-60],
        "b/c/ok__1.png": _png(), "b/c/mis__2.jpg": _png(), "b/c/lock__1.pdf": _pdf(encrypt=True), "b/c/ok__2.pdf": _pdf(),
        "b/ok__1.tar": _tar([("a", BODY)]), "b/dmg__2.tar": _tar([("a", BODY)])[:3000], "b/scr__1.lck3": RND[:9000],
        "b/enc__report.docx.lck3": RND[:9000], "b/ok__1.weird": BODY[:300], "b/ok__noext": BODY[:300], "b/ok__1.001": BODY[:300],
        "한글 폴더/ok__이름.txt": (KO * 5).encode(), "한글 폴더/enc__탭\t줄\n바꿈.csv": RND[:5000],
        "한글 폴더/dmg__=수식.log": b"\0" * 5000,
    }
    exp = {}
    for rel, data in made.items():
        p = os.path.join(root, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as fh:
            fh.write(data)
        nm = os.path.basename(rel)
        exp.setdefault(FF.ext_of(nm), {}).setdefault(nm.split("__")[0], 0)
        exp[FF.ext_of(nm)][nm.split("__")[0]] += 1
    return exp


def _wait(job, pred, secs=20.0):
    t0 = time.time()
    while time.time() - t0 < secs:
        if pred():
            return True
        time.sleep(0.02)
    return False


def check_e_walk() -> None:
    d = tempfile.mkdtemp(prefix="iu214e_")
    try:
        root = d + "/root"
        os.makedirs(root + "/sub/deep")
        os.makedirs(root + "/skipme/in")
        os.makedirs(root + "/x_bak")
        os.makedirs(d + "/outside")
        for p in ("a.txt", "sub/b.txt", "sub/deep/c.txt", "skipme/in/d.txt", "x_bak/e.txt"):
            with open(os.path.join(root, p), "w") as fh:
                fh.write("x")
        with open(d + "/outside/secret.txt", "w") as fh:
            fh.write("x")
        os.symlink(d + "/outside", root + "/dirlink")
        os.symlink(d + "/outside/secret.txt", root + "/filelink.txt")
        os.mkfifo(root + "/pipe.txt")

        def names(**kw):
            notes = {}
            got = sorted(os.path.join(dd, n)[len(root) + 1:] for dd, ns in CC.walk(root, note=lambda k, n=1: notes.__setitem__(k, notes.get(k, 0) + n), **kw)
                         for n in ns)
            return got, notes
        got, notes = names()
        assert got == ["a.txt", "skipme/in/d.txt", "sub/b.txt", "sub/deep/c.txt", "x_bak/e.txt"], got   # 링크·파이프는 없다
        assert notes == {"dirs": 6}, notes
        got, notes = names(match=CC.excludesmod.Matcher(["skipme", "*_bak"]))
        assert got == ["a.txt", "sub/b.txt", "sub/deep/c.txt"] and notes["excluded"] == 2, (got, notes)
        got, notes = names(match=CC.excludesmod.Matcher([root + "/sub/deep"]))
        assert "sub/deep/c.txt" not in got and "sub/b.txt" in got
        got, notes = names(one_fs=True)
        assert len(got) == 5 and "other_fs" not in notes
        assert list(CC.walk(root, gate=lambda: False)) == []
        big = root + "/many"
        os.makedirs(big)
        for i in range(CC.BATCH * 2 + 7):
            open("%s/f%04d.txt" % (big, i), "w").close()
        sizes = [len(ns) for dd, ns in CC.walk(root) if dd == big]
        assert sizes == [CC.BATCH, CC.BATCH, 7], sizes                                             # 큰 폴더는 묶음으로 나눠 낸다
        if os.geteuid() != 0:
            os.chmod(root + "/sub", 0)
            try:
                got, notes = names()
                assert "sub/b.txt" not in got and notes["dir_err"] == 1, (got, notes)
            finally:
                os.chmod(root + "/sub", 0o755)
        # 작업: 링크의 대상·파이프를 열지 않는다(세지도 않는다)
        r = CC.Runner(d + "/runs")
        assert r.start(root=root, depth=CC.DEEP, tools={})["ok"]
        j = r.active()
        assert j.join(30)
        res = r.result(j.id)
        assert res["state"] == "done" and res["n"]["seen"] == 5 + CC.BATCH * 2 + 7 and res["n"]["unread"] == 0, res["n"]
    finally:
        shutil.rmtree(d)
    print("E 폴더 훑기: 폴더·파일 링크와 파이프는 건너뜀 · 제외 규칙(이름·패턴·경로) · 묶음 크기 · 열지 못한 폴더")


def check_f_job() -> None:
    d = tempfile.mkdtemp(prefix="iu214f_")
    caps0 = dict(CC.LIST_CAPS)
    try:
        root = d + "/mnt/nas01/design"
        h0 = int(time.time()) // 3600                                         # 파일을 만든 때의 ‘시’ — 아래에서 수정 시각의 묶음과 견준다
        exp = _tree(root)
        ended = []
        audit = []
        r = CC.Runner(d + "/runs", audit=lambda a, ok, detail="", ip="": audit.append((a, ok)), on_end=ended.append)
        assert r.status() == {"active": False, "job": None} and r.runs() == [] and r.summary() == {}
        for depth, workers in ((CC.DEEP, 1), (CC.DEEP, 4)):
            res = r.start(root=root, depth=depth, workers=workers, tools={}, ip="10.0.0.1")
            assert res["ok"] and CC.ID_RE.match(res["id"]), res
            j = r.active()
            assert j.join(30) and r.active() is None
            out = r.result(res["id"])
            assert out["state"] == "done" and out["err"] is None and out["bugs"] == [], out
            got = {}
            for row in out["rows"]:
                assert row["seen"] == row["checked"] == sum(row[v] for v in CC.VERDICTS), row
                assert row["suspect"] == row["enc"] + row["mis"] + row["dmg"]
                got[row["ext"]] = dict((v, row[v]) for v in CC.VERDICTS if row[v])
            assert got == exp, (got, exp)                                     # 확장자별 수 = 이름에 적어 둔 판정을 직접 센 값
            total = sum(sum(x.values()) for x in exp.values())
            sus = sum(x.get(v, 0) for x in exp.values() for v in CC.SUSPECT)
            assert out["n"]["seen"] == out["n"]["checked"] == total == 26 and out["suspect"] == sus == 11, (out["n"], sus)
            time.sleep(1.1)                                                   # 기록 번호는 초 단위 — 다음 것이 뒤에 오게
        txt = [x for x in out["rows"] if x["ext"] == "txt"][0]
        assert txt["rule"] == ["글"] and txt["kind"] == "text" and abs(txt["rate"] - 3 / 6) < 1e-9, txt
        assert [x for x in out["rows"] if x["ext"] == "lck3"][0]["rule"] is None
        assert out["rows"][0]["suspect"] >= out["rows"][1]["suspect"]         # 의심이 많은 확장자부터
        # 폴더·수정 시각
        fl = dict((p, (n, f)) for p, n, f in out["folders"])
        assert fl[root + "/a"] == (5, 9) and fl[root + "/b/c"] == (2, 7) and fl[root + "/한글 폴더"] == (2, 3), fl
        assert fl[root + "/b"] == (2, 7) and out["folders"][0][0] == root + "/a"
        # (지금의 ‘시’와 견주면 정시를 걸쳐 돌 때 실패한다 — 파일을 만든 때부터 지금까지의 ‘시’ 가운데 하나면 된다)
        assert sum(n for _, n in out["hours"]) == 11 and h0 <= out["hours"][0][0] <= int(time.time()) // 3600, (h0, out["hours"])
        assert len(ended) == 2 and ended[0]["suspect"] == 11 and ended[1]["diff"]["delta"] == 0
        assert [a for a, _ in audit] == ["content_check_start", "content_check_end"] * 2
        # 목록 — 거르기·쪽·이름이 깨지지 않음·CSV 의 수식 막기
        rid = res["id"]
        allf = r.files(rid)
        assert allf["total"] == 14 and len(allf["rows"]) == 14                # 의심 11 + 암호 걸림 2 + 암호문처럼 보임 1
        assert r.files(rid, "suspect")["total"] == 11 and r.files(rid, "lock")["total"] == 2 and r.files(rid, "scr")["total"] == 1
        assert r.files(rid, "enc", "txt")["total"] == 1 and r.files(rid, None, "zip")["total"] == 2
        assert r.files(rid, "suspect", None, root + "/a")["total"] == 5 and r.files(rid, None, None, root + "/a")["total"] == 5
        assert r.files(rid, "suspect", None, root + "/b")["total"] == 4       # 하위 폴더 포함(b · b/c)
        pg = r.files(rid, "suspect", offset=8, limit=5)
        assert pg["total"] == 11 and len(pg["rows"]) == 3
        odd = [x for x in r.files(rid, "enc", "csv")["rows"]]
        assert odd[0]["path"] == root + "/한글 폴더/enc__탭\t줄\n바꿈.csv" and odd[0]["size"] == 5000 and odd[0]["why"]
        csv = "".join(r.iter_csv(rid, "suspect"))
        assert csv.startswith("﻿판정,확장자,") and csv.count("\r\n") == 12
        assert '"' + root + '/한글 폴더/enc__탭\t줄\n바꿈.csv"' in csv
        assert ",손상,.log," not in csv and "손상,.log,5000," in csv
        assert "'=수식" not in csv                                            # 경로는 / 로 시작한다 — 그대로
        assert list(r._iter_list("../../etc")) == [] and r.raw("../x") is None and r.result("20200101-000000-abcd") is None
        # 기록·지난번과의 차이
        with open(root + "/a/new.txt", "wb") as fh:
            fh.write(RND[:9000])
        with open(root + "/a/new2.gz", "wb") as fh:
            fh.write(b"not gzip, just text\n" * 5)
        res3 = r.start(root=root, depth=CC.DEEP, tools={})
        assert r.active().join(30)
        o3 = r.result(res3["id"])
        assert o3["diff"] == {"first": False, "delta": 2, "prev": rid, "same": True, "up": [["gz", 1], ["txt", 1]]}, o3["diff"]
        runs = r.runs()
        assert [x["id"] for x in runs] == sorted([x["id"] for x in runs], reverse=True) and len(runs) == 3
        assert runs[0]["suspect"] == 13 and runs[0]["diff"]["delta"] == 2 and runs[2]["diff"] == {"first": True}
        assert r.runs(root="/다른 폴더") == [] and len(r.runs(limit=2)) == 2
        s = r.summary()
        assert s["suspect"] == 13 and s["checked"] == 28 and s["running"] is False and "root" not in s and "path" not in s
        time.sleep(1.1)
        res4 = r.start(root=root, depth=CC.QUICK, tools={})                   # 방식이 다르면 그렇게 적는다
        assert r.active().join(30) and r.result(res4["id"])["diff"]["same"] is False
        # 표본·종류·규칙 없는 확장자
        many = d + "/many"
        os.makedirs(many + "/s")
        for i in range(3000):
            with open("%s/s/f%04d.txt" % (many, i), "w") as fh:
                fh.write("x\n")
        for i in range(40):
            with open("%s/g%02d.gz" % (many, i), "wb") as fh:
                fh.write(gzip.compress(b"x"))
        time.sleep(1.1)
        rs = r.start(root=many, depth=CC.QUICK, sample=200, seed=7, tools={})
        assert r.active().join(60)
        os_ = r.result(rs["id"])
        rows = dict((x["ext"], x) for x in os_["rows"])
        assert os_["est"] == 3040 and os_["n"]["seen"] == 3040 and rows["gz"]["checked"] == 40, os_["n"]
        assert rows["txt"]["seen"] == 3000 and 120 <= rows["txt"]["checked"] <= 300, rows["txt"]    # 무작위로 200개 안팎
        time.sleep(1.1)
        rk = r.start(root=root, depth=CC.QUICK, kinds=["archive"], unknown=False, tools={})
        assert r.active().join(30)
        ok_ = dict((x["ext"], x) for x in r.result(rk["id"])["rows"])
        assert ok_["gz"]["checked"] == ok_["gz"]["seen"] and ok_["txt"]["checked"] == 0 and ok_["lck3"]["checked"] == 0, ok_
        assert ok_["txt"]["seen"] == 7
        # 멈춤·이어 하기·그만두기 — 한 번에 하나
        time.sleep(1.1)
        rp = r.start(root=many, depth=CC.QUICK, rate=300, workers=2, tools={})
        j = r.active()
        assert r.start(root=root)["_status"] == 409
        assert _wait(j, lambda: j.n[CC.C_CHK] > 20) and r.working() is True
        assert r.op("pause")["ok"] and j.state == "paused" and r.working() is False and r.active() is j
        time.sleep(0.8)
        a = j.n[CC.C_CHK]
        s1 = j.secs()
        time.sleep(0.7)
        assert j.n[CC.C_CHK] == a and abs(j.secs() - s1) < 0.01, (a, j.n[CC.C_CHK])               # 멈춘 동안은 수도 시간도 그대로
        assert r.op("pause")["_status"] == 409 and r.op("resume")["ok"] and r.op("resume")["_status"] == 409
        assert _wait(j, lambda: j.n[CC.C_CHK] > a + 20)
        assert r.status()["active"] is True and r.status()["job"]["id"] == rp["id"] and "ext" not in r.status()["job"]
        assert r.delete(rp["id"])["_status"] == 409                                                # 도는 기록은 지우지 못한다
        assert r.op("cancel")["ok"] and j.join(20)
        oc = r.result(rp["id"])
        assert oc["state"] == "canceled" and 0 < oc["n"]["checked"] < 3040 and r.op("cancel")["_status"] == 409
        assert r.summary()["at"] and r.summary()["checked"] != oc["n"]["checked"]                  # 포탈에는 다 끝난 점검만
        # 서버가 다시 뜨면 돌던 기록은 ‘중단됨’
        fake = os.path.join(d, "runs", "20990101-000000-0001")
        os.makedirs(fake)
        CC._write_json(fake + "/result.json", {"id": "20990101-000000-0001", "root": root, "state": "running", "n": {"checked": 5}})
        r2 = CC.Runner(d + "/runs", keep=3)
        assert r2.raw("20990101-000000-0001")["state"] == "interrupted" and r2.runs()[0]["diff"] is None
        assert r2.delete("20990101-000000-0001")["ok"] and r2.delete("20990101-000000-0001")["_status"] == 404
        assert r2.delete("../x")["_status"] == 400
        r2._prune()
        assert len(r2._ids()) == 3                                                                 # 오래된 기록부터 지운다
        # 목록의 상한 — 수는 정확하고 목록만 줄어든다
        CC.LIST_CAPS["enc"] = 1
        time.sleep(1.1)
        rc = r2.start(root=root, depth=CC.DEEP, tools={})
        assert r2.active().join(30)
        oc2 = r2.result(rc["id"])
        assert oc2["n"]["enc"] == 5 and oc2["listed"]["enc"] == 1 and oc2["list_cut"] == ["enc"] and r2.files(rc["id"], "enc")["total"] == 1
        # 확장자 종류가 너무 많으면 나머지로 묶는다
        cap0 = CC.EXT_CAP
        try:
            CC.EXT_CAP = 5
            time.sleep(1.1)
            re_ = r2.start(root=root, depth=CC.QUICK, tools={}, sample=1)
            assert r2.active().join(30)
            oe = r2.result(re_["id"])
            assert len(oe["rows"]) == 6 and any(x["ext"] == FF.EXT_REST for x in oe["rows"]) and oe["n"]["seen"] == 28
        finally:
            CC.EXT_CAP = cap0
        assert threading.active_count() < 12                                                       # 작업 스레드가 남지 않는다
    finally:
        CC.LIST_CAPS.clear()
        CC.LIST_CAPS.update(caps0)
        shutil.rmtree(d)
    print("F 작업: 확장자별 수 = 직접 센 값(작업 1·4개) · 폴더·수정 시각 · 목록 거르기·CSV · 지난번과의 차이 · 표본 · 종류 · "
          "멈춤/이어 하기/그만두기 · 중단됨 · 상한")


# ───────────────────────────── G ─────────────────────────────

def check_g_server() -> None:
    d = tempfile.mkdtemp(prefix="iu214g_")
    httpd = None
    try:
        root = d + "/mnt/nas01/design"
        _tree(root)
        os.makedirs(root + "/logs_bak")
        with open(root + "/logs_bak/x.txt", "wb") as fh:
            fh.write(RND[:5000])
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
            try:
                with urllib.request.urlopen(base + path, timeout=60) as r:
                    b = r.read()
                    return r.status, (b if raw else json.loads(b.decode())), r.headers
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read().decode() or "{}"), e.headers

        def done():
            j = ctl.contentcheck.active()
            assert j is None or j.join(30)
            time.sleep(1.1)

        # 로그인이 있어야 시작한다(파일 내용을 읽는다) · 읽기는 누구나
        st, j = post("/api/check/start", {"path": root})
        assert st == 401 and j.get("need_setup"), (st, j)
        ctl.setup_op_password("test1234")
        tok = ctl.unlock("test1234")["token"]
        st, j = post("/api/check/start", {"path": root})
        assert st == 401 and j.get("reason") == "locked", (st, j)
        st, s, _ = get("/api/check/status")
        assert st == 200 and s["ok"] and s["active"] is False and s["job"] is None
        o = s["options"]
        assert [x[0] for x in o["depths"]] == list(CC.DEPTHS) and o["default_cap"] == CC.DEFAULT_CAP and o["samples"][0] == 0
        assert [k[0] for k in o["kinds"]] == [k for k, _, _ in CC.kinds_with_rules()] and set(o["tools"]) <= set(o["tool_formats"])
        # 시작 검사 — 틀린 값은 400(작업을 만들지 않는다)
        for body in ({}, {"path": ""}, {"path": root + "/없음"}, {"path": root + "/a/ok__1.txt"}, {"path": "/proc"},
                     {"path": "/sys/kernel"}, {"path": root, "depth": "x"}, {"path": root, "sample": -1},
                     {"path": root, "sample": "many"}, {"path": root, "workers": 99}, {"path": root, "rate": -5},
                     {"path": root, "cap": -1}, {"path": root, "kinds": ["nope"]}, {"path": root, "kinds": "archive"},
                     {"path": root, "kinds": [], "unknown": False}, {"path": root, "sample": True}):
            st, j = post("/api/check/start", body, tok)
            assert st == 400 and j["ok"] is False and j["reason"], (body, st, j)
        assert ctl.contentcheck.active() is None and ctl.contentcheck.runs() == []
        # 스캔의 제외 규칙을 그대로 따른다
        ctl.settings["scan_exclude"] = ["*_bak"]
        assert ctl._upgrade_busy() == (False, None)
        st, j = post("/api/check/start", {"path": root, "depth": "deep", "workers": 2, "rate": 20}, tok)
        assert st == 200 and j["ok"], (st, j)
        rid = j["id"]
        busy = ctl._upgrade_busy()
        assert busy[0] is True and "내용 점검" in busy[1], busy                 # 도는 동안은 자동 업그레이드를 미룬다
        st, s, _ = get("/api/check/status")
        assert s["active"] is True and s["job"]["id"] == rid and s["job"]["root"] == root and "ext" not in s["job"]
        st, j = post("/api/check/pause", {})                                    # 멈춤은 누구나(멈추는 쪽은 막지 않는다)
        assert st == 200 and j["state"] == "paused", (st, j)
        assert ctl._upgrade_busy()[0] is False                                  # 멈춰 둔 것은 미루지 않는다
        st, j = post("/api/check/resume", {})
        assert st == 401, (st, j)                                               # 이어 하기는 로그인한 사람만
        st, j = post("/api/check/resume", {"id": "20200101-000000-abcd"}, tok)
        assert st == 409, (st, j)                                               # 다른 작업의 번호
        ctl.contentcheck.active().rate = 0
        st, j = post("/api/check/resume", {"id": rid}, tok)
        assert st == 200 and j["state"] == "running", (st, j)
        done()
        st, res, _ = get("/api/check/result?id=" + rid)
        assert st == 200 and res["ok"] and res["state"] == "done" and res["suspect"] == 11, (st, res.get("n"))
        assert res["walk"]["excluded"] == 1 and res["n"]["seen"] == 26 and res["depth_name"] == "압축은 끝까지"
        assert res["exclude"][0] == "*_bak" and "/proc" in res["exclude"] and res["diff"] == {"first": True}
        assert "ext" not in res and "folders_raw" not in res and len(res["rows"]) >= 10
        # 읽기 API
        st, f, _ = get("/api/check/files?id=%s&v=suspect&limit=4" % rid)
        assert st == 200 and f["total"] == 11 and len(f["rows"]) == 4 and f["limit"] == 4
        st, f, _ = get("/api/check/files?id=%s&v=lock&ext=zip" % rid)
        assert f["total"] == 1 and f["rows"][0]["path"].endswith("lock__2.zip") and f["rows"][0]["v"] == "lock"
        st, f, _ = get("/api/check/files?id=%s&noext=1" % rid)
        assert st == 200 and f["total"] == 0
        st, f, _ = get("/api/check/files?id=%s&under=%s" % (rid, urllib.request.quote(root + "/한글 폴더")))
        assert f["total"] == 2, f
        for bad in ("/api/check/files?id=%s&v=zzz" % rid, "/api/check/result", "/api/check/result?id=../../etc/passwd",
                    "/api/check/files?id=abc", "/api/check/export?id="):
            assert get(bad)[0] == 400, bad
        assert get("/api/check/result?id=20200101-000000-abcd")[0] == 404 and get("/api/check/files?id=20200101-000000-abcd")[0] == 404
        assert get("/api/check/nope?id=" + rid)[0] == 404
        st, body, hd = get("/api/check/export?id=%s&v=suspect" % rid, raw=True)
        assert st == 200 and "attachment" in hd["Content-Disposition"] and ("content_check_%s.csv" % rid) in hd["Content-Disposition"]
        text = body.decode("utf-8")
        assert text.startswith("﻿판정,") and text.count("암호화 의심,") == 4 and "lock__" not in text
        st, rr, _ = get("/api/check/runs")
        assert st == 200 and len(rr["runs"]) == 1 and rr["runs"][0]["suspect"] == 11 and rr["runs"][0]["root"] == root
        st, rl, _ = get("/api/check/rules")
        assert st == 200 and len(rl["rules"]) == len(CC.rules_table()) and ["enc", "암호화 의심"] in rl["verdicts"] and "gpg" in rl["nojudge"]
        # 그만두기는 누구나 · 기록 지우기는 로그인한 사람만
        st, j = post("/api/check/start", {"path": root, "rate": 5, "kinds": ["archive"], "sample": 3}, tok)
        assert st == 200, j
        st, j = post("/api/check/start", {"path": root}, tok)
        assert st == 409 and "이미" in j["reason"], (st, j)
        st, j = post("/api/check/cancel", {})
        assert st == 200 and j == {"ok": True, "state": "canceling"}, (st, j)
        done()
        rid2 = ctl.contentcheck.runs()[0]["id"]
        assert ctl.contentcheck.raw(rid2)["state"] == "canceled"
        assert post("/api/check/delete", {"id": rid2})[0] == 401 and post("/api/check/delete", {"id": rid2}, tok)[0] == 200
        assert post("/api/check/delete", {"id": rid2}, tok)[0] == 404 and post("/api/check/nope", {}, tok)[0] == 404
        assert post("/api/check/pause", {})[0] == 409
        # 허용된 마운트 경로 밖은 받지 않는다(스캔과 같은 규칙)
        os.makedirs(d + "/mnt/other")
        ctl.settings["mount_bases"] = [d + "/mnt/other"]
        st, j = post("/api/check/start", {"path": root}, tok)
        assert st == 400 and "허용된 마운트" in j["reason"], (st, j)
        ctl.settings["mount_bases"] = []
        # 포탈로 가는 값 — 수만(경로·이름 없음). 포탈은 받은 값을 다시 정리한다
        sm = ctl.contentcheck.summary()
        assert sm["suspect"] == 11 and sm["depth"] == "deep" and set(sm) == {"at", "depth", "sample", "checked", "suspect", "enc",
                                                                             "mis", "dmg", "lock", "running"}
        st, sc, _ = get("/api/scans")
        blob = json.dumps(sc)
        assert st == 200 and '"content_check"' in blob and root not in blob.split('"content_check"')[1][:400]
        pc = PT._sanitize_check(sm)
        assert pc["suspect"] == 11 and pc["depth"] == "deep" and pc["running"] is False and pc["at"] == sm["at"]
        assert PT._sanitize_check(None) is None and PT._sanitize_check({}) is None and PT._sanitize_check("x") is None
        junk = PT._sanitize_check({"at": time.time(), "suspect": -3, "checked": "many", "depth": "<b>", "enc": 1.5, "sample": "x",
                                   "root": "/secret"})
        assert junk["suspect"] is None and junk["checked"] is None and junk["depth"] is None and junk["enc"] is None
        assert "root" not in junk and junk["sample"] == 0
        # 끝남 알림 — 의심이 늘었으면(처음이면 하나라도 있으면) ‘확인 필요’
        sent = []
        from isilon_usage import notify as NT
        send0, mail0 = NT.send, NT.send_email
        NT.send = lambda url, payload, **kw: sent.append(("hook", payload))
        NT.send_email = lambda settings, subject, body, **kw: sent.append(("mail", subject, body))
        try:
            ctl.settings.update(notify_webhook="http://127.0.0.1:9/x", notify_email="a@example.com", smtp_host="127.0.0.1",
                                notify_on_done=False, notify_on_error=True)
            first = dict(ctl.contentcheck.result(rid))
            ctl._check_notify(first)
            assert sent[0][0] == "hook" and sent[0][1]["event"] == "content_check_finished" and sent[0][1]["suspect"] == 11
            assert sent[0][1]["increased"] is True and sent[0][1]["encrypted_like"] == 4 and sent[0][1]["root_path"] == root
            assert sent[0][1]["text"].startswith("[isilon_usage] 내용 점검 완료: " + root) and "의심 11개 (확인 필요)" in sent[0][1]["text"]
            assert sent[1][0] == "mail" and "확인 필요" in sent[1][1] and "의심 11개" in sent[1][1] and "감염의 확정이 아닙니다" in sent[1][2]
            del sent[:]
            same = dict(first, diff={"first": False, "delta": 0, "same": True, "up": []})
            ctl._check_notify(same)
            assert [x[0] for x in sent] == ["hook"] and sent[0][1]["increased"] is False       # 늘지 않았고 ‘완료시’를 껐으면 메일 없음
            ctl.settings["notify_on_done"] = True
            ctl._check_notify(same)
            assert sent[-1][0] == "mail" and "내용 점검 완료" in sent[-1][1]
            del sent[:]
            ctl._check_notify(dict(first, diff={"first": False, "delta": 3, "same": False, "up": [["txt", 2], ["", 1]]}))
            assert "+3" in sent[1][2] and "방식이 지난번과 다릅니다" in sent[1][2] and ".txt +2" in sent[1][2]
            del sent[:]
            ctl._check_ended(dict(first, state="canceled"))                                     # 사람이 그만둔 것은 알리지 않는다
            time.sleep(0.3)
            assert sent == []
        finally:
            NT.send, NT.send_email = send0, mail0
        # 서버를 내리면 도는 점검을 멈춘다
        st, j = post("/api/check/start", {"path": root, "rate": 5}, tok)
        assert st == 200
        job = ctl.contentcheck.active()
        ctl.contentcheck.stop_all(10)
        assert not job.alive() and job.state == "canceled"
    finally:
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()
        shutil.rmtree(d, ignore_errors=True)
    print("G 서버: 로그인(시작·이어 하기·지우기) · 시작 검사 16가지 · 제외 규칙 · 읽기 API · 내려받기 · 자동 업그레이드 보류 · "
          "마운트 경로 · 포탈로 가는 값 · 알림")


# ───────────────────────────── H ─────────────────────────────

def _read(name, base=None) -> str:
    with open(os.path.join(base or os.path.join(REPO, "isilon_usage"), name), encoding="utf-8") as fh:
        return fh.read()


def check_h_cli_docs() -> None:
    d = tempfile.mkdtemp(prefix="iu214h_")
    try:
        root = d + "/tree"
        _tree(root)
        clean = d + "/clean"
        os.makedirs(clean)
        with open(clean + "/a.txt", "w") as fh:
            fh.write("hello\n")

        def run(*args):
            p = subprocess.run([sys.executable, "-m", "isilon_usage", "check"] + list(args), cwd=REPO, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, timeout=120)
            return p.returncode, p.stdout.decode("utf-8"), p.stderr.decode("utf-8")
        rc, out, err = run(clean, "-q")
        assert rc == 0 and "의심 0(" in out and err == "", (rc, out, err)
        rc, out, err = run(root, "--depth", "deep", "-q", "--list", d + "/s.csv", "--save-json", d + "/r.json", "-j", "2")
        assert rc == 1 and "의심 11(암호화 의심 4 · 내용 불일치 2 · 손상 5)" in out and "암호 걸림 2" in out, (rc, out, err)
        assert ".txt" in out and "의심 파일이 몰린 폴더" in out
        with open(d + "/s.csv", encoding="utf-8", newline="") as fh:
            lines = fh.read().split("\r\n")
        assert lines[0].startswith("﻿판정,") and len([x for x in lines if x.startswith(("암호화 의심", "내용 불일치", "손상"))]) >= 11
        with open(d + "/r.json", encoding="utf-8") as fh:
            rj = json.load(fh)
        assert rj["suspect"] == 11 and rj["state"] == "done" and rj["root"] == root
        rc, out, err = run(root, "--depth", "quick", "-q", "--no-unknown", "--exclude", "a", "--sample", "5", "--cap", "500M")
        assert rc == 1 and "확장자마다 5개" in out, (rc, out)
        assert run(d + "/없는 폴더", "-q")[0] == 2 and run(root, "-q", "-j", "0")[0] == 2
        assert CC._size_arg("4G") == 4 << 30 and CC._size_arg("500m") == 500 << 20 and CC._size_arg("0") == 0 and CC._size_arg("1.5GiB") == 3 << 29
    finally:
        shutil.rmtree(d)
    assert tuple(int(x) for x in __version__.split(".")[:2]) >= (2, 14), __version__
    dash = _read("dashboard.html")
    for s in ('data-view="check">내용 점검<', 'id="view-check"', 'check: "explore"', '"found", "check",', "checkLoad(true)",
              "/api/check/status", "/api/check/files?", "/api/check/export?", 'data-ckdepth="quick"', 'data-ckdepth="spread"',
              'data-ckdepth="deep"', 'id="ckExtRows"', 'id="ckListRows"', 'id="ckRunRows"', "파일 내용을 읽습니다.",
              "감염의 확정이 아닙니다"):
        assert s in dash, s
    assert dash.count("escHtml(x.path)") >= 1 and "innerHTML = j.reason" not in dash
    sv = _read("server.py")
    for s in ('"/api/check/start", "/api/check/resume", "/api/check/delete"', "self.contentcheck.working()", "self.contentcheck.stop_all(5.0)",
              "self.path_allowed(path)", 'exclmod.for_root(self.settings.get("scan_exclude")'):
        assert s in sv, s
    assert sv.count("self.contentcheck.stop_all(5.0)") == 2
    pt, ph = _read("portal.py"), _read("portal.html")
    assert "_sanitize_check" in pt and '"check":' in pt and 'id="foChecks"' in ph and "renderChecks(j)" in ph
    en = _read("i18n_en.js")
    for s in ("내용 점검", "암호화 의심", "내용 불일치", "암호 걸림", "점검 시작", "의심 파일 목록", "판정 규칙과 한계"):
        assert ('"%s":' % s) in en, s
    assert 'sub.add_parser("check"' in _read("cli.py")
    docs = os.path.join(REPO, "docs")
    guide = _read("USER_GUIDE.md", docs)
    for s in ("내용 점검", "암호화 의심", "내용 불일치", "암호 걸림", "압축은 끝까지", "check "):
        assert s in guide, s
    log = _read("CHANGELOG.md", REPO)
    assert "## [2.14.0]" in log and "내용 점검" in log
    assert "내용 점검" in _read("PROMPT_HISTORY.md", docs) and "내용 점검" in _read("README.md", REPO)
    assert "check_contentcheck" in _read("py36_smoke.py", os.path.join(REPO, "tools"))
    print("H 명령·화면·문서: check 의 끝 코드(0·1·2)·목록·JSON · 화면 요소 · 서버 연결 · 포탈 · 영어 사전 · 문서")


# ───────────────────────────── I ─────────────────────────────

def _tar_header(name, size_field) -> bytes:
    h = bytearray(512)
    h[:len(name)] = name
    h[100:108] = b"0000644\0"
    h[124:136] = size_field
    h[156:157] = b"0"
    h[257:263] = b"ustar\0"
    h[148:156] = b"        "
    h[148:156] = ("%06o\0 " % sum(h)).encode()
    return bytes(h)


def check_i_review() -> None:
    """독립 리뷰(엔진 · 서버/화면)가 실행해서 찾은 것들 — 고친 대로 남아 있는지."""
    flip = lambda b, i, v=0xFF: b[:i] + bytes([v]) + b[i + 1:]   # noqa: E731
    # 깨진 값이 판정 코드를 넘어뜨리지 않는다
    assert CC._tar_num(b"-00000001000") is None and CC._tar_num(b"00000001000\0") == 512
    neg = _tar_header(b"a.txt", b"-00000001000") + b"x" * 1024
    assert CC._tar_ok(neg)
    t0 = time.time()
    assert V("neg.tar", neg, CC.SPREAD) == "dmg" and time.time() - t0 < 2                  # 예전에는 끝없이 돌았다
    zp = _zip([("a.txt", BODY)])
    cd = zp.find(b"PK\x01\x02")
    odd = flip(zp, cd + 6)                                                                   # 풀 수 없는 판 번호(25.5)
    r = J("odd.zip", odd)
    assert r[0] == "ok" and r[2] is True and "목차까지만" in r[1], r
    assert V("odd.zip", odd, CC.SPREAD) == "ok"
    eocd = zp.rfind(b"PK\x05\x06")
    z64 = (zp[:eocd] + b"PK\x06\x07" + struct.pack("<LQL", 0, 0xFFFFFFFFFFFFFFFF, 1)
           + zp[eocd:eocd + 10] + b"\xff\xff" + zp[eocd + 12:])
    assert V("far.zip", z64, CC.SPREAD) == "dmg"                                             # 파일 밖을 가리키는 큰 zip 의 머리
    with zipfile.ZipFile(io.BytesIO(), "w") as z:
        pass
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        z.writestr("a.txt", BODY)
        z.comment = b"note PK\x05\x06 fake " + b"\0" * 30                                   # 주석 안의 가짜 끝 표지
    assert [V("c.zip", b.getvalue(), d) for d in CC.DEPTHS] == ["ok", "ok", "ok"]
    cz = b.getvalue()
    broken = flip(cz, cz.find(b"PK\x01\x02") + 3, 0x7F)                                      # 진짜 목차가 깨졌다 — 가짜 표지를 고르면 ‘빈 zip’으로 보인다
    assert J("c.zip", broken, CC.SPREAD)[:2] == ("dmg", "목차가 깨짐(1번째 항목)"), J("c.zip", broken, CC.SPREAD)
    big = _zip([("f%06d" % i, b"") for i in range(120000)], zipfile.ZIP_STORED)
    t0 = time.time()
    assert CC._zip_dir(lambda o, n: big[o:o + n], len(big))[2] == 120000 and time.time() - t0 < 5
    # 글: UTF-16 가운데 표본이 두 단위짜리 글자의 뒤쪽 반에서 시작해도 글이다
    for pad in range(16):
        emo = ("x" * pad + "hello \U0001F600 world\n" * 900).encode("utf-16")
        assert V("e.txt", emo, CC.SPREAD) == "ok", pad
    # 틀린 의심을 내던 이름과 내용
    for nm in ("backup.tar.gz.ab", "movie.mp4.part2", "data.zip.z01", "a.tar.bz2.aa", "x.tar.gz.partaa", "old.rar.r00"):
        assert V(nm, RND[:9000]) == "scr", nm                                                # 나눠 담은 조각 — 의심이 아니다
    assert V("report.xlsx.lck3", RND[:9000]) == "enc" and V("x.z", zlib.compress(RND[:9000])) == "ok"
    for box in (b"junk", b"styp", b"uuid"):
        assert V("a.mov", b"\0\0\0\x20" + box + RND[:400]) == "ok", box
    jar = _zip([("META-INF/MANIFEST.MF", "Manifest-Version: 1.0\n"), ("a.class", BODY)])
    for nm, pre in (("run.jar", b"#!/bin/sh\nexec java -jar \"$0\" \"$@\"\n"), ("sfx.zip", b"MZ" + bytes(300))):
        assert [V(nm, pre + jar, d) for d in CC.DEPTHS] == ["ok", "ok", "ok"], nm
    assert V("fake.jar", b"#!/bin/sh\necho not a jar\n" * 40) == "mis"
    xz = lzma.compress(BODY)
    assert [V("p.xz", xz + b"\0" * 4, d) for d in CC.DEPTHS] == ["ok", "ok", "ok"]            # 흐름 뒤의 채움(xz -t 는 정상)
    assert V("p.xz", xz[:-40] + b"\0" * 4) == "dmg"
    assert V("pad.pdf", _pdf() + b"\0" * 20000, CC.SPREAD) == "ok"
    far = _pdf(encrypt=True) + b"% tail\n" * 1200 + b"%%EOF\n"
    assert len(far) - far.find(b"/Encrypt") > 8000 and V("far.pdf", far, CC.SPREAD) == "lock"
    nopad = _tar([("a.txt", b"x" * 700)])
    assert V("nopad.tar", nopad[:512 + 700], CC.SPREAD) == "ok" and V("cut.tar", nopad[:512 + 699], CC.SPREAD) == "dmg"
    assert not CC.ID_RE.match("20240101-000000-abcd\n") and CC.ID_RE.match("20240101-000000-abcd")
    assert CC.refuse_root("/proc") and CC.refuse_root("/sys/kernel") and CC.refuse_root("/tmp") is None

    d = tempfile.mkdtemp(prefix="iu214i_")
    judge0, abandon0 = CC.judge, CC.ABANDON_SECS
    try:
        # 깨진 파일 하나가 묶음의 수를 잃게 하지 않는다 — 그 파일만 ‘못 읽음’
        root = d + "/tree"
        os.makedirs(root)
        for i in range(10):
            with open("%s/f%02d.txt" % (root, i), "w") as fh:
                fh.write("hello\n")
        with open(root + "/odd.zip", "wb") as fh:
            fh.write(odd)
        with open(root + "/boom.txt", "w") as fh:
            fh.write("x")

        def judge1(read, size, ext, name, *a, **k):
            if name == "boom.txt":
                raise KeyError("뜻밖의 오류")
            return judge0(read, size, ext, name, *a, **k)
        CC.judge = judge1
        r = CC.Runner(d + "/runs")
        res = r.start(root=root, depth=CC.DEEP, tools={}, sample=-5)
        j = r.active()
        assert j.sample == 0 and j.join(30)
        out = r.result(res["id"])
        assert out["n"]["seen"] == out["n"]["checked"] == 12 and out["n"]["ok"] == 11 and out["n"]["unread"] == 1, out["n"]
        assert out["n"]["part"] == 1 and len(out["bugs"]) == 1 and "boom.txt" in out["bugs"][0]
        f = r.files(res["id"], "unread")["rows"]
        assert len(f) == 1 and f[0]["path"].endswith("/boom.txt") and "점검 중 오류" in f[0]["why"] and f[0]["size"] == 1
        CC.judge = judge0
        # 마지막 기록 뒤에는 덮어쓰지 않는다(주기적으로 적는 쪽이 늦게 와도)
        j.state = "running"
        j.save()
        assert r._load(res["id"])["state"] == "done"
        j.state = "done"
        # 폴더가 그 사이 링크로 바뀌었으면 그 안을 읽지 않는다(점검을 시작한 폴더 자신은 링크여도 된다)
        os.makedirs(d + "/outside")
        with open(d + "/outside/secret.txt", "wb") as fh:
            fh.write(RND[:5000])
        os.symlink(d + "/outside", root + "/swapped")
        j2 = CC.Job(d + "/runs", root=root, tools={})
        os.makedirs(j2.dir)
        j2._batch(root + "/swapped", ["secret.txt"], None)
        assert j2.n[CC.C_CHK] == 1 and j2.n[CC._VCOL["unread"]] == 1 and j2.n[CC._VCOL["enc"]] == 0, j2.n
        os.remove(root + "/swapped")
        os.symlink(root, d + "/rootlink")
        time.sleep(1.1)
        res = r.start(root=d + "/rootlink", depth=CC.QUICK, tools={})
        assert r.active().join(30) and r.result(res["id"])["n"]["ok"] == 12
        # 표본: 세는 바퀴에서 ‘나머지’로 묶인 확장자도 그 묶음의 비율로 고른다(전부 읽지 않는다)
        many = d + "/exts"
        os.makedirs(many)
        for i in range(600):
            with open("%s/f%03d.e%d" % (many, i, i % 3 + 10 * (i % 2)), "w") as fh:
                fh.write("x\n")
        cap0 = CC.EXT_CAP
        try:
            CC.EXT_CAP = 2
            time.sleep(1.1)
            res = r.start(root=many, depth=CC.QUICK, sample=20, seed=3, tools={})
            assert r.active().join(30)
            o = r.result(res["id"])
            assert o["n"]["seen"] == 600 and o["n"]["checked"] < 200, o["n"]
            rest = [x for x in o["rows"] if x["ext"] == FF.EXT_REST][0]
            assert rest["seen"] > 0
        finally:
            CC.EXT_CAP = cap0
        # 그만둔 뒤에도 돌아오지 않는 읽기(응답 없는 저장소)는 두고 끝낸다 — 다음 점검을 시작할 수 있다
        hold = threading.Event()

        def judge2(read, size, ext, name, *a, **k):
            if name == "f03.txt":
                hold.wait(30)
            return judge0(read, size, ext, name, *a, **k)
        CC.judge, CC.ABANDON_SECS = judge2, 0.5
        time.sleep(1.1)
        res = r.start(root=root, depth=CC.QUICK, workers=1, tools={})
        j3 = r.active()
        time.sleep(0.3)
        t0 = time.time()
        assert r.op("cancel") == {"ok": True, "state": "canceling"}
        assert j3.join(10) and time.time() - t0 < 6, time.time() - t0
        o = r.result(res["id"])
        assert o["state"] == "canceled" and "응답하지 않는" in (o["err"] or ""), o
        assert r.active() is None
        hold.set()
        time.sleep(0.3)
        assert r.result(res["id"])["n"] == o["n"]                                            # 늦게 돌아온 것은 더하지 않는다
        CC.judge, CC.ABANDON_SECS = judge0, abandon0
        # 바깥 명령의 출력: 경로에 ‘encrypted’ 가 들어 있어도 암호 걸림으로 보지 않는다
        enc_dir = d + "/encrypted_dir"
        os.makedirs(enc_dir)
        z7 = enc_dir + "/a.7z"
        with open(z7, "wb") as fh:
            fh.write(FX["plain.7z"])
        fake = d + "/fake7z"
        with open(fake, "w") as fh:
            fh.write('#!/bin/sh\nfor a; do p="$a"; done\necho "Testing archive: $p"\necho "ERROR: CRC Failed : a.txt"\nexit 2\n')
        os.chmod(fake, 0o755)
        assert CC._tool_test("7z", fake, z7, lambda: False)[0] == "dmg"
        with open(fake, "w") as fh:
            fh.write('#!/bin/sh\necho "ERROR: Data Error in encrypted file. Wrong password? : a.txt"\nexit 2\n')
        assert CC._tool_test("7z", fake, z7, lambda: False)[0] == "lock"
        # 명령: 틀린 값·쓸 수 없는 곳·커널 폴더는 돌기 전에 끝 코드 2
        def run(*args):
            p = subprocess.run([sys.executable, "-m", "isilon_usage", "check"] + list(args), cwd=REPO, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, timeout=60)
            return p.returncode, p.stderr.decode("utf-8")
        for args in ((root, "--cap", "inf"), (root, "--cap", "1e400"), (root, "--cap", "-1"), (root, "-q", "--list", d + "/없음/x.csv"),
                     (root, "-q", "--save-json", d + "/없음/x.json"), ("/proc", "-q"), ("/sys/kernel", "-q")):
            rc, err = run(*args)
            assert rc == 2 and "Traceback" not in err, (args, rc, err)
    finally:
        CC.judge, CC.ABANDON_SECS = judge0, abandon0
        shutil.rmtree(d, ignore_errors=True)
    # 목록의 크기 칸: 열지 못해 크기를 모르는 파일은 빈 칸(-1 이 수식처럼 적히지 않는다)
    d = tempfile.mkdtemp(prefix="iu214i2_")
    try:
        os.makedirs(d + "/runs/20200101-000000-abcd")
        with open(d + "/runs/20200101-000000-abcd/list.jsonl", "w") as fh:
            fh.write(json.dumps({"v": "unread", "e": "txt", "s": -1, "m": 0, "p": "/x/a.txt", "w": "권한 없음"}) + "\n")
        line = list(CC.Runner(d + "/runs").iter_csv("20200101-000000-abcd"))[1]
        assert line.startswith("못 읽음,.txt,,") and "-1" not in line, line
    finally:
        shutil.rmtree(d)
    print("I 리뷰에서 나온 것: tar 의 음수 크기 · 풀 수 없는 zip · 주석 안의 가짜 표지 · 큰 목차 · UTF-16 이모지 · 나눠 담은 조각 · "
          "앞이 붙은 zip · xz/pdf 채움 · 묶음의 수 보존 · 기록 덮어쓰기 · 링크로 바뀐 폴더 · 응답 없는 읽기 · 명령의 끝 코드")


def main() -> int:
    check_a_rules()
    check_b_text()
    check_c_formats()
    check_d_depth_tools()
    check_e_walk()
    check_f_job()
    check_g_server()
    check_h_cli_docs()
    check_i_review()
    print("\n2.14.0 회귀: 전부 통과")
    return 0


if __name__ == "__main__":
    sys.exit(main())
