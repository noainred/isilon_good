"""찾은 목록 내려받기(2.2.0) — 여러 형식: 표(CSV) · 경로 목록(줄마다 하나 / NUL 구분) · 지우기 스크립트(rm).

사용자 요청: "찾은 파일을 export 하는 기능 추가, export 할때 앞에 rm -rf 를 붙여서 export 할지, path 를 export 할지
다양한 옵션의 export 기능 추가".

경로·스크립트는 **바이트 그대로** 내보낸다(UTF-8 이 아닌 이름도 원래 바이트로). 화면용으로 바꾼 글자(�)를 쓰면 그 경로로
파일을 찾지 못하거나, 다른 파일을 가리킬 수 있다.

지우기 스크립트는 이 프로그램의 '지우기'(finddelete)와 다르다 — 지우기 직전에 크기·수정 시각·소유자를 다시 확인하지 않고,
경로의 폴더가 링크로 바뀌었는지도 보지 않는다. 스캔 때의 목록을 그대로 명령으로 바꾼 것이다. 그래서 기본값을 보수적으로 둔다:
  · 명령은 ``rm -f`` 가 기본. ``rm -rf`` 도 고를 수 있지만, 그 사이 같은 이름이 폴더로 바뀌었으면 폴더 전체를 지운다
  · '일반 파일일 때만' 검사(기본 켬): ``[ -f P ] && [ ! -h P ] && rm …`` — 폴더·링크로 바뀐 이름은 건너뛴다(rm -rf 여도)
  · 줄마다 작은따옴표로 감싼다(``'`` 는 ``'\\''``) — 공백·``!``·``$``·``*``·줄바꿈이 든 이름도 그 이름 그대로, ``--`` 로
    ``-`` 로 시작하는 이름도 옵션으로 읽히지 않는다
  · 기본으로 '이미 끝난 줄'(지움·이미 없음·달라짐·경로 바뀜)과 링크·특수 파일은 뺀다 — 지우기 기능과 같은 규칙(RETRY)

경로 앞부분 바꾸기(prefix): 이 엣지가 마운트한 경로(예: /mnt/nas01/projects)를 다른 곳에서 보는 경로(예: 클러스터의
/ifs/data/projects)로 바꿔 내보낸다 — 스크립트를 다른 서버에서 돌릴 때.

압축해서 내려받기(2.8.0 — 사용자 요청 "검출 결과 파일 다운로드 할때 압축해서 다운로드 하는 기능 추가"): 위 형식 어느 것이든
만들면서 바로 압축해 보낸다(디스크에 임시 파일을 만들지 않고, 메모리에 다 올리지도 않는다).
  · zip — 윈도우·맥에서 흔히 쓰는 형식. 안의 파일 하나를 1GiB(압축 전) 아래로 두고, 넘으면 _2, _3 … 으로 이어 담는다:
    크기를 미리 알 수 없는 흐름에서 파일 하나가 4GiB 를 넘으려면 ZIP64 를 처음부터 켜야 하는데, 그러면 작은 목록까지
    오래된 압축 프로그램이 못 여는 형식이 된다. 나눠 담으면 어떤 크기든 보통 형식으로 남는다
  · gz — 크기와 상관없이 한 줄기(풀면 파일 하나). 리눅스의 gunzip·zcat 용
  · 끝까지 만들지 못하면(오류·연결 끊김) 끝 기록을 보내지 않는다 — 받은 파일은 열 때 오류가 난다(일부만 든 것을 온전한
    것으로 알지 않게. 압축하지 않은 내려받기는 끊긴 것을 구분할 수 없다)

내려받기와 서버에 저장(2.9.0 — findsave)은 같은 준비 함수(plan · plan_deleted)를 쓴다: 인자 검사·거절 사유·파일 이름·내용이
한 곳에서 정해지므로 두 길의 결과가 어긋나지 않는다.
"""

import gzip
import os
import time
import zipfile

from . import findfiles as ff
from . import finddelete as fdel

FORMATS = ("csv", "paths", "paths0", "sh")
SUFFIX = {"csv": ".csv", "paths": "_paths.txt", "paths0": "_paths0.txt", "sh": "_rm.sh"}
CTYPE = {"csv": "text/csv; charset=utf-8", "paths": "text/plain; charset=utf-8",
         "paths0": "application/octet-stream", "sh": "text/x-shellscript; charset=utf-8"}
RM = {"f": b"rm -f", "rf": b"rm -rf"}
# 압축해서 내려받기(2.8.0)
PACKS = ("zip", "gz")
PACK_SUFFIX = {"zip": ".zip", "gz": ".gz"}
PACK_CTYPE = {"zip": "application/zip", "gz": "application/gzip"}
PACK_WHY = "compress 는 zip 또는 gz 여야 합니다(비우면 압축하지 않습니다)."
ZIP_PART_BYTES = 1 << 30        # ZIP 안의 파일 하나가 담는 크기(압축 전) — 넘으면 다음 파일(_2, _3 …)로 이어 담는다
CHUNK_BYTES = 262144            # 줄을 모아 한 번에 내보내는 크기
GZIP_LEVEL = 6                  # ZIP(zlib 기본 6)과 같은 수준 — gzip 모듈의 기본은 9 라서 더 느리고 크기는 거의 같다(측정)


def check_prefix(p):
    """경로 앞부분 바꾸기 값 → (정리한 값 또는 None, 오류 글 또는 None). 비어 있으면 바꾸지 않는다."""
    if p is None or p == "":
        return None, None
    if not isinstance(p, str) or not p.startswith("/") or any(c in p for c in "\0\n\r"):
        return None, "바꿀 경로는 / 로 시작하는 절대 경로여야 합니다(줄바꿈 없이)."
    if any(c in (".", "..") for c in p.split("/")):
        return None, "바꿀 경로에 . 이나 .. 은 쓸 수 없습니다."
    return (p.rstrip("/") or "/"), None


def _swap(full: str, root: str, prefix) -> str:
    """스캔 경로 root 로 시작하는 경로의 앞부분을 prefix 로 바꾼다(아니면 그대로)."""
    if prefix is None:
        return full
    r = root.rstrip("/")
    if full == r or full.startswith(r + "/"):
        rest = full[len(r):]
        return (prefix.rstrip("/") + rest) if rest else prefix
    return full


def _q(b: bytes) -> bytes:
    """sh 작은따옴표 감싸기 — 안에서는 어떤 글자도 특별하지 않다(작은따옴표만 끊어서 넣는다)."""
    return b"'" + b.replace(b"'", b"'\\''") + b"'"


def _comment(text: str) -> bytes:
    """스크립트 머리말 한 줄 — 줄바꿈이 섞여 명령이 되지 않게 바꾼다."""
    t = ff.safe_text(text).replace("\r", "?").replace("\n", "?")
    return ("# " + t + "\n").encode("utf-8", "replace")


def iter_items(found_dir: str, path: str, pidx=None, todo: bool = True, files_only: bool = True, extra: bool = False):
    """내보낼 항목 → (폴더, 이름, 크기, 수정 시각, uid, 찾는 이름 번호, 종류, 지우기 결과 코드).
    extra 면 끝에 둘째 시각(생성·변경 시각 — 기간 조건의 기준에 따라, 없으면 None)을 하나 더 붙인다."""
    cur = None
    st = b""
    for row in ff.iter_found(found_dir, path, pidx, extra=extra):
        f, i, d, name, size, mtime, uid, pi, typ = row[:9]
        if f != cur:
            cur = f
            st = fdel.read_status(found_dir, f)
        code = st[i] if i < len(st) else 0
        if files_only and typ != "f":
            continue
        if todo and code not in fdel.RETRY:
            continue
        if extra:
            yield d, name, size, mtime, uid, pi, typ, code, row[9]
        else:
            yield d, name, size, mtime, uid, pi, typ, code


def csv_head(spec) -> str:
    """표(CSV)의 머리줄 — 기간 조건의 기준이 생성·변경 시각이면 그 시각 칸이 끝에 하나 더 있다."""
    xname = ff.extra_name(spec)
    return "﻿경로,크기(바이트),수정한 날,소유자(uid),찾는 이름,종류,지우기 결과" + (("," + xname) if xname else "") + "\r\n"


def iter_csv(found_dir: str, root: str, path: str, pidx=None, *, todo=False, files_only=False, prefix=None):
    """표(CSV, 엑셀에서 열림) — 경로·크기·수정한 날·소유자·찾는 이름·종류·지우기 결과. 문자열을 차례로.
    기간 조건의 기준이 생성·변경 시각이면 그 시각 칸을 끝에 하나 더 둔다(2.5.0 — 앞의 칸 순서는 그대로)."""
    spec = ff.read_spec(found_dir) or {"patterns": []}
    pats = spec["patterns"]
    xname = ff.extra_name(spec)
    kinds = {"f": "파일", "l": "링크", "o": "기타"}
    yield csv_head(spec)
    for d, nm, size, mt, uid, pi, typ, code, xt in iter_items(found_dir, path, pidx, todo, files_only, extra=True):
        cells = [ff.csv_cell(_swap(ff._join(d, nm), root, prefix)), str(size), ff.when_text(mt), str(uid),
                 ff.csv_cell(ff.pattern_label(pats[pi]) if isinstance(pi, int) and 0 <= pi < len(pats) else ""),
                 kinds.get(typ, str(typ)), fdel.CODE_KO.get(code, "") if code else ""]
        if xname:
            cells.append(ff.when_text(xt) if xt else "")
        yield ",".join(cells) + "\r\n"


def iter_bytes(found_dir: str, root: str, path: str, pidx=None, *, fmt: str = "paths", todo=True, files_only=True,
               prefix=None, rm: str = "f", guard: bool = True, title: str = "", info=None):
    """경로 목록·지우기 스크립트 — 바이트 조각을 차례로(메모리에 다 올리지 않는다).
    info(사전)를 주면 끝에 {"lines": 낸 줄 수, "skipped": 나타낼 수 없어 뺀 줄 수} 를 채운다.
    paths(줄마다 하나)는 줄바꿈이 든 경로를 나타낼 수 없어 뺀다 — 그런 이름은 paths0(NUL 구분)이나 sh 로."""
    if fmt not in ("paths", "paths0", "sh"):
        raise ValueError("fmt")
    cmd = RM.get(rm)
    if cmd is None:
        raise ValueError("rm")
    n = skipped = 0
    buf: list = []
    size = 0
    if fmt == "sh":
        head = [b"#!/bin/sh\n",
                _comment("isilon_usage — 찾은 파일 지우기 스크립트. %s" % title),
                _comment("만든 때 %s · 명령 %s · 검사: %s" % (
                    time.strftime("%Y-%m-%d %H:%M:%S"), cmd.decode(),
                    "일반 파일일 때만(폴더·링크로 바뀐 이름은 건너뜀)" if guard else "없음(목록의 경로를 그대로 지움)")),
                _comment("범위: %s%s" % (path, (" · 경로 앞부분 %s → %s" % (root, prefix)) if prefix else "")),
                _comment("주의: 실행하면 되살릴 수 없습니다. 스캔 때의 목록이라 그 뒤에 바뀐 파일(크기·수정 시각·소유자)을"),
                _comment("      구분하지 못합니다 — 이 프로그램의 ‘지우기’는 파일마다 다시 확인하고 결과를 남깁니다."),
                _comment("먼저 내용을 확인한 뒤 실행하세요:  sh <이 파일>")]
        if cmd == RM["rf"]:
            head.append(_comment("rm -rf: 그 사이 같은 이름이 폴더로 바뀌었으면 폴더 전체를 지웁니다"
                                 + ("(검사가 켜져 있어 그런 이름은 건너뜁니다)." if guard else " — 검사가 꺼져 있습니다.")))
        yield b"".join(head)
    for d, nm, _size, _mt, _uid, _pi, _typ, _code in iter_items(found_dir, path, pidx, todo, files_only):
        if not (isinstance(d, str) and isinstance(nm, str)):
            skipped += 1
            continue
        full = _swap(ff._join(d, nm), root, prefix)
        try:
            b = os.fsencode(full)
        except (UnicodeError, TypeError, ValueError):
            skipped += 1
            continue
        if b"\0" in b:
            skipped += 1
            continue
        if fmt == "paths":
            if b"\n" in b or b"\r" in b:
                skipped += 1
                continue
            line = b + b"\n"
        elif fmt == "paths0":
            line = b + b"\0"
        else:
            q = _q(b)
            line = ((b"[ -f " + q + b" ] && [ ! -h " + q + b" ] && ") if guard else b"") + cmd + b" -- " + q + b"\n"
        n += 1
        buf.append(line)
        size += len(line)
        if size >= CHUNK_BYTES:
            yield b"".join(buf)
            buf, size = [], 0
    if fmt == "sh":
        buf.append(_comment("끝 — 명령 %d줄%s" % (n, (" · 나타낼 수 없어 뺀 경로 %d개" % skipped) if skipped else "")))
    if buf:
        yield b"".join(buf)
    if info is not None:
        info.update(lines=n, skipped=skipped)


# ---------------------------------------------------------------- 압축해서 내려받기(2.8.0)

def csv_chunks(lines):
    """CSV 줄(문자열)을 모아 바이트 조각으로 — 줄마다 쓰지 않고 약 256KB 씩. 조각의 경계는 늘 줄의 경계다."""
    buf, size = [], 0
    for line in lines:
        buf.append(line)
        size += len(line)
        if size >= CHUNK_BYTES:
            yield "".join(buf).encode("utf-8")
            buf, size = [], 0
    if buf:
        yield "".join(buf).encode("utf-8")


def part_head(fmt: str, found_dir: str, title: str = "") -> bytes:
    """ZIP 안에서 이어 담는 파일(_2, _3 …)의 첫머리 — 그 파일만 열어도 쓸 수 있게(표의 머리줄 · 스크립트의 첫 줄)."""
    if fmt == "csv":
        return csv_head(ff.read_spec(found_dir) or {"patterns": []}).encode("utf-8")
    if fmt == "sh":
        return b"".join((b"#!/bin/sh\n",
                         _comment("isilon_usage — 찾은 파일 지우기 스크립트(이어지는 부분). %s" % title),
                         _comment("목록이 커서 여러 파일로 나눠 담았습니다 — 이름의 번호 순서대로 모두 실행해야 목록 전체입니다.")))
    return b""


def part_name(name: str, k: int) -> str:
    """ZIP 안에서 이어 담는 파일의 이름: found_scan1.csv → found_scan1_2.csv(k = 2 부터)."""
    if k <= 1:
        return name
    stem, dot, ext = name.rpartition(".")
    return ("%s_%d.%s" % (stem, k, ext)) if dot else ("%s_%d" % (name, k))


class _Sink:
    """압축기가 쓰는 곳 — 쓴 바이트를 모아 두었다가 꺼내 간다(쓰기만 되는 흐름: 되감지 않는다)."""

    def __init__(self) -> None:
        self._buf: list = []

    def write(self, b) -> int:
        self._buf.append(bytes(b))
        return len(b)

    def flush(self) -> None:
        pass

    def take(self) -> bytes:
        out, self._buf = b"".join(self._buf), []
        return out


def pack_gzip(chunks, name: str):
    """바이트 조각들을 gzip 한 줄기로 — 압축된 조각을 차례로. 풀면 name 그대로의 파일 하나(크기 제한 없음).
    끝까지 가지 못하면(조각을 만들다 오류 · 받는 쪽이 끊음) 끝 기록을 내보내지 않는다 — 풀 때 '끝이 없다'는 오류가 난다."""
    sink = _Sink()
    gz = gzip.GzipFile(filename=name, mode="wb", fileobj=sink, compresslevel=GZIP_LEVEL, mtime=time.time())
    try:
        for b in chunks:
            if b:
                gz.write(b)
                out = sink.take()
                if out:
                    yield out
        gz.close()
        out = sink.take()
        if out:
            yield out
    finally:
        gz.close()                      # 두 번 닫아도 된다 — 끊긴 경우 끝 기록은 sink 에만 남고 내보내지 않는다


def _zip_time() -> tuple:
    """ZIP 안의 파일에 적을 시각. ZIP 은 1980~2107년만 적을 수 있어 그 안으로 맞춘다 — 시계가 맞지 않는 서버(전지가 닳아
    1970년으로 켜진 장비)에서 내려받기가 머리말을 보낸 뒤에 끊기지 않게."""
    return min(max(tuple(time.localtime()[:6]), (1980, 1, 1, 0, 0, 0)), (2107, 12, 31, 23, 59, 58))


def pack_zip(chunks, name: str, head: bytes = b"", part_bytes=None):
    """바이트 조각들을 ZIP 으로 — 압축된 조각을 차례로. 안의 파일은 name 하나이고, part_bytes(압축 전, 기본
    ZIP_PART_BYTES)를 넘으면 name_2, name_3 … 으로 이어 담는다(이어 담는 파일은 head 로 시작한다 — part_head()).

    조각의 경계는 줄(항목)의 경계여야 한다 — 파일은 조각 사이에서만 나눈다(줄이 두 파일에 걸치지 않게).
    파일 하나를 작게 두므로 ZIP64 없이 쓴다(전체가 4GiB·65,535개를 넘을 때만 끝 기록이 ZIP64 가 된다 — 어쩔 수 없다).
    끝까지 가지 못하면 끝 기록(안의 파일 목록)을 내보내지 않는다 — 받은 파일은 ZIP 으로 열리지 않는다."""
    limit = int(part_bytes if part_bytes is not None else ZIP_PART_BYTES)
    sink = _Sink()
    zf = zipfile.ZipFile(sink, "w", zipfile.ZIP_DEFLATED)
    now = _zip_time()
    k = used = 0
    member = None

    def begin(k_):
        zi = zipfile.ZipInfo(part_name(name, k_), date_time=now)
        zi.compress_type = zipfile.ZIP_DEFLATED
        zi.external_attr = 0o644 << 16
        return zf.open(zi, "w")

    try:
        for b in chunks:
            if not b:
                continue
            if member is None or (used and used + len(b) > limit):
                if member is not None:
                    member.close()
                k += 1
                member = begin(k)
                used = 0
                if k > 1 and head:
                    member.write(head)
                    used = len(head)
            member.write(b)
            used += len(b)
            out = sink.take()
            if out:
                yield out
        if member is None:              # 내용이 없다 — 빈 파일 하나를 담는다(안이 빈 ZIP 은 '잘못된 파일'로 보는 프로그램이 있다)
            member = begin(1)
        member.close()
        member = None
        zf.close()
        out = sink.take()
        if out:
            yield out
    finally:
        # 끊긴 경우 — 열린 것을 닫아 두기만 한다(끝 기록은 sink 에 남고 내보내지 않는다)
        try:
            if member is not None:
                member.close()
            zf.close()
        except Exception:  # noqa: BLE001 — 정리 중 오류가 원래 오류를 가리지 않게
            pass


def pack(chunks, name: str, how, head: bytes = b""):
    """how("zip" / "gz" / 없음)에 맞춰 → (내려받을 이름, Content-Type 또는 None(그대로), 조각들)."""
    if how == "zip":
        return name + PACK_SUFFIX["zip"], PACK_CTYPE["zip"], pack_zip(chunks, name, head)
    if how == "gz":
        return name + PACK_SUFFIX["gz"], PACK_CTYPE["gz"], pack_gzip(chunks, name)
    return name, None, chunks


# ---------------------------------------------------------------- 내보내기 준비(내려받기 · 서버에 저장이 같이 쓴다 — 2.9.0)

NO_DIR_WHY = "찾은 목록이 저장 폴더에 없습니다(%s)."


def _flag(v, default: bool) -> bool:
    v = (v or "").strip().lower()
    return default if v == "" else v in ("1", "true", "on", "yes")


def pack_arg(v):
    """compress 인자 → ("zip" / "gz" / None, 오류 글 또는 None). 비우면 압축하지 않는다."""
    v = (v or "").strip().lower()
    if v in ("", "0", "none"):
        return None, None
    if v not in PACKS:
        return None, PACK_WHY
    return v, None


def plan(scan_id: int, root: str, found_dir: str, fi: dict, sub: str, pidx, get):
    """찾은 목록 내보내기의 준비 → (계획, None) 또는 (None, (HTTP 상태, 사유)).

    get(이름) → 인자 값(글자, 없으면 ""): fmt(csv·paths·paths0·sh) · todo · files · prefix · rm(f·rf) · guard · compress(zip·gz).
      todo=1: 지우기 결과가 끝난 줄(지움·이미 없음·달라짐·경로 바뀜) 빼기 · files=1: 링크·특수 파일 빼기
      (csv 는 둘 다 기본 끔, 나머지는 기본 켬) · prefix: 경로 앞부분(스캔 경로)을 바꿔 쓰기 · guard=1: 일반 파일일 때만 지우는 검사
    계획: {"name": 파일 이름(압축 전), "ctype": 형식, "pack": "zip"/"gz"/None, "head": ZIP 안에서 이어 담는 파일의 첫머리,
           "fmt", "open": 부르면 바이트 조각을 차례로 주는 함수(부를 때마다 처음부터 — 조각의 경계는 줄의 경계)}"""
    fmt = (get("fmt") or "csv").strip()
    if fmt not in FORMATS:
        return None, (400, "fmt 는 %s 중 하나여야 합니다." % ", ".join(FORMATS))
    todo, files_only = _flag(get("todo"), fmt != "csv"), _flag(get("files"), fmt != "csv")
    prefix, perr = check_prefix(get("prefix"))
    rm = (get("rm") or "f").strip()
    if perr or rm not in RM:
        return None, (400, perr or "rm 은 f 또는 rf 여야 합니다.")
    how, perr = pack_arg(get("compress"))
    if perr:
        return None, (400, perr)
    if fi.get("count_only"):                # 목록이 없다 — 머리말만 든 빈 파일을 만들지 않고 사유를 알린다
        return None, (409, ff.COUNT_ONLY_WHY)
    if fmt == "sh" and sub == root and fi.get("period_only"):
        return None, (403, ff.BULK_ROOT_WHY)
    if not os.path.isdir(found_dir):        # 목록 폴더가 없다(지워졌거나 마운트가 풀림) — 머리말만 든 빈 파일을 만들지 않는다
        return None, (404, NO_DIR_WHY % ff.safe_text(found_dir))
    title = ""
    if fmt != "csv":                        # 스크립트의 머리말에 적는 글 — 표에는 쓰지 않는다
        pats = fi.get("patterns") or []
        title = "스캔 #%d %s%s%s" % (
            int(scan_id), root,
            (" · 이름 " + ff.pattern_label(pats[pidx])) if pidx is not None and pidx < len(pats) else "",
            (" · " + ff.period_text(fi["period"])) if fi.get("period") else "")
    guard = _flag(get("guard"), True)
    if fmt == "csv":
        def opener():
            return csv_chunks(iter_csv(found_dir, root, sub, pidx, todo=todo, files_only=files_only, prefix=prefix))
    else:
        def opener():
            return iter_bytes(found_dir, root, sub, pidx, fmt=fmt, todo=todo, files_only=files_only, prefix=prefix,
                              rm=rm, guard=guard, title=title)
    return {"name": "found_scan%d%s" % (int(scan_id), SUFFIX[fmt]), "ctype": CTYPE[fmt], "pack": how, "fmt": fmt,
            "head": part_head(fmt, found_dir, title) if how == "zip" else b"", "open": opener}, None


def plan_deleted(scan_id: int, found_dir: str, get):
    """지운 기록(줄별 결과가 있는 항목의 CSV) 내보내기의 준비 — plan() 과 같은 모양. get 에서는 compress 만 본다."""
    how, perr = pack_arg(get("compress"))
    if perr:
        return None, (400, perr)
    if not os.path.isdir(found_dir):
        return None, (404, NO_DIR_WHY % ff.safe_text(found_dir))

    def opener():
        return csv_chunks(fdel.iter_result_csv(found_dir))
    return {"name": "deleted_scan%d.csv" % int(scan_id), "ctype": CTYPE["csv"], "pack": how, "fmt": "csv",
            "head": fdel.RESULT_CSV_HEAD.encode("utf-8") if how == "zip" else b"", "open": opener}, None
