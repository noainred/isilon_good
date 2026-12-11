"""내용 점검(2.14.0) — 확장자가 말하는 형식과 실제 내용이 같은가.

정한 폴더 아래의 일반 파일을 열어 앞부분(또는 앞·가운데·끝)을 읽고, 확장자가 약속한 형식과 맞는지 본다.
결과는 확장자마다 ‘전체 가운데 몇 개를 점검했고 그 가운데 몇 개가 의심스러운가’로 남긴다.

판정(파일 하나에 하나):
  ok     정상            — 확장자가 말하는 형식이 맞다(규칙이 없는 확장자는 ‘암호문처럼 보이지 않음’)
  enc    암호화 의심     — 표지가 없고 내용이 암호문처럼 고르게 섞여 있다(글이어야 할 파일이 그런 경우 포함)
  mis    내용 불일치     — 다른 형식의 표지가 있다(png 인데 이름은 .jpg …)
  dmg    손상            — 글이어야 하는데 글이 아님 · 압축을 끝까지 풀지 못함 · 끝이 잘림 · 빈 바이트로 채워짐
  lock   암호 걸림       — 사람이 암호를 건 압축·문서(zip 항목 암호 · 암호 건 오피스 문서 · PDF · 7z). 의심에 넣지 않는다
  empty  빈 파일         — 0바이트. 의심에 넣지 않는다
  unread 못 읽음         — 권한·입출력 오류
  scr    암호문처럼 보임 — 규칙이 없는 확장자의 내용이 암호문처럼 보인다. 의심에 넣지 않고 따로 센다
                           (압축·영상처럼 원래 그런 형식이 많다). 다만 ‘알려진 확장자 뒤에 모르는 확장자가 붙은
                           이름’(보고서.xlsx.abcd)이면 암호화 의심으로 올린다.
의심 = enc + mis + dmg.

깊이: quick(앞 4KB) < spread(앞·가운데·끝 + 값싼 구조 확인) < deep(spread + 압축을 끝까지 풀어 봄).
압축 검사는 gz·bz2·xz·zip·tar 를 이 프로세스 안에서 한다(gzip -t · bzip2 -t · xz -t · unzip -t · tar -tf 와 같은 확인 —
파일마다 명령을 띄우면 수십 배 느리다). zstd·lz4·7z 는 파이썬에 없어 그 명령이 이 서버에 있을 때만 끝까지 보고,
없으면 표지와 구조만 본다.

파일을 고치거나 지우지 않는다. 읽기만 한다(O_NOATIME 을 시도해 접근 시각을 남기지 않으려 하지만, 남의 파일은
커널이 거절한다 — 그때는 그냥 읽는다). 심볼릭 링크는 따라가지 않고 일반 파일만 본다. 표준 라이브러리만 쓴다(3.6+).
"""

import collections
import gzip
import json
import math
import os
import random
import re
import shutil
import signal
import stat
import struct
import subprocess
import threading
import time
import zipfile
import zlib
from queue import Queue

try:                                 # 최소 설치 파이썬에는 없을 수 있다 — 없으면 그 형식은 표지만 본다
    import bz2
except ImportError:                  # pragma: no cover
    bz2 = None
try:
    import lzma
except ImportError:                  # pragma: no cover
    lzma = None

from . import excludes as excludesmod
from . import findext
from . import findfiles as ff

QUICK, SPREAD, DEEP = "quick", "spread", "deep"
DEPTHS = (QUICK, SPREAD, DEEP)
DEPTH_NAMES = {QUICK: "빠르게", SPREAD: "앞·가운데·끝", DEEP: "압축은 끝까지"}

V_OK, V_ENC, V_MIS, V_DMG, V_LOCK, V_EMPTY, V_UNREAD, V_SCR = "ok", "enc", "mis", "dmg", "lock", "empty", "unread", "scr"
VERDICTS = (V_OK, V_ENC, V_MIS, V_DMG, V_LOCK, V_EMPTY, V_UNREAD, V_SCR)
SUSPECT = (V_ENC, V_MIS, V_DMG)
VERDICT_NAMES = {V_OK: "정상", V_ENC: "암호화 의심", V_MIS: "내용 불일치", V_DMG: "손상", V_LOCK: "암호 걸림",
                 V_EMPTY: "빈 파일", V_UNREAD: "못 읽음", V_SCR: "암호문처럼 보임(규칙 없음)"}

# 확장자 한 줄의 칸 — 본 수 · 점검한 수 · 판정별 수 · (정상 가운데) 끝까지는 보지 못한 수
COLS = ("seen", "checked", "ok", "enc", "mis", "dmg", "lock", "empty", "unread", "scr", "part")
C_SEEN, C_CHK, C_PART = 0, 1, 10
_VCOL = {v: 2 + i for i, v in enumerate(VERDICTS)}
NCOL = len(COLS)

HEAD = 4096                          # 앞에서 읽는 크기(가운데·끝도 이만큼씩)
PDF_TAIL = 16384                     # PDF 의 끝에서 읽는 크기(끝 표지와 암호 표시가 있는 곳)
BATCH = 256                          # 작업 하나에 담는 파일 수(한 폴더의 것끼리)
DEFAULT_WORKERS = 4
MAX_WORKERS = 16
DEFAULT_CAP = 4 << 30                # 이보다 큰 압축 파일은 끝까지 풀지 않는다(구조만 본다). 0 = 상한 없음
CAPS = (100 << 20, 1 << 30, 4 << 30, 16 << 30, 0)
OUT_FACTOR = 16                      # 푼 크기가 상한의 이 배수를 넘으면 거기서 그친다(작게 눌린 거대 파일 방어)
SAMPLES = (0, 500, 2000, 10000)      # 확장자마다 볼 수(0 = 전부)
MAX_SAMPLE = 1000000
MAX_RATE = 100000                    # 1초에 점검할 파일 수 상한의 상한(0 = 제한 없음)
EXT_CAP = 3000                       # 따로 세는 확장자 종류 수 — 넘으면 나머지로 묶는다
LIST_CAPS = {V_ENC: 100000, V_MIS: 50000, V_DMG: 50000, V_LOCK: 20000, V_UNREAD: 20000, V_SCR: 20000}
FOLDER_CAP = 20000                   # 의심 파일이 있는 폴더를 따로 세는 수(넘으면 적은 것부터 버린다)
TOP_FOLDERS = 50
HOUR_CAP = 5000                      # 수정 시각(시간 단위) 칸 수 상한
KEEP_RUNS = 60                       # 남겨 두는 점검 기록 수(오래된 것부터 지운다)
ZIP_ENTRY_CAP = 200000               # 항목이 이보다 많은 zip 은 목차만 본다(메모리)
ABANDON_SECS = 30.0                  # 그만둔 뒤 이만큼 기다려도 끝나지 않는 읽기(응답 없는 NFS)는 두고 작업을 끝낸다
# 나눠 담은 조각의 꼬리(split 의 aa·ab · part2 · z01 · r00 …) — ‘알려진 확장자 뒤의 모르는 확장자’로 보지 않는다
_PART_RE = re.compile(r"\A(?:[a-z]{2}|part[0-9a-z]*|[zrs][0-9]{2})\Z")
TOOL_TIMEOUT = 3600.0                # 바깥 명령 하나의 시간 상한(초)
SAVE_SECS = 2.0                      # 진행 상태를 디스크에 적는 간격
MIN_FREE = 64 << 20                  # 기록을 둘 곳의 빈 공간이 이보다 적으면 시작하지 않는다
ID_RE = re.compile(r"\A[0-9]{8}-[0-9]{6}-[0-9a-f]{4}\Z")
_NOATIME = getattr(os, "O_NOATIME", 0)
_ZERO512 = b"\0" * 512


class _Stopped(Exception):
    """그만두기 — 파일 하나를 보던 도중에 멈춘다(그 파일은 세지 않는다)."""


# ───────────────────────────── 형식 표지 ─────────────────────────────

def _at(off, *sigs):
    def m(h):
        for s in sigs:
            if h[off:off + len(s)] == s:
                return True
        return False
    return m


def _tar_num(b):
    """tar 머리의 수 칸(8진 글 또는 맨 앞 비트가 선 2진) → 수. 읽을 수 없으면 None."""
    if b[:1] and b[0] & 0x80:
        n = 0
        for x in b[1:]:
            n = (n << 8) | x
        return n if b[0] == 0x80 else None
    s = b.strip(b" \0")
    if not s:
        return 0
    if not s.isdigit():                         # 부호(-)나 다른 글자 — int() 는 "-10" 도 받아 음수 크기가 됐다
        return None
    try:
        return int(s, 8)
    except ValueError:
        return None


def _tar_ok(h):
    """512바이트 머리 블록의 합이 맞는가(옛 꼴 tar 에는 ‘ustar’ 표지가 없어 합으로 본다)."""
    if len(h) < 512 or h[:512] == _ZERO512:
        return False
    want = _tar_num(h[148:156])
    if want is None:
        return False
    body = h[:148] + b"        " + h[156:512]
    if sum(body) == want:
        return True
    return sum(x - 256 if x > 127 else x for x in body) == want    # 옛 구현의 부호 있는 합


def _is_pe(h):
    if h[:2] != b"MZ" or len(h) < 0x40:
        return False
    off = struct.unpack("<I", h[0x3c:0x40])[0]
    return 0 < off < len(h) - 4 and h[off:off + 4] == b"PE\0\0"


def _mpa_sync(h, i=0):
    return len(h) > i + 1 and h[i] == 0xFF and (h[i + 1] & 0xE0) == 0xE0 and h[i + 1] != 0xFF


def _is_mp3(h):
    if h[:3] == b"ID3":
        return True
    i = 0
    while i < len(h) and i < 2048 and h[i] == 0:      # 앞을 0 으로 채우는 인코더가 있다
        i += 1
    return _mpa_sync(h, i)


def _is_aac(h):
    return h[:4] == b"ADIF" or h[:3] == b"ID3" or (len(h) > 1 and h[0] == 0xFF and (h[1] & 0xF6) == 0xF0)


def _is_mpeg(h):
    if h[:4] in (b"\x00\x00\x01\xba", b"\x00\x00\x01\xb3"):
        return True
    return len(h) > 188 and h[0] == 0x47 and h[188] == 0x47       # 전송 스트림(188바이트마다 0x47)


_BOX = (b"ftyp", b"moov", b"mdat", b"free", b"wide", b"skip", b"pnot", b"junk", b"styp", b"uuid")

# (이름, 사람이 읽는 이름, 내용만 보고 그 형식이라고 말할 수 있는 표지, 그 확장자일 때 받아 주는 느슨한 표지 또는 None)
_FORMATS = (
    ("gzip", "gzip", _at(0, b"\x1f\x8b\x08"), None),
    ("bzip2", "bzip2", lambda h: h[:3] == b"BZh" and h[3:4] in (b"1", b"2", b"3", b"4", b"5", b"6", b"7", b"8", b"9"), None),
    ("xz", "xz", _at(0, b"\xfd7zXZ\x00"), None),
    ("zstd", "zstd", _at(0, b"\x28\xb5\x2f\xfd"), None),
    ("lz4", "lz4", _at(0, b"\x04\x22\x4d\x18", b"\x02\x21\x4c\x18"), None),
    ("7z", "7z", _at(0, b"7z\xbc\xaf\x27\x1c"), None),
    ("rar", "rar", _at(0, b"Rar!\x1a\x07"), None),
    ("zip", "zip", _at(0, b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08"), None),
    ("jmod", "자바 모듈(jmod)", _at(0, b"JM\x01\x00PK\x03\x04"), None),
    ("cab", "cab", _at(0, b"MSCF\x00\x00\x00\x00"), None),
    ("tar", "tar", _tar_ok, None),
    ("cpio", "cpio", _at(0, b"070701", b"070702", b"070707"), _at(0, b"070701", b"070702", b"070707", b"\xc7\x71", b"\x71\xc7")),
    ("rpm", "rpm", _at(0, b"\xed\xab\xee\xdb"), None),
    ("ar", "ar 묶음(deb · a · lib)", _at(0, b"!<arch>\n"), None),
    ("pdf", "PDF", _at(0, b"%PDF-"), lambda h: b"%PDF-" in h[:1024]),
    ("ole2", "옛 오피스·한글 문서 꼴(OLE)", _at(0, b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"), None),
    ("hwp3", "한글 3.0 문서", _at(0, b"HWP Document File"), None),
    ("png", "PNG", _at(0, b"\x89PNG\r\n\x1a\n"), None),
    ("jpeg", "JPEG", _at(0, b"\xff\xd8\xff"), None),
    ("gif", "GIF", _at(0, b"GIF87a", b"GIF89a"), None),
    ("bmp", "BMP", None, lambda h: h[:2] == b"BM" and h[6:10] == b"\0\0\0\0"),
    ("tiff", "TIFF", _at(0, b"II*\x00", b"MM\x00*", b"II+\x00", b"MM\x00+"), None),
    ("webp", "WebP", lambda h: h[:4] == b"RIFF" and h[8:12] == b"WEBP", None),
    ("avi", "AVI", lambda h: h[:4] == b"RIFF" and h[8:12] == b"AVI ", None),
    ("wav", "WAV", lambda h: h[:4] in (b"RIFF", b"RF64", b"BW64") and h[8:12] == b"WAVE", None),
    ("ico", "ICO", None, lambda h: h[:4] in (b"\0\0\1\0", b"\0\0\2\0") and h[4:6] != b"\0\0"),
    ("psd", "포토샵", _at(0, b"8BPS"), None),
    ("jp2", "JPEG 2000", _at(0, b"\x00\x00\x00\x0cjP  \r\n\x87\n", b"\xff\x4f\xff\x51"), None),
    ("dicom", "DICOM", _at(128, b"DICM"), None),
    ("isobmff", "MP4·MOV 꼴", lambda h: h[4:8] == b"ftyp", lambda h: h[4:8] in _BOX),
    ("ebml", "MKV·WebM 꼴", _at(0, b"\x1a\x45\xdf\xa3"), None),
    ("asf", "ASF(WMV·WMA)", _at(0, b"\x30\x26\xb2\x75\x8e\x66\xcf\x11"), None),
    ("flv", "FLV", _at(0, b"FLV\x01"), None),
    ("mpeg", "MPEG", _at(0, b"\x00\x00\x01\xba", b"\x00\x00\x01\xb3"), _is_mpeg),
    ("mxf", "MXF", _at(0, b"\x06\x0e\x2b\x34"), None),
    ("rm", "RealMedia", _at(0, b".RMF"), None),
    ("mp3", "MP3", _at(0, b"ID3"), _is_mp3),
    ("flac", "FLAC", _at(0, b"fLaC"), None),
    ("ogg", "Ogg", _at(0, b"OggS"), None),
    ("aac", "AAC", _at(0, b"ADIF"), _is_aac),
    ("aiff", "AIFF", lambda h: h[:4] == b"FORM" and h[8:12] in (b"AIFF", b"AIFC"), None),
    ("amr", "AMR", _at(0, b"#!AMR"), None),
    ("midi", "MIDI", _at(0, b"MThd"), None),
    ("sqlite", "SQLite", _at(0, b"SQLite format 3\x00"), None),
    ("parquet", "Parquet", _at(0, b"PAR1"), None),
    ("orc", "ORC", None, _at(0, b"ORC")),
    ("avro", "Avro", _at(0, b"Obj\x01"), None),
    ("jetdb", "Access DB", _at(4, b"Standard Jet DB", b"Standard ACE DB"), None),
    ("hdf5", "HDF5", _at(0, b"\x89HDF\r\n\x1a\n"), None),
    ("hdf4", "HDF4", _at(0, b"\x0e\x03\x13\x01"), None),
    ("npy", "NumPy", _at(0, b"\x93NUMPY"), None),
    ("arrow", "Arrow·Feather", _at(0, b"ARROW1", b"FEA1"), None),
    ("fits", "FITS", _at(0, b"SIMPLE  ="), None),
    ("elf", "ELF 실행 파일", _at(0, b"\x7fELF"), None),
    ("pe", "윈도 실행 파일", _is_pe, _at(0, b"MZ")),
    ("macho", "Mach-O", _at(0, b"\xcf\xfa\xed\xfe", b"\xce\xfa\xed\xfe", b"\xfe\xed\xfa\xcf", b"\xfe\xed\xfa\xce"), None),
    ("class", "자바 class", _at(0, b"\xca\xfe\xba\xbe"), None),
    ("pyc", "파이썬 pyc", None, lambda h: h[2:4] == b"\r\n"),
    ("vhdx", "VHDX", _at(0, b"vhdxfile"), None),
    ("qcow", "QCOW", _at(0, b"QFI\xfb"), None),
    ("wim", "WIM", _at(0, b"MSWIM\x00\x00\x00"), None),
    ("pst", "Outlook 자료 파일", _at(0, b"!BDN"), None),
    ("dwg", "DWG", None, _at(0, b"AC10", b"AC1.", b"AC2.")),
    ("dxfbin", "DXF(이진)", _at(0, b"AutoCAD Binary DXF"), None),
    ("fbx", "FBX", _at(0, b"Kaydara FBX Binary"), None),
    ("oasis", "OASIS", _at(0, b"%SEMI-OASIS"), None),
    ("epsbin", "EPS(이진 머리)", _at(0, b"\xc5\xd0\xd3\xc6"), None),
    ("iso", "ISO 이미지", None, None),             # 표지가 32769번째에 있어 따로 읽는다(_iso_ok)
    ("openssl", "openssl 로 암호화한 내용", _at(0, b"Salted__"), None),
)
FMT_LABEL = dict((n, lb) for n, lb, _, _ in _FORMATS)
FMT_LABEL["text"] = "글"
_STRONG = [(n, m) for n, _, m, _ in _FORMATS if m is not None]
_ACCEPT = dict((n, (lo or st)) for n, _, st, lo in _FORMATS)
CRYPT_FORMATS = ("openssl",)          # 이 표지가 엉뚱한 확장자에 있으면 내용 불일치가 아니라 암호화 의심

# 확장자 → 맞는 형식들(앞의 것이 으뜸). "text" 는 표지가 아니라 ‘글로 읽히는가’로 본다.
_RULES_SRC = (
    ("text", "txt log err md rst nfo lst csv tsv json jsonl ndjson xml sql py pyw ipynb js mjs jsx tsx java c h cpp hpp cc "
             "cxx cs go rs rb php pl pm sh bash zsh bat cmd ps1 html htm css scss less vue kt swift scala lua groovy gradle "
             "conf cfg ini properties toml yaml yml env cmake svg rtf eml mbox ovf step stp iges igs gbr srt vtt tex"),
    ("gzip", "gz tgz"), ("bzip2", "bz2 tbz2 tbz"), ("xz", "xz txz"), ("zstd", "zst tzst"), ("lz4", "lz4"),
    ("7z", "7z"), ("rar", "rar"),
    ("zip", "zip jar war ear docx docm dotx xlsx xlsm xlsb xltx pptx pptm ppsx vsdx hwpx odt ods odp epub xps apk ipa npz whl "
            "nupkg"),
    ("tar", "tar ova"), ("jmod", "jmod"), ("cab", "cab"), ("cpio", "cpio"), ("rpm", "rpm"), ("ar", "deb a lib"),
    ("pdf", "pdf"), ("ole2", "doc dot xls xlt ppt pps vsd hwp hwt msi mpp msg"),
    ("png", "png"), ("jpeg", "jpg jpeg jpe"), ("gif", "gif"), ("bmp", "bmp"), ("tiff", "tif tiff cr2 nef arw dng"),
    ("webp", "webp"), ("ico", "ico"), ("psd", "psd psb"), ("jp2", "jp2"), ("dicom", "dcm"),
    ("isobmff", "mp4 m4v mov 3gp m4a heic heif cr3"), ("ebml", "mkv webm"), ("avi", "avi"), ("asf", "wmv asf wma"),
    ("flv", "flv"), ("mpeg", "mpg mpeg vob"), ("mxf", "mxf"), ("rm", "rm rmvb"),
    ("mp3", "mp3"), ("wav", "wav"), ("flac", "flac"), ("ogg", "ogg opus"), ("aac", "aac"), ("aiff", "aiff aif"),
    ("amr", "amr"), ("midi", "mid midi"),
    ("sqlite", "sqlite sqlite3"), ("parquet", "parquet"), ("orc", "orc"), ("avro", "avro"), ("jetdb", "mdb accdb"),
    ("hdf5", "h5 hdf5"), ("hdf4", "hdf"), ("npy", "npy"), ("arrow", "feather"), ("fits", "fits"),
    ("elf", "so ko appimage"), ("pe", "exe dll"), ("macho", "dylib"), ("class", "class"), ("pyc", "pyc pyo"),
    ("vhdx", "vhdx"), ("qcow", "qcow qcow2"), ("wim", "wim"), ("iso", "iso"), ("pst", "pst ost"),
    ("dwg", "dwg"), ("oasis", "oas"),
)
# 한 확장자를 여러 형식으로 쓰는 것 — 으뜸 형식 뒤에 받아 주는 것을 더한다
# (.so · .a 는 링커 스크립트인 글일 때가 있고, .ko 는 한국어 자료 파일에도 쓴다 — 이 서버의 /usr 에서 실제로 나온 것들)
_ALSO = {"doc": ("text",), "xls": ("text",), "hwp": ("hwp3",), "so": ("text", "macho", "class"), "a": ("text", "elf"), "ko": ("text",),
         "dylib": ("class",), "hdf": ("hdf5",),
         "ai": ("pdf", "text"), "eps": ("text", "epsbin"), "ps": ("text",), "dxf": ("text", "dxfbin"),
         "fbx": ("fbx", "text"), "out": ("text", "elf"), "mp3": ("wav",), "ogg": ("ogg",)}
RULES = {}
for _f, _exts in _RULES_SRC:
    for _e in _exts.split():
        RULES[_e] = (_f,)
for _e, _more in _ALSO.items():
    RULES[_e] = RULES.get(_e, ()) + tuple(x for x in _more if x not in RULES.get(_e, ()))
# 개발 서버에서 그 형식을 만드는 도구로 실제 파일을 만들어 표지를 확인한 형식(나머지는 공개된 형식 문서에 따른 것)
REAL = frozenset("text gzip bzip2 xz zstd lz4 7z zip tar cpio rpm ar pdf ole2 png jpeg gif bmp tiff webp ico "
                 "psd jp2 isobmff ebml avi asf flv mpeg mxf mp3 wav flac ogg aac aiff sqlite parquet orc avro hdf5 npy "
                 "arrow elf pyc iso openssl jmod".split())
# 규칙은 없지만 ‘원래 암호문·압축이라 고르게 섞여 보이는’ 확장자 — 암호문처럼 보여도 세지 않는다
NOJUDGE = frozenset("gpg pgp enc aes age p7m p7e p7s sig axx kdbx lzma lzo br brotli zstd sz snappy lz z zz arj egg alz "
                    "ace lha lzh".split())
ZIP_FAMILY = frozenset(e for e, r in RULES.items() if r[0] == "zip")


NEVER = ("/proc", "/sys", "/dev")        # 내용 점검이 읽지 않는 곳(파일처럼 보이지만 커널·장치다)


def refuse_root(path):
    """이 폴더를 점검하지 않는 까닭(없으면 None) — 서버와 명령줄이 같은 검사를 쓴다. 링크를 풀어서 본다."""
    real = os.path.realpath(path)
    if any(real == x or real.startswith(x + "/") for x in NEVER):
        return "이 폴더는 내용 점검을 하지 않습니다(커널·장치 파일)."
    return None


def sniff(head):
    """내용의 표지 → 형식 이름(모르면 None). 2바이트짜리처럼 흐릿한 표지는 쓰지 않는다."""
    for name, m in _STRONG:
        if m(head):
            return name
    return None


def kinds_with_rules():
    """규칙이 있는 확장자가 속한 종류 → [(키, 이름, 확장자 수)] (findext 의 종류 표를 그대로 쓴다)."""
    cnt = collections.Counter(findext.kind_of(e) for e in RULES)
    return [(k, findext.KIND_NAMES.get(k, k), cnt[k]) for k in findext.KIND_ORDER if cnt.get(k)]


def rules_table():
    """화면의 ‘판정 규칙’ 표 — 형식마다 확장자들과 근거(real: 실물로 확인 · doc: 형식 문서에 따름)."""
    by = collections.OrderedDict()
    for ext in sorted(RULES):
        by.setdefault(RULES[ext][0], []).append(ext)
    out = []
    for f, _ in _RULES_SRC:
        if f in by:
            out.append({"fmt": f, "name": FMT_LABEL.get(f, f), "exts": by.pop(f), "real": f in REAL})
    for f, exts in by.items():
        out.append({"fmt": f, "name": FMT_LABEL.get(f, f), "exts": exts, "real": f in REAL})
    return out


# ───────────────────────────── 글인가 ─────────────────────────────

T_TEXT, T_NUL, T_BIN, T_ENC = "text", "nul", "bin", "enc"
# 글에 나오지 않는 제어 바이트(벨·백스페이스·탭·줄바꿈·쪽 넘김·이스케이프, 그리고 옛 한글·일본어 메일 인코딩
# ISO-2022 가 쓰는 SO·SI 는 글에 나온다). NUL 은 따로 센다
_CTRL = bytes(i for i in range(1, 32) if i not in (7, 8, 9, 10, 12, 13, 14, 15, 27)) + b"\x7f"
_BOMS = ((b"\xff\xfe\x00\x00", "utf-32-le", 4), (b"\x00\x00\xfe\xff", "utf-32-be", 4),
         (b"\xff\xfe", "utf-16-le", 2), (b"\xfe\xff", "utf-16-be", 2))


def entropy(b) -> float:
    """바이트 값이 얼마나 고르게 섞였는가(0~8). 암호문·압축은 8에 가깝고 글은 4~5쯤이다."""
    n = len(b)
    if not n:
        return 0.0
    return -sum(c / n * math.log(c / n, 2) for c in collections.Counter(b).values())


def enc_threshold(n: int) -> float:
    """표본이 n바이트일 때 ‘암호문처럼 고르다’고 볼 엔트로피 — 표본이 작으면 고른 내용도 낮게 나온다."""
    return 8.0 - 255.0 / (2.0 * n * math.log(2)) - 0.35


def _ctrl_limit(n: int) -> int:
    return n // 100 if n >= 100 else (1 if n >= 16 else 0)


def _decodes(s, enc, mid=False) -> bool:
    """s 가 그 인코딩의 글로 읽히는가. 표본 끝에서(mid 면 앞에서도) 글자가 잘린 것은 봐준다."""
    starts = (0,)
    if mid:
        if enc == "utf-8":
            i = 0
            while i < 3 and i < len(s) and (s[i] & 0xC0) == 0x80:
                i += 1
            starts = (i,)
        elif not enc.startswith("utf-"):
            starts = (0, 1)
    for st in starts:
        b = s[st:]
        try:
            b.decode(enc)
            return True
        except UnicodeDecodeError as e:
            if e.start > 0 and e.start >= len(b) - 4:
                return True
    return False


def _wide_text(s, enc, unit, bomless=False, mid=False) -> bool:
    """UTF-16/32 로 읽히고, 읽은 글에 글이 아닌 글자(제어 글자 · 사용자 영역 · 글자가 아닌 값)가 거의 없는가.
    bomless: 표지(BOM) 없이 짐작해 읽는 것 — 흔한 글자(영문·한글·한자·가나·문장 부호)가 대부분일 때만 글로 본다
    (짝수 길이의 바이트는 무엇이든 UTF-16 으로 ‘읽히기는’ 한다)."""
    b = s[:len(s) - len(s) % unit]
    if not b:
        return not bomless
    try:
        t = b.decode(enc)
    except UnicodeDecodeError as e:
        if mid and e.start == 0 and len(b) > unit:      # 가운데 표본이 두 단위짜리 글자(이모지 등)의 뒤쪽 반에서 시작했다
            return _wide_text(b[unit:], enc, unit, bomless)
        if not (e.start > 0 and e.start >= len(b) - 4):
            return False
        t = b[:e.start].decode(enc, "ignore")
    if bomless and len(t) < 8:
        return False
    bad = common = 0
    for c in t:
        o = ord(c)
        if o < 0x7F:
            if o >= 0x20 or c in "\a\b\t\n\f\r\x1b":
                common += 1
            else:
                bad += 1
        elif o < 0xA0 or 0xE000 <= o <= 0xF8FF or 0xFDD0 <= o <= 0xFDEF or o in (0xFFFE, 0xFFFF):
            bad += 1
        elif (0xAC00 <= o <= 0xD7A3 or 0x4E00 <= o <= 0x9FFF or 0x3000 <= o <= 0x30FF or 0xFF00 <= o <= 0xFFEF
              or o <= 0x024F or 0x2000 <= o <= 0x206F):
            common += 1
    if bad > _ctrl_limit(len(t)):
        return False
    return not bomless or common * 10 >= len(t) * 7


def text_kind(s, codec=None, mid=False):
    """표본이 글인가 → (갈래, 까닭, 인코딩). 갈래: text · nul(글 + 빈 바이트) · bin(글이 아님) · enc(암호문처럼 고름).
    codec: 앞 표본에서 알아낸 UTF-16/32(가운데·끝 표본을 같은 것으로 읽는다). mid: 파일의 가운데·끝 표본."""
    n = len(s)
    if not n:
        return T_TEXT, "", codec
    if codec:
        if _wide_text(s, codec, 4 if "32" in codec else 2, mid=mid):
            return T_TEXT, codec, codec
    elif not mid:
        if s[:3] == b"\xef\xbb\xbf":
            s = s[3:]
            n = len(s)
            if not n:
                return T_TEXT, "utf-8(BOM)", None
        else:
            for bom, enc, unit in _BOMS:
                if s.startswith(bom):
                    if _wide_text(s[len(bom):], enc, unit):
                        return T_TEXT, enc + "(BOM)", enc
                    break
    nul = s.count(b"\0")
    if nul == n:
        return T_NUL, "모두 빈 바이트(NUL)", None
    body = s.replace(b"\0", b"") if nul else s
    ctrl = len(body) - len(body.translate(None, _CTRL))
    if ctrl + nul <= _ctrl_limit(n):
        for enc in ("utf-8", "cp949"):
            if _decodes(s, enc, mid):
                return T_TEXT, enc, None
        return T_TEXT, "8비트 글(인코딩 모름)", None
    if not codec:                                       # BOM 없는 UTF-16 — 한글·한자만 있으면 NUL 이 거의 없을 수도 있다
        ev = s[0::2].count(b"\0")
        if nul * 2 >= n:                                # 네 바이트에 셋이 NUL — BOM 없는 UTF-32
            for enc in ("utf-32-le", "utf-32-be"):
                if _wide_text(s, enc, 4, bomless=True):
                    return T_TEXT, "utf-32(BOM 없음)", enc
        for enc in (("utf-16-le", "utf-16-be") if nul - ev >= ev else ("utf-16-be", "utf-16-le")):
            if _wide_text(s, enc, 2, bomless=True):
                return T_TEXT, "utf-16(BOM 없음)", enc
    if nul and ctrl <= _ctrl_limit(len(body)):
        return T_NUL, "글 사이에 빈 바이트(NUL) {:,}개".format(nul), None
    ent = entropy(s)
    if n >= 256 and ent >= enc_threshold(n):
        return T_ENC, "암호문처럼 보임(엔트로피 %.2f)" % ent, None
    return T_BIN, "글이 아님(제어 바이트 %.0f%% · 엔트로피 %.1f)" % (100.0 * (ctrl + nul) / n, ent), None


# ───────────────────────────── 구조 확인(값싼 것) ─────────────────────────────

def _zip_eocd(tail) -> int:
    """꼬리에서 끝 목차 기록의 자리(없으면 -1). 주석 길이가 파일 끝과 딱 맞는 것을 먼저 고른다(주석 안의 가짜 표지에
    속지 않게) — 그런 것이 없으면 맨 뒤의 것."""
    last = -1
    pos = tail.rfind(b"PK\x05\x06")
    while pos >= 0:
        if pos + 22 <= len(tail):
            if last < 0:
                last = pos
            if pos + 22 + struct.unpack_from("<H", tail, pos + 20)[0] == len(tail):
                return pos
        pos = tail.rfind(b"PK\x05\x06", 0, pos)
    return last


def _zip_dir(read, size):
    """zip 의 끝 목차를 읽는다 → (판정 또는 None, 까닭, 항목 수). 끝까지 풀지 않고 잘림·암호를 안다."""
    tail_n = min(size, 65557)
    tail = read(size - tail_n, tail_n)
    pos = _zip_eocd(tail)
    if pos < 0:
        return V_DMG, "끝의 목차 표지가 없음(잘렸을 수 있음)", 0
    eocd = size - len(tail) + pos
    _, _, _, _, total, cd_size, cd_off, _ = struct.unpack_from("<4s4H2LH", tail, pos)
    cd_end = eocd
    if total == 0xFFFF or cd_size == 0xFFFFFFFF or cd_off == 0xFFFFFFFF:        # zip64
        loc = read(eocd - 20, 20) if eocd >= 20 else b""
        if loc[:4] == b"PK\x06\x07" and len(loc) == 20:
            z64 = struct.unpack("<4sLQL", loc)[2]
            if z64 + 56 > eocd:
                return V_DMG, "큰 zip 의 목차 머리가 파일 밖을 가리킴", 0
            rec = read(z64, 56)
            if rec[:4] != b"PK\x06\x06" or len(rec) < 56:
                return V_DMG, "큰 zip 의 목차 머리가 깨짐", 0
            total, cd_size, cd_off = struct.unpack("<4sQ2H2L4Q", rec)[7:10]
            cd_end = z64
    cd_start = cd_end - cd_size
    if cd_start < 0:
        return V_DMG, "목차가 파일보다 큼(잘렸을 수 있음)", 0
    n = enc = 0
    off = cd_start
    buf = b""
    i = 0                                               # buf 안에서 읽을 자리(항목마다 buf 를 자르면 큰 목차에서 느리다)
    while True:
        need = 46
        if len(buf) - i >= 46:
            if buf[i:i + 4] != b"PK\x01\x02":
                return V_DMG, "목차가 깨짐({:,}번째 항목)".format(n + 1), n
            x, y, z = struct.unpack_from("<3H", buf, i + 28)
            need = 46 + x + y + z
            if len(buf) - i >= need:
                n += 1
                enc += buf[i + 8] & 0x1
                i += need
                continue
        if off >= cd_end:
            if need > 46:
                return V_DMG, "목차가 잘림", n
            break
        got = read(off, min(1 << 20, cd_end - off))
        if not got:
            if need > 46:
                return V_DMG, "목차가 잘림", n
            break
        off += len(got)
        buf = buf[i:] + got
        i = 0
    if n != total and (n & 0xFFFF) != total:            # (65,535개가 넘는데 수 칸이 한 바퀴 돈 옛 zip 은 봐준다)
        return V_DMG, "목차의 항목 수가 맞지 않음({:,} ≠ {:,})".format(n, total), n
    if enc:
        return V_LOCK, "암호가 걸린 항목 {:,} / {:,}".format(enc, n), n
    return None, "", n


def _tar_walk(read, size, stop):
    """tar 의 머리 블록을 차례로 따라간다(내용은 건너뛴다) → (판정 또는 None, 까닭)."""
    off = n = 0
    while off + 512 <= size:
        if stop():
            raise _Stopped()
        h = read(off, 512)
        if len(h) < 512:
            return V_DMG, "머리 블록이 잘림(항목 {:,})".format(n + 1)
        if h == _ZERO512:
            return None, ""
        if not _tar_ok(h):
            return V_DMG, "항목 {:,}의 머리 블록이 깨짐".format(n + 1)
        sz = _tar_num(h[124:136])
        if sz is None:
            return V_DMG, "항목 {:,}의 크기 칸이 깨짐".format(n + 1)
        n += 1
        off += 512
        if h[156:157] == b"S":                         # 옛 GNU 성긴 파일: 이어지는 머리 블록
            more = h[482:483] == b"\x01"
            while more:
                x = read(off, 512)
                if len(x) < 512:
                    return V_DMG, "머리 블록이 잘림(항목 {:,})".format(n)
                off += 512
                more = x[504:505] == b"\x01"
        if h[156:157] not in (b"1", b"2", b"3", b"4", b"5", b"6"):
            if off + sz > size:
                return V_DMG, "끝이 잘림(항목 {:,}의 내용이 파일 끝을 넘음)".format(n)
            off += (sz + 511) & ~511                  # 마지막 항목 뒤의 채움(512 맞춤)만 없는 것은 봐준다
    return None, ""


def _7z_num(b, i):
    """7z 의 가변 길이 수 → (값, 다음 자리)."""
    first = b[i]
    i += 1
    mask = 0x80
    val = 0
    for k in range(8):
        if not first & mask:
            return val | ((first & (mask - 1)) << (8 * k)), i
        val |= b[i] << (8 * k)
        i += 1
        mask >>= 1
    return val, i


_7Z_AES = b"\x06\xf1\x07\x01"


def _7z_plain_header(read, size, h):
    """눌러 담은 7z 목차를 푼다(가장 흔한 꼴: 묶음 하나 · LZMA 하나). 그 꼴이 아니면 None."""
    if lzma is None or h[:2] != b"\x17\x06":
        return None
    pos, i = _7z_num(h, 2)
    cnt, i = _7z_num(h, i)
    if cnt != 1 or h[i] != 0x09:
        return None
    psize, i = _7z_num(h, i + 1)
    if h[i] == 0x0A:                                   # 묶음의 CRC — 건너뛴다
        i += 2 + 4
    if h[i:i + 5] != b"\x00\x07\x0b\x01\x00" or h[i + 5] != 0x01:
        return None
    i += 6
    flag = h[i]
    idn = flag & 0x0F
    if flag & 0x10 or not flag & 0x20 or h[i + 1:i + 1 + idn] != b"\x03\x01\x01":
        return None
    i += 1 + idn
    pn, i = _7z_num(h, i)
    props = h[i:i + pn]
    i += pn
    if pn != 5 or h[i] != 0x0C:
        return None
    usize, i = _7z_num(h, i + 1)
    if psize > (8 << 20) or usize > (64 << 20) or 32 + pos + psize > size:
        return None
    d = props[0]
    filt = {"id": lzma.FILTER_LZMA1, "lc": d % 9, "lp": (d // 9) % 5, "pb": d // 45,
            "dict_size": max(4096, struct.unpack("<I", props[1:5])[0])}
    dec = lzma.LZMADecompressor(format=lzma.FORMAT_RAW, filters=[filt])
    return dec.decompress(read(32 + pos, psize), usize)


def _7z_look(read, size, head):
    """7z 의 머리와 목차를 본다 → (판정 또는 None, 까닭). 암호는 AES 코더가 목차에 있는지로 안다."""
    if len(head) < 32:
        return V_DMG, "머리가 잘림"
    crc, off, sz, ncrc = struct.unpack("<IQQI", head[8:32])
    if zlib.crc32(head[12:32]) & 0xFFFFFFFF != crc:
        return V_DMG, "머리의 검사합이 맞지 않음"
    if 32 + off + sz > size:
        return V_DMG, "끝이 잘림(목차가 파일 끝을 넘음)"
    if sz == 0 or sz > (16 << 20):
        return None, ""
    h = read(32 + off, sz)
    if len(h) < sz or zlib.crc32(h) & 0xFFFFFFFF != ncrc:
        return V_DMG, "목차의 검사합이 맞지 않음"
    if h[:1] == b"\x17":
        if _7Z_AES in h:
            return V_LOCK, "목차까지 암호가 걸림"
        try:
            h = _7z_plain_header(read, size, h)
        except (IndexError, ValueError, struct.error, EOFError, MemoryError, lzma.LZMAError if lzma else OSError):
            h = None
        if h is None:
            return None, ""
    if _7Z_AES in h:
        return V_LOCK, "암호가 걸린 항목이 있음"
    return None, ""


def _ole_encrypted(read, size, head) -> bool:
    """OLE 꼴 안에 ‘EncryptedPackage’ 가 있는가 — 암호를 건 새 오피스 문서(docx·xlsx·pptx)는 이 꼴로 저장된다."""
    try:
        shift = struct.unpack("<H", head[30:32])[0]
        sid = struct.unpack("<I", head[48:52])[0]
    except struct.error:
        return False
    if shift not in (9, 12) or sid > 0xFFFFFFF0:
        return False
    ssz = 1 << shift
    d = read((sid + 1) * ssz, 4096)
    return "EncryptedPackage".encode("utf-16-le") in d


def _iso_ok(read, size) -> bool:
    return size > 32774 and read(32769, 5) in (b"CD001", b"BEA01", b"NSR02", b"NSR03")


# ───────────────────────────── 끝까지 풀어 보기 ─────────────────────────────

def _short(e) -> str:
    return ("%s: %s" % (type(e).__name__, e))[:90]


def _stream_test(fmt, f, stop, out_cap, padded=False):
    """gz·bz2·xz 를 끝까지 풀어 본다(gzip -t · bzip2 -t · xz -t 와 같은 확인) → (판정, 까닭, 끝까지 못 봤는가)."""
    if fmt == "gzip":
        z = gzip.GzipFile(fileobj=f, mode="rb")
    elif fmt == "bzip2":
        z = bz2.BZ2File(f, "rb")
    else:
        z = lzma.LZMAFile(f, "rb")
    bad = (OSError, zlib.error, ValueError) + ((lzma.LZMAError,) if lzma else ())
    try:
        n = 0
        while True:
            b = z.read(1 << 20)
            if not b:
                return V_OK, "", False
            n += len(b)
            if stop():
                raise _Stopped()
            if out_cap and n > out_cap:
                return V_OK, "푼 크기가 상한을 넘어 거기까지만 확인", True
    except EOFError:
        if padded:                                      # 끝 표지 뒤에 채움만 있다(xz -t 는 정상으로 본다)
            return V_OK, "", False
        return V_DMG, "압축이 끝나기 전에 파일이 끝남(잘림)", False
    except bad as e:
        return V_DMG, "압축을 풀 수 없음 — %s" % _short(e), False
    finally:
        try:
            z.close()
        except Exception:  # noqa: BLE001 — 깨진 압축을 닫다가 나는 오류는 이미 판정에 담겼다
            pass


def _zip_test(f, stop, out_cap):
    """zip 의 항목을 하나씩 끝까지 풀어 CRC 를 본다(unzip -t 와 같은 확인)."""
    bad = (zipfile.BadZipFile, OSError, zlib.error, EOFError, ValueError, struct.error, OverflowError) + (
        (lzma.LZMAError,) if lzma else ())
    try:
        try:
            zf = zipfile.ZipFile(f)
        except (NotImplementedError, RuntimeError) as e:  # 이 파이썬이 다루지 못하는 꼴(판 번호 · 압축 방식) — 목차는 이미 봤다
            return V_OK, "이 서버가 풀 수 없는 꼴의 zip 이라 목차까지만 확인 — %s" % _short(e), True
        with zf as z:
            n = 0
            skipped = 0
            for info in z.infolist():
                try:
                    with z.open(info) as m:
                        while True:
                            b = m.read(1 << 20)
                            if not b:
                                break
                            n += len(b)
                            if stop():
                                raise _Stopped()
                            if out_cap and n > out_cap:
                                return V_OK, "푼 크기가 상한을 넘어 거기까지만 확인", True
                except NotImplementedError:
                    skipped += 1
                except RuntimeError as e:              # 암호가 걸린 항목(목차의 표시와 달리)
                    return V_LOCK, "암호가 걸린 항목 — %s" % _short(e), False
                except bad as e:
                    return V_DMG, "항목 ‘%s’ 을(를) 풀 수 없음 — %s" % (ff.safe_text(info.filename)[:60], _short(e)), False
            if skipped:
                return V_OK, "이 서버가 풀 수 없는 압축 방식의 항목 {:,}개는 목차만 확인".format(skipped), True
            return V_OK, "", False
    except bad as e:
        return V_DMG, "zip 을 열 수 없음 — %s" % _short(e), False


# 바깥 명령 — 파이썬에 없는 형식만. (명령 이름들, 인자). 개발 서버에서 실물로 확인한 종료 코드: 정상 0, 깨짐·잘림은 0 이 아님
_TOOLS = {"zstd": (("zstd",), ["-t", "-q", "--"]), "lz4": (("lz4",), ["-t", "-q", "--"]),
          "7z": (("7z", "7za", "7zz", "7zr"), ["t", "-bd", "-y", "-p", "--"])}


def find_tools() -> dict:
    """이 서버에 있는 검사 명령 → {형식: 경로}. 없는 형식은 표지와 구조만 본다."""
    out = {}
    for fmt, (names, _) in _TOOLS.items():
        for nm in names:
            p = shutil.which(nm)
            if p:
                out[fmt] = p
                break
    return out


def _tool_test(fmt, exe, path, stop):
    """바깥 명령으로 끝까지 풀어 본다 → (판정, 까닭, 끝까지 못 봤는가)."""
    env = dict(os.environ, LC_ALL="C", LANG="C")
    try:
        p = subprocess.Popen([exe] + _TOOLS[fmt][1] + [path], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, env=env, close_fds=True, start_new_session=True)
    except OSError as e:
        return V_OK, "검사 명령을 띄우지 못해 표지만 확인 — %s" % _short(e), True
    out = b""
    t0 = time.monotonic()
    try:
        while True:
            try:
                out, _ = p.communicate(timeout=0.5)
                break
            except subprocess.TimeoutExpired:
                if stop():
                    raise _Stopped()
                if time.monotonic() - t0 > TOOL_TIMEOUT:
                    return V_OK, "검사 명령이 너무 오래 걸려 표지만 확인", True
    finally:
        if p.poll() is None:                    # 멈추거나 너무 오래 걸렸다 — 명령과 그 자식까지(프로세스 묶음째) 끝낸다
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except OSError:
                p.kill()
            try:
                p.communicate(timeout=5)
            except Exception:  # noqa: BLE001
                pass
    if p.returncode == 0:
        return V_OK, "", False
    text = out.decode("utf-8", "replace")
    shown = os.fsencode(path).decode("utf-8", "replace")
    msgs = "\n".join(ln for ln in text.splitlines() if shown not in ln and os.path.basename(shown) not in ln
                     or "Wrong password" in ln)
    if "Wrong password" in msgs or "encrypted archive" in msgs.lower():
        return V_LOCK, "암호가 걸림(%s 가 알려 줌)" % os.path.basename(exe), False
    last = [ln.strip() for ln in text.splitlines() if ln.strip()]
    return V_DMG, "%s 검사 실패(종료 코드 %d) — %s" % (os.path.basename(exe), p.returncode,
                                                   (last[-1] if last else "")[:80]), False


# ───────────────────────────── 파일 하나 판정 ─────────────────────────────

def _samples(read, size):
    """가운데·끝 표본의 (자리, 내용, 이름)들 — 앞 표본과 겹치지 않게, 자리는 4의 배수로."""
    out = []
    if size > 2 * HEAD:
        mid = (size // 2) & ~3
        if mid + HEAD > size:
            mid = (size - HEAD) & ~3
        out.append((read(max(HEAD, mid), HEAD), "가운데"))
    if size > HEAD:
        off = max(HEAD, size - HEAD)
        off = (off + 3) & ~3 if off + 3 < size else off
        out.append((read(off, HEAD), "끝"))
    return out


def _judge_text(read, size, head, depth):
    kind, why, codec = text_kind(head)
    if kind != T_TEXT:
        return kind, why
    if depth != QUICK:
        for s, where in _samples(read, size):
            if not s:
                continue
            k, w, _ = text_kind(s, codec, mid=True)
            if k != T_TEXT:
                return k, "%s 부분 — %s" % (where, w)
    return T_TEXT, why


def _not_text(kind, why, head, what):
    """글이어야 하는데 글이 아닐 때의 판정."""
    got = sniff(head)
    if got in CRYPT_FORMATS:
        return V_ENC, "%s — %s" % (what, FMT_LABEL[got])
    if got:
        return V_MIS, "%s — 실제 내용은 %s" % (what, FMT_LABEL[got])
    if kind == T_ENC:
        return V_ENC, "%s — %s" % (what, why)
    return V_DMG, "%s — %s" % (what, why)


def judge(read, size, ext, name, depth=QUICK, cap=DEFAULT_CAP, fobj=None, path=None, tools=None, stop=None,
          unknown=True):
    """파일 하나의 판정 → (판정, 까닭, 끝까지는 보지 못했는가).

    read(자리, 길이) 로 내용을 읽는다. fobj(): 처음부터 읽을 파일 객체를 준다(끝까지 풀어 볼 때). path: 바깥 명령에 줄 경로.
    stop(): 그만두라는 신호 — 큰 파일을 풀다가도 멈춘다(_Stopped)."""
    stop = stop or (lambda: False)
    if size == 0:
        return V_EMPTY, "", False
    head = read(0, HEAD)
    if not head:
        return V_UNREAD, "읽은 내용이 없음", False
    rule = RULES.get(ext)

    if rule is None:                                    # 규칙이 없는 확장자 — 암호문처럼 보이는지만 본다
        if not unknown or ext in NOJUDGE:
            return V_OK, "", False
        got = sniff(head)
        if got and got not in CRYPT_FORMATS:
            return V_OK, "", False
        kind, why, _ = (T_ENC, FMT_LABEL[got], None) if got else text_kind(head)
        if kind != T_ENC:
            return V_OK, "", False
        i = name.rfind(".")
        inner = ff.ext_of(name[:i]) if i > 0 else ""
        if inner in RULES and ext not in (ff.EXT_NONE, ff.EXT_NUM) and not _PART_RE.match(ext):
            return V_ENC, "알려진 확장자 뒤에 모르는 확장자(.%s.%s) — %s" % (inner, ext, why), False
        return V_SCR, why, False

    fmt = None
    tk = None
    if "text" in rule:
        tk = _judge_text(read, size, head, depth)
        if tk[0] == T_TEXT:
            return V_OK, "", False
    for f in rule:
        if f == "text":
            continue
        if f == "iso":
            if _iso_ok(read, size):
                fmt = f
                break
            continue
        if _ACCEPT[f](head):
            fmt = f
            break
    if fmt is None and rule[0] == "zip" and size >= 22 and head[:2] in (b"MZ", b"#!", b"\x7fE"):
        tail = read(size - 22, 22)                      # 끝 목차 기록(주석 없는 흔한 꼴)이 파일 끝에 있는가
        if tail[:4] == b"PK\x05\x06" and tail[20:22] == b"\0\0":
            fmt = "zip"
    if fmt is None:
        if tk is not None and rule[0] == "text":
            return _not_text(tk[0], tk[1], head, "글이 아님") + (False,)
        want = FMT_LABEL[rule[0]]
        if tk is not None:                              # 으뜸은 표지 형식이지만 글도 받아 주는 확장자(doc · xls …)
            return _not_text(tk[0], tk[1], head, "%s 도 글도 아님" % want) + (False,)
        if not head.strip(b"\0"):
            return V_DMG, "%s 표지가 없음 — 앞부분이 모두 빈 바이트(NUL)" % want, False
        got = sniff(head)
        if got == "ole2" and ext in ZIP_FAMILY and _ole_encrypted(read, size, head):
            return V_LOCK, "암호가 걸린 문서(암호를 건 새 오피스 문서는 OLE 꼴로 저장된다)", False
        if got in CRYPT_FORMATS:
            return V_ENC, "%s 표지가 없음 — %s" % (want, FMT_LABEL[got]), False
        if got:
            return V_MIS, "%s 가 아님 — 실제 내용은 %s" % (want, FMT_LABEL[got]), False
        kind, why, _ = text_kind(head)
        if kind == T_TEXT:
            return V_MIS, "%s 가 아님 — 실제 내용은 글(%s)" % (want, why), False
        if kind == T_ENC:
            return V_ENC, "%s 표지가 없음 — %s" % (want, why), False
        return V_DMG, "%s 표지가 없음 — %s" % (want, why), False

    # 표지는 맞다 — 깊이에 따라 더 본다
    if fmt == "zip" and head[:4] == b"PK\x03\x04" and len(head) > 7 and head[6] & 0x1 and depth == QUICK:
        return V_LOCK, "첫 항목에 암호가 걸림", False
    if depth == QUICK:
        return V_OK, "", False
    part = False
    note = ""
    padded = False
    if fmt == "zip":
        v, why, entries = _zip_dir(read, size)
        if v:
            return v, why, False
        if depth == DEEP:
            if cap and size > cap:
                part, note = True, "크기가 상한을 넘어 목차까지만 확인"
            elif entries > ZIP_ENTRY_CAP:
                part, note = True, "항목이 너무 많아({:,}개) 목차까지만 확인".format(entries)
            elif fobj is not None:
                return _zip_test(fobj(), stop, cap * OUT_FACTOR if cap else 0)
    elif fmt == "tar":
        if cap and size > cap and depth != DEEP:
            return V_OK, "", False
        v, why = _tar_walk(read, size, stop)
        if v:
            return v, why, False
    elif fmt == "7z":
        v, why = _7z_look(read, size, head)
        if v:
            return v, why, False
    elif fmt == "xz":
        raw = read(max(0, size - 4096), min(size, 4096))
        tail = raw.rstrip(b"\0")
        if tail[-2:] != b"YZ":
            return V_DMG, "끝 표지(YZ)가 없음 — 잘렸을 수 있음", False
        padded = len(raw) != len(tail) and (len(raw) - len(tail)) % 4 == 0      # 끝 표지 뒤의 채움(4의 배수)
    elif fmt == "pdf":
        tail = read(max(0, size - PDF_TAIL), min(size, PDF_TAIL))
        if b"/Encrypt" in head or b"/Encrypt" in tail:
            return V_LOCK, "암호화된 PDF(/Encrypt) — 열 때 암호를 묻지 않는 권한 제한일 수도 있음", False
        if b"%%EOF" not in tail and tail.strip(b"\0\r\n "):                   # (꼬리가 온통 채움이면 판단하지 않는다)
            return V_DMG, "끝 표지(%%EOF)가 없음 — 잘렸을 수 있음", False
    elif fmt == "png":
        if b"IEND\xaeB`\x82" not in read(max(0, size - 4096), min(size, 4096)):
            return V_DMG, "끝 표지(IEND)가 없음 — 잘렸을 수 있음", False
    elif fmt == "parquet":
        if size < 12 or read(size - 4, 4) != b"PAR1":
            return V_DMG, "끝 표지(PAR1)가 없음 — 잘렸을 수 있음", False
    if depth != DEEP:
        return V_OK, note, part
    if fmt in ("gzip", "bzip2", "xz"):
        if (fmt == "bzip2" and bz2 is None) or (fmt == "xz" and lzma is None) or fobj is None:
            return V_OK, "이 서버의 파이썬에 그 압축 모듈이 없어 표지만 확인", True
        if cap and size > cap:
            return V_OK, "크기가 상한을 넘어 표지만 확인", True
        return _stream_test(fmt, fobj(), stop, cap * OUT_FACTOR if cap else 0, padded)
    if fmt in _TOOLS:
        exe = (tools or {}).get(fmt)
        if not exe or path is None:
            return V_OK, "이 서버에 검사 명령이 없어 표지와 구조만 확인", True
        if cap and size > cap:
            return V_OK, "크기가 상한을 넘어 표지와 구조만 확인", True
        return _tool_test(fmt, exe, path, stop)
    return V_OK, note, part


def check_path(path, depth=QUICK, cap=DEFAULT_CAP, tools=None, unknown=True):
    """경로 하나를 판정한다(시험·명령줄용) → (확장자, 판정, 까닭, 끝까지 못 봤는가)."""
    name = os.path.basename(path)
    ext = ff.ext_of(name)
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        size = os.fstat(fd).st_size
        v, why, part = judge(lambda off, n: os.pread(fd, n, off), size, ext, name, depth, cap,
                             fobj=lambda: _fresh(fd), path=path, tools=tools, unknown=unknown)
    finally:
        os.close(fd)
    return ext, v, why, part


def _fresh(fd):
    """같은 파일을 처음부터 읽는 새 파일 객체(끝까지 풀어 볼 때) — 닫아도 원래 fd 는 남는다."""
    f = os.fdopen(os.dup(fd), "rb")
    f.seek(0)
    return f


# ───────────────────────────── 폴더 훑기 ─────────────────────────────

def walk(root, match=None, one_fs=False, note=None, gate=None):
    """root 아래를 훑어 (폴더, [일반 파일 이름…])을 차례로 낸다. 심볼릭 링크는 따라가지 않는다.
    match: 제외 규칙(excludes.Matcher) — 맞는 폴더는 내려가지 않는다. gate(): False 면 그만둔다."""
    note = note or (lambda k, n=1: None)
    root_dev = None
    if one_fs:
        try:
            root_dev = os.stat(root).st_dev
        except OSError:
            root_dev = None
    stack = [root]
    while stack:
        d = stack.pop()
        if gate is not None and not gate():
            return
        try:
            it = os.scandir(d)
        except OSError:
            note("dir_err")
            continue
        names = []
        subs = []
        with it:
            while True:
                try:
                    e = next(it)
                except StopIteration:
                    break
                except OSError:
                    note("dir_err")
                    break
                try:
                    if e.is_dir(follow_symlinks=False):
                        if match is not None and match.which(e.path):
                            note("excluded")
                            continue
                        if root_dev is not None and e.stat(follow_symlinks=False).st_dev != root_dev:
                            note("other_fs")
                            continue
                        subs.append(e.path)
                    elif e.is_file(follow_symlinks=False):
                        names.append(e.name)
                        if len(names) >= BATCH:
                            yield d, names
                            names = []
                            if gate is not None and not gate():
                                return
                except OSError:
                    note("dir_err")
        if names:
            yield d, names
        note("dirs")
        subs.sort(reverse=True)
        stack.extend(subs)


# ───────────────────────────── 작업 ─────────────────────────────

def new_id() -> str:
    return time.strftime("%Y%m%d-%H%M%S") + "-%04x" % random.SystemRandom().randrange(0x10000)


def _write_json(path, obj) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, ensure_ascii=True, separators=(",", ":"))
    os.replace(tmp, path)


def _read_json(path):
    try:
        with open(path, encoding="utf-8") as fh:
            v = json.load(fh)
        return v if isinstance(v, dict) else None
    except (OSError, ValueError):
        return None


def _oserr(e) -> str:
    return (e.strerror or type(e).__name__) if isinstance(e, OSError) else _short(e)


_NO_SAVE = "기록을 적지 못함"         # 마지막 기록을 쓰지 못했을 때의 사유 머리말

class Job:
    """점검 한 번 — 훑는 스레드 하나와 읽는 스레드 여럿. 멈춤·이어 하기·그만두기는 이 프로세스 안에서만 된다
    (서버가 다시 뜨면 그때까지의 수가 ‘중단됨’으로 남는다)."""

    def __init__(self, base, *, root, depth=QUICK, sample=0, cap=DEFAULT_CAP, workers=DEFAULT_WORKERS, rate=0, kinds=None,
                 unknown=True, exclude=(), one_fs=False, ip="", tools=None, on_end=None, run_id=None, seed=None):
        self.id = run_id or new_id()
        self.dir = os.path.join(base, self.id)
        self.root = root
        self.depth = depth
        self.sample = max(0, int(sample or 0))
        self.cap = int(cap or 0)
        self.workers = max(1, min(MAX_WORKERS, int(workers or DEFAULT_WORKERS)))
        self.rate = max(0, int(rate or 0))
        self.kinds = sorted(set(kinds)) if kinds is not None else None     # None = 전부 · [] = 규칙 있는 확장자는 보지 않음
        self.unknown = bool(unknown)
        self.exclude = list(exclude or ())
        self.one_fs = bool(one_fs)
        self.ip = ip
        self.tools = find_tools() if tools is None else dict(tools)
        self.seed = int(time.time() * 1000) & 0x7FFFFFFF if seed is None else int(seed)
        self._on_end = on_end
        self._ending = False            # 끝 처리(폴더 세기 · 마지막 기록 · 뒷일 알림)를 하는 중 — 멈춤·이어 하기를 받지 않는다(2.16.1)
        self.saved = False              # 마지막 기록(result.json)을 디스크에 썼는가 — 못 썼으면(디스크가 참 등) 메모리의 값으로 답한다
        self._match = excludesmod.Matcher(self.exclude) if self.exclude else None
        self._lock = threading.Lock()
        self._wlock = threading.Lock()
        self._rlock = threading.Lock()
        self._slock = threading.Lock()        # 기록 쓰기(주기적으로 적는 쪽과 끝낼 때 적는 쪽이 같은 파일을 쓴다)
        self._final = False                   # 마지막 기록을 적었다 — 그 뒤에는 덮어쓰지 않는다
        self._go = threading.Event()
        self._go.set()
        self._stop = threading.Event()
        self._done = threading.Event()
        self._q = Queue(maxsize=self.workers * 4)
        self.state = "running"
        self.phase = "count" if self.sample else "check"
        self.started = time.time()
        self.ended = None
        self.err = None
        self._acc = 0.0
        self._since = time.monotonic()
        self.n = [0] * NCOL
        self.ext = {}
        self.walk = {"dirs": 0, "dir_err": 0, "excluded": 0, "other_fs": 0}
        self.est = None
        self._count = {}
        self._p = {}
        self._folders = {}
        self._folders_cut = False
        self._hours = {}
        self._listed = dict((v, 0) for v in LIST_CAPS)
        self._list_fh = None
        self._list_err = None
        self.noatime = [0, 0]                 # 접근 시각을 남기지 않고 연 수 · 거절당해 그냥 연 수
        self._noatime_off = False
        self.bugs = []
        self.cur = ""
        self.speed = 0.0
        self._next = 0.0
        self.top = []
        self._th = None

    # ── 바깥에서 부르는 것 ──
    def start(self) -> None:
        os.makedirs(self.dir, exist_ok=True)
        self.save()
        self._th = threading.Thread(target=self._main, name="content-check", daemon=True)
        self._th.start()
        threading.Thread(target=self._tick, name="content-check-save", daemon=True).start()

    def alive(self) -> bool:
        return not self._done.is_set()

    def working(self) -> bool:
        """파일을 읽고 있거나 끝 처리를 하고 있다(멈춰 둔 것은 아니다). 끝 처리도 넣는다(2.16.1) — 그 사이에 자동 업그레이드가
        끼어들면 마지막 기록과 뒷일(보고서 · 알림)을 잃는다."""
        return self.alive() and (self.state == "running" or self._ending)

    def pause(self) -> bool:
        with self._lock:
            if self.state != "running" or self._ending or self._done.is_set():
                return False
            self.state = "paused"
            self._acc += time.monotonic() - self._since
            self._go.clear()
        return True

    def resume(self) -> bool:
        with self._lock:
            if self.state != "paused" or self._ending or self._done.is_set():
                return False
            self.state = "running"
            self._since = time.monotonic()
            self._go.set()
        return True

    def cancel(self) -> None:
        self._stop.set()
        self._go.set()

    def join(self, timeout=None) -> bool:
        return self._done.wait(timeout)

    def secs(self) -> float:
        with self._lock:
            return self._acc + (time.monotonic() - self._since if self.state == "running" else 0.0)

    # ── 안쪽 ──
    def _gate(self) -> bool:
        if self._stop.is_set():
            return False
        if self._go.is_set():
            return True
        while not self._go.wait(0.5):
            if self._stop.is_set():
                return False
        return not self._stop.is_set()

    def _note(self, key, n=1) -> None:
        with self._lock:
            self.walk[key] = self.walk.get(key, 0) + n

    def _main(self) -> None:
        state = "done"
        ths = []
        try:
            if self.sample:
                self._count_pass()
            if not self._stop.is_set():
                self.phase = "check"
                for i in range(self.workers):
                    t = threading.Thread(target=self._worker, args=(i,), name="content-check-%d" % i, daemon=True)
                    t.start()
                    ths.append(t)
                for d, names in walk(self.root, self._match, self.one_fs, self._note if not self.sample else None,
                                     self._gate):
                    self.cur = d
                    self._q.put((d, names))
        except Exception as e:  # noqa: BLE001 — 훑다가 난 뜻밖의 오류는 작업을 ‘오류’로 끝낸다(지금까지의 수는 남긴다)
            self.err = _short(e)
            state = "error"
            self._stop.set()
            self._go.set()
        finally:
            left = self._join_workers(ths)
            if left:
                self.err = self.err or ("읽기가 끝나지 않는 작업 %d개를 두고 끝냈습니다(저장소가 응답하지 않는 것으로 보입니다)." % left)
            # 그만두기는 읽는 쪽이 다 끝난 뒤에 본다 — 폴더를 다 훑어 넘긴 뒤(읽는 중)에 그만둬도 ‘그만둠’이다
            if state == "done" and self._stop.is_set():
                state = "canceled"
            self._finish(state)

    def _join_workers(self, ths) -> int:
        """읽는 스레드가 끝나기를 기다린다 → 끝나지 않아 두고 온 수. 그만둔 뒤 ABANDON_SECS 가 지나도 읽기에서 돌아오지
        않는 것(응답 없는 NFS)은 두고 간다 — 그러지 않으면 작업이 끝나지 않아 새 점검을 시작할 수 없다."""
        def feed():                                 # 일감 줄이 차 있어도 멈추지 않게 따로 넣는다
            for _ in ths:
                self._q.put(None)
        threading.Thread(target=feed, name="content-check-end", daemon=True).start()
        gave_up = None
        while True:
            alive = [t for t in ths if t.is_alive()]
            if not alive:
                return 0
            if self._stop.is_set():
                gave_up = gave_up or time.monotonic() + ABANDON_SECS
                if time.monotonic() >= gave_up:
                    return len(alive)
            alive[0].join(0.2)

    def _count_pass(self) -> None:
        """표본 점검의 첫 바퀴 — 이름만 훑어 확장자마다 몇 개인지 센다(내용은 읽지 않는다)."""
        cnt = {}
        total = 0
        for d, names in walk(self.root, self._match, self.one_fs, self._note, self._gate):
            self.cur = d
            for nm in names:
                e = ff.ext_of(nm)
                if e not in cnt and len(cnt) >= EXT_CAP:
                    e = ff.EXT_REST
                cnt[e] = cnt.get(e, 0) + 1
            total += len(names)
            self.est = total
        self._count = cnt
        self._p = dict((e, min(1.0, float(self.sample) / c)) for e, c in cnt.items() if c > self.sample)
        self.est = total

    def _wanted(self, ext, rng) -> bool:
        if ext in RULES:
            if self.kinds is not None and findext.kind_of(ext) not in self.kinds:
                return False
        elif not self.unknown:
            return False
        if self._count and ext not in self._count:       # 세는 바퀴에서 따로 세지 못한(나머지로 묶인) 확장자
            ext = ff.EXT_REST
        p = self._p.get(ext)
        return p is None or rng.random() < p

    def _throttle(self) -> None:
        if not self.rate:
            return
        with self._rlock:
            now = time.monotonic()
            t = max(self._next, now)
            self._next = t + 1.0 / self.rate
        if t > now:
            self._stop.wait(t - now)

    def _worker(self, idx) -> None:
        rng = random.Random(self.seed * 1000003 + idx)
        while True:
            item = self._q.get()
            if item is None:
                return
            if self._stop.is_set():
                continue
            try:
                self._batch(item[0], item[1], rng)
            except Exception as e:  # noqa: BLE001 — 한 묶음의 뜻밖의 오류가 작업 전체를 세우지 않게(적어 두고 넘어간다)
                with self._lock:
                    if len(self.bugs) < 20:
                        self.bugs.append("%s: %s" % (ff.safe_text(item[0])[:200], _short(e)))

    def _open(self, name, dfd, path):
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0)
        if _NOATIME and not self._noatime_off:
            try:
                fd = os.open(name, flags | _NOATIME, dir_fd=dfd) if dfd is not None else os.open(path, flags | _NOATIME)
                self.noatime[0] += 1
                return fd
            except PermissionError:
                self.noatime[1] += 1
                if self.noatime[1] >= 64 and not self.noatime[0]:
                    self._noatime_off = True        # 남의 파일뿐이다 — 더 시도하지 않는다
            except OSError:
                pass
        return os.open(name, flags, dir_fd=dfd) if dfd is not None else os.open(path, flags)

    def _one(self, dfd, d, name, ext):
        path = os.path.join(d, name)
        try:
            fd = self._open(name, dfd, path)
        except OSError as e:
            return V_UNREAD, _oserr(e), False, -1, 0
        size, mtime = -1, 0
        try:
            st = os.fstat(fd)
            size, mtime = st.st_size, int(st.st_mtime)
            if not stat.S_ISREG(st.st_mode):
                return V_UNREAD, "일반 파일이 아님", False, size, mtime
            v, why, part = judge(lambda off, n: os.pread(fd, n, off), size, ext, name, self.depth, self.cap,
                                 fobj=lambda: _fresh(fd), path=path, tools=self.tools, stop=self._stop.is_set,
                                 unknown=self.unknown)
        except _Stopped:
            raise
        except (OSError, MemoryError) as e:
            v, why, part = V_UNREAD, _oserr(e), False
        except Exception as e:  # noqa: BLE001 — 깨진 파일이 판정 코드를 넘어뜨려도 그 파일만 ‘못 읽음’으로 두고 간다
            v, why, part = V_UNREAD, "점검 중 오류 — %s" % _short(e), False
            with self._lock:
                if len(self.bugs) < 20:
                    self.bugs.append("%s: %s" % (ff.safe_text(path)[:200], _short(e)))
        finally:
            os.close(fd)
        return v, why, part, size, mtime

    def _batch(self, d, names, rng) -> None:
        loc = {}
        rows = []
        last = time.monotonic()
        try:
            dfd = os.open(d, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0)
                          | (0 if d == self.root else getattr(os, "O_NOFOLLOW", 0)))
        except OSError as e:
            self._merge(d, {}, [(V_UNREAD, ff.ext_of(nm), -1, 0, nm, "폴더를 열 수 없음 — %s" % _oserr(e)) for nm in names],
                        count=True)
            return
        try:
            for name in names:
                if not self._gate():
                    break
                ext = ff.ext_of(name)
                row = loc.get(ext)
                if row is None:
                    row = loc[ext] = [0] * NCOL
                row[C_SEEN] += 1
                if not self._wanted(ext, rng):
                    continue
                self._throttle()
                try:
                    v, why, part, size, mtime = self._one(dfd, d, name, ext)
                except _Stopped:
                    row[C_SEEN] -= 1
                    break
                row[C_CHK] += 1
                row[_VCOL[v]] += 1
                if part:
                    row[C_PART] += 1
                if v in LIST_CAPS:
                    rows.append((v, ext, size, mtime, name, why))
                now = time.monotonic()
                if now - last >= 0.5:               # 느린 묶음(큰 압축 · 속도 제한)에서도 진행이 보이게 중간에 한 번씩 더한다
                    self._merge(d, loc, rows)
                    loc, rows, last = {}, [], now
        finally:                                # 무슨 일이 있어도 지금까지 센 것은 더한다
            os.close(dfd)
            self._merge(d, loc, rows)

    def _merge(self, d, loc, rows, count=False) -> None:
        """한 묶음의 수와 목록 줄을 더한다. count: rows 의 줄을 수에도 넣는다(폴더를 열지 못해 파일마다 못 읽음일 때)."""
        if self._done.is_set():                 # 이미 끝난 작업(끝나지 않는 읽기를 두고 끝낸 뒤 늦게 돌아온 것) — 버린다
            return
        if count:
            loc = {}
            for v, ext, _size, _mtime, _name, _why in rows:
                row = loc.setdefault(ext, [0] * NCOL)
                row[C_SEEN] += 1
                row[C_CHK] += 1
                row[_VCOL[v]] += 1
        out = []
        with self._lock:
            for ext, row in loc.items():
                if ext not in self.ext and len(self.ext) >= EXT_CAP:
                    ext = ff.EXT_REST
                cur = self.ext.get(ext)
                if cur is None:
                    cur = self.ext[ext] = [0] * NCOL
                for i in range(NCOL):
                    cur[i] += row[i]
                    self.n[i] += row[i]
            sus = 0
            for v, ext, size, mtime, name, why in rows:
                if ext not in self.ext:                    # 따로 세지 못해 ‘나머지’로 묶인 확장자 — 목록도 표와 같은 이름으로
                    ext = ff.EXT_REST
                if v in SUSPECT:
                    sus += 1
                    h = mtime // 3600
                    if h in self._hours or len(self._hours) < HOUR_CAP:
                        self._hours[h] = self._hours.get(h, 0) + 1
                if self._listed[v] < LIST_CAPS[v]:
                    self._listed[v] += 1
                    out.append({"v": v, "e": ext, "s": size, "m": mtime, "p": os.path.join(d, name), "w": why})
            if sus:
                self._folders[d] = self._folders.get(d, 0) + sus
                if len(self._folders) > FOLDER_CAP:
                    keep = sorted(self._folders.items(), key=lambda kv: -kv[1])[:FOLDER_CAP // 2]
                    self._folders = dict(keep)
                    self._folders_cut = True
        if out:
            self._write_rows(out)

    def _write_rows(self, out) -> None:
        with self._wlock:
            if self._list_err:
                return
            try:
                if self._list_fh is None:
                    self._list_fh = open(os.path.join(self.dir, "list.jsonl"), "a", encoding="ascii")
                for r in out:
                    self._list_fh.write(json.dumps(r, ensure_ascii=True, separators=(",", ":")) + "\n")
                self._list_fh.flush()
            except OSError as e:
                self._list_err = _oserr(e)

    def _tick(self) -> None:
        last_n, last_t = 0, time.monotonic()
        while not self._done.wait(SAVE_SECS):
            now = time.monotonic()
            cur = self.n[C_CHK]
            if self.state == "running" and now > last_t:
                self.speed = (cur - last_n) / (now - last_t)
            elif self.state != "running":
                self.speed = 0.0
            last_n, last_t = cur, now
            try:
                self.save()
            except OSError:
                pass

    def _top_folders(self, count_files) -> list:
        with self._lock:
            top = sorted(self._folders.items(), key=lambda kv: (-kv[1], kv[0]))[:TOP_FOLDERS]
        out = []
        for d, n in top:
            files = None
            if count_files:
                try:
                    with os.scandir(d) as it:
                        files = sum(1 for e in it if e.is_file(follow_symlinks=False))
                except OSError:
                    files = None
            out.append([d, n, files])
        return out

    def _finish(self, state) -> None:
        """끝 처리. 차례가 중요하다(2.16.1):
        ① 끝 상태(done·canceled·error)는 폴더를 세고 목록 파일을 닫은 **뒤에** 건다 — ‘끝났다’고 보이는데 폴더 수·마지막 기록이
          아직 없는 틈이 없게. 그 전까지는 하던 상태로 보이고(working 은 참) 멈춤·이어 하기는 받지 않는다.
        ② 뒷일(_on_end — 기록 정리 · 감사 기록 · 보고서 저장과 알림을 띄우기)을 부른 **뒤에** ‘끝남’(_done)을 알린다 — 그 사이에
          ‘도는 것도 없고 뒷일도 없는’ 순간이 없게(자동 업그레이드가 그 틈에 다시 시작하면 보고서와 알림을 잃었다)."""
        with self._lock:
            self._ending = True
        self.cur = ""
        try:
            top = self._top_folders(state == "done")
        except Exception:  # noqa: BLE001
            top = []
        with self._wlock:
            if self._list_fh is not None:
                try:
                    self._list_fh.close()
                except OSError:
                    pass
                self._list_fh = None
        with self._lock:
            if self.state == "running":
                self._acc += time.monotonic() - self._since
            self.top = top
            self.state = state
            self.ended = time.time()
        self.speed = 0.0
        self.save_final()
        try:
            if self._on_end is not None:
                try:
                    self._on_end(self)
                except Exception:  # noqa: BLE001 — 알림·기록 실패가 작업의 끝을 막지 않게
                    pass
        finally:
            self._done.set()

    def save_final(self) -> bool:
        """마지막 기록을 쓴다 → 썼는가. 못 쓰면(디스크가 참 등) 사유를 남긴다 — 그 점검은 메모리의 값으로 답한다(Runner.raw)."""
        if self.saved:
            return True
        if self.err and self.err.startswith(_NO_SAVE):
            self.err = None                     # 다시 써 본다(오래된 기록을 정리해 자리가 났을 수 있다) — 되면 이 사유는 남기지 않는다
        try:
            self.save(final=True)
            self.saved = True
        except OSError as e:
            self.err = self.err or ("%s — %s" % (_NO_SAVE, _oserr(e)))
        return self.saved

    # ── 기록 ──
    def public(self, full=True) -> dict:
        with self._lock:
            d = {"v": 1, "id": self.id, "root": self.root, "depth": self.depth, "sample": self.sample, "cap": self.cap,
                 "workers": self.workers, "rate": self.rate, "kinds": self.kinds, "unknown": self.unknown,
                 "exclude": self.exclude, "one_fs": self.one_fs, "state": self.state, "phase": self.phase,
                 "started": self.started, "ended": self.ended,
                 "secs": round(self._acc + (time.monotonic() - self._since if self.state == "running" else 0.0), 1),
                 "err": self.err, "ip": self.ip, "n": dict(zip(COLS, self.n)), "est": self.est,
                 "walk": dict(self.walk), "speed": round(self.speed, 1), "cur": ff.safe_text(self.cur),
                 "tools": sorted(self.tools), "noatime": list(self.noatime), "listed": dict(self._listed),
                 "list_err": self._list_err, "bugs": list(self.bugs), "folders_cut": self._folders_cut,
                 # 목록의 상한에 걸려 줄을 다 남기지 못한 판정들(수는 표가 정확하다)
                 "list_cut": [v for v in VERDICTS if v in LIST_CAPS and self.n[_VCOL[v]] > self._listed[v]]}
            d["suspect"] = sum(self.n[_VCOL[v]] for v in SUSPECT)
            if full:
                d["ext"] = dict((e, list(r)) for e, r in self.ext.items())
                d["hours"] = sorted(self._hours.items())
                top = self.top or [[p, c, None] for p, c in
                                   sorted(self._folders.items(), key=lambda kv: (-kv[1], kv[0]))[:TOP_FOLDERS]]
                d["folders"] = [[ff.safe_text(p), c, f] for p, c, f in top]
                d["folders_raw"] = [p for p, _, _ in top]
        return d

    def save(self, final=False) -> None:
        with self._slock:
            if self._final and not final:
                return
            if final:
                self._final = True
            _write_json(os.path.join(self.dir, "result.json"), self.public())


# ───────────────────────────── 기록 읽기 ─────────────────────────────

def suspects_of(res) -> int:
    n = (res or {}).get("n") or {}
    return sum(int(n.get(v) or 0) for v in SUSPECT)


def ext_rows(res) -> list:
    """결과의 확장자 표 → 화면용 줄(의심 많은 순 · 암호문처럼 보임 많은 순 · 점검한 수 많은 순)."""
    out = []
    for e, r in ((res or {}).get("ext") or {}).items():
        if not isinstance(r, list) or len(r) < NCOL:
            continue
        row = dict(zip(COLS, r))
        sus = row["enc"] + row["mis"] + row["dmg"]
        rule = RULES.get(e)
        row.update(ext=e, label=findext.label(e), kind=findext.kind_of(e), suspect=sus,
                   rule=[FMT_LABEL.get(f, f) for f in rule] if rule else None,
                   rate=(float(sus) / row["checked"]) if row["checked"] else 0.0)
        out.append(row)
    out.sort(key=lambda x: (-x["suspect"], -x["scr"], -x["checked"], -x["seen"], x["ext"]))
    return out


def diff(res, prev) -> dict:
    """지난번(prev)보다 → {"delta": 의심 수의 차, "same": 같은 방식인가, "up": [[확장자, 늘어난 수]…앞 5]}."""
    if not prev:
        return {"first": True}
    up = []
    pe = prev.get("ext") or {}
    for e, r in (res.get("ext") or {}).items():
        a = sum(r[_VCOL[v]] for v in SUSPECT)
        p = pe.get(e)
        b = sum(p[_VCOL[v]] for v in SUSPECT) if isinstance(p, list) and len(p) >= NCOL else 0
        if a > b:
            up.append([e, a - b])
    up.sort(key=lambda x: (-x[1], x[0]))
    return {"first": False, "delta": suspects_of(res) - suspects_of(prev), "prev": prev.get("id"),
            "same": all(res.get(k) == prev.get(k) for k in ("depth", "sample", "kinds", "unknown")), "up": up[:5]}


class Runner:
    """내용 점검을 돌리고 기록을 읽는다 — 한 번에 하나만 돈다. 기록은 base/<번호>/ 에 파일로 남는다."""

    def __init__(self, base, audit=None, on_end=None, keep=KEEP_RUNS) -> None:
        self.base = base
        self._audit = audit or (lambda action, ok, detail="", ip="": None)
        self._on_end = on_end
        self._keep = keep
        self._unsaved = {}              # 마지막 기록을 디스크에 쓰지 못한 점검 → 그 기록(메모리) — 다시 켜기 전까지 이것으로 답한다(2.16.1)
        self._lock = threading.Lock()
        self._job = None
        self._cache = {}
        self._recover()

    def _recover(self) -> None:
        """지난 실행에서 돌다 만 기록을 ‘중단됨’으로 고친다(서버가 다시 떴다)."""
        for rid in self._ids():
            p = os.path.join(self.base, rid, "result.json")
            r = _read_json(p)
            if r and r.get("state") in ("running", "paused"):
                r["state"] = "interrupted"
                r["ended"] = r.get("ended") or os.path.getmtime(p)
                r["speed"] = 0
                r["cur"] = ""
                try:
                    _write_json(p, r)
                except OSError:
                    pass

    def _ids(self) -> list:
        try:
            return sorted((x for x in os.listdir(self.base) if ID_RE.match(x)), reverse=True)
        except OSError:
            return []

    def active(self):
        """돌고 있거나 멈춰 있는 작업(없으면 None)."""
        j = self._job
        return j if j is not None and j.alive() else None

    def working(self) -> bool:
        """지금 파일을 읽고 있는가(멈춤은 아니다) — 자동 업그레이드를 미룰지 볼 때."""
        j = self._job
        return j is not None and j.working()

    def start(self, **kw) -> dict:
        ip = kw.get("ip", "")
        with self._lock:
            j = self.active()
            if j is not None:
                return {"ok": False, "_status": 409, "reason": "이미 내용 점검이 돌고 있습니다(%s) — 끝나거나 그만둔 뒤에 "
                                                              "시작하세요." % j.root}
            try:
                os.makedirs(self.base, exist_ok=True)
                free = shutil.disk_usage(self.base).free
            except OSError as e:
                return {"ok": False, "_status": 500, "reason": "기록을 둘 폴더를 쓸 수 없습니다 — %s" % _oserr(e)}
            if free < MIN_FREE:
                return {"ok": False, "_status": 507, "reason": "기록을 둘 곳의 빈 공간이 부족합니다(%d MiB 남음)."
                                                              % (free >> 20)}
            job = Job(self.base, on_end=self._ended, **kw)
            try:
                job.start()
            except OSError as e:
                return {"ok": False, "_status": 500, "reason": "기록을 적지 못했습니다 — %s" % _oserr(e)}
            self._job = job
        self._audit("content_check_start", True, "%s depth=%s sample=%s" % (job.root, job.depth, job.sample or "all"), ip)
        return {"ok": True, "id": job.id}

    def op(self, name, run_id=None, ip="") -> dict:
        j = self.active()
        if j is None or (run_id and run_id != j.id):
            return {"ok": False, "_status": 409, "reason": "돌고 있는 내용 점검이 없습니다."}
        if name == "pause":
            ok = j.pause()
        elif name == "resume":
            ok = j.resume()
        elif name == "cancel":
            j.cancel()
            self._audit("content_check_cancel", True, j.root, ip)
            return {"ok": True, "state": "canceling"}
        else:
            return {"ok": False, "_status": 404, "reason": "unknown_endpoint"}
        self._audit("content_check_" + name, ok, j.root, ip)
        return {"ok": True, "state": j.state} if ok else {"ok": False, "_status": 409,
                                                          "reason": "지금 상태(%s)에서는 할 수 없습니다." % j.state}

    def stop_all(self, timeout=10.0) -> None:
        j = self._job
        if j is not None and j.alive():
            j.cancel()
            j.join(timeout)

    def _ended(self, job) -> None:
        self._prune()
        if not job.saved and not job.save_final():      # 정리로 자리가 났으면 지금 쓴다 — 그래도 안 되면 메모리의 값으로 답한다
            self._unsaved[job.id] = job.public()
            for old in sorted(self._unsaved)[:-8]:
                del self._unsaved[old]
        self._audit("content_check_end", job.state == "done",
                    "%s state=%s checked=%d suspect=%d" % (job.root, job.state, job.n[C_CHK],
                                                           sum(job.n[_VCOL[v]] for v in SUSPECT)), job.ip)
        if self._on_end is not None:
            res = self.result(job.id)
            if res:
                self._on_end(res)

    def _prune(self) -> None:
        for rid in self._ids()[self._keep:]:
            shutil.rmtree(os.path.join(self.base, rid), ignore_errors=True)

    def _load(self, rid):
        """끝난 기록을 읽는다(바뀌지 않으면 다시 읽지 않는다)."""
        p = os.path.join(self.base, rid, "result.json")
        try:
            st = os.stat(p)
        except OSError:
            return None
        key = (st.st_mtime_ns, st.st_size)
        c = self._cache.get(rid)
        if c and c[0] == key:
            return c[1]
        r = _read_json(p)
        if r is not None:
            if len(self._cache) > 200:
                self._cache.clear()
            self._cache[rid] = (key, r)
        return r

    def raw(self, rid):
        if not isinstance(rid, str) or not ID_RE.match(rid):
            return None
        j = self._job
        if j is not None and j.id == rid and j.alive():
            return j.public()
        if rid in self._unsaved:                # 디스크의 기록은 ‘도는 중’에 멈춰 있다 — 끝난 값은 여기에만 있다
            return self._unsaved[rid]
        return self._load(rid)

    def _prev(self, res):
        """같은 폴더를 점검하고 다 끝난 바로 앞 기록."""
        for rid in self._ids():
            if rid >= res.get("id", ""):
                continue
            r = self._load(rid)
            if r and r.get("root") == res.get("root") and r.get("state") == "done":
                return r
        return None

    def result(self, rid):
        """기록 하나 → 화면용(확장자 표 · 폴더 · 수정 시각 · 지난번과의 차이)."""
        r = self.raw(rid)
        if r is None:
            return None
        out = dict((k, v) for k, v in r.items() if k not in ("ext", "folders_raw"))
        out["rows"] = ext_rows(r)
        out["report"] = self.report_of(rid)            # 서버에 저절로 저장한 엑셀 보고서(없으면 None — 2.16.0)
        out["suspect"] = suspects_of(r)
        out["diff"] = diff(r, self._prev(r))
        out["depth_name"] = DEPTH_NAMES.get(r.get("depth"), r.get("depth"))
        return out

    def note_report(self, rid, info) -> None:
        """이 점검의 엑셀 보고서를 서버에 저장한 결과({"path", "bytes", "at"} 또는 {"err"})를 기록 곁에 적어 둔다.
        (끝난 기록 자체는 고치지 않는다 — 곁 파일 하나를 따로 쓴다.)"""
        if isinstance(rid, str) and ID_RE.match(rid) and os.path.isdir(os.path.join(self.base, rid)):
            _write_json(os.path.join(self.base, rid, "report.json"), info)

    def report_of(self, rid):
        if not isinstance(rid, str) or not ID_RE.match(rid):
            return None
        return _read_json(os.path.join(self.base, rid, "report.json"))

    def status(self) -> dict:
        """지금 도는 것(없으면 마지막 기록)의 요약 — 화면이 주기적으로 묻는다."""
        j = self._job
        if j is not None and j.alive():
            return {"active": True, "job": j.public(full=False)}
        ids = self._ids()
        last = self.raw(ids[0]) if ids else None
        if last is not None:
            last = dict((k, v) for k, v in last.items() if k not in ("ext", "hours", "folders", "folders_raw"))
            last["suspect"] = suspects_of(last)
        return {"active": False, "job": last}

    def runs(self, root=None, limit=30) -> list:
        """점검 기록(최신순) — 같은 폴더의 지난번보다 의심이 얼마나 늘었는지와 많이 늘어난 확장자."""
        out = []
        for rid in self._ids():
            r = self.raw(rid)
            if r is None or (root and r.get("root") != root):
                continue
            n = r.get("n") or {}
            out.append({"id": rid, "root": r.get("root"), "started": r.get("started"), "ended": r.get("ended"),
                        "secs": r.get("secs"), "state": r.get("state"), "depth": r.get("depth"),
                        "depth_name": DEPTH_NAMES.get(r.get("depth"), r.get("depth")), "sample": r.get("sample"),
                        "seen": n.get("seen", 0), "checked": n.get("checked", 0), "suspect": suspects_of(r),
                        "lock": n.get("lock", 0), "scr": n.get("scr", 0), "unread": n.get("unread", 0),
                        "diff": diff(r, self._prev(r)) if r.get("state") == "done" else None})
            if len(out) >= limit:
                break
        return out

    def summary(self) -> dict:
        """포탈에 보낼 것 — 마지막으로 다 끝난 점검의 수만(경로·파일 이름은 보내지 않는다)."""
        for rid in self._ids():
            r = self.raw(rid)
            if r and r.get("state") == "done":
                n = r.get("n") or {}
                return {"at": r.get("ended"), "depth": r.get("depth"), "sample": r.get("sample"),
                        "checked": int(n.get("checked") or 0), "suspect": suspects_of(r),
                        "enc": int(n.get("enc") or 0), "mis": int(n.get("mis") or 0), "dmg": int(n.get("dmg") or 0),
                        "lock": int(n.get("lock") or 0), "running": self.active() is not None}
        return {"running": self.active() is not None} if self.active() is not None else {}

    def delete(self, rid, ip="") -> dict:
        if not isinstance(rid, str) or not ID_RE.match(rid):
            return {"ok": False, "_status": 400, "reason": "기록 번호가 올바르지 않습니다."}
        j = self._job
        if j is not None and j.id == rid and j.alive():
            return {"ok": False, "_status": 409, "reason": "돌고 있는 점검의 기록은 지울 수 없습니다 — 먼저 그만두세요."}
        p = os.path.join(self.base, rid)
        if not os.path.isdir(p):
            return {"ok": False, "_status": 404, "reason": "그 기록이 없습니다."}
        shutil.rmtree(p, ignore_errors=True)
        self._cache.pop(rid, None)
        self._unsaved.pop(rid, None)
        self._audit("content_check_delete", True, rid, ip)
        return {"ok": True}

    def _iter_list(self, rid, verdict=None, ext=None, under=None):
        if not isinstance(rid, str) or not ID_RE.match(rid):
            return
        want = None
        if verdict == "suspect":
            want = SUSPECT
        elif verdict:
            want = (verdict,)
        pref = (under.rstrip("/") + "/") if under else None
        try:
            fh = open(os.path.join(self.base, rid, "list.jsonl"), encoding="ascii")
        except OSError:
            return
        with fh:
            for line in fh:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue                                   # 쓰는 도중의 마지막 줄
                if want and r.get("v") not in want:
                    continue
                if ext is not None and r.get("e") != ext:
                    continue
                if pref and not str(r.get("p", "")).startswith(pref):
                    continue
                yield r

    def files(self, rid, verdict=None, ext=None, under=None, offset=0, limit=100) -> dict:
        """의심 파일 목록의 한 쪽 — 판정·확장자·폴더로 좁힌다."""
        rows = []
        total = 0
        for r in self._iter_list(rid, verdict, ext, under):
            if offset <= total < offset + limit:
                rows.append({"v": r.get("v"), "ext": r.get("e"), "size": r.get("s"), "mtime": r.get("m"),
                             "path": ff.safe_text(str(r.get("p", ""))), "why": r.get("w") or ""})
            total += 1
        return {"total": total, "offset": offset, "rows": rows}

    def iter_csv(self, rid, verdict=None, ext=None, under=None):
        """의심 파일 목록을 CSV 줄로(내려받기) — 메모리에 다 올리지 않는다."""
        yield "﻿판정,확장자,크기(바이트),수정한 때,경로,까닭\r\n"
        for r in self._iter_list(rid, verdict, ext, under):
            size = r.get("s")
            yield ",".join(ff.csv_cell(x) for x in (
                VERDICT_NAMES.get(r.get("v"), r.get("v")), findext.label(r.get("e") or ""),
                size if isinstance(size, int) and size >= 0 else "",        # 열지 못해 크기를 모르는 파일은 빈 칸
                ff.when_text(r.get("m")), r.get("p", ""), r.get("w") or "")) + "\r\n"


# ───────────────────────────── 명령줄(check) ─────────────────────────────

def _size_arg(s) -> int:
    """'4G' · '500M' · '0'(상한 없음) → 바이트."""
    t = str(s).strip().lower().rstrip("b").rstrip("i")
    mul = 1
    if t[-1:] in ("k", "m", "g", "t"):
        mul = 1 << {"k": 10, "m": 20, "g": 30, "t": 40}[t[-1]]
        t = t[:-1]
    v = float(t)
    if not 0 <= v < float(1 << 50):             # 음수 · inf · nan · 터무니없이 큰 값
        raise ValueError(s)
    return int(v * mul)


def add_arguments(p) -> None:
    p.add_argument("path", help="점검할 폴더(하위 폴더를 모두 본다)")
    p.add_argument("--depth", choices=DEPTHS, default=QUICK,
                   help="quick: 앞 4KB만 · spread: 앞·가운데·끝과 구조 · deep: 압축을 끝까지 풀어 봄(기본 quick)")
    p.add_argument("--sample", type=int, default=0, metavar="N", help="확장자마다 N개만 무작위로(기본 0 = 전부)")
    p.add_argument("--cap", type=_size_arg, default=DEFAULT_CAP, metavar="크기",
                   help="이보다 큰 압축은 끝까지 풀지 않는다(예: 4G · 500M · 0 = 상한 없음, 기본 4G)")
    p.add_argument("--workers", "-j", type=int, default=DEFAULT_WORKERS, help="동시 작업 수(기본 %d)" % DEFAULT_WORKERS)
    p.add_argument("--rate", type=int, default=0, metavar="N", help="1초에 점검할 파일 수 상한(기본 0 = 제한 없음)")
    p.add_argument("--no-unknown", action="store_true", help="규칙이 없는 확장자는 내용을 보지 않는다")
    p.add_argument("--exclude", action="append", default=[], metavar="규칙",
                   help="건너뛸 폴더(절대 경로 · 이름 · 패턴 — 스캔의 제외 규칙과 같은 꼴). 여러 번 쓸 수 있다")
    p.add_argument("--one-file-system", "-x", action="store_true", help="다른 파일 시스템으로 넘어가지 않는다")
    p.add_argument("--list", metavar="파일.csv", help="의심 파일 목록을 이 CSV 로 쓴다")
    p.add_argument("--all-verdicts", action="store_true", help="--list 에 암호 걸림·못 읽음·암호문처럼 보임도 넣는다")
    p.add_argument("--xlsx", metavar="파일.xlsx",
                   help="엑셀 보고서를 이 파일로 쓴다(요약 · 확장자별 · 의심 파일 · 폴더별 · 까닭별 · 수정 시각 · 판정 규칙)")
    # (--json 은 다른 명령에서 ‘표준출력에 JSON 만’이라는 뜻의 스위치라 이름을 달리한다)
    p.add_argument("--save-json", metavar="파일.json", help="확장자별 결과를 이 JSON 파일로 쓴다")
    p.add_argument("--quiet", "-q", action="store_true", help="진행 줄을 찍지 않는다")


def cli_main(args) -> int:
    """폴더 하나를 점검하고 확장자별 표를 찍는다. 끝 코드: 0 의심 없음 · 1 의심 있음 · 2 오류."""
    import sys
    import tempfile
    root = os.path.abspath(args.path)
    if not os.path.isdir(root):
        sys.stderr.write("폴더가 아니거나 열 수 없습니다: %s\n" % root)
        return 2
    if not 1 <= args.workers <= MAX_WORKERS or args.sample < 0 or args.rate < 0:
        sys.stderr.write("--workers 는 1~%d, --sample·--rate 는 0 이상이어야 합니다.\n" % MAX_WORKERS)
        return 2
    why = refuse_root(root)
    if why:
        sys.stderr.write(why + "\n")
        return 2
    for out_path in (args.list, args.save_json, args.xlsx):  # 다 돌고 나서 못 쓰는 일이 없게 먼저 본다(빈 파일은 남기지 않는다)
        if out_path:
            where = os.path.dirname(os.path.abspath(out_path))
            if os.path.isdir(out_path) or not os.path.isdir(where) or not os.access(
                    out_path if os.path.exists(out_path) else where, os.W_OK):
                sys.stderr.write("쓸 수 없습니다: %s\n" % out_path)
                return 2
    base = tempfile.mkdtemp(prefix="iu_check_")
    try:
        runner = Runner(base)
        rules = excludesmod.for_root(args.exclude, root) + list(NEVER)
        res = runner.start(root=root, depth=args.depth, sample=args.sample, cap=args.cap, workers=args.workers,
                           rate=args.rate, unknown=not args.no_unknown, exclude=rules, one_fs=args.one_file_system)
        if not res.get("ok"):
            sys.stderr.write((res.get("reason") or "시작하지 못했습니다.") + "\n")
            return 2
        job = runner.active()
        try:
            while job is not None and not job.join(2.0):
                if not args.quiet:
                    sys.stderr.write("\r%s 본 파일 %s · 점검함 %s · 의심 %s · 1초에 %s개   " % (
                        "세는 중" if job.phase == "count" else "점검 중", "{:,}".format(job.est or 0 if job.phase == "count"
                                                                                       else job.n[C_SEEN]),
                        "{:,}".format(job.n[C_CHK]), "{:,}".format(sum(job.n[_VCOL[v]] for v in SUSPECT)),
                        "{:,}".format(int(job.speed))))
                    sys.stderr.flush()
        except KeyboardInterrupt:
            runner.stop_all(30.0)
        if not args.quiet:
            sys.stderr.write("\r" + " " * 78 + "\r")
        r = runner.result(res["id"])
        n = r["n"]
        out = sys.stdout.write
        out("내용 점검: %s\n방식: %s · %s   상태: %s   걸린 시간: %.1f초\n" % (
            root, DEPTH_NAMES[r["depth"]], ("확장자마다 %d개" % r["sample"]) if r["sample"] else "전부", r["state"], r["secs"]))
        out("본 파일 {:,} · 점검함 {:,} · 의심 {:,}(암호화 의심 {:,} · 내용 불일치 {:,} · 손상 {:,}) · 암호 걸림 {:,} · "
            "못 읽음 {:,} · 암호문처럼 보임 {:,} · 빈 파일 {:,}\n".format(
                n["seen"], n["checked"], r["suspect"], n["enc"], n["mis"], n["dmg"], n["lock"], n["unread"], n["scr"],
                n["empty"]))
        rows = [x for x in r["rows"] if x["suspect"] or x["lock"] or x["scr"] or x["unread"]]
        if rows:
            out("\n%-14s %9s %9s %9s %7s %7s %7s %7s %7s %7s %7s\n" % (
                "ext", "seen", "checked", "ok", "enc", "mis", "dmg", "lock", "unread", "scr", "rate"))
            for x in rows[:60]:
                out("%-14s %9d %9d %9d %7d %7d %7d %7d %7d %7d %6.1f%%\n" % (
                    (("." + x["ext"]) if x["ext"] not in ("", "#", "*") else {"": "(none)", "#": "(digits)", "*": "(rest)"}[
                        x["ext"]])[:14], x["seen"], x["checked"], x["ok"], x["enc"], x["mis"], x["dmg"], x["lock"],
                    x["unread"], x["scr"], 100.0 * x["rate"]))
            if len(rows) > 60:
                out("… 그 밖 %d종\n" % (len(rows) - 60))
        if r["folders"]:
            out("\n의심 파일이 몰린 폴더:\n")
            for p, c, f in r["folders"][:10]:
                out("  %7d  %s\n" % (c, p))
        try:
            if args.list:
                with open(args.list, "w", encoding="utf-8", newline="") as fh:
                    for line in runner.iter_csv(res["id"], None if args.all_verdicts else "suspect"):
                        fh.write(line)
                out("\n목록: %s\n" % args.list)
            if args.save_json:
                _write_json(args.save_json, r)
                out("결과: %s\n" % args.save_json)
            if args.xlsx:
                from . import checkxlsx                    # (여기서 불러온다 — checkxlsx 가 이 모듈을 쓴다)
                part = args.xlsx + ".part"                  # 다 쓴 뒤에 바꿔 놓는다(만들다 실패해도 반쪽 파일이 남지 않게)
                try:
                    with open(part, "wb") as fh:
                        checkxlsx.build(runner, res["id"], fh)
                    os.replace(part, args.xlsx)
                finally:
                    if os.path.exists(part):
                        os.remove(part)
                out("엑셀 보고서: %s\n" % args.xlsx)
        except OSError as e:
            sys.stderr.write("결과를 쓰지 못했습니다 — %s\n" % _oserr(e))
            return 2
        if r.get("err"):
            sys.stderr.write("오류: %s\n" % r["err"])
        return 2 if r["state"] == "error" else (1 if r["suspect"] else 0)
    finally:
        shutil.rmtree(base, ignore_errors=True)
