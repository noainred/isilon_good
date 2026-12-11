"""찾은 목록을 이 서버의 디스크에 저장한다(2.9.0) — 사용자 요청 "서버 로컬에 export 하는 기능 추가".

내려받기(findexport)와 **같은 내용**을 브라우저로 보내지 않고 서버의 폴더에 파일로 쓴다. 목록이 아주 크거나 회선이 느릴 때,
지우기 스크립트를 그 서버에서 바로 돌릴 때, 다른 도구가 서버에서 목록을 읽을 때 쓴다. 내용·형식·압축·거절 사유는 내려받기와
한 곳(findexport.plan)에서 정하고 포장도 한 함수(findexport.pack_plan)가 한다 — 두 길의 결과가 어긋나지 않는다.
줄 수로 나눠 담기(2.10.0, lines=N)도 그대로 된다: 항목 N개마다 나눈 파일 전부가 ZIP 하나로 저장된다.

어디에: 설정의 내보내기 폴더(find_export_dir, 비우면 <데이터 폴더>/export) 아래 **스캔마다의 하위 폴더**(목록 폴더와 같은
이름). 고른 폴더 바로 아래에 두지 않는 까닭 — 그 폴더의 ``*.sh`` 를 저절로 읽어 들이는 곳(로그인 때 읽는 폴더 등)을 실수로
골라도 지우기 스크립트가 실행되지 않게 한 겹 안에 둔다. 스크립트에 실행 권한도 주지 않는다(``sh 파일`` 로 직접 돌린다).

어떻게:
  · 임시 이름(``.part``)으로 쓰고, 끝까지 쓴 뒤 디스크에 내리고(fsync) 제 이름으로 바꾼다 — **제 이름의 파일은 늘 끝까지 쓴
    파일이다.** 그만두거나 실패하면(디스크가 참 · 목록을 읽다 오류) 임시 파일을 지운다
  · 이미 있는 파일은 덮어쓰지 않는다 — 이름에 만든 때를 넣고(``found_scan12_20261211-101500.csv``), 그래도 겹치면 번호를 붙인다
  · 서버가 쓰는 도중 꺼지면 ``.part`` 파일이 남는다(끝까지 쓰지 못한 파일 — 지워도 된다)
  · 한 번에 하나만(엣지 하나에). 마지막 결과는 목록 폴더마다 메모리에 둔다(서버를 다시 켜면 화면의 결과 표시는 사라지고
    파일은 남는다)
  · 디스크를 끝까지 채우지 않는다 — 내보내기 폴더의 빈 곳이 하한(찾은 목록 저장과 같은 값) 아래면 시작하지 않고, 쓰는 동안
    그 아래로 내려가면 멈추고 쓰던 파일을 지운다(기본 폴더가 데이터 폴더 아래라, 차면 스캔 기록도 못 쓴다)
  · 알려진 한계: 하드 링크를 못 쓰는 저장소에서는 '없으면 이름 바꾸기'로 내놓는다 — 없는지 본 뒤 바꾸기까지의 아주 짧은
    틈에 다른 프로그램이 똑같은 이름(만든 때가 초까지 든 이름)을 만들면 그 파일을 덮는다. 표준 라이브러리로는 그 틈을 없앨 수 없다
"""

import errno
import os
import re
import threading
import time
from collections import OrderedDict

from . import findexport as fx
from . import findfiles as ff

PART_EXT = ".part"              # 쓰는 중인 파일의 이름 끝 — 끝까지 쓰면 떼어 낸다
ACTIVE = ("running",)
KEEP_LAST = 64                  # 마지막 결과를 기억하는 목록 폴더 수
CHECK_FREE_EVERY = 8 * 1024 * 1024   # 이만큼 쓸 때마다 폴더의 빈 곳을 다시 본다
WHATS = ("list", "deleted")     # 무엇을: 찾은 목록 · 지운 기록
_SUB_OK = re.compile(r"^[0-9A-Za-z][0-9A-Za-z_.-]{0,80}$")


class _Stopped(Exception):
    """그만두기."""


class _LowSpace(Exception):
    """내보내기 폴더의 빈 곳이 하한 아래."""


def free_bytes(path: str):
    """그 폴더가 있는 디스크의 빈 곳(바이트) — 아직 없는 폴더면 있는 윗폴더를 본다. 알 수 없으면 None."""
    d = path
    for _ in range(64):
        try:
            st = os.statvfs(d)
            return st.f_bavail * st.f_frsize
        except OSError:
            up = os.path.dirname(d)
            if not up or up == d:
                return None
            d = up
    return None


def low_space_why(free, min_free):
    """빈 곳이 하한 아래면 그 사유(글), 아니면 None. 빈 곳을 알 수 없으면(None) 막지 않는다."""
    if free is None or min_free <= 0 or free >= min_free:
        return None
    return "내보내기 폴더가 있는 디스크의 빈 곳이 %d MB 아래입니다(지금 %d MB) — 저장하지 않습니다." % (
        min_free // (1024 * 1024), free // (1024 * 1024))


def sub_dir(base: str, found_dir: str, scan_id) -> str:
    """내보내기 폴더(base) 아래 이 스캔의 하위 폴더 — 목록 폴더와 같은 이름(예: 0012_2026-12-11). 이름이 이상하면 scan12."""
    name = os.path.basename((found_dir or "").rstrip("/"))
    if not _SUB_OK.match(name) or name in (".", ".."):
        name = "scan%d" % int(scan_id)
    return os.path.join(base, name)


def disk_name(name: str, pack, stamp: str, k: int = 1) -> str:
    """디스크에 쓸 이름: found_scan12_rm.sh → found_scan12_rm_20261211-101500.sh(.gz) — k>1 이면 -k 를 붙인다(겹칠 때)."""
    stem, dot, ext = name.rpartition(".")
    if not dot:
        stem, ext = name, ""
    out = "%s_%s%s" % (stem, stamp, ("-%d" % k) if k > 1 else "")
    if ext:
        out += "." + ext
    return out + (fx.PACK_SUFFIX.get(pack, "") if pack else "")


def _create(out_dir: str, name: str, pack, stamp: str):
    """겹치지 않는 이름을 골라 임시 파일을 새로 만든다 → (제 이름 경로, 임시 경로, fd). 있는 파일은 건드리지 않는다."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    for k in range(1, 1000):
        final = os.path.join(out_dir, disk_name(name, pack, stamp, k))
        tmp = final + PART_EXT
        if os.path.lexists(final) or os.path.lexists(tmp):
            continue
        try:
            return final, tmp, os.open(tmp, flags, 0o666)       # 권한은 서버의 umask 를 따른다(실행 권한은 주지 않는다)
        except FileExistsError:
            continue
    raise OSError(errno.EEXIST, "같은 이름의 파일이 너무 많습니다", out_dir)


def _publish(tmp: str, final: str) -> None:
    """임시 파일을 제 이름으로. 그 사이 같은 이름이 생겼으면 덮어쓰지 않고 실패한다(FileExistsError)."""
    try:
        os.link(tmp, final)                 # 있는 이름이면 실패한다(덮어쓰지 않는다)
    except FileExistsError:
        raise
    except OSError:                         # 하드 링크를 못 쓰는 저장소 — 없을 때만 이름을 바꾼다
        if os.path.lexists(final):
            raise FileExistsError(errno.EEXIST, "같은 이름의 파일이 그 사이 생겼습니다", final)
        os.rename(tmp, final)
        return
    os.unlink(tmp)


def _write_all(fd: int, b: bytes) -> None:
    mv = memoryview(b)
    while mv:
        n = os.write(fd, mv)
        mv = mv[n:]


def _fsync_dir(d: str) -> None:
    try:
        fd = os.open(d, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _why(e) -> str:
    if isinstance(e, _LowSpace):
        return "%s 쓰던 파일은 지웠습니다." % (e.args[0] if e.args else "디스크의 빈 곳이 모자랍니다.")
    if isinstance(e, OSError):
        if e.errno == errno.ENOSPC:
            return "디스크에 빈 곳이 없습니다 — 쓰던 파일은 지웠습니다."
        if e.errno == getattr(errno, "EDQUOT", None):
            return "디스크 할당량을 넘었습니다 — 쓰던 파일은 지웠습니다."
        return "파일을 쓰지 못했습니다: %s" % (e.strerror or e)
    if isinstance(e, fx.TooManyParts):      # 줄 수로 나눠 담기(2.10.0) — 준비 단계의 검사를 지나친 드문 경우
        return "%s 쓰던 파일은 지웠습니다." % e
    return "목록을 읽다 실패했습니다: %s: %s" % (type(e).__name__, e)


class SaveRun:
    """서버에 저장 하나: 쓰는 중(running) → 끝(done). 끝 상태: done · cancelled · error."""

    KEEP = ("id", "scan_id", "what", "fmt", "pack", "lines", "by_parts", "parts", "scope", "dir", "file", "state", "bytes",
            "err", "created_at", "finished_at", "secs")

    def __init__(self, owner, found_dir: str, *, id: str, scan_id, what: str, plan: dict, out_dir: str,  # noqa: A002
                 scope: str = "", ip: str = "", min_free: int = 0) -> None:
        self.owner = owner
        self.found_dir = found_dir
        self.id = id
        self.scan_id = scan_id
        self.what = what
        self.fmt = plan["fmt"]
        self.pack = plan["pack"]
        self.lines = int(plan.get("lines") or 0)    # 줄 수로 나눠 담기(2.10.0): 한 파일의 항목 수(0 = 나누지 않음)
        self.by_parts = int(plan.get("by_parts") or 0)   # 개수로 나눠 담기(2.17.0): 요청한 조각 수(0 = 아니다)
        self.parts = None                   # ZIP 안에 담은 파일 수(끝까지 쓴 뒤에만 안다)
        self.scope = scope
        self.dir = out_dir
        self.file = None                    # 끝까지 쓴 파일의 경로(끝난 뒤에만)
        self.state = "running"
        self.bytes = 0                      # 지금까지 디스크에 쓴 크기
        self.err = None
        self.created_at = time.time()
        self.finished_at = None
        self.secs = 0.0
        self.ip = ip
        self.min_free = int(min_free or 0)  # 빈 곳이 이 아래로 내려가면 멈춘다(0 = 보지 않음)
        self._plan = plan
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None

    def public(self) -> dict:
        with self._lock:
            d = {k: getattr(self, k) for k in self.KEEP}
            if self.state in ACTIVE:
                d["secs"] = time.time() - self.created_at
        d["secs"] = round(max(d["secs"], 0.0), 2)
        d["dir"] = ff.safe_text(d["dir"])
        d["file"] = ff.safe_text(d["file"]) if d["file"] else None
        d["scope"] = ff.safe_text(d["scope"])
        return d

    def start(self) -> None:
        self._thread = threading.Thread(target=self._main, name="find-save", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _end(self, state: str, err=None, file=None, parts=None) -> None:
        with self._lock:
            if self.state not in ACTIVE:    # 이미 끝난 작업 — 처음 끝낸 상태를 바꾸지 않는다
                return
            self.state = state
            self.parts = parts
            self.finished_at = time.time()
            self.secs = self.finished_at - self.created_at
            self.file = file
            if err:
                self.err = err
        try:
            self.owner._ended(self)
        except Exception:  # noqa: BLE001 — 결과를 적다 난 오류가 끝난 저장의 상태를 바꾸지 않게
            pass

    def _check_free(self) -> None:
        why = low_space_why(free_bytes(self.dir), self.min_free) if self.min_free > 0 else None
        if why:
            raise _LowSpace(why)

    def _main(self) -> None:
        tmp = None
        fd = -1
        end = ("error", "저장 작업이 끝까지 돌지 못했습니다.", None, None)
        try:
            os.makedirs(self.dir, exist_ok=True)
            self._check_free()
            p = self._plan
            final, tmp, fd = _create(self.dir, p["name"], p["pack"], time.strftime("%Y%m%d-%H%M%S"))
            info: dict = {}
            _name, _ctype, chunks = fx.pack_plan(p, info)   # 내려받기와 같은 포장(압축 · 줄 수로 나눠 담기)
            since = 0
            for b in chunks:
                if self._stop.is_set():
                    raise _Stopped()
                if b:
                    _write_all(fd, b)
                    with self._lock:
                        self.bytes += len(b)
                    since += len(b)
                    if since >= CHECK_FREE_EVERY:   # 디스크를 끝까지 채우지 않는다
                        since = 0
                        self._check_free()
            if self._stop.is_set():
                raise _Stopped()
            os.fsync(fd)
            os.close(fd)
            fd = -1
            _publish(tmp, final)
            tmp = None
            _fsync_dir(self.dir)
            end = ("done", None, final, info.get("parts"))
        except _Stopped:
            end = ("cancelled", None, None, None)
        except Exception as e:  # noqa: BLE001 — 어떤 오류든 상태로 남긴다(작업 스레드가 조용히 죽지 않게)
            end = ("error", _why(e), None, None)
        finally:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
            if tmp is not None:             # 끝까지 쓰지 못했다 — 쓰던 파일을 지운다(제 이름의 파일은 만들지 않았다)
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
            # 쓰던 파일을 치운 **뒤에** 끝났다고 알린다 — 먼저 알리면 '실패·그만둠'으로 보인 직후 잠깐 .part 가 남아 있었다
            # (2.9.0 의 순서. 사유의 '쓰던 파일은 지웠습니다' 가 그 순간에는 참이 아니었다)
            self._end(end[0], err=end[1], file=end[2], parts=end[3])


class Saver:
    """엣지 하나의 '서버에 저장' — 한 번에 하나만. 마지막 결과는 목록 폴더마다 메모리에 둔다(KEEP_LAST 개까지)."""

    def __init__(self, audit=None) -> None:
        self._lock = threading.RLock()
        self._cur = None
        self._last = OrderedDict()
        self._audit = audit or (lambda *a, **k: None)
        self._seq = 0

    def active(self):
        with self._lock:
            r = self._cur
            return r if (r is not None and r.state in ACTIVE) else None

    def _note(self, action: str, ok: bool, detail: str, ip: str) -> None:
        try:
            self._audit(action, ok, detail, ip)
        except Exception:  # noqa: BLE001 — 감사 기록을 못 남겨도 저장 작업의 상태는 그대로 둔다
            pass

    def start(self, *, scan_id, found_dir: str, what: str, plan: dict, out_dir: str, scope: str = "", ip: str = "",
              min_free: int = 0) -> dict:
        with self._lock:
            a = self.active()
            if a is not None:
                return {"ok": False, "_status": 409,
                        "reason": "서버에 저장하는 작업이 이미 돌고 있습니다(스캔 #%s) — 끝나거나 그만둔 뒤 다시 하세요." % a.scan_id,
                        "busy": {"scan_id": a.scan_id, "state": a.state}}
            self._seq += 1
            r = SaveRun(self, found_dir, id="save-%s-%d-%d" % (scan_id, int(time.time()), self._seq), scan_id=scan_id,
                        what=what, plan=plan, out_dir=out_dir, scope=scope, ip=ip, min_free=min_free)
            self._cur = r
            self._last.pop(found_dir, None)
        self._note("find_export_save", True, "scan=%s %s · %s%s%s → %s" % (
            scan_id, "지운 기록" if what == "deleted" else scope, r.fmt, (" · " + r.pack) if r.pack else "",
            (" · %d줄마다 나눔" % r.lines) if r.lines else "", out_dir), ip)
        try:
            r.start()
        except Exception as e:  # noqa: BLE001 — 작업 스레드를 못 띄웠다(자원 부족). '도는 중'으로 남으면 다음 저장을 모두 막는다
            r._end("error", err="저장 작업을 시작하지 못했습니다: %s" % e)
            return {"ok": False, "_status": 500, "reason": r.err}
        return {"ok": True, "save": r.public()}

    def cancel(self, run_id=None, ip: str = "") -> dict:
        with self._lock:
            r = self.active()
            if r is None or (run_id is not None and r.id != run_id):
                return {"ok": False, "reason": "서버에 저장하는 작업이 돌고 있지 않습니다."}
            r.ip = ip or r.ip
            r.stop()
        return {"ok": True, "save": r.public()}

    def stop_all(self, timeout: float = 10.0) -> None:
        """서버를 내릴 때 — 쓰던 것을 멈추고 임시 파일을 지울 시간을 준다."""
        with self._lock:
            r = self.active()
            if r is None:
                return
            r.stop()
            t = r._thread
        if t is not None:
            t.join(timeout)

    def status(self, found_dir: str):
        """이 목록 폴더의 저장 작업(지금 것 또는 마지막 결과). 없으면 None.
        끝까지 쓴 파일이 지금은 그 자리에 없으면(사람이 옮겼거나 지웠다) ``gone`` 이 참이다 — 없는 파일을 있다고 보이지 않는다."""
        with self._lock:
            r = self._cur
            if r is not None and r.found_dir == found_dir:
                d, raw = r.public(), r.file
            else:
                pair = self._last.get(found_dir)
                if pair is None:
                    return None
                self._last.move_to_end(found_dir)
                d, raw = dict(pair[0]), pair[1]
        if d["state"] == "done" and raw:
            d["gone"] = not os.path.lexists(raw)
        return d

    def other(self, found_dir: str):
        """다른 목록 폴더에서 도는 저장 작업(있으면 {"scan_id", "state"})."""
        r = self.active()
        return {"scan_id": r.scan_id, "state": r.state} if (r is not None and r.found_dir != found_dir) else None

    def _ended(self, r: SaveRun) -> None:
        d = r.public()
        with self._lock:
            self._last[r.found_dir] = (d, r.file)       # (보여 줄 값, 파일의 실제 경로 — 아직 있는지 볼 때 쓴다)
            self._last.move_to_end(r.found_dir)
            while len(self._last) > KEEP_LAST:
                self._last.popitem(last=False)
        self._note("find_export_save_" + d["state"], d["state"] != "error", "scan=%s %s · %d바이트 · %.1f초%s%s" % (
            r.scan_id, d["file"] or d["dir"], d["bytes"], d["secs"],
            (" · %d줄마다 나눠 파일 %d개" % (d["lines"], d["parts"])) if (d["lines"] and d["parts"]) else (
                (" · 조각 %d개로 나눔" % d["parts"]) if (d.get("by_parts") and d["parts"]) else ""),
            (" · " + str(d["err"])[:200]) if d["err"] else ""),
            r.ip or "")
