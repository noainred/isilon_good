"""찾은 파일 지우기의 모의 실행(2.6.0) — **지우지 않고**, 지우기와 같은 확인만 돌려 본다.

알려 주는 것 두 가지:
  · 지금 지우면 어떻게 되는가 — 범위 안의 지울 대상 수·용량과, 확인한 파일 가운데 지울 수 있는 것 · 이미 없는 것 ·
    스캔 뒤에 달라진 것 · 확인하지 못한 것 · 경로가 바뀐 것의 수
  · 전부 지우는 데 걸릴 시간의 추정 — 확인 단계를 실제로 재서(표본 또는 전부) 범위 전체로 늘린 값, 그리고 이 목록에서
    **실제로 지운 기록**(‘먼저 100개만’ 등)이 있으면 그 속도로 늘린 값

무엇을 재고 무엇을 재지 못하는가(정직하게):
  · 모의 실행은 지우기(finddelete.remove_one)가 파일마다 하는 일 가운데 **확인까지만** 한다 — 폴더를 링크를 따라가지 않고
    열고(finddelete._Walker), 파일을 다시 보고 목록과 견준다(finddelete.check_one). 같은 코드를 쓴다.
  · 지우는 호출(unlink) 자체는 지우지 않고는 잴 수 없다 → '확인만 하는 데 걸리는 시간'은 실제 지우기 시간의 **아래쪽 값**이다.
  · 실제 지우기 시간은 이 목록에서 실제로 지운 기록이 있을 때만 그 속도로 추정한다(없으면 추정하지 않고 그렇게 알린다).

표본: 지울 대상을 BLOCK 개씩 이어진 구간으로, 목록 전체에 고르게 놓아 고른다(plan_blocks). 지우기는 같은 폴더의 파일을
이어서 다루므로 낱개로 띄엄띄엄 고르면 폴더를 여는 몫이 실제보다 커진다. 표본은 먼저 모두 읽어 둔 뒤 한꺼번에 일꾼에게
주고 그 시간을 잰다(목록을 읽는 시간이 섞이지 않고, 일꾼 여럿이 실제처럼 동시에 돈다). '전부'는 지우기처럼 읽으면서 준다.

아무것도 쓰지 않는다 — 스캔 대상에도, 목록 폴더에도(줄별 결과 파일·작업 기록을 건드리지 않는다). 결과는 메모리에만 둔다
(서버를 다시 켜면 사라진다). 감사 로그에는 시작·끝을 남긴다.
"""

import math
import os
import queue
import threading
import time
from collections import OrderedDict

from . import finddelete as fdel
from . import findfiles as ff

BLOCK = fdel.BATCH               # 표본의 이어진 구간 하나(지우기의 묶음과 같은 크기)
MIN_SAMPLE = 100
DEFAULT_SAMPLE = 5000
SAMPLES = (1000, 5000, 50000)    # 화면의 고르기(0 = 전부)
MAX_SAMPLE = 200000              # 표본의 상한 — 표본은 메모리에 모아 두므로(줄마다 경로 글) 크게 두지 않는다. 더 보려면 '전부'
REAL_MIN = 20                    # 실제로 지운 기록이 이만큼은 돼야 그 속도로 추정한다
ACTIVE = ("counting", "checking")
CODE_KEY = {fdel.UNTOUCHED: "ok", fdel.GONE: "gone", fdel.CHANGED: "changed", fdel.FAILED: "failed",
            fdel.UNSAFE: "unsafe"}


def plan_blocks(count: int, sample) -> list:
    """표본으로 확인할 구간 → [(시작, 끝)…] — '지울 대상 가운데 몇 번째'의 반열린 구간, 오름차순 · 겹치지 않음.
    sample 이 없거나(0·None) 대상 수 이상이면 전부 [(0, count)]."""
    if count <= 0:
        return []
    if not sample or sample >= count:
        return [(0, count)]
    # 구간은 이어진 줄(같은 폴더의 파일이 모여 있어 실제 지우기의 폴더 열기 횟수와 비슷해진다)이되, 표본이 작아도
    # 목록의 여러 곳(16곳 안팎)을 보도록 구간을 작게 나눈다 — 한두 곳만 보면 그 폴더의 사정이 전체인 것처럼 나온다.
    size = min(BLOCK, max(16, sample // 16))
    nb = max(1, -(-sample // size))
    if nb * size >= count:
        return [(0, count)]
    out = []
    for k in range(nb):
        a = (k * count) // nb                # 고르게 놓은 시작점 — 구간 사이 간격(count/nb)이 size 보다 커서 겹치지 않는다
        out.append((a, min(count, a + size)))
    return out


def estimate(d: dict, hist=None) -> dict:
    """모의 실행 결과 d + 이 목록에서 실제로 지운 마지막 기록 hist → 추정.

    hist: {"done": 처리한 수, "deleted": 그중 실제로 지운 수, "secs": 걸린 시간(초), "workers": 동시 작업 수} 또는 None.
    실제로 지운 것이 REAL_MIN 개 이상이고 처리한 것의 절반을 넘을 때만 그 속도를 쓴다(이미 없던 파일이 대부분이면
    지우는 호출이 빠진 속도라 실제보다 빠르게 나온다).
    돌려주는 값(없으면 None):
      check_rate  확인 속도(개/초 — 모의 실행의 동시 작업 수로 잰 값)
      check_secs  범위 전체를 확인만 하는 데 걸릴 시간(초) — 실제 지우기 시간의 아래쪽 값
      real_rate · real_secs  실제로 지운 기록의 속도와, 그 속도로 범위 전체를 지우는 데 걸릴 시간
      real_from   그 기록 {"done", "deleted", "secs", "workers"}
      will        범위 전체로 늘린 예상 결과 {"ok", "gone", "changed", "failed", "unsafe"}(표본 비율 × 대상 수)
    """
    out = {"check_rate": None, "check_secs": None, "real_rate": None, "real_secs": None, "real_from": None,
           "will": None}
    count = int(d.get("count") or 0)
    checked = int(d.get("checked") or 0)
    secs = float(d.get("check_secs") or 0.0)
    if count <= 0:
        return out
    if checked > 0:
        out["will"] = {k: int(round(count * int(d.get(k) or 0) / checked)) for k in CODE_KEY.values()}
        if secs >= 0:
            rate = checked / max(secs, 0.001)
            out["check_rate"] = round(rate, 1)
            out["check_secs"] = int(math.ceil(count / rate))
    if isinstance(hist, dict):
        try:
            hd, hs = int(hist.get("done") or 0), float(hist.get("secs") or 0.0)
            hx = int(hist.get("deleted") or 0)
        except (TypeError, ValueError):
            hd, hs, hx = 0, 0.0, 0
        if hx >= REAL_MIN and hx * 2 >= hd and hs > 0:
            rr = hd / hs
            out["real_rate"] = round(rr, 1)
            out["real_secs"] = int(math.ceil(count / rr))
            out["real_from"] = {"done": hd, "deleted": hx, "secs": round(hs, 2), "workers": hist.get("workers")}
    return out


class DryRun:
    """모의 실행 하나: 세기(counting) → 확인(checking) → 끝(done). 끝 상태: done · empty(대상 없음) · cancelled · error."""

    KEEP = ("id", "scan_id", "root", "path", "pi", "pattern", "n_picks", "sample", "workers", "state", "count", "bytes",
            "skip_type", "already", "planned", "checked", "ok", "ok_bytes", "gone", "changed", "failed", "unsafe",
            "err", "err_sample", "created_at", "started_at", "finished_at", "check_secs")

    def __init__(self, owner, found_dir: str, *, id: str, scan_id, root: str, path: str, pi=None, pattern=None,  # noqa: A002
                 picks=None, sample=DEFAULT_SAMPLE, workers=None, ip: str = "") -> None:
        self.owner = owner
        self.found_dir = found_dir
        self.id = id
        self.scan_id = scan_id
        self.root = root
        self.path = path or root
        self.pi = pi
        self.pattern = pattern
        self.picks = [tuple(x) for x in (picks or [])] or None
        self.n_picks = len(self.picks) if self.picks else 0
        self.sample = int(sample) if sample else 0          # 0 = 전부
        self.workers = max(1, min(fdel.MAX_WORKERS, int(workers or fdel.DEFAULT_WORKERS)))
        self.ip = ip
        self.state = "counting"
        self.count = self.bytes = self.skip_type = self.already = 0
        self.planned = self.checked = self.ok = self.ok_bytes = 0
        self.gone = self.changed = self.failed = self.unsafe = 0
        self.err = None
        self.err_sample = None
        self.created_at = fdel._now()
        self.started_at = None                              # 확인을 시작한 시각
        self.finished_at = None
        self.check_secs = 0.0                               # 확인 단계에 걸린 시간(일꾼에게 주기 시작 ~ 모두 끝)
        self.cur = None
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._t0 = 0.0
        self._thread = None
        self._werr = None                                   # 일꾼에서 난 예상하지 못한 오류(첫 것)

    def public(self) -> dict:
        with self._lock:
            d = {k: getattr(self, k) for k in self.KEEP}
            if self.state == "checking" and self._t0:
                d["check_secs"] = time.time() - self._t0
            d["cur"] = ff.safe_text(self.cur) if self.cur else None
        d["check_secs"] = round(max(d["check_secs"], 0.0), 3)
        d["root"] = ff.safe_text(d["root"])
        d["path"] = ff.safe_text(d["path"])
        d["all"] = not d["sample"] or (d["state"] != "counting" and d["planned"] >= d["count"])
        return d

    def scope_text(self) -> str:
        if self.picks:
            return "고른 %d개" % len(self.picks)
        return "%s%s" % (self.path, (" · 이름 " + str(self.pattern)) if self.pattern is not None else "")

    def start(self) -> None:
        self._thread = threading.Thread(target=self._main, name="find-dry", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    # -- 본체
    def _end(self, state: str, err=None) -> None:
        with self._lock:
            if self._t0:
                self.check_secs = time.time() - self._t0
                self._t0 = 0.0
            self.state = state
            self.finished_at = fdel._now()
            self.cur = None
            if err:
                self.err = err
        self.owner._ended(self)

    def _targets(self):
        """범위 안의 지울 대상(일반 파일이고 아직 끝 결과가 없는 줄) — 지우기의 첫 실행이 다루는 줄과 같다."""
        for _f, _i, d, name, size, mtime, uid, typ, code in fdel.scope_items(self.found_dir, self.path, self.pi,
                                                                             self.picks):
            if typ != "f":
                yield None, 0
            elif code not in fdel.RETRY:
                yield None, 1
            else:
                yield (d, name, size, mtime, uid), 2

    def _main(self) -> None:
        # 1) 세기 — 지우기의 '지울 파일 세기'와 같은 규칙
        n = b = skip = already = 0
        try:
            for item, kind in self._targets():
                if self._stop.is_set():
                    break
                if kind == 0:
                    skip += 1
                elif kind == 1:
                    already += 1
                else:
                    n += 1
                    b += item[2] if type(item[2]) is int else 0
                    if (n & 0x3FFF) == 0:
                        with self._lock:
                            self.count, self.bytes, self.skip_type, self.already = n, b, skip, already
        except Exception as e:  # noqa: BLE001 — 목록을 읽지 못함
            self._end("error", "목록을 읽지 못했습니다: %s: %s" % (type(e).__name__, e))
            return
        with self._lock:
            self.count, self.bytes, self.skip_type, self.already = n, b, skip, already
        if self._stop.is_set():
            self._end("cancelled")
            return
        if n == 0:
            self._end("empty")
            return
        # 2) 확인 — 표본은 모두 읽어 둔 뒤 한꺼번에, '전부'는 읽으면서 일꾼에게 준다
        blocks = plan_blocks(n, self.sample if self.sample <= MAX_SAMPLE else 0)
        whole = blocks == [(0, n)]
        with self._lock:
            self.planned = sum(e - a for a, e in blocks)
        try:
            root_fd = os.open(self.root, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        except OSError as e:
            self._end("error", "스캔 경로를 열 수 없습니다: %s" % e)
            return
        ths: list = []
        q: queue.Queue = queue.Queue(maxsize=0 if not whole else self.workers * 4)
        err = None
        try:
            if not whole:
                batches = self._collect(blocks)
                if self._stop.is_set():
                    return
            with self._lock:
                self.state, self.started_at = "checking", fdel._now()
                self._t0 = time.time()
            for k in range(self.workers):
                t = threading.Thread(target=self._worker, args=(q, root_fd), name="find-dry-%d" % k, daemon=True)
                t.start()
                ths.append(t)
            if whole:
                batch: list = []
                for item, kind in self._targets():
                    if self._stop.is_set():
                        break
                    if kind != 2:
                        continue
                    batch.append(item)
                    if len(batch) >= BLOCK:
                        if not self._put(q, batch):
                            break
                        batch = []
                if batch and not self._stop.is_set():
                    self._put(q, batch)
            else:
                for bt in batches:
                    q.put(bt)
        except Exception as e:  # noqa: BLE001 — 목록 읽기 오류 등
            err = "%s: %s" % (type(e).__name__, e)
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
            with self._lock:
                werr, all_done = self._werr, (self.planned > 0 and self.checked >= self.planned)
            if err or werr:
                self._end("error", err or ("확인하다가 오류가 났습니다: %s" % werr))
            elif self._stop.is_set() and not all_done:      # 다 확인한 뒤에 온 '그만두기'는 끝난 것으로 본다
                self._end("cancelled")
            else:
                self._end("done")

    def _collect(self, blocks: list) -> list:
        """표본 구간의 줄을 읽어 묶음 목록으로(구간 하나 = 묶음 하나). 마지막 구간까지만 읽는다."""
        out: list = []
        bi = 0
        idx = 0
        cur: list = []
        for item, kind in self._targets():
            if self._stop.is_set() or bi >= len(blocks):
                break
            if kind != 2:
                continue
            a, e = blocks[bi]
            if idx >= a:
                cur.append(item)
            idx += 1
            if idx >= e:
                out.append(cur)
                cur = []
                bi += 1
        if cur:
            out.append(cur)
        return out

    def _put(self, q, x) -> bool:
        while not self._stop.is_set():
            try:
                q.put(x, timeout=0.25)
                return True
            except queue.Full:
                continue
        return False

    def _fail(self, e) -> None:
        """일꾼에서 난 예상하지 못한 오류 — 조용히 죽지 않고 적어 두고 멈춘다(끝 상태는 error)."""
        with self._lock:
            if self._werr is None:
                self._werr = "%s: %s" % (type(e).__name__, e)
        self._stop.set()

    def _worker(self, q, root_fd: int) -> None:
        # 일꾼은 끝 표시(None)를 받을 때까지 죽지 않는다 — 죽으면 크기가 정해진 큐가 차서 넣는 쪽이 끝없이 기다린다
        w = None
        try:
            try:
                w = fdel._Walker(root_fd, self.root)
            except Exception as e:  # noqa: BLE001
                self._fail(e)
            while True:
                x = q.get()
                if x is None:
                    break
                if w is None or self._stop.is_set():
                    continue
                try:
                    self._batch(w, x)
                except Exception as e:  # noqa: BLE001
                    self._fail(e)
        finally:
            if w is not None:
                w.close()

    def _batch(self, w, items: list) -> None:
        acc = {k: 0 for k in CODE_KEY.values()}
        n = okb = 0
        emsg0 = None
        last = None
        for k, (d, name, size, mtime, uid) in enumerate(items):
            if k and k % fdel.FLUSH == 0 and self._stop.is_set():
                break
            try:
                dfd, code, emsg = w.enter(d)
                if dfd is not None:
                    code, emsg = fdel.check_one(dfd, name, size, mtime, uid)
            except (ValueError, TypeError, UnicodeError) as e:
                code, emsg = fdel.UNSAFE, "목록 줄이 올바르지 않음: %s" % type(e).__name__
            n += 1
            acc[CODE_KEY.get(code, "failed")] += 1
            if code == fdel.UNTOUCHED:
                okb += size if type(size) is int else 0
            elif emsg and emsg0 is None:
                emsg0 = "%s — %s" % (emsg, ff.safe_text(ff._join(d, name)) if isinstance(d, str)
                                     and isinstance(name, str) else "?")
            last = d
        with self._lock:
            self.checked += n
            self.ok += acc["ok"]
            self.ok_bytes += okb
            self.gone += acc["gone"]
            self.changed += acc["changed"]
            self.failed += acc["failed"]
            self.unsafe += acc["unsafe"]
            if emsg0 and not self.err_sample:
                self.err_sample = emsg0[:400]
            if last is not None:
                self.cur = last


class Runner:
    """엣지 하나의 모의 실행 — 한 번에 하나만. 마지막 결과는 목록 폴더마다 메모리에 둔다(64개까지)."""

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

    def start(self, *, scan_id, root: str, found_dir: str, path: str, pi=None, pattern=None, picks=None,
              sample=DEFAULT_SAMPLE, workers=None, ip: str = "") -> dict:
        if not fdel.supported():
            return {"ok": False, "reason": "이 시스템에서는 지우기와 같은 방법으로 확인하는 데 필요한 기능을 쓸 수 없습니다."}
        try:
            if not os.path.isdir(root):
                raise OSError("폴더가 아닙니다")
        except OSError as e:
            return {"ok": False, "reason": "스캔 경로를 열 수 없습니다: %s" % e}
        if picks:
            picks = sorted(set((str(f), int(i)) for f, i in picks))
        with self._lock:
            a = self.active()
            if a is not None:
                return {"ok": False, "reason": "모의 실행이 이미 돌고 있습니다(스캔 #%s) — 끝나거나 그만둔 뒤 다시 하세요."
                                               % a.scan_id, "busy": {"scan_id": a.scan_id, "state": a.state}}
            self._seq += 1
            r = DryRun(self, found_dir, id="dry-%s-%d-%d" % (scan_id, int(time.time()), self._seq), scan_id=scan_id,
                       root=root, path=path, pi=pi, pattern=pattern, picks=picks, sample=sample, workers=workers, ip=ip)
            self._cur = r
            self._last.pop(found_dir, None)
        self._audit("find_delete_dry", True, "scan=%s %s · %s · 동시 %d" % (
            scan_id, r.scope_text(), ("표본 %d개" % r.sample) if r.sample else "전부", r.workers), ip)
        r.start()
        return {"ok": True, "dry": r.public()}

    def cancel(self, run_id=None, ip: str = "") -> dict:
        with self._lock:
            r = self.active()
            if r is None or (run_id is not None and r.id != run_id):
                return {"ok": False, "reason": "도는 모의 실행이 없습니다."}
            r.ip = ip or r.ip
            r.stop()
        return {"ok": True, "dry": r.public()}

    def stop_all(self, timeout: float = 10.0) -> None:
        """실제 지우기를 시작하기 전·서버를 내릴 때 — 도는 모의 실행을 멈춘다(같은 저장소를 함께 두드리지 않게)."""
        with self._lock:
            r = self.active()
            if r is None:
                return
            r.stop()
            t = r._thread
        if t is not None:
            t.join(timeout)

    def status(self, found_dir: str, hist=None):
        """이 목록 폴더의 모의 실행(지금 것 또는 마지막 결과) + 추정. 없으면 None."""
        with self._lock:
            r = self._cur
            d = r.public() if (r is not None and r.found_dir == found_dir) else None
            if d is None:
                d = self._last.get(found_dir)
                if d is not None:
                    self._last.move_to_end(found_dir)
                    d = dict(d)
        if d is None:
            return None
        d["est"] = estimate(d, hist) if d["state"] in ("checking", "done", "cancelled") else None
        return d

    def other(self, found_dir: str):
        """다른 목록 폴더에서 도는 모의 실행(있으면 {"scan_id", "state"})."""
        r = self.active()
        return {"scan_id": r.scan_id, "state": r.state} if (r is not None and r.found_dir != found_dir) else None

    def _ended(self, r: DryRun) -> None:
        d = r.public()
        with self._lock:
            self._last[r.found_dir] = d
            self._last.move_to_end(r.found_dir)
            while len(self._last) > 64:
                self._last.popitem(last=False)
        self._audit("find_delete_dry_" + d["state"], d["state"] != "error",
                    "scan=%s 대상 %d개 · 확인 %d개(%.1f초) — 지울 수 있음 %d · 없음 %d · 달라짐 %d · 확인 못 함 %d · 경로 바뀜 %d%s"
                    % (r.scan_id, d["count"], d["checked"], d["check_secs"], d["ok"], d["gone"], d["changed"], d["failed"],
                       d["unsafe"], (" · " + str(d["err"])[:200]) if d["err"] else ""), r.ip or "")
