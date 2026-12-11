"""찾은 파일 지우기(2.2.0) — 저장해 둔 '찾은 목록'(findfiles.py)에서 고른 범위의 파일을 지운다.

이 프로그램이 스캔 대상에 **쓰는** 유일한 기능이다(스캔·찾기는 읽기만 한다). 지운 파일은 이 프로그램으로 되살릴 수
없다(복사본을 만들지 않는다) — 그래서 지우기까지 여러 단계를 둔다:

  · 기본 꺼짐(설정 ``find_delete``) · 엣지 화면에서 로그인한 사람만 · 끝난 스캔의 목록만
  · 준비(세기) → 정확한 수를 화면에 보여 줌 → **그 수를 직접 입력**해야 시작(CONFIRM_TTL 안에)
  · 지우기 직전에 파일을 다시 확인한다: 일반 파일인가, 크기·수정 시각·소유자가 목록과 같은가 — 다르면 건너뛴다
  · 경로의 폴더를 하나씩 **링크를 따라가지 않고** 연다 — 폴더가 링크로 바뀌었으면 건너뛴다(스캔 경로 밖을 지우지 않는다)
  · 링크·특수 파일은 지우지 않는다 · 폴더는 지우지 않는다(빈 폴더가 남는다)
  · '먼저 100개만' · 일시정지/이어하기 · 처음 BREAK_AFTER 개를 하나도 못 지우면 스스로 멈춘다(마운트가 풀린 경우 등)
  · 서버가 다시 시작해도 스스로 이어서 지우지 않는다 — 승인할 때 그렇게 하라고 켠 작업(plan.auto)만 예외(2.11.0)
  · 회차로 나눠 지우기(2.11.0): 승인은 한 번(전체 수 입력), 실행은 계획(plan) 안에서 여러 회차로 —
    허용 시간대(매일 몇 시~몇 시) · 한 회차의 파일 수/시간 상한 · 초당 파일 수 상한. 시간대가 끝나거나 상한을 채우면
    '기다림'(waiting)으로 서고, 다음 시간대에 스스로 이어 한다(Manager.due/wake — 서버가 주기적으로 본다).
    사람이 멈춘 것 · 스스로 멈춘 것(지우지 못함이 많음) · 오류는 '멈춤'(paused) — 사람이 이어 해야 한다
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
HELD = ("paused", "waiting")     # 일꾼 없이 서 있는 작업: 멈춤(사람이 이어 한다) · 기다림(정한 때에 스스로 이어 한다)
WALK = 2                         # 범위를 읽는 방식의 판: 2 = 끝난 것은 풀지 않고 넘긴다 + 경계를 자리(조각·줄)로도 적는다(2.11.0)
PLAN_PER_MAX = 10 ** 12          # 한 회차의 파일 수 상한의 범위
PLAN_SECS_MIN = 60               # 한 회차의 시간 상한의 범위(초)
PLAN_SECS_MAX = 7 * 86400
PLAN_RATE_MAX = 100000           # 초당 파일 수 상한의 범위
ROUNDS_KEEP = 60                 # 작업 파일에 남기는 회차 기록 수(오래된 것부터 버린다 — 전부는 delete_log.jsonl 에 있다)
REDO_KEEP = 4096                 # 작업 파일에 남기는 '넘겼지만 손대지 못한 줄' 구간 수(멈출 때마다 많아야 일꾼 수의 5배쯤 생긴다)
IDLE_ROUNDS = 3                  # 스스로 끝난 회차가 이만큼 잇달아 한 줄도 다루지 못하면 기다리지 않고 멈춘다(사람이 본다)
TS_MAX = 1e11                    # 작업 파일의 시각 값으로 받는 범위(초) — 그 밖(무한대·숫자 아님 포함)은 없는 값으로 본다
NO_PLAN = {"win": None, "per": None, "secs": None, "rate": None, "auto": False}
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


# ---------------------------------------------------------------- 계획(회차로 나눠 지우기 — 2.11.0)

def _wall() -> float:
    """지금 시각(초). 시간대·회차 판단이 모두 이것을 쓴다(테스트가 바꿔 끼운다)."""
    return time.time()


_DIGITS = frozenset("0123456789")


def _hhmm(v):
    """"22:00" → 분(0~1439) / 올바르지 않으면 None."""
    if not isinstance(v, str):
        return None
    a, sep, b = v.strip().partition(":")
    if not sep or not (0 < len(a) <= 2 and len(b) == 2 and set(a + b) <= _DIGITS):
        return None                # 아스키 숫자만(²·٣ 같은 글자는 isdigit 은 참이지만 int 가 받지 않거나 다른 수가 된다)
    h, m = int(a), int(b)
    return h * 60 + m if (0 <= h <= 23 and 0 <= m <= 59) else None


def win_text(win) -> str:
    return "%02d:%02d~%02d:%02d" % (win[0] // 60, win[0] % 60, win[1] // 60, win[1] % 60) if win else ""


def normalize_plan(raw):
    """계획을 정리한다 → (계획, None) / (None, 사유). 값이 없으면(None·빈 값) 그 조건 없음.
        win   매일 허용 시간대(서버 시각): "22:00-06:00" 또는 [시작 분, 끝 분] — 시작이 끝보다 늦으면 자정을 넘긴다
        per   한 회차에 다루는 파일 수 상한 · secs  한 회차의 시간 상한(초) · rate  초당 파일 수 상한
        auto  서버가 다시 시작해도 다음 허용 시간에 스스로 이어 한다(기본 끔)"""
    if raw is None:
        return dict(NO_PLAN), None
    if not isinstance(raw, dict):
        return None, "plan 은 객체여야 합니다."
    out = dict(NO_PLAN)
    w = raw.get("win")
    if w not in (None, "", []):
        if isinstance(w, str):
            a, sep, b = w.replace("~", "-").partition("-")
            w = [_hhmm(a), _hhmm(b)] if sep else None
        if not (isinstance(w, (list, tuple)) and len(w) == 2 and all(type(x) is int and 0 <= x < 1440 for x in w)):
            return None, "허용 시간대는 22:00-06:00 처럼 적습니다."
        if w[0] == w[1]:
            return None, "허용 시간대의 시작과 끝이 같습니다 — 시간대를 두지 않으려면 비워 두세요."
        out["win"] = [w[0], w[1]]
    for key, lo, hi, name in (("per", 1, PLAN_PER_MAX, "한 회차의 파일 수"), ("secs", PLAN_SECS_MIN, PLAN_SECS_MAX,
                                                                             "한 회차의 시간(초)"),
                              ("rate", 1, PLAN_RATE_MAX, "초당 파일 수 상한")):
        v = raw.get(key)
        if v is None or v == "":
            continue
        if type(v) is not int or not (lo <= v <= hi):
            return None, "%s 는 %d~%d 사이의 숫자여야 합니다." % (name, lo, hi)
        out[key] = v
    a = raw.get("auto")
    if a is not None and type(a) is not bool:
        return None, "auto 는 참/거짓이어야 합니다."
    out["auto"] = bool(a)
    return out, None


def plan_text(plan) -> str:
    """기록(작업 기록·감사 로그)에 남기는 한 줄."""
    if not plan:
        return "계획 없음"
    out = []
    if plan.get("win"):
        out.append("시간대 " + win_text(plan["win"]))
    if plan.get("per"):
        out.append("회차 %d개" % plan["per"])
    if plan.get("secs"):
        out.append("회차 %d초" % plan["secs"])
    if plan.get("rate"):
        out.append("초당 %d개" % plan["rate"])
    if plan.get("auto"):
        out.append("다시 시작해도 이어 함")
    return " · ".join(out) or "계획 없음"


def in_window(win, t: float) -> bool:
    """시각 t 가 허용 시간대 안인가(시간대가 없으면 늘 참). 끝 시각은 들지 않는다(22:00~06:00 의 06:00 은 밖)."""
    if not win:
        return True
    lt = time.localtime(t)
    m = lt.tm_hour * 60 + lt.tm_min
    a, b = win
    return (a <= m < b) if a < b else (m >= a or m < b)


def _next_at(minute: int, t: float) -> float:
    """t 보다 뒤에 처음 오는 '매일 minute 분'의 시각(서버 시각 — 서머타임은 mktime 에 맡긴다)."""
    lt = time.localtime(t)
    for day in (0, 1, 2):
        x = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday + day, minute // 60, minute % 60, 0, 0, 0, -1))
        if x > t:
            return x
    return t + 86400.0


def next_open(win, t: float) -> float:
    """t 보다 뒤에 허용 시간대가 처음 '시작'하는 시각(t 가 시간대 안이어도 다음 시작). 시간대가 없으면 t."""
    return _next_at(win[0], t) if win else t


def next_close(win, t: float):
    """t 보다 뒤에 허용 시간대가 처음 '끝나는' 시각 / 시간대가 없으면 None."""
    return _next_at(win[1], t) if win else None


def win_secs(win):
    """허용 시간대의 길이(초) / 없으면 None."""
    if not win:
        return None
    return ((win[1] - win[0]) % 1440) * 60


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

_DONE_MASK = bytes(0 if c in RETRY else 1 for c in range(256))   # 결과 코드 → '끝난 줄'(다시 손대지 않는다)이면 1


def part_finished(st: bytes, lines: int) -> bool:
    """줄별 결과로 본 조각 — lines 줄 모두에 끝 결과가 있는가(아직 안 함·지우지 못함·확인 못 함이 하나도 없다)."""
    return lines > 0 and len(st) >= lines and not any(st.count(bytes((c,))) for c in RETRY)


def scope_items(found_dir: str, path: str, pidx, picks, fast: bool = False):
    """범위 안의 항목을 늘 같은 순서로 → (조각 파일, 줄, 폴더, 이름, 크기, 수정 시각, uid, 종류, 지금 결과 코드).
    picks 가 있으면 고른 줄만, 없으면 폴더 path 아래 전부(pidx: 찾는 이름 하나로 좁힘).

    fast(지우기 작업의 세기·지우기 — 2.11.0, 고른 줄에는 쓰지 않는다): 이미 끝난 것은 목록 줄을 풀지 않고 넘긴다.
    순서와 줄 번호는 같다. 이어 할 때마다 목록을 처음부터 다시 읽는 비용이 끝난 만큼 줄어든다.
      · 조각 전체가 끝났으면(단위 전체가 범위 안일 때) 조각을 열지 않고 한 줄만 낸다:
        (조각, None, None, None, 0, 0, 0, "", 그 조각에 있는 범위의 항목 수)
      · 끝난 줄은 이름 없이 낸다: (조각, 줄, 폴더, None, 0, 0, 0, "f", 결과 코드) — 끝 결과는 일반 파일 줄에만 남는다"""
    if picks or not fast:
        src = ff.iter_picked(found_dir, picks) if picks else ff.iter_found(found_dir, path, pidx)
        cur = None
        st = b""
        for f, i, d, name, size, mtime, uid, _pi, typ in src:
            if f != cur:
                cur = f
                st = read_status(found_dir, f)
            yield f, i, d, name, size, mtime, uid, typ, (st[i] if i < len(st) else 0)
        return
    for e, whole, cnt in ff._units_for(found_dir, path, pidx):
        f = e["f"]
        st = read_status(found_dir, f)
        if whole and part_finished(st, sum(e["n"])):
            yield f, None, None, None, 0, 0, 0, "", cnt
            continue
        mask = st.translate(_DONE_MASK) if (st and pidx is None) else None
        try:
            for d, i, rec in ff._part_items(os.path.join(found_dir, f), e["p"], whole, path, pidx, [0], done=mask):
                if rec is None:
                    yield f, i, d, None, 0, 0, 0, "f", st[i]
                else:
                    yield f, i, d, rec[0], rec[1], rec[2], rec[3], rec[5], (st[i] if i < len(st) else 0)
        except ff.READ_ERRORS:              # 없음·끊김·잘림·압축이 깨짐 — 그 조각은 건너뛴다
            continue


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


def _bad_name(name) -> bool:
    """폴더 안의 이름 하나로 쓸 수 없는 값인가(글이 아님 · 빈 값 · 구분자 · NUL · '.' · '..')."""
    return not isinstance(name, str) or not name or "/" in name or "\0" in name or name in (".", "..")


def lstat_one(dfd: int, name: str):
    """폴더 fd 안의 이름 하나를 **링크를 따라가지 않고** 본다 → (stat 결과, 0, None) 또는 (None, 결과 코드, 오류 글).
    이름 검사와 보기를 한 곳에서 한다 — 지우기(check_one) · 모의 실행(finddry) · 목록으로 지우기(rmlist)가 같은 것을 쓴다."""
    if _bad_name(name):
        return None, UNSAFE, "이름이 올바르지 않음"
    try:
        os.fsencode(name)                 # 파일 시스템 이름으로 바꿀 수 없는 글자(짝 없는 서로게이트 등)
    except (UnicodeError, TypeError):
        return None, UNSAFE, "이름이 올바르지 않음"
    try:
        st = os.stat(name, dir_fd=dfd, follow_symlinks=False)
    except FileNotFoundError:
        return None, GONE, None
    except OSError as e:
        return None, FAILED, "%s: %s" % (type(e).__name__, e.strerror or e)
    return st, UNTOUCHED, None


def unlink_one(dfd: int, name: str):
    """폴더 fd 안의 이름 하나를 지운다(확인은 부르는 쪽이 먼저 한다) → (결과 코드, 오류 글 또는 None)."""
    try:
        os.unlink(name, dir_fd=dfd)
    except FileNotFoundError:
        return GONE, None
    except OSError as e:
        return FAILED, "%s: %s" % (type(e).__name__, e.strerror or e)
    return DELETED, None


def check_one(dfd: int, name: str, size: int, mtime: int, uid: int):
    """폴더 fd 안의 파일 하나가 목록과 같은지 다시 확인한다(지우지 않는다) → (결과 코드, 오류 글 또는 None).
    결과 코드 0(UNTOUCHED) = 지울 수 있음: 일반 파일이고 크기·수정 시각·소유자가 목록과 같다(링크는 따라가지 않는다).
    지우기(remove_one)와 모의 실행(finddry)이 같은 확인을 쓴다."""
    if _bad_name(name):
        return UNSAFE, "이름이 올바르지 않음"
    if not all(type(v) is int for v in (size, mtime, uid)):     # 목록 줄이 깨짐(bool 도 아니어야)
        return UNSAFE, "목록의 값이 올바르지 않음"
    st, code, emsg = lstat_one(dfd, name)
    if st is None:
        return code, emsg
    if (not _stat.S_ISREG(st.st_mode) or st.st_size != size or int(st.st_mtime) != mtime or st.st_uid != uid):
        return CHANGED, None
    return UNTOUCHED, None


def remove_one(dfd: int, name: str, size: int, mtime: int, uid: int):
    """폴더 fd 안의 파일 하나를 다시 확인하고 지운다 → (결과 코드, 오류 글 또는 None).
    일반 파일이고 크기·수정 시각·소유자가 목록과 같을 때만 지운다(링크는 따라가지 않는다)."""
    code, emsg = check_one(dfd, name, size, mtime, uid)
    if code != UNTOUCHED:
        return code, emsg
    return unlink_one(dfd, name)


# ---------------------------------------------------------------- 작업

def _now() -> float:
    return round(time.time(), 3)


def _ts(v):
    """작업 파일의 시각·시간 값 → 쓸 수 있는 초(유한하고 범위 안) / 아니면 None. 파일이 깨졌거나 누가 고쳤어도
    무한대·숫자 아님·터무니없이 큰 값이 시각 계산(localtime)과 화면 응답(JSON)을 깨지 않게 한다."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    try:
        v = float(v)
    except OverflowError:
        return None
    return v if 0.0 <= v < TS_MAX else None        # 숫자 아님(nan)은 비교가 거짓이라 여기서 걸러진다


def _mark_of(v):
    """작업 파일의 '넘긴 자리' → "start"(아직 넘긴 것이 없음) · [조각, 줄] · 올바르지 않으면 None(옛 작업처럼 다룬다)."""
    if v == "start":
        return "start"
    e = _edge_of(v)
    return e if (isinstance(e, list) and e[1] is not None) else None


def _redo_of(v) -> list:
    """작업 파일의 '넘겼지만 손대지 못한 줄' 구간들 → [[조각, 첫 줄, 끝 줄], ...](올바른 것만, REDO_KEEP 개까지)."""
    out: list = []
    for x in (v if isinstance(v, list) else ()):
        if (isinstance(x, (list, tuple)) and len(x) == 3 and isinstance(x[0], str) and x[0].endswith(ff.PART_EXT)
                and ff.is_ours(x[0]) and type(x[1]) is int and type(x[2]) is int and 0 <= x[1] <= x[2]):
            out.append([x[0], x[1], x[2]])
            if len(out) >= REDO_KEEP:
                break
    return out


def _edge_of(v):
    """작업 파일의 경계 자리 → "end"(범위의 끝까지) · [조각, 줄 또는 None(그 조각 끝까지)] · 올바르지 않으면 None."""
    if v == "end":
        return "end"
    if (isinstance(v, (list, tuple)) and len(v) == 2 and isinstance(v[0], str) and v[0].endswith(ff.PART_EXT)
            and ff.is_ours(v[0]) and (v[1] is None or (type(v[1]) is int and v[1] >= 0))):
        return [v[0], v[1]]
    return None


class Job:
    """지우기 작업 하나: 세기(counting) → 확인 대기(ready) → 지우는 중(running) ⇄ 멈춤(paused)·기다림(waiting) → 끝(done).
    끝 상태: done · empty(지울 것이 없음) · cancelled · expired(확인 시간이 지남) · interrupted(서버가 멈춤) · error.
    회차 = 시작·이어하기 한 번(runs). 서 있는 까닭(hold): user(사람이 멈춤) · off(설정을 끔) · trip(스스로 멈춤) ·
    error · shutdown(서버를 내림) · restart(다시 시작돼 기다림이 풀림) · window(허용 시간대 밖) · round(회차 한도를 채움)."""

    KEEP = ("id", "scan_id", "root", "path", "pi", "pattern", "picks", "limit", "workers", "state", "count", "bytes",
            "skip_type", "already", "done", "deleted", "deleted_bytes", "gone", "changed", "failed", "unsafe",
            "created_at", "ready_at", "started_at", "finished_at", "note", "err", "err_sample", "tripped",
            "root_id", "active_secs", "span", "runs", "pending", "plan", "hold", "held_at", "rounds", "edge", "walk",
            "barren", "mark", "redo", "idle")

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
        self.runs = int(kw.get("runs") or 0)              # 시작·이어하기 횟수(회차)
        self.ip = kw.get("ip") or ""                       # 마지막으로 이 작업을 다룬 접속 주소(끝 감사 기록용, 파일에 남기지 않음)
        self.created_at = _ts(kw.get("created_at")) or _now()
        self.ready_at = _ts(kw.get("ready_at"))
        self.started_at = _ts(kw.get("started_at"))
        self.finished_at = _ts(kw.get("finished_at"))
        self.note = kw.get("note")
        self.err = kw.get("err")
        self.err_sample = kw.get("err_sample")            # 지우지 못한 사유의 예(처음 것)
        self.tripped = bool(kw.get("tripped"))            # 스스로 멈춘 적이 있다(이어 하면 다시 멈추지 않는다)
        self.root_id = kw.get("root_id")                  # 준비할 때 스캔 경로의 [장치, inode] — 시작·이어하기 때 같아야 한다
        self.active_secs = _ts(kw.get("active_secs")) or 0.0
        pl = normalize_plan(kw.get("plan"))[0] if isinstance(kw.get("plan"), dict) else None
        self.plan = pl or dict(NO_PLAN)                    # 회차 계획 — 바꿀 때는 통째로 갈아 끼운다(안을 고치지 않는다)
        self.hold = kw.get("hold") if isinstance(kw.get("hold"), str) else None       # 서 있는 까닭(멈춤·기다림일 때)
        self.held_at = _ts(kw.get("held_at"))              # 선 시각 — 다음에 이어 할 때를 여기서 센다
        rs = kw.get("rounds")
        self.rounds = [r for r in rs if isinstance(r, dict)][-ROUNDS_KEEP:] if isinstance(rs, list) else []
        self.walk = WALK if kw.get("walk") == WALK else 0  # 범위를 읽는 방식(세기와 지우기가 같아야 한다)
        self.edge = _edge_of(kw.get("edge"))               # 경계의 자리: "end"(범위의 끝까지) 또는 [조각, 줄]
        self.wait_why = None                               # 기다리는 작업을 지금 이어 하지 못하는 사유(파일에 남기지 않는다)
        # 하나도 지우지 못한 채 끝난 회차들에서 다룬 줄 수(잇달아). 스스로 시작한 다음 회차의 '하나도 못 지우면 멈춤'에 더한다 —
        # 회차가 작아도(한도 200개 아래) 못 지우는 일이 밤마다 조용히 이어지지 않는다. 사람이 이어 하면 0 부터 다시 센다
        self.barren = max(0, int(kw.get("barren") or 0))
        # 이 작업이 어디까지 넘겼나(2.11.0). 넘긴 자리(mark) 뒤는 지우지 못했던 줄·결과를 모르는 줄도 다시 시도하고, 그 앞은
        # 아직 손대지 않은 줄(0)과 '넘겼지만 손대지 못한 줄'(redo — 멈출 때 일꾼이 버린 묶음)만 다룬다. 이 작업이 이미 시도한
        # 줄을 다시 세지 않으면서, 예전 작업이 지우지 못한 줄을 첫 회차만이 아니라 모든 회차에서 다시 시도한다.
        # mark 가 없으면(2.10 까지의 작업을 이어 할 때) 예전처럼 첫 실행 뒤에는 손대지 않은 줄만 다룬다
        self.mark = _mark_of(kw.get("mark"))
        self.redo = _redo_of(kw.get("redo"))
        self.idle = max(0, int(kw.get("idle") or 0))       # 스스로 끝난 회차가 잇달아 한 줄도 다루지 못한 횟수
        self.cur = None
        self.rate = 0.0
        self._lock = threading.Lock()
        self._save_lock = threading.Lock()
        self._stop = threading.Event()
        self._want = None                                  # 멈춘 뒤의 상태("paused" / "waiting" / "cancelled")
        self._hold = None                                  # 멈추는 까닭(hold 로 남는다)
        self._pace_lock = threading.Lock()
        self._pace_at = 0.0                                # 속도 상한: 다음 묶음이 시작해도 되는 시각(monotonic)
        self._t_plan = 0.0                                 # 이번 회차를 시작한 시각(_wall — 회차의 시간 상한)
        self._round0 = None                                # 이번 회차를 시작한 시각(기록용)
        self._thread = None
        self._ending = 0                # 끝 처리(마지막 기록 · 작업 기록 · 다시 세기·알림)를 하는 중인 실행 수 — 상태는 이미 끝·멈춤으로
        #                                 보이지만 손은 아직 가 있다(2.16.1: 그동안 자동 업그레이드를 미루고, 내릴 때 기다린다)
        self._run = None                                   # 이번 실행(시작·이어하기 한 번)의 수
        self._first = True                                 # 이번 실행이 이 작업의 첫 실행인가
        self._redo_new: list = []                          # 이번 실행에서 넘겼지만 손대지 못한 줄 구간
        self._base = None                                  # 이번 실행을 시작할 때 이 폴더의 누적 결과
        self._tally = 0                                    # 누적 결과에 아직 다시 세어 넣지 않은 실행의 번호(0 = 없음)
        self._saved = 0.0
        self._t_run = 0.0
        self._t_rate = (0.0, 0)

    # -- 내보내기
    def to_dict(self) -> dict:
        d = {k: getattr(self, k) for k in self.KEEP}
        d["picks"] = [list(x) for x in self.picks] if self.picks else None
        d["rounds"] = list(self.rounds)
        d["edge"] = list(self.edge) if isinstance(self.edge, list) else self.edge
        d["mark"] = list(self.mark) if isinstance(self.mark, list) else self.mark
        d["redo"] = [list(x) for x in self.redo]
        return d

    def due_at(self, now: float) -> float:
        """기다리는 작업이 이어 할 수 있게 되는 시각(이미 됐으면 now).
        회차 한도를 채워 선 작업은 그 뒤에 '새로 시작하는' 허용 시간대부터, 시간대 밖이라 선 작업은 시간대 안이면 바로."""
        win = self.plan.get("win")
        t = now
        if self.hold == "round" and win:
            t = max(t, next_open(win, self.held_at if self.held_at is not None else now))
        if not in_window(win, t):
            t = next_open(win, t)
        return t

    def _left_rounds(self, secs: float):
        """지금까지의 속도로 본 남은 회차 수(어림) / 회차를 나누는 조건이 없거나 아직 잰 것이 없으면 None."""
        left = self.count - self.done
        if left <= 0 or self.done <= 0 or secs <= 0:
            return None
        pl = self.plan
        lim = [x for x in (pl.get("secs"), win_secs(pl.get("win"))) if x]
        cap = (self.done / secs) * min(lim) if lim else None
        if pl.get("per"):
            cap = min(cap, pl["per"]) if cap is not None else pl["per"]
        if not cap or cap < 1:
            return None
        return int(-(-left // cap))

    def public(self) -> dict:
        with self._lock:
            d = self.to_dict()
            d["n_picks"] = len(self.picks) if self.picks else 0
            d.pop("picks", None)
            d.pop("root_id", None)
            for k in ("edge", "walk", "mark", "redo"):
                d.pop(k, None)
            d["cur"] = ff.safe_text(self.cur) if self.cur else None
            d["rate"] = round(self.rate, 1)
            left = max(0, self.count - self.done)
            d["eta"] = int(left / self.rate) if (self.state == "running" and self.rate > 0) else None
            d["expires_at"] = (self.ready_at + CONFIRM_TTL) if (self.state == "ready" and self.ready_at) else None
            secs = self.active_secs + ((time.time() - self._t_run) if self._t_run else 0.0)
            d["active_secs"] = round(secs, 1)
            # 회차(2.11.0): 계획 · 이번 회차에 한 것 · 기다리면 언제 이어 하는가 · 지우는 중이면 시간대가 언제 끝나는가
            now = _wall()
            win = self.plan.get("win")
            live = self.state in ("running", "pausing")
            d["plan"] = dict(self.plan)
            d["rounds"] = d["rounds"][-12:]
            d["round"] = self.runs
            d["round_done"] = self._run["done"] if (live and self._run) else None
            d["round_secs"] = round(now - self._t_plan, 1) if (live and self._t_plan) else None
            d["next_at"] = round(self.due_at(now), 3) if self.state == "waiting" else None
            d["win_end"] = next_close(win, now) if (live and win) else None
            d["in_window"] = in_window(win, now)
            d["wait_why"] = self.wait_why if self.state == "waiting" else None
            d["left_rounds"] = self._left_rounds(secs) if self.state in ("running", "pausing", "paused", "waiting") else None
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
        fast = self.walk == WALK
        last = None                                  # 마지막으로 본 자리(조각, 줄) — 다 못 보고 끝났을 때의 경계
        full = True                                  # 범위를 끝까지 봤다
        try:
            for f, i, _d, _name, size, _mt, _uid, typ, code in scope_items(self.found_dir, self.path, self.pi, self.picks,
                                                                           fast=fast):
                if self._stop.is_set():
                    full = False
                    break
                if i is None:                        # 끝난 조각 — 열지 않고 넘겼다(code = 그 조각에 있는 범위의 항목 수)
                    k += code
                    already += code
                    last = (f, None)
                    continue
                k += 1                               # 범위의 몇 번째 항목까지 봤나(지울 때의 경계)
                last = (f, i)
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
                    full = False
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
            if fast:                                 # 경계를 자리로도 적는다 — 넘긴 조각의 수가 어긋나도 이 자리 뒤는 다루지 않는다
                self.edge = "end" if (full or last is None) else [last[0], last[1]]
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
        """한 번 돌린다(시작·이어하기 = 회차). 경계 안에서 이 작업이 **아직 시도하지 않은** 지울 수 있는 줄을 다룬다:
        넘긴 자리(mark) 뒤의 줄(RETRY — 예전 작업이 지우지 못한 줄 포함) + 그 앞의 손대지 않은 줄·넘겼지만 손대지 못한 줄.
        이 작업이 이미 시도한 줄(지우지 못함·확인 못 함 포함)은 다시 다루지도 다시 세지도 않는다."""
        self._stop.clear()
        self._redo_new = []
        self._want = None
        self._hold = None
        self._first = self.runs == 0
        self.runs += 1
        self._tally = self.runs
        self._run = {"done": 0, "prev": {FAILED: 0, PENDING: 0}, DELETED: 0, GONE: 0, CHANGED: 0, FAILED: 0,
                     UNSAFE: 0, PENDING: 0}
        with self._lock:
            self.hold = self.held_at = self.wait_why = None
        self._pace_at = 0.0
        self._t_plan = _wall()
        self._round0 = _wall()                             # 계획이 보는 그 시계로 적는다(허용 시간대와 같은 기준)
        self._thread = threading.Thread(target=self._runner, name="find-del-run", daemon=True)
        self._thread.start()

    def _halt(self, want: str, hold: str) -> None:
        """일꾼들을 세운다. 먼저 온 까닭이 남는다(그만두기는 관리자가 _want 를 직접 바꿔 늘 이긴다)."""
        with self._lock:
            if self._want is None:
                self._want, self._hold = want, hold
        self._stop.set()

    def _clock(self) -> None:
        """허용 시간대가 끝났는가 · 회차의 시간 상한을 넘겼는가(목록을 읽는 스레드가 0.5초쯤마다 본다)."""
        if self._stop.is_set():
            return
        pl = self.plan
        now = _wall()
        if pl.get("win") and not in_window(pl["win"], now):
            self._halt("waiting", "window")
        elif pl.get("secs") and now - self._t_plan >= pl["secs"]:
            self._halt("waiting", "round")

    def _finish(self, state: str, err=None, note=None, hold=None, natural: bool = False) -> None:
        """한 실행을 끝 상태로 옮긴다. natural: 목록을 읽던 쪽이 스스로 낸 결과(끝·회차 한도) — 멈춤·그만두기·시간대 끝이
        그 사이에 들어왔으면 **이 잠금 안에서** 그것을 따른다(잠금 밖에서 먼저 정하면, 막 누른 멈춤이 '기다림'에 덮여
        다음 허용 시간에 스스로 이어 했다)."""
        with self._lock:
            run = self.runs                    # 끝 상태가 보이기 전에 잡는다(보이자마자 이어 하기가 다음 실행을 시작할 수 있다)
            if self._want == "cancelled" and state in HELD:
                state, hold = "cancelled", None            # 그만두기는 서는 까닭이 무엇이든 이긴다
            elif natural and (self._want is not None or self._stop.is_set()):
                state, hold = self._want or "paused", self._hold
            rr = (self._run or {}) if self._round0 is not None else None
            if rr is not None and state == "waiting" and not rr.get("done", 0):
                self.idle += 1                 # 스스로 끝난 회차가 한 줄도 다루지 못했다(시간대·시간 상한이 너무 짧다 등)
                if self.idle >= IDLE_ROUNDS:
                    state, hold = "paused", "trip"
                    note = ("회차 %d번이 잇달아 한 줄도 다루지 못하고 끝나 멈췄습니다 — 허용 시간대나 회차의 시간 상한이 "
                            "목록을 읽는 데 걸리는 시간보다 짧은 것 같습니다. 시간을 늘리고 ‘이어서 지우기’를 누르세요."
                            % self.idle)
            elif rr is not None:
                self.idle = 0
            if state in HELD and self.count and self.done >= self.count:
                state = "done"                 # 멈춤을 누른 사이에 다 끝났다
            if state == "done" and self.done < self.count and not note:
                note = ("이번 작업에서 다루지 못한 줄 %d개 — 지우지 못했거나 결과를 몰랐던 줄을 멈춘 사이에 다시 다루지 않았습니다. "
                        "다시 준비하면 다시 시도합니다." % (self.count - self.done))
            if state == "waiting" and hold == "round" and not self.plan.get("win"):
                state = "paused"               # 기다릴 시간대가 없다 — 회차 한도를 채우면 사람이 다음 회차를 시작한다
            held = state in HELD
            hold = (hold or "user") if held else None
            self.state = state
            self.hold = hold
            self.held_at = _wall() if held else None
            if err:
                self.err = err
            if note:
                self.note = note
            if not held:
                self.finished_at = _now()
            secs = 0.0
            if self._t_run:
                secs = time.time() - self._t_run
                self.active_secs += secs
                self._t_run = 0.0
            self.rate = 0.0
            self.cur = None
            r0, self._round0 = self._round0, None
            if r0 is not None:                 # 회차 기록(시작·이어하기 한 번) — 화면의 회차 표와 작업 기록에 남는다
                rr = self._run or {}
                self.barren = 0 if rr.get(DELETED, 0) else self.barren + rr.get("done", 0)
                self.rounds.append({"no": run, "at": r0, "end": _wall(), "done": rr.get("done", 0),
                                    "deleted": rr.get(DELETED, 0), "failed": rr.get(FAILED, 0),
                                    "secs": round(secs, 3), "why": hold or state})
                del self.rounds[:-ROUNDS_KEEP]
            cnt = self._counts()
            self._ending += 1                  # (잠금 안에서, 끝 상태와 함께) — 아래의 끝 처리가 다 될 때까지
        try:
            self.save()
            self.log(state, err=err, note=note, hold=hold, round=run, **cnt)
            self.mgr._job_ended(self, state, cnt, err or note, hold)
        finally:
            # 다시 센 값이 기억됐다(또는 세지 못했다) — 이 실행의 표시만 내린다. 멈춤이 보이자마자 이어 하기가 들어와
            # 다음 실행이 이미 시작됐으면 그 실행의 표시는 건드리지 않는다
            with self._lock:
                self._ending -= 1
                if self._tally == run:
                    self._tally = 0

    def _runner(self) -> None:
        fast = self.walk == WALK
        if self.span is None or (fast and self.edge is None):
            self._finish("error", err="지울 범위의 경계가 없습니다 — 다시 준비하세요.")
            return
        try:
            root_fd = os.open(self.root, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        except OSError as e:
            self._finish("error" if not self.done else "paused", err="스캔 경로를 열 수 없습니다: %s" % e, hold="error")
            return
        ths: list = []
        q: queue.Queue = queue.Queue(maxsize=self.workers * 4)
        capped = False
        # 넘긴 자리(mark)와 그 앞의 손대지 못한 줄(redo) — start_run 의 설명 참고. 옛 작업(mark 없음)은 첫 실행만 전부 다룬다
        mark = self.mark if (self.mark is not None or not self._first) else "start"
        past = mark == "start"                 # 지금 자리가 넘긴 자리 뒤인가(뒤면 지우지 못했던 줄도 다시 시도한다)
        at_mark = False                        # 지금 조각이 넘긴 자리가 있는 조각인가
        old: dict = {}                         # 조각 → [(첫 줄, 끝 줄)]
        for rp, rlo, rhi in self.redo:
            old.setdefault(rp, []).append((rlo, rhi))
        rng = None                             # 지금 조각의 손대지 못한 줄 구간
        pseq: dict = {}                        # 조각 → 이번에 읽은 차례
        tail = last = None                     # 묶음에 마지막으로 담은 줄 · 일꾼에게 마지막으로 넘긴 줄: (조각, 줄, past)
        try:
            st = os.fstat(root_fd)
            if not self.root_id or [st.st_dev, st.st_ino] != list(self.root_id):
                self._finish("error" if not self.done else "paused",
                             err="스캔 경로가 준비할 때와 다릅니다(마운트가 바뀜) — 다시 준비하세요", hold="error")
                return
            # 경계의 자리(조각·줄) — 넘긴 조각의 수가 장부와 어긋나도 셀 때 본 자리 뒤는 다루지 않는다
            order = e_idx = e_line = None
            if fast and self.edge != "end":
                order = {e["f"]: x for x, (e, _w, _c) in enumerate(ff._units_for(self.found_dir, self.path, self.pi))}
                e_idx = order.get(self.edge[0])
                if e_idx is None:
                    self._finish("error" if not self.done else "paused",
                                 err="지울 범위의 경계가 목록에 없습니다 — 다시 준비하세요", hold="error")
                    return
                e_line = self.edge[1]
            base = self.mgr._recount(self.found_dir)          # 이 폴더의 누적 결과(화면용) — 관리자 잠금 밖에서 센다
            with self._lock:
                self._base = base
            self._t_run = time.time()
            self._t_rate = (self._t_run, self.done)
            for k in range(self.workers):
                t = threading.Thread(target=self._worker, args=(q, root_fd), name="find-del-%d" % k, daemon=True)
                t.start()
                ths.append(t)
            seen = fed = 0
            batch: list = []
            cur = part = None
            pos = -1                               # 지금 조각이 경계의 조각보다 앞(음수)·같음(0)·뒤(양수)
            for f, i, d, name, size, mtime, uid, typ, code in scope_items(self.found_dir, self.path, self.pi, self.picks,
                                                                          fast=fast):
                if self._stop.is_set() or seen >= self.span:
                    break                          # 셀 때의 경계 밖은 다루지 않는다(확인받은 것보다 많이 지우지 않게)
                if f != part:
                    part = f
                    pseq[f] = len(pseq)
                    if at_mark:
                        past, at_mark = True, False        # 넘긴 자리가 있던 조각을 지났다
                    elif not past and mark is not None and mark[0] == f:
                        at_mark = True
                    rng = old.get(f)
                    self._clock()
                    if order is not None:
                        pos = order.get(f, e_idx + 1) - e_idx
                        if pos > 0:
                            break
                if i is None:                      # 끝난 조각 — 열지 않고 넘겼다
                    seen += code
                    continue
                if pos == 0 and e_line is not None and i > e_line:
                    break
                seen += 1
                if at_mark and i > mark[1]:
                    past, at_mark = True, False
                # 이 줄이 온 곳(zone): 0 = 넘긴 자리 뒤 · n = 전부터 남아 있던 n 번째 구간 · -1 = 그 밖의 손대지 않은 줄.
                # 손대지 못해 다시 적을 때 같은 곳에서 온 줄끼리만 한 구간으로 묶는다(_skipped)
                zone = 0 if past else -1
                if zone and rng and code in RETRY:
                    for zn, (lo, hi) in enumerate(rng):
                        if lo <= i <= hi:
                            zone = zn + 1
                            break
                if typ != "f" or code not in RETRY or (zone < 0 and code != UNTOUCHED):
                    if (seen & 0xFFFF) == 0:
                        self._clock()
                    continue
                per = self.plan.get("per")
                if per and fed >= per:
                    capped = True                  # 회차의 파일 수 상한 — 더 넘기지 않는다(넘긴 묶음은 일꾼이 끝낸다)
                    break
                if f != cur and batch:
                    if not self._put(q, (cur, batch)):
                        batch = []
                        break
                    batch, last = [], tail
                cur = f
                batch.append((i, d, name, size, mtime, uid, code, zone))
                tail = (f, i, past)
                fed += 1
                if len(batch) >= BATCH:
                    if not self._put(q, (cur, batch)):
                        batch = []
                        break
                    batch, last = [], tail
            if batch and not self._stop.is_set() and self._put(q, (cur, batch)):
                last = tail
        except Exception as e:  # noqa: BLE001 — 목록 읽기 오류 등: 여기까지 한 것으로 멈춘다
            with self._lock:
                self.err = self.err or "%s: %s" % (type(e).__name__, e)
            self._halt("paused", "error")
        finally:
            for _ in ths:
                q.put(None)
            for t in ths:
                while True:                        # 일꾼이 받은 묶음을 끝내는 동안에도 시간대·시간 상한을 본다
                    t.join(0.5)
                    if not t.is_alive():
                        break
                    self._clock()
            try:
                os.close(root_fd)
            except OSError:
                pass
        self._settle(last, pseq, old)
        # 끝 상태는 _finish 가 잠금 안에서 정한다 — 여기서 멈춤 여부를 먼저 보면 그 뒤에 들어온 멈춤·그만두기가 사라진다
        self._finish("waiting" if capped else "done", hold="round" if capped else None, natural=True)

    def _settle(self, last, pseq: dict, old: dict) -> None:
        """이번 실행이 어디까지 넘겼고 무엇을 손대지 못했는지 적는다(다음 회차가 다시 시도할 줄을 정한다).
        last: 일꾼에게 마지막으로 넘긴 줄(조각, 줄, 넘긴 자리 뒤였나) · pseq: 조각 → 읽은 차례 · old: 전부터 남아 있던 구간.
        전부터 남아 있던 구간은 이번에 거기까지 넘겼으면 없앤다(다시 넘긴 줄을 또 손대지 못했으면 일꾼이 새로 적어 뒀다)."""
        with self._lock:
            keep: list = []
            q = pseq.get(last[0]) if last is not None else None
            for p, rs in old.items():
                k = pseq.get(p)
                for lo, hi in rs:
                    if q is None or k is None or k > q:
                        keep.append([p, lo, hi])                       # 아직 거기까지 가지 못했다
                    elif k == q and hi > last[1]:
                        keep.append([p, max(lo, last[1] + 1), hi])     # 넘긴 줄 뒤만 남긴다
            keep.extend(self._redo_new)
            self._redo_new = []
            self.redo = keep[:REDO_KEEP]
            if last is not None and last[2]:
                self.mark = [last[0], last[1]]

    def _skipped(self, part: str, items: list, k: int) -> None:
        """넘겨받은 묶음의 k 번째부터는 손대지 못했다(멈춤·오류) — 그 줄 구간을 적어 다음 회차가 다시 다루게 한다.
        구간에는 **이 작업이 이미 시도한 줄이 들면 안 된다**(들면 그 줄을 또 시도하고 또 센다). 묶음의 줄 사이에는 넘기지 않은
        줄이 끼어 있을 수 있어서, 같은 곳에서 온 줄끼리만 묶는다: 넘긴 자리 뒤에서 온 줄들(그 사이의 줄은 넘긴 적이 없다) ·
        전부터 남아 있던 같은 구간에서 온 줄들(그 구간에도 시도한 줄이 없다). 일꾼 여럿이 엇갈려 끝내면 다시 넘긴 묶음이
        두 구간에 걸치고 그 사이에 이미 시도한 줄이 있다. 그 밖의 손대지 않은 줄(-1)은 적지 않는다(언제든 다룬다)."""
        out: list = []
        a = None                                   # [온 곳, 첫 줄, 끝 줄]
        for it in items[k:]:
            if a is not None and it[7] == a[0]:
                a[2] = it[0]
                continue
            if a is not None and a[0] >= 0:
                out.append([part, a[1], a[2]])
            a = [it[7], it[0], it[0]]
        if a is not None and a[0] >= 0:
            out.append([part, a[1], a[2]])
        if out:
            with self._lock:
                self._redo_new.extend(out)

    def _put(self, q, x) -> bool:
        self._clock()                              # 묶음을 넘길 때마다 — 읽는 쪽이 느려 대기열이 차지 않아도 시간대 끝을 놓치지 않는다
        while not self._stop.is_set():
            try:
                q.put(x, timeout=0.25)
                return True
            except queue.Full:
                self._clock()
                continue
        return False

    def _pace_wait(self, k: int, n: int) -> float:
        """속도 상한(plan.rate) — 묶음의 k 번째 줄을 다루기 전에 기다릴 시간(초). 일꾼들이 한 줄로 차례를 잡는다.
        초당 수가 적으면 하나씩, 많으면 FLUSH 개씩 잡는다(잠금을 줄마다 잡지 않게)."""
        rate = self.plan.get("rate")
        if not rate:
            return 0.0
        step = 1 if rate < 2 * FLUSH else FLUSH
        if k % step:
            return 0.0
        with self._pace_lock:
            now = time.monotonic()
            at = max(self._pace_at, now)
            self._pace_at = at + min(step, n - k) / float(rate)
        return at - now

    def _worker(self, q, root_fd: int) -> None:
        w = _Walker(root_fd, self.root)
        try:
            while True:
                x = q.get()
                if x is None:
                    break
                if self._stop.is_set():
                    self._skipped(x[0], x[1], 0)   # 멈춤 — 받아 둔 묶음은 버린다(손대지 못한 줄로 적어 두고 이어 할 때 처리)
                    continue
                try:
                    self._batch(w, x[0], x[1])
                except Exception as e:  # noqa: BLE001 — 결과를 남기지 못함(목록 폴더 가득 등): 더 지우지 않는다
                    with self._lock:
                        self.err = self.err or "결과를 남기지 못해 멈췄습니다: %s: %s" % (type(e).__name__, e)
                    self._halt("paused", "error")
        finally:
            w.close()

    def _batch(self, w: _Walker, part: str, items: list) -> None:
        """묶음 하나(같은 조각의 이어진 줄들)를 지운다. 줄마다: '처리 중' 기록 → 다시 확인하고 지움 → 끝 결과 기록.
        '처리 중'을 남기지 못하면 그 줄을 지우지 않는다(예외로 멈춘다). FLUSH 줄마다 수를 모으고 멈춤 요청을 듣는다.
        예외로 끝나도 그때까지 처리한 줄의 수는 빠뜨리지 않는다(finally)."""
        acc = {"n": 0, "freed": 0, "pend": 0, "err": None, "dir": None, "prev": {FAILED: 0, PENDING: 0},
               "c": {c: 0 for c in CODES}}
        path = status_path(self.found_dir, part)
        nxt = 0                                   # 여기부터는 아직 시도하지 않았다(끝날 때 남은 줄을 적는다)
        fd = None
        try:
            new = not os.path.exists(path)
            fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
            if new:
                _fsync_dir(self.found_dir)                # 새 결과 파일의 이름이 디스크에 남게
            mark = bytes((PENDING,))
            for k, (line, d, name, size, mtime, uid, prev, _zone) in enumerate(items):
                if k and k % FLUSH == 0:
                    self._absorb(acc)
                    if self._stop.is_set():
                        break                           # 남은 줄은 손대지 않은 채로(0) 남아 이어 할 때 다룬다
                wait = self._pace_wait(k, len(items))
                if wait > 0:
                    if wait >= 1.0 and acc["n"]:
                        self._absorb(acc)               # 오래 기다릴 때는 한 것부터 보인다
                    if self._stop.wait(wait):
                        break                           # 기다리는 사이 멈춤 — 남은 줄은 손대지 않는다
                os.pwrite(fd, mark, line)               # 지우기 전에 남긴다 — 실패하면 예외로 멈추고 지우지 않는다
                try:
                    dfd, code, emsg = w.enter(d)
                    if dfd is not None:
                        code, emsg = remove_one(dfd, name, size, mtime, uid)
                except (ValueError, TypeError, UnicodeError) as e:
                    code, emsg = UNSAFE, "목록 줄이 올바르지 않음: %s" % type(e).__name__
                acc["n"] += 1
                nxt = k + 1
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
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
            self._skipped(part, items, nxt)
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
                    if r["done"] + self.barren >= BREAK_AFTER and r[DELETED] == 0:
                        trip = ("%s %d개를 하나도 지우지 못해 멈췄습니다(이미 없음 %d · 달라짐 %d · 지우지 못함 %d · 경로 바뀜 %d) — "
                                "마운트와 권한을 확인하세요. 그래도 계속하려면 ‘이어서 지우기’를 누르세요."
                                % ("지난 회차부터 잇달아" if self.barren else "처음", r["done"] + self.barren,
                                   r[GONE], r[CHANGED], r[FAILED], r[UNSAFE]))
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
            self._halt("paused", "trip")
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


def load_job(found_dir: str, raw: bool = False):
    """목록 폴더에 남은 마지막 작업 상태. 서버가 도는 중에 멈췄으면(파일에 '지우는 중'으로 남음) interrupted 로 읽는다 —
    스스로 이어 하지 않고, 수는 마지막으로 남긴 시점의 값이다(정확한 결과는 줄별 결과에 있다).
    기다리던 작업(waiting)은 관리자가 다시 올리지 않았으면(Manager.adopt) 멈춤으로 읽는다 — 사람이 이어 한다.
    raw: 파일에 적힌 상태 그대로(다시 올릴지 볼 때)."""
    d = ff._read_json(os.path.join(found_dir, ff.DEL_JOB))
    if not isinstance(d, dict) or not isinstance(d.get("id"), str) or not isinstance(d.get("state"), str):
        return None
    if raw:
        return d
    d["held_at"] = _ts(d.get("held_at"))
    if d["state"] == "waiting":
        d["state"], d["hold"] = "paused", "restart"
        d["note"] = "서버가 다시 시작돼 기다리던 작업이 멈췄습니다 — ‘이어서 지우기’를 누르면 계속합니다."
    elif d["state"] in ("running", "pausing"):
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
    if d.get("walk") == WALK and _edge_of(d.get("edge")) is None:
        return "경계의 자리"
    if d.get("plan") is not None and not (isinstance(d["plan"], dict) and normalize_plan(d["plan"])[0] is not None):
        return "계획"
    return None


def adoptable(found_dir: str, scan_id=None):
    """서버를 다시 켠 뒤 스스로 이어 할 작업이 이 목록 폴더에 남아 있는가 → 그 작업이 선 시각(없으면 0.0) / 아니면 None.
    승인할 때 ‘다시 시작해도 이어 하기’(plan.auto)를 켰고 깨끗이 선 작업만: 기다리던 것 · 서버를 내릴 때 멈춘 것."""
    d = load_job(found_dir, raw=True)
    if d is None or (scan_id is not None and d.get("scan_id") != scan_id):
        return None
    pl = normalize_plan(d.get("plan"))[0] if isinstance(d.get("plan"), dict) else None
    st = d.get("state")
    if not (pl and pl["auto"] and (st == "waiting" or (st == "paused" and d.get("hold") == "shutdown"))):
        return None
    return _ts(d.get("held_at")) or 0.0


CLOSED_WHY = {"ok": False, "reason": "서버를 내리는 중입니다 — 다시 켜진 뒤에 하세요."}


class Manager:
    """엣지 하나의 지우기 작업 — 한 번에 하나만. audit(action, ok, detail, ip) 로 감사 로그를 남긴다.
    ended(작업의 public(), 상태, 서 있는 까닭) — 회차가 끝날 때마다 부른다(끝·오류·스스로 멈춤을 알리는 데 쓴다)."""

    def __init__(self, audit=None, ended=None) -> None:
        self._lock = threading.RLock()
        self._job = None
        self._audit = audit or (lambda *a, **k: None)
        self._ended = ended
        self._totals = OrderedDict()               # 목록 폴더 → 누적 결과(줄별 결과를 센 값) — 오래 안 쓴 것부터 뺀다
        self._gen: dict = {}                       # 목록 폴더 → 결과가 바뀐 횟수(세는 사이에 바뀌면 옛 값을 남기지 않게)
        self._counting: dict = {}                  # 목록 폴더 → 세는 중 잠금(같은 폴더를 여럿이 동시에 세지 않게)
        self._seq = 0
        self._closed = False                       # 서버를 내리는 중 — 새로 시작·이어 하기를 받지 않는다(shutdown)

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
        """다른 작업을 막는 작업(세는 중·확인 대기·지우는 중·멈춤·기다림)이 있으면 그 작업."""
        j = self.current()
        return j if (j is not None and (j.state in ACTIVE or j.state in HELD)) else None

    def working(self):
        """지금 손이 가 있는 작업(세는 중·확인 대기·지우는 중)이 있으면 그 작업 — 자동 업그레이드가 이 동안은 미룬다.
        멈춤·기다림은 미루지 않는다(다시 시작해도 줄별 결과와 작업 파일이 그대로 남는다).
        끝 처리 중인 것도 넣는다(2.16.1) — 상태가 끝·멈춤으로 바뀐 직후, 마지막 기록을 쓰고 다시 세는 동안이다. 그 사이에
        다시 시작하면 디스크의 기록이 ‘지우는 중’에 멈춰 다시 켠 뒤 ‘중단’으로 읽히고, 끝남 알림도 가지 않았다."""
        j = self.current()
        return j if (j is not None and (j.state in ACTIVE or j._ending > 0)) else None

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
            if j is not None and not mine and (j.state in ACTIVE or j.state in HELD):
                other = {"scan_id": j.scan_id, "state": j.state}
        jd = j.public() if mine else load_job(found_dir)
        if jd is not None and not mine:
            for k in ("picks", "root_id", "edge", "walk", "mark", "redo"):
                jd.pop(k, None)
            jd["root"] = ff.safe_text(str(jd.get("root") or ""))
            jd["path"] = ff.safe_text(str(jd.get("path") or ""))
            pl = normalize_plan(jd.get("plan"))[0] if isinstance(jd.get("plan"), dict) else None
            jd["plan"] = pl or dict(NO_PLAN)
            rs = jd.get("rounds")
            jd["rounds"] = [r for r in rs if isinstance(r, dict)][-12:] if isinstance(rs, list) else []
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
            if self._closed:
                return dict(CLOSED_WHY)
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
                    root_id=[st.st_dev, st.st_ino], ip=ip, walk=(0 if picks else WALK), mark="start")
            self._job = j
        j.save()
        j.log("prepare", scope=j._scope_text(), workers=j.workers, ip=ip)
        self._audit("find_delete_prepare", True, "scan=%s %s" % (scan_id, j._scope_text()), ip)
        j.start_count()
        return {"ok": True, "job": j.public()}

    def _get(self, job_id: str):
        j = self._job
        return j if (j is not None and j.id == job_id) else None

    def start(self, job_id: str, typed, ip: str = "", scan_id=None, found_dir=None, plan=None) -> dict:
        """확인받은 수가 맞으면 시작한다. plan(normalize_plan 을 거친 것): 회차 계획 — 지금이 허용 시간대 밖이면
        지우지 않고 '기다림'으로 선다(승인은 됐다 — 시간대가 되면 스스로 시작한다)."""
        with self._lock:
            if self._closed:
                return dict(CLOSED_WHY)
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
            now = _wall()
            with j._lock:
                j.plan = dict(plan) if plan else dict(NO_PLAN)
                j.barren = j.idle = 0
                wait = not in_window(j.plan["win"], now)
                j.state, j.started_at = ("waiting" if wait else "running"), _now()
                if wait:
                    j.hold, j.held_at = "window", now
            j.save()
            j.log("start", count=j.count, bytes=j.bytes, scope=j._scope_text(), workers=j.workers, ip=ip,
                  plan=plan_text(j.plan), wait=wait)
            self._audit("find_delete_start", True, "scan=%s %s · %d개 · %s%s"
                        % (j.scan_id, j._scope_text(), j.count, plan_text(j.plan),
                           " · 허용 시간대를 기다림" if wait else ""), ip)
            if not wait:
                j.start_run()
            return {"ok": True, "job": j.public()}

    def pause(self, job_id: str, ip: str = "", hold: str = "user") -> dict:
        """지우는 중이면 멈추고, 기다리는 중이면 기다림을 푼다(둘 다 '멈춤' — 사람이 이어 해야 한다).
        hold: 까닭 — user(사람이 누름) · off(설정에서 지우기를 끔). 이미 서는 중이어도 받는다 — 시간대 끝·서버 내림으로
        서는 중이던 것이 '기다림'이 되어 스스로 이어 하지 않게 '멈춤'으로 바꾼다(그만두는 중·스스로 멈추는 중은 그대로)."""
        with self._lock:
            j = self._get(job_id)
            parked = ok = False
            if j is not None:
                with j._lock:                   # 상태 확인과 신호를 한 번에(회차가 막 끝나는 순간과 엇갈리지 않게)
                    if j.state == "waiting":
                        j.state, j.hold, j.held_at, j.wait_why = "paused", hold, _wall(), None
                        parked = ok = True
                    elif j.state in ("running", "pausing"):
                        if not (j._want == "cancelled" or (j._want == "paused" and j._hold in ("trip", "error"))):
                            j._want, j._hold = "paused", hold
                        j.state = "pausing"
                        j._stop.set()
                        ok = True
            if not ok:
                return {"ok": False, "reason": "지우는 중이거나 기다리는 작업이 아닙니다.", "job": j.public() if j else None}
            j.ip = ip or j.ip
            if parked:
                j.save()
                j.log("paused", hold=hold, ip=ip, **j._counts())
        self._audit("find_delete_pause", True, "scan=%s%s" % (j.scan_id, " (설정을 끔)" if hold == "off" else ""), ip)
        return {"ok": True, "job": j.public()}

    def _from_disk(self, job_id: str, found_dir, scan_id, root):
        """(관리자 잠금 안) 서버가 다시 시작된 뒤 목록 폴더에 남은 멈춘 작업을 다시 올린다 → (작업 또는 None, 오류 응답 또는 None).
        깨끗이 선 작업만(멈춤 · 기다리다 풀린 것) — 지우는 중에 죽은 작업(interrupted)은 다시 준비해야 한다."""
        if not (found_dir and root) or self.busy() is not None:
            return None, None
        d = load_job(found_dir)
        if d is None or d.get("id") != job_id or d.get("state") != "paused":
            return None, None
        bad = _disk_job_problem(d)
        if bad:
            return None, {"ok": False, "reason": "남아 있던 작업 기록이 올바르지 않습니다(%s) — 그만두고 다시 준비하세요." % bad}
        # 스캔 경로는 파일에 적힌 값이 아니라 스캔 기록의 값을 쓴다(파일이 바뀌어도 다른 곳을 지우지 않게)
        sub = d.get("path") if isinstance(d.get("path"), str) else root
        if ".." in sub.split("/") or not ff.inside(sub, root):
            return None, {"ok": False, "reason": "남아 있던 작업의 범위가 스캔 경로 밖입니다 — 다시 준비하세요."}
        d.update(scan_id=scan_id, root=root, path=sub)
        j = self._job_from(found_dir, job_id, d)
        if j is None:
            return None, {"ok": False, "reason": "남아 있던 작업 기록이 올바르지 않습니다 — 그만두고 다시 준비하세요."}
        self._job = j
        return j, None

    def _job_from(self, found_dir: str, job_id: str, d: dict):
        """작업 파일의 내용으로 작업을 만든다 — 아는 값만 쓴다(파일에 다른 이름이 끼어 있어도 무시). 값이 깨져 있으면 None."""
        try:
            return Job(self, found_dir, id=job_id, **{k: v for k, v in d.items() if k in Job.KEEP and k != "id"})
        except (TypeError, ValueError, OverflowError):
            return None

    def resume(self, job_id: str, found_dir=None, ip: str = "", scan_id=None, root=None, plan=None) -> dict:
        """멈춘 작업을 이어 한다(새 회차). 기다리는 작업도 사람이 지금 이어 하게 할 수 있다 — 허용 시간대 안일 때만.
        plan 을 주면 계획을 그것으로 바꾸고 이어 한다. 지금이 허용 시간대 밖이면 지우지 않고 '기다림'으로 선다."""
        with self._lock:
            if self._closed:
                return dict(CLOSED_WHY)
            j = self._get(job_id)
            if j is not None and ((scan_id is not None and j.scan_id != scan_id)
                                  or (found_dir is not None and j.found_dir != found_dir)):
                return {"ok": False, "reason": "그 작업은 이 스캔의 것이 아닙니다."}
            if j is None:
                j, bad = self._from_disk(job_id, found_dir, scan_id, root)
                if bad:
                    return bad
            if j is None or j.state not in HELD:
                return {"ok": False, "reason": "이어 할 수 있는 작업이 아닙니다.", "job": j.public() if j else None}
            if j.done >= j.count:
                return {"ok": False, "reason": "남은 파일이 없습니다.", "job": j.public()}
            j._base = None
            j.ip = ip or j.ip
            now = _wall()
            with j._lock:
                if plan:
                    j.plan = dict(plan)
                wait = not in_window(j.plan["win"], now)
                j.note = j.err = j.wait_why = None
                j.barren = j.idle = 0           # 사람이 보고 이어 했다 — 못 지운 줄·헛돈 회차는 0 부터 다시 센다
                if wait:
                    j.state, j.hold, j.held_at = "waiting", "window", now
                else:
                    j.state = "running"
            j.save()
            j.log("resume", ip=ip, plan=plan_text(j.plan), wait=wait, **j._counts())
            self._audit("find_delete_resume", True, "scan=%s 남은 %d개 · %s%s"
                        % (j.scan_id, j.count - j.done, plan_text(j.plan), " · 허용 시간대를 기다림" if wait else ""), ip)
            if not wait:
                j.start_run()
            return {"ok": True, "job": j.public()}

    def set_plan(self, job_id: str, plan: dict, ip: str = "", scan_id=None, found_dir=None) -> dict:
        """돌거나 서 있는 작업의 계획을 바꾼다(normalize_plan 을 거친 것). 지우는 중이면 곧바로 따른다 —
        허용 시간대 밖이 되면 0.5초쯤 안에 서고, 속도 상한은 다음 묶음부터, 회차의 파일 수는 더 넘기지 않는 것으로."""
        with self._lock:
            j = self._get(job_id)
            if j is None:
                return {"ok": False, "reason": "그 작업이 없습니다 — 서버가 다시 시작됐으면 ‘이어서 지우기’에서 계획을 정하세요."}
            if (scan_id is not None and j.scan_id != scan_id) or (found_dir is not None and j.found_dir != found_dir):
                return {"ok": False, "reason": "그 작업은 이 스캔의 것이 아닙니다."}
            if j.state not in ("running", "paused", "waiting"):
                return {"ok": False, "reason": "계획을 바꿀 수 있는 작업이 아닙니다(상태: %s)." % j.state, "job": j.public()}
            with j._lock:
                j.plan = dict(plan)
                j.wait_why = None
                if j.state == "waiting" and j.hold == "round" and not j.plan["win"]:
                    j.state = "paused"          # 기다릴 시간대가 없어졌다 — 다음 회차는 사람이 시작한다
            j.ip = ip or j.ip
            j.save()
            j.log("plan", plan=plan_text(j.plan), ip=ip)
        self._audit("find_delete_plan", True, "scan=%s %s" % (j.scan_id, plan_text(j.plan)), ip)
        return {"ok": True, "job": j.public()}

    # -- 스스로 이어 하기(기다림 → 지우는 중). 사람이 누르는 것이 아니라 서버가 주기적으로 본다
    def due(self):
        """기다리는 작업이 지금 이어 할 때가 됐으면 그 작업(아니면 None)."""
        with self._lock:
            j = self._job
            if self._closed or j is None or j.state != "waiting":
                return None
            now = _wall()
            return j if j.due_at(now) <= now else None

    def blocked(self, job_id: str, why) -> None:
        """때는 됐지만 서버 쪽 조건 때문에 이어 하지 못했다 — 사유를 화면에 보인다(작업은 그대로 기다린다)."""
        with self._lock:
            j = self._get(job_id)
            if j is not None and j.state == "waiting":
                j.wait_why = str(why)[:300] if why else None

    def wake(self, job_id: str) -> dict:
        """기다리던 작업의 다음 회차를 시작한다(때가 됐을 때만). 사람이 ‘그래도 계속’을 고른 것은 그 회차까지다 —
        새 회차는 처음부터 하나도 못 지우면 다시 스스로 멈춘다."""
        with self._lock:
            if self._closed:                    # 내리는 중에 회차를 시작하면 묶음 중간에 죽어 '중단'으로 남는다
                return dict(CLOSED_WHY)
            j = self._get(job_id)
            if j is None or j.state != "waiting":
                return {"ok": False, "reason": "기다리는 작업이 아닙니다."}
            now = _wall()
            if j.due_at(now) > now:
                return {"ok": False, "reason": "아직 이어 할 때가 아닙니다."}
            if j.done >= j.count:
                with j._lock:
                    j.state, j.hold, j.held_at, j.finished_at = "done", None, None, _now()
                j.save()
                j.log("done", **j._counts())
                return {"ok": True, "job": j.public()}
            j._base = None
            with j._lock:
                j.state, j.note, j.err, j.wait_why = "running", None, None, None
                j.tripped = False
            j.save()
            j.log("resume", auto=True, round=j.runs + 1, **j._counts())
            self._audit("find_delete_resume", True, "scan=%s 회차 %d 스스로 시작 · 남은 %d개 · %s"
                        % (j.scan_id, j.runs + 1, j.count - j.done, plan_text(j.plan)), "")
            j.start_run()
            return {"ok": True, "job": j.public()}

    def adopt(self, *, scan_id, root: str, found_dir: str) -> dict:
        """서버를 다시 켠 뒤 — 승인할 때 ‘다시 시작해도 이어 하기’(plan.auto)를 켠 작업을 '기다림'으로 다시 올린다.
        여기서 지우기를 시작하지는 않는다(때와 조건은 due/wake 와 서버가 본다). 깨끗이 선 작업만 올린다:
        기다리던 것(waiting) · 서버를 내릴 때 멈춘 것(paused·shutdown). 지우는 중에 죽은 작업은 올리지 않는다."""
        if self._closed:
            return dict(CLOSED_WHY)
        if adoptable(found_dir, scan_id) is None:
            return {"ok": False, "reason": "스스로 이어 할 작업이 아닙니다."}
        d = load_job(found_dir, raw=True)
        if d is None:
            return {"ok": False, "reason": "남은 작업이 없습니다."}
        st = d.get("state")
        bad = _disk_job_problem(d)
        if bad:
            return {"ok": False, "reason": "남아 있던 작업 기록이 올바르지 않습니다(%s)." % bad}
        if d["done"] >= d["count"]:
            return {"ok": False, "reason": "남은 파일이 없습니다."}
        sub = d.get("path") if isinstance(d.get("path"), str) else root
        if ".." in sub.split("/") or not ff.inside(sub, root):
            return {"ok": False, "reason": "남아 있던 작업의 범위가 스캔 경로 밖입니다."}
        with self._lock:
            if self._closed:
                return dict(CLOSED_WHY)
            if self.busy() is not None:
                return {"ok": False, "reason": "다른 지우기 작업이 있습니다."}
            if st == "paused":
                d["hold"] = "window"           # 내릴 때 멈춘 것 — 허용 시간대 안이면 곧 이어 한다
            d.update(scan_id=scan_id, root=root, path=sub, state="waiting", note=None, err=None)
            j = self._job_from(found_dir, d["id"], d)
            if j is None:
                return {"ok": False, "reason": "남아 있던 작업 기록이 올바르지 않습니다."}
            self._job = j
        j.save()
        j.log("adopt", plan=plan_text(j.plan), **j._counts())
        self._audit("find_delete_adopt", True, "scan=%s 다시 시작 뒤 이어 하기를 기다림 · 남은 %d개 · %s"
                    % (scan_id, j.count - j.done, plan_text(j.plan)), "")
        return {"ok": True, "job": j.public()}

    def cancel(self, job_id: str, found_dir=None, ip: str = "") -> dict:
        with self._lock:
            j = self._get(job_id)
            if j is None:
                d = load_job(found_dir) if found_dir else None
                if d is not None and d.get("id") == job_id and d.get("state") == "paused":
                    d["state"], d["finished_at"] = "cancelled", _now()     # 다시 시작된 뒤 남아 있던 멈춘 작업
                    d["hold"] = d["held_at"] = None
                    j = self._job_from(found_dir, job_id, d)
                    if j is None:               # 값이 깨진 작업 파일 — 그만둔 것으로만 남긴다(안 그러면 다시 준비할 수 없다)
                        sid = d.get("scan_id")
                        j = Job(self, found_dir, id=job_id, scan_id=sid if type(sid) is int else None,
                                state="cancelled", finished_at=_now(), note="작업 기록이 올바르지 않아 수를 읽지 못했습니다.")
                    j.save()
                    j.log("cancelled", ip=ip, **j._counts())
                    self._audit("find_delete_cancel", True, "scan=%s" % j.scan_id, ip)
                    return {"ok": True, "job": j.public()}
                return {"ok": False, "reason": "그 작업이 없습니다."}
            final = False
            with j._lock:                       # 상태 확인과 멈춤 신호를 한 번에(세기가 막 끝나는 순간과 엇갈리지 않게)
                st = j.state
                if st in ("ready", "paused", "waiting"):
                    j.state, j.finished_at = "cancelled", _now()
                    j.hold = j.held_at = j.wait_why = None
                    final = True
                elif st in ("counting", "running", "pausing"):
                    if st == "running":
                        j.state = "pausing"
                    j._want = "cancelled"
                    j._stop.set()
            if st not in ("ready", "paused", "waiting", "counting", "running", "pausing"):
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

    def _job_ended(self, j: Job, state: str, cnt: dict, why, hold=None) -> None:
        self._recount(j.found_dir)
        self._audit("find_delete_" + state, state not in ("error",),
                    "scan=%s 지움 %d/%d · 없음 %d · 달라짐 %d · 못 지움 %d · 경로 바뀜 %d%s%s%s"
                    % (j.scan_id, cnt["deleted"], cnt["count"], cnt["gone"], cnt["changed"], cnt["failed"],
                       cnt["unsafe"], (" · 확인 못 함 %d" % cnt["pending"]) if cnt.get("pending") else "",
                       (" · 회차 %d(%s)" % (j.runs, hold)) if hold else "",
                       (" · " + str(why)[:200]) if why else ""), j.ip or "")
        if self._ended is not None:
            try:
                self._ended(j.public(), state, hold)
            except Exception:  # noqa: BLE001 — 알림이 안 가도 작업의 끝은 그대로다
                pass

    def shutdown(self, timeout: float = 20.0) -> None:
        """서버를 내릴 때 — 지우는 중이면 묶음을 끝내고 멈춘다(멈춘 작업은 다시 켠 뒤 사람이 이어 한다).
        이 뒤로는 새로 시작·이어 하기를 받지 않는다 — 내리는 사이에 주기 확인이 기다리던 작업의 회차를 시작하면
        묶음 중간에 프로세스가 끝나 '중단'으로 남는다(다시 켜도 스스로 이어 하지 못한다)."""
        end = time.time() + max(0.0, timeout)
        t = None
        with self._lock:
            self._closed = True
            j = self._job
            if j is None:
                return
            if j.state in ("counting", "running", "pausing"):
                with j._lock:
                    if j.state == "running":
                        j.state = "pausing"
                    if j._want is None:
                        j._want, j._hold = ("paused" if j.state != "counting" else "cancelled"), "shutdown"
                    j._stop.set()
                t = j._thread
        if t is not None:
            t.join(timeout)
        # 상태는 이미 끝·멈춤인데 끝 처리(마지막 기록)가 남아 있으면 그것까지 기다린다(2.16.1)
        while j._ending > 0 and time.time() < end:
            time.sleep(0.02)


    def reopen(self) -> None:
        """내리려다 내리지 못했다(다시 시작이 실패해 서버가 그대로 돈다) — 다시 받는다."""
        with self._lock:
            self._closed = False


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
        except ff.READ_ERRORS:              # 없음·끊김·잘림·압축이 깨짐 — 그 조각은 건너뛴다
            continue
