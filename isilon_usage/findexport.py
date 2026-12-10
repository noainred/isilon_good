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
"""

import os
import time

from . import findfiles as ff
from . import finddelete as fdel

FORMATS = ("csv", "paths", "paths0", "sh")
SUFFIX = {"csv": ".csv", "paths": "_paths.txt", "paths0": "_paths0.txt", "sh": "_rm.sh"}
CTYPE = {"csv": "text/csv; charset=utf-8", "paths": "text/plain; charset=utf-8",
         "paths0": "application/octet-stream", "sh": "text/x-shellscript; charset=utf-8"}
RM = {"f": b"rm -f", "rf": b"rm -rf"}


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


def iter_csv(found_dir: str, root: str, path: str, pidx=None, *, todo=False, files_only=False, prefix=None):
    """표(CSV, 엑셀에서 열림) — 경로·크기·수정한 날·소유자·찾는 이름·종류·지우기 결과. 문자열을 차례로.
    기간 조건의 기준이 생성·변경 시각이면 그 시각 칸을 끝에 하나 더 둔다(2.5.0 — 앞의 칸 순서는 그대로)."""
    spec = ff.read_spec(found_dir) or {"patterns": []}
    pats = spec["patterns"]
    xname = ff.extra_name(spec)
    kinds = {"f": "파일", "l": "링크", "o": "기타"}
    yield "﻿경로,크기(바이트),수정한 날,소유자(uid),찾는 이름,종류,지우기 결과" + (("," + xname) if xname else "") + "\r\n"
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
        if size >= 262144:
            yield b"".join(buf)
            buf, size = [], 0
    if fmt == "sh":
        buf.append(_comment("끝 — 명령 %d줄%s" % (n, (" · 나타낼 수 없어 뺀 경로 %d개" % skipped) if skipped else "")))
    if buf:
        yield b"".join(buf)
    if info is not None:
        info.update(lines=n, skipped=skipped)
