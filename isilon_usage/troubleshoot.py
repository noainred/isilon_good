"""트러블슈팅 — 실행 중인 스캔의 '어느 구간이 느린지'를 진단한다.

대시보드(serve) 에서 시작한 스캔은 서버 프로세스 안에서 스레드(`disc-*`)로 돌기
때문에, `sys._current_frames()` 로 **각 워커가 지금 어느 코드 구간**(디렉터리
읽기/파일 stat/용량 합산/DB 쓰기/유휴)에 있는지 분류할 수 있다(인프로세스 프로파일).

여기에 **처리량**(초당 디렉터리·파일), **하트비트**(진행 갱신 경과), **프론티어**
(대기 일감 추정), **DB/디스크** 상태를 합쳐 **병목 구간**과 **처방**을 낸다.
"""

import os
import sys
import threading
import time
import json

from . import db as dbmod
from . import manager as mgrmod
from . import monitor as monmod

# 워커 콜스택에 나타나는 함수 → 구간 분류(안쪽 프레임부터 먼저 매칭).
# 한계(정직하게): 파이썬 프레임만 보이므로 'stat/readdir' 는 시스템콜 중일 수도, 그 직후 GIL 을 다시
# 기다리는 중일 수도 있다. 공유 락(_dlock) 대기는 C 레벨이라 프레임에 안 보여 — 스캐너의 계측 락이
# 알려주는 '지금 기다리는 스레드' 집합으로 먼저 판정한다('lock'). 이 분류만으로 원인을 확정하지 않는다.
_STAT = {"_safe_stat", "_safe_stat_path"}                       # stat 시스템콜(NAS) 또는 직후 GIL 대기
_READDIR = {"_discover_one", "_fold_subtree"}                   # scandir 루프(NAS readdir) 또는 GIL 대기
_COMPUTE = {"_stat_chunk", "_process_chunk", "_dispatch_chunk", "_entry_bytes", "_local_accum",
            "_local_top", "_merge_counts", "_top_merge_into", "_age_bucket", "_size_bucket",
            "bump", "flush_files"}                              # 파일별 집계 계산(파이썬·GIL)
_DB = {"_flush_progress_locked", "_flush_progress", "_write_stats", "_checkpoint_locked",
       "_update_manager", "_check_guards", "_maybe_update_depth"}   # DB 쓰기/커밋/체크포인트
_CLAIM = {"_claim_batch"}                                       # 일감 가져오기
_IDLE = {"wait", "_discover_worker", "_help_chunks", "_wait_chunks"}   # 유휴/청크 대기

_CAT_LABEL = {
    "lock": "공유 락(_dlock) 대기 — 실측",
    "readdir": "디렉터리 읽기(scandir — NAS 호출 또는 직후 GIL 대기)",
    "stat": "파일 stat(NAS 호출 또는 직후 GIL 대기)",
    "compute": "파일별 집계 계산(파이썬·GIL)",
    "db": "DB 쓰기/커밋/체크포인트",
    "claim": "일감 가져오기",
    "idle": "유휴/청크 대기",
    "other": "기타",
}


def _classify(frame) -> str:
    """워커 프레임 체인에서 '현재 구간'을 분류한다(안쪽 프레임 우선)."""
    f = frame
    while f is not None:
        n = f.f_code.co_name
        if n in _STAT:
            return "stat"
        if n in _COMPUTE:
            return "compute"
        if n in _DB:
            return "db"
        if n in _CLAIM:
            return "claim"
        if n in _READDIR:
            return "readdir"
        if n in _IDLE:
            return "idle"
        f = f.f_back
    return "other"


_CATS = ("lock", "readdir", "stat", "compute", "db", "claim", "idle", "other")


def worker_snapshot(lock_waiting=None):
    """현재 스캔 워커(disc-*) 스레드들이 어느 구간에 있는지 스냅샷.

    lock_waiting: 스캐너 계측 락이 알려주는 '지금 _dlock 을 기다리는 스레드 ident' 집합 — 있으면
    프레임 추정보다 우선해 'lock' 으로 센다.
    """
    frames = sys._current_frames()
    cats = {k: 0 for k in _CATS}
    detail = []
    for t in threading.enumerate():
        if not t.name.startswith("disc-"):
            continue
        fr = frames.get(t.ident)
        if lock_waiting and t.ident in lock_waiting:
            cat = "lock"
        else:
            cat = _classify(fr) if fr is not None else "other"
        cats[cat] += 1
        detail.append({"name": t.name, "cat": cat, "label": _CAT_LABEL[cat],
                       "fn": (fr.f_code.co_name if fr is not None else "?")})
    cats["total"] = sum(v for v in cats.values())
    detail.sort(key=lambda d: d["name"])
    return cats, detail


def _row(conn):
    # SELECT * — 구버전 per-run DB 에 없는 컬럼(agg_rate 등)이 있어도 깨지지 않게
    # 있는 것만 dict 로 받는다(없으면 .get() 이 None).
    cur = conn.execute("SELECT * FROM scan_runs ORDER BY id LIMIT 1")
    r = cur.fetchone()
    return dict(r) if r is not None else None


def _max_id(conn) -> int:
    try:
        v = conn.execute("SELECT max(id) FROM directories").fetchone()[0]
        return int(v or 0)
    except Exception:
        return 0


def _size(path) -> int:
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def _disk_free(path) -> int:
    try:
        v = os.statvfs(path or ".")
        return v.f_bavail * v.f_frsize
    except OSError:
        return 0


def _cpu_times():
    """/proc/stat 의 (total, iowait) 누적 틱. iowait 비율 계산용."""
    try:
        with open("/proc/stat") as fh:
            parts = fh.readline().split()
        vals = [float(x) for x in parts[1:]]
        total = sum(vals)
        iowait = vals[4] if len(vals) > 4 else 0.0
        return total, iowait
    except OSError:
        return None, None


_PROBES = {}                 # path -> 아직 살아 있는(행 걸린) 프로브 스레드
_PROBES_LOCK = threading.Lock()


def _probe_nas_latency(path, timeout=3.0):
    """대상(NAS) 경로에서 메타데이터 응답 지연(ms)을 잰다 — 스레드+타임아웃으로
    행(hang) 걸려도 진단이 멈추지 않게 한다. 반환: (ms 또는 None, timed_out).

    NAS 가 멈추면 scandir 스레드는 D 상태로 영구히 남는다 — 진단은 요청마다 돌므로 경로당 1개만
    두고, 이전 프로브가 아직 살아 있으면 새로 만들지 않고 바로 '응답 없음'을 돌려준다(스레드 누적 방지)."""
    with _PROBES_LOCK:
        prev = _PROBES.get(path)
        if prev is not None and prev.is_alive():
            return None, True
    result = {"ms": None}

    def _probe():
        t0 = time.time()
        try:
            with os.scandir(path) as it:
                for i, _ in enumerate(it):
                    if i >= 32:           # 앞쪽 몇 개만 — 거대 디렉터리도 빠르게
                        break
            result["ms"] = (time.time() - t0) * 1000.0
        except OSError:
            result["ms"] = -1.0           # 접근 불가
    th = threading.Thread(target=_probe, daemon=True)
    with _PROBES_LOCK:
        _PROBES[path] = th
    th.start()
    th.join(timeout)
    if th.is_alive():
        return None, True                 # 타임아웃 — 응답 없음(행 의심). 스레드는 _PROBES 에 남겨 재사용 차단
    with _PROBES_LOCK:
        if _PROBES.get(path) is th:
            _PROBES.pop(path, None)
    return result["ms"], False


def _children_stats(pid: int):
    """pid 의 자식 프로세스(pscan 워커) 합산: (개수, CPU 누적초, RSS 바이트) — /proc 만 사용."""
    n = 0
    cpu = 0.0
    rss = 0
    try:
        tck = os.sysconf("SC_CLK_TCK")
        page = os.sysconf("SC_PAGE_SIZE")
    except (ValueError, OSError, AttributeError):
        return 0, 0.0, 0
    try:
        entries = os.listdir("/proc")
    except OSError:
        return 0, 0.0, 0
    for e in entries:
        if not e.isdigit():
            continue
        try:
            with open("/proc/%s/stat" % e) as fh:
                st = fh.read()
            rp = st.rfind(")")
            parts = st[rp + 2:].split()
            if int(parts[1]) != pid:          # ppid
                continue
            n += 1
            cpu += (float(parts[11]) + float(parts[12])) / tck   # utime+stime
            with open("/proc/%s/statm" % e) as fh:
                rss += int(fh.read().split()[1]) * page
        except (OSError, ValueError, IndexError):
            continue
    return n, cpu, rss


def _lvl_worse(a, b):
    order = {"ok": 0, "warn": 1, "bad": 2}
    return a if order.get(a, 0) >= order.get(b, 0) else b


def _build_resources(*, proc_cpu, sys_cpu, ncpu, load1, mem_percent, mem_avail,
                     swap_used, disk_free, nas_ms, nas_timeout, iowait_pct):
    """CPU·메모리·로컬디스크·NAS 자원별 상태(ok/warn/bad) + 한 줄 설명."""
    res = []

    # CPU — 이 앱은 GIL 때문에 한 프로세스가 최대 ~1코어. 프로세스 cpu% 가 핵심.
    if proc_cpu is None:
        res.append({"name": "CPU", "level": "ok", "value": "측정 불가",
                    "note": "프로세스 CPU 시간을 읽지 못함"})
    else:
        lvl = "bad" if proc_cpu >= 85 else ("warn" if proc_cpu >= 60 else "ok")
        note = ("스캐너가 1코어를 거의 포화 — GIL/CPU 바운드(스레드 늘려도 안 빨라짐)"
                if proc_cpu >= 85 else
                ("CPU 사용 높음" if proc_cpu >= 60 else "CPU 여유 — CPU 병목 아님"))
        res.append({"name": "CPU", "level": lvl,
                    "value": "프로세스 %.0f%% (1코어 기준) · 시스템 %.0f%% · load1 %.2f/%d코어"
                             % (proc_cpu, sys_cpu if sys_cpu is not None else 0, load1, ncpu),
                    "note": note})

    # 메모리
    avail_gb = mem_avail / (1024 ** 3)
    mlvl = "bad" if (mem_percent >= 92 or swap_used > 0 and mem_percent >= 85) else (
        "warn" if mem_percent >= 82 else "ok")
    res.append({"name": "메모리", "level": mlvl,
                "value": "%.1f%% 사용 · 여유 %.1f GB · 스왑 %s"
                         % (mem_percent, avail_gb, "사용중" if swap_used else "없음"),
                "note": ("메모리 부족/스왑 — OOM·스왑 지연 위험" if mlvl == "bad" else
                         ("메모리 사용 높음" if mlvl == "warn" else "메모리 여유 — 병목 아님"))})

    # 로컬 디스크(per-run DB 가 올라탄 디스크): 여유 + iowait
    free_gb = disk_free / (1024 ** 3)
    dlvl = "bad" if free_gb < 5 else ("warn" if (free_gb < 15 or (iowait_pct or 0) >= 30) else "ok")
    iotxt = ("· iowait %.0f%%" % iowait_pct) if iowait_pct is not None else ""
    res.append({"name": "로컬 디스크(DB)", "level": dlvl,
                "value": "여유 %.1f GB %s" % (free_gb, iotxt),
                "note": ("디스크 거의 참 — DB 쓰기 실패·프로세스 죽음 위험" if free_gb < 5 else
                         ("디스크 여유 부족 또는 I/O 대기 높음" if dlvl == "warn" else
                          "로컬 디스크 여유·I/O 한가 — 병목 아님"))})

    # NAS(대상 마운트) — 메타데이터 응답 지연
    if nas_timeout:
        res.append({"name": "NAS(대상)", "level": "bad", "value": "응답 없음(>3초)",
                    "note": "메타데이터 응답이 없음 — NAS 행(hang)·네트워크 문제 강력 의심"})
    elif nas_ms is None or nas_ms < 0:
        res.append({"name": "NAS(대상)", "level": "warn", "value": "프로브 실패",
                    "note": "대상 경로 접근 불가(권한/언마운트?)"})
    else:
        nlvl = "bad" if nas_ms >= 500 else ("warn" if nas_ms >= 100 else "ok")
        res.append({"name": "NAS(대상)", "level": nlvl,
                    "value": "메타데이터 응답 %.0f ms" % nas_ms,
                    "note": ("NAS 메타데이터 매우 느림 — readdir/stat 지연이 병목" if nlvl == "bad" else
                             ("NAS 응답 다소 느림" if nlvl == "warn" else "NAS 응답 빠름 — 병목 아님"))})

    # 자원 병목 종합: 가장 나쁜 자원
    worst = "ok"
    worst_name = None
    for r in res:
        if _lvl_worse(r["level"], worst) != worst:
            worst, worst_name = r["level"], r["name"]
        elif r["level"] == worst and worst != "ok" and worst_name is None:
            worst_name = r["name"]
    if worst == "ok":
        summary = ("✅ CPU·메모리·디스크·NAS 모두 여유 — 병목은 '자원 포화'가 아닙니다. "
                   "위 '구간 진단'(직렬화/락/구조)을 보세요.")
    else:
        summary = "주의 자원: %s — 아래 표에서 빨강/노랑 항목이 현재 제약입니다." % worst_name
    return res, {"level": worst, "name": worst_name, "summary": summary}


def _verdict(w, rate_dirs, rate_files, hb_age, pending, db_bytes, disk_free,
             *, phase=None, agg_done=0, agg_total=0, rate_agg=0,
             advance_age=None, lock=None, ckpt=None):
    """구간 분포 + 처리량 + 하트비트 + 프론티어로 병목 구간과 처방을 낸다.

    핵심: 파일 stat 이 돌아도(files/s>0) **디렉터리 완료가 안 되면(dirs/s≈0) 정체**다.
    대기 일감이 많은데 dirs/s≈0 이면 '정상'이 아니라 롱테일/직렬화로 판정한다.
    집계(sizing) 단계는 탐색 워커가 없어 속도/워커가 0이므로 **집계 진행률**로 판정한다.
    """
    total = w.get("total", 0) or 1
    idle = w.get("idle", 0) + w.get("claim", 0)
    nas = w.get("readdir", 0) + w.get("stat", 0) + w.get("fold", 0)
    db = w.get("db", 0)
    lockw = w.get("lock", 0)
    lock = lock or {}
    ckpt = ckpt or {}
    # '전진' 여부: 마지막 전진 시각이 있으면 그것으로, 없으면 표본 속도로 판단한다.
    # (디렉터리 완료/초는 하위가 파일뿐인 큰 디렉터리를 처리할 땐 진행돼도 0 — 그것만으로 정체 판정 금지)
    if advance_age is not None:
        advancing = advance_age < 30.0
    else:
        advancing = (rate_files >= 5 or rate_dirs >= 1)
    # '디렉터리 진행 정체' 임계값: 완료가 1/초 미만이고 대기가 1만 초과.
    STALL_DIRS, STALL_PENDING = 1.0, 10000
    recs = []

    # 0) 집계(상향식 용량 합산) 단계 — 탐색은 끝났고 워커가 없는 게 정상.
    if phase == "sizing":
        pct = (agg_done / agg_total * 100) if agg_total else 0
        agg_s = "%s/%s · %.0f/초" % (f"{agg_done:,}", f"{agg_total:,}", rate_agg or 0)
        if hb_age > 60 and (rate_agg or 0) < 1:
            return ("warn", "🟠 집계 단계 정체 의심 — %.0f%%" % pct,
                    "집계 %s 에서 %d초째 진행 갱신이 없습니다. 거대 하위를 가진 한 디렉터리에서 "
                    "오래 걸리거나 멈춘 것일 수 있습니다." % (agg_s, int(hb_age)),
                    ["'워커별 현재 경로'(집계 중 디렉터리) 확인",
                     "오래 지속되면 프로세스 상태 점검(strace/py-spy)"])
        return ("ok", "🟢 집계(용량 합산) 단계 — %.0f%%" % pct,
                "탐색 완료 후 디렉터리 용량을 상향식으로 합산 중입니다 · %s. 이 단계는 탐색 "
                "워커가 없어 위 '속도/워커'가 0인 게 정상입니다." % agg_s,
                ["집계는 보통 금방 끝납니다 — 끝나면 '완료'로 바뀝니다"])

    # 1) NAS 행(hang) — 진행 갱신이 60초+ 끊김
    if hb_age > 60 and nas > 0 and rate_dirs < 1 and rate_files < 5:
        recs = ["아래 '워커별 현재 경로'에서 멈춘 디렉터리 확인",
                "NAS/마운트·네트워크(NFS) 상태 점검 — 느린/행 걸린 경로 의심",
                "필요하면 재시작(프론티어가 DB에 있어 중단지점부터 재개)"]
        return ("danger", "🔴 NAS I/O 행(hang) 의심",
                "워커가 디렉터리 읽기/stat 구간에 있는데 진행 갱신이 %d초째 없습니다. "
                "NAS 응답 지연 또는 행(hang)으로 보입니다." % int(hb_age), recs)

    # 1b) 공유 락 대기 집중(실측) — 워커 절반 이상이 _dlock 을 기다린다.
    #     체크포인트가 읽기 때문에 busy 를 반복하거나 보유 시간이 길면 그 원인을 같이 적는다.
    if lockw >= max(2, total * 0.5):
        bs = int(ckpt.get("busy_streak") or 0)
        recs = ["락 보유자가 무엇을 하는지: 체크포인트 소요(ms)·busy·WAL 크기는 아래 '스캐너 실측'과 scan_log",
                "체크포인트 busy 가 이어지면 대시보드/트러블슈팅 자동 새로고침(긴 읽기)을 잠시 끄고 비교",
                "그래도 같으면 파일별 계산(GIL) 한계 — 워커를 늘려도 안 빨라짐"]
        return ("warn", "🟠 공유 락 대기 집중 — 워커 %d/%d (실측)" % (lockw, total),
                "워커 %d/%d 가 공유 락(_dlock)을 기다립니다. 보유 최대 %.2fs · 대기 최대 %.2fs · "
                "체크포인트 최근 %.0fms(busy 연속 %d회, WAL %.1fMB)." % (
                    lockw, total, float(lock.get("hold_max_s") or 0), float(lock.get("wait_max_s") or 0),
                    float(ckpt.get("last_ms") or 0), bs, float(ckpt.get("wal_mb") or 0)), recs)

    # 2) ★디렉터리 진행 정체 — 전진이 없는데 대기 일감이 많다(롱테일/직렬화/굶주림).
    #    파일 수가 늘고 있으면(큰 디렉터리 처리 중) 정체가 아니다 — 아래 2b.
    if rate_dirs < STALL_DIRS and pending > STALL_PENDING and advancing:
        return ("ok", "🟢 진행 중 — 큰 디렉터리 처리(디렉터리 완료/초 0 은 정상)",
                "파일 %.0f/초로 전진 중%s. 하위가 파일뿐인 큰 디렉터리를 처리할 땐 디렉터리 완료 수가 "
                "한동안 늘지 않습니다 · 대기 %s개." % (
                    rate_files,
                    (" (마지막 전진 %.0f초 전)" % advance_age) if advance_age is not None else "",
                    f"{pending:,}"),
                ["거대 평면 폴더는 유휴 워커가 파일 청크를 나눠 stat 합니다(NAS 지연형일 때 자동)"])
    if rate_dirs < STALL_DIRS and pending > STALL_PENDING:
        recs = ["▶ '대상 분석'으로 추천 fold-depth 를 구해 거대 트리를 묶기(즉효)",
                "원인은 단일 락+GIL 직렬화 — DB 엔진/저장형식 교체로는 해결 안 됨",
                "장기: 멀티프로세스 병렬(pscan)로 직렬화 자체를 제거 — 단 pscan 은 하드링크 중복 제거·"
                "파일시스템 경계(-x) 정책이 native 와 달라 결과가 다를 수 있음(정확성 필요 시 native)",
                "--min-free-gb / --db-max-gb 안전망 설정"]
        if idle >= total * 0.5:
            return ("warn", "🟠 디렉터리 진행 정체 — 굶주림(일감 못 빼감)",
                    "대기 %s개인데 워커 %d/%d 유휴 · 디렉터리 완료 %.1f/초. 단일 락+GIL "
                    "직렬화로 일감을 못 빼갑니다." % (
                        f"{pending:,}", idle, total, rate_dirs), recs)
        if db >= max(1, total * 0.4):
            return ("warn", "🟠 디렉터리 진행 정체 — DB 커밋 집중",
                    "대기 %s개 · 디렉터리 완료 %.1f/초인데 워커 %d/%d가 DB 쓰기 구간. "
                    "커밋 직렬화가 발목을 잡습니다." % (
                        f"{pending:,}", rate_dirs, db, total), recs)
        return ("warn", "🟠 디렉터리 진행 정체 — 롱테일(거대 디렉터리)",
                "파일 stat 은 도는데(%.0f 파일/초) 디렉터리 완료가 %.1f/초로 정체 · 대기 "
                "%s개. 소수 거대 디렉터리를 워커가 직렬로 훑는 중입니다." % (
                    rate_files, rate_dirs, f"{pending:,}"), recs)

    # 3) 롱테일(거의 끝남) — 대기 적음 + 유휴
    if idle >= total * 0.5 and pending < STALL_PENDING:
        recs = ["거의 끝났습니다 — 남은 소수 디렉터리 처리 대기",
                "특정 거대 폴더 때문이면 '워커별 현재 경로'에서 확인"]
        return ("info", "🟡 롱테일(거의 끝남)",
                "일감이 거의 없어(pending≈%s) 워커 대부분이 유휴입니다. 남은 소수를 "
                "처리 중입니다." % f"{pending:,}", recs)

    # 4) DB 바운드 — 진행은 되는데 DB 구간에 몰림
    if db >= max(1, total * 0.5) and rate_dirs >= STALL_DIRS:
        recs = ["DB 커밋이 잦음 — fold-depth 로 행 수/커밋량 축소",
                "per-run DB를 더 빠른 로컬 디스크(SSD)로"]
        return ("warn", "🟠 DB 쓰기/커밋 구간 집중",
                "워커 %d/%d개가 DB 쓰기/커밋 구간에 있습니다. 커밋이 병목일 수 있습니다." % (
                    db, total), recs)

    # 5) 파일 stat 바운드(정상) — 디렉터리도 실제로 진행될 때만 '정상'
    if (w.get("stat", 0) >= max(1, w.get("readdir", 0))
            and rate_files > 0 and rate_dirs >= STALL_DIRS):
        recs = ["정상 측정 중 — 파일 stat 가 주 작업",
                "더 빠르게: 거대 폴더는 '대상 분석'으로 깊이 확인 후 fold-depth"]
        return ("ok", "🟢 파일 stat 바운드(정상 측정 중)",
                "NAS 파일 용량을 측정 중입니다 · 처리량 약 %.0f 파일/초, %.1f 디렉터리/초." % (
                    rate_files, rate_dirs), recs)

    # 6) 디렉터리 읽기 — 실제로 진행될 때만 '정상'
    if w.get("readdir", 0) > 0 and rate_dirs >= 0.5:
        return ("ok", "🟢 디렉터리 읽기 중(정상)",
                "NAS readdir(디렉터리 나열) 중 · 약 %.1f 디렉터리/초." % rate_dirs,
                ["깊고 넓은 트리 — '대상 분석'으로 깊이 구조 확인 권장"])

    # 7) 진행이 매우 느림(대기 적은데도 느림)
    if rate_dirs < 0.5 and rate_files < 1 and hb_age > 30:
        return ("warn", "🟠 진행이 매우 느림",
                "처리량이 거의 0이고 하트비트가 %d초째입니다. 아래 구간/경로를 확인하세요." % int(hb_age),
                ["'워커별 현재 경로'와 '구간 분포'를 확인"])

    return ("ok", "🟢 진행 중",
            "처리량 약 %.1f 디렉터리/초, %.0f 파일/초." % (rate_dirs, rate_files), [])


def diagnose(controller, *, sample_sec: float = 1.2) -> dict:
    """실행 중인 스캔을 진단한다(약 sample_sec 동안 처리량을 측정)."""
    data_dir = controller.data_dir
    mpath = mgrmod.manager_db_path(data_dir)
    if not os.path.exists(mpath):
        return {"ok": False, "error": "관리 DB가 없습니다."}
    mconn = dbmod.connect(mpath)
    try:
        sid = mgrmod.pick_default_scan(mconn)
        scan = mgrmod.get_scan(mconn, sid) if sid else None
    finally:
        mconn.close()
    if not scan:
        return {"ok": True, "running": False, "msg": "실행 중인 스캔이 없습니다."}
    db_path = scan["db_path"]
    if not db_path or not os.path.exists(db_path):
        return {"ok": True, "running": False, "msg": "per-run DB 준비 중입니다."}

    pid = os.getpid()                 # serve 모드: 스캔은 이 프로세스의 스레드
    sample = max(0.2, float(sample_sec))
    conn = dbmod.connect(db_path)
    # 실행 중 Scanner 의 실측 스냅샷(계측 락·체크포인트·마지막 전진) — threads 엔진일 때만 있다
    scanner = None
    engine = None
    try:
        scanner = controller.live_scanner(sid) if hasattr(controller, "live_scanner") else None
        engine = controller.scan_engine(sid) if hasattr(controller, "scan_engine") else None
    except Exception:  # noqa: BLE001
        scanner = None
    snap = {}
    if scanner is not None:
        try:
            snap = scanner.diag_snapshot()
        except Exception:  # noqa: BLE001
            snap = {}
    try:
        r1 = _row(conn)
        if r1 is None:
            return {"ok": True, "running": False, "msg": "스캔 행이 아직 없습니다."}
        total_known = _max_id(conn)
        # 워커 구간은 표본 창 안에서 3번 찍어 합산(한 순간의 우연을 줄인다)
        workers, detail = worker_snapshot(snap.get("lock_waiting_idents"))
        # ── 자원 샘플(같은 창에서): 프로세스 CPU·시스템 iowait·메모리·NAS 지연·자식 프로세스 ──
        cpu_s1 = monmod._proc_cputime_seconds(pid)
        cpu_t1, io_t1 = _cpu_times()
        ch_n1, ch_cpu1, ch_rss1 = _children_stats(pid)
        memsamp = monmod.collect(pid)
        nas_root = r1.get("current_dir") or r1["root_path"]
        nas_ms, nas_timeout = _probe_nas_latency(nas_root, timeout=3.0)
        for _i in range(2):
            time.sleep(sample / 3.0)
            w2, _d2 = worker_snapshot(
                scanner.diag_snapshot().get("lock_waiting_idents") if scanner is not None else None)
            for k in _CATS:
                workers[k] = workers.get(k, 0) + w2.get(k, 0)
            workers["total"] = workers.get("total", 0) + w2.get("total", 0)
        time.sleep(sample / 3.0)
        r2 = _row(conn) or r1
        cpu_s2 = monmod._proc_cputime_seconds(pid)
        cpu_t2, io_t2 = _cpu_times()
        ch_n2, ch_cpu2, ch_rss2 = _children_stats(pid)
    finally:
        conn.close()
    if scanner is not None:
        try:
            snap = scanner.diag_snapshot()   # 표본 끝 시점 값으로 갱신
        except Exception:  # noqa: BLE001
            pass
    snap.pop("lock_waiting_idents", None)   # JSON 직렬화 불가(set) — 분류에만 쓴다

    now = time.time()
    rate_dirs = max(0, (r2["discovered_dirs"] or 0) - (r1["discovered_dirs"] or 0)) / sample
    rate_files = max(0, (r2["total_files"] or 0) - (r1["total_files"] or 0)) / sample
    hb_age = max(0.0, now - (r2["updated_at"] or now))
    # 마지막 '전진'(파일/디렉터리 수가 실제로 는 시각) — 진행 갱신(하트비트)과 구분한다.
    adv = snap.get("advanced_at") or 0.0
    try:
        adv = max(float(adv), float(r2.get("advanced_at") or 0.0))
    except (TypeError, ValueError, KeyError, IndexError):
        pass
    advance_age = (max(0.0, now - adv) if adv else None)
    discovered = r2["discovered_dirs"] or 0
    pending_est = max(0, total_known - discovered - (r2["active_workers"] or 0))

    # ── 집계(sizing) 진행률: processed_dirs(집계 완료) / total_dirs ──
    phase = r2.get("phase")
    agg_done = r2.get("processed_dirs") or 0
    agg_total = (r2.get("total_dirs") or 0) or discovered
    agg_pct = (agg_done / agg_total * 100.0) if agg_total else 0.0
    rate_agg = max(0, agg_done - (r1.get("processed_dirs") or 0)) / sample
    # 스캐너 자체 측정(scan_runs.agg_rate)이 있으면 우선한다 — 1.2초 표본이 일괄
    # UPDATE 윈도우 커밋 사이에 걸리면 진행 중인데도 0/초(정체 오인)로 보인다.
    try:
        rate_agg = max(rate_agg, float(r2.get("agg_rate") or 0.0))
    except (TypeError, ValueError):
        pass

    db_bytes = _size(db_path)
    wal_bytes = _size(db_path + "-wal")
    disk_free = _disk_free(os.path.dirname(db_path))

    # ── 자원별(CPU/메모리/디스크/NAS) 병목 점검 ──
    ncpu = os.cpu_count() or 1
    proc_cpu = None
    if cpu_s1 is not None and cpu_s2 is not None:
        proc_cpu = max(0.0, (cpu_s2 - cpu_s1) / sample * 100.0)   # 1코어 기준 %
    sys_cpu = memsamp.cpu_percent if memsamp else None
    iowait_pct = None
    if None not in (cpu_t1, cpu_t2, io_t1, io_t2) and (cpu_t2 - cpu_t1) > 0:
        iowait_pct = max(0.0, min(100.0, (io_t2 - io_t1) / (cpu_t2 - cpu_t1) * 100.0))
    resources, resource_bottleneck = _build_resources(
        proc_cpu=proc_cpu, sys_cpu=sys_cpu, ncpu=ncpu,
        load1=(memsamp.load1 if memsamp else 0.0),
        mem_percent=(memsamp.mem_percent if memsamp else 0.0),
        mem_avail=((memsamp.mem_total - memsamp.mem_used) if memsamp else 0),
        swap_used=(memsamp.swap_used if memsamp else 0),
        disk_free=disk_free, nas_ms=nas_ms, nas_timeout=nas_timeout, iowait_pct=iowait_pct)
    # 자식 프로세스(pscan 워커) 부하 — 부모만 보면 pscan 은 한가해 보인다
    children = None
    if ch_n2 or ch_n1:
        ch_cpu = max(0.0, (ch_cpu2 - ch_cpu1) / sample * 100.0)
        children = {"count": ch_n2, "cpu_pct": round(ch_cpu, 1), "rss": ch_rss2, "engine": engine}
        resources.append({
            "name": "자식 프로세스(pscan 워커)", "level": "ok",
            "value": "%d개 · CPU %.0f%% (1코어 기준 합) · RSS %.1f GB" % (ch_n2, ch_cpu, ch_rss2 / 1e9),
            "note": "멀티프로세스 엔진의 실제 부하는 여기 — 부모 프로세스 CPU 만 보면 안 됨"})

    level, title, desc, recs = _verdict(
        workers, rate_dirs, rate_files, hb_age, pending_est, db_bytes, disk_free,
        phase=phase, agg_done=agg_done, agg_total=agg_total, rate_agg=rate_agg,
        advance_age=advance_age, lock=snap.get("lock"), ckpt=snap.get("checkpoint"))

    # 워커별 현재 경로(병렬 표시용 JSON) 파싱
    worker_dirs = []
    try:
        worker_dirs = json.loads(r2.get("worker_dirs") or "[]")
    except Exception:
        worker_dirs = []

    return {
        "ok": True, "running": (r2["status"] in ("discovering", "sizing", "running")),
        "root_path": r2["root_path"], "status": r2["status"], "phase": r2["phase"],
        "workers": workers, "worker_detail": detail,
        "rate_dirs": rate_dirs, "rate_files": rate_files,
        "heartbeat_age": hb_age, "sample_sec": sample,
        "discovered": discovered, "total_known": total_known, "pending_est": pending_est,
        "aggregating": (phase == "sizing"), "agg_done": agg_done, "agg_total": agg_total,
        "agg_pct": agg_pct, "rate_agg": rate_agg,
        "active_workers": r2.get("active_workers") or 0, "configured_workers": r2.get("workers") or 0,
        "db_bytes": db_bytes, "wal_bytes": wal_bytes, "disk_free": disk_free,
        "current_dir": r2.get("current_dir"), "worker_dirs": worker_dirs,
        "advance_age": advance_age, "engine": engine, "children": children,
        "scanner": snap,       # lock(대기/보유 실측)·checkpoint(소요/busy/WAL)·sharing·worker_errors
        "verdict": {"level": level, "title": title, "desc": desc},
        "recommendations": recs,
        "resources": resources, "resource_bottleneck": resource_bottleneck,
    }


# ─────────────────────────────────────────────────────────────────────────
# 진단 이력(History) — OK 가 아닌 진단을 자동 저장하고 조회한다.
# data-dir 의 troubleshoot_history.json (배열)에 누적. 같은 문제가 반복되면
# 새 줄을 쌓지 않고 '횟수+최근시각'을 갱신(merge_window 안)해 노이즈를 막는다.
# ─────────────────────────────────────────────────────────────────────────

# OK 가 아닌(=이력에 남길) 등급. 'info'(롱테일=거의 끝남)와 'na'(측정불가)는 제외.
_PROBLEM_VERDICT = {"warn", "danger", "bad"}
_PROBLEM_RES = {"warn", "bad"}


def _history_path(data_dir):
    return os.path.join(data_dir, "troubleshoot_history.json")


def is_problem(result) -> bool:
    """진단 결과가 '이력에 남길 문제'인지(OK 이외).

    ⚠ CPU(빨강=GIL 1코어 포화)는 이 스캐너가 **일할 때의 정상 상태**라 문제로 치지
    않는다(그렇게 하면 정상 작동 중에도 매번 기록돼 이력이 도배된다). 판정이
    warn/danger 이거나, **CPU 외** 자원(메모리·디스크·NAS)이 'bad' 일 때만 문제다.
    """
    if not result or not result.get("ok") or not result.get("running"):
        return False
    if (result.get("verdict") or {}).get("level") in _PROBLEM_VERDICT:
        return True
    for r in result.get("resources", []):
        if r.get("name") != "CPU" and r.get("level") == "bad":
            return True
    return False


def _signature(result) -> str:
    """같은 문제 묶기용 시그니처(판정 제목 + 자원 병목 + 나쁜 자원 집합)."""
    v = (result.get("verdict") or {}).get("title", "")
    rb = result.get("resource_bottleneck") or {}
    bad = ",".join(sorted(
        "%s:%s" % (r.get("name"), r.get("level"))
        for r in result.get("resources", []) if r.get("level") in _PROBLEM_RES))
    return "%s|%s:%s|%s" % (v, rb.get("name", ""), rb.get("level", ""), bad)


def _compact(result) -> dict:
    return {
        "verdict": result.get("verdict"),
        "resource_bottleneck": result.get("resource_bottleneck"),
        "bad_resources": [
            {"name": r["name"], "level": r["level"], "value": r["value"], "note": r["note"]}
            for r in result.get("resources", []) if r.get("level") in _PROBLEM_RES],
        "rate_dirs": result.get("rate_dirs"), "rate_files": result.get("rate_files"),
        "heartbeat_age": result.get("heartbeat_age"), "pending_est": result.get("pending_est"),
        "root_path": result.get("root_path"), "status": result.get("status"),
        "phase": result.get("phase"),
    }


def _load_events(data_dir):
    try:
        with open(_history_path(data_dir), "r", encoding="utf-8") as fh:
            return (json.load(fh) or {}).get("events", [])
    except (OSError, ValueError):
        return []


def load_history(data_dir, limit: int = 200):
    """저장된 진단 이력을 최신순으로 반환."""
    events = sorted(_load_events(data_dir), key=lambda e: e.get("ts", 0), reverse=True)
    return events[:limit] if limit else events


def record_if_problem(data_dir, result, *, merge_window: float = 600.0, keep: int = 500) -> bool:
    """OK 가 아니면 이력에 저장한다(같은 문제는 merge_window 안에서 횟수만 증가)."""
    if not is_problem(result):
        return False
    events = _load_events(data_dir)
    now = time.time()
    sig = _signature(result)
    tstr = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now))
    comp = _compact(result)
    last = events[-1] if events else None
    if last and last.get("sig") == sig and (now - last.get("ts", 0)) < merge_window:
        last.update(comp)
        last["ts"] = now
        last["last_seen"] = tstr
        last["count"] = int(last.get("count", 1)) + 1
    else:
        ev = {"sig": sig, "ts": now, "first_seen": tstr, "last_seen": tstr, "count": 1}
        ev.update(comp)
        events.append(ev)
    if len(events) > keep:
        events = events[-keep:]
    try:
        with open(_history_path(data_dir), "w", encoding="utf-8") as fh:
            json.dump({"events": events}, fh, ensure_ascii=False)
    except OSError:
        return False
    return True


def clear_history(data_dir) -> dict:
    try:
        os.remove(_history_path(data_dir))
    except OSError:
        pass
    return {"ok": True}


# ─────────────────────────────────────────────────────────────────────────
# 처리량 표본(24시간) — 전용 DB(<data-dir>/metrics.db)에 저장한다.
# 서버 백그라운드 샘플러가 주기적으로 기록하므로 대시보드가 닫혀 있어도 쌓이며,
# 차트의 긴 구간(1시간/24시간)에서 읽는다. 관리 DB의 미러된 진행값으로 rate를
# 계산해 per-run DB와 락 경합이 없고, 시간 인덱스로 윈도우 조회/정리가 빠르다.
# ─────────────────────────────────────────────────────────────────────────

def metrics_db_path(data_dir):
    return os.path.join(data_dir, "metrics.db")


def _metrics_conn(data_dir):
    conn = dbmod.connect(metrics_db_path(data_dir))
    conn.execute(
        "CREATE TABLE IF NOT EXISTS rate_samples ("
        "  id INTEGER PRIMARY KEY AUTOINCREMENT,"
        "  ts REAL NOT NULL, rd REAL, rf REAL, rb REAL, scan_id INTEGER)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_rate_ts ON rate_samples(ts)")
    # 기존 DB(rb 컬럼 없던 버전) 마이그레이션
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(rate_samples)")}
    if "rb" not in cols:
        conn.execute("ALTER TABLE rate_samples ADD COLUMN rb REAL")
    return conn


def latest_progress(data_dir):
    """관리 DB에서 최신/진행중 스캔의 진행값(rate 계산용)을 읽는다."""
    mpath = mgrmod.manager_db_path(data_dir)
    if not os.path.exists(mpath):
        return None
    conn = dbmod.connect(mpath)
    try:
        sid = mgrmod.pick_default_scan(conn)
        row = mgrmod.get_scan(conn, sid) if sid is not None else None
    except Exception:
        return None
    finally:
        conn.close()
    if not row:
        return None
    return {"scan_id": sid, "discovered": row["discovered_dirs"] or 0,
            "files": row["total_files"] or 0, "bytes": row["scanned_bytes"] or 0,
            "processed": row["processed_dirs"] or 0, "phase": row["phase"],
            "status": row["status"]}


def recent_rate(data_dir, scan_id, seconds=3600):
    """이 스캔의 최근 seconds 초 평균 처리 속도(파일/초·바이트/초)와 표본이 덮는 시간(초) — '느려짐' 판정용.
    표본이 없으면 None. 표본은 서버가 10초마다 남긴다(metrics.db)."""
    if not os.path.exists(metrics_db_path(data_dir)):
        return None
    try:
        conn = _metrics_conn(data_dir)
        try:
            r = conn.execute("SELECT COUNT(*) AS n, AVG(rf) AS f, AVG(rb) AS b, MIN(ts) AS t0, MAX(ts) AS t1 "
                             "FROM rate_samples WHERE scan_id=? AND ts >= ?",
                             (int(scan_id), time.time() - max(60, int(seconds)))).fetchone()
        finally:
            conn.close()
    except Exception:  # noqa: BLE001
        return None
    if not r or not r["n"]:
        return None
    return {"files_per_sec": float(r["f"] or 0), "bytes_per_sec": float(r["b"] or 0),
            "covered_secs": float((r["t1"] or 0) - (r["t0"] or 0)), "samples": int(r["n"]),
            "last_ts": float(r["t1"] or 0)}


def slow_info(data_dir, root: dict, *, window=3600, ratio=0.2, min_active=2 * 3600,
              sample_every=10, now=None) -> dict:
    """진행 중 스캔의 최근 1시간 속도를 그 스캔 평균과 견준다 — 평균의 20% 미만이면 slow(화면 '느려졌습니다').
    판정에 필요한 기록이 모자라면 slow=False 와 사유 없음. 평균 = 파일 수 / 활성 시간(일시정지 제외).

    파일 수가 꾸준히 늘어나는 구간만 판정한다 — 일반 스캔은 폴더 찾기 단계에서만 파일을 세고 용량 집계 단계에선
    늘지 않아, 그때 견주면 정상인데도 '평균의 1% 미만'이 된다(1.99.52 리뷰). pscan 은 끝까지 파일 기준으로 센다.
    표본도 최근 것(마지막 표본 2분 이내)이고 창의 30% 이상 있어야 한다 — 동시에 도는 다른 스캔이 표본을 가져가면
    이 스캔의 표본은 멈추므로, 오래된 표본으로 지금을 판정하지 않는다."""
    out = {"recent_files_per_sec": None, "avg_files_per_sec": None, "recent_hour_files": None, "slow": False}
    try:
        act = float(root.get("active_elapsed") or 0)
        files = float(root.get("total_files") or 0)
    except (TypeError, ValueError):
        return out
    if act <= 0 or root.get("status") not in ("discovering", "sizing"):
        return out
    counting = (root.get("backend") == "pscan"
                or (root.get("status") == "discovering" and root.get("phase") in (None, "", "discovering")))
    if not counting:
        return out
    avg = files / act
    rr = recent_rate(data_dir, root.get("scan_id"), window)
    out["avg_files_per_sec"] = avg
    now = time.time() if now is None else now
    if not rr or rr.get("last_ts", 0) < now - 120:
        return out
    out["recent_files_per_sec"] = rr["files_per_sec"]
    out["recent_hour_files"] = int(rr["files_per_sec"] * min(window, max(rr["covered_secs"], 0)))
    enough = rr["covered_secs"] >= window * 0.5 and rr["samples"] >= 0.3 * window / max(1, sample_every)
    if act >= min_active and enough and avg > 0:
        out["slow_ratio"] = rr["files_per_sec"] / avg
        out["slow"] = out["slow_ratio"] < ratio
    return out


def append_rate_sample(data_dir, t, rd, rf, rb=0, scan_id=None):
    try:
        conn = _metrics_conn(data_dir)
        try:
            conn.execute(
                "INSERT INTO rate_samples(ts, rd, rf, rb, scan_id) VALUES(?,?,?,?,?)",
                (round(t, 1), round(rd, 1), round(rf, 1), round(rb, 1), scan_id))
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass


def load_rate_samples(data_dir, seconds=86400, max_points=600):
    """최근 seconds초 표본을 반환(많으면 max_points로 균등 다운샘플)."""
    if not os.path.exists(metrics_db_path(data_dir)):
        return []
    cut = time.time() - max(1, seconds)
    try:
        conn = _metrics_conn(data_dir)
        try:
            rows = conn.execute(
                "SELECT ts, rd, rf, rb FROM rate_samples WHERE ts >= ? ORDER BY ts",
                (cut,)).fetchall()
        finally:
            conn.close()
    except Exception:
        return []
    out = [{"t": r["ts"], "rd": r["rd"], "rf": r["rf"], "rb": r["rb"] or 0} for r in rows]
    if max_points and len(out) > max_points:
        step = len(out) / float(max_points)
        out = [out[int(i * step)] for i in range(max_points)]
    return out


def throughput_buckets(data_dir, bucket_sec, max_buckets=60):
    """표본 rate 를 bucket_sec 단위로 적분해 '버킷별 처리량'을 낸다.

    각 표본의 rate × (직전 표본과의 시간차) = 그 구간 처리량(정확값). 이를 버킷에
    합산한다. 반환: [{t(버킷 시작 epoch), bytes, files, dirs}] (최근 max_buckets 개).
    """
    if not os.path.exists(metrics_db_path(data_dir)):
        return []
    span = bucket_sec * (max_buckets + 1)
    cut = time.time() - span
    try:
        conn = _metrics_conn(data_dir)
        try:
            rows = conn.execute(
                "SELECT ts, rd, rf, rb, scan_id FROM rate_samples WHERE ts >= ? ORDER BY ts",
                (cut,)).fetchall()
        finally:
            conn.close()
    except Exception:
        return []
    buckets = {}
    # 직전 표본은 '같은 스캔'의 것으로만 — 예전엔 다른 스캔의 표본과의 시간차를 곱해, 연달아 돈 짧은 스캔이 실제의 2.5배로
    # 집계됐다(32회차 점검: 40만 파일 스캔이 101만). 동시에 도는 스캔도 각자 구간으로 적분한다.
    prev_by_scan: dict = {}
    for r in rows:
        ts = r["ts"]
        sk = r["scan_id"]
        prev_ts = prev_by_scan.get(sk)
        prev_by_scan[sk] = ts
        if prev_ts is not None:
            dt = ts - prev_ts
            if 0 < dt <= 60:                # 60초 넘는 공백(폴링/스캔 중단)은 적분 제외
                bk = int(ts // bucket_sec) * bucket_sec
                acc = buckets.setdefault(bk, [0.0, 0.0, 0.0])
                acc[0] += (r["rb"] or 0) * dt
                acc[1] += (r["rf"] or 0) * dt
                acc[2] += (r["rd"] or 0) * dt
    out = [{"t": bk, "bytes": v[0], "files": v[1], "dirs": v[2]}
           for bk, v in sorted(buckets.items())]
    return out[-max_buckets:]


def trim_rate_samples(data_dir, keep_seconds=86400):
    """24시간(기본) 초과 표본 삭제."""
    if not os.path.exists(metrics_db_path(data_dir)):
        return
    cut = time.time() - keep_seconds
    try:
        conn = _metrics_conn(data_dir)
        try:
            conn.execute("DELETE FROM rate_samples WHERE ts < ?", (cut,))
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass


def clear_rate_samples(data_dir):
    try:
        conn = _metrics_conn(data_dir)
        try:
            conn.execute("DELETE FROM rate_samples")
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass
    return {"ok": True}
