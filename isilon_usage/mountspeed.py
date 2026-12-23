"""마운트 속도(2.21.0) — 마운트한 NAS 디렉터리가 지금 얼마나 빠른지 재고, 정해 둔 주기마다 다시 재서 평균을 낸다.

재는 것(마운트마다):
  lat  응답 지연(ms)        — 없는 이름을 매번 새로 지어 LOOKUP 을 LAT_PROBES 번(캐시에 걸리지 않게) · 중앙값
  ls   목록 읽기(파일/초)   — 마운트 아래 폴더를 LS_SECONDS 동안 목록 + 파일 정보(lstat) · 스캔이 하는 일과 같은 종류
  wr   쓰기(MB/s)          — <마운트>/.davinci_speedtest/ 에 임시 파일을 1MB씩 쓰고 디스크에 닿을 때까지(fsync)
  rd   읽기(MB/s)          — 그 파일을 이 서버의 캐시를 비운 뒤(posix_fadvise DONTNEED) 다시 읽음 → 바로 지움
쓰기·읽기는 NAS 에 파일을 쓰므로 기본은 꺼 둔다(설정에서 켠다). 읽기 전용 마운트·쓰기 권한이 없으면 건너뛴다.

기록은 <데이터 폴더>/mountspeed.db 한 곳(단일 소스) — 화면의 표·차트·CSV·포탈 요약이 모두 여기서 계산한다.
한 번 잴 때마다 마운트당 한 줄. 스캔·내용 점검이 도는 동안의 예약 측정은 '건너뜀' 한 줄로 남긴다(평균에서 빠지고
건너뛴 횟수는 따로 센다).

‘평소보다 느림’: 마지막 값이 그 마운트 자신의 7일 평균의 alert_pct% 아래(지연은 alert_lat_x 배 위)일 때.
기준을 세울 측정이 MIN_BASE 번 안 되면 판정하지 않는다. 알림(웹훅·메일)은 두 번 잇달아 느릴 때 한 번, 회복하면 한 번.
‘끊김’(2.21.1): 두 번 잇달아 재지 못하면(마운트 안 됨·응답 없음·경로 없음) 한 번, 다시 재지면 한 번(alert_down).

주의(정직하게): 이 서버 한 대와 NAS 사이의 값이다(클러스터 전체 성능이 아님). 읽기는 NAS 쪽 캐시에서 나올 수 있어
디스크 속도보다 빠를 수 있다. 다른 작업의 부하가 섞이므로 한 번 값보다 평균·평소 범위로 본다.
"""
import collections
import math
import os
import random
import socket
import sqlite3
import stat
import threading
import time
import uuid
import zlib
from typing import Callable, List, Optional

METRICS = ("lat", "ls", "wr", "rd")
LOWER_BETTER = ("lat",)
UNITS = {"lat": "ms", "ls": "파일/초", "wr": "MB/s", "rd": "MB/s"}
INTERVALS = (0, 10, 30, 60, 360)       # 분(0 = 주기 측정 끄기)
WRITE_SIZES = (64, 256, 1024)          # MB
KEEP_DAYS = (30, 90, 365)
TMP_DIR = ".davinci_speedtest"
LAT_PROBES = 20
LS_SECONDS = 3.0
MOUNT_TIMEOUT = 180.0                  # 한 마운트를 재는 상한(초) — 넘으면 '응답 없음'으로 적고 다음 마운트로
MIN_BASE = 6                           # 판정에 필요한 7일 측정 수
CHUNK = 1 << 20
DAY = 86400.0
MAX_PATHS = 64
JITTER_MAX = 300.0                     # 예약 측정을 주기의 경계에서 서버마다 늦추는 상한(초) — 주기의 10% 까지
ROOT_FS_OK = False                     # (시험용) 루트 파일시스템(/)의 폴더도 잰다 — 운영에서는 '마운트되어 있지 않음'으로 본다

DEFAULTS = {
    "interval_min": 30,     # 주기(분) — 0 이면 주기 측정 끔('지금 측정'은 된다)
    "paths": [],            # 잴 마운트(빈 목록 = 기본 경로 mount_bases 전부)
    "lat": True, "ls": True,
    "wr": False, "rd": False,   # NAS 에 임시 파일을 쓰므로 기본 꺼짐
    "write_mb": 256,
    "skip_busy": True,      # 스캔·내용 점검이 도는 동안 예약 측정 건너뜀
    "alert": True, "alert_pct": 50, "alert_lat_x": 3.0,
    "alert_down": True,     # 두 번 잇달아 재지 못하면(마운트 안 됨·응답 없음·경로 없음) 알림, 다시 재지면 알림(2.21.1)
    "keep_days": 90,
}


BOOL_KEYS = ("lat", "ls", "wr", "rd", "skip_busy", "alert", "alert_down")
DOWN_AFTER = 2                         # 잇달아 이만큼 재지 못하면 '끊김'


def normalize_settings(raw) -> dict:
    """settings.json 의 mount_speed → 믿고 쓸 모양(모르는 값은 기본값)."""
    r = raw if isinstance(raw, dict) else {}
    s = dict(DEFAULTS)
    try:
        iv = int(r.get("interval_min", DEFAULTS["interval_min"]))
    except (TypeError, ValueError, OverflowError):
        iv = DEFAULTS["interval_min"]
    s["interval_min"] = iv if iv in INTERVALS else DEFAULTS["interval_min"]
    ps = r.get("paths")
    out = []
    if isinstance(ps, (list, tuple)):
        for p in ps:
            if isinstance(p, str) and p.startswith("/") and "\x00" not in p:
                p = os.path.normpath(p)
                if p not in out:
                    out.append(p)
    s["paths"] = out[:MAX_PATHS]
    for k in BOOL_KEYS:
        if isinstance(r.get(k), bool):
            s[k] = r[k]
    try:
        wm = int(r.get("write_mb", DEFAULTS["write_mb"]))
    except (TypeError, ValueError, OverflowError):
        wm = DEFAULTS["write_mb"]
    s["write_mb"] = wm if wm in WRITE_SIZES else DEFAULTS["write_mb"]
    try:
        ap = int(r.get("alert_pct", DEFAULTS["alert_pct"]))
    except (TypeError, ValueError, OverflowError):
        ap = DEFAULTS["alert_pct"]
    s["alert_pct"] = min(95, max(5, ap))
    try:
        ax = float(r.get("alert_lat_x", DEFAULTS["alert_lat_x"]))
    except (TypeError, ValueError, OverflowError):
        ax = DEFAULTS["alert_lat_x"]
    s["alert_lat_x"] = round(min(20.0, max(1.2, ax)), 1) if math.isfinite(ax) else DEFAULTS["alert_lat_x"]
    try:
        kd = int(r.get("keep_days", DEFAULTS["keep_days"]))
    except (TypeError, ValueError, OverflowError):
        kd = DEFAULTS["keep_days"]
    s["keep_days"] = kd if kd in KEEP_DAYS else DEFAULTS["keep_days"]
    return s


def validate_settings(raw) -> Optional[str]:
    """저장할 때 — 잘못된 값을 조용히 기본값으로 바꾸지 않고 사유를 알린다. 문제없으면 None."""
    if not isinstance(raw, dict):
        return "mount_speed 는 JSON 객체여야 합니다"
    bad = sorted(k for k in raw if k not in DEFAULTS)
    if bad:
        return "모르는 항목입니다: %s" % ", ".join(str(k) for k in bad)[:200]
    for k in ("interval_min", "write_mb", "keep_days"):      # 참/거짓은 숫자로 받지 않는다(False == 0 이 '끄기'로 통과했다)
        if k in raw and (isinstance(raw[k], bool) or not isinstance(raw[k], int)):
            return "%s 는 정수여야 합니다" % k
    if "interval_min" in raw and raw["interval_min"] not in INTERVALS:
        return "주기는 %s 분 중 하나여야 합니다(0 = 끄기)" % "/".join(str(x) for x in INTERVALS)
    for k in BOOL_KEYS:
        if k in raw and not isinstance(raw[k], bool):
            return "%s 는 참/거짓이어야 합니다" % k
    if "write_mb" in raw and raw["write_mb"] not in WRITE_SIZES:
        return "쓰기 크기는 %s MB 중 하나여야 합니다" % "/".join(str(x) for x in WRITE_SIZES)
    if "keep_days" in raw and raw["keep_days"] not in KEEP_DAYS:
        return "기록 보관은 %s 일 중 하나여야 합니다" % "/".join(str(x) for x in KEEP_DAYS)
    if "alert_pct" in raw:
        v = raw["alert_pct"]
        if isinstance(v, bool) or not isinstance(v, int) or not 5 <= v <= 95:
            return "알림 기준(%)은 5~95 사이 정수여야 합니다"
    if "alert_lat_x" in raw:
        v = raw["alert_lat_x"]
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or not 1.2 <= v <= 20:
            return "지연 알림 배수는 1.2~20 사이여야 합니다"
    if "paths" in raw:
        ps = raw["paths"]
        if not isinstance(ps, list) or len(ps) > MAX_PATHS:
            return "측정 대상은 경로 목록이어야 합니다(최대 %d개)" % MAX_PATHS
        for p in ps:
            if not isinstance(p, str) or not p.startswith("/") or "\x00" in p:
                return "측정 대상은 / 로 시작하는 전체 경로여야 합니다: %r" % (p,)
    return None


# ───────────────────────── 재기 ─────────────────────────

def _median(xs: List[float]) -> Optional[float]:
    xs = sorted(xs)
    n = len(xs)
    if not n:
        return None
    return xs[n // 2] if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) / 2.0


def probe_latency(path: str, n: int = LAT_PROBES, deadline: Optional[float] = None) -> Optional[float]:
    """없는 이름을 매번 새로 지어 조회 — 이름이 매번 달라 클라이언트 캐시(음성 dentry)에 걸리지 않고 NFS 왕복이 한 번씩 난다."""
    ts = []
    for _ in range(n):
        if deadline is not None and time.time() > deadline:
            break
        name = os.path.join(path, ".davinci_nx_" + uuid.uuid4().hex)
        t0 = time.perf_counter()
        try:
            os.lstat(name)
        except FileNotFoundError:
            pass
        ts.append((time.perf_counter() - t0) * 1000.0)
    return _median(ts)


def probe_list(path: str, seconds: float = LS_SECONDS, deadline: Optional[float] = None, rng=None) -> dict:
    """마운트 아래를 seconds 동안 훑으며 항목마다 lstat(스캔과 같은 종류의 일) → {fps, n}.
    매번 다른 하위 폴더부터 시작한다(같은 폴더를 다시 읽으면 캐시 때문에 빨라질 수 있어)."""
    rng = rng or random
    t_start = time.time()
    end = t_start + seconds
    if deadline is not None:
        end = min(end, deadline)
    # 맨 위 폴더의 하위 폴더 목록 — 시간의 1/3 · 2,000개까지만(한 폴더에 파일 수백만인 납작한 마운트에서 목록 전체를
    # 읽느라 몇 분을 쓰지 않게). 이 시간은 속도 계산에 넣지 않는다(항목을 세지 않는 읽기라서).
    top_end = t_start + (end - t_start) / 3.0
    top = []
    try:
        with os.scandir(path) as it0:
            for i, e in enumerate(it0):
                if (i & 255) == 255 and time.time() >= top_end:
                    break
                try:
                    if e.name != TMP_DIR and e.is_dir(follow_symlinks=False):
                        top.append(e.path)
                        if len(top) >= 2000:
                            break
                except OSError:
                    continue
    except OSError:
        top = []
    rng.shuffle(top)
    queue = collections.deque(top + [path])   # 하위 폴더를 다 돌고도 시간이 남으면 맨 위 폴더의 파일까지
    seen_root = False
    t0 = time.perf_counter()
    n = 0
    k = 0
    while queue and time.time() < end:
        d = queue.popleft()
        try:
            it = os.scandir(d)
        except OSError:
            continue
        with it:
            for e in it:
                k += 1
                if (k & 63) == 0 and time.time() >= end:     # (lstat 이 계속 실패해도 시간을 본다)
                    break
                if e.name == TMP_DIR:
                    continue
                try:
                    st = os.lstat(e.path)
                except OSError:
                    continue
                n += 1
                if d != path or seen_root:
                    if stat.S_ISDIR(st.st_mode) and len(queue) < 100000:
                        queue.append(e.path)
        if d == path:
            seen_root = True
    dt = time.perf_counter() - t0
    return {"fps": (n / dt) if (dt > 0 and n) else None, "n": n}


def mount_info(path: str, mounts_file: str = "/proc/self/mounts") -> dict:
    """그 경로가 걸린 마운트(가장 긴 마운트 지점) → {fstype, source, point}. 못 읽으면 빈 값."""
    best = None
    try:
        with open(mounts_file, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                f = line.split()
                if len(f) < 3:
                    continue
                mp = f[1].replace("\\040", " ")
                if path == mp or path.startswith(mp.rstrip("/") + "/"):
                    if best is None or len(mp) > len(best[1]):
                        best = (f[0], mp, f[2])
    except OSError:
        pass
    if not best:
        return {"fstype": None, "source": None, "point": None}
    return {"fstype": best[2], "source": best[0][:300], "point": best[1]}


def _write_ok(path: str) -> Optional[str]:
    """쓰기 측정을 할 수 없는 사유(할 수 있으면 None)."""
    try:
        if os.statvfs(path).f_flag & getattr(os, "ST_RDONLY", 1):
            return "읽기 전용 마운트"
    except OSError:
        pass
    if not os.access(path, os.W_OK | os.X_OK):
        return "쓰기 권한 없음"
    return None


def _open_tmp_dir(path: str) -> int:
    """<마운트>/.davinci_speedtest 를 (없으면 만들어) 열어 폴더 fd 를 돌려준다. 심볼릭 링크이거나 폴더가 아니면 OSError
    — 링크를 따라 마운트 밖(이 서버의 다른 폴더)에 쓰거나 지우지 않게(O_NOFOLLOW). 이후 파일은 이 fd 기준으로만 다룬다."""
    d = os.path.join(path, TMP_DIR)
    try:
        os.mkdir(d, 0o700)
    except FileExistsError:
        pass
    return os.open(d, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)


def probe_write_read(path: str, size_mb: int, do_write: bool = True, do_read: bool = True,
                     deadline: Optional[float] = None) -> dict:
    """임시 파일을 써서(fsync) 쓰기 MB/s, 캐시를 비우고 다시 읽어 읽기 MB/s. 끝나면 지운다.
    1MB 블록마다 내용이 달라(8KB 단위로도 모두 다름) NAS 의 압축·중복 제거가 값을 부풀리지 않게 한다.
    deadline 을 넘기면 거기까지 쓴(읽은) 양으로 계산하고 메모를 남긴다(느린 NAS 에서 '응답 없음'으로 버려지지 않게)."""
    out = {"wr": None, "rd": None, "note": None}
    d = os.path.join(path, TMP_DIR)
    name = "probe-%s-%s.bin" % (socket.gethostname()[:40], uuid.uuid4().hex[:10])
    pool = os.urandom(CHUNK + 8192)
    mv = memoryview(pool)
    late = (lambda: deadline is not None and time.time() > deadline)
    dfd = fd = None
    for attempt in range(3):      # 다른 엣지가 빈 폴더를 막 지운 순간이면(ENOENT) 다시 만든다
        dfd = None
        try:
            dfd = _open_tmp_dir(path)
            fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=dfd)
            break
        except BaseException as e:
            if dfd is not None:
                os.close(dfd)           # (공간 없음·쿼터·권한 오류에도 폴더 fd 를 남기지 않는다)
            if not isinstance(e, FileNotFoundError) or attempt == 2:
                raise
    notes = []
    try:
        written = 0
        try:
            t0 = time.perf_counter()
            for i in range(size_mb):
                if late():
                    notes.append("시간 안에 다 쓰지 못함 — %d MB 까지만 잼" % written)
                    break
                off = (i * 8) % 8192                       # 블록마다 8바이트씩 밀린 창 — 같은 8KB 가 두 번 나오지 않는다
                buf = mv[off:off + CHUNK]
                done = 0
                while done < CHUNK:
                    done += os.write(fd, buf[done:])
                written += 1
            os.fsync(fd)
            wt = time.perf_counter() - t0
        finally:
            os.close(fd)
        if do_write and wt > 0 and written:
            out["wr"] = written / wt
        if do_read and written and late():
            notes.append("시간이 다 되어 읽기는 건너뜀")
        elif do_read and written:
            fd = os.open(name, os.O_RDONLY, dir_fd=dfd)
            try:
                try:
                    os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)    # 이 서버의 캐시에서 내린다
                except (AttributeError, OSError):
                    notes.append("캐시를 비우지 못함 — 읽기가 실제보다 빠를 수 있음")
                t0 = time.perf_counter()
                got = 0
                while True:
                    if late():
                        notes.append("시간 안에 다 읽지 못함 — %d MB 까지만 잼" % (got // CHUNK))
                        break
                    b = os.read(fd, CHUNK)
                    if not b:
                        break
                    got += len(b)
                rt = time.perf_counter() - t0
            finally:
                os.close(fd)
            if rt > 0 and got:
                out["rd"] = (got / float(CHUNK)) / rt
    finally:
        try:
            os.unlink(name, dir_fd=dfd)
        except OSError:
            pass
        os.close(dfd)
        try:
            os.rmdir(d)          # 다른 엣지가 같은 NAS 를 재는 중이면 비어 있지 않아 남는다(그쪽이 지운다)
        except OSError:
            pass
    out["note"] = " · ".join(notes) or None
    return out


def cleanup_leftovers(path: str, older_than: float = 3600.0) -> int:
    """강제 종료로 남은 이 서버의 임시 파일을 지운다(한 시간 넘은 것만 — 다른 엣지가 지금 쓰는 것은 건드리지 않게).
    임시 폴더가 심볼릭 링크면 따라가지 않는다(O_NOFOLLOW) — 마운트 밖의 파일을 지우지 않게."""
    d = os.path.join(path, TMP_DIR)
    n = 0
    host = "probe-%s-" % socket.gethostname()[:40]
    try:
        dfd = os.open(d, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return 0
    try:
        for name in os.listdir(dfd):
            if name.startswith(host) and name.endswith(".bin"):
                try:
                    st = os.stat(name, dir_fd=dfd, follow_symlinks=False)
                    if stat.S_ISREG(st.st_mode) and time.time() - st.st_mtime > older_than:
                        os.unlink(name, dir_fd=dfd)
                        n += 1
                except OSError:
                    pass
    except OSError:
        pass
    finally:
        os.close(dfd)
    try:
        os.rmdir(d)
    except OSError:
        pass
    return n


def not_mounted(path: str, mounts_file: str = "/proc/self/mounts") -> bool:
    """그 경로가 루트 파일시스템(/)에 있으면 True — NAS 가 풀리면 마운트 지점이 이 서버의 빈 폴더로 남는데, 그대로 재면
    이 서버 디스크의 값이 NAS 의 값으로 기록되고(평균이 오염), 쓰기를 켰으면 이 서버의 루트 디스크에 쓴다.
    /proc/self/mounts 를 못 읽으면(리눅스가 아님) 판단하지 않는다(False)."""
    if ROOT_FS_OK:
        return False
    rp = os.path.realpath(path)
    return rp != "/" and mount_info(rp, mounts_file)["point"] == "/"


def measure(path: str, cfg: dict, deadline: Optional[float] = None) -> dict:
    """마운트 하나를 잰다 → {lat, ls, ls_n, wr, rd, note, error}. 예외는 error 문구로.
    쓰기·읽기만 실패하면(공간 없음·쿼터·권한) 사유를 메모로 남기고 지연·목록 읽기 값은 그대로 쓴다."""
    res = {"lat": None, "ls": None, "ls_n": None, "wr": None, "rd": None, "note": None, "error": None}
    notes = []
    try:
        if not os.path.isdir(path):
            res["error"] = "경로가 없거나 폴더가 아님"
            return res
        if not_mounted(path):
            res["error"] = "마운트되어 있지 않음 — 루트 파일시스템(/)의 폴더입니다(마운트가 풀렸을 수 있음)"
            return res
        if cfg.get("lat", True):
            res["lat"] = probe_latency(path, deadline=deadline)
        if cfg.get("ls", True):
            r = probe_list(path, deadline=deadline)
            res["ls"], res["ls_n"] = r["fps"], r["n"]
            if r["n"] < 200:
                notes.append("목록 읽기 표본이 적음(%d개)" % r["n"])
        if cfg.get("wr") or cfg.get("rd"):
            why = _write_ok(path)
            if why:
                notes.append(why)
            else:
                try:
                    cleanup_leftovers(path)
                    wr = probe_write_read(path, int(cfg.get("write_mb") or 256), bool(cfg.get("wr")),
                                          bool(cfg.get("rd")), deadline)
                    res["wr"], res["rd"] = wr["wr"], wr["rd"]
                    if wr["note"]:
                        notes.append(wr["note"])
                except OSError as e:
                    notes.append("쓰기·읽기 못 함 — %s: %s" % (type(e).__name__, e.strerror or e))
    except OSError as e:
        res["error"] = "%s: %s" % (type(e).__name__, e.strerror or e)
    except Exception as e:  # noqa: BLE001 — 한 마운트의 오류가 다른 마운트 측정을 막지 않게
        res["error"] = "%s: %s" % (type(e).__name__, e)
    res["note"] = " · ".join(notes)[:500] or None
    return res


# ───────────────────────── 기록 ─────────────────────────

_SCHEMA = """
CREATE TABLE IF NOT EXISTS samples(
  id INTEGER PRIMARY KEY, ts REAL NOT NULL, path TEXT NOT NULL,
  lat REAL, ls REAL, ls_n INTEGER, wr REAL, rd REAL,
  skipped TEXT, error TEXT, note TEXT, trig TEXT, dur REAL);
CREATE INDEX IF NOT EXISTS i_samples_path_ts ON samples(path, ts);
CREATE TABLE IF NOT EXISTS alerts(path TEXT PRIMARY KEY, slow INTEGER NOT NULL, since REAL, at REAL);
CREATE TABLE IF NOT EXISTS down_alerts(path TEXT PRIMARY KEY, down INTEGER NOT NULL, since REAL, at REAL, reason TEXT);
"""


def _fmt(v, k):
    if v is None:
        return "—"
    return ("%.1f" % v) if k == "lat" else "{:,}".format(int(round(v)))


class MountSpeed:
    """측정·기록·예약을 맡는다. 서버 컨트롤러가 하나 만들어 쓴다(화면·포탈·CSV 가 모두 이 하나를 본다)."""

    def __init__(self, data_dir: str, *, settings: Callable[[], dict], busy: Callable[[], Optional[str]] = None,
                 notify: Callable[[dict], None] = None, log: Callable[[str], None] = None) -> None:
        self.db_path = os.path.join(data_dir, "mountspeed.db")
        self._settings = settings
        self._busy = busy or (lambda: None)
        self._notify = notify
        self._log = log or (lambda m: None)
        self._lock = threading.Lock()          # 기록 DB
        self._run_lock = threading.Lock()      # 한 번에 한 회차
        self._state = {"running": False, "trig": None, "started": None, "path": None, "done": 0, "total": 0,
                       "last": None}
        self._hung = {}                        # path → 아직 끝나지 않은 측정 스레드(응답 없는 마운트)
        self._next_due = None
        self._known_targets = None             # 알림 기록을 마지막으로 맞춘 잴 목록(바뀌면 빠진 경로의 기록을 지운다)
        # 예약 측정을 주기의 경계에서 서버마다 정해진 만큼 늦춘다(이름으로 정함 — 여러 엣지가 같은 NAS 를 같은 순간에 재지 않게)
        self._jitter_frac = (zlib.crc32(socket.gethostname().encode("utf-8", "replace")) % 1000) / 1000.0
        os.makedirs(data_dir, exist_ok=True)
        try:
            self._init_db()
        except sqlite3.DatabaseError as e:
            # 깨진 기록(정전·디스크 가득 참)이 서버 기동을 막지 않게 — 옆으로 치워 두고 새로 시작한다
            bad = "%s.corrupt-%d" % (self.db_path, int(time.time()))
            os.replace(self.db_path, bad)
            self._log("[mount-speed] 기록 DB 가 깨져 옮겨 두고 새로 만듭니다: %s → %s (%s)" % (self.db_path, bad, e))
            self._init_db()

    def _init_db(self) -> None:
        c = self._conn()
        try:
            c.executescript(_SCHEMA)
        finally:
            c.close()              # (sqlite 연결의 with 는 커밋만 하고 닫지 않는다)

    def jitter(self, iv: float) -> float:
        """주기 iv(초)일 때 이 서버가 경계에서 늦추는 초 — 주기의 10%, JITTER_MAX 까지."""
        return round(self._jitter_frac * min(iv * 0.1, JITTER_MAX), 1)

    # ---- DB ----
    def _conn(self):
        c = sqlite3.connect(self.db_path, timeout=30)
        c.row_factory = sqlite3.Row
        return c

    def _insert(self, rows: List[dict]) -> None:
        if not rows:
            return
        with self._lock:
            c = self._conn()
            try:
                with c:
                    c.executemany(
                        "INSERT INTO samples(ts,path,lat,ls,ls_n,wr,rd,skipped,error,note,trig,dur) "
                        "VALUES(:ts,:path,:lat,:ls,:ls_n,:wr,:rd,:skipped,:error,:note,:trig,:dur)",
                        [dict({k: None for k in ("lat", "ls", "ls_n", "wr", "rd", "skipped", "error", "note",
                                                 "trig", "dur")}, **r) for r in rows])
            finally:
                c.close()

    def _rows(self, path: str, since: float) -> list:
        c = self._conn()
        try:
            return [dict(r) for r in c.execute(
                "SELECT * FROM samples WHERE path=? AND ts>=? ORDER BY ts", (path, since))]
        finally:
            c.close()

    def prune(self, now: Optional[float] = None) -> int:
        keep = normalize_settings(self.settings().get("mount_speed"))["keep_days"]
        cut = (now or time.time()) - keep * DAY
        with self._lock:
            c = self._conn()
            try:
                with c:
                    return c.execute("DELETE FROM samples WHERE ts<?", (cut,)).rowcount
            finally:
                c.close()

    # ---- 설정 ----
    def settings(self) -> dict:
        try:
            return self._settings() or {}
        except Exception:  # noqa: BLE001
            return {}

    def cfg(self) -> dict:
        return normalize_settings(self.settings().get("mount_speed"))

    def targets(self) -> List[str]:
        """잴 마운트 — 기본 경로(mount_bases, 홈 ‘NAS별 현황’과 같은 목록)에서. 고른 것이 있으면 그중 기본 경로에 있는 것만."""
        bases = []
        for b in self.settings().get("mount_bases") or []:
            if isinstance(b, str) and b.startswith("/"):
                b = os.path.normpath(b)
                if b not in bases:
                    bases.append(b)
        sel = self.cfg()["paths"]
        return [b for b in bases if b in sel] if sel else bases

    # ---- 회차 ----
    def status(self) -> dict:
        st = dict(self._state)
        cfg = self.cfg()
        st["interval_min"] = cfg["interval_min"]
        st["next_due"] = self._next_due if cfg["interval_min"] else None
        st["hung"] = sorted(p for p, t in list(self._hung.items()) if t.is_alive())   # (측정 스레드가 바꾸는 중일 수 있어 복사)
        return st

    def start(self, trig: str = "manual", paths: Optional[List[str]] = None) -> dict:
        """한 회차를 백그라운드로 시작. 이미 도는 중이면 거절."""
        tg = self.targets()
        try:
            self.sync_targets()
        except Exception as e:  # noqa: BLE001
            self._log("[mount-speed] 알림 기록 정리 오류: %s: %s" % (type(e).__name__, e))
        if paths:
            tg = [p for p in tg if p in paths]
        if not tg:
            return {"ok": False, "_status": 400,
                    "reason": "잴 마운트가 없습니다 — 설정 → 기본 경로(mount_bases)에 마운트한 경로를 등록하세요."}
        if not self._run_lock.acquire(blocking=False):
            return {"ok": False, "_status": 409, "reason": "이미 재는 중입니다."}
        self._state.update(running=True, trig=trig, started=time.time(), path=None, done=0, total=len(tg))
        th = threading.Thread(target=self._round, args=(tg, trig), name="mount-speed", daemon=True)
        try:
            th.start()
        except Exception:
            self._state["running"] = False
            self._run_lock.release()
            raise
        return {"ok": True, "started": True, "paths": tg}

    def _round(self, tg: List[str], trig: str) -> None:
        t_round = time.time()
        try:
            cfg = self.cfg()
            for p in tg:
                self._state["path"] = p
                prev = self._hung.get(p)
                t0 = time.time()
                if prev is not None and prev.is_alive():
                    row = {"ts": t0, "path": p, "error": "이전 측정이 아직 끝나지 않음(응답 없음)", "trig": trig}
                else:
                    box = {}
                    deadline = t0 + MOUNT_TIMEOUT * 0.8
                    th = threading.Thread(target=lambda: box.update(measure(p, cfg, deadline)),
                                          name="mount-speed-probe", daemon=True)
                    th.start()
                    th.join(MOUNT_TIMEOUT)
                    if th.is_alive():
                        self._hung[p] = th
                        row = {"ts": t0, "path": p, "error": "응답 없음(%d초 넘음)" % MOUNT_TIMEOUT, "trig": trig}
                    else:
                        self._hung.pop(p, None)
                        row = dict(box, ts=t0, path=p, trig=trig)
                row["dur"] = round(time.time() - t0, 2)
                self._insert([row])
                self._state["done"] += 1
            self.prune()
            self._check_alerts(tg)
        except Exception as e:  # noqa: BLE001
            self._log("[mount-speed] 측정 오류: %s: %s" % (type(e).__name__, e))
        finally:
            self._state.update(running=False, path=None,
                               last={"ts": t_round, "dur": round(time.time() - t_round, 1), "n": len(tg), "trig": trig})
            self._run_lock.release()

    def wait(self, timeout: float = 60.0) -> bool:
        """(테스트·명령용) 도는 회차가 끝날 때까지 기다린다."""
        end = time.time() + timeout
        while self._state["running"] and time.time() < end:
            time.sleep(0.05)
        return not self._state["running"]

    def sync_targets(self) -> None:
        """잴 목록이 바뀌었으면 빠진 경로의 알림 기록을 지운다(2.24.0 리뷰). 회차 안에서만 지우면, 잴 경로가 하나도 안 남아
        회차가 돌지 않거나(시작 거절) 예약이 꺼진 동안 뺐다 다시 넣은 경로가 옛 끊김을 이어받아 거짓 '다시 연결됨'을 보냈다."""
        cur = tuple(sorted(self.targets()))
        if cur == self._known_targets:
            return
        self._forget_removed()
        self._known_targets = cur

    def tick(self, now: Optional[float] = None) -> Optional[str]:
        """예약 확인(서버가 주기적으로 부른다). 할 일을 했으면 'started'·'skipped', 아니면 None."""
        now = now or time.time()
        try:
            self.sync_targets()            # (예약이 꺼져 있어도 — 서버가 15초마다 부른다)
        except Exception as e:  # noqa: BLE001 — 정리 실패가 예약을 막지 않게
            self._log("[mount-speed] 알림 기록 정리 오류: %s: %s" % (type(e).__name__, e))
        cfg = self.cfg()
        iv = cfg["interval_min"] * 60
        if not iv:
            self._next_due = None
            return None
        jt = self.jitter(iv)
        nxt = (math.floor((now - jt) / iv) + 1) * iv + jt               # 주기의 경계(예: 30분 → :00·:30) + 서버마다 늦춤
        if self._next_due is None or self._next_due - now > iv + jt:
            self._next_due = nxt
            return None
        if now < self._next_due:
            return None
        self._next_due = nxt
        if self._state["running"]:
            return None
        why = self._busy() if cfg["skip_busy"] else None
        if why:
            self._insert([{"ts": now, "path": p, "skipped": why, "trig": "auto"} for p in self.targets()])
            self.prune(now)
            return "skipped"
        return "started" if self.start("auto").get("ok") else None

    # ---- 계산 ----
    @staticmethod
    def _avg(rows, k):
        v = [r[k] for r in rows if r.get(k) is not None]
        return (sum(v) / len(v)) if v else None

    @staticmethod
    def _pct(rows, k, q):
        v = sorted(r[k] for r in rows if r.get(k) is not None)
        if not v:
            return None
        return v[min(len(v) - 1, int(q * len(v)))]

    def _is_slow(self, k, val, base, cfg) -> bool:
        if val is None or base is None or base <= 0:
            return False
        if k in LOWER_BETTER:
            return val > base * cfg["alert_lat_x"]
        return val < base * cfg["alert_pct"] / 100.0

    def mount_summary(self, path: str, now: Optional[float] = None, cfg: Optional[dict] = None) -> dict:
        now = now or time.time()
        cfg = cfg or self.cfg()
        rows = self._rows(path, now - 30 * DAY)
        meas = [r for r in rows if not r.get("skipped") and not r.get("error")]
        r7 = [r for r in meas if r["ts"] >= now - 7 * DAY]
        r1 = [r for r in meas if r["ts"] >= now - DAY]
        last = meas[-1] if meas else None
        last_any = rows[-1] if rows else None
        m = {}
        slow_keys = []
        for k in METRICS:
            a7 = self._avg(r7, k)
            lv = last.get(k) if last else None
            enough = sum(1 for r in r7 if r.get(k) is not None) >= MIN_BASE
            slow = bool(enough and self._is_slow(k, lv, a7, cfg))
            if slow:
                slow_keys.append(k)
            m[k] = {"last": lv, "avg24": self._avg(r1, k), "avg7": a7, "avg30": self._avg(meas, k),
                    "p10": self._pct(r7, k, 0.1), "p90": self._pct(r7, k, 0.9),
                    "n7": sum(1 for r in r7 if r.get(k) is not None), "slow": slow}
        since = None
        if slow_keys:                     # 느림이 이어진 첫 측정 시각(지금의 7일 평균 기준)
            for r in reversed(meas):
                if any(self._is_slow(k, r.get(k), m[k]["avg7"], cfg) for k in slow_keys):
                    since = r["ts"]
                else:
                    break
        enough_any = any(m[k]["n7"] >= MIN_BASE for k in METRICS)
        if last_any and last_any.get("error") and (not last or last_any["ts"] > last["ts"]):
            state = "error"
        elif not meas:
            state = "none"
        elif slow_keys:
            state = "slow"
        elif not enough_any:
            state = "learning"
        else:
            state = "ok"
        dn = self._down_state(path)
        return {
            "path": path, "state": state, "slow": slow_keys, "since": since, "mount": mount_info(path),
            "down": bool(dn and dn["down"]), "down_since": dn["since"] if dn and dn["down"] else None,
            "last_ts": last["ts"] if last else None, "last_note": (last or {}).get("note"),
            "error": last_any.get("error") if state == "error" else None,
            "error_ts": last_any["ts"] if state == "error" else None,
            "metrics": m,
            "count24": len(r1), "skipped24": sum(1 for r in rows if r.get("skipped") and r["ts"] >= now - DAY),
            "count7": len(r7), "skipped7": sum(1 for r in rows if r.get("skipped") and r["ts"] >= now - 7 * DAY),
            "spark": self._buckets(r7, "rd" if any(r.get("rd") is not None for r in r7) else "ls",
                                   now - 7 * DAY, now, 84),
            "spark_metric": "rd" if any(r.get("rd") is not None for r in r7) else "ls",
        }

    @staticmethod
    def _buckets(rows, k, t0, t1, n):
        """[t0,t1) 을 n 칸으로 나눈 평균(칸에 값이 없으면 None) — 작은 추이 그림용."""
        w = (t1 - t0) / n
        s = [0.0] * n
        c = [0] * n
        for r in rows:
            v = r.get(k)
            if v is None:
                continue
            i = int((r["ts"] - t0) / w)
            if 0 <= i < n:
                s[i] += v
                c[i] += 1
        return [round(s[i] / c[i], 3) if c[i] else None for i in range(n)]

    def summary(self, now: Optional[float] = None) -> dict:
        """화면의 표 · 포탈 요약이 같은 값을 쓴다(단일 소스)."""
        now = now or time.time()
        cfg = self.cfg()
        tg = self.targets()
        mounts = [self.mount_summary(p, now, cfg) for p in tg]
        return {"ok": True, "now": now, "settings": cfg, "targets": tg, "mounts": mounts, "status": self.status(),
                "bases": [os.path.normpath(b) for b in (self.settings().get("mount_bases") or [])
                          if isinstance(b, str) and b.startswith("/")]}

    def portal_summary(self) -> Optional[dict]:
        """포탈로 보낼 요약 — 마운트별 평균 숫자만(측정 기록 전체는 엣지에)."""
        try:
            sm = self.summary()
        except Exception:  # noqa: BLE001
            return None
        out = []
        for mt in sm["mounts"]:
            mm = {}
            for k in METRICS:
                x = mt["metrics"][k]
                mm[k] = {f: (round(x[f], 3) if isinstance(x[f], float) else x[f])
                         for f in ("last", "avg24", "avg7", "avg30", "n7", "slow")}
            out.append({"path": mt["path"], "state": mt["state"], "last_ts": mt["last_ts"], "since": mt["since"],
                        "down": mt["down"], "down_since": mt["down_since"], "error": mt["error"],   # (끊김 2.21.1)
                        "metrics": mm})
        return {"at": sm["now"], "interval_min": sm["settings"]["interval_min"], "mounts": out}

    def series(self, path: str, metric: str, days: int, now: Optional[float] = None) -> dict:
        now = now or time.time()
        rows = self._rows(path, now - days * DAY)
        pts = [[round(r["ts"], 1), (round(r[metric], 4) if r.get(metric) is not None else None)] for r in rows]
        meas = [r for r in rows if not r.get("skipped") and not r.get("error")]
        return {"ok": True, "now": now, "path": path, "metric": metric, "days": days, "unit": UNITS[metric], "points": pts,
                "avg": self._avg(meas, metric), "p10": self._pct(meas, metric, 0.1),
                "p90": self._pct(meas, metric, 0.9), "n": sum(1 for r in meas if r.get(metric) is not None),
                "skipped": sum(1 for r in rows if r.get("skipped"))}

    def recent(self, path: str, limit: int = 12) -> list:
        c = self._conn()
        try:
            return [dict(r) for r in c.execute(
                "SELECT * FROM samples WHERE path=? ORDER BY ts DESC LIMIT ?", (path, int(limit)))]
        finally:
            c.close()

    def csv(self, path: Optional[str] = None) -> bytes:
        """기록 CSV(엑셀용 BOM) — 한 마운트 또는 전부."""
        import csv
        import io
        c = self._conn()
        try:
            q = "SELECT * FROM samples" + (" WHERE path=?" if path else "") + " ORDER BY path, ts"
            rows = c.execute(q, (path,) if path else ()).fetchall()
        finally:
            c.close()
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["time", "path", "latency_ms", "list_files_per_s", "list_entries", "write_MBps", "read_MBps",
                    "skipped", "error", "note", "trigger", "seconds"])
        for r in rows:
            w.writerow([time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(r["ts"])), r["path"],
                        "" if r["lat"] is None else "%.3f" % r["lat"], "" if r["ls"] is None else "%.1f" % r["ls"],
                        "" if r["ls_n"] is None else r["ls_n"], "" if r["wr"] is None else "%.1f" % r["wr"],
                        "" if r["rd"] is None else "%.1f" % r["rd"], r["skipped"] or "", r["error"] or "",
                        r["note"] or "", r["trig"] or "", "" if r["dur"] is None else r["dur"]])
        return ("\ufeff" + buf.getvalue()).encode("utf-8")

    # ---- 알림 ----
    def _down_state(self, path: str) -> Optional[dict]:
        c = self._conn()
        try:
            r = c.execute("SELECT down, since, at, reason FROM down_alerts WHERE path=?", (path,)).fetchone()
            return dict(r) if r else None
        finally:
            c.close()

    def _check_down(self, p: str, cfg: dict, now: float) -> None:
        """끊김·다시 연결됨(2.21.1) — 건너뛴 줄은 빼고 마지막 DOWN_AFTER 번이 모두 오류면 끊김, 마지막 한 번이 재지면 다시 연결됨.
        느림 판정(평균·기준)과는 따로 본다 — 끊긴 동안은 값이 없어 느림 판정이 아무것도 알리지 못했다."""
        c = self._conn()
        try:
            last = [dict(r) for r in c.execute(
                "SELECT ts, error FROM samples WHERE path=? AND skipped IS NULL ORDER BY ts DESC LIMIT ?", (p, DOWN_AFTER))]
            streak_from = None
            if last and last[0]["error"]:
                for r in c.execute("SELECT ts, error FROM samples WHERE path=? AND skipped IS NULL ORDER BY ts DESC "
                                   "LIMIT 500", (p,)):
                    if not r["error"]:
                        break
                    streak_from = r["ts"]
        finally:
            c.close()
        prev = self._down_state(p)
        was = bool(prev and prev["down"])
        event = None
        if not was and len(last) == DOWN_AFTER and all(r["error"] for r in last):
            event = "down"
        elif was and last and not last[0]["error"]:
            event = "up"
        if event is None:
            return
        reason = (last[0]["error"] or "")[:300] if event == "down" else (prev or {}).get("reason")
        since = streak_from if event == "down" else (prev or {}).get("since")
        with self._lock:
            c = self._conn()
            try:
                with c:
                    c.execute("INSERT OR REPLACE INTO down_alerts(path,down,since,at,reason) VALUES(?,?,?,?,?)",
                              (p, 1 if event == "down" else 0, since, now, reason))
            finally:
                c.close()
        if not (cfg.get("alert_down", True) and self._notify):
            return
        if event == "down":
            text = "%s 를 %d번 잇달아 재지 못했습니다(연결 끊김) — %s%s" % (
                p, DOWN_AFTER, reason, (" · %s 부터" % time.strftime("%Y-%m-%d %H:%M", time.localtime(since))) if since else "")
        else:
            text = "%s 가 다시 재집니다(연결됨)%s" % (
                p, (" — 끊겼던 시간 %s ~ %s" % (time.strftime("%m-%d %H:%M", time.localtime(since)),
                                            time.strftime("%m-%d %H:%M", time.localtime(now)))) if since else "")
        try:
            self._notify({"event": "mount_speed_" + event, "path": p, "since": since, "reason": reason, "text": text})
        except Exception as e:  # noqa: BLE001
            self._log("[mount-speed] 알림 실패: %s" % e)

    def _forget_removed(self) -> None:
        """잴 목록에서 빠진 경로의 알림 기록(끊김 · 느림)을 지운다(2.24.0) — 남아 있으면 빠졌다 다시 넣은 경로가 처음 재진
        순간 몇 주 전의 끊김을 이어받아 '다시 연결됨(끊겼던 시간 11-11 ~ 12-22)'을 거짓으로 알렸다(리뷰에서 실측)."""
        keep = set(self.targets())
        with self._lock:
            c = self._conn()
            try:
                with c:
                    for tb in ("down_alerts", "alerts"):
                        gone = [r[0] for r in c.execute("SELECT path FROM %s" % tb) if r[0] not in keep]
                        for g in gone:
                            c.execute("DELETE FROM %s WHERE path=?" % tb, (g,))
            finally:
                c.close()

    def _check_alerts(self, paths: List[str]) -> None:
        cfg = self.cfg()
        now = time.time()
        try:
            self._forget_removed()
            keep = set(self.targets())
            # 회차 도중에 잴 목록에서 뺀 경로는 판정하지 않는다 — 방금 지운 기록을 되살려 뺀 경로의 알림을 보냈다(리뷰)
            paths = [p for p in paths if p in keep]
        except Exception as e:  # noqa: BLE001 — 정리 실패가 판정을 막지 않게
            self._log("[mount-speed] 알림 기록 정리 오류: %s: %s" % (type(e).__name__, e))
        for p in paths:
            try:
                self._check_down(p, cfg, now)
            except Exception as e:  # noqa: BLE001 — 끊김 판정의 오류가 느림 판정을 막지 않게
                self._log("[mount-speed] 끊김 판정 오류: %s: %s" % (type(e).__name__, e))
            sm = self.mount_summary(p, now, cfg)
            c = self._conn()
            try:
                prev = c.execute("SELECT slow FROM alerts WHERE path=?", (p,)).fetchone()
                meas = [dict(r) for r in c.execute(
                    "SELECT * FROM samples WHERE path=? AND skipped IS NULL AND error IS NULL "
                    "ORDER BY ts DESC LIMIT 2", (p,))]
            finally:
                c.close()
            was = bool(prev and prev["slow"])
            # 판정할 수 있는 지표(7일 기준이 MIN_BASE 번 이상 · 그 측정에 값이 있음)만 본다. 하나도 없으면 느림도 회복도 아니다
            #  (예전에는 빈 목록의 not any([]) 가 참이라, 기준이 모자라면 여전히 느려도 '회복' 알림을 보냈다 — 2.21.0 리뷰)
            judg = [[k for k in METRICS if sm["metrics"][k]["n7"] >= MIN_BASE and r.get(k) is not None] for r in meas]
            two_slow = (len(meas) == 2 and sm["state"] == "slow" and all(
                any(self._is_slow(k, r.get(k), sm["metrics"][k]["avg7"], cfg) for k in ks)
                for r, ks in zip(meas, judg)))
            two_ok = (len(meas) == 2 and all(ks and not any(
                self._is_slow(k, r.get(k), sm["metrics"][k]["avg7"], cfg) for k in ks)
                for r, ks in zip(meas, judg)))
            event = None
            if two_slow and not was:
                event = "slow"
            elif was and two_ok:
                event = "recovered"
            if event is None:
                continue
            with self._lock:
                c = self._conn()
                try:
                    with c:
                        c.execute("INSERT OR REPLACE INTO alerts(path,slow,since,at) VALUES(?,?,?,?)",
                                  (p, 1 if event == "slow" else 0, sm["since"], now))
                finally:
                    c.close()
            if cfg["alert"] and self._notify:
                parts = []
                for k in (sm["slow"] if event == "slow" else ("lat", "ls", "wr", "rd")):
                    x = sm["metrics"][k]
                    if x["last"] is None:
                        continue
                    parts.append("%s %s %s(7일 평균 %s)" % ({"lat": "응답 지연", "ls": "목록 읽기", "wr": "쓰기",
                                                           "rd": "읽기"}[k], _fmt(x["last"], k), UNITS[k],
                                                          _fmt(x["avg7"], k)))
                try:
                    self._notify({"event": "mount_speed_" + event, "path": p, "slow": sm["slow"],
                                  "since": sm["since"], "text": ("%s 가 평소보다 느립니다 — " if event == "slow"
                                                                 else "%s 가 평소 속도로 돌아왔습니다 — ") % p
                                  + " · ".join(parts)})
                except Exception as e:  # noqa: BLE001
                    self._log("[mount-speed] 알림 실패: %s" % e)
