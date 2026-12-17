"""내보낸 목록으로 지우기 — rmlist(2.13.0).

사용자 요청: "파일 리스트를 export 하면 서버에 ssh 로 로그인 해서 실행해서 지우는 명령어 만들어줘. dry run 을 통해 검증을
하고 파일이 1억개 일때 분할로 export 하거나 단일 파일로 export 할때 파일 리스트를 읽어서 순차적으로 한번에 삭제하는 명령어를
만들고 아스키 메뉴로 삭제 상태를 모니터링 할 수 있게 해줘, 긴급 중단 하는 기능도 필요해".

    python3 -m isilon_usage rmlist <목록 …> --root <지울 수 있는 범위>

무엇을 읽는가 — '찾은 목록 내려받기 · 서버에 저장'(findexport)이 만든 파일을 그대로:
  · **콘솔 삭제 전용 목록**(``*_rmlist.tsv`` — 줄마다 크기·수정 시각(초)·소유자·경로, 머리말에 지울 수 있는 범위). 이것을 권한다:
    지우기 직전의 확인이 이 프로그램의 '지우기'와 **글자 그대로 같은 함수**(finddelete.check_one)이고, 이름이 바이트 그대로이며,
    범위(--root)를 따로 주지 않아도 된다
  · 경로 목록(줄마다 하나 ``*_paths.txt`` · NUL 구분 ``*_paths0.txt``)과 표(``*.csv``). 지우기 스크립트(``*.sh``)는 읽지 않는다
  · 압축한 것(``.gz`` · ``.zip``)도 풀지 않고 그대로. 줄 수로 나눠 담은 ZIP 은 안의 파일을 담긴 순서대로 이어 읽는다
  · 폴더(안의 목록 파일을 이름 순서로)나 파일 여러 개를 줘도 된다 — 준 순서대로 한 줄기로 읽는다
  · 메모리에 다 올리지 않는다(1MiB 씩). 1억 줄이어도 쓰는 메모리는 일꾼 수 × 묶음 크기에 달렸다

어떻게 지우는가 — 이 프로그램의 '지우기'(finddelete)와 같은 확인을 **같은 함수로** 한다:
  · ``--root`` 아래의 경로만. 폴더를 하나씩 **링크를 따라가지 않고** 연다(finddelete._Walker) — 폴더가 링크로 바뀌었으면 건너뛴다
  · **일반 파일만** 지운다(finddelete.lstat_one · unlink_one). 폴더·링크·특수 파일은 지우지 않는다
  · 콘솔 삭제 전용 목록·표(CSV)에는 크기·수정 시각·소유자가 있다 → 지우기 직전에 그 셋이 목록과 같은지 다시 본다(다르면
    건너뜀). 표의 수정 시각은 글자(이 서버의 시각)라 같은 시간대에서 돌려야 한다 — 전용 목록은 초라서 시간대와 상관없다
  · 경로 목록에는 경로뿐이다 → 일반 파일인지만 본다. 그 대신 ``--mtime-before`` 로 '이 시각 이후에 수정된 파일은 지우지
    않는다'를 걸 수 있다(기간으로 찾은 목록이면 그 기간의 끝을 준다)
  · **검증(dry run)을 먼저** 해야 지울 수 있다 — 같은 목록·같은 범위로 한 검증에서 지울 수 있는 파일이 하나라도 나와야
    한다. 지우기는 이번에 처리할 줄 수를 직접 입력해야 시작한다(화면에서, 또는 ``--confirm N``)
  · 처음 200개를 하나도 지우지 못하거나 지우지 못한 것이 절반을 넘으면 스스로 멈춘다(finddelete 와 같은 값)

어떻게 도는가:
  · 실제 일은 **따로 뜬 작업 프로세스**가 한다(새 세션 — SSH 가 끊겨도 계속 돈다). 화면은 상태 파일을 읽어 그릴 뿐이라
    닫았다가 같은 명령으로 다시 붙을 수 있다. 한 상태 폴더에 작업 프로세스는 하나(잠금 파일)
  · 순서: 세기(목록 전체를 한 번 읽는다 — 줄 수를 알고, 끊긴·깨진 압축 파일을 지우기 **전에** 걸러 낸다) → 검증 또는 지우기
  · 목록은 한 줄기로 차례로 읽고, 읽은 줄을 묶음(256개)으로 일꾼(기본 4)에게 준다. ``--workers 1`` 이면 한 줄씩 차례로
  · **긴급 중단**: 화면의 S(또는 Ctrl-C), 다른 터미널의 ``--stop``. 일꾼은 **파일 하나마다** 멈춤 표시를 본다 — 하던
    파일 하나만 끝내고 선다. 멈춘 자리는 정확히 적혀서(끝난 줄 구간) 이어서 하면 지운 줄을 다시 보지 않는다
  · 프로세스가 강제로 죽으면(kill -9 · 전원) 마지막으로 상태를 적은 뒤(1초마다 적는다)에 다룬 줄은 이어 할 때 다시 본다 —
    이미 지운 파일은 '이미 없음'으로 세어진다(다시 지우는 것은 없다)

상태 폴더(기본 ``<첫 목록>.rmlist``):
    job.json     마지막으로 시작한 작업의 조건       live.json   지금 상태(1초마다 — 화면이 읽는다)
    count.json   목록의 줄 수(파일마다)              dry.json · del.json   검증 · 지우기의 진행과 결과
    ctl          화면이 보내는 말(run · pause · stop)  lock        작업 프로세스가 쥐는 잠금
    dry_skipped.tsv · del_skipped.tsv   지우지 않은 줄과 까닭(100만 줄까지)
    retry_failed_rmlist.tsv · retry_failed.csv · retry_failed_paths0.txt   지우지 못한 줄만 다시 돌릴 수 있게 같은 형식으로
    report_dry.txt · report_del.txt · run.log · worker.log

이 프로그램의 화면(찾은 파일 목록 · 지우기 결과)에는 반영되지 않는다 — rmlist 는 내보낸 파일만 보고, 목록 폴더의 줄별
결과(``*.del``)를 건드리지 않는다. 다음 스캔에서 반영된다.
"""

import argparse
import csv
import gzip
import hashlib
import io
import json
import os
import queue
import re
import signal
import stat as _stat
import subprocess
import sys
import threading
import time
import traceback
import zipfile
import zlib

try:
    import fcntl
except ImportError:                  # 리눅스·유닉스가 아닌 곳
    fcntl = None

from . import __version__
from . import finddelete as fdel
from . import findexport as fx
from . import findfiles as ff
from . import rmlistui as ui
from .rmlistui import T

FORMATS = ("rmlist", "paths", "paths0", "csv")
MAGIC = fx.RMLIST_MAGIC.split(b" ")[0] + b" "       # b"#rmlist " — 뒤의 수는 판 번호
VERSION_OK = (b"1",)
KEYS = ("deleted", "ok", "gone", "changed", "notfile", "unsafe", "failed", "bad")
LOGGED = ("changed", "notfile", "unsafe", "failed", "bad")       # 건너뛴 기록에 남기는 결과
ACTIVE = ("starting", "counting", "running", "paused", "stopping")
BATCH = fdel.BATCH                   # 일꾼 하나가 한 번에 받는 줄 수
DEFAULT_WORKERS = fdel.DEFAULT_WORKERS
MAX_WORKERS = fdel.MAX_WORKERS
TRIAL = fdel.TRIAL                   # '먼저 100개만'
QUICK = 100                          # '검증 - 앞 100개'(2.20.2 — 사용자 요청: 10만 → 100. 범위 · 마운트 · 형식만 빨리 본다)
READ_BLOCK = 1 << 20                 # 목록을 읽는 크기
CSV_CHUNK = 2048
SAVE_EVERY = 1.0                     # 상태를 적는 간격(초)
CTL_POLL = 0.1                       # 화면이 보낸 말을 보는 간격(초)
HIST = 60                            # 속도 추이로 남기는 초 수
SKIP_LOG_MAX = 1000000               # 건너뛴 기록에 남기는 줄 수의 상한(넘는 것은 수만 센다)
REASONS_MAX = 64
SUGGEST_LINES = 100000               # --root 를 주지 않았을 때 공통 폴더를 찾아 보는 줄 수
RESUME_GRACE = 100000                # 이어 하는 작업이 '이미 없음'만 보고도 스스로 멈추지 않는 줄 수(위 _break_check)
CSV_HEAD0 = "경로"
REFUSE_ROOTS = ("/", "/etc", "/usr", "/bin", "/sbin", "/lib", "/lib64", "/boot", "/dev", "/proc", "/sys", "/run",
                "/var", "/root")

JOB, LIVE, COUNT, CTL, LOCK = "job.json", "live.json", "count.json", "ctl", "lock"
REC = {"dry": "dry.json", "del": "del.json"}
SKIP = {"dry": "dry_skipped.tsv", "del": "del_skipped.tsv"}
REPORT = {"dry": "report_dry.txt", "del": "report_del.txt"}
RETRY_TSV, RETRY_CSV, RETRY_P0 = "retry_failed_rmlist.tsv", "retry_failed.csv", "retry_failed_paths0.txt"
RUNLOG, WLOG = "run.log", "worker.log"

_CODE_KEY = {fdel.GONE: "gone", fdel.UNSAFE: "unsafe", fdel.FAILED: "failed"}
# 이름 뒤에는 나눈 번호(_0001)나 서버에 저장할 때 붙는 만든 때(_20261211-101500)가 올 수 있다. 이름으로 모르면 내용을 본다
_RE_FMT = ((re.compile(r"_rmlist[_0-9-]*\.tsv$"), "rmlist"), (re.compile(r"_paths0[_0-9-]*\.txt$"), "paths0"),
           (re.compile(r"_paths[_0-9-]*\.txt$"), "paths"),
           (re.compile(r"\.csv$"), "csv"), (re.compile(r"\.sh$"), "sh"))
_DIR_EXTS = (".tsv", ".txt", ".csv", ".zip", ".gz")
_UNESC = {b"n": b"\n", b"r": b"\r", b"\\": b"\\"}
_BOM = b"\xef\xbb\xbf"


class ListError(Exception):
    """목록을 읽을 수 없음(사람에게 보일 글)."""


# 끊기거나 깨진 압축(끝까지 받지 못한 파일 등) · 암호가 걸린 ZIP(RuntimeError) · 모르는 압축 방식(NotImplementedError)
BAD_PACK = (EOFError, zlib.error, zipfile.BadZipFile, RuntimeError, NotImplementedError)
MAX_LINE = 1 << 20                   # 줄 하나의 상한 — 넘으면 형식이 틀린 것이다(끝 표시가 없는 파일을 메모리에 쌓지 않는다)


# ---------------------------------------------------------------- 작은 것들

def read_json(path: str):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            v = json.load(fh)
    except (OSError, ValueError):
        return None
    return v if isinstance(v, dict) else None


def write_json(path: str, obj: dict, sync: bool = False) -> None:
    """임시 이름으로 쓰고 바꿔 끼운다 — 읽는 쪽은 늘 온전한 파일을 본다."""
    tmp = "%s.tmp%d" % (path, os.getpid())
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        data = json.dumps(obj, ensure_ascii=True).encode("ascii")
        while data:
            data = data[os.write(fd, data):]
        if sync:
            os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, path)


def say(text: str = "", err: bool = False) -> None:
    """한 줄 출력 — 터미널이 못 쓰는 글자가 있어도 죽지 않는다(Python 3.6 + LANG=C)."""
    out = sys.stderr if err else sys.stdout
    # 파일 이름의 제어 글자(터미널을 움직이는 글자)는 ? 로 — 경로는 NAS 를 쓰는 누구나 지을 수 있다
    text = "\n".join(ui.clean(ln) for ln in str(text).split("\n"))
    try:
        try:
            out.write(text + "\n")
        except UnicodeEncodeError:
            enc = getattr(out, "encoding", None) or "ascii"
            out.write(text.encode(enc, "backslashreplace").decode(enc) + "\n")
        out.flush()
    except BrokenPipeError:              # 받는 쪽이 닫았다(| head) — 남은 출력은 버린다
        try:
            os.dup2(os.open(os.devnull, os.O_WRONLY), out.fileno())
        except (OSError, ValueError, AttributeError):
            pass


def shq(text: str) -> str:
    """셸에 그대로 붙여 넣을 수 있게 작은따옴표로 감싼다(' 는 '\\'' 로) — 화면에 적어 주는 명령에 쓴다."""
    return "'" + str(text).replace("'", "'\\''") + "'"


def _natural(name: str) -> list:
    return [(0, int(t)) if t.isdigit() else (1, t) for t in re.split(r"(\d+)", name)]


def _esc(b: bytes) -> bytes:
    """건너뛴 기록의 경로 칸 — 역슬래시·탭·줄바꿈만 바꿔 한 줄에 둔다."""
    return b.replace(b"\\", b"\\\\").replace(b"\t", b"\\t").replace(b"\n", b"\\n").replace(b"\r", b"\\r")


def parse_when(text):
    """--mtime-before 의 시각(이 서버의 시각) → 초. 'none' 은 없음."""
    s = str(text or "").strip()
    if not s or s.lower() == "none":
        return None
    for f in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M", "%Y-%m-%d"):
        try:
            return time.mktime(time.strptime(s, f))
        except (ValueError, OverflowError):
            continue
    raise ListError(T("--mtime-before 의 시각을 읽을 수 없습니다: %s (예: 2025-01-01 또는 '2025-01-01 00:00:00')") % s)


def _tz_delta(mtext: str, mtime) -> int:
    """표의 수정 시각과 파일의 수정 시각이 '정확히 몇 시간' 어긋났는가(시간대가 다른 서버에서 돌릴 때) — 아니면 0."""
    try:
        t = time.mktime(time.strptime(mtext, "%Y-%m-%d %H:%M:%S"))
    except (ValueError, OverflowError, TypeError):
        return 0
    d = int(mtime) - int(t)
    return d if d and d % 900 == 0 and abs(d) <= 50400 else 0


# ---------------------------------------------------------------- 목록 읽기

def _fmt_of_name(name: str):
    low = name.lower()
    if low.endswith(".gz"):
        low = low[:-3]
    for rx, fmt in _RE_FMT:
        if rx.search(low):
            return fmt
    return None


def _sniff(head: bytes) -> str:
    if head.startswith(_BOM):
        head = head[len(_BOM):]
    if head.startswith(MAGIC):
        return "rmlist"
    if head.startswith(b"#!"):
        return "sh"
    if head.startswith(CSV_HEAD0.encode("utf-8") + b","):
        return "csv"
    return "paths0" if b"\0" in head else "paths"


class _Opened(object):
    """목록 파일 하나(ZIP 안의 파일 · gzip · 그대로)를 바이트 흐름으로 연다."""

    def __init__(self, src: dict) -> None:
        self.src = src
        self._close = []

    def __enter__(self):
        p = self.src["path"]
        if self.src.get("member") is not None:
            zf = zipfile.ZipFile(p)
            self._close.append(zf)
            infos = zf.infolist()
            zi = self.src.get("zi")
            # 담긴 차례로 연다 — 이름으로 열면 이름이 같은 항목이 둘일 때 늘 마지막 것이 열린다
            info = infos[zi] if (type(zi) is int and 0 <= zi < len(infos) and infos[zi].filename == self.src["member"]) else self.src["member"]
            fh = zf.open(info)
            self._close.append(fh)
            return fh
        raw = open(p, "rb")
        self._close.append(raw)
        magic = raw.read(2)
        raw.seek(0)
        if magic == b"\x1f\x8b":
            fh = gzip.GzipFile(fileobj=raw, mode="rb")
            self._close.append(fh)
            return fh
        return raw

    def __exit__(self, *exc) -> None:
        for x in reversed(self._close):
            try:
                x.close()
            except Exception:  # noqa: BLE001 — 닫다가 난 오류는 읽기 결과를 바꾸지 않는다
                pass


def _src(path: str, member, fmt, size: int, zi=None) -> dict:
    name = member if member is not None else os.path.basename(path)
    f = fmt or _fmt_of_name(name)
    src = {"path": path, "member": member, "fmt": f, "size": int(size),
           "label": os.path.basename(path) + ((":" + member) if member is not None else "")}
    if zi is not None:
        src["zi"] = zi
    if f is None or f == "rmlist":
        try:
            with _Opened(src) as fh:
                head = fh.read(65536)
        except BAD_PACK + (OSError,) as e:
            raise ListError(T("목록을 끝까지 읽지 못했습니다 - 받다가 끊겼거나 깨진 압축 파일입니다: %s (%s)")
                            % (src["label"], "%s: %s" % (type(e).__name__, e)))
        if f is None:
            src["fmt"] = _sniff(head)
        if src["fmt"] == "rmlist":
            _read_head(src, head)
    if src["fmt"] == "sh":
        raise ListError(T("지우기 스크립트(.sh)는 읽지 않습니다 - 경로 목록이나 표(CSV)로 내보낸 파일을 주세요: %s") % src["label"])
    return src


def untsv(b: bytes) -> bytes:
    """콘솔 삭제 전용 목록의 경로 칸을 원래 바이트로(findexport.tsv_path 의 반대)."""
    if b"\\" not in b:
        return b
    return re.sub(rb"\\(.)", lambda m: _UNESC.get(m.group(1), m.group(0)), b, flags=re.S)


def _read_head(src: dict, head: bytes) -> None:
    """콘솔 삭제 전용 목록의 머리말(# 줄들)에서 판 번호 · 지울 수 있는 범위(#root=) · 기간만 목록 표시(#bulk=1)를 읽는다."""
    if head.startswith(_BOM):
        head = head[len(_BOM):]
    lines = head.split(b"\n")
    first = lines[0].rstrip(b"\r") if lines else b""
    if not first.startswith(MAGIC) or first[len(MAGIC):].strip() not in VERSION_OK:
        raise ListError(T("콘솔 삭제 전용 목록이 아니거나 이 판이 모르는 형식입니다: %s") % src["label"])
    for ln in lines[1:]:
        ln = ln.rstrip(b"\r")
        if not ln.startswith(b"#"):
            break
        if ln.startswith(b"#root="):
            src["root"] = os.fsdecode(untsv(ln[6:]))
        elif ln.startswith(b"#bulk=1"):
            src["bulk"] = True


def expand(lists, fmt=None) -> tuple:
    """받은 목록(파일·폴더 여럿) → (파일들 [[경로, 크기, 수정 시각(ns)]], 읽을 차례 [{path, member, fmt, label, size}])."""
    if fmt is not None and fmt not in FORMATS:
        raise ListError(T("--format 은 paths · paths0 · csv 가운데 하나여야 합니다."))
    files, sources = [], []
    for raw in lists:
        p = os.path.abspath(raw)
        if os.path.isdir(p):
            names = sorted((n for n in os.listdir(p) if not n.startswith(".") and n.lower().endswith(_DIR_EXTS)
                            and os.path.isfile(os.path.join(p, n))), key=_natural)
            if not names:
                raise ListError(T("폴더에 목록 파일(.txt · .csv · .zip · .gz)이 없습니다: %s") % p)
            paths = [os.path.join(p, n) for n in names]
        elif os.path.isfile(p):
            paths = [p]
        else:
            raise ListError(T("목록 파일이 없습니다: %s") % p)
        for f in paths:
            st = os.stat(f)
            files.append([f, st.st_size, st.st_mtime_ns])
            if f.lower().endswith(".zip"):
                try:
                    with zipfile.ZipFile(f) as zf:
                        infos = [(k, i) for k, i in enumerate(zf.infolist()) if not i.filename.endswith("/")]
                except (zipfile.BadZipFile, OSError) as e:
                    raise ListError(T("ZIP 파일을 열 수 없습니다(끝까지 받지 못한 파일일 수 있습니다): %s (%s)") % (f, e))
                if not infos:
                    raise ListError(T("ZIP 파일이 비어 있습니다: %s") % f)
                for k, i in infos:                   # 담긴 순서 = 목록의 순서(이름 순서가 아니다 — _2 … _10)
                    sources.append(_src(f, i.filename, fmt, i.compress_size, zi=k))
            else:
                try:
                    sources.append(_src(f, None, fmt, st.st_size))
                except OSError as e:
                    raise ListError(T("목록 파일을 열 수 없습니다: %s (%s)") % (f, e))
    if not sources:
        raise ListError(T("목록 파일이 없습니다: %s") % "")
    return files, sources


def fingerprint(files, fmt) -> str:
    """목록의 지문 — 파일의 경로·크기·수정 시각이 하나라도 바뀌면 다른 목록이다(검증부터 다시)."""
    h = hashlib.sha1(json.dumps([files, fmt], ensure_ascii=True).encode("ascii"))
    return h.hexdigest()[:16]


def iter_chunks(src: dict):
    """목록 파일 하나를 줄 묶음(목록)으로 차례로 낸다(_iter_chunks) — 읽다가 난 오류는 사람이 읽을 사유로 바꾼다.
    끊기거나 깨진 압축은 판마다 다른 오류로 온다(EOFError · zlib.error · BadZipFile · 3.6 의 gzip 은 그냥 OSError)."""
    try:
        for chunk in _iter_chunks(src):
            yield chunk
    except ListError:
        raise
    except BAD_PACK + (OSError,) as e:
        raise ListError(T("목록을 끝까지 읽지 못했습니다 - 받다가 끊겼거나 깨진 압축 파일입니다: %s (%s)")
                        % (src["label"], "%s: %s" % (type(e).__name__, e)))


def _iter_chunks(src: dict):
    """목록 파일 하나를 줄 묶음(목록)으로 차례로 낸다.
    경로 목록·콘솔 삭제 전용 목록의 줄은 바이트 그대로, 표의 줄은 칸의 목록. 읽을 때 걸러진 줄은 ("bad", 까닭, 원래 값) — 지우지 않고 센다.
    빈 줄은 줄로 세지 않는다. 끝 표시 없이 끝난 마지막 줄은 '끝이 잘린 줄'이다 — 내보낸 목록은 줄마다 끝 표시가 있으므로
    끝 표시가 없으면 받다가 끊긴 것이고, 잘린 경로가 다른 파일을 가리킬 수 있다."""
    fmt = src["fmt"]
    with _Opened(src) as fh:
        if fmt == "csv":
            tx = io.TextIOWrapper(fh, encoding="utf-8", errors="surrogateescape", newline="")
            buf, first = [], True
            try:
                for row in csv.reader(tx):
                    if first:
                        first = False
                        if row and row[0].lstrip("\ufeff") == CSV_HEAD0:
                            continue
                    if not row:
                        continue
                    buf.append(row)
                    if len(buf) >= CSV_CHUNK:
                        yield buf
                        buf = []
            except csv.Error as e:
                raise ListError(T("표(CSV)를 읽지 못했습니다: %s (%s)") % (src["label"], e))
            if buf:
                yield buf
            return
        sep = b"\0" if fmt == "paths0" else b"\n"
        tsv = fmt == "rmlist"
        rest = b""
        first = True
        while True:
            blk = fh.read(READ_BLOCK)
            if not blk:
                break
            buf = (rest + blk) if rest else blk
            if first:                                # 맨 앞의 BOM(메모장으로 고친 목록)은 줄의 일부가 아니다
                if len(buf) < len(_BOM) and _BOM.startswith(buf):
                    rest = buf
                    continue
                first = False
                if buf.startswith(_BOM):
                    buf = buf[len(_BOM):]
            parts = buf.split(sep)
            rest = parts.pop()
            if len(rest) > MAX_LINE:
                raise ListError(T("줄 하나가 너무 깁니다(%s 바이트 넘음) - 목록의 형식이 맞는지 확인하세요(--format): %s")
                                % (ui.num(MAX_LINE), src["label"]))
            if sep == b"\n" and b"\r" in buf:
                parts = [x[:-1] if x[-1:] == b"\r" else x for x in parts]
            if tsv:                                  # 머리말·주석(#)은 줄로 세지 않는다
                parts = [x for x in parts if x and x[:1] != b"#"]
            elif b"" in parts:
                parts = [x for x in parts if x]
            if parts:
                yield parts
        if rest.strip(b"\r\n") and not (tsv and rest[:1] == b"#"):
            yield [("bad", "끝이 잘린 줄", rest)]


def suggest_root(sources, most: int = SUGGEST_LINES):
    """목록 앞부분의 경로들이 함께 든 폴더 → (폴더 또는 None, 본 줄 수)."""
    common, n = None, 0
    for src in sources:
        for chunk in iter_chunks(src):
            for e in chunk:
                if type(e) is tuple:
                    continue
                p = e[0] if src["fmt"] == "csv" else os.fsdecode(e.split(b"\t", 3)[-1] if src["fmt"] == "rmlist" else e)
                if p[:1] != "/":
                    continue
                comps = p.split("/")[1:-1]
                if common is None:
                    common = comps
                else:
                    k, m = 0, min(len(common), len(comps))
                    while k < m and common[k] == comps[k]:
                        k += 1
                    del common[k:]
                n += 1
            if n >= most:
                break
        if n >= most:
            break
    return (("/" + "/".join(common)) if common else None), n


def check_root(root: str) -> str:
    """--root 를 정리하고 확인한다 → 정리한 경로(문제가 있으면 ListError)."""
    if not root or not str(root).startswith("/"):
        raise ListError(T("--root 는 절대 경로여야 합니다: %s") % root)
    r = "/" + os.path.normpath(root).lstrip("/")     # normpath 는 맨 앞의 // 를 그대로 둔다(POSIX) — 하나로 줄인다
    real = os.path.realpath(r)                       # 링크로 돌아가는 이름(/bin → usr/bin)도 가려낸다
    for x in (r, real):
        if x in REFUSE_ROOTS or x.startswith(("/proc/", "/sys/", "/dev/")):
            raise ListError(T("--root 로 쓸 수 없는 경로입니다(시스템 폴더): %s") % r)
    if not os.path.isdir(r):
        raise ListError(T("--root 폴더가 없습니다(마운트를 확인하세요): %s") % r)
    return r


# ---------------------------------------------------------------- 잠금 · 제어

def _try_lock(sdir: str, create: bool = True):
    """작업 프로세스의 잠금을 쥐어 본다 → 쥐었으면 fd, 다른 프로세스가 쥐고 있으면 None."""
    fd = os.open(os.path.join(sdir, LOCK), os.O_RDWR | (os.O_CREAT if create else 0), 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    return fd


def is_running(sdir: str, strict: bool = False) -> bool:
    """이 상태 폴더의 작업 프로세스가 살아 있는가(잠금을 쥔 프로세스가 있는가). 살펴보기만 한다 — 아무것도 만들지 않는다.
    strict: 권한이 없어 알 수 없을 때 '없음'으로 답하지 않고 그 오류를 올린다."""
    try:
        fd = _try_lock(sdir, create=False)
    except FileNotFoundError:
        return False
    except OSError:
        if strict:
            raise
        return False
    if fd is None:
        return True
    os.close(fd)
    return False


def send_ctl(sdir: str, cmd: str) -> None:
    """작업 프로세스에 말을 보낸다: run(계속) · pause(일시정지) · stop(긴급 중단)."""
    p = os.path.join(sdir, CTL)
    tmp = "%s.tmp%d" % (p, os.getpid())
    with open(tmp, "w") as fh:
        fh.write(cmd)
    os.replace(tmp, p)


def _read_ctl(sdir: str) -> str:
    try:
        with open(os.path.join(sdir, CTL), "r") as fh:
            return fh.read(16).strip()
    except OSError:
        return ""


# ---------------------------------------------------------------- 작업 프로세스

class Engine(object):
    """작업 프로세스의 일 — 세기 → 검증 또는 지우기."""

    def __init__(self, sdir: str, job: dict) -> None:
        self.sdir = sdir
        self.job = job
        self.mode = job["mode"]
        self.root = job["root"]
        self.sources = job["sources"]
        self.before = job.get("before")
        self.workers = max(1, min(MAX_WORKERS, int(job.get("workers") or DEFAULT_WORKERS)))
        self.rate_cap = float(job["rate"]) if job.get("rate") else None
        self.limit = int(job["limit"]) if job.get("limit") else None
        self.keep_going = bool(job.get("keep_going"))
        self.stop = threading.Event()
        self.pause = threading.Event()
        self.ended = threading.Event()
        self.lock = threading.Lock()
        self.q = queue.Queue(maxsize=self.workers * 2)
        # 속도 상한이 있으면 묶음을 작게 나눈다(상한의 1/4 초치) — 묶음 하나가 통째로 나가므로, 크면 처음에 한꺼번에 나간다
        self.batch = BATCH if not self.rate_cap else max(1, min(BATCH, int(self.rate_cap // 4)))
        self.phase = "starting"
        self.final = None
        self.why = None
        self.note = None
        self.error = None
        self.total = None
        self.c = dict.fromkeys(KEYS, 0)
        self.bytes = 0
        self.pos = 0                    # 여기까지(이 번호 앞까지)의 줄은 모두 끝났다
        self.ranges = []                # 그 뒤에서 이미 끝난 줄 구간 [시작, 끝) — 이어 할 때 건너뛴다
        self.run_c = dict.fromkeys(KEYS, 0)
        self.run_done = 0
        self.reasons = {}
        self.tz = {}
        self.cur = ""
        self.hist = []
        self.rate = 0.0
        self.secs = 0.0
        self.first_started = time.time()
        self.runs = 1
        self.logged = 0
        self.dropped = 0
        self.count_view = {"src": 0, "nsrc": len(self.sources), "n": 0}
        self.src_i = 0
        self.tripped = False
        self.limited = False
        self.fresh = True
        self.root_fd = None
        self._fds = {}
        self._pace_t0 = None
        self._pace_n = 0

    # ---- 상태
    def _status(self) -> str:
        if self.final:
            return self.final
        if self.stop.is_set():
            return "stopping"
        if self.pause.is_set() and self.phase in ("counting", "running"):
            return "paused"
        return self.phase

    def _top_reasons(self) -> list:
        rs = sorted(self.reasons.items(), key=lambda kv: -kv[1][0])[:8]
        return [k.split("\t", 1) + [v[0], v[1]] for k, v in rs]

    def _save(self) -> None:
        with self.lock:
            c = dict(self.c)
            snap = {"pos": self.pos, "ranges": [list(r) for r in self.ranges], "bytes": self.bytes,
                    "reasons": self._top_reasons(), "tz": {str(k): v for k, v in self.tz.items()},
                    "logged": self.logged, "log_dropped": self.dropped, "cur": self.cur}
        status = self._status()
        done = sum(c.values())
        base = {"v": 1, "id": self.job["id"], "root": self.root, "before": self.before, "mode": self.mode,
                "status": status, "why": self.why, "note": self.note, "error": self.error, "total": self.total,
                "c": c, "done": done, "started": self.first_started, "updated": time.time(),
                "secs": round(self.secs, 1), "limit": self.limit, "runs": self.runs}
        base.update(snap)
        cur = base.pop("cur")
        live = dict(base)
        recent = self.hist[-30:]
        avg = (sum(recent) / len(recent)) if recent else 0.0
        left = (self.total - done) if self.total is not None else None
        if left is not None and self.limit:
            left = min(left, max(0, self.limit - self.run_done))
        live.update(pid=os.getpid(), rate=int(self.rate), avg=int(avg), hist=[int(x) for x in self.hist], cur=cur,
                    workers=self.workers, rate_cap=self.rate_cap, count=dict(self.count_view),
                    src={"i": self.src_i, "n": len(self.sources)},
                    eta=(int(left / avg) if (left is not None and avg > 0) else None))
        write_json(os.path.join(self.sdir, LIVE), live)     # 화면이 읽는 것 먼저 — 진행 기록을 못 써도 사유가 화면에 보인다
        if self.phase == "running":             # 검증·지우기의 진행 — 세는 동안에는 지난 기록을 덮지 않는다
            write_json(os.path.join(self.sdir, REC[self.mode]), base, sync=True)

    def _saver(self) -> None:
        last_t = time.monotonic()
        last_done = None
        while not self.ended.wait(SAVE_EVERY):
            now = time.monotonic()
            dt = max(1e-6, now - last_t)
            last_t = now
            with self.lock:
                done = sum(self.c.values())
            if self.phase == "running" and not self.pause.is_set():
                self.secs += dt
                if last_done is not None:
                    self.rate = max(0.0, (done - last_done) / dt)
                    self.hist.append(self.rate)
                    del self.hist[:-HIST]
            elif self.phase == "counting":
                self.secs += dt
            last_done = done
            try:
                self._save()
            except OSError as e:            # 진행을 적지 못하면 지우지 않는다(어디까지 했는지 모르게 된다)
                self.error = T("상태를 적지 못해 멈췄습니다(%s) - 상태 폴더의 빈 곳을 확인하세요") % (
                    "%s: %s" % (type(e).__name__, e.strerror or e))
                self.stop.set()

    def _control(self) -> None:
        while not self.ended.wait(CTL_POLL):
            cmd = _read_ctl(self.sdir)
            if cmd == "stop":
                if not self.stop.is_set():
                    self.why = self.why or "user"
                    self.stop.set()
            elif cmd == "pause":
                self.pause.set()
            elif cmd == "run":
                self.pause.clear()

    def _on_signal(self, *_a) -> None:
        self.why = self.why or "signal"
        self.stop.set()

    def _log_event(self, event: str, **kw) -> None:
        rec = {"t": round(time.time(), 1), "event": event, "mode": self.mode, "by": self.job.get("by"),
               "id": self.job.get("id"), "root": self.root}
        rec.update(kw)
        try:
            with open(os.path.join(self.sdir, RUNLOG), "a", encoding="ascii") as fh:
                fh.write(json.dumps(rec, ensure_ascii=True) + "\n")
        except OSError:
            pass

    # ---- 세기
    def _ensure_count(self):
        p = os.path.join(self.sdir, COUNT)
        rec = read_json(p)
        if (rec and rec.get("id") == self.job["id"] and rec.get("root") == self.root and rec.get("done")
                and isinstance(rec.get("per"), list) and len(rec["per"]) == len(self.sources)):
            return rec
        self.phase = "counting"
        t0 = time.monotonic()
        rootb = os.fsencode(self.root.rstrip("/") + "/")
        roots = self.root.rstrip("/") + "/"
        tab_root = b"\t" + rootb                    # 전용 목록의 경로 칸은 탭 뒤에서 시작한다
        per, total, outside, bad = [], 0, 0, 0
        for si, src in enumerate(self.sources):
            n = 0
            is_csv = src["fmt"] == "csv"
            for chunk in iter_chunks(src):
                if self.stop.is_set():
                    return None
                while self.pause.is_set() and not self.stop.is_set():
                    time.sleep(0.05)
                n += len(chunk)
                # 범위 밖의 줄 수 — 미리 알리는 값일 뿐이라 가볍게 센다(1억 줄에서 줄마다 칸을 나누면 몇 분이 든다).
                # 지울 때는 줄마다 폴더를 범위에서부터 열어 보므로 이 수와 상관없이 범위 밖은 지워지지 않는다
                if is_csv:
                    outside += sum(1 for row in chunk if not row[0].startswith(roots))
                    bad += sum(1 for row in chunk if len(row) < 4)
                elif src["fmt"] == "rmlist":
                    outside += sum(1 for x in chunk if type(x) is not tuple and tab_root not in x)
                    bad += sum(1 for x in chunk if type(x) is tuple)
                else:
                    outside += sum(1 for x in chunk if type(x) is not tuple and not x.startswith(rootb))
                    bad += sum(1 for x in chunk if type(x) is tuple)
                self.count_view = {"src": si, "nsrc": len(self.sources), "n": total + n}
            per.append(n)
            total += n
        rec = {"v": 1, "id": self.job["id"], "root": self.root, "done": True, "total": total, "per": per,
               "outside": outside, "bad": bad, "secs": round(time.monotonic() - t0, 1),
               "at": time.time()}
        write_json(p, rec, sync=True)
        return rec

    # ---- 이어 하기
    def _load_record(self, total: int) -> None:
        rec = read_json(os.path.join(self.sdir, REC[self.mode]))
        ok = (rec and not self.job.get("restart") and rec.get("id") == self.job["id"]
              and rec.get("root") == self.root and rec.get("before") == self.before
              and rec.get("status") != "done" and type(rec.get("pos")) is int and 0 <= rec["pos"] <= total
              and isinstance(rec.get("c"), dict))
        if ok:
            self.pos, self.ranges = rec["pos"], ranges_of(rec, total)
            for k in KEYS:
                v = rec["c"].get(k)
                self.c[k] = v if type(v) is int and v >= 0 else 0
            self.bytes = rec.get("bytes") if type(rec.get("bytes")) is int else 0
            self.secs = float(rec.get("secs") or 0.0)
            self.first_started = rec.get("started") or self.first_started
            self.runs = int(rec.get("runs") or 0) + 1
            self.logged = int(rec.get("logged") or 0)
            self.dropped = int(rec.get("log_dropped") or 0)
            for r in (rec.get("reasons") or []):
                if isinstance(r, list) and len(r) == 4:
                    self.reasons["%s\t%s" % (r[0], r[1])] = [int(r[2]), r[3]]
            self.fresh = False
            return
        for name in (SKIP[self.mode],) + ((RETRY_TSV, RETRY_CSV, RETRY_P0) if self.mode == "del" else ()):
            try:
                os.unlink(os.path.join(self.sdir, name))
            except OSError:
                pass

    # ---- 읽어서 나눠 주기
    def _put(self, item) -> bool:
        n = item[1] - item[0]
        while True:
            if self.stop.is_set():
                return False
            if self.pause.is_set():
                t = time.monotonic()
                while self.pause.is_set() and not self.stop.is_set():
                    time.sleep(0.05)
                if self._pace_t0 is not None:
                    self._pace_t0 += time.monotonic() - t      # 쉰 시간은 속도 상한의 셈에서 뺀다
                continue
            if self.rate_cap:
                now = time.monotonic()
                if self._pace_t0 is None:
                    self._pace_t0 = now
                due = self._pace_t0 + self._pace_n / self.rate_cap
                if now < due:
                    time.sleep(min(0.05, due - now))
                    continue
            try:
                self.q.put(item, timeout=0.1)
            except queue.Full:
                continue
            self._pace_n += n
            return True

    def _dispatch(self, per: list) -> None:
        start = self.pos
        holes = [list(r) for r in self.ranges]      # 이미 끝난 구간(시작할 때의 것) — 건너뛴다
        sent = 0
        idx = 0
        for si, src in enumerate(self.sources):
            n_src = per[si]
            if idx + n_src <= start:                # 이 파일은 통째로 끝났다 — 열지 않는다
                idx += n_src
                continue
            fmt = src["fmt"]
            self.src_i = si
            seen = 0
            for chunk in iter_chunks(src):
                n = len(chunk)
                a0 = idx + seen
                seen += n
                if a0 + n <= start:
                    continue
                j = max(0, start - a0)
                while j < n:
                    if self.stop.is_set():
                        return
                    k = min(n, j + self.batch)
                    a, b = a0 + j, a0 + k
                    for x, y in _outside(a, b, holes):
                        if self.limit is not None and sent + (y - x) > self.limit:
                            y = x + (self.limit - sent)
                        if y > x:
                            if not self._put((x, y, chunk[x - a0:y - a0], fmt)):
                                return
                            sent += y - x
                        if self.limit is not None and sent >= self.limit:
                            self.limited = True
                            return
                    j = k
            if seen != n_src:
                raise ListError(T("목록이 센 때와 다릅니다(%s: %d줄 -> %d줄) - 목록 파일이 바뀌었습니다. 검증부터 다시 하세요")
                                % (src["label"], n_src, seen))
            idx += n_src

    # ---- 일꾼
    def _one(self, w, e, fmt: str, tz: dict) -> tuple:
        """줄 하나 → (결과, 까닭, 크기, 경로 글)."""
        if type(e) is tuple:                        # 읽을 때 걸러진 줄
            raw = e[2]
            return "bad", e[1], 0, (os.fsdecode(raw) if isinstance(raw, bytes) else str(raw))
        meta = None
        if fmt == "rmlist":
            return self._one_exact(w, e)
        if fmt == "csv":
            path = e[0]
            if len(e) < 4:
                return "bad", "칸이 모자람", 0, path
            try:
                meta = (int(e[1]), e[2], int(e[3]))
            except ValueError:
                return "bad", "크기나 소유자 값이 숫자가 아님", 0, path
            try:
                path.encode("utf-8")
                lossy = "\ufffd" in path
            except UnicodeEncodeError:
                lossy = True
            if lossy:                               # 표는 UTF-8 이 아닌 이름을 바꾼 글자로 적는다 — 그 경로는 원래 이름이 아니다
                return "bad", "나타낼 수 없는 이름(표에는 바꾼 글자로 적힘)", 0, path
        else:
            path = os.fsdecode(e)
        if path[:1] != "/":
            return "bad", "절대 경로가 아님", 0, path
        i = path.rfind("/")
        dfd, code, emsg = w.enter(path[:i] or "/")
        if dfd is None:
            return _CODE_KEY[code], emsg, 0, path
        name = path[i + 1:]
        st, code, emsg = fdel.lstat_one(dfd, name)
        if st is None:
            return _CODE_KEY[code], emsg, 0, path
        if not _stat.S_ISREG(st.st_mode):
            kind = "폴더" if _stat.S_ISDIR(st.st_mode) else ("링크" if _stat.S_ISLNK(st.st_mode) else "특수 파일")
            return "notfile", kind, 0, path
        if meta is not None:
            if st.st_size != meta[0] or st.st_uid != meta[2]:
                return "changed", "크기나 소유자가 목록과 다름", 0, path
            if ff.when_text(int(st.st_mtime)) != meta[1]:
                d = _tz_delta(meta[1], st.st_mtime)
                if d:
                    tz[d] = tz.get(d, 0) + 1
                return "changed", "수정 시각이 목록과 다름", 0, path
        if self.before is not None and st.st_mtime >= self.before:
            return "changed", "기준 시각 뒤에 수정됨", 0, path
        if self.mode != "del":
            return "ok", None, st.st_size, path
        code, emsg = fdel.unlink_one(dfd, name)
        if code == fdel.DELETED:
            return "deleted", None, st.st_size, path
        return _CODE_KEY[code], emsg, 0, path

    def _one_exact(self, w, e: bytes) -> tuple:
        """콘솔 삭제 전용 목록의 줄 하나 — 확인은 이 프로그램의 '지우기'와 같은 함수(finddelete.check_one · unlink_one)."""
        cells = e.split(b"\t", 3)
        path = os.fsdecode(untsv(cells[-1]))
        if len(cells) != 4:
            return "bad", "칸이 모자람", 0, path
        try:
            size, mtime, uid = int(cells[0]), int(cells[1]), int(cells[2])
        except ValueError:
            return "bad", "크기나 소유자 값이 숫자가 아님", 0, path
        if path[:1] != "/":
            return "bad", "절대 경로가 아님", 0, path
        i = path.rfind("/")
        dfd, code, emsg = w.enter(path[:i] or "/")
        if dfd is None:
            return _CODE_KEY[code], emsg, 0, path
        name = path[i + 1:]
        code, emsg = fdel.check_one(dfd, name, size, mtime, uid)
        if code == fdel.CHANGED:                    # 무엇이 다른지는 기록에 남길 글로만 쓴다(지울지는 위에서 정해졌다)
            st, _c, _e = fdel.lstat_one(dfd, name)
            if st is not None and not _stat.S_ISREG(st.st_mode):
                kind = "폴더" if _stat.S_ISDIR(st.st_mode) else ("링크" if _stat.S_ISLNK(st.st_mode) else "특수 파일")
                return "notfile", kind, 0, path
            if st is not None and (st.st_size != size or st.st_uid != uid):
                return "changed", "크기나 소유자가 목록과 다름", 0, path
            return "changed", "수정 시각이 목록과 다름", 0, path
        if code != fdel.UNTOUCHED:
            return _CODE_KEY[code], emsg, 0, path
        if self.before is not None and mtime >= self.before:
            return "changed", "기준 시각 뒤에 수정됨", 0, path
        if self.mode != "del":
            return "ok", None, size, path
        code, emsg = fdel.unlink_one(dfd, name)
        if code == fdel.DELETED:
            return "deleted", None, size, path
        return _CODE_KEY[code], emsg, 0, path

    def _work(self) -> None:
        w = fdel._Walker(self.root_fd, self.root)
        try:
            while True:
                item = self.q.get()
                if item is None:
                    return
                if self.stop.is_set():
                    continue                        # 멈추는 중 — 받은 묶음은 손대지 않고 버린다(이어 할 때 다시 받는다)
                try:
                    self._batch(w, item)
                except Exception as e:  # noqa: BLE001 — 모르는 오류면 더 지우지 않는다
                    traceback.print_exc()
                    self.error = self.error or ("%s: %s" % (type(e).__name__, e))
                    self.stop.set()
        finally:
            w.close()

    def _batch(self, w, item) -> None:
        a, _b, entries, fmt = item
        while self.pause.is_set() and not self.stop.is_set():
            time.sleep(0.05)
        acc, reasons, tz = {}, {}, {}
        logs, retry_csv, retry_p0, retry_tsv = [], [], [], []
        nbytes = k = 0
        last = None
        stop = self.stop
        for e in entries:
            if stop.is_set():                       # 긴급 중단 — 파일 하나마다 본다
                break
            key, why, size, path = self._one(w, e, fmt, tz)
            acc[key] = acc.get(key, 0) + 1
            nbytes += size
            last = path
            k += 1
            if key in LOGGED:
                why = why or ""
                rk = "%s\t%s" % (key, why.split(": ", 1)[0] if why.startswith("폴더가 아님") else why)
                r = reasons.get(rk)
                if r is None:
                    reasons[rk] = [1, path]
                else:
                    r[0] += 1
                try:
                    pb = os.fsencode(path)
                except (UnicodeError, ValueError):
                    pb = path.encode("utf-8", "replace")
                logs.append(key.encode("ascii") + b"\t" + why.encode("utf-8", "replace").replace(b"\t", b" ")
                            + b"\t" + _esc(pb) + b"\n")
                if key == "failed" and self.mode == "del" and type(e) is not tuple:
                    if fmt == "csv":
                        retry_csv.append("%s,%s,%s,%s\r\n" % (ff.csv_cell(e[0]), e[1], e[2], e[3]))
                    elif fmt == "rmlist":
                        retry_tsv.append(e + b"\n")
                    else:
                        retry_p0.append(e + b"\0")
        with self.lock:
            for key, n in acc.items():
                self.c[key] += n
                self.run_c[key] += n
            self.bytes += nbytes
            self.run_done += k
            if last is not None:
                self.cur = last
            for rk, (n, sample) in reasons.items():
                r = self.reasons.get(rk)
                if r is None:
                    if len(self.reasons) >= REASONS_MAX:
                        rk = rk.split("\t", 1)[0] + "\t기타"
                        r = self.reasons.get(rk)
                    if r is None:
                        self.reasons[rk] = [n, sample]
                        continue
                r[0] += n
            for d, n in tz.items():
                self.tz[d] = self.tz.get(d, 0) + n
            if k:
                self._mark(a, a + k)
            if logs:
                room = SKIP_LOG_MAX - self.logged
                if room < len(logs):
                    self.dropped += len(logs) - max(0, room)
                    logs = logs[:max(0, room)]
                if logs:
                    self._append(SKIP[self.mode], b"".join(logs))
                    self.logged += len(logs)
            if retry_csv:
                head = "" if os.path.exists(os.path.join(self.sdir, RETRY_CSV)) else (
                    "\ufeff%s,크기(바이트),수정한 날,소유자(uid)\r\n" % CSV_HEAD0)
                self._append(RETRY_CSV, (head + "".join(retry_csv)).encode("utf-8", "surrogateescape"))
            if retry_p0:
                self._append(RETRY_P0, b"".join(retry_p0))
            if retry_tsv:
                head = b"" if os.path.exists(os.path.join(self.sdir, RETRY_TSV)) else (
                    fx.RMLIST_MAGIC + b"\n#root=" + fx.tsv_path(os.fsencode(self.root)) + b"\n")
                self._append(RETRY_TSV, head + b"".join(retry_tsv))
            self._break_check()

    def _mark(self, a: int, b: int) -> None:
        """[a, b) 가 끝났다 — 끝난 구간을 합치고, 앞에서부터 이어진 만큼 pos 를 민다. (잠금 안에서)"""
        rs = self.ranges
        i = 0
        while i < len(rs) and rs[i][0] < a:
            i += 1
        rs.insert(i, [a, b])
        merged = []
        for s, e in rs:
            if merged and s <= merged[-1][1]:
                if e > merged[-1][1]:
                    merged[-1][1] = e
            else:
                merged.append([s, e])
        while merged and merged[0][0] <= self.pos:
            if merged[0][1] > self.pos:
                self.pos = merged[0][1]
            merged.pop(0)
        self.ranges = merged

    def _append(self, name: str, data: bytes) -> None:
        fd = self._fds.get(name)
        if fd is None:
            fd = os.open(os.path.join(self.sdir, name), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            self._fds[name] = fd
        while data:
            data = data[os.write(fd, data):]

    def _break_check(self) -> None:
        """스스로 멈춤(지우기만) — 지우기 기능과 같은 값(finddelete.BREAK_AFTER · BREAK_FAILS). (잠금 안에서)"""
        if self.mode != "del" or self.keep_going or self.tripped or self.stop.is_set():
            return
        r, done = self.run_c, self.run_done
        trip = None
        # 이어 하는 작업은 지난번에 상태를 적지 못한 줄(강제로 죽었을 때 — 마지막 1초쯤의 일)을 다시 본다. 그 줄은 '이미
        # 없음'이므로, 이어 할 때는 '이미 없음'만으로는 RESUME_GRACE 줄까지 멈추지 않는다(다른 결과는 처음과 같이 200줄)
        seen = done if (self.fresh or done >= RESUME_GRACE) else done - r["gone"]
        if seen >= fdel.BREAK_AFTER and r["deleted"] == 0:
            trip = (T("처음 %d줄을 하나도 지우지 못해 멈췄습니다(이미 없음 %d, 달라짐 %d, 지우지 못함 %d, 범위 밖 %d) - "
                      "마운트와 권한, 범위(--root)를 확인하세요. 그래도 계속하려면 --keep-going")
                    % (done, r["gone"], r["changed"], r["failed"], r["unsafe"]))
        elif r["failed"] >= fdel.BREAK_FAILS and r["failed"] * 2 > done:
            trip = (T("지우지 못한 파일이 절반을 넘어 멈췄습니다(%d / %d) - 권한을 확인하세요. 그래도 계속하려면 --keep-going")
                    % (r["failed"], done))
        if trip:
            self.tripped = True
            self.why = "break"
            self.note = trip
            self.stop.set()

    # ---- 전체 흐름
    def _process(self, count: dict) -> None:
        self.total = int(count["total"])
        self._load_record(self.total)
        need = self.job.get("need")
        if self.mode == "del" and need is not None:     # 확인받은 수만큼만 — 그 사이 다른 명령이 상태를 바꿨으면 지우지 않는다
            left = self.total - self.pos - sum(b - a for a, b in self.ranges)
            expect = min(left, self.limit) if self.limit else left
            if int(need) != expect:
                raise ListError(T("확인한 줄 수(%s)와 실제로 처리할 줄 수(%s)가 다릅니다 - 그 사이 상태가 바뀌었습니다. 다시 실행하세요.")
                                % (ui.num(need), ui.num(expect)))
        self.root_fd = os.open(self.root, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        self.phase = "running"
        self._log_event("start", total=self.total, pos=self.pos, limit=self.limit, workers=self.workers,
                        rate=self.rate_cap, fresh=self.fresh, before=self.before)
        ths = [threading.Thread(target=self._work, name="rmlist-%d" % i, daemon=True) for i in range(self.workers)]
        for t in ths:
            t.start()
        try:
            if self.pos < self.total:
                self._dispatch(count["per"])
        finally:
            for _ in ths:
                while any(t.is_alive() for t in ths):
                    try:
                        self.q.put(None, timeout=0.2)
                        break
                    except queue.Full:
                        continue
            for t in ths:
                t.join()

    def run(self) -> int:
        try:
            send_ctl(self.sdir, "run")              # 지난 작업이 남긴 말(stop 등)을 지운다
        except OSError:
            pass
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            try:
                signal.signal(sig, self._on_signal)
            except (ValueError, OSError):
                pass
        side = [threading.Thread(target=self._saver, name="rmlist-save", daemon=True),
                threading.Thread(target=self._control, name="rmlist-ctl", daemon=True)]
        try:
            self._save()
            for t in side:
                t.start()
            now = [[f, os.stat(f).st_size, os.stat(f).st_mtime_ns] for f, _s, _m in self.job["files"]]
            if now != self.job["files"]:
                raise ListError(T("목록 파일이 바뀌었습니다 - 명령을 다시 실행하세요(검증부터 다시 합니다)"))
            check_root(self.root)
            if self.mode == "del":                  # 화면을 거치지 않고 띄워도 검증 없이는 지우지 않는다
                dry = read_json(os.path.join(self.sdir, REC["dry"])) or {}
                if not (dry.get("id") == self.job["id"] and dry.get("root") == self.root and dry.get("status") != "error"
                        and dry.get("before") == self.before and int((dry.get("c") or {}).get("ok") or 0) > 0):
                    raise ListError(T("먼저 검증(--dry-run)을 하세요 - 같은 목록과 같은 범위로 한 검증이 있어야 지울 수 있습니다."))
            count = self._ensure_count()
            if count is not None and not self.stop.is_set():
                self._process(count)
        except ListError as e:
            self.error = str(e)
        except Exception as e:  # noqa: BLE001
            traceback.print_exc()
            self.error = self.error or ("%s: %s" % (type(e).__name__, getattr(e, "strerror", None) or e))
        if self.error:
            self.final = "error"
        elif self.stop.is_set():
            self.final = "stopped"
            self.why = self.why or "user"
        elif self.total is not None and self.pos >= self.total and not self.ranges:
            self.final = "done"
        else:
            self.final = "stopped"
            self.why = "limit" if self.limited else "incomplete"
        self.ended.set()
        for t in side:
            if t.is_alive():
                t.join()
        try:
            self._save()
        except OSError:
            traceback.print_exc()
        self._log_event("end", status=self.final, why=self.why, error=self.error, note=self.note, c=dict(self.c),
                        bytes=self.bytes, pos=self.pos, total=self.total, secs=round(self.secs, 1))
        try:
            rec = read_json(os.path.join(self.sdir, REC[self.mode]))
            if rec and self.total is not None:
                text = "\n".join(report_lines(self.job, read_json(os.path.join(self.sdir, COUNT)), rec, self.sdir))
                with open(os.path.join(self.sdir, REPORT[self.mode]), "w", encoding="utf-8") as fh:
                    fh.write(text + "\n")
        except (OSError, ValueError):
            traceback.print_exc()
        for fd in list(self._fds.values()) + ([self.root_fd] if self.root_fd is not None else []):
            try:
                os.close(fd)
            except OSError:
                pass
        if self.final == "done" or (self.final == "stopped" and self.why == "limit"):
            return 0
        return 1 if self.final == "error" else 3


def ranges_of(rec: dict, total) -> list:
    """기록에 적힌 '끝난 구간'들 — 알 수 없는 모양이면 전부 버린다(그 줄을 다시 본다: 이미 지운 것은 '이미 없음').
    작업 프로세스와 화면(남은 줄 수 = 확인으로 입력받는 수)이 같은 것을 쓴다."""
    out, last = [], rec.get("pos") if type(rec.get("pos")) is int else 0
    top = total if type(total) is int else float("inf")
    for r in (rec.get("ranges") or []):
        if (isinstance(r, list) and len(r) == 2 and type(r[0]) is int and type(r[1]) is int
                and last <= r[0] < r[1] <= top):
            out.append([r[0], r[1]])
            last = r[1]
        else:
            return []
    return out


def _outside(a: int, b: int, holes: list):
    """[a, b) 에서 holes(끝난 구간들, 차례로)에 들지 않는 부분들."""
    for s, e in holes:
        if e <= a:
            continue
        if s >= b:
            break
        if s > a:
            yield a, s
        a = max(a, e)
        if a >= b:
            return
    if a < b:
        yield a, b


def run_worker(sdir: str, nonce=None) -> int:
    """작업 프로세스의 들머리(--worker). 잠금을 쥐고, 상태 폴더의 job.json 대로 돈다.
    nonce: 띄운 쪽이 적은 조건의 표시 — job.json 의 것과 다르면(그 사이 다른 명령이 조건을 덮었다) 돌지 않는다."""
    if fcntl is None or not fdel.supported():
        return 1
    os.umask(0o077)
    fd = None
    for _ in range(20):                 # 화면이 잠금을 쥐어 보는 순간과 겹칠 수 있다 — 잠깐 다시 해 본다
        fd = _try_lock(sdir)
        if fd is not None:
            break
        time.sleep(0.1)
    if fd is None:
        sys.stderr.write("rmlist: 이 상태 폴더에서 이미 작업이 돌고 있습니다: %s\n" % sdir)
        return 4
    try:
        job = read_json(os.path.join(sdir, JOB))
        if not job or job.get("mode") not in REC or not job.get("root") or not job.get("sources"):
            sys.stderr.write("rmlist: 작업 조건(job.json)을 읽을 수 없습니다: %s\n" % sdir)
            return 2
        if nonce is not None and job.get("nonce") != nonce:
            sys.stderr.write("rmlist: 작업 조건이 그 사이 바뀌었습니다(다른 명령이 같은 때에 시작했습니다): %s\n" % sdir)
            return 5
        ui.set_lang(job.get("lang"))
        return Engine(sdir, job).run()
    finally:
        os.close(fd)


# ---------------------------------------------------------------- 결과 글

def level_of(sources) -> str:
    """지우기 직전의 확인 수준 — meta: 크기·수정 시각·소유자까지(전용 목록·표) · path: 일반 파일인지만(경로 목록) · mixed."""
    fmts = {s.get("fmt") for s in (sources or [])}
    rich = fmts & {"rmlist", "csv"}
    return "meta" if rich and rich == fmts else ("path" if not rich else "mixed")


def before_text(before) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(before)) if before is not None else ""


def report_lines(job: dict, count, rec: dict, sdir: str) -> list:
    """검증·지우기 결과 요약(글 줄들)."""
    mode = rec.get("mode") or job.get("mode")
    c = rec.get("c") or {}
    done = sum(int(v or 0) for v in c.values())
    total = rec.get("total")
    v = {"level": level_of(job.get("sources")), "before_text": before_text(rec.get("before"))}
    head = T("검증 결과 (지우지 않음)") if mode == "dry" else T("지우기 결과")
    st = rec.get("status")
    state = T("끝남") if st == "done" else (T("오류") if st == "error" else T("멈춤") + " - " + T(ui.WHY.get(rec.get("why"), "멈춤")))
    out = ["== rmlist: %s ==" % head,
           "%-10s %s" % (T("목록") + ":", ", ".join(os.path.basename(p) for p in (job.get("lists") or [])[:4])
                         + (" ..." if len(job.get("lists") or []) > 4 else "")),
           "%-10s %s" % (T("범위") + ":", rec.get("root")),
           "%-10s %s" % (T("확인") + ":", ui.level_text(v)),
           "%-10s %s  (%s / %s %s, %s %s)" % (T("상태") + ":", state, ui.num(done), ui.num(total), T("줄"), T("걸린 시간"),
                                             ui.dur_text(rec.get("secs")))]
    if rec.get("error"):
        out.append("%-10s %s" % (T("오류") + ":", rec["error"]))
    if rec.get("note"):
        out.append("%-10s %s" % (T("알림") + ":", rec["note"]))
    out.append("")
    for key, _ko, _style in ui.LABELS:
        if (key == "ok" and mode != "dry") or (key == "deleted" and mode == "dry"):
            continue
        n = int(c.get(key) or 0)
        extra = ("  (%s)" % ui.size_text(rec.get("bytes"))) if key in ("ok", "deleted") and rec.get("bytes") else ""
        out.append("  %s %15s%s" % (ui.lpad(ui.label_of(key, mode), 22), ui.num(n), extra))
    rs = rec.get("reasons") or []
    if rs:
        out += ["", T("까닭 (많은 순)") + ":"]
        for key, why, n, sample in rs[:8]:
            out.append("  %s: %s  x %s" % (ui.label_of(key, mode), ui.why_text(why), ui.num(n)))
            out.append("      %s %s" % (T("예") + ":", ui.clean(sample)))
    tz = sum(int(x or 0) for x in (rec.get("tz") or {}).values())
    if tz and tz * 2 >= int(c.get("changed") or 0):
        hours = sorted((rec.get("tz") or {}).items(), key=lambda kv: -int(kv[1]))[0][0]
        out += ["", T("!! 수정 시각이 정확히 %s시간 어긋난 파일이 %s개입니다 - 목록을 내보낸 서버와 시간대(TZ)가 다른 것 같습니다. "
                      "같은 시간대로 맞춰(예: TZ=Asia/Seoul) 다시 실행하세요.") % ("%+.2g" % (int(hours) / 3600.0), ui.num(tz))]
    if count and count.get("outside"):
        out += ["", T("!! 목록 %s줄 가운데 %s줄이 범위(--root) 밖입니다 - 그 줄은 지우지 않습니다.")
                % (ui.num(count.get("total")), ui.num(count["outside"]))]
    if rec.get("log_dropped"):
        out += ["", T("건너뛴 기록은 %s줄까지만 남겼습니다(%s줄은 수만 셌습니다).") % (ui.num(SKIP_LOG_MAX), ui.num(rec["log_dropped"]))]
    out.append("")
    for ko, name in (("건너뛴 기록", SKIP.get(mode)),) + (tuple(("다시 시도할 목록", n) for n in (RETRY_TSV, RETRY_CSV, RETRY_P0))
                                                      if mode == "del" else ()):
        p = os.path.join(sdir, name)
        if os.path.exists(p):
            out.append("%s: %s" % (T(ko), p))
    if mode == "dry" and st in ("done", "stopped") and int(c.get("ok") or 0) > 0:
        out += ["", T("다음: 같은 명령에 --delete 를 붙이거나, 메뉴에서 지우기를 고르세요.")]
    return out


# ---------------------------------------------------------------- 앞쪽(명령 · 화면)

class Ctx(object):
    """명령 한 번의 조건."""

    def __init__(self) -> None:
        self.sdir = None
        self.lists = []
        self.files = []
        self.sources = []
        self.fid = None
        self.fmt = None
        self.root = None
        self.before = None
        self.workers = DEFAULT_WORKERS
        self.rate = None
        self.keep_going = False
        self.by = ""
        self.color = False
        self.procs = []

    def reap(self) -> None:
        self.procs = [p for p in self.procs if p.poll() is None]


def _valid(rec, ctx: Ctx):
    """이 명령의 목록·범위·기준 시각으로 만든 기록인가 — 아니면 없는 것으로 본다."""
    if rec and rec.get("id") == ctx.fid and rec.get("root") == ctx.root and rec.get("before", ctx.before) == ctx.before:
        return rec
    return None


def build_view(ctx: Ctx) -> dict:
    """화면·상태 출력이 쓰는 한 장 — 상태 폴더의 파일들을 읽어 모은다."""
    sdir = ctx.sdir
    running = is_running(sdir)
    live = read_json(os.path.join(sdir, LIVE))
    if live and live.get("id") != ctx.fid and not running:
        live = None                             # 다른 목록의 지난 상태 — 도는 중이면 그것이 지금 도는 작업이라 그대로 보인다
    shown_root = (live.get("root") if (running and live and isinstance(live.get("root"), str)) else None) or ctx.root
    cnt = read_json(os.path.join(sdir, COUNT))
    if not (cnt and cnt.get("id") == ctx.fid and cnt.get("root") == ctx.root and cnt.get("done")):
        cnt = None
    dry = _valid(read_json(os.path.join(sdir, REC["dry"])), ctx)
    dele = _valid(read_json(os.path.join(sdir, REC["del"])), ctx)
    total = cnt.get("total") if cnt else None
    more = bool(dele and dele.get("status") != "done" and int(dele.get("done") or 0) > 0)
    done_del = (int(dele.get("pos") or 0) + sum(b - a for a, b in ranges_of(dele, total))) if dele else 0
    mode = (live or {}).get("mode")
    files = {"sdir": sdir, "runlog": os.path.join(sdir, RUNLOG)}
    for key, names in (("skip", (SKIP.get(mode or "del"), SKIP["dry"])), ("retry", (RETRY_TSV, RETRY_CSV, RETRY_P0)),
                       ("report", (REPORT.get(mode or "del"), REPORT["dry"]))):
        for n in names:
            if n and os.path.exists(os.path.join(sdir, n)):
                files[key] = os.path.join(sdir, n)
                break
    label = os.path.basename(ctx.lists[0].rstrip("/")) if ctx.lists else ""
    if len(ctx.lists) > 1:
        label += " +%d" % (len(ctx.lists) - 1)
    return {"version": __version__, "sdir": sdir, "lists_label": label, "nsrc": len(ctx.sources), "total": total,
            "root": shown_root, "level": level_of(ctx.sources), "before_text": before_text(ctx.before), "by": ctx.by,
            "running": running, "live": live, "count": cnt, "dry": dry, "del": dele,
            "can_delete": bool(cnt and dry and int((dry.get("c") or {}).get("ok") or 0) > 0),
            "del_resume": more, "del_next": (int(dele.get("pos") or 0) + 1) if more else None,
            "left": (max(0, total - done_del) if total is not None else None),
            "quick": QUICK, "trial": TRIAL, "files": files, "bulk": any(s.get("bulk") for s in ctx.sources)}


def gate(v: dict):
    """지울 수 있는가 → 안 되는 까닭(글) 또는 None."""
    if not v.get("count") or not v.get("dry"):
        return T("먼저 검증(--dry-run)을 하세요 - 같은 목록과 같은 범위로 한 검증이 있어야 지울 수 있습니다.")
    if v["dry"].get("status") == "error":
        return T("검증이 오류로 끝났습니다 - 검증을 다시 하세요.")
    if int((v["dry"].get("c") or {}).get("ok") or 0) <= 0:
        return T("검증에서 지울 수 있는 파일이 하나도 없었습니다 - 범위(--root), 마운트, 시간대를 확인하고 검증을 다시 하세요.")
    if not v.get("left"):
        return T("남은 줄이 없습니다 - 목록 전체를 이미 처리했습니다(처음부터 다시 하려면 --restart).")
    return None


def need_of(v: dict, limit=None, restart: bool = False) -> int:
    """이번에 처리할 줄 수 — 확인으로 입력받는 수."""
    left = int(v.get("total") or 0) if restart else int(v.get("left") or 0)
    return min(left, int(limit)) if limit else left


def make_job(ctx: Ctx, mode: str, limit=None, restart: bool = False, need=None) -> dict:
    """작업의 조건을 상태 폴더에 적는다(job.json) — 작업 프로세스가 이것만 보고 돈다.
    need: 사람이 확인으로 입력한 '이번에 처리할 줄 수' — 작업 프로세스가 제 계산과 같은지 다시 본다."""
    job = {"v": 1, "id": ctx.fid, "lists": ctx.lists, "files": ctx.files, "sources": ctx.sources, "fmt": ctx.fmt,
           "root": ctx.root, "before": ctx.before, "mode": mode, "limit": limit, "workers": ctx.workers,
           "rate": ctx.rate, "restart": bool(restart), "keep_going": ctx.keep_going, "lang": ui.LANG, "by": ctx.by,
           "at": time.time(), "nonce": "%016x" % int.from_bytes(os.urandom(8), "big"), "need": need}
    write_json(os.path.join(ctx.sdir, JOB), job, sync=True)
    write_json(os.path.join(ctx.sdir, LIVE), {"v": 1, "id": ctx.fid, "mode": mode, "status": "starting", "c": {},
                                               "limit": limit, "workers": ctx.workers, "rate_cap": ctx.rate})
    return job


def start_job(ctx: Ctx, mode: str, limit=None, restart: bool = False, need=None):
    """작업 프로세스를 띄운다 → 안 됐으면 까닭(글), 됐으면 None."""
    if is_running(ctx.sdir):
        return T("이미 작업이 돌고 있습니다.")
    job = make_job(ctx, mode, limit, restart, need)
    home = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env = dict(os.environ)
    env["PYTHONPATH"] = home + ((os.pathsep + env["PYTHONPATH"]) if env.get("PYTHONPATH") else "")
    with open(os.path.join(ctx.sdir, WLOG), "ab") as log:
        # --nonce: 작업 프로세스는 이 조건(job.json)으로만 돈다 — 두 터미널이 거의 동시에 시작해 조건 파일이 덮였으면 돌지 않는다
        proc = subprocess.Popen([sys.executable, "-m", "isilon_usage", "rmlist", "--worker", "--state", ctx.sdir,
                                 "--nonce", job["nonce"]],
                                stdin=subprocess.DEVNULL, stdout=log, stderr=log, env=env, cwd=home,
                                start_new_session=True)
    ctx.procs.append(proc)
    t0 = time.monotonic()
    while time.monotonic() - t0 < 60.0:              # 보통 0.2초쯤 — 장비가 아주 바쁠 때만 오래 걸린다
        rc = proc.poll()
        if rc is not None:
            lv = read_json(os.path.join(ctx.sdir, LIVE)) or {}
            if lv.get("status") in ("done", "stopped", "error"):
                return None                          # 아주 작은 목록 — 벌써 끝났다
            return T("작업 프로세스가 시작하지 못했습니다(코드 %s) - %s 를 보세요.") % (rc, os.path.join(ctx.sdir, WLOG))
        lv = read_json(os.path.join(ctx.sdir, LIVE)) or {}
        if lv.get("pid") == proc.pid:
            return None
        time.sleep(0.05)
    return None                                      # 아직 떠 있다 — 화면이 '시작하는 중'으로 보인다


def status_line(v: dict) -> str:
    lv = v.get("live") or {}
    mark, text, _style, _live = ui.status_of(v)
    c = lv.get("c") or {}
    mode = lv.get("mode")
    total = lv.get("total")
    done = int(lv.get("done") or 0)
    bits = ["[%s] %s %s" % (time.strftime("%H:%M:%S"), mark, text)]
    if total:
        bits.append("%5.1f%% %s/%s" % (100.0 * done / total, ui.num(done), ui.num(total)))
        bits.append("%s %s" % (ui.num(lv.get("rate") or 0), T("줄/초")))
    elif lv.get("status") == "counting":
        bits.append(T("%s줄 읽음") % ui.num((lv.get("count") or {}).get("n") or 0))
    for k in ("deleted", "ok", "gone", "changed", "notfile", "unsafe", "failed", "bad"):
        if c.get(k):
            bits.append("%s %s" % (ui.label_of(k, mode), ui.num(c[k])))
    if lv.get("eta") is not None and v.get("running"):
        bits.append("%s %s" % (T("남은 시간"), ui.dur_text(lv["eta"])))
    return "  ".join(bits)


def _code_of(v: dict) -> int:
    """끝난 작업의 종료 코드 — 0: 끝남(정한 줄 수만큼 하고 선 것도) · 1: 오류 · 3: 멈춤(긴급 중단 · 스스로 멈춤)."""
    lv = v.get("live") or {}
    st = lv.get("status")
    if st == "done" or (st == "stopped" and lv.get("why") == "limit"):
        return 0
    return 1 if st == "error" else 3


def _hint(ctx: Ctx) -> None:
    cmd = "python3 -m isilon_usage rmlist --state %s" % shq(ctx.sdir)
    say(T("작업은 계속 돕니다. 다시 보려면:  %s") % cmd)
    say(T("긴급 중단:  %s --stop") % cmd)


def follow_plain(ctx: Ctx, interval: float = 10.0) -> int:
    """터미널 화면 없이 — 진행을 줄로 찍으며 끝날 때까지 기다린다. Ctrl-C 는 긴급 중단."""
    last = 0.0
    v = build_view(ctx)
    while True:
        try:
            v = build_view(ctx)
            now = time.monotonic()
            if not v["running"] or now - last >= interval:
                say(status_line(v))
                last = now
            if not v["running"]:
                break
            ctx.reap()
            time.sleep(0.5)
        except KeyboardInterrupt:
            say(T("긴급 중단을 보냈습니다 - 하던 파일만 끝내고 멈춥니다."), err=True)
            send_ctl(ctx.sdir, "stop")
    mode = (v.get("live") or {}).get("mode")
    rec = v.get(mode) if mode else None
    if rec:
        say("")
        for ln in report_lines(read_json(os.path.join(ctx.sdir, JOB)) or {}, v.get("count"), rec, ctx.sdir):
            say(ln)
    elif (v.get("live") or {}).get("error"):
        say(T("오류") + ": " + str(v["live"]["error"]), err=True)
    return _code_of(v)


# ---- 화면(터미널)

def _monitor(term, ctx: Ctx) -> str:
    """모니터 → 'menu'(메뉴로) · 'quit'(나가기) · 'detach'(작업은 두고 화면만 닫기)."""
    panel = None
    to_menu = False
    while True:
        try:
            v = build_view(ctx)
            cols, rows = term.size()
            try:
                lines = ui.monitor_lines(v, cols, rows, ctx.color, True, panel)
            except Exception as e:  # noqa: BLE001 — 상태 파일은 다른 프로세스(다른 판일 수도)가 쓴다. 긴급 중단 글쇠는 살아 있어야 한다
                lines = ui.text_lines("RMLIST", [T("화면을 그리지 못했습니다(%s) - 작업은 그대로입니다. S: 긴급 중단, Q: 화면 닫기")
                                                 % ("%s: %s" % (type(e).__name__, e))], cols, rows, ctx.color, True)
            term.draw(lines)
            k = term.key(0.25)
        except KeyboardInterrupt:
            v = build_view(ctx)
            k = "s" if v["running"] else "q"
        ctx.reap()
        run = v["running"]
        if k in ("s", "ctrl-c") and run:
            send_ctl(ctx.sdir, "stop")
        elif k == "p" and run:
            send_ctl(ctx.sdir, "run" if (v.get("live") or {}).get("status") == "paused" else "pause")
        elif k == "l":
            panel = None if panel else "logs"
        elif k in ("q", "eof", "ctrl-c"):
            return "detach" if run else "quit"
        elif k in ("m", "enter", "esc"):
            # 화면은 상태 기록이 ‘끝’이면 [M] 메뉴를 보이는데, 작업 프로세스는 그 뒤 잠깐 더 마무리한다(2.16.1). 그 사이에 누른
            # 글쇠를 버리지 않는다 — 화면에 보인 판정(status_of)을 따르고, 프로세스가 끝나는 대로 메뉴로 간다
            # (예전에는 그 글쇠가 사라져, 다시 누르기 전까지 모니터에 머물렀다)
            try:
                shown_live = ui.status_of(v)[3]
            except Exception:  # noqa: BLE001
                shown_live = run
            if not run:
                return "menu"
            if not shown_live:
                to_menu = True
        if to_menu and not run:
            return "menu"


def _confirm(term, ctx: Ctx, need: int, what: str) -> bool:
    typed, msg = "", None
    while True:
        try:
            cols, rows = term.size()
            term.draw(ui.confirm_lines(build_view(ctx), need, what, typed, cols, ctx.color, True, msg, rows))
            k = term.key(0.5)
        except KeyboardInterrupt:
            return False
        if k is None:
            continue
        if k in ("esc", "q", "eof", "ctrl-c"):
            return False
        if k == "bs":
            typed = typed[:-1]
        elif k == "enter":
            if typed == str(need):
                return True
            typed, msg = "", T("수가 다릅니다. 다시 입력하세요.")
        elif len(k) == 1 and k.isdigit() and len(typed) < 15:
            typed += k
            msg = None


def _page(term, ctx: Ctx, title: str, body: list) -> None:
    while True:
        try:
            cols, rows = term.size()
            term.draw(ui.text_lines(title, body, cols, rows, ctx.color, True))
            if term.key(0.5) is not None:
                return
        except KeyboardInterrupt:
            return


def _results(ctx: Ctx, v: dict) -> list:
    job = read_json(os.path.join(ctx.sdir, JOB)) or {"lists": ctx.lists, "sources": ctx.sources}
    job = dict(job, lists=ctx.lists, sources=ctx.sources)
    body = []
    for mode in ("dry", "del"):
        if v.get(mode):
            body += report_lines(job, v.get("count"), v[mode], ctx.sdir) + [""]
    if not body:
        body = [T("아직 하지 않음"), ""]
    return body + ["%s: %s" % (T("상태 폴더"), ctx.sdir)]


def tui(ctx: Ctx, first=None) -> int:
    """아스키 메뉴와 모니터. first: 처음에 모니터부터 열 것인가."""
    term = ui.Term()
    detached = False
    old = {}

    def on_quit(signum, _frame):                 # 끝내라는 신호 — finally 가 터미널을 되돌리게 예외로 바꾼다
        raise SystemExit(128 + signum)

    def on_tstp(_signum, _frame):                # Ctrl-Z — 터미널을 되돌려 놓고 멈춘다
        term.leave()
        signal.signal(signal.SIGTSTP, signal.SIG_DFL)
        os.kill(os.getpid(), signal.SIGTSTP)

    def on_cont(_signum, _frame):                # fg — 화면을 다시 켠다
        signal.signal(signal.SIGTSTP, on_tstp)
        term.enter()
    try:
        for sig, h in ((signal.SIGTERM, on_quit), (signal.SIGHUP, on_quit), (signal.SIGQUIT, on_quit),
                       (signal.SIGTSTP, on_tstp), (signal.SIGCONT, on_cont)):
            try:
                old[sig] = signal.signal(sig, h)
            except (ValueError, OSError):
                pass
        term.enter()
        show = bool(first)
        msg = None
        while True:
            if show or is_running(ctx.sdir):
                r = _monitor(term, ctx)
                show = False
                if r == "detach":
                    detached = True
                    return 0
                if r == "quit":
                    return _code_of(build_view(ctx))
                continue
            try:
                v = build_view(ctx)
                cols, rows = term.size()
                try:
                    lines = ui.menu_lines(v, cols, rows, ctx.color, True, msg)
                except Exception as e:  # noqa: BLE001 — 상태 폴더의 기록이 깨져 있어도 메뉴는 뜬다
                    lines = ui.text_lines("RMLIST", ["%s: %s" % (type(e).__name__, e)], cols, rows, ctx.color, True)
                term.draw(lines)
                k = term.key(0.5)
            except KeyboardInterrupt:
                return 0
            ctx.reap()
            if k is None:
                continue
            msg = None
            if k in ("0", "q", "esc", "eof", "ctrl-c"):
                return 0
            if k in ("1", "2"):
                msg = start_job(ctx, "dry", QUICK if k == "2" else None, restart=(k == "2"))
                show = msg is None
            elif k in ("3", "4"):
                why = gate(v)
                if why:
                    msg = why
                    continue
                limit = TRIAL if k == "3" else None
                need = need_of(v, limit)
                what = (T("먼저 %d개만 지우기") % TRIAL) if limit else (T("이어서 지우기") if v["del_resume"]
                                                                        else T("전부 지우기"))
                if _confirm(term, ctx, need, what):
                    v2 = build_view(ctx)             # 확인하는 사이에 다른 명령이 상태를 바꿨는가
                    if gate(v2) or need_of(v2, limit) != need:
                        msg = T("상황이 바뀌었습니다 - 다시 확인하세요.")
                        continue
                    msg = start_job(ctx, "del", limit, need=need)
                    show = msg is None
            elif k == "5":
                _page(term, ctx, T("결과와 기록"), _results(ctx, v))
    finally:
        term.leave()
        for sig, h in old.items():
            try:
                signal.signal(sig, h)
            except (ValueError, OSError, TypeError):
                pass
        if detached:
            _hint(ctx)


# ---- 명령

def add_arguments(p) -> None:
    p.add_argument("lists", nargs="*", metavar="LIST",
                   help="내보낸 목록 파일(경로 목록·표, .gz/.zip 그대로) 또는 그런 파일이 든 폴더. 여럿이면 준 순서대로")
    p.add_argument("--root", default=None,
                   help="지울 수 있는 범위(스캔 경로) — 이 폴더 아래의 경로만 지운다. 콘솔 삭제 전용 목록은 머리말에 적혀 있어 "
                        "주지 않아도 되고, 경로 목록·표에는 꼭 줘야 한다")
    p.add_argument("--state", default=None, help="상태 폴더(기본: <첫 목록>.rmlist)")
    p.add_argument("--dry-run", action="store_true", help="검증 — 지우지 않고 같은 확인만 한다")
    p.add_argument("--delete", action="store_true", help="지운다(같은 목록·범위로 한 검증이 먼저 있어야 한다)")
    p.add_argument("--confirm", type=int, default=None, metavar="N", help="--delete 의 확인: 이번에 처리할 줄 수")
    p.add_argument("--limit", type=int, default=None, metavar="N", help="앞에서부터(이어 할 때는 멈춘 자리부터) N줄만")
    p.add_argument("--restart", action="store_true", help="멈춘 자리에서 잇지 않고 목록의 처음부터 다시")
    p.add_argument("--workers", type=int, default=DEFAULT_WORKERS, help="동시에 지우는 일꾼 수(기본 %d, 1이면 한 줄씩 차례로)" % DEFAULT_WORKERS)
    p.add_argument("--rate", type=float, default=None, metavar="N", help="1초에 N줄까지(기본: 상한 없음)")
    p.add_argument("--mtime-before", default=None, metavar="WHEN",
                   help="이 시각(서버 시각, 예: 2025-01-01) 이후에 수정된 파일은 지우지 않는다. none = 걸지 않음")
    p.add_argument("--format", default=None, choices=FORMATS, help="목록의 형식을 직접 정한다(기본: 이름·내용으로 판단)")
    p.add_argument("--keep-going", action="store_true", help="스스로 멈춤(처음 200줄을 하나도 못 지움 등)을 끈다")
    p.add_argument("--status", action="store_true", help="지금 상태를 한 번 출력하고 끝낸다")
    p.add_argument("--json", action="store_true", help="--status 를 JSON 으로")
    p.add_argument("--stop", action="store_true", help="긴급 중단 — 돌고 있는 작업을 멈춘다(다른 터미널에서)")
    p.add_argument("--pause", action="store_true", help="돌고 있는 작업을 일시정지")
    p.add_argument("--unpause", action="store_true", help="일시정지를 푼다")
    p.add_argument("--detach", action="store_true", help="작업을 시작하고 곧바로 돌아온다(화면을 열지 않는다)")
    p.add_argument("--no-tui", action="store_true", help="화면 대신 진행을 줄로 출력한다")
    p.add_argument("--interval", type=float, default=10.0, help="--no-tui 의 출력 간격(초, 기본 10)")
    p.add_argument("--lang", default=None, choices=("ko", "en"), help="화면의 말(기본: 터미널이 UTF-8 이면 한글)")
    p.add_argument("--no-color", action="store_true", help="색을 쓰지 않는다")
    p.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--nonce", default=None, help=argparse.SUPPRESS)


def _state_dir(args):
    if args.state:
        return os.path.abspath(args.state)
    if args.lists:
        return os.path.abspath(args.lists[0]).rstrip("/") + ".rmlist"
    return None


def _prepare(args, sdir: str) -> Ctx:
    """명령의 조건을 모은다(목록 확인 · 범위 확인) — 문제가 있으면 ListError."""
    ctx = Ctx()
    ctx.sdir = sdir
    prev = read_json(os.path.join(sdir, JOB)) or {}
    lists = [os.path.abspath(x) for x in args.lists] or list(prev.get("lists") or [])
    if not lists:
        raise ListError(T("목록 파일을 주세요:  python3 -m isilon_usage rmlist <목록> --root <범위>"))
    ctx.lists = lists
    ctx.fmt = args.format or (prev.get("fmt") if not args.lists else None)
    ctx.files, ctx.sources = expand(lists, ctx.fmt)
    ctx.fid = fingerprint(ctx.files, ctx.fmt)
    same = prev.get("id") == ctx.fid
    root = args.root or (prev.get("root") if same else None)
    if not root:                                 # 콘솔 삭제 전용 목록은 머리말에 범위(스캔 경로)가 적혀 있다
        heads = {s.get("root") for s in ctx.sources}
        if len(heads) == 1 and None not in heads and all(s["fmt"] == "rmlist" for s in ctx.sources):
            root = heads.pop()
    if not root:
        guess, n = suggest_root(ctx.sources)
        more = ""
        if guess and guess != "/":
            # 폴더 이름은 NAS 를 쓰는 누구나 지을 수 있다 — 적어 주는 명령은 셸에 그대로 붙여 넣어도 그 이름일 뿐이어야 한다
            more = "\n" + (T("목록 앞부분 %s줄의 경로가 함께 든 폴더는 %s 입니다. 맞으면:  --root %s") % (ui.num(n), guess, shq(guess))
                           if ui.clean(guess) == guess
                           else T("목록의 공통 폴더 이름에 화면에 적을 수 없는 글자가 있습니다 - --root 를 직접 주세요."))
        raise ListError(T("--root(지울 수 있는 범위)가 필요합니다.") + more)
    ctx.root = check_root(root)
    if args.mtime_before is not None:
        ctx.before = parse_when(args.mtime_before)
    elif same and prev.get("root") == ctx.root:
        ctx.before = prev.get("before")          # 검증 때 건 기준 시각을 지울 때도 그대로 쓴다
    ctx.workers = max(1, min(MAX_WORKERS, int(args.workers or DEFAULT_WORKERS)))
    if args.rate is not None and not (0 < args.rate <= fdel.PLAN_RATE_MAX):
        raise ListError(T("--rate 는 0 보다 크고 %d 이하여야 합니다.") % fdel.PLAN_RATE_MAX)
    ctx.rate = args.rate
    if args.limit is not None and args.limit < 1:
        raise ListError(T("--limit 은 1 이상이어야 합니다."))
    ctx.keep_going = bool(args.keep_going)
    try:
        import pwd
        name = pwd.getpwuid(os.geteuid()).pw_name
    except (ImportError, KeyError, OSError):
        name = "?"
    ctx.by = "%s(uid %d)" % (name, os.geteuid())
    ctx.color = bool(sys.stdout.isatty() and not args.no_color and not os.environ.get("NO_COLOR"))
    return ctx


def cli_main(args) -> int:
    if args.worker:
        return run_worker(os.path.abspath(args.state), args.nonce) if args.state else 2
    ui.set_lang(args.lang or ui.auto_lang())
    if fcntl is None or not fdel.supported():
        say(T("이 시스템에서는 쓸 수 없습니다(링크를 따라가지 않고 폴더를 여는 기능이 필요합니다 - 리눅스)."), err=True)
        return 1
    sdir = _state_dir(args)
    if sdir is None:
        say(T("목록 파일을 주세요:  python3 -m isilon_usage rmlist <목록> --root <범위>"), err=True)
        return 2
    if args.stop or args.pause or args.unpause:      # 돌고 있는 작업에 말만 보낸다
        try:
            os.stat(sdir)
            running = is_running(sdir, strict=True)
        except PermissionError:
            say(T("상태 폴더를 읽을 권한이 없습니다(작업을 시작한 계정이나 root 로 실행하세요): %s") % sdir, err=True)
            return 3
        except OSError:
            running = False
        if not running:
            say(T("돌고 있는 작업이 없습니다: %s") % sdir, err=True)
            return 3
        send_ctl(sdir, "stop" if args.stop else ("pause" if args.pause else "run"))
        say(T("긴급 중단을 보냈습니다 - 하던 파일만 끝내고 멈춥니다.") if args.stop
            else (T("일시정지를 보냈습니다.") if args.pause else T("계속하라고 보냈습니다.")))
        if args.stop:
            t0 = time.monotonic()
            while is_running(sdir) and time.monotonic() - t0 < 30.0:
                time.sleep(0.1)
            if is_running(sdir):
                say(T("아직 멈추는 중입니다(파일 서버의 응답을 기다리는 중일 수 있습니다)."), err=True)
                return 3
            say(T("멈췄습니다."))
        return 0
    if args.status and not os.path.isdir(sdir):      # 보기만 하는 명령은 아무것도 만들지 않는다
        say(T("아직 시작한 작업이 없습니다: %s") % sdir, err=True)
        return 3
    try:
        os.makedirs(sdir, mode=0o700, exist_ok=True)
        ctx = _prepare(args, sdir)
    except ListError as e:
        say(str(e), err=True)
        return 2
    except OSError as e:
        say(T("상태 폴더를 쓸 수 없습니다(--state 로 다른 곳을 주세요): %s (%s)") % (sdir, e), err=True)
        return 2
    v = build_view(ctx)
    if args.status:
        if args.json:
            from . import cli as _cli
            _cli._emit_json(v)
        else:
            say(status_line(v))
            for mode in ("dry", "del"):
                if v.get(mode):
                    say("")
                    for ln in report_lines({"lists": ctx.lists, "sources": ctx.sources}, v.get("count"), v[mode], sdir):
                        say(ln)
        return 0
    use_tui = bool(sys.stdin.isatty() and sys.stdout.isatty() and not args.no_tui and not args.detach)
    started = False
    if v["running"]:
        if args.dry_run or args.delete:
            say(T("이미 작업이 돌고 있습니다."), err=True)
            if not use_tui:                          # 화면이 없으면 '시작하지 못했다'로 끝낸다(스크립트가 시작된 줄 알지 않게)
                return 3
    elif args.dry_run and args.delete:
        say(T("--dry-run 과 --delete 는 함께 쓸 수 없습니다."), err=True)
        return 2
    elif args.dry_run:
        why = start_job(ctx, "dry", args.limit, restart=bool(args.limit) or args.restart)
        if why:
            say(why, err=True)
            return 1
        started = True
    elif args.delete:
        why = gate(v) if not args.restart else (gate(dict(v, left=v.get("total"))))
        if why:
            say(why, err=True)
            return 2
        need = need_of(v, args.limit, args.restart)
        if ui.part_text(v):                          # 검증이 목록의 일부만 봤다 — 알리고 간다(파일마다의 확인은 지울 때 한다)
            say(ui.part_text(v), err=True)
        if args.confirm is None and use_tui:
            term = ui.Term()
            try:
                term.enter()
                ok = _confirm(term, ctx, need, T("전부 지우기") if not args.limit else T("앞에서 %s개만") % ui.num(args.limit))
            finally:
                term.leave()
            if not ok:
                return 3
        elif args.confirm != need:
            say(T("지우려면 이번에 처리할 줄 수를 --confirm 으로 주세요:  --confirm %d") % need, err=True)
            return 2
        why = start_job(ctx, "del", args.limit, restart=args.restart, need=need)
        if why:
            say(why, err=True)
            return 1
        started = True
    if args.detach and (started or v["running"]):
        _hint(ctx)
        return 0
    if use_tui:
        return tui(ctx, first=started or v["running"])
    if started or v["running"]:
        return follow_plain(ctx, max(1.0, float(args.interval or 10.0)))
    say(status_line(v))
    say(T("할 일을 주세요: --dry-run(검증) 또는 --delete(지우기). 터미널에서 그냥 실행하면 메뉴가 열립니다."))
    return 2
