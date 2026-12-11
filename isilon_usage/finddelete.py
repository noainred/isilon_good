"""찾은 파일 지우기(2.2.0) — 저장해 둔 '찾은 목록'(findfiles.py)에서 고른 범위의 파일을 지운다.

이 프로그램이 스캔 대상에 **쓰는** 유일한 기능이다(스캔·찾기는 읽기만 한다). 지운 파일은 이 프로그램으로 되살릴 수
없다(복사본을 만들지 않는다) — 그래서 지우기까지 여러 단계를 둔다:

  · 기본 꺼짐(설정 ``find_delete``) · 엣지 화면에서 로그인한 사람만 · 끝난 스캔의 목록만
  · 준비(세기) → 정확한 수를 화면에 보여 줌 → **그 수를 직접 입력**해야 시작(CONFIRM_TTL 안에)
  · 지우기 직전에 파일을 다시 확인한다: 일반 파일인가, 크기·수정 시각·소유자가 목록과 같은가 — 다르면 건너뛴다
  · 경로의 폴더를 하나씩 **링크를 따라가지 않고** 연다 — 폴더가 링크로 바뀌었으면 건너뛴다(스캔 경로 밖을 지우지 않는다)
  · 링크·특수 파일은 지우지 않는다 · 폴더는 지우지 않는다(빈 폴더가 남는다)
  · '먼저 100개만' · 일시정지/이어하기 · 처음 BREAK_AFTER 개를 하나도 못 지우면 스스로 멈춘다(마운트가 풀린 경우 등)
  · 서버가 다시 시작해도 스스로 이어서 지우지 않는다
  · 줄마다 결과를 남긴다(``<조각>.del`` — 목록의 한 줄에 1바이트) + 작업 기록(``delete_log.jsonl``) + 감사 로그
  · 지우기 **전에** 그 줄에 '처리 중'(PENDING)을 먼저 남긴다 — 남기지 못하면 지우지 않는다. 지운 뒤 끝 결과로 바꾼다
    (그 사이 서버가 멈추면 '확인 못 함'으로 남아, 지웠는지 모르는 줄이 '아직 안 함'으로 보이지 않는다)
  · 셀 때 '범위의 몇 번째 항목까지'(span)를 함께 적어 두고, 지울 때는 **그 경계 안의 줄만** 다룬다 — 수(count·done)가
    어떻게 어긋나도 확인받은 것보다 많이 지우지 않는다. 이어 하기는 그 안에서 아직 손대지 않은 줄(0)만 다룬다

저장 형식 — 찾은 목록 폴더(스캔 하나) 안:
    u12.del            조각 u12.jsonl.gz 의 줄별 결과. i 번째 바이트 = i 번째 줄(머리줄을 뺀 차례)의 결과 코드
    delete_job.json    마지막 작업의 상태(화면 표시 · 일시정지 뒤 이어하기)
    delete_log.jsonl   작업 기록(준비·시작·멈춤·끝 — 범위·수·접속 주소). 뒤에만 붙인다

무엇을 지웠는지는 '조각 + 줄별 결과'로 읽는다(지운 기록 내려받기). 줄별 결과가 있는 폴더는 새 스캔이 덮어쓰지 않고
스캔 기록을 지워도 남는다(findfiles.has_delete_records).
"""

import errno
import json
import os
import queue
import stat as _stat
import threading
import time
from collections import OrderedDict

from . import findfiles as ff

# 줄별 결과 코드(한 줄에 1바이트)
UNTOUCHED = 0        # 아직 건드리지 않음
DELETED = 1          # 지움
GONE = 2             # 이미 없음(그 사이 지워졌거나 옮겨짐)
CHANGED = 3          # 목록과 다름(크기·수정 시각·소유자·종류) — 지우지 않음
FAILED = 4           # 지우지 못함(권한 등) — 다음 작업에서 다시 시도한다
UNSAFE = 6           # 경로가 바뀜(폴더가 링크로 바뀜 등) — 지우지 않음
PENDING = 7          # 지우기 직전 표시가 끝 결과로 바뀌지 못함(그 사이 서버가 멈춤 등) — 지웠는지 확인 못 함
CODES = (DELETED, GONE, CHANGED, FAILED, UNSAFE, PENDING)
CODE_KEY = {DELETED: "deleted", GONE: "gone", CHANGED: "changed", FAILED: "failed", UNSAFE: "unsafe",
            PENDING: "pending"}
CODE_KO = {DELETED: "지움", GONE: "이미 없음", CHANGED: "달라져서 건너뜀", FAILED: "지우지 못함", UNSAFE: "경로가 바뀌어 건너뜀",
           PENDING: "확인 못 함(지웠을 수 있음)"}
RETRY = (UNTOUCHED, FAILED, PENDING)   # 새 작업이 손대는 줄: 아직 안 건드린 줄 · 지우지 못했던 줄 · 결과를 모르는 줄

BATCH = 256                      # 일꾼 하나가 한 번에 받는 파일 수(묶음 끝에 결과 파일을 디스크로 내린다)
FLUSH = 32                       # 이만큼 처리할 때마다 수를 모으고 멈춤 요청·스스로 멈춤 조건을 확인한다
MAX_ITEMS = 1000                 # 하나씩 골라 지울 때의 상한
MAX_WORKERS = 16
DEFAULT_WORKERS = 4
TRIAL = 100                      # '먼저 100개만'
CONFIRM_TTL = 1800.0             # 센 뒤 이 시간 안에 수를 입력해 시작하지 않으면 다시 세야 한다
SAVE_EVERY = 3.0                 # 도는 동안 작업 상태를 파일에 남기는 간격(초)
BREAK_AFTER = 200                # 처음 이만큼 처리했는데 하나도 지우지 못했으면 멈춘다
BREAK_FAILS = 500                # 지우지 못한 것이 이만큼이고 처리한 것의 절반을 넘으면 멈춘다
MIN_FREE = 16 * 1024 * 1024      # 목록 폴더 여유가 이보다 적으면 시작하지 않는다(결과를 남기지 못하면 지우지 않는다)

ACTIVE = ("counting", "ready", "running", "pausing")
_DIR_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)


def _probe_support() -> bool:
    try:
        return (hasattr(os, "O_NOFOLLOW") and hasattr(os, "O_DIRECTORY") and hasattr(os, "pwrite")
                and {os.open, os.stat, os.unlink} <= os.supports_dir_fd
                and os.stat in os.supports_follow_symlinks)
    except Exception:  # noqa: BLE001
        return False


_SUPPORTED = _probe_support()        # 모듈을 읽을 때 한 번 확인한다


def supported() -> bool:
    """이 시스템에서 안전하게 지울 수 있는가 — 폴더 기준 열기·확인·지우기(링크를 따라가지 않는)가 모두 있어야 한다."""
    return _SUPPORTED


# ---------------------------------------------------------------- 줄별 결과 파일

def status_path(found_dir: str, part_file: str) -> str:
    return os.path.join(found_dir, part_file[:-len(ff.PART_EXT)] + ff.DEL_EXT)


def read_status(found_dir: str, part_file: str) -> bytes:
    try:
        with open(status_path(found_dir, part_file), "rb") as fh:
            return fh.read()
    except OSError:
        return b""


def status_of(found_dir: str, rows) -> None:
    """목록 한 쪽(rows: [{"part","line",…}])에 결과 코드 "del" 을 붙인다(결과 파일이 없으면 0)."""
    fds: dict = {}
    try:
        for r in rows:
            f = r.get("part")
            fd = fds.get(f)
            if fd is None:
                try:
                    fd = fds[f] = os.open(status_path(found_dir, f), os.O_RDONLY)
                except OSError:
                    fd = fds[f] = -1
            code = 0
            if fd >= 0:
                try:
                    b = os.pread(fd, 1, int(r.get("line", 0)))
                    code = b[0] if b else 0
                except OSError:
                    code = 0
            r["del"] = code
    finally:
        for fd in fds.values():
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass


def count_status(found_dir: str) -> dict:
    """이 목록 폴더의 줄별 결과를 모두 센다 → {"deleted","gone","changed","failed","unsafe"} (파일 크기에 비례)."""
    out = {c: 0 for c in CODES}
    try:
        names = os.listdir(found_dir)
    except OSError:
        names = []
    for name in names:
        if not (name.endswith(ff.DEL_EXT) and ff.is_ours(name)):
            continue
        try:
            with open(os.path.join(found_dir, name), "rb") as fh:
                while True:
                    chunk = fh.read(1 << 20)
                    if not chunk:
                        break
                    for c in CODES:
                        out[c] += chunk.count(bytes((c,)))
        except OSError:
            continue
    return {CODE_KEY[c]: n for c, n in out.items()}


# ---------------------------------------------------------------- 범위 → 항목

def scope_items(found_dir: str, path: str, pidx, picks):
    """범위 안의 항목을 늘 같은 순서로 → (조각 파일, 줄, 폴더, 이름, 크기, 수정 시각, uid, 종류, 지금 결과 코드).
    picks 가 있으면 고른 줄만, 없으면 폴더 path 아래 전부(pidx: 찾는 이름 하나로 좁힘)."""
    src = ff.iter_picked(found_dir, picks) if picks else ff.iter_found(found_dir, path, pidx)
    cur = None
    st = b""
    for f, i, d, name, size, mtime, uid, _pi, typ in src:
        if f != cur:
            cur = f
            st = read_status(found_dir, f)
        yield f, i, d, name, size, mtime, uid, typ, (st[i] if i < len(st) else 0)


def _components(root: str, d: str):
    """스캔 경로 root 아래 폴더 d 의 구성요소 목록. 스캔 경로 밖이거나 '..' 등이 섞였으면 None."""
    r = root.rstrip("/") or "/"
    if d == r or d == root:
        return []
    base = r if r.endswith("/") else r + "/"
    if not d.startswith(base):
        return None
    comps = d[len(base):].split("/")
    for c in comps:
        if c in ("", ".", ".."):
            return None
    return comps


class _Walker:
    """스캔 경로에서 폴더까지 구성요소를 하나씩 '링크를 따라가지 않고' 연다. 이어지는 항목은 대개 같은 폴더거나 이웃
    폴더라, 열어 둔 윗부분을 다시 쓴다(경로 전체를 매번 다시 열지 않는다)."""

    def __init__(self, root_fd: int, root: str) -> None:
        self.root_fd = root_fd
        self.root = root
        self.comps: list = []
        self.fds: list = []
        self._last = None            # (폴더, fd 또는 None, 코드, 오류)

    def enter(self, d: str):
        """→ (폴더 fd, 0, None) 또는 (None, 결과 코드, 오류 글)."""
        if self._last is not None and self._last[0] == d:
            return self._last[1], self._last[2], self._last[3]
        res = self._enter(d)
        self._last = (d,) + res
        return res

    def _enter(self, d: str):
        if not isinstance(d, str) or "\0" in d:
            return None, UNSAFE, "폴더 이름이 올바르지 않음"
        comps = _components(self.root, d)
        if comps is None:
            return None, UNSAFE, "스캔 경로 밖"
        k = 0
        n = min(len(comps), len(self.comps))
        while k < n and comps[k] == self.comps[k]:
            k += 1
        while len(self.fds) > k:
            self._pop()
        while len(self.fds) < len(comps):
            c = comps[len(self.fds)]
            parent = self.fds[-1] if self.fds else self.root_fd
            try:
                fd = os.open(c, _DIR_FLAGS, dir_fd=parent)
            except (ValueError, TypeError, UnicodeError):
                return None, UNSAFE, "폴더 이름이 올바르지 않음"
            except OSError as e:
                if e.errno == errno.ENOENT:
                    return None, GONE, None
                if e.errno in (errno.ELOOP, errno.ENOTDIR):
                    return None, UNSAFE, "폴더가 아님(링크로 바뀜): %s" % c
                return None, FAILED, "%s: %s" % (type(e).__name__, e.strerror or e)
            self.fds.append(fd)
            self.comps.append(c)
        return (self.fds[-1] if self.fds else self.root_fd), 0, None

    def _pop(self) -> None:
        fd = self.fds.pop()
        self.comps.pop()
        try:
            os.close(fd)
        except OSError:
            pass

    def close(self) -> None:
        while self.fds:
            self._pop()
        self._last = None


def check_one(dfd: int, name: str, size: int, mtime: int, uid: int):
    """폴더 fd 안의 파일 하나가 목록과 같은지 다시 확인한다(지우지 않는다) → (결과 코드, 오류 글 또는 None).
    결과 코드 0(UNTOUCHED) = 지울 수 있음: 일반 파일이고 크기·수정 시각·소유자가 목록과 같다(링크는 따라가지 않는다).
    지우기(remove_one)와 모의 실행(finddry)이 같은 확인을 쓴다."""
    if not isinstance(name, str) or not name or "/" in name or "\0" in name or name in (".", ".."):
        return UNSAFE, "이름이 올바르지 않음"
    if not all(type(v) is int for v in (size, mtime, uid)):     # 목록 줄이 깨짐(bool 도 아니어야)
        return UNSAFE, "목록의 값이 올바르지 않음"
    try:
        os.fsencode(name)                 # 파일 시스템 이름으로 바꿀 수 없는 글자(짝 없는 서로게이트 등)
    except (UnicodeError, TypeError):
        return UNSAFE, "이름이 올바르지 않음"
    try:
        st = os.stat(name, dir_fd=dfd, follow_symlinks=False)
    except FileNotFoundError:
        return GONE, None
    except OSError as e:
        return FAILED, "%s: %s" % (type(e).__name__, e.strerror or e)
    if (not _stat.S_ISREG(st.st_mode) or st.st_size != size or int(st.st_mtime) != mtime or st.st_uid != uid):
        return CHANGED, None
    return UNTOUCHED, None


def remove_one(dfd: int, name: str, size: int, mtime: int, uid: int):
    """폴더 fd 안의 파일 하나를 다시 확인하고 지운다 → (결과 코드, 오류 글 또는 None).
    일반 파일이고 크기·수정 시각·소유자가 목록과 같을 때만 지운다(링크는 따라가지 않는다)."""
    code, emsg = check_one(dfd, name, size, mtime, uid)
    if code != UNTOUCHED:
        return code, emsg
    try:
        os.unlink(name, dir_fd=dfd)
    except FileNotFoundError:
        return GONE, None
    except OSError as e:
        return FAILED, "%s: %s" % (type(e).__name__, e.strerror or e)
    return DELETED, None


# ---------------------------------------------------------------- 작업

def _now() -> float:
    return round(time.time(), 3)


class Job:
    """지우기 작업 하나: 세기(counting) → 확인 대기(ready) → 지우는 중(running) ⇄ 멈춤(paused) → 끝(done).
    끝 상태: done · empty(지울 것이 없음) · cancelled · expired(확인 시간이 지남) · interrupted(서버가 멈춤) · error."""

    KEEP = ("id", "scan_id", "root", "path", "pi", "pattern", "picks", "limit", "workers", "state", "count", "bytes",
            "skip_type", "already", "done", "deleted", "deleted_bytes", "gone", "changed", "failed", "unsafe",
            "created_at", "ready_at", "started_at", "finished_at", "note", "err", "err_sample", "tripped",
            "root_id", "active_secs", "span", "runs", "pending")

    def __init__(self, mgr, found_dir: str, **kw) -> None:
        self.mgr = mgr
        self.found_dir = found_dir
        self.id = kw.get("id") or ""
        self.scan_id = kw.get("scan_id")
        self.root = kw.get("root") or "/"
        self.path = kw.get("path") or self.root
        self.pi = kw.get("pi")
        self.pattern = kw.get("pattern")
        self.picks = [tuple(x) for x in (kw.get("picks") or [])] or None
        self.limit = int(kw.get("limit") or 0) or None
        self.workers = max(1, min(MAX_WORKERS, int(kw.get("workers") or DEFAULT_WORKERS)))
        self.state = kw.get("state") or "counting"
        self.count = int(kw.get("count") or 0)
        self.bytes = int(kw.get("bytes") or 0)
        self.skip_type = int(kw.get("skip_type") or 0)    # 범위 안의 링크·특수 파일(지우지 않는다)
        self.already = int(kw.get("already") or 0)        # 범위 안에서 이미 끝난 줄(지움·없음·달라짐·경로 바뀜)
        self.done = int(kw.get("done") or 0)
        self.deleted = int(kw.get("deleted") or 0)
        self.deleted_bytes = int(kw.get("deleted_bytes") or 0)
        self.gone = int(kw.get("gone") or 0)
        self.changed = int(kw.get("changed") or 0)
        self.failed = int(kw.get("failed") or 0)
        self.unsafe = int(kw.get("unsafe") or 0)
        self.pending = int(kw.get("pending") or 0)        # 지운 뒤 결과를 남기지 못한 줄(실제 결과는 위 수에 들어 있다)
        sp = kw.get("span")
        self.span = sp if (type(sp) is int and sp >= 0) else None   # 셀 때 다룬 범위의 항목 수 — 이 경계 밖은 다루지 않는다
        self.runs = int(kw.get("runs") or 0)              # 시작·이어하기 횟수(첫 실행만 지우지 못했던 줄을 다시 시도한다)
        self.ip = kw.get("ip") or ""                       # 마지막으로 이 작업을 다룬 접속 주소(끝 감사 기록용, 파일에 남기지 않음)
        self.created_at = kw.get("created_at") or _now()
        self.ready_at = kw.get("ready_at")
        self.started_at = kw.get("started_at")
        self.finished_at = kw.get("finished_at")
        self.note = kw.get("note")
        self.err = kw.get("err")
        self.err_sample = kw.get("err_sample")            # 지우지 못한 사유의 예(처음 것)
        self.tripped = bool(kw.get("tripped"))            # 스스로 멈춘 적이 있다(이어 하면 다시 멈추지 않는다)
        self.root_id = kw.get("root_id")                  # 준비할 때 스캔 경로의 [장치, inode] — 시작·이어하기 때 같아야 한다
        self.active_secs = float(kw.get("active_secs") or 0.0)
        self.cur = None
        self.rate = 0.0
        self._lock = threading.Lock()
        self._save_lock = threading.Lock()
        self._stop = threading.Event()
        self._want = None                                  # 멈춘 뒤의 상태("paused" / "cancelled")
        self._thread = None
        self._run = None                                   # 이번 실행(시작·이어하기 한 번)의 수
        self._first = True                                 # 이번 실행이 이 작업의 첫 실행인가
        self._base = None                                  # 이번 실행을 시작할 때 이 폴더의 누적 결과
        self._tally = 0                                    # 누적 결과에 아직 다시 세어 넣지 않은 실행의 번호(0 = 없음)
        self._saved = 0.0
        self._t_run = 0.0
        self._t_rate = (0.0, 0)

    # -- 내보내기
    def to_dict(self) -> dict:
        d = {k: getattr(self, k) for k in self.KEEP}
        d["picks"] = [list(x) for x in self.picks] if self.picks else None
        return d

    def public(self) -> dict:
        with self._lock:
            d = self.to_dict()
            d["n_picks"] = len(self.picks) if self.picks else 0
            d.pop("picks", None)
            d.pop("root_id", None)
            d["cur"] = ff.safe_text(self.cur) if self.cur else None
            d["rate"] = round(self.rate, 1)
            left = max(0, self.count - self.done)
            d["eta"] = int(left / self.rate) if (self.state == "running" and self.rate > 0) else None
            d["expires_at"] = (self.ready_at + CONFIRM_TTL) if (self.state == "ready" and self.ready_at) else None
            d["active_secs"] = round(self.active_secs + ((time.time() - self._t_run) if self._t_run else 0.0), 1)
        d["root"] = ff.safe_text(d["root"])
        d["path"] = ff.safe_text(d["path"])
        return d

    def save(self) -> None:
        """작업 상태를 목록 폴더에 남긴다(바꿔치기 — 읽는 쪽이 반쯤 쓴 파일을 보지 않는다). 일꾼 여럿이 동시에 부를 수 있어
        한 번에 하나만 쓴다(같은 임시 파일을 둘이 열어 섞이지 않게)."""
        with self._save_lock:
            with self._lock:
                d = self.to_dict()
                self._saved = time.time()
            tmp = os.path.join(self.found_dir, ff.DEL_JOB + ff.TMP_EXT)
            try:
                with open(tmp, "w", encoding="utf-8") as fh:
                    json.dump(d, fh, ensure_ascii=True)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(tmp, os.path.join(self.found_dir, ff.DEL_JOB))
            except OSError:
                pass

    def log(self, event: str, **kw) -> None:
        rec = {"ts": _now(), "event": event, "job": self.id, "scan": self.scan_id}
        rec.update(kw)
        try:
            fd = os.open(os.path.join(self.found_dir, ff.DEL_LOG), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            with os.fdopen(fd, "ab") as fh:
                fh.write((json.dumps(rec, ensure_ascii=True) + "\n").encode("ascii"))
        except (OSError, ValueError):
            pass

    def _counts(self) -> dict:
        return {"count": self.count, "done": self.done, "deleted": self.deleted, "bytes": self.deleted_bytes,
                "gone": self.gone, "changed": self.changed, "failed": self.failed, "unsafe": self.unsafe,
                "pending": self.pending}

    def _scope_text(self) -> str:
        if self.picks:
            return "고른 %d개" % len(self.picks)
        return "%s%s%s" % (self.path, (" · 이름 " + str(self.pattern)) if self.pattern is not None else "",
                           (" · 먼저 %d개" % self.limit) if self.limit else "")

    # -- 세기
    def start_count(self) -> None:
        self._thread = threading.Thread(target=self._count, name="find-del-count", daemon=True)
        self._thread.start()

    def _count(self) -> None:
        n = b = skip = already = k = 0
        try:
            for _f, _i, _d, _name, size, _mt, _uid, typ, code in scope_items(self.found_dir, self.path, self.pi, self.picks):
                if self._stop.is_set():
                    break
                k += 1                               # 범위의 몇 번째 항목까지 봤나(지울 때의 경계)
                if typ != "f":
                    skip += 1
                    continue
                if code not in RETRY:
                    already += 1
                    continue
                n += 1
                b += size
                if (n & 0x3FFF) == 0:
                    with self._lock:
                        self.count, self.bytes, self.skip_type, self.already = n, b, skip, already
                if self.limit and n >= self.limit:
                    break
        except Exception as e:  # noqa: BLE001 — 목록을 읽지 못함
            with self._lock:
                self.state, self.err, self.finished_at = "error", "목록을 읽지 못했습니다: %s: %s" % (type(e).__name__, e), _now()
            self.save()
            self.log("error", err=self.err)
            return
        with self._lock:
            self.count, self.bytes, self.skip_type, self.already = n, b, skip, already
            self.span = k
            if self._stop.is_set():
                self.state, self.finished_at = "cancelled", _now()
            elif n == 0:
                self.state, self.finished_at = "empty", _now()
            else:
                self.state, self.ready_at = "ready", _now()
            st = self.state
        self.save()
        self.log("counted" if st != "cancelled" else "cancelled", count=n, bytes=b, skip_type=skip, already=already)

    # -- 지우기
    def start_run(self) -> None:
        """한 번 돌린다(시작·이어하기). 첫 실행은 경계 안에서 지울 수 있는 줄(RETRY) 전부, 이어 하기는 그 안에서
        **아직 손대지 않은 줄(0)만** 다룬다 — 이 작업이 이미 다룬 줄(지우지 못함·확인 못 함 포함)을 다시 세지 않는다."""
        self._stop.clear()
        self._want = None
        self._first = self.runs == 0
        self.runs += 1
        self._tally = self.runs
        self._run = {"done": 0, "prev": {FAILED: 0, PENDING: 0}, DELETED: 0, GONE: 0, CHANGED: 0, FAILED: 0,
                     UNSAFE: 0, PENDING: 0}
        self._thread = threading.Thread(target=self._runner, name="find-del-run", daemon=True)
        self._thread.start()

    def _finish(self, state: str, err=None, note=None) -> None:
        with self._lock:
            run = self.runs                    # 끝 상태가 보이기 전에 잡는다(보이자마자 이어 하기가 다음 실행을 시작할 수 있다)
            if state == "paused" and self.count and self.done >= self.count:
                state = "done"                 # 멈춤을 누른 사이에 다 끝났다
            if state == "done" and self.done < self.count and not note:
                note = ("이번 작업에서 다루지 못한 줄 %d개 — 지우지 못했거나 결과를 몰랐던 줄을 멈춘 사이에 다시 다루지 않았습니다. "
                        "다시 준비하면 다시 시도합니다." % (self.count - self.done))
            self.state = state
            if err:
                self.err = err
            if note:
                self.note = note
            if state not in ("paused",):
                self.finished_at = _now()
            if self._t_run:
                self.active_secs += time.time() - self._t_run
                self._t_run = 0.0
            self.rate = 0.0
            self.cur = None
            cnt = self._counts()
        try:
            self.save()
            self.log(state, err=err, note=note, **cnt)
            self.mgr._job_ended(self, state, cnt, err or note)
        finally:
            # 다시 센 값이 기억됐다(또는 세지 못했다) — 이 실행의 표시만 내린다. 멈춤이 보이자마자 이어 하기가 들어와
            # 다음 실행이 이미 시작됐으면 그 실행의 표시는 건드리지 않는다
            with self._lock:
                if self._tally == run:
                    self._tally = 0

    def _runner(self) -> None:
        if self.span is None:
            self._finish("error", err="지울 범위의 경계가 없습니다 — 다시 준비하세요.")
            return
        try:
            root_fd = os.open(self.root, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        except OSError as e:
            self._finish("error" if not self.done else "paused", err="스캔 경로를 열 수 없습니다: %s" % e)
            return
        ths: list = []
        q: queue.Queue = queue.Queue(maxsize=self.workers * 4)
        try:
            st = os.fstat(root_fd)
            if not self.root_id or [st.st_dev, st.st_ino] != list(self.root_id):
                self._finish("error" if not self.done else "paused",
                             err="스캔 경로가 준비할 때와 다릅니다(마운트가 바뀜) — 다시 준비하세요")
                return
            base = self.mgr._recount(self.found_dir)          # 이 폴더의 누적 결과(화면용) — 관리자 잠금 밖에서 센다
            with self._lock:
                self._base = base
            self._t_run = time.time()
            self._t_rate = (self._t_run, self.done)
            for k in range(self.workers):
                t = threading.Thread(target=self._worker, args=(q, root_fd), name="find-del-%d" % k, daemon=True)
                t.start()
                ths.append(t)
            ok_codes = RETRY if self._first else (UNTOUCHED,)
            seen = 0
            batch: list = []
            cur = None
            for f, i, d, name, size, mtime, uid, typ, code in scope_items(self.found_dir, self.path, self.pi, self.picks):
                if self._stop.is_set() or seen >= self.span:
                    break                          # 셀 때의 경계 밖은 다루지 않는다(확인받은 것보다 많이 지우지 않게)
                seen += 1
                if typ != "f" or code not in ok_codes:
                    continue
                if f != cur and batch:
                    if not self._put(q, (cur, batch)):
                        batch = []
                        break
                    batch = []
                cur = f
                batch.append((i, d, name, size, mtime, uid, code))
                if len(batch) >= BATCH:
                    if not self._put(q, (cur, batch)):
                        batch = []
                        break
                    batch = []
            if batch and not self._stop.is_set():
                self._put(q, (cur, batch))
        except Exception as e:  # noqa: BLE001 — 목록 읽기 오류 등: 여기까지 한 것으로 멈춘다
            with self._lock:
                self.err = self.err or "%s: %s" % (type(e).__name__, e)
            self._want = self._want or "paused"
            self._stop.set()
        finally:
            for _ in ths:
                q.put(None)
            for t in ths:
                t.join()
            try:
                os.close(root_fd)
            except OSError:
                pass
        if self._stop.is_set():
            self._finish(self._want or "paused")
        else:
            self._finish("done")

    def _put(self, q, x) -> bool:
        while not self._stop.is_set():
            try:
                q.put(x, timeout=0.25)
                return True
            except queue.Full:
                continue
        return False

    def _worker(self, q, root_fd: int) -> None:
        w = _Walker(root_fd, self.root)
        try:
            while True:
                x = q.get()
                if x is None:
                    break
                if self._stop.is_set():
                    continue                       # 멈춤 — 받아 둔 묶음은 버린다(손대지 않은 줄로 남아 이어 할 때 처리)
                try:
                    self._batch(w, x[0], x[1])
                except Exception as e:  # noqa: BLE001 — 결과를 남기지 못함(목록 폴더 가득 등): 더 지우지 않는다
                    with self._lock:
                        self.err = self.err or "결과를 남기지 못해 멈췄습니다: %s: %s" % (type(e).__name__, e)
                    self._want = self._want or "paused"
                    self._stop.set()
        finally:
            w.close()

    def _batch(self, w: _Walker, part: str, items: list) -> None:
        """묶음 하나(같은 조각의 이어진 줄들)를 지운다. 줄마다: '처리 중' 기록 → 다시 확인하고 지움 → 끝 결과 기록.
        '처리 중'을 남기지 못하면 그 줄을 지우지 않는다(예외로 멈춘다). FLUSH 줄마다 수를 모으고 멈춤 요청을 듣는다.
        예외로 끝나도 그때까지 처리한 줄의 수는 빠뜨리지 않는다(finally)."""
        acc = {"n": 0, "freed": 0, "pend": 0, "err": None, "dir": None, "prev": {FAILED: 0, PENDING: 0},
               "c": {c: 0 for c in CODES}}
        path = status_path(self.found_dir, part)
        new = not os.path.exists(path)
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            if new:
                _fsync_dir(self.found_dir)                # 새 결과 파일의 이름이 디스크에 남게
            mark = bytes((PENDING,))
            for k, (line, d, name, size, mtime, uid, prev) in enumerate(items):
                if k and k % FLUSH == 0:
                    self._absorb(acc)
                    if self._stop.is_set():
                        break                           # 남은 줄은 손대지 않은 채로(0) 남아 이어 할 때 다룬다
                os.pwrite(fd, mark, line)               # 지우기 전에 남긴다 — 실패하면 예외로 멈추고 지우지 않는다
                try:
                    dfd, code, emsg = w.enter(d)
                    if dfd is not None:
                        code, emsg = remove_one(dfd, name, size, mtime, uid)
                except (ValueError, TypeError, UnicodeError) as e:
                    code, emsg = UNSAFE, "목록 줄이 올바르지 않음: %s" % type(e).__name__
                acc["n"] += 1
                acc["c"][code] += 1
                if code == DELETED:
                    acc["freed"] += size
                elif emsg and acc["err"] is None:
                    acc["err"] = "%s — %s" % (emsg, ff.safe_text(ff._join(d, name)) if isinstance(d, str)
                                              and isinstance(name, str) else "?")
                if prev in acc["prev"]:
                    acc["prev"][prev] += 1
                acc["dir"] = d
                try:
                    os.pwrite(fd, bytes((code,)), line)
                except Exception:
                    acc["pend"] += 1                # 수는 실제 결과로 이미 셌다 — 줄은 '확인 못 함'으로 남는다
                    raise
            os.fsync(fd)
        finally:
            try:
                os.close(fd)
            except OSError:
                pass
            self._absorb(acc)

    def _absorb(self, acc: dict) -> None:
        """일꾼이 모아 둔 수를 작업에 더하고, 스스로 멈출 조건과 저장 시기를 본다. 모은 수는 0으로 되돌린다."""
        now = time.time()
        trip = None
        with self._lock:
            n = acc["n"]
            if n or acc["pend"]:
                c = acc["c"]
                self.done += n
                self.deleted += c[DELETED]
                self.deleted_bytes += acc["freed"]
                self.gone += c[GONE]
                self.changed += c[CHANGED]
                self.failed += c[FAILED]
                self.unsafe += c[UNSAFE]
                self.pending += acc["pend"]
                if acc["err"] and not self.err_sample:
                    self.err_sample = acc["err"][:400]
                if acc["dir"] is not None:
                    self.cur = acc["dir"]
                r = self._run
                r["done"] += n
                for p in r["prev"]:
                    r["prev"][p] += acc["prev"][p]
                for code in c:
                    r[code] += c[code]
                t0, d0 = self._t_rate
                if now - t0 >= 2.0:
                    self.rate = (self.done - d0) / (now - t0)
                    self._t_rate = (now, self.done)
                if not self.tripped and not self._stop.is_set():
                    if r["done"] >= BREAK_AFTER and r[DELETED] == 0:
                        trip = ("처음 %d개를 하나도 지우지 못해 멈췄습니다(이미 없음 %d · 달라짐 %d · 지우지 못함 %d · 경로 바뀜 %d) — "
                                "마운트와 권한을 확인하세요. 그래도 계속하려면 ‘이어서 지우기’를 누르세요."
                                % (r["done"], r[GONE], r[CHANGED], r[FAILED], r[UNSAFE]))
                    elif r[FAILED] >= BREAK_FAILS and r[FAILED] * 2 > r["done"]:
                        trip = ("지우지 못한 파일이 절반을 넘어 멈췄습니다(%d / %d) — 권한을 확인하세요. 그래도 계속하려면 "
                                "‘이어서 지우기’를 누르세요." % (r[FAILED], r["done"]))
                    if trip:
                        self.tripped = True
                        self.note = trip
                acc["n"] = acc["freed"] = acc["pend"] = 0
                acc["err"] = None
                acc["dir"] = None
                for p in acc["prev"]:
                    acc["prev"][p] = 0
                for code in c:
                    c[code] = 0
            due = now - self._saved >= SAVE_EVERY
            if due:
                self._saved = now
        if trip:
            self._want = self._want or "paused"
            self._stop.set()
        if due:
            self.save()

    def live_totals(self) -> dict:
        """이 폴더의 누적 결과(이전 작업 포함) — 도는 동안에는 '시작할 때 값 + 이번 실행에서 한 것'."""
        with self._lock:
            base, r = self._base, self._run
            if base is None or r is None:
                return {}
            out = dict(base)
            for c in CODES:
                out[CODE_KEY[c]] = out.get(CODE_KEY[c], 0) + r[c]
            for p, n in r["prev"].items():          # 다시 다룬 줄(지우지 못함·확인 못 함)은 새 결과로 바뀐다
                out[CODE_KEY[p]] = max(0, out.get(CODE_KEY[p], 0) - n)
            return out


def _fsync_dir(d: str) -> None:
    try:
        fd = os.open(d, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def load_job(found_dir: str):
    """목록 폴더에 남은 마지막 작업 상태. 서버가 도는 중에 멈췄으면(파일에 '지우는 중'으로 남음) interrupted 로 읽는다 —
    스스로 이어 하지 않고, 수는 마지막으로 남긴 시점의 값이다(정확한 결과는 줄별 결과에 있다)."""
    d = ff._read_json(os.path.join(found_dir, ff.DEL_JOB))
    if not isinstance(d, dict) or not isinstance(d.get("id"), str) or not isinstance(d.get("state"), str):
        return None
    if d["state"] in ("running", "pausing"):
        d["state"] = "interrupted"
        d["note"] = ("서버가 다시 시작돼 작업이 멈췄습니다. 아래 수는 마지막으로 남긴 시점의 값입니다 — 남은 파일은 "
                     "다시 준비해서 지우세요(이미 처리한 줄은 건너뜁니다).")
    elif d["state"] in ("counting", "ready"):
        d["state"] = "expired"
    return d


def _disk_job_problem(d: dict):
    """목록 폴더에 남은 멈춘 작업을 이어 하기 전에 — 지울 범위를 정하는 값이 온전한가(아니면 사유)."""
    sp = d.get("span")
    if type(sp) is not int or sp < 0:
        return "경계 없음"
    rid = d.get("root_id")
    if not (isinstance(rid, list) and len(rid) == 2 and all(type(x) is int for x in rid)):
        return "스캔 경로 표시 없음"
    for k in ("count", "done", "runs"):
        if type(d.get(k)) is not int or d[k] < 0:
            return k
    pk = d.get("picks")
    if pk is not None:
        if not isinstance(pk, list) or len(pk) > MAX_ITEMS:
            return "고른 줄"
        for x in pk:
            if not (isinstance(x, list) and len(x) == 2 and isinstance(x[0], str) and ff.is_ours(x[0])
                    and type(x[1]) is int and x[1] >= 0):
                return "고른 줄"
    pi = d.get("pi")
    if pi is not None and (type(pi) is not int or pi < 0):
        return "찾는 이름"
    return None


class Manager:
    """엣지 하나의 지우기 작업 — 한 번에 하나만. audit(action, ok, detail, ip) 로 감사 로그를 남긴다."""

    def __init__(self, audit=None) -> None:
        self._lock = threading.RLock()
        self._job = None
        self._audit = audit or (lambda *a, **k: None)
        self._totals = OrderedDict()               # 목록 폴더 → 누적 결과(줄별 결과를 센 값) — 오래 안 쓴 것부터 뺀다
        self._gen: dict = {}                       # 목록 폴더 → 결과가 바뀐 횟수(세는 사이에 바뀌면 옛 값을 남기지 않게)
        self._counting: dict = {}                  # 목록 폴더 → 세는 중 잠금(같은 폴더를 여럿이 동시에 세지 않게)
        self._seq = 0

    # -- 조회
    def _expire(self) -> None:
        j = self._job
        if j is not None and j.state == "ready" and j.ready_at and time.time() > j.ready_at + CONFIRM_TTL:
            with j._lock:
                j.state, j.finished_at = "expired", _now()
            j.save()
            j.log("expired")

    def current(self):
        with self._lock:
            self._expire()
            return self._job

    def busy(self):
        """다른 작업을 막는 작업(세는 중·확인 대기·지우는 중·멈춤)이 있으면 그 작업."""
        j = self.current()
        return j if (j is not None and (j.state in ACTIVE or j.state == "paused")) else None

    def totals(self, found_dir: str) -> dict:
        with self._lock:
            j = self._job
            # 도는 동안, 그리고 끝난 뒤 누적 결과를 다시 셀 때까지(_job_ended)는 '시작할 때 값 + 이번 실행에서 한 것' —
            # 상태는 먼저 '끝남'으로 바뀌고 다시 세기는 그 뒤(작업 파일 저장 다음)라, 그 사이의 조회가 시작 전 값을
            # 받았다(화면은 '끝남'을 보면 더 묻지 않아 옛 누적 수가 그대로 남았다 — 저장이 느린 곳에서, 2.7.0)
            if j is not None and j.found_dir == found_dir and (j.state in ("running", "pausing") or j._tally):
                lt = j.live_totals()
                if lt:
                    return lt
            t = self._totals.get(found_dir)
            if t is not None:
                self._totals.move_to_end(found_dir)
                return dict(t)
            lk = self._counting.setdefault(found_dir, threading.Lock())
        # 줄별 결과 파일을 세는 것은 크기에 비례한다(화면이 1.5초마다·포탈이 주기적으로 부른다) — 같은 폴더는 한 번만 세고
        # 기다린 쪽은 그 값을 쓴다. 세는 사이에 결과가 바뀌면(작업이 끝나 다시 셈) 옛 값을 남기지 않는다.
        with lk:
            with self._lock:
                t = self._totals.get(found_dir)
                g = self._gen.get(found_dir, 0)
            if t is None:
                t = count_status(found_dir)
                with self._lock:
                    if self._gen.get(found_dir, 0) == g:
                        self._remember(found_dir, t)
        with self._lock:
            if self._counting.get(found_dir) is lk:
                self._counting.pop(found_dir, None)
        return dict(t)

    def _remember(self, found_dir: str, t: dict) -> None:
        """센 값을 기억한다(관리자 잠금 안에서) — 64개를 넘으면 오래 안 쓴 것부터 뺀다(예전엔 통째로 비워 매번 다시 셌다)."""
        self._totals[found_dir] = t
        self._totals.move_to_end(found_dir)
        while len(self._totals) > 64:
            self._totals.popitem(last=False)

    def status(self, found_dir: str) -> dict:
        """이 목록 폴더의 작업(지금 것 또는 마지막 것)과 누적 결과."""
        with self._lock:
            self._expire()
            j = self._job
            mine = j is not None and j.found_dir == found_dir
            other = None
            if j is not None and not mine and (j.state in ACTIVE or j.state == "paused"):
                other = {"scan_id": j.scan_id, "state": j.state}
        jd = j.public() if mine else load_job(found_dir)
        if jd is not None and not mine:
            jd.pop("picks", None)
            jd.pop("root_id", None)
            jd["root"] = ff.safe_text(str(jd.get("root") or ""))
            jd["path"] = ff.safe_text(str(jd.get("path") or ""))
        return {"job": jd, "totals": self.totals(found_dir), "other": other}

    def timing(self, found_dir: str):
        """이 목록 폴더의 마지막 작업이 실제로 처리한 수와 걸린 시간 → {"done", "deleted", "secs", "workers"} / 없으면 None.
        모의 실행(finddry)이 '실제로 지우는 속도'로 쓴다 — 화면용 값(0.1초로 반올림)이 아니라 잰 그대로의 시간을 준다
        (‘먼저 100개만’은 0.05초 안에 끝나기도 한다)."""
        with self._lock:
            j = self._job
            if j is not None and j.found_dir == found_dir:
                with j._lock:
                    secs = j.active_secs + ((time.time() - j._t_run) if j._t_run else 0.0)
                    d = {"done": j.done, "deleted": j.deleted, "secs": secs, "workers": j.workers}
            else:
                d = None
        if d is None:
            jd = load_job(found_dir)
            if jd is None:
                return None
            try:
                d = {"done": int(jd.get("done") or 0), "deleted": int(jd.get("deleted") or 0),
                     "secs": float(jd.get("active_secs") or 0.0), "workers": jd.get("workers")}
            except (TypeError, ValueError):
                return None
        return d if (d["deleted"] > 0 and d["secs"] > 0) else None

    # -- 준비·시작·멈춤
    def prepare(self, *, scan_id, root: str, found_dir: str, path: str, pi=None, pattern=None, picks=None,
                limit=None, workers=None, ip: str = "") -> dict:
        if not supported():
            return {"ok": False, "reason": "이 시스템에서는 안전하게 지우는 데 필요한 기능을 쓸 수 없습니다."}
        # 파일 시스템 확인은 관리자 잠금 밖에서(멈춘 NFS 가 다른 요청까지 붙잡지 않게)
        try:
            st = os.stat(root)
            if not _stat.S_ISDIR(st.st_mode):
                raise OSError("폴더가 아닙니다")
            fs = os.statvfs(found_dir)
            if fs.f_bavail * fs.f_frsize < MIN_FREE:
                return {"ok": False, "reason": "목록 저장 폴더의 여유 공간이 부족합니다 — 결과를 남길 수 없으면 지우지 않습니다."}
        except OSError as e:
            return {"ok": False, "reason": "스캔 경로 또는 목록 폴더를 열 수 없습니다: %s" % e}
        old = load_job(found_dir)
        if picks:
            picks = sorted(set((str(f), int(i)) for f, i in picks))
        with self._lock:
            b = self.busy()
            if b is not None:
                return {"ok": False, "reason": "다른 지우기 작업이 있습니다(스캔 #%s) — 끝내거나 그만둔 뒤 다시 하세요."
                                               % b.scan_id, "busy": {"scan_id": b.scan_id, "state": b.state}}
            if old is not None and old.get("state") == "paused":
                return {"ok": False, "reason": "이 스캔에 멈춘 지우기 작업이 있습니다 — 이어서 지우거나 그만둔 뒤 다시 준비하세요.",
                        "busy": {"scan_id": scan_id, "state": "paused"}}
            self._seq += 1
            j = Job(self, found_dir, id="%s-%d-%d" % (scan_id, int(time.time()), self._seq), scan_id=scan_id, root=root,
                    path=path, pi=pi, pattern=pattern, picks=picks, limit=limit, workers=workers,
                    root_id=[st.st_dev, st.st_ino], ip=ip)
            self._job = j
        j.save()
        j.log("prepare", scope=j._scope_text(), workers=j.workers, ip=ip)
        self._audit("find_delete_prepare", True, "scan=%s %s" % (scan_id, j._scope_text()), ip)
        j.start_count()
        return {"ok": True, "job": j.public()}

    def _get(self, job_id: str):
        j = self._job
        return j if (j is not None and j.id == job_id) else None

    def start(self, job_id: str, typed, ip: str = "", scan_id=None, found_dir=None) -> dict:
        with self._lock:
            self._expire()
            j = self._get(job_id)
            if j is None:
                return {"ok": False, "reason": "그 작업이 없습니다 — 다시 준비하세요."}
            if (scan_id is not None and j.scan_id != scan_id) or (found_dir is not None and j.found_dir != found_dir):
                return {"ok": False, "reason": "그 작업은 이 스캔의 것이 아닙니다."}
            if j.state == "expired":
                return {"ok": False, "reason": "확인 시간이 지났습니다 — 다시 준비하세요.", "job": j.public()}
            if j.state != "ready":
                return {"ok": False, "reason": "지금은 시작할 수 없습니다(상태: %s)." % j.state, "job": j.public()}
            try:
                n = int(str(typed).replace(",", "").strip())
            except (TypeError, ValueError):
                n = -1
            if n != j.count or j.count <= 0:
                self._audit("find_delete_start", False, "scan=%s 입력한 수가 다름" % j.scan_id, ip)
                return {"ok": False, "reason": "입력한 수가 지울 파일 수(%d개)와 다릅니다." % j.count, "mismatch": True,
                        "job": j.public()}
            j._base = None
            j.ip = ip or j.ip
            with j._lock:
                j.state, j.started_at = "running", _now()
            j.save()
            j.log("start", count=j.count, bytes=j.bytes, scope=j._scope_text(), workers=j.workers, ip=ip)
            self._audit("find_delete_start", True, "scan=%s %s · %d개" % (j.scan_id, j._scope_text(), j.count), ip)
            j.start_run()
            return {"ok": True, "job": j.public()}

    def pause(self, job_id: str, ip: str = "") -> dict:
        with self._lock:
            j = self._get(job_id)
            if j is None or j.state != "running":
                return {"ok": False, "reason": "지우는 중인 작업이 아닙니다.", "job": j.public() if j else None}
            with j._lock:
                j.state = "pausing"
                j._want = "paused"
                j._stop.set()
            j.ip = ip or j.ip
        self._audit("find_delete_pause", True, "scan=%s" % j.scan_id, ip)
        return {"ok": True, "job": j.public()}

    def resume(self, job_id: str, found_dir=None, ip: str = "", scan_id=None, root=None) -> dict:
        with self._lock:
            j = self._get(job_id)
            if j is not None and ((scan_id is not None and j.scan_id != scan_id)
                                  or (found_dir is not None and j.found_dir != found_dir)):
                return {"ok": False, "reason": "그 작업은 이 스캔의 것이 아닙니다."}
            if j is None and found_dir and root and self.busy() is None:
                d = load_job(found_dir)             # 서버가 다시 시작된 뒤 — 깨끗이 멈춘(paused) 작업만 이어 한다
                if d is not None and d.get("id") == job_id and d.get("state") == "paused":
                    bad = _disk_job_problem(d)
                    if bad:
                        return {"ok": False, "reason": "남아 있던 작업 기록이 올바르지 않습니다(%s) — 그만두고 다시 준비하세요." % bad}
                    # 스캔 경로는 파일에 적힌 값이 아니라 스캔 기록의 값을 쓴다(파일이 바뀌어도 다른 곳을 지우지 않게)
                    sub = d.get("path") if isinstance(d.get("path"), str) else root
                    if ".." in sub.split("/") or not ff.inside(sub, root):
                        return {"ok": False, "reason": "남아 있던 작업의 범위가 스캔 경로 밖입니다 — 다시 준비하세요."}
                    d.pop("id", None)
                    d.update(scan_id=scan_id, root=root, path=sub)
                    j = Job(self, found_dir, id=job_id, **d)
                    self._job = j
            if j is None or j.state != "paused":
                return {"ok": False, "reason": "이어 할 수 있는 작업이 아닙니다.", "job": j.public() if j else None}
            if j.done >= j.count:
                return {"ok": False, "reason": "남은 파일이 없습니다.", "job": j.public()}
            j._base = None
            j.ip = ip or j.ip
            with j._lock:
                j.state, j.note, j.err = "running", None, None
            j.save()
            j.log("resume", ip=ip, **j._counts())
            self._audit("find_delete_resume", True, "scan=%s 남은 %d개" % (j.scan_id, j.count - j.done), ip)
            j.start_run()
            return {"ok": True, "job": j.public()}

    def cancel(self, job_id: str, found_dir=None, ip: str = "") -> dict:
        with self._lock:
            j = self._get(job_id)
            if j is None:
                d = load_job(found_dir) if found_dir else None
                if d is not None and d.get("id") == job_id and d.get("state") == "paused":
                    d["state"], d["finished_at"] = "cancelled", _now()     # 다시 시작된 뒤 남아 있던 멈춘 작업
                    d.pop("id", None)
                    j = Job(self, found_dir, id=job_id, **d)
                    j.save()
                    j.log("cancelled", ip=ip, **j._counts())
                    self._audit("find_delete_cancel", True, "scan=%s" % j.scan_id, ip)
                    return {"ok": True, "job": j.public()}
                return {"ok": False, "reason": "그 작업이 없습니다."}
            final = False
            with j._lock:                       # 상태 확인과 멈춤 신호를 한 번에(세기가 막 끝나는 순간과 엇갈리지 않게)
                st = j.state
                if st in ("ready", "paused"):
                    j.state, j.finished_at = "cancelled", _now()
                    final = True
                elif st in ("counting", "running", "pausing"):
                    if st == "running":
                        j.state = "pausing"
                    j._want = "cancelled"
                    j._stop.set()
            if st not in ("ready", "paused", "counting", "running", "pausing"):
                return {"ok": False, "reason": "이미 끝난 작업입니다.", "job": j.public()}
            j.ip = ip or j.ip
            if final:
                j.save()
                j.log("cancelled", ip=ip, **j._counts())
        self._audit("find_delete_cancel", True, "scan=%s" % j.scan_id, ip)
        return {"ok": True, "job": j.public()}

    # -- 내부
    def _recount(self, found_dir: str) -> dict:
        t = count_status(found_dir)
        with self._lock:
            self._gen[found_dir] = self._gen.get(found_dir, 0) + 1
            self._remember(found_dir, t)
        return dict(t)

    def _job_ended(self, j: Job, state: str, cnt: dict, why) -> None:
        self._recount(j.found_dir)
        self._audit("find_delete_" + state, state not in ("error",),
                    "scan=%s 지움 %d/%d · 없음 %d · 달라짐 %d · 못 지움 %d · 경로 바뀜 %d%s%s"
                    % (j.scan_id, cnt["deleted"], cnt["count"], cnt["gone"], cnt["changed"], cnt["failed"],
                       cnt["unsafe"], (" · 확인 못 함 %d" % cnt["pending"]) if cnt.get("pending") else "",
                       (" · " + str(why)[:200]) if why else ""), j.ip or "")

    def shutdown(self, timeout: float = 20.0) -> None:
        """서버를 내릴 때 — 지우는 중이면 묶음을 끝내고 멈춘다(멈춘 작업은 다시 켠 뒤 사람이 이어 한다)."""
        with self._lock:
            j = self._job
            if j is None or j.state not in ("counting", "running", "pausing"):
                return
            with j._lock:
                if j.state == "running":
                    j.state = "pausing"
                j._want = j._want or ("paused" if j.state != "counting" else "cancelled")
                j._stop.set()
            t = j._thread
        if t is not None:
            t.join(timeout)


# ---------------------------------------------------------------- 지운 기록 내려받기

RESULT_CSV_HEAD = "﻿경로,크기(바이트),수정한 날,소유자(uid),찾는 이름,결과\r\n"     # 지운 기록 CSV 의 머리줄


def iter_result_csv(found_dir: str):
    """줄별 결과가 있는 항목을 CSV 줄로 차례로(지움·이미 없음·달라짐·못 지움·경로 바뀜) — 메모리에 다 올리지 않는다."""
    spec = ff.read_spec(found_dir) or {"patterns": []}
    pats = spec["patterns"]
    yield RESULT_CSV_HEAD
    for e in ff.read_manifest(found_dir):
        f = e.get("f")
        if not f:
            continue
        st = read_status(found_dir, f)
        if not st or not st.strip(b"\0"):
            continue
        try:
            for rel, i, nm, size, mt, uid, pi, _t in ff.iter_part(os.path.join(found_dir, f)):
                code = st[i] if i < len(st) else 0
                if not code:
                    continue
                try:
                    when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(mt))
                except (OverflowError, ValueError, OSError):
                    when = ""
                yield ",".join((ff.csv_cell(ff._join(ff._join(e["p"], rel), nm)), str(size), when, str(uid),
                                ff.csv_cell(ff.pattern_label(pats[pi]) if 0 <= pi < len(pats) else ""),
                                CODE_KO.get(code, str(code)))) + "\r\n"
        except (OSError, EOFError):
            continue
