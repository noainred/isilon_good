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

줄 수로 나눠 담기(2.10.0 — 사용자 요청 "파일을 사용자가 지정한 라인 단위로 분할해서, 전체 분할된 파일을 압축해서 export"):
lines=N 이면 항목 N개마다 파일을 나누고, 나눈 파일 전부를 ZIP 하나에 담는다(내려받기·서버에 저장 모두).
  · 세는 것은 항목(표의 한 행 · 경로 하나 · 명령 한 줄)이다 — 표의 머리줄과 스크립트의 머리말·주석은 세지 않는다
  · 안의 이름은 처음부터 네 자리 번호(_0001, _0002 …) — 이름 순서가 목록의 순서다. 나눈 파일마다 그것만 열어도 쓸 수
    있게 첫머리(표의 머리줄 · 스크립트의 첫 줄)로 시작한다
  · ZIP 으로만 된다 — gzip 은 파일 하나만 담는다. 파일 수의 상한은 SPLIT_MAX_PARTS(넘을 요청은 만들기 전에 사유와 함께 거절)
  · 크기 상한(1GiB)은 그대로다 — 한 파일이 그보다 커지면 줄 수가 차기 전에 다음 번호로 넘어간다
  · 지운 기록은 나눠 담지 않는다

개수로 나눠 담기 · 노드별 지우기 스크립트(2.17.0 — 사용자 요청 "NFS 권한 문제로 마운트한 곳에서 삭제가 안 되어 아이실론에 ssh 로
들어가 직접 지운다 … 경로를 변경해서 사용자가 분할할 수량만큼 잘라서 각각의 아이실론 노드에서 실행할 수 있도록"):
parts=K 면 항목을 K 조각으로 **고르게**(조각마다 많아야 1개 차이) 나눠 ZIP 하나에 담는다.
  · 목록의 순서대로 이어진 구간으로 자른다 — 같은 폴더의 파일은 대개 같은 조각에 들어가, 한 폴더를 여러 노드가 함께 건드리는
    일이 적다. 고르게 나누려면 낼 항목의 수를 먼저 알아야 해서 목록을 두 번 읽는다(세기 → 내기)
  · 번호는 조각의 번호다(_0001 … _000K — 노드 번호와 맞춘다). 조각 하나가 1GiB(압축 전)를 넘으면 같은 번호에 _2, _3 … 을
    붙여 이어 담는다(줄 수로 나눌 때처럼 다음 번호로 밀리지 않는다)
  · 지우기 스크립트(sh)는 **조각마다 혼자 실행되는 틀**로 쓴다(node_head): 경로가 있는지 먼저 보고(경로 앞부분을 잘못 바꿨으면
    아무것도 하지 않고 끝난다) · 줄마다 d '경로' — 일반 파일일 때만 지우며 지움·이미 없음·건너뜀·지우지 못함을 센다 ·
    STOP 파일을 보면 멈춘다(공유 폴더에 두면 모든 노드가 멈춘다) · 끝에 요약 한 줄. 찍는 글은 영어(ASCII)다 — 스토리지
    콘솔의 글자 설정과 상관없이 보이게
  · ZIP 에 README.txt(순서)와 run_node.sh(이 노드의 번호에 맞는 조각을 실행)를 함께 담는다
  · lines 와 함께 쓸 수 없다 · ZIP 으로만 된다
"""

import gzip
import os
import re
import time
import zipfile

from . import findfiles as ff
from . import finddelete as fdel

FORMATS = ("csv", "paths", "paths0", "sh", "rmlist")
SUFFIX = {"csv": ".csv", "paths": "_paths.txt", "paths0": "_paths0.txt", "sh": "_rm.sh", "rmlist": "_rmlist.tsv"}
CTYPE = {"csv": "text/csv; charset=utf-8", "paths": "text/plain; charset=utf-8",
         "paths0": "application/octet-stream", "sh": "text/x-shellscript; charset=utf-8",
         "rmlist": "text/tab-separated-values; charset=utf-8"}
RMLIST_MAGIC = b"#rmlist 1"     # 콘솔 삭제 전용 목록의 첫 줄(판 번호 — 읽는 쪽 rmlist.py 가 이것으로 형식을 안다)
RM = {"f": b"rm -f", "rf": b"rm -rf"}
# 압축해서 내려받기(2.8.0)
PACKS = ("zip", "gz")
PACK_SUFFIX = {"zip": ".zip", "gz": ".gz"}
PACK_CTYPE = {"zip": "application/zip", "gz": "application/gzip"}
PACK_WHY = "compress 는 zip 또는 gz 여야 합니다(비우면 압축하지 않습니다)."
ZIP_PART_BYTES = 1 << 30        # ZIP 안의 파일 하나가 담는 크기(압축 전) — 넘으면 다음 파일(_2, _3 …)로 이어 담는다
CHUNK_BYTES = 262144            # 줄을 모아 한 번에 내보내는 크기
GZIP_LEVEL = 6                  # ZIP(zlib 기본 6)과 같은 수준 — gzip 모듈의 기본은 9 라서 더 느리고 크기는 거의 같다(측정)

# 줄 수로 나눠 담기(2.10.0) — lines=N: 항목 N개마다 파일을 나눠, 나눈 파일 전부를 ZIP 하나에 담는다(_0001, _0002 …)
SPLIT_MAX_PARTS = 9999          # 나눠 담는 파일 수의 상한 — 번호가 네 자리다. ZIP 은 안의 파일 목록을 끝까지 메모리에 둔다
SPLIT_MAX_LINES = 1000000000    # lines 로 받는 가장 큰 값
SPLIT_WHY = "lines 는 1 이상 %d 이하의 정수여야 합니다(비우면 나누지 않습니다)." % SPLIT_MAX_LINES
SPLIT_ZIP_WHY = "줄 수로 나눠 담기(lines)는 ZIP 으로만 됩니다 — compress=zip 으로 요청하세요."
SPLIT_DELETED_WHY = "지운 기록은 나눠 담지 않습니다 — lines 를 빼고 요청하세요."
# 개수로 나눠 담기(2.17.0) — parts=K: 항목을 K 조각으로 고르게 나눠 ZIP 하나에(_0001 … _000K — 조각 번호)
PARTS_WHY = "parts 는 1 이상 %d 이하의 정수여야 합니다(비우면 나누지 않습니다)." % SPLIT_MAX_PARTS
PARTS_ZIP_WHY = "개수로 나눠 담기(parts)는 ZIP 으로만 됩니다 — compress=zip 으로 요청하세요."
PARTS_BOTH_WHY = "줄 수(lines)와 개수(parts)는 함께 쓸 수 없습니다 — 하나만 적으세요."
PARTS_DELETED_WHY = "지운 기록은 나눠 담지 않습니다 — parts 를 빼고 요청하세요."
# 노드별 지우기 스크립트 — 실행 중에 보는 것들
STOP_NAME = "STOP"              # 이 이름의 파일이 스크립트 폴더에 생기면 멈춘다(공유 폴더면 모든 노드가)
NODE_STOP_EVERY = 200           # STOP 파일을 이 줄 수마다 본다
NODE_PROGRESS = 10000           # 진행 한 줄을 이 줄 수마다 찍는다
NODE_TRIP = 200                 # 하나도 지우지 못한 채 실패가 이만큼 쌓이면 멈춘다(읽기 전용 · WORM · 권한)
README_NAME = "README.txt"
# sh 로 실행하라고 적지만(#!/bin/sh), zsh 로 돌려도 같게 — 맞는 파일이 없는 * 를 오류로 보는 것 등 zsh 만의 동작을 sh 식으로 맞춘다
# (OneFS 에서 root 의 셸이 zsh 다). 다른 셸에서는 조건이 거짓이라 아무 일도 하지 않는다
ZSH_AS_SH = b'if [ -n "${ZSH_VERSION:-}" ]; then emulate sh; fi\n'
RUNNER_NAME = "run_node.sh"


class _Next(bytes):
    """나눠 담기의 경계 표시 — 조각들 사이에 끼워 '여기서 다음 파일'을 알린다(pack_zip 만 뜻을 안다).
    빈 바이트라서 뜻을 모르는 곳(그대로 보내기 · gzip)에 가도 아무것도 쓰이지 않는다."""

    __slots__ = ()


NEXT = _Next()


class TooManyParts(ValueError):
    """나눠 담는 파일이 상한을 넘었다 — 준비 단계의 검사(plan)를 지나친 드문 경우의 마지막 막이."""


def check_prefix(p):
    """경로 앞부분 바꾸기 값 → (정리한 값 또는 None, 오류 글 또는 None). 비어 있으면 바꾸지 않는다."""
    if p is None or p == "":
        return None, None
    if not isinstance(p, str) or not p.startswith("/") or any(c in p for c in "\0\n\r"):
        return None, "바꿀 경로는 / 로 시작하는 절대 경로여야 합니다(줄바꿈 없이)."
    if any(c in (".", "..") for c in p.split("/")):
        return None, "바꿀 경로에 . 이나 .. 은 쓸 수 없습니다."
    p = re.sub(r"/{2,}", "/", p)                    # 겹친 / 는 하나로(2.17.0 — 노드용 스크립트는 폴더의 실제 경로와 견준다)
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


def part_sizes(n: int, k: int) -> list:
    """항목 n개를 k 조각으로 고르게 → 조각마다의 항목 수(앞의 조각부터 하나씩 더 — 차이는 많아야 1).
    항목이 k 보다 적으면 조각도 그만큼만(빈 조각을 만들지 않는다). n = 0 이면 [0]."""
    n = max(0, int(n))
    k = max(1, min(int(k), max(1, n)))
    q, r = divmod(n, k)
    return [q + (1 if i < r else 0) for i in range(k)]


# 노드용 스크립트의 몸통 — @@이름@@ 자리를 값으로 바꿔 쓴다(% 가 많은 sh 글이라 % 서식을 쓰지 않는다).
# 차례: 값 → 요약·기록 함수 → 경로 확인 → STOP·잠금 → 앞 실행의 기록 읽기 → 줄마다 부르는 d
_NODE_BODY = r"""@@ZSH@@ROOT=@@ROOT@@
PART=@@PART@@
PARTS=@@PARTS@@
TOTAL=@@TOTAL@@
ID='@@ID@@'
NL='
'
CHECK=
if [ $# -eq 1 ] && [ "$1" = check ]; then
  CHECK=1
elif [ $# -ne 0 ]; then
  printf 'isilon_usage: unknown argument: %s - nothing was done. Run with no argument to delete, or with "check" to only count.\n' "$*" >&2
  exit 64
fi
VERB=deleted
if [ -n "$CHECK" ]; then VERB=found; fi
n=0; ok=0; was=0; gone=0; skip=0; fail=0; back=0; locked=0; last=''; bad=0; sig=
prev=0; ps=0; pe=0; rs=0; re=0; rec=0
STOP="${STOP_FILE:-$(dirname "$0")/@@STOPNAME@@}"
LOCK="$0.lock"
STATE="$0.state"
NEW="$0.state.new"
line() {
  printf 'isilon_usage part %s/%s%s: lines %s/%s %s %s already %s missing %s skipped %s failed %s\n' "$PART" "$PARTS" "$1" "$n" "$TOTAL" "$VERB" "$ok" "$was" "$gone" "$skip" "$fail"
}
flush() {
  if [ "$rs" -ne 0 ]; then
    printf '%s %s\n' "$rs" "$re" >&3
    rs=0
  fi
}
mark() {
  if [ "$rs" -ne 0 ] && [ "$n" -eq $((re + 1)) ]; then
    re=$n
  else
    flush
    rs=$n
    re=$n
  fi
}
report() {
  rc=$?
  if [ "$rec" = 1 ]; then
    flush
    if [ "$prev" = 1 ]; then
      if [ "$pe" -gt 0 ] && [ "$pe" -ge "$n" ]; then
        if [ "$ps" -lt "$n" ]; then ps=$n; fi
        printf '%s %s\n' "$ps" "$pe" >&3
      fi
      cat <&4 >&3 2>/dev/null
    fi
    exec 3>&-
    mv -f "$NEW" "$STATE" 2>/dev/null
  fi
  if [ "$locked" = 1 ]; then rmdir "$LOCK" 2>/dev/null; fi
  if [ "$back" -ne 0 ]; then
    printf 'isilon_usage: %s lines recorded as deleted exist again (created again after the deletion) - a normal run leaves them alone. To delete them too, remove %s and run again.\n' "$back" "$STATE" >&2
  fi
  if [ "$rc" -eq 0 ] && [ "$fail" -ne 0 ]; then rc=1; fi
  if [ -n "$CHECK" ]; then line " check finished rc=$rc"; else line " finished rc=$rc"; fi
  exit "$rc"
}
if [ ! -d "$ROOT" ]; then
  printf 'isilon_usage: no such folder: %s - run this where that path exists (a cluster node), and check the path prefix used for this export.\n' "$ROOT" >&2
  exit 2
fi
RROOT=$(cd -P "$ROOT" 2>/dev/null && pwd -P && echo x)
RROOT=${RROOT%x}
RROOT=${RROOT%"$NL"}
if [ -z "$RROOT" ]; then
  printf 'isilon_usage: cannot enter the folder: %s\n' "$ROOT" >&2
  exit 2
fi
if [ "$RROOT" = / ]; then RROOT=; fi
if [ "$ROOT" = / ]; then ROOT=; fi
if [ -e "$STOP" ]; then
  printf 'isilon_usage: STOP file exists (%s) - remove it to run.\n' "$STOP" >&2
  exit 3
fi
if [ -z "$CHECK" ]; then
  if mkdir "$LOCK" 2>/dev/null; then
    locked=1
  elif [ -d "$LOCK" ]; then
    printf 'isilon_usage: part %s looks like it is already running (%s exists). If it is not, remove that folder and run again.\n' "$PART" "$LOCK" >&2
    exit 5
  else
    printf 'isilon_usage: cannot write next to this script (%s) - running without a lock and without a record of what was deleted.\n' "$LOCK" >&2
  fi
fi
trap report 0
trap 'sig=1' 1 2 15
if [ "$locked" = 1 ] && [ -f "$NEW" ]; then
  a=
  IFS= read -r a < "$NEW"
  if [ "$a" = "#$ID" ]; then
    b=
    if [ -f "$STATE" ]; then IFS= read -r b < "$STATE"; fi
    if [ "$b" = "#$ID" ]; then
      { printf '#%s\n' "$ID"; { tail -n +2 "$NEW"; tail -n +2 "$STATE"; } | sort -n; } > "$NEW.m" 2>/dev/null && mv -f "$NEW.m" "$STATE"
      rm -f "$NEW" "$NEW.m"
    else
      mv -f "$NEW" "$STATE"
    fi
  else
    rm -f "$NEW"
  fi
fi
if [ -f "$STATE" ]; then
  a=
  IFS= read -r a < "$STATE"
  if [ "$a" = "#$ID" ]; then
    exec 4< "$STATE"
    IFS= read -r a <&4
    prev=1
  fi
fi
if [ "$locked" = 1 ]; then
  if ( : > "$NEW" ) 2>/dev/null; then
    exec 3> "$NEW"
    printf '#%s\n' "$ID" >&3
    rec=1
  else
    printf 'isilon_usage: cannot write the record (%s) - running without a record of what was deleted.\n' "$NEW" >&2
  fi
fi
if [ "$rec" != 1 ]; then exec 3> /dev/null; fi
d() {
  if [ -n "$sig" ]; then exit 130; fi
  if [ "$n" -ne 0 ] && [ $((n % @@STOPEVERY@@)) -eq 0 ]; then
    flush
    if [ -e "$STOP" ]; then
      printf 'isilon_usage: STOP file found (%s) - stopping.\n' "$STOP" >&2
      exit 3
    fi
    if [ $((n % @@PROGRESS@@)) -eq 0 ]; then line ''; fi
  fi
  n=$((n + 1))
  if [ "$prev" = 1 ]; then
    while [ "$pe" -lt "$n" ]; do
      if IFS=' ' read -r ps pe <&4; then
        case "$ps" in ''|*[!0-9]*|0*|????????????????*) prev=0 ;; esac
        case "$pe" in ''|*[!0-9]*|0*|????????????????*) prev=0 ;; esac
      else
        prev=0
      fi
      if [ "$prev" = 0 ]; then
        ps=0
        pe=0
        break
      fi
    done
    if [ "$prev" = 1 ] && [ "$n" -ge "$ps" ]; then
      if [ -z "$CHECK" ]; then
        was=$((was + 1))
        mark
        return 0
      fi
      if [ ! -e "$1" ] && [ ! -h "$1" ]; then
        was=$((was + 1))
        return 0
      fi
      back=$((back + 1))
    fi
  fi
  case "$1" in
    */)
      skip=$((skip + 1))
      return 0 ;;
  esac
  dir=${1%/*}
  if [ -z "$dir" ]; then dir=/; fi
  if [ "$dir" != "$last" ]; then
    last=$dir
    bad=0
    case "$dir" in
      "$ROOT"|"$ROOT"/*) ;;
      *) bad=1 ;;
    esac
    if [ "$bad" = 0 ] && [ -d "$dir" ]; then
      real=$(cd -P "$dir" 2>/dev/null && pwd -P && echo x)
      real=${real%x}
      if [ "$real" != "$RROOT${dir#"$ROOT"}$NL" ]; then bad=1; fi
    fi
    if [ "$bad" = 1 ]; then
      printf 'isilon_usage: skipping a folder that is not inside the scan path any more (a link on the way, or moved): %s\n' "$dir" >&2
    fi
  fi
  if [ "$bad" = 1 ]; then
    skip=$((skip + 1))
    return 0
  fi
@@GUARD@@  if [ -n "$CHECK" ]; then
    ok=$((ok + 1))
    return 0
  fi
  if @@CMD@@ -- "$1"; then
    ok=$((ok + 1))
    mark
    return 0
  fi
  fail=$((fail + 1))
  if [ $((ok + was)) -eq 0 ] && [ "$fail" -ge @@TRIP@@ ]; then
    printf 'isilon_usage: the first @@TRIP@@ deletions all failed - stopping. Check permissions (read-only export, WORM, snapshot folder).\n' >&2
    exit 4
  fi
  return 0
}
"""
_GUARD_ON = r"""  if [ -h "$1" ]; then
    skip=$((skip + 1))
    return 0
  fi
  if [ ! -e "$1" ]; then
    gone=$((gone + 1))
    return 0
  fi
  if [ ! -f "$1" ]; then
    skip=$((skip + 1))
    return 0
  fi
"""
_GUARD_OFF = r"""  if [ ! -e "$1" ] && [ ! -h "$1" ]; then
    gone=$((gone + 1))
    return 0
  fi
"""


def node_head(part: int, parts: int, total: int, *, root_out: str, cmd: bytes, guard: bool, title: str = "",
              scope: str = "", swap=None, cont: int = 0, ident: str = "") -> bytes:
    """노드별 지우기 스크립트의 첫머리 — 이 조각만으로 실행된다(쓰는 법 · 경로 확인 · 세는 함수 d · 끝의 요약).
    part/parts: 조각 번호와 전체 수 · total: 이 조각의 줄 수(이어 담는 파일이면 0 — 모른다) · cont: 이어 담는 파일의 번호(2부터).
    ident: 이 조각의 표(내보낼 때마다 다르다) — 조각 옆에 남기는 ‘지운 줄의 기록’이 이 조각의 것인지 가린다.
    줄마다 ``d '경로'`` 가 온다. 찍는 글은 영어(ASCII) — 콘솔의 글자 설정과 상관없이 보이게. 뜻은 머리말에 한글로 적는다.

    하는 일(2.17.0):
      · 시작할 때 스캔 경로가 있는 폴더인지 본다(없으면 끝 코드 2 — 아무것도 하지 않는다)
      · 줄마다: 폴더가 바뀌면 그 폴더가 **스캔 경로 아래이고 실제 위치도 그대로인지** 본다(중간 폴더가 링크로 바뀌었으면 그 폴더의
        줄은 건너뛴다 — guard 를 꺼도 한다) → guard 면 일반 파일일 때만 → 지운다
      · **지운 줄을 조각 옆에 기록한다**(<조각>.state — 줄 번호의 구간들). 다시 실행하면 그 줄은 파일을 건드리지 않고 건너뛰며
        already(이미 지움)로 센다 — 처음부터 없던 것(missing)과 구분된다. 실패한 줄 · 건너뛴 줄은 다시 본다
      · ``sh <조각> check``: 지우지 않고 세기만 한다(found = 지금 있고 지울 것 · already · missing · skipped) — 기록도 잠금도 건드리지 않는다.
        지운 기록이 있는 줄도 **디스크에서 정말 없는지 본다**(없으면 already). 지운 뒤에 같은 이름으로 다시 생긴 파일은 found 로 세고
        끝에 몇 개인지 알린다(보통 실행은 그런 파일을 건드리지 않는다 — 스캔이 찾은 그 파일이 아니다)
      · STOP 파일 · 잠금 폴더 · 끝의 요약 한 줄 · 끝 코드"""
    c = cmd.decode()
    head = [b"#!/bin/sh\n",
            _comment("isilon_usage — 찾은 파일 지우기 스크립트(노드별로 나눈 것) · 조각 %d / %d%s. %s" % (
                part, parts, (" · 이어지는 부분 %d" % cont) if cont else (" · 이 조각의 줄 수 %d" % total), title)),
            _comment("만든 때 %s · 명령 %s · 검사: %s" % (
                time.strftime("%Y-%m-%d %H:%M:%S"), c,
                "일반 파일일 때만(폴더·링크로 바뀐 이름은 건너뜀)" if guard else "없음(일반 파일인지 보지 않고 목록의 경로를 지움)")),
            _comment("범위: %s%s" % (scope, (" · 경로 앞부분 %s → %s" % swap) if swap else "")),
            _comment("주의: 실행하면 되살릴 수 없습니다. 스캔 때의 목록이라 그 뒤에 바뀐 파일(크기·수정 시각·소유자)을"),
            _comment("      구분하지 못합니다 — 이 프로그램의 ‘지우기’는 파일마다 다시 확인하고 결과를 남깁니다."),
            _comment("실행:   sh <이 파일>          기록을 남기며 뒤에서:  nohup sh <이 파일> > <이 파일>.log 2>&1 &"),
            _comment("확인만: sh <이 파일> check    아무것도 지우지 않고 센다(found = 지금 있어서 지울 것). 지운 기록이 있는 줄도"),
            _comment("        디스크에서 정말 없는지 본다 — 지운 뒤에 한 번 더 하면 검증이 된다(found 0 이면 지울 것이 남지 않았다."),
            _comment("        skipped 는 폴더·링크로 바뀌어 건드리지 않은 이름이라 그대로 남아 있다)."),
            _comment("멈추기: 이 파일이 있는 폴더에 %s 이라는 파일을 만든다(touch %s) — 모든 조각이 %d줄 안에 멈춘다."
                     % (STOP_NAME, STOP_NAME, NODE_STOP_EVERY)),
            _comment("        (다른 자리의 파일을 보게 하려면 STOP_FILE=<경로> 를 앞에 붙여 실행한다.)"),
            _comment("다시 실행: 앞 실행에서 지운 줄은 건드리지 않고 건너뛰며 already(이미 지움)로 센다 — 지운 줄을 이 파일 옆의"),
            _comment("        <이 파일>.state 에 적어 둔다. 실패한 줄 · 건너뛴 줄 · 없던 줄은 다시 본다."),
            _comment("찍는 글은 영어다: deleted=지움 · already=앞 실행에서 이미 지움 · missing=없음(지운 기록도 없다) ·"),
            _comment("  skipped=건너뜀(일반 파일이 아님 — 폴더·링크로 바뀜 — 또는 그 폴더가 더는 스캔 경로 아래가 아님: 중간 폴더가"),
            _comment("  링크로 바뀌었거나 옮겨졌다) · failed=지우지 못함 · found=(확인만 할 때) 지금 있어서 지울 것."),
            _comment("끝 코드: 0=끝까지 감(지우지 못한 것 없음) · 1=지우지 못한 것이 있음 · 2=경로 없음 · 3=STOP · 4=잇달아 실패 ·"),
            _comment("        5=이미 도는 중 · 64=모르는 인자(아무것도 하지 않음) · 130=신호로 멈춤. 0 이어도 skipped · missing 을 본다.")]
    if c.endswith("-rf"):
        head.append(_comment("rm -rf: 그 사이 같은 이름이 폴더로 바뀌었으면 폴더 전체를 지웁니다"
                             + ("(검사가 켜져 있어 그런 이름은 건너뜁니다)." if guard else " — 검사가 꺼져 있습니다.")))
    try:
        root_b = re.sub(rb"/{2,}", b"/", os.fsencode(root_out)).rstrip(b"/") or b"/"   # (줄의 경로와 글자 그대로 견준다)
    except (UnicodeError, TypeError, ValueError):
        root_b = b"/"
    ident = re.sub(r"[^0-9A-Za-z_.-]", "", str(ident or "")) or "0"
    body = _NODE_BODY.encode("ascii")
    for k, v in ((b"@@ZSH@@", ZSH_AS_SH), (b"@@ROOT@@", _q(root_b)), (b"@@PART@@", b"%d" % part), (b"@@PARTS@@", b"%d" % parts),
                 (b"@@TOTAL@@", b"%d" % total), (b"@@ID@@", ident.encode("ascii")), (b"@@STOPNAME@@", STOP_NAME.encode("ascii")),
                 (b"@@STOPEVERY@@", b"%d" % NODE_STOP_EVERY), (b"@@PROGRESS@@", b"%d" % NODE_PROGRESS),
                 (b"@@TRIP@@", b"%d" % NODE_TRIP), (b"@@GUARD@@", (_GUARD_ON if guard else _GUARD_OFF).encode("ascii")),
                 (b"@@CMD@@", cmd)):
        body = body.replace(k, v)
    return b"".join(head) + body


_RUNNER_BODY = r"""@@ZSH@@dir=$(dirname "$0")
k=
mode=
for a in "$@"; do
  case "$a" in
    check) mode=check ;;
    *)
      if [ -n "$k" ] || [ -z "$a" ]; then
        printf 'isilon_usage: cannot read the arguments (%s) - nothing was done. Run: sh %s [part number 1..@@PARTS@@] [check]\n' "$*" "$0" >&2
        exit 64
      fi
      k=$a ;;
  esac
done
if [ -z "$k" ]; then
  h=$(hostname 2>/dev/null)
  h=${h%%.*}
  k=$(printf '%s\n' "$h" | sed -n 's/.*-\([0-9][0-9]*\)$/\1/p')
fi
case "$k" in
  ''|*[!0-9]*|????????*)
    printf 'isilon_usage: cannot tell the part number (host name: %s). Run: sh %s <part number 1..@@PARTS@@> [check]\n' "$(hostname 2>/dev/null)" "$0" >&2
    exit 64 ;;
esac
k=$(printf '%s' "$k" | sed 's/^0*//')
if [ -z "$k" ]; then
  printf 'isilon_usage: part numbers start at 1. Run: sh %s <part number 1..@@PARTS@@> [check]\n' "$0" >&2
  exit 64
fi
stem=@@STEM@@
base=$(printf '%s/%s_%04d' "$dir" "$stem" "$k")
if [ ! -f "$base.sh" ]; then
  if [ -f "${base}_2.sh" ]; then
    printf 'isilon_usage: %s.sh is missing but %s_2.sh is here - put the whole bundle back and run again.\n' "$base" "$base" >&2
    exit 64
  fi
  printf 'isilon_usage: no part %s here (%s.sh) - nothing to do on this node.\n' "$k" "$base" >&2
  exit 0
fi
log="$base.log"
if [ -n "$mode" ]; then log="$base.check.log"; fi
if ! ( : >> "$log" ) 2>/dev/null; then
  printf 'isilon_usage: cannot write the log (%s) - nothing was done. Run the part directly to see its output: sh %s.sh%s\n' "$log" "$base" "${mode:+ check}" >&2
  exit 64
fi
printf 'isilon_usage: running part %s%s - log: %s\n' "$k" "${mode:+ (check only)}" "$log"
rc=0
i=1
f="$base.sh"
while [ -f "$f" ]; do
  sh "$f" $mode >> "$log" 2>&1
  r=$?
  if [ "$r" -gt "$rc" ]; then rc=$r; fi
  i=$((i + 1))
  f="${base}_$i.sh"
done
exit "$rc"
"""


def node_runner(stem: str, parts: int) -> bytes:
    """run_node.sh — 이 노드의 번호에 맞는 조각(과 이어 담은 _2, _3 …)을 차례로 실행하고 기록을 조각 옆에 남긴다.
    번호를 주지 않으면 노드 이름 끝의 숫자를 쓴다(cluster-3 → 3 · cluster-3.example.com 도). ``check`` 를 붙이면 확인만 한다.
    끝 코드는 실행한 파일들의 끝 코드 가운데 가장 큰 것(STOP 3 · 잇달아 실패 4 · 이미 도는 중 5 가 1 에 가려지지 않게)."""
    body = _RUNNER_BODY.encode("ascii").replace(b"@@ZSH@@", ZSH_AS_SH).replace(b"@@PARTS@@", b"%d" % parts).replace(
        b"@@STEM@@", _q(os.fsencode(stem)))
    return b"".join((
        b"#!/bin/sh\n",
        _comment("isilon_usage — 노드별 지우기 스크립트 실행 도우미. 이 노드의 몫(조각 하나)만 실행한다."),
        _comment("  sh %s            이 노드의 이름 끝 번호의 조각을 실행(이름이 cluster-3 이면 3번)" % RUNNER_NAME),
        _comment("  sh %s 3          3번 조각을 실행(번호를 직접 — 이름에 번호가 없거나 다른 조각을 맡길 때)" % RUNNER_NAME),
        _comment("  sh %s check      지우지 않고 확인만(번호와 함께 써도 된다: sh %s 3 check)" % (RUNNER_NAME, RUNNER_NAME)),
        _comment("기록은 조각 옆에 남는다(<조각 이름>.log · 확인만 할 때는 .check.log). 조각은 1 ~ %d 번이다." % parts),
        body))


def node_readme(stem: str, parts: int, root_in: str, root_out: str, scope_out: str, cmd: bytes, guard: bool, title: str = "") -> bytes:
    """ZIP 에 함께 담는 안내문(README.txt) — 클러스터에 올려 노드마다 실행하는 순서. 확인하지 못한 것은 그렇게 적는다."""
    first, last = split_name(stem + ".sh", 1), split_name(stem + ".sh", parts)
    swapped = root_in != root_out
    t = """isilon_usage — 노드별로 나눈 지우기 스크립트
%(title)s

이 묶음에 든 것
  %(first)s … %(last)s   조각(많으면 %(parts)d개 — 항목 수를 고르게 나눴습니다. 빼는 줄이 있었거나 항목이 적으면 더 적습니다)
  %(runner)s                  이 노드의 번호에 맞는 조각을 실행하는 도우미
  %(readme)s                   이 글

경로
  스캔 경로   %(root_in)s
  스크립트의 경로   %(root_out)s%(swapnote)s
  범위        %(scope)s
  명령        %(cmd)s · 검사: %(guard)s

먼저 확인할 것
  1. 스크립트의 경로가 클러스터에서 보는 경로와 같은지: 노드에서  ls -ld '%(root_out)s'
     (조각은 이 폴더가 없으면 아무것도 하지 않고 끝납니다 — 끝 코드 2. 하지만 **다른 곳을 가리키는 ‘있는’ 경로**는
      막지 못합니다. 지울 경로를 눈으로 보세요:  grep -m5 "^d " /ifs/<둔 곳>/%(first)s )
  2. 지우지 않고 세어 보기:  sh /ifs/<둔 곳>/%(first)s check
     요약의 found 가 지금 있어서 지울 파일의 수입니다. missing 이 대부분이면 경로가 틀렸을 가능성이 큽니다.
     (도우미로도 됩니다:  sh /ifs/<둔 곳>/run_node.sh check  — 결과는 <조각 이름>.check.log 에.)
     **지운 뒤의 검증**도 이것으로 합니다: 한 번 더 하면 지운 기록이 있는 줄까지 디스크에서 정말 없는지 봅니다 —
     found 0 이면 지울 것이 남지 않았습니다(skipped 는 폴더·링크로 바뀌어 건드리지 않은 이름이라 그대로 남아 있습니다).
     지운 뒤에 같은 이름으로 다시 생긴 파일은 found 로 세고 몇 개인지 알립니다.
     check 말고 다른 글을 붙이면(오타 · --check) 아무것도 하지 않고 끝납니다(끝 코드 64) — 지우기로 넘어가지 않습니다.
  3. 지워도 되는지: 이 스크립트는 지우기 직전에 크기·수정 시각·소유자를 다시 확인하지 않습니다. 스캔 뒤에 내용이 바뀐
     파일도 지웁니다. 스냅샷이 있는지 먼저 확인하세요.
  4. 한 조각으로 먼저 해 보세요: 조각 하나를 실행해 요약의 deleted · failed 를 본 뒤 나머지를 실행합니다.

순서
  1. 이 ZIP 을 클러스터의 공유 폴더(/ifs 아래, 모든 노드에서 보이는 곳)에 올려 풉니다. 지울 폴더 **밖**에 두세요.
       unzip <받은 파일>.zip -d /ifs/<둔 곳>
     (unzip 이 없으면 PC 에서 풀어 폴더째 올립니다. tar -xf 로 풀리는 시스템도 있습니다 — 확인하지 못했습니다.)
  2. 노드마다 자기 몫을 실행합니다. 조각 번호는 노드 번호와 맞춥니다(1번 노드 → _0001).
       노드에 들어가서:   nohup sh /ifs/<둔 곳>/%(runner)s > /dev/null 2>&1 &
     도우미는 노드 이름 끝의 숫자(cluster-3 → 3)를 조각 번호로 씁니다. 이름에 숫자가 없거나 다른 조각을 맡기려면
       sh /ifs/<둔 곳>/%(runner)s 3
     조각을 직접 실행해도 됩니다:   nohup sh /ifs/<둔 곳>/%(first)s > /ifs/<둔 곳>/%(first)s.log 2>&1 &
     (같은 번호에 _2, _3 … 이 붙은 파일이 있으면 그것도 실행해야 그 조각 전체입니다 — 도우미는 차례로 실행합니다.)
  3. 진행과 결과는 조각 옆의 기록(<조각 이름>.log)에 남습니다.
       tail -f /ifs/<둔 곳>/*.log
       grep finished /ifs/<둔 곳>/*.log         조각마다 끝의 요약 한 줄
     요약:  lines 다룬 줄/전체 · deleted 지움 · already 앞 실행에서 이미 지움 · missing 없음(지운 기록도 없음) ·
            skipped 건너뜀(일반 파일이 아니거나, 그 폴더가 더는 스캔 경로 아래가 아님) · failed 지우지 못함
     끝 코드(rc): 0 끝까지 감(지우지 못한 것 없음) · 1 지우지 못한 것이 있음 · 2 경로 없음 · 3 STOP ·
            4 처음 %(trip)d개를 하나도 지우지 못함 · 5 이미 도는 중 · 64 실행하지 않음(모르는 인자 · 번호를 알 수 없음 ·
            기록 파일을 쓸 수 없음) · 130 신호로 멈춤. **0 이어도 skipped · missing 을 보세요**(전부 건너뛰었어도 0 입니다).
            시작도 하지 못한 실행(2 · 처음부터 3 · 5 · 64)은 요약 없이 까닭 한 줄만 남습니다.
  4. 멈추려면 스크립트 폴더에 %(stop)s 파일을 만듭니다 — 모든 노드의 조각이 %(every)d줄 안에 멈춥니다.
       touch /ifs/<둔 곳>/%(stop)s        (다시 돌리려면 그 파일을 지웁니다)
     도우미(%(runner)s)만 죽여서는 멈추지 않습니다 — 실행 중인 조각은 계속 돕니다. %(stop)s 파일을 쓰세요.
  5. **다시 실행해도 됩니다.** 조각은 지운 줄을 옆의 <조각 이름>.state 에 적어 둡니다. 다시 실행하면 그 줄은 파일을 건드리지
     않고 건너뛰며 already 로 세고, 나머지 줄(실패했던 줄 · 건너뛰었던 줄 · 아직 못 한 줄)만 다시 봅니다. 그래서 요약이
     deleted 0 · failed 0 이고 already + missing + skipped 가 전체와 같으면 더 지울 것이 없다는 뜻입니다.
     실행 중에 죽은 조각은 <조각 이름>.lock 폴더가 남아 ‘이미 도는 중’으로 보일 수 있습니다 — 도는 것이 없으면 그 폴더를
     지우고 다시 실행하세요(그때 마지막 %(every)d줄쯤은 기록이 없어 missing 으로 셀 수 있습니다).
     지운 뒤에 같은 이름으로 다시 생긴 파일은 다시 실행해도 지우지 않습니다(스캔이 찾은 그 파일이 아닙니다). 그것까지
     지우려면 <조각 이름>.state 를 지우고 다시 실행합니다 — 기록이 없으면 처음처럼 모든 줄을 봅니다.
     스크립트를 새로 받아 같은 폴더에 풀면 예전 기록은 저절로 무시됩니다(묶음마다 표가 다릅니다).
  6. 끝난 뒤: 이 서버(isilon_usage)의 목록에는 지운 결과가 반영되지 않습니다. 다시 스캔하면 맞춰집니다.
     스크립트와 기록(.log · .state)을 둔 폴더는 직접 지우세요.

알아 둘 것
  · 조각은 목록의 순서대로 이어진 구간입니다 — 같은 폴더의 파일은 대개 같은 조각에 들어갑니다.
  · 조각 하나가 1GiB(풀었을 때)를 넘으면 같은 번호에 _2, _3 … 을 붙여 이어 담습니다(%(runner)s 가 차례로 실행합니다).
  · STOP 파일을 다른 자리에서 보게 하려면 앞에 STOP_FILE=<경로> 를 붙여 실행합니다(예: STOP_FILE=/ifs/x/STOP sh …).
  · 조각 수보다 노드가 적으면 남는 번호를 아무 노드에서 번호를 주어 실행하세요. 노드 번호가 비어 있어도(1·2·4번만 있는
    클러스터) 마찬가지입니다. 번호에 맞는 조각이 없는 노드에서는 도우미가 아무것도 하지 않고 끝납니다.
  · 조각은 폴더가 바뀔 때마다 그 폴더가 스캔 경로 아래 그대로인지 봅니다 — 스캔 뒤에 중간 폴더가 링크로 바뀌었으면
    그 폴더의 줄은 건너뜁니다(링크를 따라가 목록 밖의 파일을 지우지 않게).%(unguarded)s
  · **실제 아이실론 클러스터에서 확인하지 못했습니다.** 스크립트는 sh 표준 문법만 쓰고 리눅스의 sh 여러 종류로 실행해
    확인했습니다. OneFS 의 명령(여러 노드에 한꺼번에 명령을 내리는 isi_for_array 등)은 이 글에 적지 않았습니다 —
    쓰신다면 먼저 한 노드에서 조각 하나로 확인하세요.
""" % {"title": title, "first": first, "last": last, "parts": parts, "runner": RUNNER_NAME, "readme": README_NAME,
       "root_in": root_in, "root_out": root_out, "scope": scope_out,
       "swapnote": "   (경로 앞부분을 바꿨습니다)" if swapped else "   (바꾸지 않았습니다 — 스캔한 서버와 같은 경로로 보이는 곳에서만 됩니다)",
       "cmd": cmd.decode(), "guard": "일반 파일일 때만 지움" if guard else "없음", "stop": STOP_NAME,
       "every": NODE_STOP_EVERY, "trip": NODE_TRIP,
       "unguarded": "" if guard else ("\n  · **‘일반 파일일 때만’ 검사를 끈 묶음입니다** — 목록의 이름이 그 사이 폴더로 바뀌었으면 "
                                      + ("그 폴더를 통째로 지웁니다(rm -rf)." if cmd.endswith(b"-rf") else "지우지 못하고 failed 로 셉니다."))}
    return ff.safe_text(t).replace("\n", "\r\n").encode("utf-8", "replace")


def tsv_path(b: bytes) -> bytes:
    """콘솔 삭제 전용 목록의 경로 칸 — 역슬래시·줄바꿈만 바꿔 한 줄에 둔다(그 밖의 바이트는 이름 그대로)."""
    if b"\\" in b or b"\n" in b or b"\r" in b:
        return b.replace(b"\\", b"\\\\").replace(b"\n", b"\\n").replace(b"\r", b"\\r")
    return b


def rmlist_head(root_out: str, scope_out: str = "", title: str = "", every: int = 0, bulk: bool = False,
                more: bool = False) -> bytes:
    """콘솔 삭제 전용 목록의 머리말 — 형식 표시 · 지울 수 있는 범위(스캔 경로) · 쓰는 법. 나눈 파일마다 이것으로 시작한다.
    root_out: 스캔 경로(경로 앞부분을 바꿨으면 바꾼 값). 읽는 쪽은 이 폴더를 기준으로 그 아래를 **링크를 따라가지 않고**
    연다 — 고른 하위 폴더(scope)가 아니라 스캔 경로를 적는 까닭: 하위 폴더는 그 사이 링크로 바뀔 수 있다."""
    def enc(t: str) -> bytes:
        try:
            return tsv_path(os.fsencode(t))
        except (UnicodeError, TypeError, ValueError):
            return b""
    cmd = "python3 -m isilon_usage rmlist '<이 파일>'"
    out = [RMLIST_MAGIC + b"\n", b"#root=" + enc(root_out) + b"\n"]
    if scope_out:
        out.append(b"#scope=" + enc(scope_out) + b"\n")
    if bulk:
        out.append(b"#bulk=1\n")
    out += [_comment("isilon_usage — 콘솔 삭제 전용 목록%s. %s" % ("(이어지는 부분)" if more else "", title)),
            _comment("만든 때 %s · 칸(탭으로 구분): 크기(바이트) · 수정 시각(1970년부터의 초) · 소유자(uid) · 경로"
                     % time.strftime("%Y-%m-%d %H:%M:%S")),
            _comment("쓰는 법 — 이 서버에 SSH 로 들어가, 프로그램 폴더에서:"),
            _comment("  %s              (메뉴: 1 검증 → 3 먼저 100개만 → 4 전부 지우기)" % cmd),
            _comment("  %s --dry-run    (지우지 않고 확인만)" % cmd),
            _comment("  %s --delete     (지우기 — 검증을 먼저 해야 합니다)" % cmd),
            _comment("  %s --stop       (긴급 중단 — 다른 터미널에서)" % cmd),
            _comment("지우기 직전에 파일마다 크기·수정 시각·소유자가 이 목록과 같은지 다시 확인합니다(다르면 지우지 않음). "
                     "압축(.gz · .zip)은 풀지 않고 그대로 줍니다.")]
    if every > 0:
        out.append(_comment("항목 %d개마다 파일을 나눠 담았습니다 — ZIP 을 풀지 말고 그대로 주면 번호 순서대로 이어 읽습니다." % every))
    if bulk:
        out.append(_comment("주의: 이름 없이 기간만으로 찾은 스캔 경로 전체의 목록입니다 — 그 기간의 거의 모든 파일일 수 있습니다."))
    return b"".join(out)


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
               prefix=None, rm: str = "f", guard: bool = True, title: str = "", info=None, every: int = 0,
               bulk: bool = False, sizes=None, count_only: bool = False, node_id: str = ""):
    """경로 목록·지우기 스크립트·콘솔 삭제 전용 목록 — 바이트 조각을 차례로(메모리에 다 올리지 않는다).
    rmlist(2.13.0): 줄마다 ``크기<탭>수정 시각(초)<탭>소유자<탭>경로`` — 명령줄의 rmlist 가 읽어, 지우기 직전에 그 셋을
    다시 확인한다. 머리말(#)에 지울 수 있는 범위(스캔 경로)와 쓰는 법이 있다. bulk: 기간만으로 찾은 스캔 경로 전체.
    info(사전)를 주면 끝에 {"lines": 낸 줄 수, "skipped": 나타낼 수 없어 뺀 줄 수} 를 채운다.
    every > 0: 항목 every 개마다(다음 항목이 있을 때만) 조각을 끊고 NEXT 를 낸다 — 줄 수로 나눠 담기(2.10.0).
    sizes(목록): 조각마다의 항목 수(part_sizes) — 그 수가 차면(다음 항목이 있을 때만) NEXT 를 낸다. 개수로 나눠 담기(2.17.0).
      fmt 가 sh 면 **노드용 틀**로 쓴다: 조각마다 node_head 로 시작하고 줄은 ``d '경로'`` 다(끝의 주석 줄은 없다).
      목록이 세는 사이에 늘었으면 남는 항목은 마지막 조각에 들어가고, 줄었으면 뒤의 조각이 짧거나 없다.
      node_id: 이 묶음의 표 — 조각마다 "표-조각 번호-1" 을 적는다(조각 옆의 ‘지운 줄의 기록’이 그 조각의 것인지 가린다).
    count_only: 아무것도 내지 않고 낼 항목만 센다(info 에 채운다) — 같은 건너뛰기 규칙을 타야 해서 여기서 센다.
    paths(줄마다 하나)는 줄바꿈이 든 경로를 나타낼 수 없어 뺀다 — 그런 이름은 paths0(NUL 구분)이나 sh 로."""
    if fmt not in ("paths", "paths0", "sh", "rmlist"):
        raise ValueError("fmt")
    cmd = RM.get(rm)
    if cmd is None:
        raise ValueError("rm")
    n = skipped = 0
    buf: list = []
    size = 0
    node = sizes is not None and fmt == "sh"
    part_i = in_part = 0

    def nhead(i):
        return node_head(i + 1, len(sizes), sizes[i], root_out=_swap(root, root, prefix), cmd=cmd, guard=guard, title=title,
                         scope=_swap(path, root, prefix), swap=(root, prefix) if prefix else None,
                         ident="%s-%d-1" % (node_id, i + 1))
    if count_only:
        pass
    elif node:
        yield nhead(0)
    elif fmt == "sh":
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
        if every > 0:
            head.append(_comment("명령 %d줄마다 파일을 나눠 담았습니다 — 번호가 이어지는 파일이 있으면 이름의 번호 순서대로 "
                                 "모두 실행해야 목록 전체입니다." % every))
        yield b"".join(head)
    elif fmt == "rmlist":
        yield rmlist_head(_swap(root, root, prefix), _swap(path, root, prefix), title, every, bulk)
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
        elif fmt == "rmlist":
            if not (type(_size) is int and type(_mt) is int and type(_uid) is int):    # 목록 줄이 깨짐 — 확인할 값이 없다
                skipped += 1
                continue
        if count_only:                              # 낼 항목이다 — 줄은 만들지 않고 세기만
            n += 1
            continue
        if fmt == "paths":
            line = b + b"\n"
        elif fmt == "paths0":
            line = b + b"\0"
        elif fmt == "rmlist":
            line = b"%d\t%d\t%d\t%s\n" % (_size, _mt, _uid, tsv_path(b))
        elif node:
            line = b"d " + _q(b) + b"\n"
        else:
            q = _q(b)
            line = ((b"[ -f " + q + b" ] && [ ! -h " + q + b" ] && ") if guard else b"") + cmd + b" -- " + q + b"\n"
        cut = bool(every > 0 and n and n % every == 0)      # 앞 파일이 찼고 다음 항목이 있다 — 여기서 파일을 나눈다
        if sizes is not None and part_i < len(sizes) - 1 and in_part >= sizes[part_i]:
            cut = True                                      # 이 조각의 몫이 찼고 다음 항목이 있다(개수로 나눠 담기)
        if cut:
            if buf:
                yield b"".join(buf)
                buf, size = [], 0
            yield NEXT
            part_i += 1
            in_part = 0
            if node:
                h = nhead(part_i)
                buf.append(h)
                size += len(h)
        n += 1
        in_part += 1
        buf.append(line)
        size += len(line)
        if size >= CHUNK_BYTES:
            yield b"".join(buf)
            buf, size = [], 0
    if fmt == "sh" and not node and not count_only:
        buf.append(_comment("끝 — 명령 %d줄%s%s" % (n, "(나눠 담은 파일 전체의 합)" if every > 0 else "",
                                                  (" · 나타낼 수 없어 뺀 경로 %d개" % skipped) if skipped else "")))
    if buf:
        yield b"".join(buf)
    if info is not None:
        info.update(lines=n, skipped=skipped)


# ---------------------------------------------------------------- 압축해서 내려받기(2.8.0)

def csv_chunks(lines, every: int = 0, sizes=None):
    """CSV 줄(문자열)을 모아 바이트 조각으로 — 줄마다 쓰지 않고 약 256KB 씩. 조각의 경계는 늘 줄의 경계다.
    every > 0: 첫 줄(머리줄)을 뺀 항목 every 개마다(다음 항목이 있을 때만) 조각을 끊고 NEXT 를 낸다 — 줄 수로 나눠 담기.
    sizes(목록): 조각마다의 항목 수 — 그 수가 차면(다음 항목이 있을 때만) NEXT 를 낸다. 개수로 나눠 담기(2.17.0)."""
    buf, size = [], 0
    rows = -1                           # 머리줄을 뺀 항목 수 — 첫 줄은 머리줄이라 세지 않는다
    part_i = in_part = 0
    for line in lines:
        cut = bool(every > 0 and rows > 0 and rows % every == 0)    # 앞 파일이 찼고 다음 항목이 있다 — 여기서 파일을 나눈다
        if sizes is not None and rows >= 0 and part_i < len(sizes) - 1 and in_part >= sizes[part_i]:
            cut = True
        if cut:
            if buf:
                yield "".join(buf).encode("utf-8")
                buf, size = [], 0
            yield NEXT
            part_i += 1
            in_part = 0
        if rows >= 0:
            in_part += 1
        rows += 1
        buf.append(line)
        size += len(line)
        if size >= CHUNK_BYTES:
            yield "".join(buf).encode("utf-8")
            buf, size = [], 0
    if buf:
        yield "".join(buf).encode("utf-8")


def part_head(fmt: str, found_dir: str, title: str = "", rmlist=None) -> bytes:
    """ZIP 안에서 이어 담는 파일(_2, _3 …)의 첫머리 — 그 파일만 열어도 쓸 수 있게(표의 머리줄 · 스크립트의 첫 줄).
    rmlist: 콘솔 삭제 전용 목록의 머리말에 넣을 값(root_out · scope_out · every · bulk) — 나눈 파일마다 범위가 적힌다."""
    if fmt == "rmlist":
        r = rmlist or {}
        return rmlist_head(r.get("root_out") or "", r.get("scope_out") or "", title, int(r.get("every") or 0),
                           bool(r.get("bulk")), more=True)
    if fmt == "csv":
        return csv_head(ff.read_spec(found_dir) or {"patterns": []}).encode("utf-8")
    if fmt == "sh":
        return b"".join((b"#!/bin/sh\n",
                         _comment("isilon_usage — 찾은 파일 지우기 스크립트(이어지는 부분). %s" % title),
                         _comment("여러 파일로 나눠 담았습니다 — 이름의 번호 순서대로 모두 실행해야 목록 전체입니다.")))
    return b""


def part_name(name: str, k: int) -> str:
    """ZIP 안에서 이어 담는 파일의 이름: found_scan1.csv → found_scan1_2.csv(k = 2 부터)."""
    if k <= 1:
        return name
    stem, dot, ext = name.rpartition(".")
    return ("%s_%d.%s" % (stem, k, ext)) if dot else ("%s_%d" % (name, k))


def split_name(name: str, k: int) -> str:
    """줄 수로 나눠 담을 때의 파일 이름: found_scan1.csv → found_scan1_0001.csv(k = 1 부터, 첫 파일에도 번호).
    번호를 네 자리로 맞춘다 — 이름 순서가 곧 목록의 순서다(for f in *_rm_*.sh 처럼 차례로 돌릴 수 있게)."""
    stem, dot, ext = name.rpartition(".")
    return ("%s_%04d.%s" % (stem, k, ext)) if dot else ("%s_%04d" % (name, k))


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


def pack_zip(chunks, name: str, head=b"", part_bytes=None, numbered: bool = False, max_parts=None, info=None,
             stable: bool = False, head_on_next: bool = True, extras=None):
    """바이트 조각들을 ZIP 으로 — 압축된 조각을 차례로. 안의 파일은 name 하나이고, part_bytes(압축 전, 기본
    ZIP_PART_BYTES)를 넘으면 name_2, name_3 … 으로 이어 담는다(이어 담는 파일은 head 로 시작한다 — part_head()).

    조각의 경계는 줄(항목)의 경계여야 한다 — 파일은 조각 사이에서만 나눈다(줄이 두 파일에 걸치지 않게).
    파일 하나를 작게 두므로 ZIP64 없이 쓴다(전체가 4GiB·65,535개를 넘을 때만 끝 기록이 ZIP64 가 된다 — 어쩔 수 없다).
    끝까지 가지 못하면 끝 기록(안의 파일 목록)을 내보내지 않는다 — 받은 파일은 ZIP 으로 열리지 않는다.

    줄 수로 나눠 담기(2.10.0): 조각 사이의 NEXT 에서 파일을 닫고 다음 조각부터 새 파일에 담는다. numbered 면 이름에
    처음부터 네 자리 번호를 붙이고(split_name: _0001, _0002 …), 파일 수가 max_parts(기본 SPLIT_MAX_PARTS)를 넘으면
    TooManyParts 로 멈춘다. 크기 상한(part_bytes)은 그대로라, 한 파일이 그보다 커지면 줄 수가 차기 전에 다음 번호로
    넘어간다. info(사전)를 주면 끝에 {"parts": 담은 파일 수} 를 채운다.

    개수로 나눠 담기(2.17.0):
      stable — 번호가 **조각의 번호**다(NEXT 에서만 오른다). 한 조각이 크기 상한을 넘으면 다음 번호로 밀지 않고 같은 번호에
        _2, _3 … 을 붙여 이어 담는다(found_rm_0003.sh → found_rm_0003_2.sh). info["parts"] 는 조각 수, 이어 담은 파일까지 센
        수는 info["files"].
      head_on_next=False — NEXT 로 끊은 자리에서는 첫머리를 넣지 않는다(조각의 첫머리를 내는 쪽이 이미 넣는다 — 노드용
        스크립트). 크기 상한으로 이어 담는 파일에만 넣는다.
      head 가 함수면 head(조각 번호, 이어 담는 번호) 로 그 파일의 첫머리를 받는다.
      extras — [(이름, 내용)…] 을 끝에 함께 담는다(안내문 · 실행 도우미)."""
    limit = int(part_bytes if part_bytes is not None else ZIP_PART_BYTES)
    cap = int(max_parts if max_parts is not None else (SPLIT_MAX_PARTS if numbered else 0))    # 0 = 세지 않는다
    sink = _Sink()
    zf = zipfile.ZipFile(sink, "w", zipfile.ZIP_DEFLATED)
    now = _zip_time()
    k = used = 0
    no = sub = 0                        # stable: 조각 번호 · 그 조각 안에서 이어 담는 번호
    cut = True                          # 다음에 여는 파일이 새 조각의 첫 파일인가(NEXT 뒤 · 맨 처음)
    member = None

    def begin(k_, name_, mode=0o644):
        if cap and k_ > cap:
            raise TooManyParts("나눠 담는 파일이 %d개를 넘습니다 — 한 파일의 줄 수를 늘려 다시 하세요." % cap)
        zi = zipfile.ZipInfo(name_, date_time=now)
        zi.compress_type = zipfile.ZIP_DEFLATED
        zi.external_attr = mode << 16
        return zf.open(zi, "w")

    def member_name():
        if stable:
            return part_name(split_name(name, no), sub)
        return split_name(name, k) if numbered else part_name(name, k)

    try:
        for b in chunks:
            if b is NEXT:               # 여기서 파일을 나눈다 — 다음 조각이 새 파일을 연다(다음 조각이 없으면 빈 파일을 만들지 않는다)
                if member is not None:
                    member.close()
                    member = None
                cut = True
                continue
            if not b:
                continue
            if member is None or (used and used + len(b) > limit):
                if member is not None:
                    member.close()
                    member = None
                k += 1
                if cut:
                    no, sub = no + 1, 1
                else:
                    sub += 1
                member = begin(no if stable else k, member_name())
                used = 0
                if k > 1 and head and (head_on_next or not cut):
                    h = head(no, sub) if callable(head) else head
                    member.write(h)
                    used = len(h)
                cut = False
            member.write(b)
            used += len(b)
            out = sink.take()
            if out:
                yield out
        if k == 0:                      # 내용이 없다 — 빈 파일 하나를 담는다(안이 빈 ZIP 은 '잘못된 파일'로 보는 프로그램이 있다)
            k, no, sub = 1, 1, 1
            member = begin(1, member_name())
        if member is not None:
            member.close()
            member = None
        for nm, data in (extras or ()):
            m = begin(0, nm)
            m.write(data)
            m.close()
        zf.close()
        out = sink.take()
        if out:
            yield out
        if info is not None:
            info["parts"] = no if stable else k
            if stable:                  # (예전 방식의 답은 그대로 — parts 하나만)
                info["files"] = k
    finally:
        # 끊긴 경우 — 열린 것을 닫아 두기만 한다(끝 기록은 sink 에 남고 내보내지 않는다)
        try:
            if member is not None:
                member.close()
            zf.close()
        except Exception:  # noqa: BLE001 — 정리 중 오류가 원래 오류를 가리지 않게
            pass


def pack(chunks, name: str, how, head=b"", numbered: bool = False, info=None, stable: bool = False,
         head_on_next: bool = True, extras=None):
    """how("zip" / "gz" / 없음)에 맞춰 → (내려받을 이름, Content-Type 또는 None(그대로), 조각들).
    numbered · info · stable · head_on_next · extras 는 ZIP 에만 쓴다(pack_zip) — 줄 수 · 개수로 나눠 담기."""
    if how == "zip":
        return name + PACK_SUFFIX["zip"], PACK_CTYPE["zip"], pack_zip(
            chunks, name, head, numbered=numbered, info=info, stable=stable, head_on_next=head_on_next, extras=extras)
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


def split_arg(v):
    """lines 인자 → (한 파일에 담을 항목 수 또는 0(나누지 않음), 오류 글 또는 None). 비우거나 0 이면 나누지 않는다."""
    v = (v or "").strip()
    if v in ("", "0"):
        return 0, None
    if not re.match(r"^[0-9]{1,10}$", v) or not (1 <= int(v) <= SPLIT_MAX_LINES):
        return 0, SPLIT_WHY
    return int(v), None


def prefix_hint(root: str, mounts=None):
    """스캔 경로가 NFS 마운트 아래면, 그 마운트의 원본(서버:/경로)으로 본 **서버 쪽 경로** → {"prefix", "device", "mount",
    "ifs"} 또는 None. ‘경로 앞부분 바꾸기’에 넣을 값을 손으로 맞추다 틀리지 않게 화면이 제안한다(2.17.0).
    제안일 뿐이다 — NFSv4 의 가상 루트나 아이실론의 access zone 에서는 서버가 내보내는 경로가 실제 경로(/ifs/…)와 다를 수
    있다. mounts: systune.parse_nfs_mounts() 의 결과(시험할 때 넣는다)."""
    if not isinstance(root, str) or not root.startswith("/"):
        return None
    if mounts is None:
        try:
            from . import systune
            mounts = systune.parse_nfs_mounts()
        except Exception:  # noqa: BLE001 — 마운트 정보를 못 읽어도 내보내기는 된다
            return None
    r = root.rstrip("/") or "/"
    best = None
    for m in mounts or ():
        mp = str(m.get("mount") or "").rstrip("/") or "/"
        if r == mp or mp == "/" or r.startswith(mp + "/"):
            if best is None or len(mp) >= len(best[0]):     # 가장 깊은 마운트(같으면 나중 것 — 위에 덮인 마운트)
                best = (mp, m)
    if best is None:
        return None
    mp, m = best
    dev = re.sub(r"\\([0-7]{3})", lambda x: chr(int(x.group(1), 8)), str(m.get("device") or ""))
    i = dev.find(":/")
    if i < 0:
        return None
    src = re.sub(r"/{2,}", "/", dev[i + 1:]).rstrip("/")
    if not src:                                     # 서버:/ — NFSv4 의 가상 루트. 서버 안의 실제 경로를 알 수 없다(제안하지 않는다)
        return None
    rest = r if mp == "/" else r[len(mp):]
    out, err = check_prefix(src + rest)
    if err or out is None or out == "/":
        return None
    return {"prefix": out, "device": dev, "mount": mp, "ifs": out == "/ifs" or out.startswith("/ifs/")}


def parts_arg(v):
    """parts 인자 → (나눌 조각 수 또는 0(나누지 않음), 오류 글 또는 None). 비우거나 0 이면 나누지 않는다(2.17.0)."""
    v = (v or "").strip()
    if v in ("", "0"):
        return 0, None
    if not re.match(r"^[0-9]{1,5}$", v) or not (1 <= int(v) <= SPLIT_MAX_PARTS):
        return 0, PARTS_WHY
    return int(v), None


def split_count(found_dir: str, path: str, pidx=None):
    """범위(path 아래 · 찾는 이름 pidx)의 항목 수 → (수, 정확한가). 빼는 줄(todo · files)을 빼기 전의 수다.
    화면의 묶음 보기와 같은 계산(findfiles.rollup)을 쓴다 — 시간 안에 다 세지 못하면 그 범위에 걸친 단위의 합(장부의
    수 — 실제보다 적지 않다)을 주고 '정확하지 않음'으로 알린다."""
    res = ff.rollup(found_dir, path, pidx)
    if not res["partial"]:
        return int(res["total"][0]), True
    return int(sum(c for _e, _whole, c in ff._units_for(found_dir, path, pidx))), False


def split_left(found_dir: str, path: str, pidx=None) -> int:
    """'이미 끝난 줄 빼기'(todo)로 낼 항목 수의 상한 — 범위에 걸친 단위마다 (그 단위의 항목 수 − 지우기 결과가 끝난 줄 수)를
    더한다. 줄별 결과 파일(줄마다 1바이트)만 읽는다 — 목록 조각은 풀지 않는다. 결과 파일은 찾는 이름·하위 폴더를 가리지 않아
    단위 전체로 세므로, 좁힌 범위에서는 실제보다 클 수 있다(작지는 않다)."""
    left = 0
    for e, _whole, cnt in ff._units_for(found_dir, path, pidx):
        st = fdel.read_status(found_dir, e["f"])
        done = (len(st) - sum(st.count(bytes((c,))) for c in fdel.RETRY)) if st else 0
        left += max(0, min(cnt, sum(e["n"]) - done))
    return int(left)


def split_why(most: int, exact: bool, every: int, left: bool = False):
    """항목 most 개를 every 줄마다 나눌 수 없는 사유(파일 수가 상한을 넘는다) — 나눌 수 있으면 None.
    left: most 가 지우기 결과가 끝난 줄을 뺀 수(split_left)인가 — 사유에 그렇게 적는다."""
    if most <= every * SPLIT_MAX_PARTS:
        return None
    return ("이 범위에는 %s항목이 %s%s개 있어 %s줄마다 나누면 파일이 %s개를 넘습니다 — 한 파일의 줄 수를 %s 이상으로 하세요.%s" % (
        "끝난 줄을 빼고도 " if left else "",
        "" if exact else "많으면 ", format(most, ","), format(every, ","), format(SPLIT_MAX_PARTS, ","),
        format(-(-most // SPLIT_MAX_PARTS), ","),
        "" if exact else " (항목 수는 넉넉히 잡은 값입니다.)"))


def plan(scan_id: int, root: str, found_dir: str, fi: dict, sub: str, pidx, get):
    """찾은 목록 내보내기의 준비 → (계획, None) 또는 (None, (HTTP 상태, 사유)).

    get(이름) → 인자 값(글자, 없으면 ""): fmt(csv·paths·paths0·sh) · todo · files · prefix · rm(f·rf) · guard ·
      compress(zip·gz) · lines(항목 N개마다 파일을 나눠 ZIP 하나에 — 2.10.0) · parts(항목을 K 조각으로 고르게 나눠 ZIP
      하나에 — 2.17.0. sh 면 조각마다 혼자 실행되는 노드용 스크립트이고 안내문·실행 도우미를 함께 담는다).
      todo=1: 지우기 결과가 끝난 줄(지움·이미 없음·달라짐·경로 바뀜) 빼기 · files=1: 링크·특수 파일 빼기
      (csv 는 둘 다 기본 끔, 나머지는 기본 켬) · prefix: 경로 앞부분(스캔 경로)을 바꿔 쓰기 · guard=1: 일반 파일일 때만 지우는 검사
    계획: {"name": 파일 이름(압축 전), "ctype": 형식, "pack": "zip"/"gz"/None, "head": ZIP 안에서 이어 담는 파일의 첫머리,
           "fmt", "open": 부르면 바이트 조각을 차례로 주는 함수(부를 때마다 처음부터 — 조각의 경계는 줄의 경계),
           "lines": 한 파일의 항목 수(0 = 나누지 않음), 나눌 때는 "most"(범위의 항목 수 — 빼기 전. 그 수로는 파일 수
           상한을 넘는데 todo 로 끝난 줄을 빼면 되는 경우에는 뺀 뒤의 상한이고 "left" 가 참이다) · "exact"(그 수가
           정확한가) · "parts"(많으면 이만큼의 파일로 나뉜다). 개수로 나눌 때는 "by_parts"(요청한 조각 수) · "per"(조각 하나의
           항목 수 — 많으면) · "node"(노드용 지우기 스크립트인가) · "extras"(함께 담는 파일)가 더 있다}"""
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
    every, perr = split_arg(get("lines"))
    if perr or (every and how != "zip"):    # 나눈 파일 여럿을 하나로 묶는 것은 ZIP 뿐이다(gzip 은 파일 하나만 담는다)
        return None, (400, perr or SPLIT_ZIP_WHY)
    nparts, perr = parts_arg(get("parts"))  # 개수로 나눠 담기(2.17.0)
    if perr or (nparts and every) or (nparts and how != "zip"):
        return None, (400, perr or (PARTS_BOTH_WHY if every else PARTS_ZIP_WHY))
    if fi.get("count_only"):                # 목록이 없다 — 머리말만 든 빈 파일을 만들지 않고 사유를 알린다
        return None, (409, ff.COUNT_ONLY_WHY)
    if fmt == "sh" and sub == root and fi.get("period_only"):
        return None, (403, ff.BULK_ROOT_WHY)
    if not os.path.isdir(found_dir):        # 목록 폴더가 없다(지워졌거나 마운트가 풀림) — 머리말만 든 빈 파일을 만들지 않는다
        return None, (404, NO_DIR_WHY % ff.safe_text(found_dir))
    title = ""
    if fmt != "csv":                        # 스크립트의 머리말에 적는 글 — 표에는 쓰지 않는다
        pats = fi.get("patterns") or []
        title = "스캔 #%d %s%s%s%s" % (
            int(scan_id), root,
            (" · 이름 " + ff.pattern_label(pats[pidx])) if pidx is not None and pidx < len(pats) else "",
            ff.extra_cond_text(fi),          # 기간 · 크기 · 소유자(2.23.0 — 기록 · 알림과 같은 글)
            (" · 제외할 이름 %d개" % len(fi["exclude"])) if fi.get("exclude") else "")     # 2.12.0
    guard = _flag(get("guard"), True)
    split = {}
    if every:                               # 파일 수가 상한을 넘을 요청은 만들기 전에 사유와 함께 거절한다(끊긴 ZIP 을 주지 않는다)
        most, exact = split_count(found_dir, sub, pidx)
        cut = False
        if todo and most > every * SPLIT_MAX_PARTS:
            # 대부분 지운 목록의 남은 줄을 내보내는 경우 — 빼기 전의 수로는 넘어도 끝난 줄을 빼면 될 수 있다.
            # 그때만 줄별 결과 파일을 읽어 다시 센다(리뷰: 될 요청을 거절했다)
            left = split_left(found_dir, sub, pidx)
            if left < most:
                most, exact, cut = left, False, True
        why = split_why(most, exact, every, cut)
        if why:
            return None, (400, why)
        split = {"most": most, "exact": exact, "parts": max(1, -(-most // every)), "left": cut}
    node = bool(nparts and fmt == "sh")     # 노드용 지우기 스크립트 — 조각마다 혼자 실행된다
    if nparts:                              # 조각 수는 요청한 수를 넘지 않는다(항목이 적으면 더 적다) — 거절할 일이 없다
        most, exact = split_count(found_dir, sub, pidx)
        split = {"most": most, "exact": exact, "parts": max(1, min(nparts, most)), "left": False, "by_parts": nparts,
                 "per": max(1, -(-most // nparts)), "node": node}
    # 콘솔 삭제 전용 목록(2.13.0)은 기간만으로 찾은 스캔 경로 전체도 내보낸다(지우기 스크립트와 달리) — 명령줄의 rmlist 는
    # 검증을 먼저 하고 파일마다 다시 확인하며 수를 입력받는다. 그런 목록임은 머리말에 적어 그 화면이 알린다(bulk)
    bulk = bool(fmt == "rmlist" and sub == root and fi.get("period_only"))
    # 이 묶음의 표(내보낼 때마다 다르다) — 노드용 조각이 옆에 남기는 ‘지운 줄의 기록’이 그 조각의 것인지 가린다:
    # 스크립트를 새로 받아 같은 폴더에 풀어도 예전 묶음의 기록을 제 것으로 읽지 않는다
    token = "%s%s" % (time.strftime("%Y%m%d%H%M%S"), os.urandom(4).hex()) if node else ""

    def sizes_now():
        """고르게 나누려면 낼 항목의 수를 먼저 알아야 한다 — 내는 것과 같은 규칙으로 한 번 센다(목록을 한 번 더 읽는다)."""
        if fmt == "csv":
            n = sum(1 for _ in iter_items(found_dir, sub, pidx, todo, files_only))
        else:
            info: dict = {}
            for _ in iter_bytes(found_dir, root, sub, pidx, fmt=fmt, todo=todo, files_only=files_only, prefix=prefix,
                                rm=rm, guard=guard, count_only=True, info=info):
                pass
            n = info.get("lines", 0)
        return part_sizes(n, nparts)

    if fmt == "csv":
        def opener():
            if nparts:                      # (세는 일은 내보내기 시작할 때 한다 — 준비 단계의 답을 붙잡지 않는다)
                def gen():
                    for b in csv_chunks(iter_csv(found_dir, root, sub, pidx, todo=todo, files_only=files_only,
                                                 prefix=prefix), sizes=sizes_now()):
                        yield b
                return gen()
            return csv_chunks(iter_csv(found_dir, root, sub, pidx, todo=todo, files_only=files_only, prefix=prefix), every)
    else:
        def opener():
            if nparts:
                def gen():
                    for b in iter_bytes(found_dir, root, sub, pidx, fmt=fmt, todo=todo, files_only=files_only,
                                        prefix=prefix, rm=rm, guard=guard, title=title, bulk=bulk, sizes=sizes_now(),
                                        node_id=token):
                        yield b
                return gen()
            return iter_bytes(found_dir, root, sub, pidx, fmt=fmt, todo=todo, files_only=files_only, prefix=prefix,
                              rm=rm, guard=guard, title=title, every=every, bulk=bulk)
    root_out, scope_out = _swap(root, root, prefix), _swap(sub, root, prefix)
    rml = {"root_out": root_out, "scope_out": scope_out, "every": every, "bulk": bulk}
    name = "found_scan%d%s" % (int(scan_id), SUFFIX[fmt])
    head = part_head(fmt, found_dir, title, rml) if how == "zip" else b""
    if node:
        # 조각이 크기 상한을 넘어 이어 담는 파일도 혼자 실행되게 — 같은 틀로 시작한다(이 조각의 줄 수는 모른다)
        best = split["parts"]              # 조각 수 — 항목이 요청한 개수보다 적으면 그만큼만(빼는 줄이 있으면 더 적을 수 있다)

        def cont_head(no, k):
            return node_head(no, best, 0, root_out=root_out, cmd=RM[rm], guard=guard, title=title, scope=scope_out,
                             swap=(root, prefix) if prefix else None, cont=k, ident="%s-%d-%d" % (token, no, k))
        head = cont_head
        stem = name[:-len(".sh")]
        split["extras"] = [(RUNNER_NAME, node_runner(stem, best)),
                           (README_NAME, node_readme(stem, best, root, root_out, scope_out, RM[rm], guard, title))]
    return dict(split, name=name, ctype=CTYPE[fmt], pack=how, fmt=fmt, lines=every, head=head, open=opener), None


def pack_plan(p: dict, info=None):
    """계획(plan · plan_deleted)대로 포장 → (받는 이름, Content-Type, 조각들). 내려받기와 서버에 저장이 이 한 곳을 쓴다 —
    두 길의 파일(이름·나눈 방식·내용)이 어긋나지 않는다. info(사전)를 주면 ZIP 일 때 끝에 {"parts": 담은 파일 수} 를 채운다."""
    by = bool(p.get("by_parts"))        # 개수로 나눠 담기(2.17.0) — 번호가 조각 번호다
    name, ptype, chunks = pack(p["open"](), p["name"], p["pack"], p["head"], numbered=bool(p.get("lines")) or by, info=info,
                               stable=by, head_on_next=not p.get("node"), extras=p.get("extras"))
    return name, ptype or p["ctype"], chunks


def plan_deleted(scan_id: int, found_dir: str, get):
    """지운 기록(줄별 결과가 있는 항목의 CSV) 내보내기의 준비 — plan() 과 같은 모양. get 에서는 compress 만 본다."""
    how, perr = pack_arg(get("compress"))
    if perr:
        return None, (400, perr)
    if (get("lines") or "").strip() not in ("", "0"):   # 조용히 무시하지 않는다 — 나뉜 줄 알고 받지 않게
        return None, (400, SPLIT_DELETED_WHY)
    if (get("parts") or "").strip() not in ("", "0"):
        return None, (400, PARTS_DELETED_WHY)
    if not os.path.isdir(found_dir):
        return None, (404, NO_DIR_WHY % ff.safe_text(found_dir))

    def opener():
        return csv_chunks(fdel.iter_result_csv(found_dir))
    return {"name": "deleted_scan%d.csv" % int(scan_id), "ctype": CTYPE["csv"], "pack": how, "fmt": "csv", "lines": 0,
            "head": fdel.RESULT_CSV_HEAD.encode("utf-8") if how == "zip" else b"", "open": opener}, None
