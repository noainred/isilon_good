"""관리(매니저) DB — 여러 번의 스캔을 카탈로그로 묶어 전체 용량을 관리한다.

구조:
  <data-dir>/
    manager.db            ← 이 모듈이 다루는 관리 DB (모든 스캔의 요약 카탈로그)
    scans/
      scan_<시각>_<경로>.db   ← 실행마다 만들어지는 per-run DB(상세 데이터)

per-run DB 에는 그 스캔의 상세(디렉터리별 집계, 자원 시계열)가 들어가고,
manager.db 에는 각 스캔의 "요약 한 줄"이 들어가 전체를 한눈에 관리한다.
스캐너가 진행하면서 manager.db 의 해당 행을 주기적으로 갱신한다.
"""

from typing import Dict, Optional

import json
import os
import re
import secrets
import shutil
import socket
import sys
import threading
import time

from . import db as dbmod


# 모든 영속 데이터/설정의 기본 위치 — 절대경로로 고정해 '실행 위치'나 '코드 업그레이드'
# 와 무관하게 항상 같은 곳에 저장한다(업그레이드 시 설정 유실 방지). --data-dir 로 변경 가능.
DEFAULT_DATA_DIR = "/data/isilon_usage"
MANAGER_DB_NAME = "manager.db"
SCANS_SUBDIR = "scans"

# 레거시(이전 기본/예시) data-dir — 기본 위치로 설정을 1회 이관해 업그레이드 보존.
LEGACY_DATA_DIRS = (
    "/var/lib/isilon_usage", "/var/lib/isilon_portal",
    "isilon_data", "isilon_portal_data",
)
# 이관 대상은 '설정'만(스캔/복제 DB 는 재생성 가능하므로 옮기지 않는다).
MIGRATE_CONFIG_FILES = ("settings.json", "portal_nodes.json")


MANAGER_SCHEMA = """
CREATE TABLE IF NOT EXISTS scans (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    db_path         TEXT    NOT NULL,
    db_filename     TEXT    NOT NULL,
    root_path       TEXT    NOT NULL,
    hostname        TEXT,
    backend         TEXT,
    size_mode       TEXT,
    status          TEXT    NOT NULL DEFAULT 'discovering',
    phase           TEXT    NOT NULL DEFAULT 'discovering',
    started_at      REAL,
    updated_at      REAL,
    finished_at     REAL,
    discovered_dirs INTEGER NOT NULL DEFAULT 0,
    total_dirs      INTEGER NOT NULL DEFAULT 0,
    processed_dirs  INTEGER NOT NULL DEFAULT 0,
    total_files     INTEGER NOT NULL DEFAULT 0,
    error_dirs      INTEGER NOT NULL DEFAULT 0,
    scanned_bytes   INTEGER NOT NULL DEFAULT 0,
    fs_total_bytes  INTEGER NOT NULL DEFAULT 0,
    fs_used_bytes   INTEGER NOT NULL DEFAULT 0,
    fs_free_bytes   INTEGER NOT NULL DEFAULT 0,
    current_dir     TEXT,
    app_version     TEXT,
    note            TEXT,
    error           TEXT
);
CREATE INDEX IF NOT EXISTS idx_scans_root ON scans(root_path, id);
CREATE INDEX IF NOT EXISTS idx_scans_status ON scans(status);
"""


# ---------------------------------------------------------------- 경로 헬퍼

def manager_db_path(data_dir: str) -> str:
    return os.path.join(data_dir, MANAGER_DB_NAME)


def scans_dir(data_dir: str) -> str:
    return os.path.join(data_dir, SCANS_SUBDIR)


def migrate_legacy_config(data_dir: str) -> None:
    """업그레이드로 설정이 사라지지 않도록, 기본 data-dir 로 레거시 설정을 1회 복사한다.

    - 기본(canonical) data-dir 일 때만 동작한다(사용자가 직접 지정한 경로는 건드리지 않음).
    - 새 위치에 그 설정이 아직 없을 때만 레거시에서 복사한다(비파괴: 원본은 남긴다).
    - 베스트에포트 — 어떤 오류도 기동을 막지 않는다.
    """
    try:
        target = os.path.abspath(data_dir)
        if target != os.path.abspath(DEFAULT_DATA_DIR):
            return
        os.makedirs(target, exist_ok=True)
        for fname in MIGRATE_CONFIG_FILES:
            dst = os.path.join(target, fname)
            if os.path.exists(dst):
                continue
            for legacy in LEGACY_DATA_DIRS:
                src_dir = os.path.abspath(legacy)
                if src_dir == target:
                    continue
                src = os.path.join(src_dir, fname)
                if os.path.exists(src):
                    shutil.copy2(src, dst)
                    sys.stderr.write(
                        "[isilon_usage] 설정 이관(업그레이드 보존): %s -> %s\n" % (src, dst)
                    )
                    break
    except OSError:
        pass


def init_manager(data_dir: str) -> str:
    """data-dir 레이아웃과 manager.db 를 준비하고 manager.db 경로를 반환."""
    from . import SCHEMA_VERSION

    os.makedirs(scans_dir(data_dir), exist_ok=True)
    mpath = manager_db_path(data_dir)
    conn = dbmod.connect(mpath)
    try:
        conn.executescript(MANAGER_SCHEMA)
        dbmod.ensure_column(conn, "scans", "app_version", "TEXT")
        dbmod.ensure_column(conn, "scans", "partial_agg_at", "REAL")   # 멈춘 자료 부분 집계 시각
        # 시작 옵션(재개 때 그대로 복원 — 다르면 재개분이 다른 마운트로 넘어가거나 fold 깊이 체계가 어긋남)
        dbmod.ensure_column(conn, "scans", "opt_one_fs", "INTEGER")
        dbmod.ensure_column(conn, "scans", "opt_fold_depth", "INTEGER")
        dbmod.ensure_column(conn, "scans", "opt_max_depth", "INTEGER")
        # 제외 디렉터리 규칙(JSON 목록)·제외한 수 — 재개가 같은 규칙으로 이어 가고, 화면이 '제외 N개'를 알린다
        dbmod.ensure_column(conn, "scans", "opt_exclude", "TEXT")
        # 분산 마운트(2.0.0): 이 스캔에 쓰기로 한 마운트 목록(JSON — 재개도 같은 목록)과 마운트별 처리량(JSON)
        dbmod.ensure_column(conn, "scans", "opt_mounts", "TEXT")
        dbmod.ensure_column(conn, "scans", "mount_stats", "TEXT")
        # 스캔 중 건너뛴 폴더(2.0.1) — JSON [{path, reason: manual|timeout|hang, direct, forced}]
        dbmod.ensure_column(conn, "scans", "skipped", "TEXT")
        # 진행 중: 가장 오래 머문 폴더와 머문 시간·마지막 소식 뒤 시간(JSON {dir, in_secs, stale_secs}) — 건너뛰기 버튼용
        dbmod.ensure_column(conn, "scans", "cur_info", "TEXT")
        # 파일 찾기(2.1.0): 이 스캔의 찾기 조건·저장 폴더(JSON {spec, dir} — 재개도 같은 조건)와 찾은 수(JSON)
        dbmod.ensure_column(conn, "scans", "opt_find", "TEXT")
        dbmod.ensure_column(conn, "scans", "find_stats", "TEXT")
        dbmod.ensure_column(conn, "scans", "excluded_dirs", "INTEGER")
        # 멈춘 이유: 'orphan' = 실행 중 프로세스가 죽어 재기동 정리로 멈춤(예약 스캔은 이어서 재개)
        dbmod.ensure_column(conn, "scans", "paused_by", "TEXT")
        # 마운트 출처(포탈이 같은 파일시스템 식별 — 크기만 같은 다른 볼륨을 하나로 합치지 않게)
        dbmod.ensure_column(conn, "scans", "fs_source", "TEXT")
        # 파일시스템 사용량(fs_*)을 잰 시각(2.24.0) — 용량 예측이 '지금부터' 날수를 셀 기준. 재개한 스캔은 시작 시각이 아니다
        dbmod.ensure_column(conn, "scans", "fs_at", "REAL")
        # 모든 세션의 '활성' 작업 시간(일시정지 갭 제외) — 남은 시간 추정이 쉬던 시간까지 경과로 치지 않게
        dbmod.ensure_column(conn, "scans", "active_elapsed", "REAL")
        dbmod.ensure_column(conn, "scans", "sizing_from_active", "REAL")
        dbmod.ensure_column(conn, "scans", "sizing_from_processed", "INTEGER")
        conn.execute(f"PRAGMA user_version={int(SCHEMA_VERSION)}")
        conn.commit()
    finally:
        conn.close()
    return mpath


def make_run_db_path(data_dir: str, root_path: str) -> str:
    """루트 경로 + 현재 시각 + 고유 토큰으로 per-run DB 파일 경로를 생성.

    같은 루트를 같은 초에 두 번 시작해도 파일명이 충돌하지 않도록 짧은 난수
    토큰을 붙인다(충돌 시 두 스캔이 같은 DB 를 공유하는 문제 방지).
    """
    base = re.sub(r"[^A-Za-z0-9._-]+", "_", root_path.strip("/")) or "root"
    base = base[-60:].strip("_") or "root"
    ts = time.strftime("%Y%m%d-%H%M%S")
    token = secrets.token_hex(3)
    return os.path.join(scans_dir(data_dir), f"scan_{ts}_{token}_{base}.db")


# ---------------------------------------------------------------- CRUD

def register_scan(
    data_dir: str,
    *,
    root_path: str,
    db_path: str,
    backend: str,
    size_mode: str,
) -> int:
    """새 스캔을 관리 DB 에 등록하고 manager 측 scan_id 를 반환."""
    from . import __version__

    conn = dbmod.connect(manager_db_path(data_dir))
    try:
        now = time.time()
        try:
            host = socket.gethostname()
        except Exception:
            host = None
        cur = conn.execute(
            """
            INSERT INTO scans
                (db_path, db_filename, root_path, hostname, backend, size_mode,
                 status, phase, started_at, updated_at, app_version)
            VALUES (?,?,?,?,?,?,'discovering','discovering',?,?,?)
            """,
            (os.path.abspath(db_path), os.path.basename(db_path), dbmod.db_text(root_path),
             host, backend, size_mode, now, now, __version__),
        )
        conn.commit()
        sid = int(cur.lastrowid)
    finally:
        conn.close()
    try:
        unrecord_deleted(data_dir, os.path.basename(db_path))
    except Exception:  # noqa: BLE001
        pass
    return sid


# ---- 사용자가 지운 스캔의 표시(포탈 복제본도 지우게) ----
# 포탈은 증분 복제라 엣지에서 지운 것을 알 길이 없어, 지운 스캔이 복제본에 남아 비교 화면에서 계속 '최신'으로
# 보였다(18회차 점검). 보존 정리(prune)는 표시하지 않는다 — 포탈은 자기 보관 규칙으로 이력을 따로 둔다.
# 같은 DB 파일 이름으로 다시 등록하면(CLI scan --db 고정 경로) 표시를 지운다 — 남아 있으면 포탈이 새 스캔까지
# 지웠다(19회차 점검).
_TOMB_LOCK = threading.Lock()


def _deleted_path(data_dir: str) -> str:
    return os.path.join(data_dir, "deleted_scans.json")


def _edit_deleted(data_dir: str, fn) -> None:
    from . import settings as setmod
    with _TOMB_LOCK:
        d = setmod.read_json_with_backup(_deleted_path(data_dir)) or {}
        lst = [x for x in (d.get("deleted") or []) if isinstance(x, dict) and isinstance(x.get("db_filename"), str)]
        new = fn(lst)
        if new is not None:
            setmod.write_json_atomic(_deleted_path(data_dir), {"deleted": new[-2000:]})


def record_deleted(data_dir: str, db_filename: str) -> None:
    _edit_deleted(data_dir, lambda lst: lst + [{"db_filename": db_filename, "at": time.time()}])


def unrecord_deleted(data_dir: str, db_filename: str) -> None:
    if not os.path.exists(_deleted_path(data_dir)):
        return

    def _f(lst):
        kept = [x for x in lst if x["db_filename"] != db_filename]
        return kept if len(kept) != len(lst) else None
    _edit_deleted(data_dir, _f)


def deleted_db_filenames(data_dir: str) -> list:
    from . import settings as setmod
    d = setmod.read_json_with_backup(_deleted_path(data_dir)) or {}
    return [str(x["db_filename"]) for x in (d.get("deleted") or [])
            if isinstance(x, dict) and isinstance(x.get("db_filename"), str)]


def update_scan(conn, scan_id: int, **fields) -> None:
    """관리 DB 의 스캔 요약 한 줄을 갱신(updated_at 자동)."""
    if not fields:
        return
    fields["updated_at"] = time.time()
    cols = ", ".join(f"{k}=?" for k in fields)
    conn.execute(f"UPDATE scans SET {cols} WHERE id=?",
                 list(fields.values()) + [scan_id])


def get_scan(conn, scan_id: int):
    return conn.execute("SELECT * FROM scans WHERE id=?", (scan_id,)).fetchone()


def active_scan_on(data_dir: str, path: str, *, exclude=(), stale_secs: float = 900) -> Optional[int]:
    """매니저 DB 에서 루트 path 를 지금 스캔 중인(진행 상태 + 최근 하트비트) 스캔 id — 서버 시작·CLI scan 이 같은
    규칙을 쓴다(단일 정책, 40회차 점검: CLI 는 서버가 돌리는 루트를 또 스캔해 NAS 부하가 두 배였다).
    심볼릭 링크로 가리킨 같은 트리도 같은 루트로 본다. 오래된(죽은) 진행 상태는 무시한다."""
    path = os.path.abspath(path)

    def _same(a):
        a = os.path.abspath(a or "")
        if a == path:
            return True
        try:
            return os.path.realpath(a) == os.path.realpath(path)
        except (OSError, ValueError):
            return False
    try:
        mc = dbmod.connect(manager_db_path(data_dir))
        try:
            rows = [r for r in mc.execute(
                "SELECT id, updated_at, root_path FROM scans "
                "WHERE status IN ('discovering','sizing')").fetchall()
                    if _same(dbmod.fs_text(r["root_path"]))]
        finally:
            mc.close()
    except Exception:  # noqa: BLE001 — 매니저 DB 가 없으면(첫 실행) 중복도 없다
        return None
    now = time.time()
    for r in rows:
        sid = int(r["id"])
        if sid in exclude:
            continue
        if now - float(r["updated_at"] or 0) < stale_secs:
            return sid
    return None


def list_scans(conn, limit: int = 200) -> list:
    rows = conn.execute(
        "SELECT * FROM scans ORDER BY id DESC LIMIT ?", (limit,)
    ).fetchall()
    return [dict(r) for r in rows]


def pick_default_scan(conn) -> Optional[int]:
    """대시보드 기본 표시 대상: 진행 중인 스캔 우선, 없으면 가장 최근. 찾기만(2.19.0) 스캔은 폴더 · 용량 자료가 없어
    그것밖에 없을 때만 고른다(분석 화면이 빈 스캔으로 열리지 않게)."""
    rows = conn.execute("SELECT id, status, opt_find FROM scans ORDER BY id DESC LIMIT 500").fetchall()
    if not rows:
        return None
    usage = [r for r in rows if not find_only(dict(r))]
    for r in usage:
        if r["status"] in ("discovering", "sizing"):
            return int(r["id"])
    if usage:
        return int(usage[0]["id"])
    return int(rows[0]["id"])


def scans_for_root(conn, root_path: str) -> list:
    """특정 루트의 모든 스캔(오래된→최신). 용량 추세 그래프용."""
    rows = conn.execute(
        "SELECT * FROM scans WHERE root_path=? ORDER BY id ASC", (root_path,)
    ).fetchall()
    return [dict(r) for r in rows]


def delete_scan(data_dir: str, scan_id: int) -> dict:
    """스캔의 per-run DB 파일과 관리 DB 행을 삭제한다."""
    conn = dbmod.connect(manager_db_path(data_dir))
    try:
        row = get_scan(conn, scan_id)
        if row is None:
            return {"ok": False, "reason": "없는 scan"}
        db_path = row["db_path"]
        # 같은 per-run DB 를 다른 스캔 행도 쓰면(--db 고정 경로로 다시 스캔) 파일은 지우지 않는다 — 예전엔 옛 스캔을 지우거나
        # 정리하면 최신 스캔의 DB 까지 지워져 결과가 사라졌다(33회차 점검)
        shared = conn.execute("SELECT 1 FROM scans WHERE db_path=? AND id<>? LIMIT 1", (db_path, scan_id)).fetchone()
        if not shared:
            for suffix in ("", "-wal", "-shm"):
                try:
                    os.remove(db_path + suffix)
                except OSError:
                    pass
        _fo = _json_obj(dict(row).get("opt_find"))      # 이 스캔이 찾은 파일 목록(조각 파일)도 함께 지운다
        if _fo and isinstance(_fo.get("dir"), str):
            try:
                from . import findfiles as _ff
                from . import findext as _fx
                _fx.stop_dir(_fo["dir"])                # 확장자를 세던 작업을 먼저 멈춘다(지우는 사이에 곁 파일이 새로 생기지 않게)
                _ff.remove_run_dir(_fo["dir"])
            except Exception:  # noqa: BLE001 — 목록을 못 지워도 스캔 기록 삭제는 진행
                pass
        conn.execute("DELETE FROM scans WHERE id=?", (scan_id,))
        conn.commit()
        return {"ok": True, "scan_id": scan_id}
    finally:
        conn.close()


def prune_scans(data_dir: str, *, keep_per_root: Optional[int] = None,
                older_than_days: Optional[float] = None,
                running_ids=None) -> dict:
    """오래된 스캔을 정리한다.

    keep_per_root: 루트별로 최신 N개만 남기고 나머지 삭제.
    older_than_days: 그보다 오래된(완료/오류) 스캔 삭제.
    실행 중(running_ids)인 스캔과, 상태가 진행 중(discovering/sizing — 다른 프로세스가 돌리는 것 포함)·
    일시정지(paused — 이어서 할 수 있음)인 스캔은 어떤 규칙에서도 지우지 않는다(예전엔 keep_per_root 가
    상태를 보지 않아 진행 중·일시정지 스캔의 DB 까지 지웠다).
    """
    running = set(running_ids or [])
    conn = dbmod.connect(manager_db_path(data_dir))
    try:
        rows = conn.execute("SELECT * FROM scans ORDER BY id DESC").fetchall()
    finally:
        conn.close()

    # 루트별 '마지막 완료(done)' 스캔은 어떤 정리 규칙에서도 지우지 않는다 — 예전엔 id 순으로만 남겨,
    # 최근 스캔이 멈춤/오류면 마지막 정상 결과가 지워지고 부분 결과만 남았다.
    protected = set()
    _done_seen = set()
    for r in rows:
        if r["status"] == "done" and r["root_path"] not in _done_seen:
            _done_seen.add(r["root_path"])
            protected.add(r["id"])

    to_delete = set()
    if keep_per_root and keep_per_root > 0:
        seen: Dict[str, int] = {}
        for r in rows:
            rp = r["root_path"]
            seen[rp] = seen.get(rp, 0) + 1
            if seen[rp] > keep_per_root:
                to_delete.add(r["id"])
    if older_than_days and older_than_days > 0:
        cutoff = time.time() - older_than_days * 86400
        for r in rows:
            ts = r["finished_at"] or r["started_at"] or 0
            if ts and ts < cutoff and r["status"] in ("done", "found", "error"):
                to_delete.add(r["id"])

    for r in rows:
        if r["status"] in ("discovering", "sizing", "paused"):
            protected.add(r["id"])
    deleted = []
    for sid in sorted(to_delete - protected):
        if sid in running:
            continue
        if delete_scan(data_dir, sid).get("ok"):
            deleted.append(sid)
    return {"ok": True, "deleted": deleted, "count": len(deleted)}


def files_progress(prev_total_files, files_done):
    """지난 완료 스캔 파일 수 대비 진행률(%) — 기준이 없거나 이미 넘었으면 None(트리가 커졌으면 모름)."""
    try:
        pf, fd = int(prev_total_files or 0), int(files_done or 0)
    except (TypeError, ValueError):
        return None
    if pf <= 0 or fd < 0 or fd >= pf:
        return None
    return round(fd / pf * 100.0, 1)


def estimate_eta_seconds(phase, processed, total_dirs, discovered, elapsed, prev_total_dirs=None, already=0,
                         prev_total_files=None, files_done=None, backend=None):
    """남은 시간(초) 추정 — 집계(sizing) 단계에서만: 지금까지의 처리 속도로 남은 디렉터리를 나눈다.

    대시보드 '요약'·홈 카드·포탈이 모두 이 함수 하나를 쓴다(단일 소스). 폴더 찾기(discovering) 단계는
    전체 디렉터리 수를 아직 모르므로 None. 경과(elapsed)는 스캔 시작부터라 탐색 시간이 포함돼,
    추정은 보수적(실제보다 길게)으로 나온다."""
    try:
        processed = int(processed or 0)
        elapsed = float(elapsed or 0)
        total = int(total_dirs or 0) or int(discovered or 0)
    except (TypeError, ValueError):
        return None
    if backend == "pscan":
        # pscan 의 processed/total 은 '작업 단위' 수다 — 단위 크기가 제각각이라 남은 시간에 쓰면 크게 틀린다(현장: 48/49 를
        # '98% · 3시간 26분'으로 보였지만 남은 1개가 가장 큰 덩어리라 며칠째 끝나지 않았다). 같은 경로의 지난 완료 스캔
        # 파일 수 대비 파일 기준만 쓰고, 기준이 없으면 추정하지 않는다.
        try:
            pf = int(prev_total_files or 0)
            fd = int(files_done or 0)
        except (TypeError, ValueError):
            return None
        if elapsed > 0 and 0 < fd < pf and fd >= max(100, pf * 0.005):
            return (pf - fd) / (fd / elapsed)
        return None
    if phase == "discovering":
        # 1단계(폴더 찾기)는 전체 폴더 수를 아직 모른다. 같은 경로를 전에 끝까지 스캔했으면 그때의 전체 폴더 수를
        # 기준으로 추정한다(실제 스캔은 시간 대부분이 이 단계라, 이게 없으면 남은 시간을 거의 볼 수 없었다).
        # 지금까지 훑은 폴더가 이전 전체보다 많으면(트리가 커짐) 추정하지 않는다. 2단계(집계)는 짧아 더하지 않는다.
        try:
            prev = int(prev_total_dirs or 0)
            done_dirs = int(discovered or 0)
        except (TypeError, ValueError):
            return None
        if elapsed <= 0:
            return None
        ests = []
        if 0 < done_dirs < prev and done_dirs >= max(20, prev * 0.005):   # 시작 직후 몇 개로 낸 추정은 크게 튄다
            ests.append((prev - done_dirs) / (done_dirs / elapsed))
        # 파일 기준도 함께 본다 — '찾은 폴더'는 실제로 훑기 전에 빨리 늘어 끝 무렵 정체되는데, 그동안 남은 시간이
        # 수십 초에 멈춰 줄지 않았다(17회차 점검: 파일 14k→24k/30k 동안 계속 25~50초). 둘 중 긴 쪽(보수적)을 쓴다.
        try:
            pf = int(prev_total_files or 0)
            fd = int(files_done or 0)
        except (TypeError, ValueError):
            pf = fd = 0
        if 0 < fd < pf and fd >= max(100, pf * 0.005):
            ests.append((pf - fd) / (fd / elapsed))
        return max(ests) if ests else None
    if phase != "sizing" or processed <= 0 or elapsed <= 0:
        return None
    # processed·elapsed 는 집계 단계 구간(sizing_window)일 수 있다 — 남은 수는 단계 시작 전에 이미 처리한 것(already)까지 뺀다
    rate = processed / elapsed
    return max(total - processed - int(already or 0), 0) / rate if rate > 0 else None


def sizing_window(s: dict, active: float):
    """집계 단계면 (그 단계에서 처리한 수, 그 단계의 활성 경과)를, 아니면 (처리 수, 전체 활성 경과)를 돌려준다.

    1단계가 몇 시간 걸린 스캔에서 2단계 속도를 '스캔 시작부터'로 나누면 짧은 집계 단계에 '약 50시간' 같은
    값이 나왔다 — 집계에 들어설 때의 활성 시간·처리 수를 빼고 계산한다(기록이 없으면 예전 방식)."""
    processed = int(s.get("processed_dirs") or 0)
    if s.get("phase") == "sizing" and s.get("sizing_from_active") is not None:
        try:
            return (max(0, processed - int(s.get("sizing_from_processed") or 0)),
                    max(0.0, float(active) - float(s.get("sizing_from_active") or 0)))
        except (TypeError, ValueError):
            pass
    return processed, active


def _json_obj(text):
    """JSON 객체 문자열 → dict(아니면 None)."""
    if not text:
        return None
    try:
        v = json.loads(text)
    except (TypeError, ValueError):
        return None
    return v if isinstance(v, dict) else None


# 끝까지 돈 스캔의 상태 — 'done' = 용량 스캔 완료, 'found' = 찾기만(2.19.0) 끝남. 용량을 쓰는 곳(홈 용량 · 추세 · 비교 · 포탈 합계 ·
# 보존 정리의 '마지막 완료' 보호)은 'done' 만 본다. 찾기 · 지우기 · 반복처럼 '끝까지 돌았는가'만 보는 곳이 이것을 쓴다.
DONE_STATES = ("done", "found")


def find_only(s) -> bool:
    """찾기만(2.19.0) 스캔인가 — 용량 · 폴더 집계 없이 파일만 찾았다(scanned_bytes 는 0 이지만 '0 B' 가 아니라 '세지 않음').
    표시는 스캔 기록의 찾기 설정(opt_find 의 "only")에 있다 — 상태와 무관하게(진행 중 · 멈춤 · 오류도) 이것으로 가른다."""
    try:
        opt = _json_obj(s.get("opt_find") if hasattr(s, "get") else dict(s).get("opt_find"))
    except Exception:  # noqa: BLE001
        return False
    return bool(opt and opt.get("only") is True)


def _delete_after(v) -> Optional[dict]:
    """찾기 설정의 '찾으면 바로 지우기'(2.20.0) → 화면에 보일 값(모양이 다르면 None). 결과 state: preparing(지울 수를 세는 중 —
    그 사이 서버가 내려갔으면 이대로 남는다) · started(지우기를 시작함) ·
    nothing(찾은 파일 없음) · refused(지우지 않음 — reason). 결과가 없으면 아직 찾는 중(또는 끝까지 돌지 않음)."""
    if not isinstance(v, dict):
        return None

    def _n(x):
        return x if (type(x) in (int, float) and x == x) else None
    r = v.get("result") if isinstance(v.get("result"), dict) else None
    out = {"at": _n(v.get("at")), "max": v.get("max") if type(v.get("max")) is int else None, "result": None}
    if r is not None:
        st = r.get("state") if r.get("state") in ("preparing", "started", "nothing", "refused") else "refused"
        out["result"] = {"state": st, "reason": r.get("reason") if isinstance(r.get("reason"), str) else None,
                         "count": r.get("count") if type(r.get("count")) is int else None, "at": _n(r.get("at"))}
    return out


def find_info(s) -> Optional[dict]:
    """스캔 행(dict)의 파일 찾기 요약 — 화면·포털이 쓰는 단일 소스. 찾기를 하지 않은 스캔이면 None.
    {"patterns", "case", "mode", "dir", "n"(이름별 찾은 수), "total", "bytes", "parts", "err", "ok", "complete",
     "lost"(찾았지만 저장 오류로 목록에 남기지 못한 수),
     "period"(기간 조건 {"basis", "start", "end"[, "rel"]} 또는 None — 2.5.0 · 상대 기간 2.23.0),
     "period_only"(이름 없이 찾았는가 — 기간 · 크기 · 소유자만), "size"({"min", "max"} 또는 None — 2.23.0),
     "owner"({"uids", "names"} 또는 None — 2.23.0), "cond_text"(이름 밖의 조건 한 줄),
     "count_only"(목록 없이 수·용량만 센 스캔인가 — 2.7.0), "exclude"(제외할 이름 목록 — 2.12.0, 없으면 빈 목록),
     "find_only"(찾기만 — 용량을 세지 않은 스캔인가, 2.19.0),
     "delete_after"(찾으면 바로 지우기로 시작했으면 {"at", "max", "result": {"state", "reason", "count", "at"} 또는 None},
                    아니면 None — 2.20.0)}"""
    from . import findfiles as _ff
    opt = _json_obj(s.get("opt_find"))
    spec = (opt or {}).get("spec")
    if not isinstance(spec, dict) or not isinstance(spec.get("patterns"), list) or not spec["patterns"]:
        return None
    st = _json_obj(s.get("find_stats")) or {}
    pats = [str(x) for x in spec["patterns"]]
    if isinstance(st.get("patterns"), list) and st["patterns"]:
        pats = [str(x) for x in st["patterns"]]      # 재개는 처음 조건으로 이어 간다 — 실제로 쓴 이름을 보인다
    n = st.get("n")
    if not (isinstance(n, list) and len(n) == len(pats) and all(isinstance(x, int) for x in n)):
        n = [0] * len(pats)
    excl = _ff.exclude_of(st) if isinstance(st.get("exclude"), list) else _ff.exclude_of(spec)   # 재개는 처음 조건의 것

    def _i(v):
        try:
            return int(v or 0)
        except (TypeError, ValueError):
            return 0
    return {"patterns": pats, "case": spec.get("case", True) is not False,
            "mode": "contains" if spec.get("mode") == "contains" else "exact",
            "dir": opt.get("dir") if isinstance(opt.get("dir"), str) else None,
            "n": n, "total": sum(n), "bytes": _i(st.get("bytes")), "parts": _i(st.get("parts")),
            "lost": max(0, _i(st.get("lost"))),
            # 기간 · 크기 · 소유자(2.23.0) — 없으면 None. 읽지 못한 조건도 None + cond_bad(찾을 때는 아무 파일도 고르지 않았다 — 2.24.0)
            **_ff.shown_cond(spec), "period_only": _ff.period_only(spec),
            "cond_text": _ff.extra_cond_text(spec)[3:],   # 이름 밖의 조건 한 줄(이 엣지의 시각 — 포탈 · 알림이 같은 글)
            "count_only": _ff.count_only(spec),     # 목록 없이 수·용량만 센 스캔(2.7.0)
            "exclude": excl,                        # 제외할 이름(2.12.0) — 조건에 맞아도 이 이름이면 찾지 않았다
            "find_only": bool(opt.get("only") is True),   # 찾기만(2.19.0) — 용량 · 폴더 집계 없이 파일만 찾았다
            "delete_after": _delete_after(opt.get("delete_after")),   # 찾으면 바로 지우기(2.20.0) — 승인 · 결과
            "err": st.get("err") if isinstance(st.get("err"), str) else None,
            "ok": st.get("ok", True) is not False, "complete": bool(st.get("complete"))}


def _json_list(text) -> list:
    """JSON 목록 문자열 → 객체(dict)만 든 list(아니면 빈 목록)."""
    if not text:
        return []
    try:
        v = json.loads(text)
    except (TypeError, ValueError):
        return []
    return [x for x in v if isinstance(x, dict)] if isinstance(v, list) else []


def same_exclude(a, b) -> bool:
    """두 스캔의 제외 규칙(opt_exclude JSON)이 같은가 — 없음·'[]'·NULL 은 같은 것으로."""
    def _n(v):
        try:
            return sorted(json.loads(v)) if v else []
        except (TypeError, ValueError):
            return []
    return _n(a) == _n(b)


def prev_totals(conn, root_path, exclude_id=None, opt_exclude=None):
    """같은 루트의 마지막 완료 스캔의 (전체 폴더 수, 전체 파일 수) — 1단계 남은 시간 추정의 기준(없으면 (None, None)).
    제외 규칙이 다른 스캔은 기준으로 쓰지 않는다(50회차 점검: 규칙을 바꾼 스캔의 진행률이 7%에서 완료되거나 숨었다)."""
    try:
        rows = conn.execute("SELECT total_dirs, total_files, opt_exclude FROM scans WHERE root_path=? AND status='done' "
                            "AND id<>? AND total_dirs>0 ORDER BY id DESC LIMIT 20",
                            (root_path, int(exclude_id or -1))).fetchall()
    except Exception:  # noqa: BLE001
        return None, None
    for r in rows:
        if same_exclude(r[2], opt_exclude):
            return int(r[0]), (int(r[1] or 0) or None)
    return None, None


def prev_total_dirs(conn, root_path, exclude_id=None):
    """같은 루트의 마지막 완료 스캔의 전체 폴더 수(없으면 None)."""
    return prev_totals(conn, root_path, exclude_id)[0]   # 제외 규칙 없는 스캔 기준(옛 호출)


def fs_capacity(roots) -> tuple:
    """루트들의 파일시스템 (전체, 사용) — 같은 FS 는 한 번만, 그 FS 를 가장 최근에 본 루트의 값으로.

    같은 FS 판별: ① 마운트 출처(fs_source)가 같으면 ② 출처를 모르거나 다르면 전체 용량이 거의 같고(0.1% 또는
    4MiB 이내) 사용량도 비슷할 때(전체의 2% 이내). 엣지 홈·포탈(노드·전체)이 이 함수 하나를 쓴다(단일 소스) — 예전엔
    포탈은 최댓값, 엣지는 최근값이라 같은 노드가 5.6% / 5.4% 로 달랐다(24회차 점검)."""
    clusters, _ = _fs_clusters(roots)
    return sum(c["total"] for c in clusters), sum(c["used"] for c in clusters)


def _fs_clusters(roots) -> tuple:
    """fs_capacity 의 '같은 FS' 묶기 — (묶음 목록, 루트마다 묶음 번호(fs 값이 없으면 None)). 판별은 fs_capacity 설명대로."""
    clusters = []   # [{"total", "used", "ts", "srcs"}]
    idx = []
    for rt in roots or []:
        idx.append(None)
        if not isinstance(rt, dict):
            continue
        try:
            ftot = int(rt.get("fs_total_bytes") or 0)
            fused = int(rt.get("fs_used_bytes") or 0)
            ts = float(rt.get("updated_at") or 0)
        except (TypeError, ValueError, OverflowError):
            continue
        if ftot <= 0:
            continue
        src = str(rt.get("fs_source") or "").strip()
        hit = None
        if src:
            hit = next((c for c in clusters if src in c["srcs"]), None)
        if hit is None:
            tol_t = max(4 * 1024 * 1024, ftot * 0.001)
            hit = next((c for c in clusters
                        if abs(c["total"] - ftot) <= tol_t and abs(c["used"] - fused) <= ftot * 0.02), None)
        if hit is None:
            hit = {"total": ftot, "used": fused, "ts": ts, "srcs": {src} if src else set()}
            clusters.append(hit)
        else:
            if ts >= hit["ts"]:
                hit.update(total=ftot, used=fused, ts=ts)
            if src:
                hit["srcs"].add(src)
        idx[-1] = next(i for i, c in enumerate(clusters) if c is hit)   # (같은 내용의 다른 묶음과 헷갈리지 않게 — 그 자신)
    return clusters, idx


def fs_count(roots, pred) -> int:
    """pred 가 참인 파일시스템 수 — 같은 FS 를 쓰는 루트(바깥 · 안쪽 경로, 같은 볼륨의 옆 경로)는 하나로 센다(fs_capacity 와
    같은 판별: 마운트 출처 → 크기 · 사용량). 묶음 안의 한 루트라도 pred 가 참이면 센다(늦게 찰 쪽보다 이른 쪽 — 경고용).
    fs 값이 없는 루트는 따로 센다. 엣지 주간 보고 · 포탈 '용량 소진 예측'의 칩(90% 넘음 · 30일 안 · 90일 안)이 쓴다(2.24.0 —
    안쪽 경로를 빼는 방식은 세 단계로 겹치거나 따로 마운트한 다른 FS 에서 틀렸다)."""
    roots = list(roots or [])
    _, idx = _fs_clusters(roots)
    hit, solo = set(), 0
    for rt, k in zip(roots, idx):
        if not pred(rt):
            continue
        if k is None:
            solo += 1
        else:
            hit.add(k)
    return len(hit) + solo


def active_elapsed(s: dict, now_ts: float) -> float:
    """스캔의 활성 경과 시간(초). 스캐너가 기록한 active_elapsed(일시정지 갭 제외)가 있으면 그것 + 마지막 기록 뒤
    흐른 시간(진행 중일 때만), 없으면(구버전 기록) 시작부터 지금까지."""
    try:
        act = float(s.get("active_elapsed") or 0)
    except (TypeError, ValueError):
        act = 0.0
    if act > 0:
        up = float(s.get("updated_at") or now_ts)
        return act + (max(0.0, now_ts - up) if s.get("status") in ("discovering", "sizing") else 0.0)
    return max(0.0, now_ts - float(s.get("started_at") or now_ts))


def _nested_roots(paths, containers=None) -> Dict[str, str]:
    """다른 루트 안에 든 루트 → 그것을 품은 가장 바깥 루트. (/ifs/data 와 /ifs/data/proj 를 둘 다 스캔하면
    proj 용량이 합계에 두 번 들어갔다 — 2026-11 리뷰.) 경로 구분자 경계로만 판단한다(/ifs/data2 는 별개).

    containers 가 주어지면 그 루트만 '품는 쪽'이 될 수 있다 — 바깥 루트가 완료 스캔이 없거나 깊이 제한 스캔이면 안쪽 루트를
    실제로 세지 않았는데도 합계에서 빼 용량이 사라졌다(33회차 점검: 4.9 MB 가 108 KB 로)."""
    norm = {p: (str(p).rstrip("/") or "/") for p in paths}
    out: Dict[str, str] = {}
    for p, n in norm.items():
        best = None
        for q, m in norm.items():
            if q == p or m == n:
                continue
            if containers is not None and q not in containers:
                continue
            pref = "/" if m == "/" else m + "/"
            if n.startswith(pref) and (best is None or len(norm[best]) > len(m)):
                best = q
        if best is not None:
            out[p] = best
    return out


def _row_total(db_path, path, files: bool = False):
    """per-run DB 의 최신 실행에서 path 행의 재귀 합계(없거나 읽기 실패면 0). files=True 면 (바이트, 파일 수)."""
    z = (0, 0) if files else 0
    if not db_path or not os.path.exists(db_path):
        return z
    try:
        c = dbmod.connect(db_path)
        try:
            rid = dbmod.latest_run_id(c)
            if rid is None:
                return z
            r = c.execute("SELECT total_bytes, total_files FROM directories WHERE run_id=? AND path=?",
                          (rid, str(path).rstrip("/") or "/")).fetchone()
            if not r:
                return z
            return (int(r[0] or 0), int(r[1] or 0)) if files else int(r[0] or 0)
        finally:
            c.close()
    except Exception:  # noqa: BLE001 — 겹침 보정 실패는 보정 없이(예전 동작)
        return z


def capacity_caveats(roots) -> str:
    """합계가 덜 센 값인 이유를 한 줄로(화면·CLI·질의응답 공통 문구) — 깊이 제한·읽기 오류·완료 스캔 없음.
    예전엔 대시보드 표 한 줄에만 '깊이 N까지만'이 있고 다른 곳은 아무 표시 없이 적게 센 값을 보였다(29회차 점검)."""
    rs = [r for r in roots if not r.get("nested_in")]
    out = []
    dl = [r for r in rs if int(r.get("capacity_depth_limit") or 0) > 0]
    er = sum(int(r.get("capacity_error_dirs") or 0) for r in rs)
    pa = [r for r in rs if r.get("capacity_partial") and not r.get("capacity_none")]
    fo = [r for r in rs if r.get("capacity_none")]       # 찾기만(2.19.0) 스캔뿐인 루트 — 용량을 센 적이 없다
    xd = sum(int(r.get("capacity_excluded_dirs") or 0) for r in rs)
    sep = len([r for r in rs if r.get("excluded_from")])
    if xd:   # 제외 규칙으로 뺀 폴더 — 합계에 없다는 것을 합계가 보이는 모든 곳에(50회차 점검: 트리 행에만 보였다)
        out.append(("제외 규칙으로 뺀 폴더 %s개(따로 스캔한 %d곳은 합계에 포함)" % ("{:,}".format(xd), sep)) if sep
                   else ("제외 규칙으로 뺀 폴더 %s개(그 용량 미포함)" % "{:,}".format(xd)))
    if dl:
        out.append("깊이 제한 스캔 %d개 루트는 그 아래 용량 미포함" % len(dl))
    if er:
        out.append("읽기 오류 %s건(그 항목의 용량 미포함)" % "{:,}".format(er))   # 폴더·파일 읽기 오류 모두(30회차 점검: '폴더'라 했지만 파일 오류도 셈)
    if pa:
        out.append("완료 스캔이 없는 루트 %d개는 부분 값" % len(pa))
    if fo:
        out.append("찾기만 한 루트 %d개는 용량을 세지 않음" % len(fo))
    return (" ※ " + " · ".join(out) + ".") if out else ""


def overall_capacity(conn) -> dict:
    """전체 용량 관리 집계.

    같은 루트를 여러 번 스캔했을 수 있으므로 루트별로 한 번만 센다. 루트마다 두 가지를 준다:
      - 활동(status·phase·진행 카운터·scanned_bytes·시각) = 그 루트의 '가장 최근' 스캔 — 진행 중 표시·처리량용
      - 용량(capacity_*) = 그 루트의 '마지막 완료(done)' 스캔 — 완료 스캔이 없으면 최신 스캔 값(capacity_partial)
    예전엔 최신 스캔을 상태와 무관하게 용량으로 써서, 멈춤·오류·진행 중인 부분 결과(예: 7바이트)가 그 루트의
    용량으로 표시·합산됐다. total_capacity_bytes = 용량 합(다른 루트 안에 든 루트 제외 · 화면·포탈의 '조사 용량'), total_scanned_bytes = 최신
    스캔 합(진행량 — 처리량 시계열이 쓰므로 의미를 바꾸지 않는다).
    """
    scans = conn.execute("SELECT * FROM scans ORDER BY id DESC").fetchall()
    latest_by_root: Dict[str, dict] = {}
    done_by_root: Dict[str, dict] = {}
    usage_by_root: Dict[str, dict] = {}    # 그 루트의 가장 최근 '용량을 센' 스캔(찾기만 제외 — 상태 무관)
    for s in scans:
        rp = s["root_path"]
        if rp not in latest_by_root:  # id 내림차순이므로 처음 본 게 최신
            latest_by_root[rp] = dict(s)
        if rp not in done_by_root and s["status"] == "done":
            done_by_root[rp] = dict(s)
        if rp not in usage_by_root and not find_only(dict(s)):
            usage_by_root[rp] = dict(s)

    roots = []
    total_scanned = 0
    total_capacity = 0
    now_ts = time.time()
    _full = {rp for rp, d in done_by_root.items() if not int(d.get("opt_max_depth") or 0)}
    nested = _nested_roots(latest_by_root.keys(), containers=_full)
    # 바깥 루트의 용량 스캔이 제외 규칙으로 뺀 폴더를 따로 스캔했으면 그 값은 바깥 합계에 없다 — 따로 더한다
    # ('제외해 둔 폴더만 단독 스캔', 1.99.51). 예전 규칙대로 안쪽 루트로 보고 빼면 그 용량이 어디에도 안 들어갔다.
    excluded_by: Dict[str, str] = {}
    for rp, q in list(nested.items()):
        qcap = done_by_root.get(q) or {}
        try:
            q_rules = json.loads(qcap.get("opt_exclude") or "[]")
        except (TypeError, ValueError):
            q_rules = []
        if q_rules:
            from . import excludes as _ex
            if _ex.Matcher(q_rules).which_under(q, rp) is not None:
                excluded_by[rp] = q
                del nested[rp]
    for rp, s in latest_by_root.items():
        # 용량 기준: 마지막 완료 → 없으면 용량을 센 가장 최근 스캔(부분) → 찾기만 스캔뿐이면 용량 없음(capacity_none)
        cap = done_by_root.get(rp) or usage_by_root.get(rp) or s
        cap_none = find_only(cap)
        cap_bytes = 0 if cap_none else int(cap.get("scanned_bytes") or 0)
        # 남은 시간·진행률 기준은 제외 규칙이 같은 완료 스캔만(50회차)
        _prev_ok = cap is not s and cap.get("status") == "done" and same_exclude(cap.get("opt_exclude"), s.get("opt_exclude"))
        prev_total = (int(cap.get("total_dirs") or 0) or None) if _prev_ok else None
        prev_files = (int(cap.get("total_files") or 0) or None) if _prev_ok else None
        _p, _e = sizing_window(s, active_elapsed(s, now_ts))
        _is_ps = (s.get("backend") == "pscan")
        eta = (estimate_eta_seconds(s.get("phase"), _p, s.get("total_dirs"), s.get("discovered_dirs"), _e, prev_total,
                                    already=int(s.get("sizing_from_processed") or 0),
                                    prev_total_files=prev_files, files_done=s.get("total_files"),
                                    backend=s.get("backend"))
               if s["status"] in ("discovering", "sizing") else None)
        eta_basis = (("prev_files" if _is_ps else ("prev_scan" if s.get("phase") == "discovering" else "rate"))
                     if eta is not None else None)
        eta_prev_available = bool(prev_total or prev_files)   # 지난 완료 스캔 있음 — 화면이 '기록 없음' 대신 '계산 중'(22회차 점검)
        total_scanned += s.get("scanned_bytes") or 0
        if rp not in nested:      # 다른 루트 안에 든 루트는 바깥 루트 용량에 이미 포함 — 두 번 세지 않는다
            total_capacity += cap_bytes
        roots.append({
            "scan_id": s["id"],
            "root_path": rp,
            "backend": s.get("backend"),
            "current_dir": s.get("current_dir") if s["status"] in ("discovering", "sizing") else None,   # 진행 중 경로(홈 카드)
            "excluded_dirs": s.get("excluded_dirs"),          # 제외 규칙으로 뺀 디렉터리 수(최신 스캔)
            "capacity_excluded_dirs": int(cap.get("excluded_dirs") or 0),   # 용량 기준 스캔에서 뺀 수(합계 안내)
            "opt_exclude": s.get("opt_exclude"),
            "mount_stats": _json_obj(s.get("mount_stats")),   # 분산 마운트별 처리량(없으면 None — 마운트 하나로 스캔)
            "skipped": _json_list(s.get("skipped")),          # 스캔 중 건너뛴 폴더(없으면 빈 목록)
            "find": find_info(s),                             # 파일 찾기 요약(이 스캔이 찾기를 안 했으면 None)
            # 지금 가장 오래 머문 폴더에서 보낸 시간·그 워커의 마지막 소식 뒤 시간(초) — 응답이 없으면 화면이 '강제로'를 보인다
            "current_dir_secs": ((_json_obj(s.get("cur_info")) or {}).get("in_secs")
                                 if s["status"] in ("discovering", "sizing") else None),
            "current_stale_secs": ((_json_obj(s.get("cur_info")) or {}).get("stale_secs")
                                   if s["status"] in ("discovering", "sizing") else None),
            # pscan 진행률은 작업 단위 수가 아니라 지난 완료 스캔 파일 수 대비(없으면 None — 화면은 % 를 안 보인다)
            "progress_pct": (files_progress(prev_files, s.get("total_files"))
                             if (_is_ps and s["status"] in ("discovering", "sizing")) else None),
            "hostname": s.get("hostname"),
            "status": s["status"],
            "phase": s["phase"],
            "scanned_bytes": s.get("scanned_bytes") or 0,
            "total_dirs": s.get("total_dirs") or 0,
            "discovered_dirs": s.get("discovered_dirs") or 0,
            "processed_dirs": s.get("processed_dirs") or 0,
            "total_files": s.get("total_files") or 0,
            "fs_total_bytes": s.get("fs_total_bytes") or 0,
            "fs_used_bytes": s.get("fs_used_bytes") or 0,
            "fs_free_bytes": s.get("fs_free_bytes") or 0,
            "fs_source": s.get("fs_source") or cap.get("fs_source"),
            "started_at": s.get("started_at"),
            "finished_at": s.get("finished_at"),
            "updated_at": s.get("updated_at"),
            "partial_agg_at": s.get("partial_agg_at"),   # 멈춘 자료 부분 집계 시각(이력 표 배지)
            "active_elapsed": s.get("active_elapsed"),   # 활성 시간(일시정지 제외) — 화면의 소요 시간
            "find_only": find_only(s),                       # 최신 스캔이 찾기만(2.19.0) — 활동 칸의 바이트는 '세지 않음'
            "capacity_none": cap_none,                       # 이 루트는 찾기만 스캔뿐 — 용량을 센 적이 없다
            "capacity_bytes": cap_bytes,
            "capacity_files": 0 if cap_none else int(cap.get("total_files") or 0),
            "capacity_scan_id": cap["id"],
            "capacity_finished_at": cap.get("finished_at") if cap.get("status") == "done" else None,
            "capacity_partial": rp not in done_by_root,     # 완료 스캔이 아직 없어 부분 값
            # 최대 깊이로 자른 스캔이면 그 깊이(그 아래 용량은 합계에 없음) — 화면이 '깊이 N까지'로 표시(24회차 점검)
            "capacity_depth_limit": int(cap.get("opt_max_depth") or 0),
            # 그 스캔에서 접근하지 못한 폴더 수 — 그 안의 용량은 합계에 없다. 예전엔 '완료'로만 보여 조용히 적게 셌다(29회차 점검)
            "capacity_error_dirs": int(cap.get("error_dirs") or 0),
            # 진행 중이면 남은 시간(초)과 끝날 시각(epoch) 추정 — 상태 화면 '요약'과 같은 계산
            "eta_seconds": eta,
            "eta_at": (now_ts + eta) if eta is not None else None,
            "eta_basis": eta_basis,     # prev_scan = 폴더 찾기 중, 이전 완료 스캔의 전체 폴더 수 기준 추정
            "eta_prev_available": eta_prev_available,
            "nested_in": nested.get(rp),   # 이 루트를 품은 다른 스캔 루트(있으면 합계에서 빠짐)
            "excluded_from": excluded_by.get(rp),   # 바깥 스캔이 제외한 폴더를 따로 스캔한 루트(합계에 더함)
        })
    # 바깥 루트가 깊이 제한·미완료라 안쪽 루트를 따로 더할 때, 바깥 스캔이 그 경로에서 이미 센 몫(윗부분)은 빼야 두 번 세지
    # 않는다(34회차 점검: 깊이 2 바깥 + 안쪽 전체 → 실제 53 KB 가 74 KB). 바깥 스캔 DB 의 그 경로 행 합계만큼 뺀다.
    # 따로 세는 루트마다 '가장 가까운' 따로 세는 바깥 루트의 몫을 뺀다 — 가장 바깥 루트만 보면 3단 중첩(깊이 1 ⊃ 깊이 2 ⊃ 전체)에서
    # 가운데 스캔이 센 몫이 남아 두 번 셌다(35회차 점검). 파일 수도 같은 규칙(바이트만 빼 파일 수가 어긋났다).
    # 찾기만 스캔뿐인 루트는 용량이 없다 — 바깥 루트로 보고 안쪽 몫을 빼지 않는다
    _counted = [r for r in latest_by_root if r not in nested and r in usage_by_root]
    _norm = {r: (str(r).rstrip("/") or "/") for r in _counted}
    overlap_files = 0
    for rp in _counted:
        n_rp = _norm[rp]
        anc = [q for q in _counted if q != rp and _norm[q] != n_rp
               and n_rp.startswith("/" if _norm[q] == "/" else _norm[q] + "/")]
        if not anc:
            continue
        q = max(anc, key=lambda x: len(_norm[x]))
        ocap = done_by_root.get(q) or usage_by_root.get(q) or {}
        ov_b, ov_f = _row_total(ocap.get("db_path"), rp, files=True)
        if ov_b > 0:
            total_capacity -= min(ov_b, int(ocap.get("scanned_bytes") or 0))
        if ov_f > 0:
            overlap_files += ov_f
    roots.sort(key=lambda x: x["capacity_bytes"], reverse=True)

    active = sum(1 for s in scans if s["status"] in ("discovering", "sizing"))
    fs_t, fs_u = fs_capacity(roots)
    return {
        "total_scanned_bytes": total_scanned,
        "total_capacity_bytes": total_capacity,
        # 파일 수 합(다른 루트 안에 든 루트 제외 — 용량 합과 같은 규칙, 24회차 점검: 홈 파일 수가 중첩 루트를 두 번 셈)
        "total_capacity_files": max(0, sum((int(r.get("capacity_files") or 0) if not r.get("capacity_partial")
                                            else int(r.get("total_files") or 0)) for r in roots
                                           if not r.get("nested_in") and not r.get("capacity_none"))
                                    - overlap_files),
        # 파일시스템 사용량(같은 FS 한 번, 가장 최근 값) — 엣지 홈·포탈이 같은 값(24회차 점검: 5.4% vs 5.6%)
        "fs_total_bytes": fs_t,
        "fs_used_bytes": fs_u,
        "capacity_caveat": capacity_caveats(roots).strip(),   # 합계가 덜 센 이유(화면·CLI·질의응답 같은 문구)
        "root_count": len(latest_by_root),
        "scan_count": len(scans),
        "active_scans": active,
        "roots": roots,
    }
