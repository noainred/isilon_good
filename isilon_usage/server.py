"""대시보드 웹 서버 (표준 라이브러리만 사용).

외부 프레임워크 없이 http.server 로 동작하므로 패키지 설치가 제한적인
서버에서도 그대로 띄울 수 있다. 스캐너가 SQLite(WAL)에 적재한 진행 상태와
자원 샘플을 읽어 JSON API 로 제공하고, 단일 페이지 대시보드를 서빙한다.

엔드포인트:
  GET /                  대시보드 HTML
  GET /api/status        현재 스캔 진행 상태 + 최신 자원 샘플 + 시계열 + 상위 디렉터리
  GET /api/children      특정 디렉터리의 하위 디렉터리 목록(드릴다운)
  GET /api/runs          스캔 실행 목록
"""

from typing import Dict, Optional

import gzip
import hmac
import io
import json
import os
import re
import secrets
import shutil
import socket
import sqlite3
import sys
import tarfile
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import urlparse, parse_qs

try:  # ThreadingHTTPServer 는 Python 3.7+ 에만 있음 — 3.6 폴백
    from http.server import ThreadingHTTPServer  # novermin
except ImportError:  # pragma: no cover
    import socketserver

    class ThreadingHTTPServer(socketserver.ThreadingMixIn, HTTPServer):
        daemon_threads = True

from . import __version__, SCHEMA_VERSION
from . import db as dbmod
from . import monitor as monmod
from . import netutil
from . import manager as mgrmod
from . import settings as setmod
from . import isilon_api as isilonmod
from . import powerstore_api as powerstoremod
from . import storage_status as storagemod
from . import auth as authmod
from . import checkxlsx as xlsxmod
from . import contentcheck as checkmod
from . import excludes as exclmod
from . import mounts as mountsmod
from . import mountspeed as msmod
from . import weeklyreport as wrmod
from . import finddelete as finddelmod
from . import finddry as finddrymod
from . import findexport as findexpmod
from . import findext as findextmod
from . import findsave as findsavemod
from . import findfiles as findmod
from . import pkgfiles
from . import audit as auditmod
from . import upgrade as upgrademod
from . import ask as askmod
from . import atimes as atimemod
from .scanner import run_scan, partial_aggregate


HERE = os.path.dirname(os.path.abspath(__file__))
DASHBOARD_HTML = os.path.join(HERE, "dashboard.html")
OP_TOKEN_TTL = 1800   # 로그인 세션 유효시간(초) — 기본 30분(이후 자동 로그아웃).


def _safe_pct(num: float, den: float) -> float:
    if not den:
        return 0.0
    return round(num / den * 100.0, 2)


def _human_bytes(n) -> str:
    n = float(n or 0)
    for u in ["B", "KB", "MB", "GB", "TB", "PB"]:
        if n < 1024 or u == "PB":
            return f"{int(n)} B" if u == "B" else f"{n:.1f} {u}"
        n /= 1024
    return f"{n:.1f} PB"


def _path_readonly(path: str) -> bool:
    """경로가 속한 마운트가 읽기 전용(ro)인지 확인한다(statvfs ST_RDONLY)."""
    try:
        return bool(os.statvfs(path).f_flag & getattr(os, "ST_RDONLY", 1))
    except OSError:
        return False


class _SkipCtl:
    """스캔 중 건너뛰기 요청 통로(스레드 안전) — 화면의 요청을 엔진 코디네이터가 가져간다(pscan.parallel_scan skip_ctl)."""

    def __init__(self) -> None:
        self._q: list = []
        self._lock = threading.Lock()
        self.supported = True       # 엔진이 요청을 받을 수 없으면(공유 메모리 준비 실패) 거짓으로 바꾼다

    def push(self, path: str) -> None:
        with self._lock:
            self._q.append(path)

    def take(self) -> list:
        with self._lock:
            out, self._q = self._q, []
        return out


SKIP_RULES_MAX = 100        # 건너뛴 폴더를 제외 규칙(opt_exclude)에 넣는 수 상한 — 넘는 것은 목록에만 남는다


def _slim_scan_rows(rows):
    """스캔 목록 행에서 마운트별 처리량(JSON)을 빼고 마운트 수만 남긴다 — 목록은 1.5초마다 통째로 가므로,
    분산 스캔 이력이 쌓일수록 응답이 불어난다(마운트 8개면 스캔당 약 2KB). 값은 /api/mountstats?scan=N 으로."""
    out = []
    for r in rows:
        r = dict(r)
        ms = mgrmod._json_obj(r.pop("mount_stats", None))
        r["mount_count"] = len([m_ for m_ in (ms or {}).get("mounts") or [] if isinstance(m_, dict)])
        # 파일 찾기도 수만 남긴다(이름 목록·저장 폴더는 overall.roots 와 /api/find/summary 로)
        fi = mgrmod.find_info(r)
        r.pop("opt_find", None)
        r.pop("find_stats", None)
        r["find_total"] = fi["total"] if fi else None
        r["find_only"] = bool(fi and fi.get("find_only"))   # 찾기만(2.19.0) — 용량 · 폴더 자료가 없는 스캔
        out.append(r)
    return out


def _scans_with_partial(scans, ctrl, key="id"):
    """/api/scans 행에 '부분 집계 진행 중' 표시를 붙인다(부분 집계 시각은 관리 DB 컬럼에 있음).
    scans 목록은 key="id", overall.roots(이력 표가 쓰는 행)는 key="scan_id"."""
    prun = ctrl.partial_running_ids() if ctrl is not None else set()
    for s_ in scans:
        s_["partial_agg_running"] = s_.get(key) in prun
        if ctrl is not None and s_.get("status") in ("discovering", "sizing"):
            s_["live_snap"] = ctrl.live_snapshot_info(s_.get(key))   # 진행 중 스캔의 '지금까지 결과' 스냅샷
    return scans


def _parse_worker_dirs(s):
    """scan_runs.worker_dirs(JSON 문자열) → 리스트(안전 파싱)."""
    try:
        v = json.loads(s) if s else []
        return v if isinstance(v, list) else []
    except (ValueError, TypeError):
        return []


def _db_disk_usage(db_path: str) -> dict:
    """per-run DB 의 디스크 사용량(.db + -wal + -shm)을 바이트로 반환.

    이 값이 폴링마다 커지면 스캐너가 실제로 DB 에 쓰는 중(=살아있음)이라는
    구체적 지표가 된다. db_max_gb 한도와 함께 보면 DB 폭증도 감지할 수 있다.
    """
    def _sz(p):
        try:
            return os.path.getsize(p)
        except OSError:
            return 0
    db = _sz(db_path)
    wal = _sz(db_path + "-wal")
    shm = _sz(db_path + "-shm")
    return {"db_bytes": db, "wal_bytes": wal, "shm_bytes": shm,
            "total_bytes": db + wal + shm}


_UID_NAME_CACHE: dict = {}


def _uid_name(uid) -> Optional[str]:
    """uid → 사용자 이름(있으면). NFS uid 가 로컬에 없으면 None."""
    try:
        u = int(uid)
    except (TypeError, ValueError, OverflowError):
        return None
    if u in _UID_NAME_CACHE:
        return _UID_NAME_CACHE[u]
    name = None
    try:
        import pwd
        name = pwd.getpwuid(u).pw_name
    except (KeyError, ImportError, OSError):
        name = None
    _UID_NAME_CACHE[u] = name
    return name


_AGE_ORDER = ["30일 이내", "30~90일", "90일~1년", "1~2년", "2~5년", "5년+"]


def _dir_disk_free(path: str) -> Optional[dict]:
    """경로가 속한 (로컬) 파일시스템의 총/여유/사용률을 반환. 실패 시 None."""
    try:
        # 파일 경로면 그 디렉터리, 없으면 가장 가까운 상위 존재 경로로 statvfs
        p = path
        for _ in range(8):
            if p and os.path.exists(p):
                break
            p = os.path.dirname(p) or "/"
        v = os.statvfs(p or "/")
        total = v.f_blocks * v.f_frsize
        free = v.f_bavail * v.f_frsize
        # 사용량은 다른 화면(스캔 FS·홈)과 같은 식(전체−빈 블록) — 예전엔 전체−여유(예약 블록까지 '사용')라 같은 디스크가
        # 스캔 화면 96.8%·홈 12% 로 달랐다(31회차 점검)
        used = max(0, total - v.f_bfree * v.f_frsize)
        return {"path": path, "total_bytes": total, "free_bytes": free,
                "used_bytes": used,
                "used_pct": round(used / total * 100, 1) if total else 0.0}
    except OSError:
        return None


# 인증이 필요한 POST — '설정'(설정 저장·예약 시차 배치·감사 로그 조회)과 되돌릴 수 없는 작업
# (완료데이터 삭제·보존 정리·업그레이드 설치·진단 이력 삭제·테스트 데이터 생성). 그 외 작업은 인증 없이 허용.
OP_PROTECTED_POSTS = frozenset({
    "/api/settings", "/api/schedules/stagger", "/api/audit", "/api/report/weekly/send",
    "/api/scan/delete", "/api/prune", "/api/upgrade/install",
    "/api/troubleshoot/history/clear", "/api/gentest/start",
    "/api/mounts/check", "/api/find/probe",
    # 찾은 파일 지우기(2.2.0) — 준비·시작·이어하기·그만두기는 로그인한 사람만. 멈춤(pause)은 누구나(멈추는 쪽은 막지 않는다)
    "/api/find/delete/prepare", "/api/find/delete/start", "/api/find/delete/resume", "/api/find/delete/cancel",
    "/api/find/delete/plan",             # 회차 계획 바꾸기(2.11.0) — 언제·얼마나 지울지를 정한다
    # 모의 실행(2.6.0) — 지우지는 않지만 스캔 대상을 다시 읽는다. 시작은 로그인한 사람만, 그만두기는 누구나
    "/api/find/delete/dry",
    # 찾은 목록을 서버의 디스크에 저장(2.9.0) — 서버에 파일을 쓴다. 시작은 로그인한 사람만, 그만두기는 누구나
    "/api/find/export/save",
    # 내용 점검(2.14.0) — 파일 내용을 읽는다. 시작·이어 하기·기록 지우기는 로그인한 사람만, 멈춤·그만두기는 누구나
    "/api/check/start", "/api/check/resume", "/api/check/delete",
})


# 서버가 관리하는 작업 비밀번호 상태 키(외부 — 서버 명령 reset-password — 변경을 실행 중 서버가 받아들인다)
OP_RUNTIME_KEYS = ("op_password", "op_password_temp", "op_info_path")


def write_info_md(info_dir: str, data_dir: str, password: str, *, temp: bool = False,
                  name: str = "info.MD", portal: bool = False) -> Optional[str]:
    """비밀번호를 info_dir/<name> 에 기록(권한 600). 반환: 쓴 경로, 실패하면 None.
    portal=True 면 포탈용 안내(파일 이름 portal_info.MD — 엣지와 같은 폴더에서 돌아도 겹치지 않게)."""
    path = os.path.join(info_dir, name)
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    kind = ("임시 비밀번호(서버가 자동 생성)" if temp else "작업 비밀번호")
    body = (
        "# isilon_usage %s 운영 정보\n\n"
        "이 파일은 관리자 비밀번호를 기록합니다. **민감 정보이므로 공유하지 마세요.**\n\n"
        "| 항목 | 값 |\n|---|---|\n"
        "| 버전 | %s |\n| 데이터 폴더 | %s |\n| 기록 폴더 | %s |\n"
        "| %s | `%s` |\n| 갱신 시각 | %s |\n\n"
        "> 보기·스캔 작업은 비밀번호 없이 되고, **설정**과 되돌릴 수 없는 작업(삭제·정리·업그레이드 설치)에\n"
        "> 위 비밀번호가 필요합니다.%s\n"
        "> 잊었다면 서버에서: `python3 -m isilon_usage reset-password %s--data-dir %s`\n"
        "> (새 임시 비밀번호를 만들어 이 파일에 다시 기록합니다.)\n"
    ) % ("포탈" if portal else "엣지",
         __version__, os.path.abspath(data_dir), os.path.abspath(info_dir), kind, password, ts,
         (("\n> 임시 비밀번호입니다 — 로그인 후 **노드·설정 → 계정 · 보안 → 접속 보안**에서 새 비밀번호로 바꾸세요."
           if portal else "\n> 임시 비밀번호입니다 — 로그인 후 **설정 → 보안·연동 → 작업 보호**에서 새 비밀번호로 바꾸세요.")
          if temp else ""),
         "--portal " if portal else "", os.path.abspath(data_dir))
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)   # 처음부터 600(잠깐도 남에게 안 보이게)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(body)
        os.chmod(path, 0o600)
    except OSError:
        return None
    return os.path.abspath(path)


def _keep_owner(path: str, owner) -> None:
    """root 로 실행한 서버 명령이 서비스 계정 파일의 소유자를 root 로 바꾸지 않게 되돌린다."""
    if owner is None or not hasattr(os, "chown"):
        return
    try:
        st = os.stat(path)
        if (st.st_uid, st.st_gid) != owner:
            os.chown(path, owner[0], owner[1])
    except OSError:
        pass


def reset_op_password_file(settings_file: str, data_dir: str, info_dir: Optional[str] = None, *,
                           portal: bool = False) -> Optional[dict]:
    """새 임시 비밀번호를 만들어 info 파일에 쓰고 설정 JSON(엣지 settings.json · 포탈 portal_settings.json)에
    op_password·op_password_temp·op_info_path 만 바꿔 저장한다 — 엣지·포탈·서버 명령 공용(단일 소스).

    info 파일을 먼저 쓴다 — 못 쓰면(권한 등) 비밀번호를 바꾸지 않는다(아무도 모르는 비밀번호가 생기지 않게).
    info_dir 에 못 쓰면 data_dir 에 쓴다. root 로 실행해도 파일 소유자는 원래(서비스 계정)대로 둔다.
    반환: {password, info_path} 또는 None.
    """
    cur = setmod.read_json_with_backup(settings_file) or {}   # 깨졌으면 .bak — 나머지 설정을 날리지 않게
    try:
        st = os.stat(settings_file)
        owner = (st.st_uid, st.st_gid)
    except OSError:
        owner = None
    pw = secrets.token_urlsafe(9)                   # 12자(영문 대소문자·숫자·-_)
    name = "portal_info.MD" if portal else "info.MD"
    path = None
    for d in (info_dir, data_dir):
        if d and os.path.isdir(d):
            path = write_info_md(d, data_dir, pw, temp=True, name=name, portal=portal)
            if path:
                break
    if not path:
        return None
    cur["op_password"] = authmod.store_password(pw, encrypt=bool(cur.get("op_password_encrypted")))
    cur["op_password_temp"] = True
    cur["op_info_path"] = path
    setmod.write_json_atomic(settings_file, cur)
    _keep_owner(settings_file, owner)
    _keep_owner(settings_file + ".bak", owner)
    _keep_owner(path, owner)
    return {"password": pw, "info_path": path}


def _json_bytes(payload) -> bytes:
    """응답 JSON 바이트. 비 UTF-8 파일 이름(서로게이트 문자)이 섞이면 UTF-8 인코딩이 실패해 500 이 났다
    (/api/atime·/api/dups·/api/analyze/status) — 그때는 \\uXXXX 이스케이프로 내보낸다(브라우저가 그대로 복원)."""
    try:
        return json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
    except UnicodeEncodeError:
        return json.dumps(payload, ensure_ascii=True, default=str).encode("ascii")


def _any_str(obj, pred) -> bool:
    """중첩 dict/list 안의 모든 문자열(키 포함)에 pred 가 참인 것이 있으면 참 — 반복(스택)으로 돈다.
    재귀로 돌면 수백 단계 중첩 본문에서 RecursionError 로 응답 없이 연결이 끊겼다(22회차 점검)."""
    stack = [obj]
    while stack:
        o = stack.pop()
        if isinstance(o, str):
            if pred(o):
                return True
        elif isinstance(o, dict):
            for k, v in o.items():
                stack.append(k)
                stack.append(v)
        elif isinstance(o, (list, tuple)):
            stack.extend(o)
    return False


def parse_scan_id(v):
    """요청 본문의 scan_id — 정수(참거짓 제외) 또는 숫자만 든 문자열만. 아니면 None."""
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, str) and re.fullmatch(r"[0-9]{1,19}", v):
        return int(v)
    return None


MAX_JSON_DEPTH = 64


def _json_depth(obj) -> int:
    """중첩 깊이(반복 계산)."""
    best, stack = 0, [(obj, 1)]
    while stack:
        o, d = stack.pop()
        if isinstance(o, dict):
            best = max(best, d)
            stack.extend((v, d + 1) for v in o.values())
        elif isinstance(o, (list, tuple)):
            best = max(best, d)
            stack.extend((v, d + 1) for v in o)
    return best


def _has_nul(obj) -> bool:
    """쿼리/본문 어디든 NUL 문자가 있으면 참(경로로 쓰이면 os 호출이 ValueError)."""
    return _any_str(obj, lambda t: "\x00" in t)


_BAD_SURROGATE = re.compile("[\ud800-\udc7f\udd00-\udfff]")


def _has_bad_surrogate(obj) -> bool:
    """짝 없는 UTF-16 서로게이트(JSON 의 "\\ud800" 등)가 있으면 참. 파일·감사 로그(UTF-8)에 쓸 때 예외가 나
    500·연결 끊김·노드 목록 저장 불능이 됐다(2026-11 퍼징). 단 U+DC80~U+DCFF 는 UTF-8 이 아닌 실제 파일 이름을
    나타내는 값(surrogateescape)이라 허용한다 — 화면이 그 경로로 스캔·탐색을 요청할 수 있어야 한다."""
    return _any_str(obj, lambda t: bool(_BAD_SURROGATE.search(t)))


MAX_JSON_BODY = 4 * 1024 * 1024         # JSON 본문 상한(메모리·CPU 폭주 방지 — 16MB 본문 하나가 인증 전에 7초를 잡았다, 27회차)
MAX_BUNDLE_BODY = 512 * 1024 * 1024     # 업그레이드 번들 상한


def _row_get(row, key):
    """sqlite3.Row·dict 공통으로 키 값(없으면 None)."""
    try:
        return row[key]
    except (KeyError, IndexError):
        return None


def _truthy(v) -> bool:
    """JSON 불리언 옵션 해석 — 문자열 "false"/"no"/"0"/"off"/"" 는 거짓(예전엔 bool("false")=참이라
    API 로 auto_restart:"false" 를 보내면 반복 스캔이 켜졌다 — 2026-11 리뷰)."""
    if isinstance(v, str):
        return v.strip().lower() not in ("", "0", "false", "no", "off", "n", "f")
    return bool(v)

class _ChunkedWriter:
    """응답 쓰기를 1MB 조각으로 — 소켓 시간 제한(timeout)은 sendall '한 번' 전체에 걸려, 큰 본문(백업·릴리스·에이전트
    묶음 다운로드, 큰 JSON)을 한 번에 쓰면 꾸준히 받는 느린 클라이언트도 120초 뒤 잘렸다(21회차 점검)."""
    CHUNK = 1 << 20

    def __init__(self, w):
        self._w = w

    def write(self, b):
        n = len(b)
        if n <= self.CHUNK:
            return self._w.write(b)
        mv = memoryview(b)
        for i in range(0, n, self.CHUNK):
            self._w.write(mv[i:i + self.CHUNK])
        return n

    def __getattr__(self, name):
        return getattr(self._w, name)


def safe_cwd() -> str:
    """작업 폴더(지워졌으면 '/') — 설치 스크립트가 설치 폴더를 바꾸면 옛 작업 폴더가 사라져 os.getcwd() 가 예외였다."""
    try:
        return os.getcwd()
    except OSError:
        return "/"


def cross_site_post(handler) -> bool:
    """다른 사이트(출처)에서 온 브라우저 POST 인지. 브라우저는 교차 출처 POST 에 Origin 을 반드시 붙인다 —
    Origin 의 호스트가 이 서버(Host) 와 다르면(또는 'null' — 샌드박스 iframe 등) 거부한다. Content-Type 검사만으로는
    본문 없는 POST(전체 중단 등)를 막지 못했다(21회차 점검). 스크립트·포탈(Origin 없음)은 영향 없음."""
    origin = (handler.headers.get("Origin") or "").strip()
    if not origin:
        return False
    # 화면(대시보드·포탈)이 모든 POST 에 붙이는 표시 헤더 — 다른 사이트는 사전 확인 없이 붙일 수 없고 이 서버는
    # 사전 확인(OPTIONS)을 승인하지 않으므로, 있으면 같은 화면이다. Host 를 바꾸는 프록시 뒤에서도 동작(22회차 점검).
    if (handler.headers.get("X-Requested-With") or "").strip():
        return False
    if origin.lower() == "null":
        return True
    try:
        o_host = (urlparse(origin).netloc or "").lower()
    except ValueError:
        return True
    hosts = {(handler.headers.get("Host") or "").strip().lower()}
    for xf in (handler.headers.get("X-Forwarded-Host") or "").split(","):   # 프록시 체인: 'a, b'
        hosts.add(xf.strip().lower())
    hosts.discard("")
    return o_host not in hosts


def is_json_ctype(ctype) -> bool:
    """Content-Type 의 미디어 타입이 application/json 인지(매개변수 charset 등은 허용)."""
    return str(ctype or "").split(";", 1)[0].strip().lower() == "application/json"


def read_json_body(handler):
    """요청 본문을 JSON 객체로 읽는다(엣지·포탈 공용). 반환: (dict, None) 또는 ({}, (HTTP 상태, 사유)).

    예전엔 너무 크거나·잘렸거나·JSON 이 아니거나·객체가 아닌(예: 배열) 본문을 조용히 {} 로 바꾸거나
    (배열이면) 처리 중 500 을 냈다 — 빈 본문으로 작업이 진행될 수 있었다(2026-11 리뷰)."""
    if "chunked" in (handler.headers.get("Transfer-Encoding") or "").lower():
        return {}, (411, "chunked 본문은 지원하지 않습니다 — Content-Length 를 보내세요")
    raw_len = handler.headers.get("Content-Length")
    if raw_len in (None, ""):
        return {}, None
    try:
        length = int(raw_len)
    except (TypeError, ValueError, OverflowError):
        return {}, (400, "Content-Length 가 올바르지 않습니다")
    if length < 0:
        return {}, (400, "Content-Length 가 올바르지 않습니다")
    if length == 0:
        return {}, None
    if length > MAX_JSON_BODY:
        return {}, (413, "본문이 너무 큽니다(최대 %dMB)" % (MAX_JSON_BODY // (1024 * 1024)))
    # 본문이 있으면 JSON 요청만 받는다 — 다른 사이트의 <form enctype=text/plain> 은 application/json 을 보낼 수
    # 없으므로, 로그인이 필요 없는 POST(스캔 시작·전체 중단 등)도 사이트 간 위조(CSRF)로 실행되지 않는다.
    # 미디어 타입이 정확히 application/json 이어야 한다 — 예전엔 '포함'만 봐서 'text/plain; x=application/json'
    # (브라우저가 사전 확인 없이 다른 사이트에서 보낼 수 있는 값)과 Content-Type 없음(타입 없는 Blob)이 통과했다(21회차 점검).
    if not is_json_ctype(handler.headers.get("Content-Type")):
        return {}, (415, "JSON 요청만 받습니다(Content-Type: application/json)")
    try:
        raw = handler.rfile.read(length)
    except (OSError, ValueError):
        return {}, (400, "본문을 읽지 못했습니다")
    if len(raw) < length:
        return {}, (400, "본문이 잘렸습니다(%d/%d 바이트)" % (len(raw), length))
    try:
        val = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError, RecursionError):   # 아주 깊은 중첩 → RecursionError(연결이 끊겼다)
        return {}, (400, "JSON 형식이 아닙니다")
    if not isinstance(val, dict):
        return {}, (400, "JSON 객체({...})만 받습니다")
    # 깊이·NUL·짝 없는 서로게이트를 한 번에 훑는다 — 예전엔 세 번 따로 돌아 큰 본문에서 CPU 를 세 배 썼다(27회차 점검)
    depth, nul, bad = _scan_body(val)
    if depth > MAX_JSON_DEPTH:   # 수백 단계 중첩은 뒤(저장·감사)에서 재귀 한도에 걸린다 — 받지 않는다
        return {}, (400, "JSON 중첩이 너무 깊습니다(최대 %d 단계)" % MAX_JSON_DEPTH)
    if nul:
        return {}, (400, "요청에 NUL 문자가 있습니다")
    if bad:
        return {}, (400, "요청에 잘못된 문자(짝 없는 서로게이트)가 있습니다")
    return val, None


def _scan_body(obj):
    """(최대 깊이, NUL 있음, 짝 없는 서로게이트 있음) — 반복 한 번으로. 깊이가 한도를 넘으면 거기서 멈춘다."""
    best, nul, bad = 0, False, False
    stack = [(obj, 1)]
    srch = _BAD_SURROGATE.search
    while stack:
        o, d = stack.pop()
        if isinstance(o, str):
            if not nul and "\x00" in o:
                nul = True
            if not bad and srch(o):
                bad = True
        elif isinstance(o, dict):
            if d > best:
                best = d
                if best > MAX_JSON_DEPTH:
                    break
            for k, v in o.items():
                stack.append((k, d + 1))
                stack.append((v, d + 1))
        elif isinstance(o, (list, tuple)):
            if d > best:
                best = d
                if best > MAX_JSON_DEPTH:
                    break
            stack.extend((v, d + 1) for v in o)
    return best, nul, bad


def reset_op_password(data_dir: str, info_dir: Optional[str] = None) -> Optional[dict]:
    """엣지용: settings.json 의 작업 비밀번호를 새 임시 비밀번호로(info.MD). 반환: {password, info_path, settings}."""
    res = reset_op_password_file(setmod.settings_path(data_dir), data_dir, info_dir)
    if res is None:
        return None
    res["settings"] = setmod.load(data_dir)
    return res


def _public_settings(s: dict) -> dict:
    """화면/응답용 설정 — 비밀번호는 노출하지 않고 설정 여부만 알린다."""
    out = dict(s)
    out["smtp_password"] = ""
    out["smtp_password_set"] = bool((s or {}).get("smtp_password"))
    out["api_token"] = ""
    out["api_token_set"] = bool((s or {}).get("api_token"))
    out["op_password"] = ""
    out["op_password_set"] = bool((s or {}).get("op_password"))
    out["isilon_password"] = ""
    out["isilon_password_set"] = bool((s or {}).get("isilon_password"))
    out["powerstore_password"] = ""
    out["powerstore_password_set"] = bool((s or {}).get("powerstore_password"))
    out["ask_llm_key"] = ""
    out["ask_llm_key_set"] = bool((s or {}).get("ask_llm_key"))
    out["upgrade_token"] = ""
    out["upgrade_token_set"] = bool((s or {}).get("upgrade_token"))
    sa = []
    for a in ((s or {}).get("storage_arrays") or []):
        if not isinstance(a, dict):
            continue
        b = dict(a)
        b["password"] = ""
        b["password_set"] = bool(a.get("password"))
        b["url"] = netutil.mask_url_secret(a.get("url"))
        # 옛 설정은 주소를 id 로 썼다 — id 로 토큰이 새지 않게(29회차). 주소 모양('://')일 때만 가린다 — 'prod@dc1' 같은
        # 이름까지 '***' 가 돼, 저장하면 두 어레이가 한 id 로 합쳐지고 비밀번호가 바뀌었다(30회차 점검)
        _aid = str(a.get("id") or "")
        if "://" in _aid or (_aid and _aid == str(a.get("url") or "")):   # 주소를 그대로 id 로 쓴 옛 항목(스킴 없어도, 31회차)
            b["id"] = netutil.mask_url_secret(_aid)
        sa.append(b)
    out["storage_arrays"] = sa
    # URL 속 비밀값(웹훅 경로·사용자 정보·쿼리 토큰)도 가린다 — 이 응답은 인증 없이 읽힌다(27회차 보안 점검).
    # 가린 값이 그대로 저장 요청에 돌아오면 update_settings 가 원래 값을 유지한다(_unmask_settings).
    for _k, _hp in _URL_SECRET_KEYS:
        if _k in out:
            out[_k] = netutil.mask_url_secret(out.get(_k), _hp)
    return out


# (설정 키, 경로까지 가릴지) — 웹훅은 경로 자체가 비밀(예: Slack services/T…/B…/토큰)
_URL_SECRET_KEYS = (("notify_webhook", True), ("ask_llm_endpoint", False), ("upgrade_url", False),
                    ("isilon_url", False), ("powerstore_url", False))


def _list_conflict(base: dict, cur: dict, new: dict):
    """목록 설정(예약·어레이·마운트)을 화면이 불러온 뒤 다른 곳에서 바꿨는가 — 바꿨으면 그 이름, 아니면 None.

    목록은 통째로 바꾸므로, 다른 탭·다른 사람이 그 사이 추가한 항목이 늦게 저장한 쪽에 의해 말없이 지워졌다(29회차 점검).
    비교는 항목의 정체(예약=경로+주기 단위, 어레이=id, 마운트=경로)만 — 런타임 값(마지막 실행 등)·서식 차이는 무시."""
    def _sched(xs):
        out = []
        for sc in xs or []:
            if isinstance(sc, dict):
                ps = sc.get("paths") if isinstance(sc.get("paths"), list) else [sc.get("path")]
                out.append(repr((tuple(os.path.abspath(str(p)) for p in ps if str(p or "").strip()), str(sc.get("unit") or ""))))
        return sorted(out)

    def _arr(xs):
        return sorted(netutil.mask_url_secret(str(a.get("id") or "")) for a in (xs or []) if isinstance(a, dict))

    def _mnt(xs):
        return sorted(str(x).strip().rstrip("/") or "/" for x in (xs or []) if str(x or "").strip())
    for k, fn, label in (("schedules", _sched, "예약 목록"), ("storage_arrays", _arr, "스토리지 어레이 목록"),
                         ("mount_bases", _mnt, "허용 경로 목록")):
        if k in base and k in new and isinstance(base.get(k), list):
            try:
                if fn(base.get(k)) != fn((cur or {}).get(k)):
                    return label
            except Exception:   # noqa: BLE001 — 비교 실패는 충돌로 보지 않는다(저장을 막지 않게)
                continue
    return None


def _unmask_settings(new: dict, cur: dict):
    """화면이 받은 '가린 값'을 그대로 돌려보내면 저장된 원래 값으로 되돌린다(제자리 수정).

    가린 주소의 일부만 고쳐 보내면(예: 호스트만 바꿈) '***' 가 그대로 저장돼 주소가 깨졌다(28회차 점검) —
    그때는 오류 문구를 돌려준다(주소 전체를 다시 입력하라는 안내). 문제없으면 None."""
    for _k, _hp in _URL_SECRET_KEYS:
        if _k in new:
            new[_k] = netutil.keep_masked(new.get(_k), (cur or {}).get(_k), _hp)
            if netutil.is_masked_leftover(new.get(_k), (cur or {}).get(_k)):
                return "%s: 가려진(***) 주소의 일부만 바꿀 수 없습니다 — 주소 전체를 다시 입력하세요." % _k
    if isinstance(new.get("storage_arrays"), list):
        olds = [a for a in ((cur or {}).get("storage_arrays") or []) if isinstance(a, dict)]
        for a in new["storage_arrays"]:
            if not isinstance(a, dict) or not isinstance(a.get("url"), str):
                continue
            # id·이름으로만 찾는다 — 가린 주소로 찾으면, 그 주소를 손으로 입력한 새 어레이가 옛 어레이의 비밀 주소·
            # 비밀번호를 물려받았다(28회차 점검)
            # 같은 id·이름이 여럿이면(이름 중복 허용) 가린 주소가 일치하는 쪽을 먼저(29회차 점검)
            _mu = a["url"].strip()
            _cand = ([o for o in olds if a.get("id") and o.get("id") == a.get("id")]
                     or [o for o in olds if a.get("id") and netutil.MASK in str(a.get("id"))
                         and netutil.mask_url_secret(o.get("id")) == a.get("id")
                         and netutil.mask_url_secret(o.get("url")) == a["url"].strip()]
                     or [o for o in olds if a.get("name") and o.get("name") == a.get("name")])
            old = next((o for o in _cand if netutil.mask_url_secret(o.get("url")) == _mu), None) or (_cand[0] if _cand else None)
            if old is not None and a.get("id") and netutil.MASK in str(a.get("id")):
                a["id"] = old.get("id")                  # 가린 id 는 원래 id 로
            if old is not None:
                a["url"] = netutil.keep_masked(a["url"], old.get("url"))
            if netutil.is_masked_leftover(a.get("url"), (old or {}).get("url")):
                return "스토리지 어레이 주소: 가려진(***) 주소의 일부만 바꿀 수 없습니다 — 주소 전체를 다시 입력하세요."
    return None


def _idle_resources() -> dict:
    """스캔이 없을 때(유휴) 대시보드에 보여줄 라이브 시스템 자원(메모리·CPU·디스크)."""
    out: dict = {}
    try:
        samp = monmod.collect(os.getpid(), None).as_dict()
        out["resources"] = {"latest": samp, "series": [samp], "peak_scanner_rss": 0,
                            "peak_du_rss": 0, "peak_mem_percent": samp.get("mem_percent", 0)}
        ft = fu = ff = 0
        try:
            v = os.statvfs("/")
            ft = v.f_blocks * v.f_frsize
            ff = v.f_bavail * v.f_frsize
            fu = ft - (v.f_bfree * v.f_frsize)
        except OSError:
            pass
        out["idle_fs"] = {"fs_total_bytes": ft, "fs_used_bytes": fu, "fs_free_bytes": ff}
    except Exception:  # noqa: BLE001 — 자원 수집 실패가 상태 응답을 막지 않음
        pass
    return out


def build_status(conn, run_id: Optional[int], *, samples: int = 150, top: int = 20,
                 prev_total_dirs: Optional[int] = None, prev_total_files: Optional[int] = None) -> dict:
    """대시보드가 한 번의 폴링으로 쓸 수 있는 통합 상태 객체를 만든다."""
    if run_id is None:
        run_id = dbmod.latest_run_id(conn)
    if run_id is None:
        return dict({"ok": False, "reason": "no_runs",
                     "have_psutil": monmod.have_psutil()}, **_idle_resources())

    run = dbmod.get_run(conn, run_id)
    if run is None:
        return {"ok": False, "reason": "run_not_found", "run_id": run_id}

    r = dict(run)
    now = time.time()
    started = r.get("started_at") or now
    finished = r.get("finished_at")
    elapsed = (finished or now) - started

    total_dirs = r.get("total_dirs") or 0
    discovered = r.get("discovered_dirs") or 0
    if r.get("phase") == "discovering" and not finished:
        # 1단계엔 전체 수를 아직 모른다 — 관리 DB 처럼 '지금까지 찾은 수'로 맞춘다. 재개한 스캔은 멈출 때 기록된
        # 옛 값(예: 200)이 그대로 남아 찾은 313개와 어긋나 보였다(17회차 점검).
        total_dirs = discovered
        r["total_dirs"] = discovered
    processed = r.get("processed_dirs") or 0
    scanned_bytes = r.get("scanned_bytes") or 0
    fs_total = r.get("fs_total_bytes") or 0
    fs_used = r.get("fs_used_bytes") or 0

    # 진행률 계산
    if r["phase"] == "discovering":
        # 탐색 단계: 전체 디렉터리 수를 아직 모르므로 사용량(%)으로 진행 표현
        dir_progress = None
    else:
        dir_progress = _safe_pct(processed, total_dirs or discovered)

    # 처리 속도 / ETA (집계 단계 기준)
    # 활성 시간(일시정지 갭 제외) 기준 — 재개한 스캔의 남은 시간이 쉬던 시간만큼 부풀지 않게(홈·포탈과 같은 계산)
    _act = float(r.get("elapsed_accum") or 0)
    if _act > 0 and not finished and r.get("status") in ("discovering", "sizing"):
        _act += max(0.0, now - float(r.get("updated_at") or now))
    _p, _e = mgrmod.sizing_window(r, _act if _act > 0 else elapsed)
    eta = mgrmod.estimate_eta_seconds(r["phase"], _p, total_dirs, discovered, _e, prev_total_dirs,
                                      already=int(r.get("sizing_from_processed") or 0)
                                      if (r["phase"] == "sizing" and r.get("sizing_from_active") is not None) else 0,
                                      prev_total_files=prev_total_files, files_done=r.get("total_files"),
                                      backend=r.get("backend"))
    if r.get("backend") == "pscan" and not finished:
        # pscan 의 처리 수는 작업 단위 수 — 진행률(%)은 지난 완료 스캔 파일 수 대비로(없으면 표시 안 함)
        dir_progress = mgrmod.files_progress(prev_total_files, r.get("total_files"))

    # 최신 자원 샘플 + 시계열(스파크라인용). 구버전 DB(scanner_cpu/du_cpu 없음) 호환.
    _cols = ("ts, mem_percent, mem_used, mem_total, swap_used, cpu_percent, "
             "load1, scanner_rss, du_rss, du_pid, scanner_cpu, du_cpu")
    try:
        sample_rows = conn.execute(
            f"SELECT {_cols} FROM resource_samples WHERE run_id=? ORDER BY id DESC LIMIT ?",
            (run_id, samples),
        ).fetchall()
    except Exception:
        sample_rows = conn.execute(
            """SELECT ts, mem_percent, mem_used, mem_total, swap_used, cpu_percent,
                      load1, scanner_rss, du_rss, du_pid
               FROM resource_samples WHERE run_id=? ORDER BY id DESC LIMIT ?""",
            (run_id, samples),
        ).fetchall()
    series = [dict(s) for s in reversed(sample_rows)]
    recorded_latest = series[-1] if series else None
    latest = recorded_latest

    # 스캔이 "진행 중"이고 대시보드 서버가 스캐너와 같은 호스트에서 돌고 있으면,
    # 헤드라인 게이지(시스템 메모리/CPU/스캐너 RSS)를 매 폴링마다 실시간으로
    # 즉석 수집한다. SQLite 락 경합과 무관하게 항상 최신 값을 보여주기 위함이다.
    # (du 프로세스 메모리는 서버가 실시간으로 알 수 없어 최근 기록값을 사용)
    # 다른 호스트이거나 스캔이 끝난 경우에는 기록된 마지막 샘플을 그대로 쓴다.
    active = r["status"] in ("discovering", "sizing")
    same_host = bool(r.get("hostname")) and r.get("hostname") == socket.gethostname()
    if (active and same_host) or recorded_latest is None:
        try:
            pid = r.get("scanner_pid") or os.getpid()
            live = monmod.collect(int(pid), None).as_dict()
            if recorded_latest:
                live["du_rss"] = recorded_latest.get("du_rss", 0)
                live["du_pid"] = recorded_latest.get("du_pid")
                # 프로세스별 CPU% 는 델타 기반이라 즉석 수집이 어려워 최근 기록값 사용
                live["scanner_cpu"] = recorded_latest.get("scanner_cpu", 0)
                live["du_cpu"] = recorded_latest.get("du_cpu", 0)
            latest = live
            if recorded_latest is not None:
                series = series + [live]  # 차트의 마지막 점도 실시간으로
        except Exception:
            latest = recorded_latest

    peak = conn.execute(
        """SELECT COALESCE(MAX(scanner_rss),0) AS s, COALESCE(MAX(du_rss),0) AS d,
                  COALESCE(MAX(mem_percent),0) AS m
           FROM resource_samples WHERE run_id=?""",
        (run_id,),
    ).fetchone()

    # 상위 디렉터리(용량순). 집계 전이면 own_bytes 기준으로 대체 표시.
    # top<=0 이면 건너뛴다(대시보드는 /api/topdirs 를 따로 쓰므로, 거대 DB 에서
    # 매 폴링마다 전체 정렬하는 이 쿼리를 생략해 /api/status 를 빠르게 유지).
    if top and int(top) > 0:
        top_rows = conn.execute(
            """SELECT id, path, name, depth, file_count, subdir_count,
                      own_bytes, total_bytes, total_files, status
               FROM directories WHERE run_id=?
               ORDER BY (CASE WHEN total_bytes>0 THEN total_bytes ELSE own_bytes END) DESC
               LIMIT ?""",
            (run_id, int(top)),
        ).fetchall()
        top_dirs = [dict(t) for t in top_rows]
    else:
        top_dirs = []

    return {
        "ok": True,
        "run_id": run_id,
        "version": __version__,
        "have_psutil": monmod.have_psutil(),
        "server_time": now,
        "run": {
            "root_path": r["root_path"],
            "status": r["status"],
            "phase": r["phase"],
            "backend": r["backend"],
            "size_mode": r["size_mode"],
            "started_at": started,
            "finished_at": finished,
            "updated_at": r.get("updated_at"),   # 마지막 진행 갱신(하트비트)
            "session_started_at": r.get("session_started_at"),  # 이번(재시작) 세션 시작
            "elapsed_accum": r.get("elapsed_accum") or 0,       # 모든 세션 누적 활성시간
            "elapsed": elapsed,
            "discovered_dirs": discovered,
            "total_dirs": total_dirs,
            "processed_dirs": processed,
            "error_dirs": r.get("error_dirs") or 0,
            "scanned_bytes": scanned_bytes,
            "total_files": r.get("total_files") or 0,
            "current_dir": r.get("current_dir"),
            "worker_dirs": _parse_worker_dirs(r.get("worker_dirs")),
            "current_depth": r.get("current_depth") or 0,
            "max_depth": r.get("max_depth") or 0,
            "workers": r.get("workers") or 0,             # 설정된 동시 스캔 스레드 수
            "active_workers": r.get("active_workers") or 0,  # 현재 병렬 처리 중인 워커 수
            # 마운트 읽기전용: -1=확인 안 함(설정 끔), 0=쓰기가능, 1=읽기전용
            "mount_readonly": (r.get("mount_readonly") is not None
                               and int(r.get("mount_readonly")) == 1),
            "readonly_checked": (r.get("mount_readonly") is not None
                                 and int(r.get("mount_readonly")) >= 0),
            "fs_total_bytes": fs_total,
            "fs_used_bytes": fs_used,
            "fs_free_bytes": r.get("fs_free_bytes") or 0,
            "scanner_pid": r.get("scanner_pid"),
            "error": r.get("error"),
            # 멈춘 자료 집계(부분 집계) 시각 — 있으면 total_bytes 는 재개 전 하한값(완전 집계가 끝나면 지워짐)
            "partial_agg_at": r.get("partial_agg_at"),
        },
        "progress": {
            "dir_progress_pct": dir_progress,
            "disk_verified_pct_of_used": _safe_pct(scanned_bytes, fs_used),
            "disk_verified_pct_of_total": _safe_pct(scanned_bytes, fs_total),
            "eta_seconds": eta,
            "eta_basis": (("prev_files" if r.get("backend") == "pscan" else
                           ("prev_scan" if r["phase"] == "discovering" else "rate")) if eta is not None else None),
        },
        "resources": {
            "latest": latest,
            "series": series,
            "peak_scanner_rss": int(peak["s"]) if peak else 0,
            "peak_du_rss": int(peak["d"]) if peak else 0,
            "peak_mem_percent": float(peak["m"]) if peak else 0.0,
        },
        "top_dirs": top_dirs,
    }


def _dir_extra_cols(conn) -> str:
    """디렉터리별 소요 시간·제외 수 칸(스키마 14) — 옛 per-run DB 에는 없으니 있을 때만 읽는다."""
    try:
        have = {r[1] for r in conn.execute("PRAGMA table_info(directories)")}
    except Exception:  # noqa: BLE001
        return ""
    return (", scan_secs, total_scan_secs, excluded_count"
            if {"scan_secs", "total_scan_secs", "excluded_count"} <= have else "")


def list_children(conn, run_id: int, parent_id: Optional[int], *, limit: int = 200) -> dict:
    # 정렬은 화면에 보이는 크기(집계 전이면 own_bytes)로 — total_bytes 만 보면 집계 전 큰 폴더가 '나머지'로 숨었다
    _sz = "(CASE WHEN total_bytes>0 THEN total_bytes ELSE own_bytes END)"
    _cols = ("SELECT id, path, name, depth, file_count, subdir_count, own_bytes, total_bytes, total_files, status, error"
             + _dir_extra_cols(conn) + " FROM directories WHERE run_id=? AND ")
    if parent_id is None:
        rows = conn.execute(_cols + "parent_id IS NULL ORDER BY " + _sz + " DESC LIMIT ?", (run_id, limit + 1)).fetchall()
    else:
        rows = conn.execute(_cols + "parent_id=? ORDER BY " + _sz + " DESC LIMIT ?",
                            (run_id, parent_id, limit + 1)).fetchall()
    rows = list(rows)
    out = {"ok": True, "children": [dict(r) for r in rows[:limit]]}
    if len(rows) > limit:
        # 상위 limit 개만 보낸다 — 나머지가 있다는 것과 그 합을 함께 알려, 화면이 잘린 목록을 전체처럼(비율 합 100%)
        # 보이지 않게 한다(18회차 점검: 하위 300개 중 200개만, 아무 표시 없이).
        shown_b = sum(int(r["total_bytes"] or r["own_bytes"] or 0) for r in rows[:limit])
        shown_f = sum(int(r["total_files"] or r["file_count"] or 0) for r in rows[:limit])
        par = None
        if parent_id is not None:
            par = conn.execute("SELECT status, own_bytes, total_bytes, file_count, total_files, subdir_count "
                               "FROM directories WHERE run_id=? AND id=?", (run_id, parent_id)).fetchone()
        if par is not None and par["status"] == "done" and int(par["total_bytes"] or 0) > 0 and int(par["subdir_count"] or 0) > limit:
            # 집계가 끝난 부모면 그 합에서 바로 — 자식이 수백만인 폴더에서 매 요청 전체 합산(0.36초)을 피한다(19회차 점검)
            n = int(par["subdir_count"])
            ch_b = int(par["total_bytes"]) - int(par["own_bytes"] or 0)
            ch_f = int(par["total_files"] or 0) - int(par["file_count"] or 0)
        else:
            cond = "parent_id IS NULL" if parent_id is None else "parent_id=?"
            args = (run_id,) if parent_id is None else (run_id, parent_id)
            agg = conn.execute("SELECT COUNT(*) AS n, COALESCE(SUM(" + _sz + "),0) AS b, "
                               "COALESCE(SUM(CASE WHEN total_files>0 THEN total_files ELSE file_count END),0) AS f "
                               "FROM directories WHERE run_id=? AND " + cond, args).fetchone()
            n, ch_b, ch_f = int(agg["n"]), int(agg["b"]), int(agg["f"])
        out.update(truncated=True, total_count=n, rest_count=max(0, n - limit),
                   rest_bytes=max(0, ch_b - shown_b), rest_files=max(0, ch_f - shown_f))
    if parent_id is not None:
        # 비중(%)의 분모 = 부모 폴더 합계(이 폴더의 파일 포함) — 파이와 같은 정의(34회차 점검: 트리 7.0% vs 파이 6.3%)
        _pt = conn.execute("SELECT total_bytes FROM directories WHERE run_id=? AND id=?", (run_id, parent_id)).fetchone()
        if _pt is not None and int(_pt["total_bytes"] or 0) > 0:
            out["parent_total"] = int(_pt["total_bytes"])
    return out


# 상위 디렉터리 표의 정렬 가능한 컬럼(화이트리스트 — SQL 주입 방지)
_TOP_SORT_COLS = {
    "size": "(CASE WHEN total_bytes>0 THEN total_bytes ELSE own_bytes END)",
    "own": "own_bytes",
    "files": "(CASE WHEN total_files>0 THEN total_files ELSE file_count END)",
    "subdirs": "subdir_count",
    "depth": "depth",
    "path": "path",
    # 디렉터리별 스캔 소요 시간(하위 포함, 작업 시간) — 오래 걸린 폴더 찾기(사용자 요청)
    "secs": "COALESCE(total_scan_secs, scan_secs, 0)",
}


def list_top_dirs(conn, run_id, *, under_id=None, rel_depth=None,
                  sort="size", order="desc", limit=50) -> dict:
    """용량 상위 디렉터리를 조건에 맞춰 돌려준다.

    - under_id: 이 디렉터리 하위로만 한정(없으면 스캔 루트 전체).
    - rel_depth: 기준(루트 또는 under) 대비 상대 깊이. 1=직속 자식, 2=손자… .
                 0/None 이면 깊이 제한 없이 하위 전체.
    - sort/order: 정렬 컬럼(_TOP_SORT_COLS)과 방향(asc/desc).
    """
    _extra = _dir_extra_cols(conn)
    if str(sort) == "secs" and not _extra:
        sort = "size"                       # 옛 DB(소요 시간 칸 없음)
    sort_expr = _TOP_SORT_COLS.get(str(sort), _TOP_SORT_COLS["size"])
    order_sql = "ASC" if str(order).lower() == "asc" else "DESC"
    _cols = ("id, path, name, depth, file_count, subdir_count, "
             "own_bytes, total_bytes, total_files, status, error" + _extra)   # 읽기 오류 표시(34회차 점검: '완료 0 B'로만 보임)

    where = ["run_id=?"]
    params = [run_id]
    under_depth = 0
    under_path = None
    parent = None   # 자식들을 나열하는 기준 디렉터리(파이/요약에서 개수·자기파일 용량 사용)
    if under_id is not None:
        urow = conn.execute(
            "SELECT " + _cols + " FROM directories WHERE run_id=? AND id=?",
            (run_id, under_id),
        ).fetchone()
        if urow is not None:
            parent = dict(urow)
            under_depth = int(urow["depth"])
            under_path = urow["path"]
    else:
        rrow = conn.execute(
            "SELECT " + _cols + " FROM directories WHERE run_id=? AND parent_id IS NULL "
            "ORDER BY depth ASC, id ASC LIMIT 1", (run_id,),
        ).fetchone()
        if rrow is not None:
            parent = dict(rrow)
    try:
        rel = int(rel_depth or 0)
    except (TypeError, ValueError, OverflowError):
        rel = 0
    if rel == 1 and parent is not None:
        # 직속 자식: parent_id 인덱스(idx_dir_run_parent)로 바로 찾는다. 예전엔 path LIKE + depth 로
        # 그 깊이의 '전체 행'을 훑었다(측정: 30만 행 합성 DB 에서 직속 1,000개 조회 44ms → 0.6ms).
        where.append("parent_id=?")
        params.append(int(parent["id"]))
    else:
        if under_path is not None:
            # 하위 전체/손자 이하: 경로 범위 조건 — UNIQUE(run_id, path) 인덱스로 하위 구간만 읽는다.
            # (LIKE ... ESCAPE 는 인덱스를 못 써 run 의 전체 행을 훑었다.) '/'(0x2F) 다음 문자가 '0'(0x30)
            # 이므로 base+'/' 로 시작하는 모든 경로는 base+'/' 와 base+'0' 사이에 있다.
            base = under_path.rstrip("/")
            where.append("path > ? AND path < ?")
            params.extend([base + "/", base + "0"])
        if rel:
            where.append("depth=?")
            params.append(under_depth + rel)

    params.append(int(limit))
    rows = conn.execute(
        "SELECT " + _cols + " FROM directories "
        "WHERE " + " AND ".join(where) +
        " ORDER BY " + sort_expr + " " + order_sql + ", id ASC LIMIT ?",
        params,
    ).fetchall()
    return {"ok": True, "rows": [dict(r) for r in rows], "parent": parent,
            "under_id": under_id, "under_path": under_path,
            "under_depth": under_depth, "sort": sort, "order": order_sql.lower()}


_SLOW_CACHE: dict = {}      # (db 경로, run_id, 파일 mtime) → 결과 — 끝난 스캔만(값이 안 바뀐다)
_SLOW_CACHE_MAX = 16


def slow_dirs(conn, run_id: int, *, limit: int = 5, cand: int = 300, dominate: float = 0.6,
              own_only: bool = False) -> dict:
    """오래 걸린 폴더 — 훑는 데 든 시간(하위 포함 작업 시간)이 긴 폴더. 시간이 한 줄기로 몰리면(루트→NFS→airflow→logs)
    위쪽은 모두 같은 원인이라, 하위 폴더 하나가 그 시간의 dominate 이상을 차지하면 위 폴더는 빼고 그 하위를 보인다
    → '원인 폴더'만 남는다. 이미 보인 폴더의 하위도 다시 보이지 않는다. 스캔 루트는 뺀다.
    own_only(진행 중 — 하위 합(total_scan_secs)이 아직 일부만 있음): 단위가 섞이지 않게 자기 시간(scan_secs)만 보고,
    자기 시간끼리는 겹치지 않으니 위·아래 거르기도 하지 않는다. 옛 DB(소요 시간 칸 없음)는 supported=False."""
    if not _dir_extra_cols(conn):
        return {"ok": True, "rows": [], "supported": False}
    _s = "COALESCE(scan_secs, 0)" if own_only else "COALESCE(total_scan_secs, scan_secs, 0)"
    rows = [dict(r) for r in conn.execute(
        "SELECT id, parent_id, path, depth, own_bytes, total_bytes, file_count, total_files, status, "
        + _s + " AS secs FROM directories WHERE run_id=? AND parent_id IS NOT NULL AND " + _s + " > 0 "
        "ORDER BY secs DESC, id ASC LIMIT ?", (run_id, int(cand))).fetchall()]
    by_id = {r["id"]: r for r in rows}
    explained = set()
    for r in (() if own_only else rows):
        p = by_id.get(r["parent_id"])
        if p is not None and p["secs"] > 0 and r["secs"] >= dominate * p["secs"]:
            explained.add(p["id"])
    out: list = []
    for r in rows:                      # 시간 많은 순 — 이미 보인 폴더의 하위는 그 안에 든 시간이라 또 보이지 않는다
        if r["id"] in explained:
            continue
        if not own_only and any(r["path"].startswith(k["path"].rstrip("/") + "/") for k in out):
            continue
        out.append(r)
        if len(out) >= max(1, int(limit)):
            break
    root = (None if own_only else
            conn.execute("SELECT " + _s + " FROM directories WHERE run_id=? AND parent_id IS NULL "
                         "ORDER BY depth ASC, id ASC LIMIT 1", (run_id,)).fetchone())
    return {"ok": True, "supported": True, "rows": out, "own_only": bool(own_only),
            "root_secs": float(root[0] or 0) if root else 0.0}


def search_dirs(pconn, run_id: int, q: str, *, limit: int = 200) -> dict:
    # 완료된 스캔은 total_bytes 가 다 채워져 있어 그 인덱스 순서로 훑다가 limit 개에서 멈출 수 있다 — 화면 크기 식(CASE)
    # 정렬은 인덱스를 못 써 일치하는 모든 행을 정렬해 흔한 검색어가 1ms → 100ms 로 느려졌다(24회차 성능 점검).
    # 집계 전(진행·멈춤)만 화면 크기 식으로 정렬한다.
    try:
        _st = pconn.execute("SELECT status FROM scan_runs WHERE id=?", (run_id,)).fetchone()
        _done = bool(_st) and _st[0] == "done"
    except Exception:  # noqa: BLE001
        _done = False
    _order = "total_bytes" if _done else "(CASE WHEN total_bytes>0 THEN total_bytes ELSE own_bytes END)"
    rows = pconn.execute(
        """SELECT id, path, name, depth, file_count, subdir_count,
                  own_bytes, total_bytes, total_files, status""" + _dir_extra_cols(pconn) + """
           FROM directories WHERE run_id=? AND path LIKE ? ESCAPE '\\'
           ORDER BY """ + _order + """ DESC LIMIT ?""",
        (run_id, "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%", limit + 1),
    ).fetchall()
    return {"ok": True, "results": [dict(r) for r in rows[:limit]], "truncated": len(rows) > limit, "limit": limit}


def list_errors(pconn, run_id: int, *, limit: int = 1000) -> dict:
    rows = pconn.execute(
        """SELECT path, error, depth FROM directories
           WHERE run_id=? AND error IS NOT NULL ORDER BY path LIMIT ?""",
        (run_id, limit + 1),
    ).fetchall()
    out = {"ok": True, "errors": [dict(r) for r in rows[:limit]], "truncated": len(rows) > limit, "limit": limit}
    if len(rows) > limit:
        out["total_count"] = int(pconn.execute("SELECT COUNT(*) FROM directories WHERE run_id=? AND error IS NOT NULL",
                                               (run_id,)).fetchone()[0])
    return out


FORECAST_KEYS = ("points", "enough", "growth_per_day", "days_to_90pct", "days_to_full", "reason",
                 "fs_total_bytes", "fs_used_bytes", "fs_at", "full_now")   # (사용률도 예측이 쓴 파일시스템 숫자 그대로 — 같은 값)


def attach_forecast(mconn, overall: dict) -> None:
    """루트마다 용량 소진 예측(forecast_capacity — 엣지 '분석 리포트'의 예측과 같은 함수 · 같은 값)을 붙인다(2.22.0).
    포탈 동기화 요약에만 붙인다 — 화면이 몇 초마다 부르는 /api/scans 에는 붙이지 않는다(루트마다 질의 3번)."""
    for r in overall.get("roots") or []:
        if r.get("capacity_none") or not r.get("root_path"):
            continue
        try:
            f = forecast_capacity(mconn, {"root_path": r["root_path"]})
        except Exception:  # noqa: BLE001 — 표시용, 한 루트의 실패가 요약 전체를 막지 않게
            continue
        r["forecast"] = {k: f.get(k) for k in FORECAST_KEYS}


def overall_live(mconn, data_dir: str, finddel=None, check=None, mspeed=None, forecast: bool = False) -> dict:
    """overall_capacity + 진행 중 스캔의 '느려짐'(최근 1시간 속도가 평균의 20% 미만) — 화면(/api/scans)과 포탈 복제
    meta 가 같은 값을 쓰게 한 곳에서(단일 소스, 1.99.52: 홈 카드 '느려졌습니다'·포탈 '확인이 필요한 엣지').
    finddel(찾은 파일 지우기 관리자)을 주면 찾기 요약에 지운 수·지금 도는 지우기 작업도 붙인다(2.3.0 포탈 '파일 찾기')."""
    overall = mgrmod.overall_capacity(mconn)
    try:
        from . import troubleshoot as _tb
        for _r in overall["roots"]:
            if _r.get("status") in ("discovering", "sizing"):
                _r.update(_tb.slow_info(data_dir, _r))
    except Exception:  # noqa: BLE001 — 표시용, 실패해도 값은 그대로
        pass
    if finddel is not None:
        find_delete_overall(overall, finddel)
    if check is not None:                   # 내용 점검(2.14.0) — 마지막으로 끝난 점검의 수만(경로·파일 이름은 보내지 않는다)
        try:
            overall["content_check"] = check.summary() or None
        except Exception:  # noqa: BLE001 — 표시용, 실패해도 나머지 값은 그대로
            overall["content_check"] = None
    if mspeed is not None:                  # 마운트 속도(2.21.0) — 마운트별 평균 숫자만(측정 기록 전체는 엣지에)
        try:
            overall["mount_speed"] = mspeed.portal_summary()
        except Exception:  # noqa: BLE001 — 표시용
            overall["mount_speed"] = None
    if forecast:                            # 용량 소진 예측(2.22.0) — 포탈 동기화 요약에만
        attach_forecast(mconn, overall)
    return overall


FIND_DELETE_KEYS = ("state", "scan_id", "count", "done", "deleted", "deleted_bytes", "gone", "changed", "failed",
                    "unsafe", "pending", "rate", "eta", "started_at", "finished_at",
                    "hold", "next_at", "round")      # 회차로 나눠 지우기(2.11.0): 서 있는 까닭 · 이어 할 시각 · 회차
FINDDEL_TICK_SECS = 15.0     # 기다리는 지우기 작업이 이어 할 때가 됐는지 보는 간격(초)
CHECK_FIN_MAX = 1800.0       # 끝난 내용 점검의 뒷일(보고서 저장 · 알림) 하나가 자동 업그레이드를 미루게 두는 가장 긴 시간(초)


def find_delete_overall(overall: dict, finddel) -> None:
    """찾기 요약(roots[].find)에 '이 목록으로 지운 수'(deleted)를, overall 에 지금 도는 지우기 작업(find_delete)을 붙인다.
    지운 수는 끝난 스캔의 목록만 센다(지우기는 끝난 스캔에서만 된다 — 나머지는 0). 관리자가 센 값을 기억해 두므로 매번 다시 세지 않는다.
    포탈로는 수만 간다(목록·경로 이름은 보내지 않는다 — 작업 범위의 폴더 경로도 빼고 스캔 경로만)."""
    overall["find_delete"] = None
    try:
        for r in overall.get("roots") or []:
            fi = r.get("find")
            if not isinstance(fi, dict):
                continue
            # 끝나지 않은 스캔(찾는 중·멈춤·오류)의 목록으로는 지울 수 없다 — 0(포탈이 이전 버전 엣지의 ‘모름’과 구분한다)
            fi["deleted"] = (int(finddel.totals(fi["dir"]).get("deleted") or 0)
                             if (fi.get("dir") and r.get("status") in mgrmod.DONE_STATES) else 0)
        j = finddel.current()
        if j is not None and (j.state in finddelmod.ACTIVE or j.state in finddelmod.HELD):
            p = j.public()
            d = {k: p.get(k) for k in FIND_DELETE_KEYS}
            d["root_path"] = p.get("root")
            overall["find_delete"] = d
    except Exception:  # noqa: BLE001 — 표시용(지우기 관리자 오류가 현황·복제를 막지 않게)
        pass


def list_excluded(pconn, run_id: int, mconn=None, *, limit: int = 1000) -> dict:
    """이 스캔이 제외 규칙으로 뺀 폴더(경로·맞은 규칙) — 화면의 '제외한 폴더' 목록과 '이 폴더만 스캔' 버튼용.
    mconn 을 주면 그 경로를 따로 스캔한 기록(최신)을 붙인다. 기록은 앞 excludes.LOG_MAX 개까지(수는 total)."""
    try:
        _t = pconn.execute("SELECT excluded_dirs FROM scan_runs WHERE id=?", (run_id,)).fetchone()
        total = int(_t[0] or 0) if _t else 0
    except sqlite3.OperationalError:
        total = 0
    try:
        rows = pconn.execute("SELECT path, rule FROM excluded_paths WHERE run_id=? ORDER BY path LIMIT ?",
                             (run_id, limit + 1)).fetchall()
    except sqlite3.OperationalError:          # 옛 DB(표 없음 — 1.99.51 이전 스캔): 수만 알린다(카드에 안내)
        return {"ok": True, "paths": [], "total": total, "recorded": False}
    out = []
    for r in rows[:limit]:
        p = dbmod.fs_text(r["path"])
        item = {"path": p, "rule": r["rule"], "scan": None}
        if mconn is not None:
            try:
                sr = mconn.execute("SELECT id, status, scanned_bytes, total_files, finished_at FROM scans "
                                   "WHERE root_path=? ORDER BY id DESC LIMIT 1", (dbmod.db_text(p),)).fetchone()
                if sr is not None:
                    item["scan"] = dict(sr)
            except Exception:  # noqa: BLE001
                pass
        out.append(item)
    return {"ok": True, "paths": out, "total": max(total, len(rows)), "recorded": True,
            "truncated": len(rows) > limit or total > len(rows)}


def forecast_capacity(mconn, scan_row) -> dict:
    """같은 루트의 완료 스캔 이력으로 증가 추세(선형 회귀)와 소진 예상일을 계산."""
    root = scan_row["root_path"]
    # 같은 크기 기준(apparent/disk)의 스캔만 — 섞으면 기준 차이가 '줄어듦/늘어남'으로 보여 추세·소진일이 엉터리였다
    # (30회차 점검: 평평한 데이터에 하루 -9 GB). 기준은 이 루트의 마지막 완료 스캔.
    _last = mconn.execute("SELECT size_mode, opt_max_depth FROM scans WHERE root_path=? AND status='done' "
                          "ORDER BY id DESC LIMIT 1", (root,)).fetchone()
    _sm = (_last["size_mode"] if _last else None) or ""
    _md = int((_last["opt_max_depth"] if _last else 0) or 0)   # 최대 깊이도 같은 스캔만(33회차 점검: 깊이 제한을 켜면 -1.6 TB/일)
    pts = [dict(r) for r in mconn.execute(
        """SELECT id, COALESCE(finished_at, started_at) AS ts, scanned_bytes
           FROM scans WHERE root_path=? AND status='done' AND scanned_bytes>0
             AND COALESCE(size_mode,'')=? AND COALESCE(opt_max_depth,0)=?
           ORDER BY id""", (root, _sm, _md))]
    # 파일시스템 사용량은 그 값을 기록한 가장 새 스캔에서, 그 값을 잰 시각(fs_at)과 함께(2.24.0). 예전에는 상태와 무관하게 가장
    # 새 스캔을 봐서, 다시 스캔하는 동안(pscan 은 끝날 때 기록 — 진행 중엔 0) 90% 넘은 파일시스템이 예측에서 통째로 빠졌다.
    # 예측 날수는 그때의 사용량에서 센 것이므로 지난 날수만큼 빼야 '지금부터'가 된다. 잰 시각은 스캐너 · pscan 이 적는다(재개한
    # 스캔은 다시 잰 때 — 처음 시작한 때가 아니다). 그 열이 없는 예전 기록은 완료면 끝난 시각, 아니면 마지막 갱신 시각.
    latest = mconn.execute(
        "SELECT fs_total_bytes, fs_used_bytes, fs_free_bytes, "
        "COALESCE(fs_at, CASE WHEN status='done' THEN finished_at END, updated_at, finished_at, started_at) AS ts "
        "FROM scans WHERE root_path=? AND fs_total_bytes>0 ORDER BY id DESC LIMIT 1", (root,)).fetchone()
    fs_total = int(latest["fs_total_bytes"] or 0) if latest else 0
    fs_used = int(latest["fs_used_bytes"] or 0) if latest else 0
    fs_free = int(latest["fs_free_bytes"] or 0) if latest else 0
    fs_at = float(latest["ts"] or 0) if latest else None
    out = {"ok": True, "root_path": root, "points": len(pts),
           "history": [{"ts": p["ts"], "bytes": p["scanned_bytes"]} for p in pts[-50:]],
           "fs_total_bytes": fs_total, "fs_used_bytes": fs_used,
           "fs_free_bytes": fs_free, "fs_at": fs_at,
           "enough": len(pts) >= 2, "growth_per_day": None,
           "days_to_90pct": None, "days_to_full": None}
    # 이미 넘은 것은 추세와 무관하게 0(2.24.0) — 100% 찬 파일시스템이 '가득 참: —'으로 90일 안 칩에서 빠졌다.
    # over90_now · full_now = 잰 값으로 넘었다('이미 넘음'). 잰 값은 아니지만 추세로 센 날이 이미 지났으면 0 인데 이것은
    # '예상일 지남'(다시 스캔하면 확인된다) — 화면이 둘을 다르게 적는다(85% 막대 옆에 '이미 넘음'이 보였다 — 리뷰)
    out["over90_now"] = bool(fs_total > 0 and fs_used >= fs_total * 0.9)
    out["full_now"] = bool(fs_total > 0 and fs_free <= 0)
    if out["over90_now"]:
        out["days_to_90pct"] = 0.0
    if out["full_now"]:
        out["days_to_full"] = 0.0
    if len(pts) < 2:
        return out
    # 최소제곱 기울기(bytes/sec). 시각 범위가 0 이면 추세 없음.
    n = len(pts)
    xs = [float(p["ts"]) for p in pts]
    ys = [float(p["scanned_bytes"]) for p in pts]
    if max(xs) - min(xs) < 86400:
        # 몇 분 간격 스캔들로 '하루 +63GB · 0일 뒤 가득' 같은 추세를 냈다(21회차 점검) — 하루 이상 걸친 이력만
        out["enough"] = False
        out["reason"] = "완료 스캔들이 하루 이상 걸쳐 있어야 추세를 낼 수 있습니다."
        return out
    mx = sum(xs) / n
    my = sum(ys) / n
    denom = sum((x - mx) ** 2 for x in xs)
    if denom <= 0:
        return out
    slope = sum((xs[i] - mx) * (ys[i] - my) for i in range(n)) / denom  # bytes/sec
    per_day = slope * 86400.0
    out["growth_per_day"] = int(per_day)
    if per_day > 0 and fs_total > 0:
        age = max(0.0, (time.time() - fs_at) / 86400.0) if fs_at else 0.0   # 사용량을 잰 뒤 지난 날수
        to90 = (fs_total * 0.9 - fs_used) / per_day - age
        out["days_to_90pct"] = round(max(0.0, to90), 1)
        if fs_free > 0:
            out["days_to_full"] = round(max(0.0, fs_free / per_day - age), 1)
    return out


def prev_done_scan(mconn, row):
    """같은 경로 · 같은 크기 기준(apparent/disk) · 같은 최대 깊이의 바로 앞 완료 스캔(없으면 None) — '분석 리포트'의 변화 기준.
    (29회차 점검: 기준이 다르면 엉뚱한 증가) 찾기만 한 스캔(용량을 세지 않음)은 건너뛴다(2.24.0 — 비교가 '찾기만 한 스캔이라
    견줄 수 없음'으로 끝났다)."""
    for r in mconn.execute(
            """SELECT * FROM scans WHERE root_path=? AND id<? AND status='done'
               AND COALESCE(size_mode,'')=COALESCE(?,'')
               AND COALESCE(opt_max_depth,0)=COALESCE(?,0)
               ORDER BY id DESC""",
            (row["root_path"], row["id"], row["size_mode"], dict(row).get("opt_max_depth"))):
        if not mgrmod.find_only(r):
            return dict(r)
    return None


def split_changes(rows, limit: int) -> dict:
    """diff_scans 의 줄 → 가장 많이 커진 · 줄어든 · 새로 생긴 · 없어진 폴더(각 limit 줄). '분석 리포트'(/api/growers)와
    주간 보고 메일(2.24.0)이 같은 함수로 고른다 — 두 곳의 '많이 커진 폴더'가 같은 줄."""
    return {
        "growers": [r for r in rows if r["delta"] > 0][:limit],
        "shrinkers": [r for r in rows if r["delta"] < 0][:limit],
        "added": [r for r in rows if r["base_bytes"] == 0 and r["target_bytes"] > 0][:limit],
        "removed": [r for r in rows if r["target_bytes"] == 0 and r["base_bytes"] > 0][:limit],
    }


def diff_scans(data_dir: str, base_id: int, target_id: int, *,
               limit: int = 100, max_depth: Optional[int] = None) -> dict:
    """두 스캔(같은/다른 per-run DB)의 디렉터리별 재귀 용량 변화를 비교한다."""
    mconn = dbmod.connect(mgrmod.manager_db_path(data_dir))
    try:
        base = mgrmod.get_scan(mconn, base_id)
        target = mgrmod.get_scan(mconn, target_id)
    finally:
        mconn.close()
    if not base or not target:
        return {"ok": False, "reason": "scan 을 찾을 수 없습니다."}
    # 완료된 스캔끼리만 — 진행 중·일시정지·오류 스캔은 재귀 합계가 아직 없어(0) 모든 폴더가 '삭제됨'으로 보였다
    # (2026-11 리뷰). 멈춘 자료 부분 집계(partial_agg_at)를 한 스캔은 하한값이라 비교 가능하다고 표시만 한다.
    for _nm, _s in (("기준", dict(base)), ("대상", dict(target))):
        if mgrmod.find_only(_s):            # 찾기만(2.19.0) — 폴더별 용량이 없다
            return {"ok": False, "not_done": True, "find_only": True,
                    "reason": "%s 스캔 #%s 는 찾기만 한 스캔이라 폴더별 용량이 없어 비교할 수 없습니다 — 용량을 센 스캔을 고르세요."
                              % (_nm, _s.get("id"))}
        if _s.get("status") != "done" and not _s.get("partial_agg_at"):
            return {"ok": False, "not_done": True,
                    "reason": "%s 스캔 #%s 가 완료되지 않아(%s) 비교할 수 없습니다 — 완료된 스캔을 고르거나 "
                              "'멈춘 자료 집계'를 먼저 하세요." % (_nm, _s.get("id"), _s.get("status"))}
    if (base["root_path"] or "") != (target["root_path"] or ""):
        # 다른 경로끼리 비교하면 기준 쪽 전체가 '삭제됨'으로, 총 변화량이 행과 어긋났다(21회차 점검) — 같은 경로만
        return {"ok": False, "root_mismatch": True,
                "reason": "같은 경로의 스캔끼리만 비교할 수 있습니다(기준 %s · 대상 %s)."
                          % (dbmod.fs_text(base["root_path"]), dbmod.fs_text(target["root_path"]))}
    # 크기 기준(apparent/disk)이 다르면 변화가 아니라 기준 차이가 '증가'로 보였다(29회차 점검: +48 MB) — 비교하지 않는다
    _sm_a, _sm_b = (base["size_mode"] or ""), (target["size_mode"] or "")
    if _sm_a and _sm_b and _sm_a != _sm_b:
        return {"ok": False, "size_mode_mismatch": True,
                "reason": "크기 기준이 다른 스캔끼리는 비교할 수 없습니다(기준 #%s=%s · 대상 #%s=%s) — 같은 기준의 스캔을 고르세요."
                          % (base_id, _sm_a, target_id, _sm_b)}
    # 최대 깊이(잘린 합계)가 다른 스캔끼리도 비교하지 않는다 — 깊이 제한 스캔은 위쪽 폴더 합계부터 적어, 바뀌지 않은 트리가
    # '줄어듦'으로 보였다(33회차 점검)
    _md_a, _md_b = int(dict(base).get("opt_max_depth") or 0), int(dict(target).get("opt_max_depth") or 0)
    if _md_a != _md_b:
        return {"ok": False, "depth_mismatch": True,
                "reason": "최대 깊이 설정이 다른 스캔끼리는 비교할 수 없습니다(기준 #%s=%s · 대상 #%s=%s) — 같은 설정의 스캔을 고르세요."
                          % (base_id, _md_a or "제한 없음", target_id, _md_b or "제한 없음")}
    if not (os.path.exists(base["db_path"]) and os.path.exists(target["db_path"])):
        return {"ok": False, "reason": "per-run DB 가 없습니다."}

    conn = dbmod.connect(":memory:")
    try:
        conn.execute("ATTACH DATABASE ? AS a", (base["db_path"],))
        conn.execute("ATTACH DATABASE ? AS b", (target["db_path"],))
        a_run = conn.execute("SELECT MAX(id) AS i FROM a.scan_runs").fetchone()["i"]
        b_run = conn.execute("SELECT MAX(id) AS i FROM b.scan_runs").fetchone()["i"]
        # 두 스캔이 모두 저장한 깊이까지만 — pscan·접기(fold)·깊이 제한 스캔은 얕은 깊이까지만 행이 있어, 다른 스캔의 더 깊은
        # 폴더가 모두 '삭제됨/신규'로 보였다(29회차 점검). 사용자가 준 max_depth 와 둘 중 얕은 쪽.
        # 단, '잘린' 스캔(pscan=1단계·최대 깊이·접기)의 깊이로만 자른다 — 저장된 최대 깊이로 자르면, 폴더가 실제로 지워져
        # 얕아진 정상 스캔과 비교할 때 지운 깊은 폴더가 '삭제'에 안 나왔다(30회차 점검).
        def _stored_limit(sc, alias, run):
            sc = dict(sc)
            if str(sc.get("backend") or "") == "pscan":
                return 1
            if sc.get("opt_max_depth") is None and sc.get("opt_fold_depth") is None:
                # 옵션 기록 전(옛) 스캔은 접기 여부를 모른다 — 가장 깊은 행에 하위 폴더가 있는데 그 아래 행이 없으면(접힘) 그 깊이로
                # (31회차 점검: 옛 기본 접기 스캔의 깊은 폴더가 '신규'로). 접힌 흔적이 없으면 제한 없음(30회차: 지운 깊은 폴더 '삭제').
                _d = conn.execute("SELECT MAX(depth) AS d FROM %s.directories WHERE run_id=?" % alias, (run,)).fetchone()["d"]
                if _d is None:
                    return None
                _folded = conn.execute("SELECT 1 FROM %s.directories WHERE run_id=? AND depth=? AND subdir_count>0 LIMIT 1"
                                       % alias, (run, _d)).fetchone()
                return int(_d) if _folded else None
            lims = [int(sc.get(k) or 0) for k in ("opt_max_depth", "opt_fold_depth")]
            lims = [x for x in lims if x > 0]
            return min(lims) if lims else None
        _lim = [int(x) for x in (max_depth, _stored_limit(base, "a", a_run), _stored_limit(target, "b", b_run)) if x is not None]
        eff_depth = min(_lim) if _lim else None
        depth_a = f"AND depth<={int(eff_depth)}" if eff_depth is not None else ""
        depth_b = depth_a
        rows = conn.execute(
            f"""
            SELECT path, SUM(ab) AS ab, SUM(bb) AS bb,
                         SUM(af) AS af, SUM(bf) AS bf FROM (
                SELECT path, total_bytes AS ab, 0 AS bb, total_files AS af, 0 AS bf
                  FROM a.directories WHERE run_id=? {depth_a}
                UNION ALL
                SELECT path, 0 AS ab, total_bytes AS bb, 0 AS af, total_files AS bf
                  FROM b.directories WHERE run_id=? {depth_b}
            ) GROUP BY path
            ORDER BY ABS(SUM(bb)-SUM(ab)) DESC LIMIT ?
            """,
            (a_run, b_run, limit),
        ).fetchall()
        result = [{"path": r["path"], "base_bytes": int(r["ab"]),
                   "target_bytes": int(r["bb"]),
                   "delta": int(r["bb"]) - int(r["ab"]),
                   "base_files": int(r["af"]), "target_files": int(r["bf"]),
                   "files_delta": int(r["bf"]) - int(r["af"])} for r in rows]
        return {
            "ok": True,
            "root_path": target["root_path"],
            "base": {"scan_id": base_id, "scanned_bytes": base["scanned_bytes"],
                     "started_at": base["started_at"]},
            "target": {"scan_id": target_id, "scanned_bytes": target["scanned_bytes"],
                       "started_at": target["started_at"]},
            "total_delta": (target["scanned_bytes"] or 0) - (base["scanned_bytes"] or 0),
            "compared_depth": eff_depth,     # 두 스캔이 모두 저장한 깊이(이 깊이까지 행을 비교)
            # 부분 집계(멈춘 스캔의 하한값)와 비교했으면 표시 — 변화량도 하한 기준이다(30회차 점검)
            "partial": bool(dict(base).get("status") != "done" or dict(target).get("status") != "done"),
            "rows": result,
        }
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 마운트 목록 / 폴더 탐색 (웹에서 스캔할 디렉터리를 고르기 위함)
# ---------------------------------------------------------------------------

# 아이실론을 다른 서버에 붙일 때 흔한 마운트 종류
_NET_FSTYPES = {"nfs", "nfs4", "cifs", "smb3", "smbfs", "fuse.glusterfs",
                "fuse", "autofs", "lustre", "beegfs"}


def list_mounts() -> list:
    """/proc/mounts 를 읽어 마운트 지점을 돌려준다(네트워크 FS 우선 표시)."""
    out = []
    try:
        with open("/proc/mounts", "r") as fh:
            lines = fh.readlines()
    except OSError:
        return out
    seen = set()
    for line in lines:
        parts = line.split()
        if len(parts) < 3:
            continue
        dev, mnt, fstype = parts[0], parts[1].replace("\\040", " "), parts[2]
        if mnt in seen:
            continue
        seen.add(mnt)
        is_net = fstype in _NET_FSTYPES or fstype.startswith("fuse.")
        # 의사 파일시스템은 제외(스캔 대상이 아님)
        if fstype in ("proc", "sysfs", "devtmpfs", "devpts", "tmpfs", "cgroup",
                      "cgroup2", "mqueue", "securityfs", "debugfs", "tracefs",
                      "pstore", "bpf", "configfs", "hugetlbfs", "ramfs", "rpc_pipefs"):
            continue
        out.append({"device": dev, "mountpoint": mnt, "fstype": fstype, "is_network": is_net})
    # 네트워크 FS 를 먼저, 그다음 경로순
    out.sort(key=lambda m: (not m["is_network"], m["mountpoint"]))
    return out


def browse_dir(path: Optional[str]) -> dict:
    """주어진 경로의 바로 아래 하위 디렉터리 목록을 돌려준다(폴더 선택용).

    파일 내용은 읽지 않고 디렉터리 이름만 나열한다. 경로가 없으면 루트(/)부터.
    """
    if not path:
        path = "/"
    path = os.path.abspath(path)
    if not os.path.isdir(path):
        return {"ok": False, "reason": "not_a_directory", "path": path}
    parent = os.path.dirname(path.rstrip("/")) or "/"
    dirs = []
    err = None
    try:
        with os.scandir(path) as it:
            for entry in it:
                try:
                    if entry.is_dir(follow_symlinks=False):
                        dirs.append({"name": entry.name, "path": entry.path})
                except OSError:
                    continue
    except OSError as exc:
        err = f"{type(exc).__name__}: {exc}"
    dirs.sort(key=lambda d: d["name"].lower())
    return {"ok": True, "path": path, "parent": parent, "dirs": dirs, "error": err}


class ScanController:
    """웹에서 시작/중지하는 스캔을 관리한다(서버 프로세스 안에서 스레드로 실행).

    설정(mount_bases, 기본 백엔드, 배치 크기, 샘플링 주기 등)은 settings.py 가
    `<data-dir>/settings.json` 에 보관하며 대시보드에서 수정한다.
    mount_bases 가 비어 있으면 어떤 디렉터리든 스캔 허용.
    """

    def __init__(self, data_dir: str, *, lock_settings: bool = False):
        self.data_dir = data_dir
        self.lock_settings = lock_settings
        # 주간 사용량 보고(2.24.0): 보내기는 한 번에 하나(_wr_lock) · 기록 파일 읽고 쓰기도 하나씩(_wr_state_lock) ·
        # 기록을 못 써도(디스크 가득) 같은 슬롯을 다시 보내지 않게 메모리에도 마지막 예약 시각을 둔다
        self._wr_lock = threading.Lock()
        self._wr_state_lock = threading.Lock()
        self._wr_busy = False
        self._wr_mem_last_run = 0.0
        self.settings = setmod.load(data_dir)
        self._scans: Dict[int, dict] = {}   # manager scan_id -> {stop, thread}
        self._partial_jobs: Dict[int, dict] = {}   # scan_id -> 멈춘 자료 집계(부분 집계) 작업
        self._live_snaps: Dict[int, dict] = {}     # scan_id -> 진행 중 스캔 스냅샷 작업(멈추지 않고 결과 보기)
        # (지난 실행의 스냅샷 정리는 관리 DB 를 볼 수 있는 아래쪽에서 — _clean_snapshots)
        setmod.clean_stale_tmp(self.data_dir)   # 저장 도중 강제 종료로 남은 settings.json.*.tmp
        self._lock = threading.Lock()
        # 찾은 파일 지우기(2.2.0) — 엣지 하나에 한 번에 하나. 서버가 다시 시작해도 스스로 이어서 지우지 않는다
        # (승인할 때 ‘다시 시작해도 이어 하기’를 켠 작업만 예외 — _finddel_restore, 2.11.0)
        self.finddel = finddelmod.Manager(audit=self._finddel_audit, ended=self._finddel_ended)
        self.finddry = finddrymod.Runner(audit=self._finddel_audit)   # 지우기 모의 실행(지우지 않음 — 2.6.0)
        self.findsave = findsavemod.Saver(audit=self._finddel_audit)   # 찾은 목록을 서버의 디스크에 저장(2.9.0)
        # 내용 점검(2.14.0) — 확장자와 실제 내용이 같은지. 한 번에 하나, 기록은 <data>/checks/ 에 파일로 남는다
        # 끝난 점검의 뒷일(보고서 저장 · 알림)을 하는 중인 것들: 표 → (점검 번호, 시작한 때) — 그동안 자동 업그레이드를 미루고(2.16.0),
        # 화면에는 그 점검만 ‘저장하는 중’으로 보인다(2.16.1 — 예전에는 수만 세어, 다른 점검의 기록까지 그렇게 보였다)
        self._check_fin = {}
        self._check_fin_lock = threading.Lock()
        self.contentcheck = checkmod.Runner(os.path.join(self.data_dir, "checks"), audit=self._finddel_audit,
                                            on_end=self._check_ended)
        self._dry_gate = threading.Lock()   # 모의 실행 시작 ↔ 지우기 시작·이어하기가 엇갈리지 않게
        # '중복 검사 → 등록 → 실행' 임계 구역(start_scan·resume_scan). 동시 요청(더블클릭·포탈 중복 등록 노드·
        # 예약 동시 발화)이 같은 루트를 두 번 등록하지 못하게 한다. _lock 과 별개(내부에서 _lock 을 잡음).
        self._start_lock = threading.RLock()
        # 설정 읽고-고치고-저장하기를 한 번에(2.19.0) — 스캔 시작이 '마지막 스캔'을 기억하려고 설정 전체를 복사해 저장하는
        # 사이에 화면에서 바꾼 설정(예: 찾은 파일 지우기 켜기)을 옛 복사본으로 되돌렸다(2.19.0 테스트 중 발견 — 매번 재현).
        self._settings_lock = threading.RLock()
        self._op_setup_lock = threading.Lock()
        self._pause_watch: Dict[int, dict] = {}   # 중단 후 N분 미재시작 감시: scan_id -> {due, root}
        self._auto_restart: Dict[int, dict] = {}  # 완료 후 자동 재시작(반복): scan_id -> {경로·설정}
        self._storage_cache = None          # 스토리지 어레이(아이실론/PowerStore) 상태 캐시
        self._storage_ts = 0.0
        self._bench = None                  # 실측 보정(시범 스캔) 진행 상태(단계별 표시용)
        self._bench_lock = threading.Lock()
        self._gen = None                    # 테스트 데이터 생성 진행 상태
        self._gen_lock = threading.Lock()
        self._gen_stop = None
        self._analyze = None                # 대상 분석(깊이 구조 측정) 진행 상태
        self._analyze_lock = threading.Lock()
        self._analyze_stop = None
        self._autotune = None               # 오토튜닝(최적 procs×threads 측정) 진행 상태
        self._autotune_lock = threading.Lock()
        self._autotune_stop = None
        self._upg_state = {"log": [], "installing": False, "available": False,
                           "latest": None, "last_check": None}   # 인터넷 자동 업그레이드 상태
        self._ts_hist_lock = threading.Lock()  # 트러블슈팅 진단 이력 파일 보호
        self._rate_lock = threading.Lock()     # 처리량 표본 DB 보호
        self._rate_prev = None                 # (scan_id, ts, discovered, files)
        self._rate_stop = threading.Event()
        self._rate_thread = threading.Thread(
            target=self._rate_sampler_loop, name="rate-sampler", daemon=True)
        self._rate_thread.start()
        self._upgrade_thread = threading.Thread(
            target=self._upgrade_watch_loop, name="upgrade-watch", daemon=True)
        self._upgrade_thread.start()
        self._op_sync_lock = threading.Lock()
        self._op_auto = False               # 서버 기동(ensure_op_password) 후엔 '비밀번호 없음'을 두지 않는다
        try:
            self._settings_mtime = os.stat(setmod.settings_path(self.data_dir)).st_mtime_ns
        except OSError:
            self._settings_mtime = None
        self._auth = authmod.AuthGuard(
            self._op_password_now,          # 서버 명령(reset-password)이 바꾼 비밀번호도 바로 반영
            ttl=lambda: float(self.settings.get("op_ttl_minutes", 30) or 30) * 60)
        self._launch_cwd = os.getcwd()      # info.MD 를 저장할 '실행한 디렉터리'
        self._reconcile_orphans()           # 이전 프로세스가 남긴 고아 스캔 정리
        self._load_auto_restart()           # 저장된 반복(자동 재시작) 설정 복원 — 재개될 스캔이 끝나면 이어서 반복
        self._resume_after_upgrade()        # 업그레이드 재시작 직전 돌던 스캔을 자동 재개
        # 회차로 나눠 지우기(2.11.0) — 기다리는 작업을 때가 되면 이어 돌린다(시작할 때 한 번, 다시 올릴 작업이 있는지도 본다)
        self._finddel_thread = threading.Thread(target=self._finddel_loop, name="find-del-clock", daemon=True)
        self._finddel_thread.start()
        # 마운트 속도(2.21.0) — 기본 경로(mount_bases)의 마운트를 재고 주기마다 다시 재서 평균을 낸다(mountspeed.db 한 곳)
        self.mountspeed = msmod.MountSpeed(self.data_dir, settings=lambda: self.settings, busy=self._mspeed_busy,
                                           notify=self._mspeed_notify, log=self._log)
        self._mspeed_thread = threading.Thread(target=self._mspeed_loop, name="mount-speed-clock", daemon=True)
        self._mspeed_thread.start()

    # ----- 마운트 속도(2.21.0) -----
    def _mspeed_busy(self) -> Optional[str]:
        """예약 측정을 건너뛸 까닭(없으면 None) — 측정이 작업을 늦추지 않게, 작업의 부하가 평균에 섞이지 않게."""
        if self.running_ids():
            return "scan"
        try:
            if self.contentcheck.working():
                return "check"
        except Exception:  # noqa: BLE001
            pass
        try:
            if self.finddel.working():
                return "delete"
        except Exception:  # noqa: BLE001
            pass
        return None

    def _mspeed_notify(self, payload: dict) -> None:
        """느려짐·회복 · 끊김·다시 연결됨(2.21.1) 알림 — 설정 → 알림의 웹훅·메일(스캔 알림과 같은 받는 곳)."""
        from . import notify as notifymod
        payload = dict(payload, hostname=socket.gethostname())
        webhook = self.settings.get("notify_webhook", "")
        if webhook:
            notifymod.send(webhook, dict(payload, text="[isilon_usage] " + payload.get("text", "")))
        if self.settings.get("notify_email"):
            kind = "마운트 연결" if payload.get("event") in ("mount_speed_down", "mount_speed_up") else "마운트 속도"
            notifymod.send_email(self.settings, "[isilon_usage] %s: %s" % (kind, payload.get("text", "")[:120]),
                                 payload.get("text", "") + "\n\n서버: %s" % payload["hostname"])

    def _mspeed_loop(self) -> None:
        while not self._rate_stop.wait(15.0):
            try:
                self.mountspeed.tick()
            except Exception as e:  # noqa: BLE001 — 한 번의 오류가 이 스레드를 끝내지 않게
                self._log("[mount-speed] 예약 확인 오류: %s: %s" % (type(e).__name__, e))

    def _storage_cfg_key(self) -> str:
        s = self.settings
        keys = ("isilon_url", "isilon_user", "isilon_password", "isilon_verify_ssl", "powerstore_url",
                "powerstore_user", "powerstore_password", "powerstore_verify_ssl")
        return json.dumps([s.get(k) for k in keys] + [s.get("storage_arrays") or []], sort_keys=True, default=str)

    def storage_status(self, force: bool = False) -> list:
        """저장소 상태(응답용) — base·오류 문구 속 URL 비밀값을 가린다(인증 없는 조회, 28회차 점검)."""
        s = self.settings or {}
        secrets = netutil.secret_values(s.get("isilon_url"), s.get("powerstore_url"),
                                        *[a.get("url") for a in (s.get("storage_arrays") or []) if isinstance(a, dict)])
        # 장비 비밀번호(와 Basic 인증 값)도 — 요청을 되돌려 보내는 장비·프록시면 오류 문구에 실렸다(36회차 보안 점검).
        # 비밀번호 그대로는 흔한 낱말일 수 있어 오류·안내 문구 필드에서만 가린다(37회차: 'isilon' 이면 type 이 지워졌다).
        creds = sorted(set(netutil.credential_values(s.get("isilon_user"), s.get("isilon_password"))
                           + netutil.credential_values(s.get("powerstore_user"), s.get("powerstore_password"))
                           + [v for a in (s.get("storage_arrays") or []) if isinstance(a, dict)
                              for v in netutil.credential_values(a.get("user"), a.get("password"))]),
                       key=len, reverse=True)
        # 주소 모양이 아닌 오류 문구 속 조각(예: "nonnumeric port: 'PW'")까지 저장된 비밀로 찾아 가린다(33회차 보안 점검)
        return netutil.redact_text_fields(
            netutil.redact_values(netutil.redact_urls(self._storage_status_raw(force)), secrets), creds)

    def _storage_status_raw(self, force: bool = False) -> list:
        """설정된 스토리지 어레이 상태 목록을 캐시(60초)와 함께 반환.

        - 한 번에 하나만 조회(single-flight): 느린 어레이에 화면 새로고침마다 새 30초 조회가 겹쳐 쌓였다(21회차 점검).
          조회 중이면 기다리지 않고 직전 결과를 돌려준다(처음이면 그 조회를 기다림).
        - 어레이는 병렬로 조회(하나가 느려도 전체가 그 합만큼 늦지 않게).
        - 연결 설정이 바뀌면 캐시를 버린다(예전엔 지운 어레이가 최대 60초 계속 보였다)."""
        now = time.time()
        key = self._storage_cfg_key()
        cache_ok = (self._storage_cache is not None and getattr(self, "_storage_key", None) == key)
        if (not force) and cache_ok and (now - self._storage_ts) < 60:
            return self._storage_cache
        lk = getattr(self, "_storage_lock", None)
        if lk is None:
            lk = self._storage_lock = threading.Lock()
        if not lk.acquire(blocking=not cache_ok):
            return self._storage_cache            # 다른 요청이 조회 중 — 직전 결과
        try:
            if (not force) and self._storage_cache is not None and getattr(self, "_storage_key", None) == key \
                    and (time.time() - self._storage_ts) < 60:
                return self._storage_cache        # 기다리는 사이 다른 요청이 새로 받아 둠
            s = self.settings
            jobs = []
            if (s.get("isilon_url") or "").strip():
                jobs.append(lambda: isilonmod.cluster_status(
                    s.get("isilon_url", ""), s.get("isilon_user", ""), s.get("isilon_password", ""),
                    verify_ssl=bool(s.get("isilon_verify_ssl", False)), timeout=10.0))
            if (s.get("powerstore_url") or "").strip():
                jobs.append(lambda: powerstoremod.cluster_status(
                    s.get("powerstore_url", ""), s.get("powerstore_user", ""),
                    s.get("powerstore_password", ""),
                    verify_ssl=bool(s.get("powerstore_verify_ssl", False)), timeout=10.0))
            for arr in (s.get("storage_arrays") or []):   # Unity/PowerMax/VMAX/XtremIO/VPLEX 등
                jobs.append(lambda arr=arr: storagemod.query(arr))
            arrays = []
            if jobs:
                from concurrent.futures import ThreadPoolExecutor
                with ThreadPoolExecutor(max_workers=min(8, len(jobs))) as ex:
                    futs = [ex.submit(j) for j in jobs]
                    for f in futs:
                        try:
                            arrays.append(f.result())
                        except Exception as exc:  # noqa: BLE001
                            arrays.append({"ok": False, "configured": True, "health": "unknown", "error": str(exc)})
            self._storage_cache = arrays
            self._storage_key = key
            self._storage_ts = time.time()
            return arrays
        finally:
            lk.release()

    def isilon_status(self, force: bool = False) -> dict:
        """back-compat: 아이실론 항목만 반환(/api/isilon)."""
        for a in self.storage_status(force=force):
            if a.get("type") == "isilon":
                return a
        return {"ok": False, "configured": False, "type": "isilon", "error": "미설정"}

    def _reconcile_orphans(self) -> None:
        """서버 시작 시: 실제로 실행 중이 아닌데 상태가 '진행 중'(discovering/sizing)
        으로 남은 스캔을 '일시정지'로 정리한다.

        대시보드 서버를 재시작하면 이전 프로세스에서 돌던 스캔 스레드가 죽지만 DB
        상태는 '탐색중'으로 남아, 개요에는 탐색중인데 실제로는 아무것도 안 도는
        모순이 생긴다. 시작 시 한 번 정리해 일관성을 맞추고 '재개'로 이어갈 수 있게 한다.
        """
        try:
            mconn = dbmod.connect(mgrmod.manager_db_path(self.data_dir))
        except Exception:
            return
        try:
            for s in mgrmod.list_scans(mconn):
                if s.get("status") not in ("discovering", "sizing"):
                    continue
                sid = int(s["id"])
                if sid in self._scans:   # 이 컨트롤러가 실제로 돌리는 중이면 건드리지 않음
                    continue
                # 'orphan' 표시 — 예약 스캔은 이 표시가 있을 때만 이어서 자동 재개한다(사용자·가드 정지와 구분)
                mgrmod.update_scan(mconn, sid, status="paused", phase="paused", paused_by="orphan")
                dbp = s.get("db_path")
                if dbp and os.path.exists(dbp):
                    try:
                        pc = dbmod.connect(dbp)
                        rid = dbmod.latest_run_id(pc)
                        if rid is not None:
                            dbmod.update_run(pc, rid, status="paused", phase="paused")
                            pc.commit()
                        pc.close()
                    except Exception:
                        pass
            mconn.commit()
        except Exception:
            pass
        finally:
            mconn.close()

    # ----- 업그레이드 재시작 ↔ 진행 중 스캔 자동 재개 -----
    _RESUME_MARK = "resume_after_upgrade.json"

    def _mark_running_scans_for_resume(self) -> None:
        """재시작 직전, 지금 돌고 있는 스캔 id 를 마커 파일(data-dir)에 적어둔다.

        호출 시점: ① 앱 내부 업그레이드(_restart_for_upgrade→os.execv) ② 외부 종료(SIGTERM —
        systemctl restart·재부팅·설치 스크립트 업그레이드, cli handle_sigint 가 호출). 새 프로세스가
        시작할 때 이 마커를 읽어 자동 재개한다(돌던 스캔이 없으면 남은 마커를 지운다). data-dir 은
        코드 교체·재부팅과 무관하게 보존되므로 마커가 살아남아 작업이 유실되지 않는다.
        """
        ids = self.running_ids()
        path = os.path.join(self.data_dir, self._RESUME_MARK)
        if not ids:
            try:
                os.remove(path)
            except OSError:
                pass
            return
        try:
            os.makedirs(self.data_dir, exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump({"scan_ids": ids, "ts": time.time()}, fh)
            os.replace(tmp, path)
            self._log("[upgrade] 재시작 후 자동 재개할 스캔 표시: %s" % ids)
        except OSError:
            pass

    def _restart_for_upgrade(self) -> None:
        """진행 중 스캔을 자동 재개 대상으로 표시한 뒤 프로세스를 재시작한다(돌아오지 않음)."""
        try:
            self._mark_running_scans_for_resume()
        except Exception:   # noqa: BLE001 — 표시 실패해도 업그레이드 재시작은 그대로 진행
            pass
        try:
            self.findsave.stop_all(5.0)     # 서버에 저장하던 파일은 끝까지 쓰지 못했다 — 임시 파일을 지우고 멈춘다
            self.finddry.stop_all(5.0)
            self.contentcheck.stop_all(5.0)  # 내용 점검은 그때까지의 수를 남기고 멈춘다(다시 켠 뒤 사람이 다시 한다)
            findextmod.stop_all(5.0)        # 확장자별 합을 세던 작업(센 단위까지는 남아 있다 — 다시 켠 뒤 이어 센다)
            self.finddel.shutdown()         # 파일을 지우는 중이면 깨끗이 멈춘다 — 승인 때 켠 작업만 다시 켠 뒤 이어 한다
        except Exception:   # noqa: BLE001
            pass
        try:
            upgrademod.restart_process()
        finally:
            self.finddel.reopen()           # 다시 시작하지 못하고 돌아왔다 — 지우기를 다시 받는다(내린 채로 남지 않게)

    def _resume_after_upgrade(self) -> None:
        """재시작 직전에 표시해 둔(마커) 스캔을 자동 재개한다(시작 시 1회). 마커는 시도 후 삭제.

        _reconcile_orphans() 가 먼저 그 스캔을 'paused' 로 정리한 뒤 호출되므로, 여기서 곧바로
        이어서 재개한다. 업그레이드(os.execv)뿐 아니라 SIGTERM 종료(systemctl restart·재부팅·설치
        스크립트)도 마커를 남기므로, 그런 재시작에서도 돌던 스캔을 이어서 진행한다. 마커가 없는
        재시작(돌던 스캔이 없었음)에서는 아무 일도 하지 않는다. 재개 결과는 업그레이드 패널 로그·
        last_resume 에 남겨 화면에서 성공/실패를 확인할 수 있다.
        """
        path = os.path.join(self.data_dir, self._RESUME_MARK)
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            return
        results = []
        for sid in (data.get("scan_ids") or []):
            try:
                res = self.resume_scan(int(sid))
                ok = bool(res.get("ok"))
                results.append({"scan_id": int(sid), "ok": ok, "reason": res.get("reason")})
                # 업그레이드 패널 로그에도 남겨, 재개 성공/실패를 화면에서 바로 확인할 수 있게 한다.
                self._upg_log("업그레이드 후 자동 재개 scan #%s: %s"
                              % (sid, "재개됨" if ok else ("실패 — %s" % res.get("reason"))))
            except Exception as exc:   # noqa: BLE001
                results.append({"scan_id": int(sid), "ok": False, "reason": str(exc)})
                self._upg_log("업그레이드 후 자동 재개 실패 scan #%s: %s" % (sid, exc))
        with self._lock:
            self._upg_state["last_resume"] = {"ts": time.time(), "results": results}
        try:
            os.remove(path)   # 재개 시도를 모두 마친 뒤 삭제(도중에 죽으면 다음 부팅에 한 번 더 시도)
        except OSError:
            pass

    # ----- 반복(완료 후 자동 재시작) 상태 영속화 -----
    _AUTO_RESTART_MARK = "auto_restart.json"

    def _save_auto_restart(self) -> None:
        """반복(자동 재시작) 설정을 data-dir 에 저장한다.

        _auto_restart 는 메모리 dict 라 프로세스가 죽으면(재시작·업그레이드) 사라진다.
        그러면 돌던 스캔이 한 번 끝난 뒤 반복이 끊긴다. 그래서 디스크에도 남겨, 시작 시
        복원해 반복을 이어간다(data-dir 은 코드 교체와 무관하게 보존된다).
        """
        path = os.path.join(self.data_dir, self._AUTO_RESTART_MARK)
        with self._lock:                       # 스냅샷만 락 안에서(호출부는 락을 풀고 부른다)
            data = {str(k): v for k, v in self._auto_restart.items()}
        try:
            if not data:
                try:
                    os.remove(path)
                except OSError:
                    pass
                return
            os.makedirs(self.data_dir, exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(data, fh)
            os.replace(tmp, path)
        except OSError:
            pass

    def _load_auto_restart(self) -> None:
        """저장해 둔 반복 설정을 복원한다(시작 시 1회). 이미 끝난(done/error) 스캔은 버린다."""
        path = os.path.join(self.data_dir, self._AUTO_RESTART_MARK)
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            return
        if not isinstance(data, dict) or not data:
            return
        restored: Dict[int, dict] = {}
        try:
            mconn = dbmod.connect(mgrmod.manager_db_path(self.data_dir))
            try:
                for k, cfg in data.items():
                    try:
                        sid = int(k)
                    except (TypeError, ValueError, OverflowError):
                        continue
                    row = mgrmod.get_scan(mconn, sid)
                    if row is None or row["status"] in ("done", "found", "error"):
                        continue          # 이미 끝난 반복은 복원하지 않음(재개 대상만) — 찾기 끝남(2.19.0)도
                    restored[sid] = cfg
            finally:
                mconn.close()
        except Exception:                  # noqa: BLE001 — DB 를 못 읽으면 보수적으로 전부 복원
            for k, cfg in data.items():
                try:
                    restored[int(k)] = cfg
                except (TypeError, ValueError, OverflowError):
                    pass
        if restored:
            with self._lock:
                self._auto_restart.update(restored)
            self._log("[loop] 반복(자동 재시작) 복원: %s" % sorted(restored.keys()))
        self._save_auto_restart()          # 정리(prune)된 상태를 디스크에 반영

    # 설정에서 파생되는 값들(편집되면 즉시 반영)
    @property
    def mount_bases(self):
        return self.settings.get("mount_bases", [])

    @property
    def sample_interval(self) -> float:
        return float(self.settings.get("sample_interval", 2.0))

    @property
    def batch_size(self) -> int:
        return int(self.settings.get("batch_size", 500))

    # ----- 작업 보호(비밀번호) -----
    def op_required(self) -> bool:
        """작업(POST)에 로그인이 필요한가(= op_password 가 설정됨)."""
        return self._auth.required()

    def unlock(self, password: str, client=None) -> dict:
        """비밀번호를 확인하고 맞으면 로그인 토큰을 발급한다(무차별 대입 시 접속 IP별 일시 잠금)."""
        return self._auth.login(password, client)

    def op_token_valid(self, token) -> bool:
        self._sync_op_from_disk()          # 서버 명령으로 초기화됐으면 옛 세션을 먼저 폐기
        return self._auth.token_valid(token)

    def _upgrade_busy(self):
        """자동 업그레이드를 미룰 일이 도는가 → (미루는가, 스캔이 아닌 까닭일 때의 안내 또는 None).
        스캔과 같은 정책으로, 찾은 파일을 세는 중·확인을 기다리는 중·지우는 중에도 미룬다(2.11.0 — 예전에는 지우는 중에도
        업그레이드가 재시작해 작업이 멈췄다). 멈춤·기다림은 미루지 않는다: 줄별 결과와 작업 파일이 그대로 남는다."""
        with self._lock:
            if bool(self._scans) or bool(self._partial_running_nolock()):
                return True, None
        if self.finddel.working() is not None:
            return True, "찾은 파일을 지우는 중이라 자동 업그레이드를 보류합니다 — 지우기가 끝나거나 서면 진행합니다."
        if self.contentcheck.working():      # 내용 점검(2.14.0) — 멈춰 둔 것은 미루지 않는다(그때까지의 수는 남는다)
            return True, "내용 점검이 도는 중이라 자동 업그레이드를 보류합니다 — 점검이 끝나거나 멈추면 진행합니다."
        if self._check_fin_busy():           # 끝난 점검의 보고서를 저장하는 중(몇 초) — 쓰다 만 파일을 남기지 않게(2.16.0)
            return True, "끝난 내용 점검의 보고서를 저장하는 중이라 자동 업그레이드를 보류합니다 — 곧 진행합니다."
        return False, None

    def _upgrade_watch_loop(self) -> None:
        """새 버전을 자동 적용한다 — ① 로컬 감시 폴더 ② 인터넷(GitHub) 소스.

        옵트인(설정 비우면 끔). 더 새 버전만 적용하고 기존 코드는 백업·롤백 가능. 진행 중
        스캔이 있으면 미룬다. 인터넷 소스는 주기적으로 확인해 상태를 기록하고(상세 표시용),
        upgrade_auto 가 켜져 있으면 자동 설치 후 재시작한다.
        """
        code_dir = upgrademod.code_dir_of(__file__)
        dest = os.path.join(self.data_dir, "upgrades")
        while not self._rate_stop.is_set():
            secs = 60
            try:
                secs = int(self.settings.get("upgrade_check_secs", 60) or 60)
                busy = self._upgrade_busy()[0]       # 스캔 중 · 찾은 파일을 지우는 중이면 업그레이드 보류
                # ① 로컬 감시 폴더
                wd = (self.settings.get("upgrade_watch_dir") or "").strip()
                if wd and not busy:
                    bad = getattr(self, "_upg_bad", None)
                    if bad is None:
                        bad = self._upg_bad = set()
                    found = upgrademod.find_newer_archive(wd, __version__, skip=bad)
                    if found:
                        res = upgrademod.upgrade_from_archive(found[0], code_dir, __version__)
                        if not res.get("ok"):   # 실패한 파일은 바뀌기 전까지 다시 시도하지 않는다(로그 1회)
                            bad.add(upgrademod.archive_sig(found[0]))
                            self._upg_log("감시 폴더 업그레이드 실패(%s): %s — 파일이 바뀌면 다시 시도" % (
                                os.path.basename(found[0]), res.get("reason")))
                        if res.get("ok"):
                            self._upg_log("감시 폴더 자동 업그레이드 %s → %s" % (
                                res.get("from"), res["version"]))
                            auditmod.record(self.data_dir, action="self_upgrade", ok=True,
                                            detail="%s -> %s" % (res.get("from"), res["version"]))
                            self._restart_for_upgrade()   # 돌던 스캔 표시 후 재시작(돌아오지 않음)
                # ② 인터넷(GitHub) 소스
                if (self.settings.get("upgrade_source") or "off").strip() == "github":
                    info = upgrademod.check_remote(self.settings.get("upgrade_url") or "", __version__,
                                                   token=self.settings.get("upgrade_token") or None)
                    self._upg_set_check(info)
                    _nb = getattr(self, "_upg_net_bad", None)
                    if _nb is None:
                        _nb = self._upg_net_bad = {}
                    _nk = upgrademod.net_fail_key(info)
                    # 바쁜지는 버전을 확인한 뒤에 다시 본다(2.16.1) — 맨 위에서 한 번만 보면, 확인하고 내려받는 사이(느린 선로에서는
                    # 몇 분)에 시작된 지우기·점검·스캔을 설치 뒤의 다시 시작이 끊었다. 내려받은 뒤 · 설치 직전에도 한 번 더 본다
                    if (info.get("available") and not busy and bool(self.settings.get("upgrade_auto"))
                            and not upgrademod.net_fail_should_skip(_nb, _nk) and not self._upgrade_busy()[0]):
                        self._upg_log("새 버전 %s 발견 — 자동 설치" % info.get("latest"))
                        res = upgrademod.upgrade_from_remote(
                            self.settings.get("upgrade_url") or "", code_dir, __version__, dest,
                            token=self.settings.get("upgrade_token") or None,
                            before_install=lambda: not self._upgrade_busy()[0])
                        if res.get("deferred"):
                            self._upg_log("내려받는 사이에 작업이 시작되어 설치를 미룹니다 — 작업이 끝나면 다시 합니다")
                        elif res.get("ok"):
                            self._upg_log("자동 업그레이드 %s → %s 완료, 재시작" % (
                                res.get("from"), res["version"]))
                            auditmod.record(self.data_dir, action="self_upgrade_net", ok=True,
                                            detail="%s -> %s" % (res.get("from"), res["version"]))
                            self._restart_for_upgrade()
                        else:
                            _w = upgrademod.net_fail_record(_nb, _nk)
                            self._upg_log("자동 설치 실패: %s — 같은 묶음은 %d분 뒤 다시 시도" % (
                                res.get("reason"), int(_w // 60)))
            except Exception:  # noqa: BLE001
                pass
            try:
                self._rate_stop.wait(max(10, min(float(secs), 7 * 86400.0)))
            except (TypeError, ValueError, OverflowError):   # 이상한 주기 값이 이 스레드를 죽이지 않게
                self._rate_stop.wait(60)

    # ----- 자동 업그레이드 상태/조작(인터넷 소스, 상세 표시용) -----
    def _upg_redact(self, text):
        """업그레이드 로그·오류에 실린 설정 URL·토큰의 비밀값을 '저장할 때' 가린다(36회차 보안 점검:
        읽을 때만 가리면 주소를 바꾼 뒤엔 옛 비밀이 로그에 그대로 남아 보였다)."""
        s = self.settings or {}
        return netutil.redact_values(netutil.redact_urls(text),
                                     netutil.secret_values(s.get("upgrade_url"), s.get("upgrade_token")))

    def _upg_log(self, msg: str) -> None:
        msg = self._upg_redact(msg)
        with self._lock:
            self._upg_state.setdefault("log", []).append({"t": time.time(), "msg": msg})
            self._upg_state["log"] = self._upg_state["log"][-60:]
        self._log("[upgrade] " + msg)

    def _upg_set_check(self, info: dict) -> None:
        with self._lock:
            self._upg_state.update({
                "last_check": info.get("checked_at"), "latest": info.get("latest"),
                "available": bool(info.get("available")), "source": info.get("source"),
                "size_bytes": info.get("size_bytes"), "download_url": info.get("download_url"),
                "check_error": self._upg_redact(info.get("error")),
            })

    def upgrade_status(self) -> dict:
        with self._lock:
            st = dict(self._upg_state)
        busy, busy_why = self._upgrade_busy()   # 스캔 중 · 찾은 파일을 지우는 중이면 자동 업그레이드는 보류됨
        st["current"] = __version__
        st["source_mode"] = self.settings.get("upgrade_source", "off")
        st["auto"] = bool(self.settings.get("upgrade_auto"))
        st["url"] = netutil.mask_url_secret(self.settings.get("upgrade_url") or upgrademod.DEFAULT_UPGRADE_BASE)
        st["url_custom"] = netutil.mask_url_secret(self.settings.get("upgrade_url") or "")   # 비밀값 가림(27회차)
        st["check_secs"] = int(self.settings.get("upgrade_check_secs", 60) or 60)
        st["token_set"] = bool(self.settings.get("upgrade_token"))   # 값 비노출, 설정 여부만
        st["watch_dir"] = self.settings.get("upgrade_watch_dir", "")
        st["scan_busy"] = busy
        # 자동설치가 왜 안 되는지(소스 off/자동 off/스캔 중) 한 줄 설명 — 엣지·포탈 공통 판단.
        st["auto_blocked"], st["auto_reason"] = upgrademod.auto_status_reason(
            source_mode=st["source_mode"], auto=st["auto"],
            available=bool(st.get("available")), busy=busy,
            installing=bool(st.get("installing")), watch_dir=st["watch_dir"], busy_why=busy_why)
        # source·download_url·오류·로그에 설정 URL 의 비밀값(쿼리 토큰·사용자 정보)이 그대로 있었다(28회차 점검)
        # 주소 모양이 아닌 오류·로그 문구 속 비밀(user:pw@host 조각·토큰)까지 저장된 값으로 찾아 가린다(32회차 점검)
        return netutil.redact_values(netutil.redact_urls({"ok": True, **st}),
                                     netutil.secret_values(self.settings.get("upgrade_url"),
                                                           self.settings.get("upgrade_token")))

    def upgrade_check(self) -> dict:
        info = upgrademod.check_remote(self.settings.get("upgrade_url") or "", __version__,
                                       token=self.settings.get("upgrade_token") or None)
        self._upg_set_check(info)
        if info.get("error"):
            self._upg_log("확인 실패: %s" % info["error"])
        else:
            self._upg_log("확인 — 현재 %s · 최신 %s%s" % (
                __version__, info.get("latest"),
                " · 업데이트 가능" if info.get("available") else " · 최신"))
        # 상태의 "ok": True 가 뒤에서 덮어써 실패한 확인도 성공으로 보였다(39회차 점검) — 확인 결과를 마지막에
        return {**self.upgrade_status(), "ok": bool(info.get("ok")), "error": self._upg_redact(info.get("error"))}

    def upgrade_install(self) -> dict:
        with self._lock:
            if self._upg_state.get("installing"):
                return {"ok": False, "error": "이미 설치 중입니다."}
            self._upg_state["installing"] = True
        try:
            code_dir = upgrademod.code_dir_of(__file__)
            dest = os.path.join(self.data_dir, "upgrades")
            self._upg_log("수동 업그레이드 시작…")
            res = upgrademod.upgrade_from_remote(
                self.settings.get("upgrade_url") or "", code_dir, __version__, dest,
                token=self.settings.get("upgrade_token") or None)
        finally:
            with self._lock:
                self._upg_state["installing"] = False
        if res.get("ok"):
            self._upg_log("설치 완료 %s → %s — 곧 재시작" % (res.get("from"), res.get("version")))
            auditmod.record(self.data_dir, action="self_upgrade_manual", ok=True,
                            detail="-> %s" % res.get("version"))
            threading.Thread(target=lambda: (time.sleep(1.2), self._restart_for_upgrade()),
                             daemon=True).start()
            return {"ok": True, "version": res.get("version"), "restarting": True}
        self._upg_log("설치 실패: %s" % res.get("reason"))
        return {"ok": False, "error": res.get("reason"),
                "up_to_date": bool(res.get("up_to_date"))}

    def _write_info_md(self, password: str) -> Optional[str]:
        """사용자가 정한 비밀번호를 실행한 디렉터리의 info.MD 로 저장(권한 600). 반환: 경로 또는 None."""
        return write_info_md(self._launch_cwd, self.data_dir, password)

    # ----- 작업 비밀번호: 디스크 동기화·저장·임시 비밀번호 -----
    def _op_password_now(self):
        """AuthGuard 가 쓰는 현재 비밀번호 — 서버 명령(reset-password)이 바꾼 settings.json 을 반영."""
        self._sync_op_from_disk()
        return self.settings.get("op_password")

    def _sync_op_from_disk(self) -> None:
        """settings.json 이 바뀌었고 비밀번호가 다르면(다른 프로세스가 초기화) 비밀번호 상태만 받아들인다.
        바뀐 비밀번호로는 기존 로그인 세션이 무의미하므로 모두 폐기한다. 비용: 평소 stat 1회."""
        try:
            mt = os.stat(setmod.settings_path(self.data_dir)).st_mtime_ns
        except OSError:
            return
        with self._op_sync_lock:
            if mt == self._settings_mtime:
                return
            self._settings_mtime = mt
            try:
                disk = setmod.load(self.data_dir)
            except Exception:  # noqa: BLE001
                return
            if disk.get("op_password") == self.settings.get("op_password"):
                return
            merged = dict(self.settings)
            for k in OP_RUNTIME_KEYS:
                merged[k] = disk.get(k)
            self.settings = merged
        self._auth.revoke_all()
        self._log("작업 비밀번호가 서버 명령으로 바뀜(%s) — 로그인 세션 모두 만료"
                  % (disk.get("op_info_path") or "info.MD"))

    def _save_settings(self, merged: dict, *, op_owned: bool = False) -> None:
        """설정 저장의 단일 경로. op_owned=False(비밀번호를 건드리지 않는 저장)면 비밀번호 상태는 '현재 값'
        (디스크 동기화 후)으로 덮어 — 그 사이 서버 명령이 초기화한 비밀번호를 옛 값으로 되돌리지 않는다."""
        with self._settings_lock:
            self._sync_op_from_disk()
            merged = dict(merged)
            if not op_owned:
                for k in OP_RUNTIME_KEYS:
                    merged[k] = self.settings.get(k)
            self.settings = setmod.save(self.data_dir, merged)
            try:
                self._settings_mtime = os.stat(setmod.settings_path(self.data_dir)).st_mtime_ns
            except OSError:
                pass

    def ensure_op_password(self) -> Optional[dict]:
        """비밀번호가 없으면 임시 비밀번호를 만들어 실행 디렉터리 info.MD 에 기록(서버 기동 시 호출).

        이후 비밀번호를 비우는 저장(보호 해제·포탈 해제 푸시)도 다시 임시 비밀번호로 초기화한다 —
        '설정'은 항상 비밀번호로 보호된다. 반환: 새로 만들었으면 {info_path, password}, 아니면 None.
        """
        self._op_auto = True
        self._sync_op_from_disk()
        if self.settings.get("op_password"):
            return None
        res = reset_op_password(self.data_dir, self._launch_cwd)
        if res is None:
            self._log("임시 비밀번호를 만들지 못함(info.MD 쓰기 실패) — 설정 첫 진입 때 비밀번호를 만들게 됩니다")
            return None
        self.settings = res["settings"]
        try:
            self._settings_mtime = os.stat(setmod.settings_path(self.data_dir)).st_mtime_ns
        except OSError:
            pass
        self._auth.revoke_all()
        self._log("임시 작업 비밀번호 생성 → %s" % res["info_path"])
        return {"info_path": res["info_path"], "password": res["password"]}

    def op_temp_info(self) -> dict:
        """화면 안내용 — 임시 비밀번호 사용 중이면 info.MD 경로(비밀번호 자체는 내보내지 않는다)."""
        self._sync_op_from_disk()
        temp = bool(self.settings.get("op_password_temp")) and bool(self.settings.get("op_password"))
        return {"op_temp": temp, "op_info_path": (self.settings.get("op_info_path") or "") if temp else ""}

    def _apply_user_password(self, merged: dict, pw: str) -> None:
        """사용자가 정한(또는 비운) 비밀번호를 merged 에 반영 — 임시 상태 해제, info.MD 갱신/정리."""
        enc = bool(merged.get("op_password_encrypted"))
        old_info = self.settings.get("op_info_path") or ""
        was_temp = bool(self.settings.get("op_password_temp"))
        merged["op_password"] = authmod.store_password(pw, encrypt=enc)
        merged["op_password_temp"] = False
        merged["op_info_path"] = ""
        if pw and not enc:                 # 평문 저장 → 복구용 info.MD 를 새 비밀번호로
            merged["op_info_path"] = self._write_info_md(pw) or ""
        elif was_temp and old_info:        # 암호화/해제 → 남은 임시 비밀번호 파일은 무의미하니 지운다
            try:
                os.remove(old_info)
            except OSError:
                pass

    def update_settings(self, new: dict, *, merge_runtime: bool = True) -> dict:
        """설정을 저장하고 갱신된 설정을 반환한다(잠겨 있으면 거부).

        merge_runtime=True(화면 저장)면 예약의 런타임 필드(last_run 등)를 서버의 현재 값으로 덮는다 — 화면이
        들고 있던 옛 값으로 되돌리지 않게. 서버가 스스로 런타임 필드를 바꾸는 저장(예약 시차 배치)은 False."""
        if self.lock_settings:
            return {"ok": False, "reason": "설정이 잠겨 있습니다(--lock-settings)."}
        if not isinstance(new, dict):
            return {"ok": False, "reason": "설정은 JSON 객체({...})로 보내야 합니다.", "_status": 400}
        new = dict(new or {})
        if isinstance(new.get("storage_arrays"), list):
            new["storage_arrays"] = [dict(a) if isinstance(a, dict) else a for a in new["storage_arrays"]]
        _lb = new.pop("_list_base", None)
        if isinstance(_lb, dict):
            _conf = _list_conflict(_lb, self.settings, new)
            if _conf:
                return {"ok": False, "_status": 409, "conflict": True,
                        "reason": "%s 가 이 화면을 연 뒤 다른 곳에서 바뀌었습니다 — 새로고침해 최신 내용을 본 뒤 다시 저장하세요"
                                  "(다른 사람이 추가한 항목이 지워지지 않게)." % _conf}
        _merr = _unmask_settings(new, self.settings)
        if _merr:
            return {"ok": False, "_status": 400, "reason": _merr}
        if "scan_exclude" in new:          # 제외 디렉터리 규칙 검사(모든 폴더를 빼는 '/'·'*' 등은 거부)
            _xe = exclmod.validate(new.get("scan_exclude"))
            if _xe:
                return {"ok": False, "_status": 400, "reason": _xe}
        if "mount_speed" in new:           # 마운트 속도(2.21.0) — 일부 키만 보내도 나머지는 지금 값 그대로
            _mse = msmod.validate_settings(new.get("mount_speed"))
            if _mse:
                return {"ok": False, "_status": 400, "reason": _mse}
            new["mount_speed"] = dict(msmod.normalize_settings(self.settings.get("mount_speed")), **new["mount_speed"])
        if "weekly_report" in new:         # 주간 사용량 보고(2.24.0) — 일부 키만 보내도 나머지는 지금 값 그대로
            _wre = wrmod.validate_settings(new.get("weekly_report"))
            if _wre:
                return {"ok": False, "_status": 400, "reason": _wre}
            new["weekly_report"] = dict(wrmod.normalize_settings(self.settings.get("weekly_report")), **new["weekly_report"])
        if "node_mounts" in new:           # 분산 마운트 목록 검사(전체 경로만)
            _me = mountsmod.validate(new.get("node_mounts"))
            if _me:
                return {"ok": False, "_status": 400, "reason": _me}
        if "find_patterns" in new or "find_mode" in new:      # 파일 찾기: 찾을 이름 검사(사유를 알린다)
            _fp = new.get("find_patterns", self.settings.get("find_patterns"))
            if _fp is not None and not isinstance(_fp, (list, tuple, str)):
                return {"ok": False, "_status": 400, "reason": "찾을 이름 목록이 올바르지 않습니다"}
            _fs, _fe = findmod.normalize_spec({"patterns": _fp or [],
                                               "mode": new.get("find_mode", self.settings.get("find_mode"))})
            if _fe:
                return {"ok": False, "_status": 400, "reason": _fe}
        # 파일 찾기 설정의 형식 — 잘못된 값을 조용히 기본값으로 바꾸지 않고 알린다(2.1.0 리뷰)
        for _k in ("find_case", "find_auto", "find_delete", "find_count_only", "check_report_save", "check_report_mail"):
            if _k in new and not isinstance(new.get(_k), bool):
                return {"ok": False, "_status": 400, "reason": "%s 는 참/거짓이어야 합니다" % _k}
        if "find_mode" in new and new.get("find_mode") not in ("exact", "contains"):
            return {"ok": False, "_status": 400, "reason": "find_mode 는 exact 또는 contains 여야 합니다"}
        if "find_older_days" in new:        # 기본 찾기의 'N일보다 오래된'(2.23.0) — 0 = 기간 없음
            _od = new.get("find_older_days")
            if not (isinstance(_od, int) and not isinstance(_od, bool) and 0 <= _od <= findmod.REL_DAYS_MAX):
                return {"ok": False, "_status": 400,
                        "reason": "기본 찾기의 날수는 0~%d 사이의 정수로 적어 주세요(0 = 기간 없음)" % findmod.REL_DAYS_MAX}
        find_dir_note = None
        if "find_dir" in new:              # 찾은 목록 저장 폴더: 절대 경로 + 실제로 쓸 수 있는지
            _fd = new.get("find_dir")
            if _fd is not None and not isinstance(_fd, str):
                return {"ok": False, "_status": 400, "reason": "find_dir 는 문자열이어야 합니다"}
            _fd = (_fd or "").strip()
            if _fd and _fd != (self.settings.get("find_dir") or ""):
                _pb = findmod.probe_dir(_fd)
                if not _pb["ok"]:
                    return {"ok": False, "_status": 400,
                            "reason": "찾은 목록 저장 폴더(%s): %s" % (_fd, _pb["error"])}
            if _fd:
                # 저장은 받되 알린다 — 그 경로를 스캔할 때는 찾기를 할 수 없다(자기 목록을 다시 세게 된다).
                # 다른 경로를 스캔할 때는 쓸 수 있으므로 거절하지는 않는다.
                _in = [r for r in self._known_scan_roots() if findmod.inside(_fd, r)]
                if _in:
                    find_dir_note = ("찾은 목록 저장 폴더가 스캔 경로(%s) 안쪽입니다 — 그 경로를 스캔할 때는 파일 찾기를 "
                                     "하지 않습니다." % _in[0])
        if "find_export_dir" in new:       # 내보내기 폴더(찾은 목록을 서버에 저장 — 2.9.0): 절대 경로 + 실제로 쓸 수 있는지
            _ed = new.get("find_export_dir")
            if _ed is not None and not isinstance(_ed, str):
                return {"ok": False, "_status": 400, "reason": "find_export_dir 는 문자열이어야 합니다"}
            _ed = (_ed or "").strip()
            if _ed and _ed != (self.settings.get("find_export_dir") or ""):
                _pb = findmod.probe_dir(_ed)
                if not _pb["ok"]:
                    return {"ok": False, "_status": 400, "reason": "내보내기 폴더(%s): %s" % (_ed, _pb["error"])}
            if _ed:
                # 찾은 목록 저장 폴더 안쪽은 안 된다(프로그램이 관리하는 폴더에 내보낸 파일이 섞인다) — 이번에 같이 바꾸는 값으로 본다
                _fb = new.get("find_dir") if isinstance(new.get("find_dir"), str) else self.settings.get("find_dir")
                _fb = (_fb or "").strip() or os.path.join(self.data_dir, "found")
                if findmod.inside(_ed, _fb) or findmod.inside(os.path.realpath(_ed), os.path.realpath(_fb)):
                    return {"ok": False, "_status": 400,
                            "reason": "내보내기 폴더(%s)는 찾은 목록 저장 폴더(%s) 안쪽에 둘 수 없습니다." % (_ed, _fb)}
                # 스캔 경로 안쪽(예: NAS 위)도 받는다 — 다른 사람이 읽게 거기 두려는 경우가 있다. 다만 알린다
                _in = [r for r in self._known_scan_roots() if findmod.inside(_ed, r)]
                if _in:
                    _en = ("내보내기 폴더가 스캔 경로(%s) 안쪽입니다 — 저장한 파일이 그 경로의 용량·파일 수에 들어가고, "
                           "찾는 이름과 같으면 다음 스캔의 찾은 목록에도 들어갑니다." % _in[0])
                    find_dir_note = (find_dir_note + " " + _en) if find_dir_note else _en
        # 작업 보호 비밀번호: op_lock(체크) + op_password(새 비번)
        #  - op_lock 거짓 → 보호 해제(비밀번호 제거)
        #  - op_lock 참 + 새 비번 있음 → 설정/변경(+info.MD 기록)
        #  - op_lock 참 + 빈칸 → 기존 유지
        op_changed = None
        if "op_lock" in new or "op_password" in new:
            want_lock = _truthy(new.get("op_lock", True))
            newpw = str(new.get("op_password") or "")
            if not want_lock:
                if self.settings.get("op_password"):
                    op_changed = ""   # 해제
            elif newpw.strip():
                if len(newpw.strip()) < 4:   # 최초 설정(op-setup)과 같은 규칙 — 예전엔 여기선 1자도 허용됐다
                    return {"ok": False, "_status": 400, "reason": "비밀번호는 4자 이상이어야 합니다."}
                op_changed = newpw    # 설정/변경
            new.pop("op_lock", None)
            new.pop("op_password", None)
        # 비밀번호/토큰은 문자열이어야 한다(숫자면 .strip() 에서 500 이 났다 — 2026-11 리뷰)
        for _k in ("smtp_password", "api_token", "isilon_password", "powerstore_password"):
            if new.get(_k) is not None and not isinstance(new.get(_k), str):
                return {"ok": False, "_status": 400, "reason": "%s 는 문자열이어야 합니다" % _k}
        # 비밀번호/토큰은 화면에 노출하지 않으므로(마스킹), 빈 값으로 오면 기존 값 유지
        if not (new.get("smtp_password") or "").strip():
            new.pop("smtp_password", None)
        if _truthy(new.pop("api_token_clear", False)):
            new["api_token"] = ""          # 명시적 지우기(빈칸은 '유지'라 화면에서 지울 방법이 없었다 — 2026-11 리뷰)
        elif not (new.get("api_token") or "").strip():
            new.pop("api_token", None)
        # 단, 접속 주소(URL)가 바뀌었으면 옛 비밀번호를 새 주소로 넘기지 않는다 — 예전엔 주소만 바꾸고 비밀번호를
        # 비워 두면 옛 장비의 비밀번호가 새(다른) 호스트로 전송됐다(2026-11 리뷰). 주소를 바꾸면 비밀번호도 다시 입력.
        def _same_url(a, b):
            return str(a or "").strip().rstrip("/") == str(b or "").strip().rstrip("/")
        for _pw, _url in (("isilon_password", "isilon_url"), ("powerstore_password", "powerstore_url")):
            if not (new.get(_pw) or "").strip():
                if _url in new and not _same_url(new.get(_url), self.settings.get(_url)):
                    new[_pw] = ""
                else:
                    new.pop(_pw, None)
        # LLM 키·업그레이드 토큰도 같은 규칙 — 주소의 호스트가 바뀌었는데 새 키를 안 주면 옛 키를 지운다. 예전엔 남아,
        # 다음 질의응답·업그레이드 확인이 옛 키를 새(다른) 호스트로 보냈다(29회차 점검)
        for _pw, _url, _dflt in (("ask_llm_key", "ask_llm_endpoint", ""),
                                 ("upgrade_token", "upgrade_url", upgrademod.DEFAULT_UPGRADE_BASE)):
            if (not str(new.get(_pw) or "").strip() and _url in new and self.settings.get(_pw)
                    and not netutil.same_origin(str(new.get(_url) or "").strip() or _dflt,
                                                str(self.settings.get(_url) or "").strip() or _dflt)):
                new[_pw] = ""
        # 어레이 목록: 빈 비밀번호는 기존 값(같은 id·같은 주소) 유지
        if isinstance(new.get("storage_arrays"), list):
            olds = [a for a in (self.settings.get("storage_arrays") or []) if isinstance(a, dict)]
            for a in new["storage_arrays"]:   # 문자열이 아닌 비밀번호·주소는 거부(예전엔 .strip() 에서 500, 22회차 점검)
                if isinstance(a, dict) and any(k in a and a[k] is not None and not isinstance(a[k], str)
                                               for k in ("password", "url", "user", "name", "id", "type")):
                    return {"ok": False, "reason": "스토리지 어레이의 password·url·user·name 은 문자열이어야 합니다."}
            for a in new["storage_arrays"]:
                if isinstance(a, dict) and not (a.get("password") or "").strip():
                    # 같은 주소인 옛 항목 중에서 id → 이름 → 주소 순으로 — 예전엔 같은 id/이름의 '첫' 항목만 보고 주소가
                    # 다르면 포기해, 이름이 같은 어레이 하나를 지우면 다른 어레이의 비밀번호가 지워졌다(29회차 점검)
                    same = [o for o in olds if a.get("url") and _same_url(o.get("url"), a.get("url"))]
                    old = (next((o for o in same if a.get("id") and o.get("id") == a.get("id")), None)
                           or next((o for o in same if a.get("name") and o.get("name") == a.get("name")), None)
                           or (same[0] if same else None))
                    if old and _same_url(old.get("url"), a.get("url")):
                        a["password"] = old.get("password", "")
        self._settings_lock.acquire()      # 읽고-고치고-저장(아래 _save_settings 뒤에 놓는다) — 스캔 시작의 저장과 섞이지 않게
        try:
            return self._update_settings_locked(new, op_changed, merge_runtime, find_dir_note)
        finally:
            self._settings_lock.release()

    def _update_settings_locked(self, new: dict, op_changed, merge_runtime: bool, find_dir_note) -> dict:
        self._sync_op_from_disk()
        merged = dict(self.settings)
        if merge_runtime and isinstance(new.get("schedules"), list):
            new["schedules"] = self._merge_sched_runtime(new["schedules"])
        merged.update({k: v for k, v in new.items() if k in setmod.EDITABLE_KEYS})
        enc_fix = False
        if op_changed is not None:        # 작업 비밀번호 설정/변경/해제(평문 저장일 때만 info.MD 기록)
            self._apply_user_password(merged, op_changed)
        else:
            # '암호화 저장' 체크만 바꾼 경우: 플래그가 실제 저장 형식과 어긋나지 않게 한다(2026-11 리뷰).
            #  - 평문 저장 중 암호화 켬 → 지금 값을 해시로 바꿔 저장(평문이 남지 않게)
            #  - 해시 저장 중 암호화 끔 → 해시는 평문으로 되돌릴 수 없으니 '암호화됨' 그대로 둔다
            cur = str(self.settings.get("op_password") or "")
            if cur:
                hashed = authmod.is_hashed(cur)
                if merged.get("op_password_encrypted") and not hashed:
                    merged["op_password"] = authmod.store_password(cur, encrypt=True)
                    enc_fix = True
                elif hashed:
                    merged["op_password_encrypted"] = True
        self._save_settings(merged, op_owned=op_changed is not None or enc_fix)
        if op_changed == "" and self._op_auto:   # 보호 해제 → 비밀번호 없는 상태로 두지 않고 임시로 초기화
            self.ensure_op_password()
        if not self.settings.get("find_delete"):     # 지우기를 끄면 지우는 중인 작업도 멈춘다(이어 하려면 다시 켜야 한다)
            _dj = self.finddel.current()             # 기다리는 작업도 멈춤으로 — 다시 켜도 스스로 이어 하지 않는다
            if _dj is not None and _dj.state in ("running", "pausing", "waiting"):   # 서는 중(→기다림)이던 것도
                self.finddel.pause(_dj.id, hold="off")
        out = {"ok": True, "settings": _public_settings(self.settings)}
        if find_dir_note:
            out["note"] = find_dir_note
        if op_changed is not None:
            # 비밀번호가 바뀌면 옛 비밀번호로 받은 세션을 모두 만료 — 바꾼 본인에게만 새 토큰을 준다.
            self._auth.revoke_all()
            tok = self._auth.issue_token()
            if tok:
                out["token"] = tok
                out["ttl"] = self._auth.ttl
        return out

    def setup_op_password(self, password: str) -> dict:
        """최초 비밀번호 설정(아직 비밀번호가 없을 때만) → 성공하면 바로 로그인 토큰 발급.

        '설정'·되돌릴 수 없는 작업은 비밀번호가 있어야 쓸 수 있어, 처음 들어갈 때 여기서 만든다.
        이미 비밀번호가 있으면 거부(덮어쓰기 금지 — 변경은 로그인 후 설정에서).
        """
        pw = str(password or "")
        if len(pw.strip()) < 4:
            return {"ok": False, "reason": "비밀번호는 4자 이상이어야 합니다."}
        with self._op_setup_lock:          # 동시 최초 설정 요청 중 하나만(나중 것이 덮어쓰지 않게)
            if self.op_required():
                return {"ok": False, "reason": "이미 비밀번호가 설정돼 있습니다 — 로그인하세요.",
                        "op_required": True}
            res = self.set_op_password(pw)
            if not res.get("ok"):
                return res
            tok = self._auth.issue_token()     # 만든 본인은 검증이 끝났으니 바로 토큰(잠금 카운터와 무관)
        return {"ok": True, "token": tok, "op_required": True, "ttl": self._auth.ttl}

    def set_op_password(self, password: str, *, clear: bool = False) -> dict:
        """작업 보호 비밀번호를 설정/변경/해제한다(포탈이 api_token 으로 푸시).

        update_settings 의 op_password 처리와 같은 저장 규칙(암호화 여부·info.MD)을 따른다.
        clear=True 면 보호 해제(비밀번호 제거).
        """
        if self.lock_settings:
            return {"ok": False, "reason": "설정이 잠겨 있습니다(--lock-settings)."}
        pw = "" if clear else str(password or "")
        if not clear and not pw.strip():
            return {"ok": False, "reason": "빈 비밀번호는 설정할 수 없습니다."}
        if not clear and len(pw.strip()) < 4:   # 화면 설정·최초 설정과 같은 규칙(32회차 점검: 포탈 푸시는 3자도 받았다)
            return {"ok": False, "reason": "비밀번호는 4자 이상이어야 합니다."}
        with self._settings_lock:          # 읽기 ~ 저장을 한 번에(2.19.0)
            self._sync_op_from_disk()
            merged = dict(self.settings)
            self._apply_user_password(merged, pw)
            self._save_settings(merged, op_owned=True)
        self._auth.revoke_all()            # 옛 비밀번호로 받은 로그인 세션은 모두 만료
        if not pw and self._op_auto:       # 해제 푸시 → 임시 비밀번호로 초기화(설정은 항상 보호)
            self.ensure_op_password()
        return {"ok": True, "cleared": not pw, "reset_to_temp": bool(not pw and self.op_required()),
                "op_required": self.op_required()}

    def _log(self, msg: str) -> None:
        """log_path 가 설정돼 있으면 한 줄 추가한다(베스트 에포트)."""
        p = self.settings.get("log_path")
        if not p:
            return
        try:
            with open(p, "a", encoding="utf-8") as fh:
                fh.write(time.strftime("%Y-%m-%d %H:%M:%S ") + msg + "\n")
        except Exception:
            pass

    # ----- 경로 허용 검사 -----
    @staticmethod
    def _path_views(path: str) -> list:
        """경로가 실제로 가리킬 수 있는 위치들(검사는 모두가 허용 범위 안이어야 통과).

        - realpath(path): 커널이 해석하는 위치(심볼릭 링크 → '..' 순서로 해소)
        - realpath(abspath(path)): 어휘적으로 '..' 를 먼저 접은 뒤의 위치 — 호출 측이 abspath 로
          정규화해 쓰는 경우. 둘이 다를 수 있어('링크/../..') 하나만 보면 경계를 우회할 수 있다
          (2026-11 리뷰)."""
        raw = path or "/"
        out = [os.path.realpath(raw)]
        lex = os.path.realpath(os.path.abspath(raw))
        if lex != out[0]:
            out.append(lex)
        return out

    def _under_bases(self, path: str) -> bool:
        bases = []
        for base in self.mount_bases:
            try:
                bases.append(os.path.realpath(base))
            except (OSError, ValueError):
                continue
        for view in self._path_views(path):
            ok = False
            for rb in bases:
                try:
                    if os.path.commonpath([view, rb]) == rb:
                        ok = True
                        break
                except ValueError:
                    continue
            if not ok:
                return False
        return True

    def path_allowed(self, path: str):
        # realpath 로 심볼릭 링크를 해소해 비교한다(어휘적 commonpath 만 쓰면 허용 마운트
        # 안의 심볼릭 링크로 경계를 벗어날 수 있다 — 보안 감사 지적, 2026-06-27).
        ok_, why_ = mountsmod.responds(path)    # 멈춘 NFS 에서 끝없이 기다리지 않게(2.24.1)
        if not ok_:
            return False, why_
        if not all(os.path.isdir(v) for v in self._path_views(path)):
            return False, "디렉터리가 아니거나 접근할 수 없습니다."
        if self.mount_bases and not self._under_bases(path):
            return False, ("허용된 마운트 경로 밖입니다. 허용: "
                           + ", ".join(self.mount_bases))
        return True, None

    def browse_allowed(self, path: str) -> bool:
        """폴더 나열(browse)을 허용할 경로인지 검사한다.

        mount_bases 가 설정돼 있으면 그 하위(또는 동일) 경로만 허용해, 허용
        경로 밖의 디렉터리 구조가 노출되지 않게 한다. mount_bases 가 비어
        있으면 기존 동작대로 어떤 경로든 허용한다(스캔 허용과 같은 정책).
        """
        if not self.mount_bases:
            return True
        return self._under_bases(path or "/")   # 심볼릭 링크 해소(path_allowed 와 같은 정책)

    def scan_path_check(self, path: str, confirm_outside: bool = False):
        """스캔/측정 대상 경로를 검사한다 — 디렉터리가 아니거나 접근할 수 없으면 거부.

        mount_bases(지정 경로)는 기본 경로일 뿐 제한이 아니다: 그 밖도 비밀번호(2.20.3)도 확인창(2.20.4)도 없이
        스캔한다(사용자 요청). 예전 'outside_base' 확인 신호는 없앴고, confirm_outside 는 예전 호출과 맞추려고만 받는다.
        반환: (ok, err_dict_or_None). err_dict 는 그대로 응답으로 보낼 수 있다.
        """
        ap = os.path.abspath(path)
        ok_, why_ = mountsmod.responds(ap)      # 멈춘 NFS 에서 끝없이 기다리지 않게(2.24.1)
        if not ok_:
            return False, {"ok": False, "reason": why_, "unresponsive": True}
        if not os.path.isdir(ap):
            return False, {"ok": False,
                           "reason": "디렉터리가 아니거나 접근할 수 없습니다."}
        return True, None

    # ----- 실측 워커 보정(시범 탐색) -----
    def benchmark_workers(self, *, path=None, candidates=None, budget=5.0) -> dict:
        """대상 경로에서 후보 스레드 수로 짧게 시범 탐색해 처리량을 비교한다."""
        from . import tuning as tunmod
        if not path:
            path = self.mount_bases[0] if self.mount_bases else None
        if not path:
            return {"ok": False, "error": "측정할 경로를 지정하세요(허용 경로 없음)."}
        ok, why = self.path_allowed(path)
        if not ok:
            return {"ok": False, "error": why}
        if isinstance(candidates, str):
            candidates = [c for c in candidates.split(",") if c.strip()]
        try:
            budget = float(budget)
        except (TypeError, ValueError, OverflowError):
            budget = 5.0
        return tunmod.benchmark_workers(path, candidates=candidates, budget_sec=budget)

    def benchmark_start(self, *, path=None, candidates=None, budget=5.0,
                        mem_factor=2.0) -> dict:
        """백그라운드로 시범 탐색을 시작한다. 각 단계가 끝날 때마다 부분 결과를
        쌓아 두고, benchmark_status() 로 폴링해 단계별로 보여줄 수 있게 한다."""
        from . import tuning as tunmod
        if not path:
            path = self.mount_bases[0] if self.mount_bases else None
        if not path:
            return {"ok": False, "error": "측정할 경로를 지정하세요(허용 경로 없음)."}
        ok, why = self.path_allowed(path)
        if not ok:
            return {"ok": False, "error": why}
        with self._bench_lock:
            if self._bench and self._bench.get("running"):
                return {"ok": False, "error": "이미 측정이 진행 중입니다."}
            self._bench = {"running": True, "done": False, "results": [],
                           "sample_path": os.path.abspath(path), "error": None,
                           "recommended": None, "note": "", "started_at": time.time()}
        if isinstance(candidates, str):
            candidates = [c for c in candidates.split(",") if c.strip()]
        try:
            budget = float(budget)
        except (TypeError, ValueError, OverflowError):
            budget = 5.0

        def _on_result(r):
            with self._bench_lock:
                if self._bench is not None:
                    self._bench["results"].append(r)

        def _run():
            try:
                res = tunmod.benchmark_workers(
                    path, candidates=candidates, budget_sec=budget,
                    mem_factor=mem_factor, on_result=_on_result)
            except Exception as exc:  # noqa: BLE001
                res = {"ok": False, "error": "측정 오류: %s" % exc}
            with self._bench_lock:
                if self._bench is not None:
                    self._bench["running"] = False
                    self._bench["done"] = True
                    self._bench["recommended"] = res.get("recommended")
                    self._bench["note"] = res.get("note", "")
                    self._bench["mem_factor"] = res.get("mem_factor")
                    self._bench["base_rss_bytes"] = res.get("base_rss_bytes")
                    if not res.get("ok"):
                        self._bench["error"] = res.get("error")

        threading.Thread(target=_run, daemon=True).start()
        return {"ok": True, "started": True}

    def benchmark_status(self) -> dict:
        """진행 중/완료된 시범 탐색의 현재 스냅샷(단계별 결과 포함)."""
        with self._bench_lock:
            if self._bench is None:
                return {"ok": True, "running": False, "done": False, "results": []}
            return {"ok": True, **{k: v for k, v in self._bench.items()}}

    # ----- 오토튜닝(최적 프로세스×스레드 자동 측정 → 본 스캔 자동 시작) -----
    def autotune_start(self, *, path=None, secs=None, then_scan=True,
                       confirm_outside=False, one_file_system=None, find=None) -> dict:
        """실제 엔진(pscan)을 짧게 측정해 최적 procs×threads 를 고르고, then_scan 이면
        그 설정으로 본 스캔을 자동 시작한다. 진행은 autotune_status 로 폴링한다."""
        if not path:
            return {"ok": False, "error": "측정할 경로를 지정하세요."}
        ok, err = self.scan_path_check(path, confirm_outside)
        if not ok:
            return {"ok": False, "error": err.get("reason")}
        path = os.path.abspath(path)
        if find is not None and find and not isinstance(find, dict):
            return {"ok": False, "error": "파일 찾기 설정이 올바르지 않습니다"}
        if isinstance(find, dict):          # 측정에 시간을 쓰기 전에 찾을 이름·저장 폴더부터 검사한다(본 스캔 시작 때 거절되지 않게)
            _fsp, _fe = findmod.normalize_spec(find)
            if _fe:
                return {"ok": False, "error": _fe}
            if _fsp is not None and then_scan:
                _bw = findmod.btime_why(_fsp, path)     # 기준이 생성 시각인데 이 경로가 알려 주지 않으면 지금 알린다
                if _bw:
                    return {"ok": False, "error": _bw}
                _fb = self.find_base_dir()
                _pb = findmod.probe_dir(_fb, [path])
                if not _pb["ok"]:
                    return {"ok": False, "error": "찾은 목록 저장 폴더(%s): %s" % (_fb, _pb["error"])}
        try:
            secs = float(secs) if secs else float(self.settings.get("autotune_secs", 8) or 8)
        except (TypeError, ValueError, OverflowError):
            secs = 8.0
        secs = min(60.0, max(2.0, secs))
        with self._autotune_lock:
            if self._autotune and self._autotune.get("running"):
                return {"ok": False, "error": "이미 오토튜닝이 진행 중입니다."}
            self._autotune_stop = threading.Event()
            self._autotune = {"running": True, "done": False, "error": None,
                              "path": path, "results": [], "best": None,
                              "phase": "measuring", "current": None, "scan_id": None,
                              "then_scan": bool(then_scan), "secs": secs,
                              "started_at": time.time()}
        stop_event = self._autotune_stop
        size_mode = self.settings.get("default_size_mode", "disk")

        def _prog(p):
            with self._autotune_lock:
                if self._autotune is None:
                    return
                self._autotune["phase"] = p.get("phase", "measuring")
                self._autotune["results"] = p.get("results", self._autotune["results"])
                if p.get("phase") == "measuring":
                    self._autotune["current"] = {
                        "procs": p.get("procs"), "threads": p.get("threads"),
                        "label": p.get("label"), "index": p.get("index"),
                        "total": p.get("total")}
                if p.get("best"):
                    self._autotune["best"] = p.get("best")

        def _run():
            scan_id = None
            start_err = None
            start_note = None
            try:
                from . import autotune as atmod
                # 측정 단계는 고정 사다리(단일·8p·8p×8t·16p·16p×8t·32p)를 쓴다.
                r = atmod.autotune(path, secs=secs, size_mode=size_mode,
                                   candidates=atmod.DEFAULT_LADDER,
                                   stop_event=stop_event, on_progress=_prog)
            except Exception as exc:  # noqa: BLE001
                r = {"ok": False, "error": "오토튜닝 오류: %s" % exc}
            best = r.get("best") if r.get("ok") else None
            if r.get("ok") and then_scan and best and not stop_event.is_set():
                pn = int(best.get("procs", 1) or 1)
                tn = int(best.get("threads", 1) or 1)
                try:
                    if pn > 1:        # 병렬이 빠름 → pscan(빠른 용량, 1단계 드릴다운)
                        sr = self.start_scan(path, size_mode=size_mode, engine="pscan",
                                             processes=pn, threads=tn,
                                             one_file_system=one_file_system, find=find)
                    else:             # 단일이 빠름(빠른 저장소) → threads(상세 트리). 파일 찾기를 골랐으면 pscan 으로 돈다
                        sr = self.start_scan(path, size_mode=size_mode, engine="threads",
                                             one_file_system=one_file_system, find=find)
                    scan_id = sr.get("scan_id") if sr.get("ok") else None
                    if not sr.get("ok"):    # 측정은 끝났는데 본 스캔이 시작되지 않았다 — 사유를 남긴다(예전엔 아무 표시 없이 끝났다)
                        start_err = "측정은 끝났지만 스캔을 시작하지 못했습니다: %s" % (sr.get("reason") or "알 수 없는 이유")
                    start_note = sr.get("find_note")
                except Exception as exc:  # noqa: BLE001
                    scan_id = None
                    start_err = "측정은 끝났지만 스캔을 시작하지 못했습니다: %s" % exc
            with self._autotune_lock:
                if self._autotune is not None:
                    self._autotune["running"] = False
                    self._autotune["done"] = True
                    self._autotune["phase"] = "done"
                    self._autotune["results"] = r.get("results", [])
                    self._autotune["best"] = best
                    self._autotune["note"] = r.get("note", "")
                    self._autotune["scan_id"] = scan_id
                    self._autotune["find_note"] = start_note
                    if not r.get("ok"):
                        self._autotune["error"] = r.get("error")
                    elif start_err:
                        self._autotune["error"] = start_err

        threading.Thread(target=_run, name="autotune", daemon=True).start()
        return {"ok": True, "started": True}

    def autotune_status(self) -> dict:
        """진행 중/완료된 오토튜닝의 현재 스냅샷(단계별 결과 + best + 시작된 스캔)."""
        with self._autotune_lock:
            if self._autotune is None:
                return {"ok": True, "running": False, "done": False, "results": []}
            return {"ok": True, **{k: v for k, v in self._autotune.items()}}

    def autotune_stop(self) -> dict:
        with self._autotune_lock:
            if self._autotune_stop is not None:
                self._autotune_stop.set()
        return {"ok": True}

    # ----- 대상 분석(디렉터리 깊이 구조 측정) -----
    def analyze_start(self, *, path=None, max_depth=0, dir_limit=0,
                      time_budget=0.0, workers=8) -> dict:
        """백그라운드로 깊이 구조 분석을 시작한다(파일 stat·DB 없이, 빠름).

        analyze_status() 로 폴링해 진행/결과를 보여준다.
        """
        from . import analyzer as anamod
        if not path:
            path = self.mount_bases[0] if self.mount_bases else None
        if not path:
            return {"ok": False, "error": "분석할 경로를 지정하세요(허용 경로 없음)."}
        ok, why = self.path_allowed(path)
        if not ok:
            return {"ok": False, "error": why}
        try:
            max_depth = max(0, int(max_depth or 0))
            dir_limit = max(0, int(dir_limit or 0))
            time_budget = max(0.0, float(time_budget or 0.0))
            workers = max(1, min(64, int(workers or 8)))   # 상한(tuning.HARD_CAP) — 10억이면 스레드 폭주
        except (TypeError, ValueError, OverflowError):
            max_depth, dir_limit, time_budget, workers = 0, 0, 0.0, 8
        with self._analyze_lock:
            if self._analyze and self._analyze.get("running"):
                return {"ok": False, "error": "이미 분석이 진행 중입니다."}
            self._analyze_stop = threading.Event()
            self._analyze = {"running": True, "done": False, "error": None,
                             "root": os.path.abspath(path), "started_at": time.time(),
                             "total_dirs": 0, "total_files": 0, "max_depth": 0,
                             "error_dirs": 0, "elapsed": 0.0, "result": None}
        stop_event = self._analyze_stop

        def _on_progress(p):
            with self._analyze_lock:
                if self._analyze is not None and self._analyze.get("running"):
                    self._analyze.update(
                        total_dirs=p.get("total", 0), total_files=p.get("files", 0),
                        max_depth=p.get("max_depth", 0), error_dirs=p.get("errors", 0),
                        elapsed=p.get("elapsed", 0.0))

        def _run():
            try:
                res = anamod.analyze_depth(
                    path, max_depth=max_depth, dir_limit=dir_limit,
                    time_budget=time_budget, workers=workers,
                    stop_event=stop_event, on_progress=_on_progress)
            except Exception as exc:  # noqa: BLE001
                res = {"ok": False, "error": "분석 오류: %s" % exc}
            with self._analyze_lock:
                if self._analyze is not None:
                    self._analyze["running"] = False
                    self._analyze["done"] = True
                    if res.get("ok"):
                        self._analyze["result"] = res
                        self._analyze.update(
                            total_dirs=res.get("total_dirs", 0),
                            total_files=res.get("total_files", 0),
                            max_depth=res.get("max_depth", 0),
                            error_dirs=res.get("error_dirs", 0),
                            elapsed=res.get("elapsed", 0.0))
                    else:
                        self._analyze["error"] = res.get("error")

        threading.Thread(target=_run, name="analyze", daemon=True).start()
        return {"ok": True, "started": True}

    def analyze_status(self) -> dict:
        """진행 중/완료된 대상 분석의 현재 스냅샷(완료 시 result 포함)."""
        with self._analyze_lock:
            if self._analyze is None:
                return {"ok": True, "running": False, "done": False, "result": None}
            return {"ok": True, **{k: v for k, v in self._analyze.items()}}

    def analyze_stop(self) -> dict:
        with self._analyze_lock:
            if self._analyze_stop is not None:
                self._analyze_stop.set()
        return {"ok": True}

    # ----- 튜닝 점검(OS 커널/마운트 설정 분석) -----
    def systune_check(self, *, scan_root=None) -> dict:
        """OS 커널/NFS 마운트 설정을 분석해 스캔 가속 튜닝 포인트를 점검한다."""
        from . import systune as sysmod
        if not scan_root:
            scan_root = self.mount_bases[0] if self.mount_bases else None
        why = None
        if scan_root:   # 대상이 답하지 않으면 경로를 풀지(realpath) 않는다 — 멈춘 NFS 에서 끝없이 기다렸다(2.24.1, 실측 130초)
            _ok, why = mountsmod.responds(scan_root)
        try:
            return sysmod.check(scan_root=scan_root, data_dir=self.data_dir, unresponsive=why)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": "점검 오류: %s" % exc}

    # ----- 트러블슈팅(실행 중 스캔 병목 진단) -----
    def troubleshoot(self, *, sample_sec: float = 1.2) -> dict:
        """실행 중인 스캔의 '어느 구간이 느린지'를 진단한다(워커 구간·처리량·프론티어).

        OK 가 아닌 결과는 자동으로 진단 이력(History)에 저장한다.
        """
        from . import troubleshoot as troubmod
        try:
            res = troubmod.diagnose(self, sample_sec=sample_sec)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": "진단 오류: %s" % exc}
        try:
            with self._ts_hist_lock:
                troubmod.record_if_problem(self.data_dir, res)
        except Exception:  # noqa: BLE001
            pass
        return res

    def troubleshoot_history(self, limit: int = 200) -> dict:
        from . import troubleshoot as troubmod
        with self._ts_hist_lock:
            return {"ok": True, "events": troubmod.load_history(self.data_dir, limit=limit)}

    def troubleshoot_history_clear(self) -> dict:
        from . import troubleshoot as troubmod
        with self._ts_hist_lock:
            return troubmod.clear_history(self.data_dir)

    # ----- 처리량 표본 24시간 저장(전용 metrics.db) -----
    def _rate_sampler_loop(self) -> None:
        """10초마다 진행값 델타로 처리량(초당 디렉터리/파일)을 계산해 metrics.db 에
        기록한다(대시보드가 닫혀 있어도 24시간치가 쌓인다)."""
        from . import troubleshoot as troubmod
        n = 0
        while not self._rate_stop.wait(10):
            try:
                prog = troubmod.latest_progress(self.data_dir)
                now = time.time()
                if prog and prog["status"] in ("discovering", "sizing", "running"):
                    prev = self._rate_prev
                    # 집계(sizing) 단계엔 discovered 가 멈춘다 — 집계 완료 수의
                    # 델타를 디렉터리/초로 기록해 24시간 차트가 끊기지 않게 한다.
                    dirs_now = (prog.get("processed") or 0) \
                        if prog.get("phase") == "sizing" else prog["discovered"]
                    if prev and prev[0] == prog["scan_id"]:
                        dt = now - prev[1]
                        if dt >= 1:
                            rd = max(0, dirs_now - prev[2]) / dt
                            rf = max(0, prog["files"] - prev[3]) / dt
                            rb = max(0, prog["bytes"] - prev[4]) / dt   # 처리 용량(B/s)
                            with self._rate_lock:
                                troubmod.append_rate_sample(
                                    self.data_dir, now, rd, rf, rb, prog["scan_id"])
                    self._rate_prev = (prog["scan_id"], now, dirs_now,
                                       prog["files"], prog["bytes"])
                else:
                    self._rate_prev = None
                n += 1
                if n % 30 == 0:            # 약 5분마다 24시간 초과분 정리
                    with self._rate_lock:
                        troubmod.trim_rate_samples(self.data_dir, keep_seconds=86400)
            except Exception:             # noqa: BLE001 — 샘플러가 죽으면 안 됨
                pass

    def rate_samples(self, *, seconds: int = 86400, max_points: int = 600) -> dict:
        from . import troubleshoot as troubmod
        with self._rate_lock:
            return {"ok": True, "seconds": seconds,
                    "samples": troubmod.load_rate_samples(
                        self.data_dir, seconds=seconds, max_points=max_points)}

    def throughput(self, *, bucket_sec: int = 60, max_buckets: int = 60) -> dict:
        """버킷별(1분/5분/10분/1시간) 처리량(용량·파일·디렉터리)."""
        from . import troubleshoot as troubmod
        with self._rate_lock:
            buckets = troubmod.throughput_buckets(
                self.data_dir, bucket_sec=bucket_sec, max_buckets=max_buckets)
        tb = sum(b["bytes"] for b in buckets)
        tf = sum(b["files"] for b in buckets)
        td = sum(b["dirs"] for b in buckets)
        return {"ok": True, "bucket_sec": bucket_sec, "buckets": buckets,
                "total_bytes": tb, "total_files": tf, "total_dirs": td}

    # ----- 테스트 데이터 생성 -----
    def _gentest_path_ok(self, path):
        """테스트 데이터 대상도 허용 마운트 경로 안이어야 한다(스캔·분석과 같은 규칙) — 예전엔 /tmp·/etc/x·
        <마운트>/../밖 에도 만들 수 있었다(2026-11 점검). 아직 없는 경로라 실제 경로(realpath)로 판정."""
        if self.mount_bases and not self._under_bases(os.path.abspath(str(path or ""))):
            return "허용된 마운트 경로 밖입니다. 허용: " + ", ".join(self.mount_bases)
        return None

    def gentest_validate(self, *, path, n_dirs, n_subdirs, n_files, file_size) -> dict:
        from . import gentest as genmod
        ok, why, plan = genmod.validate(path, n_dirs, n_subdirs, n_files, file_size)
        bad = self._gentest_path_ok(path)
        if bad:
            ok, why = False, bad
        return {"ok": ok, "error": why, "plan": plan}

    def gentest_start(self, *, path, n_dirs, n_subdirs, n_files, file_size) -> dict:
        """백그라운드로 샘플 디렉터리/파일을 생성한다(진행 폴링용)."""
        from . import gentest as genmod
        ok, why, plan = genmod.validate(path, n_dirs, n_subdirs, n_files, file_size)
        bad = self._gentest_path_ok(path)
        if bad:
            ok, why = False, bad
        if not ok:
            return {"ok": False, "error": why, "plan": plan}
        with self._gen_lock:
            if self._gen and self._gen.get("running"):
                return {"ok": False, "error": "이미 생성이 진행 중입니다."}
            self._gen_stop = threading.Event()
            self._gen = {"running": True, "done": False, "error": None,
                         "base": plan["base"], "plan": plan,
                         "created_dirs": 0, "created_files": 0, "written_bytes": 0,
                         "started_at": time.time()}
        stop = self._gen_stop

        def _progress(st):
            with self._gen_lock:
                if self._gen is not None:
                    self._gen.update(st)

        def _run():
            try:
                res = genmod.generate(
                    plan["base"], plan["n_dirs"], plan["n_subdirs"],
                    plan["n_files"], plan["file_size"],
                    progress_cb=_progress, stop_event=stop)
            except Exception as exc:  # noqa: BLE001
                res = {"ok": False, "error": "생성 오류: %s" % exc}
            with self._gen_lock:
                if self._gen is not None:
                    self._gen.update({k: res[k] for k in
                                      ("created_dirs", "created_files", "written_bytes")
                                      if k in res})
                    self._gen["running"] = False
                    self._gen["done"] = True
                    self._gen["stopped"] = bool(res.get("stopped"))
                    if not res.get("ok"):
                        self._gen["error"] = res.get("error")

        threading.Thread(target=_run, name="gentest", daemon=True).start()
        return {"ok": True, "started": True, "plan": plan}

    def gentest_status(self) -> dict:
        with self._gen_lock:
            if self._gen is None:
                return {"ok": True, "running": False, "done": False}
            return {"ok": True, **{k: v for k, v in self._gen.items()}}

    def gentest_stop(self) -> dict:
        with self._gen_lock:
            if self._gen_stop is not None:
                self._gen_stop.set()
        return {"ok": True}

    # ----- 시작 -----
    # 매니저 하트비트(updated_at)가 이보다 오래된 '진행 중' 스캔은 죽은 것으로 본다(다른 프로세스 판정용).
    _DUP_STALE_SECS = 900

    def _empty_root_with_history(self, path: str):
        """path 가 지금 텅 비었는데 같은 루트의 이전 완료 스캔에 데이터가 있으면 (scan_id, bytes), 아니면 None."""
        try:
            with os.scandir(path) as it:
                if next(it, None) is not None:
                    return None
        except OSError:
            return None
        try:
            mc = dbmod.connect(mgrmod.manager_db_path(self.data_dir))
            try:
                r = mc.execute("SELECT id, scanned_bytes FROM scans WHERE root_path=? AND status='done' "
                               "AND scanned_bytes > 0 ORDER BY id DESC LIMIT 1", (dbmod.db_text(path),)).fetchone()
            finally:
                mc.close()
        except Exception:  # noqa: BLE001 — 관리 DB 가 아직 없음
            return None
        return (int(r["id"]), int(r["scanned_bytes"])) if r else None

    def _active_scan_on(self, path: str, exclude=None):
        """루트 path 를 이미 스캔 중인 scan_id 를 돌려준다(없으면 None).

        같은 트리를 두 스캔이 동시에 걸으면 처리량이 반토막 나고, 업그레이드 재개 때마다 둘 다
        되살아나 끝나지 않는다(현장: #3/#4·#9/#10·#12/#13 이 같은 초에 쌍으로 시작). 이 프로세스가
        돌리는 스캔(_scans)은 확정으로, 다른 프로세스의 스캔은 매니저 DB 의 진행 상태 + 최근
        하트비트로 판정한다(죽은 스캔의 잔여 상태로 영원히 막히지 않도록 오래된 건 무시).
        """
        path = os.path.abspath(path)
        # 심볼릭 링크로 가리킨 같은 트리도 같은 루트로 본다(실제 경로 비교) — 예전엔 링크 경로로 같은 데이터를
        # 동시에 두 번 스캔할 수 있었다(2026-11 리뷰). 경로 문자열이 같으면 당연히 같다.
        def _same(a):
            a = os.path.abspath(a or "")
            if a == path:
                return True
            try:
                return os.path.realpath(a) == os.path.realpath(path)
            except (OSError, ValueError):
                return False
        with self._lock:
            for sid, rec in self._scans.items():
                if sid != exclude and _same(rec.get("path")):
                    return sid
            mine = set(self._scans.keys())
        # 다른 프로세스(CLI 등)의 스캔 — CLI scan 과 같은 함수(단일 정책, 40회차)
        return mgrmod.active_scan_on(self.data_dir, path, exclude=mine | {exclude},
                                     stale_secs=self._DUP_STALE_SECS)

    def start_scan(self, path: str, **kw) -> dict:
        """새 스캔을 시작한다. '중복 검사 → 등록 → 실행' 을 한 임계 구역에서 처리해, 동시 요청이
        같은 루트를 두 번 등록하지 못하게 한다(같은 루트가 이미 스캔 중이면 거부)."""
        # 경로가 답하는지 잠금 '밖'에서 먼저(2.24.1 — 실제 NFS 에서 잼): 예전엔 잠금을 쥔 채 isdir 에서 멈춰, NFS 서버가
        # 멈춘 경로 하나 때문에 건강한 다른 경로의 스캔(예약 · 포탈 · 반복)까지 서버가 돌아올 때까지 시작하지 못했다.
        ok_, why_ = mountsmod.responds(os.path.abspath(path))
        if not ok_:
            self._log("scan start refused: " + why_)
            return {"ok": False, "reason": why_, "unresponsive": True}
        with self._start_lock:
            return self._start_scan_locked(path, **kw)

    def _start_scan_locked(self, path: str, *, backend=None, size_mode=None,
                           one_file_system=None, engine=None,
                           processes=None, threads=None, confirm_outside=False,
                           auto_restart=False, fold_depth=None, allow_empty=False, exclude=None,
                           excluded_folder=False, mounts=None, find=None, find_soft=False,
                           find_only=False, delete_after=None) -> dict:
        path = os.path.abspath(path)
        ok, err = self.scan_path_check(path, confirm_outside)
        if not ok:
            return err
        # 파일 찾기(2.1.0): find=None → 설정의 기본 이름(find_auto 를 켰을 때만 — 예약·포털·반복 스캔),
        # 거짓 → 하지 않음, {"patterns", "case", "mode"} → 그 조건으로
        find_arg = find
        find_from_settings = False
        if find is None:
            _od = int(self.settings.get("find_older_days") or 0)
            if self.settings.get("find_auto") and (self.settings.get("find_patterns") or _od):
                find = {"patterns": self.settings.get("find_patterns") or [],
                        "case": self.settings.get("find_case", True), "mode": self.settings.get("find_mode")}
                if _od:                     # 'N일보다 오래된'(2.23.0) — 이 스캔을 시작하는 지금부터 센다(반복은 회차마다 다시)
                    find["period"] = {"basis": "m", "older_days": _od}
                if self.settings.get("find_count_only"):     # 예약·포털·반복 스캔의 기본 찾기도 목록 없이 수·용량만(2.7.0)
                    find["list"] = False
                find_from_settings = True
        elif not find:
            find = None
        elif not isinstance(find, dict):
            return {"ok": False, "reason": "파일 찾기 설정이 올바르지 않습니다"}
        find_spec, _ferr = findmod.normalize_spec(find)
        if _ferr:
            return {"ok": False, "reason": _ferr}
        # 찾기만(2.19.0): 용량·폴더 집계 없이 파일만 찾는다 — 직접 준 찾을 이름(또는 기간)이 있어야 한다
        find_only = bool(find_only)
        if find_only and (find_spec is None or find_from_settings):
            return {"ok": False, "reason": "‘찾기만’은 찾을 이름(또는 기간)을 적어야 합니다"}
        find_keep = find_spec               # 반복 스캔의 다음 회차에 넘길 조건(이번에 저장 폴더 문제로 건너뛰어도 유지)
        find_note = None
        # 제외 디렉터리: 지정하지 않으면 설정(scan_exclude) — 예약·포탈·반복 스캔도 같은 규칙(단일 소스 excludes.py)
        if exclude is None:
            exclude = self.settings.get("scan_exclude") or []
        _bad = exclmod.validate(exclude)
        if _bad:
            return {"ok": False, "reason": _bad}
        # 이 루트에 적용할 규칙 / 이번 스캔에서 빼는 규칙(루트 밖 경로·루트 자신에 맞는 규칙 — 제외해 둔 폴더를 그 폴더만
        # 따로 스캔할 때 그 안의 같은 이름·같은 단어 폴더까지 빠지지 않게, 1.99.51)
        exclude_self = exclmod.self_matching(exclude, path) if excluded_folder else []
        exclude, exclude_dropped = exclmod.split_for_root(exclude, path, drop_self=bool(excluded_folder))
        dup = self._active_scan_on(path)
        if dup is not None:
            self._log("scan start 거부: %s 는 이미 스캔 #%s 가 진행 중(중복 방지)" % (path, dup))
            return {"ok": False, "duplicate": True, "scan_id": dup,
                    "reason": "이미 같은 경로를 스캔 중입니다(#%s). 끝나거나 중지한 뒤 다시 시작하세요." % dup}
        empty = self._empty_root_with_history(path)
        if empty and not allow_empty:
            # NAS 마운트가 빠져 빈 마운트 지점만 남은 경로를 새로 스캔하면 '0바이트 완료'가 그 루트의 최신 결과가
            # 된다. 이전에 데이터가 있던 경로가 지금 텅 비었으면 시작하지 않는다(정말 비었다면 allow_empty).
            self._log("scan start 거부: %s 가 비어 있음(이전 완료 스캔 #%s = %s) — 마운트 확인 필요"
                      % (path, empty[0], _human_bytes(empty[1])))
            return {"ok": False, "empty_root": True,
                    "reason": ("대상 경로가 비어 있습니다(이전 완료 스캔 #%s 는 %s). NAS 마운트가 빠졌는지 확인하세요. "
                               "정말 비었다면 allow_empty 로 다시 시작하세요." % (empty[0], _human_bytes(empty[1])))}
        # fold_depth: None 이면 설정 기본값(fold_depth)을 쓰고, 주면 이번 스캔만 그 값으로 오버라이드
        if fold_depth is not None:
            try:
                fold_depth = max(0, min(100000, int(fold_depth)))
            except (TypeError, ValueError, OverflowError):
                fold_depth = None
        # 지정하지 않은 옵션은 설정의 기본값을 사용
        if backend is None:
            backend = self.settings.get("default_backend", "native")
        if size_mode is None:
            size_mode = self.settings.get("default_size_mode", "disk")
        if one_file_system is None:
            one_file_system = bool(self.settings.get("default_one_file_system", False))
        if backend not in ("native", "du"):
            backend = "native"
        if size_mode not in ("disk", "apparent"):
            size_mode = "disk"
        if engine is None:
            engine = self.settings.get("default_engine") or "threads"
        if engine not in ("threads", "pscan"):
            engine = "threads"
        if find_only:
            engine = "pscan"                # 찾기만은 빠른 병렬 스캔의 '이름이 맞은 파일만 stat' 길로 돈다(알리지 않는다 — 고를 것이 없다)
        find_base = None
        if find_spec is not None and engine != "pscan":
            # 파일 찾기는 빠른 병렬 스캔(pscan)이 훑는 김에 한다. 화면에서 직접 고른 찾기면 엔진을 바꾸고 알린다.
            # 설정에서 온 찾기(예약·포털·반복)는 엔진을 바꾸지 않는다 — 폴더 트리 깊이가 달라져 되풀이 스캔의 비교가 깨진다.
            if find_from_settings:
                find_spec = None
                find_note = "파일 찾기는 빠른 병렬 스캔에서만 합니다 — 이번 스캔은 찾기 없이 진행합니다."
            else:
                engine = "pscan"
                find_note = ("파일 찾기는 빠른 병렬 스캔에서만 합니다 — 이번 스캔은 빠른 병렬 스캔으로 진행합니다"
                             "(폴더별 용량은 1단계까지만 저장됩니다).")
        if find_spec is not None:
            # 기간 조건(2.5.0)의 기준이 생성 시각인데 이 경로(마운트)가 알려 주지 않으면 시작하지 않는다 —
            # 조용히 0개를 찾았다고 하지 않는다. 예약·반복 스캔은 용량 스캔까지 막지 않고 찾기만 건너뛴다.
            _bw = findmod.btime_why(find_spec, path)
            if _bw:
                if not (find_from_settings or find_soft):
                    return {"ok": False, "reason": _bw}
                find_spec = None
                find_note = _bw + " — 이번 스캔은 찾기 없이 진행합니다."
                self._log("scan start: " + find_note)
        if find_spec is not None:
            find_base = self.find_base_dir()
            _pb = findmod.probe_dir(find_base, [path])
            if not _pb["ok"]:
                _why = "찾은 목록 저장 폴더(%s): %s" % (find_base, _pb["error"])
                if not (find_from_settings or find_soft):
                    return {"ok": False, "reason": _why}
                find_spec = None            # 예약·포털·반복 스캔은 용량 스캔까지 막지 않는다(찾기만 건너뛴다)
                find_note = _why + " — 이번 스캔은 찾기 없이 진행합니다."
                self._log("scan start: " + find_note)
        delete_cfg = None
        if delete_after:
            # 찾으면 바로 지우기(2.20.0) — 시작할 때 승인받는다(로그인은 HTTP 처리에서 확인). 찾기가 끝까지 돌면 그 목록 전체를
            # 기존 '찾은 파일 지우기'로 곧바로 지운다(같은 검사 · 지우기 직전 재확인 · 줄마다 기록 · 감사 로그 · 스스로 멈춤)
            _dw = self._delete_after_why(path, find_spec, find_from_settings, find_base, auto_restart, delete_after)
            if _dw:
                return {"ok": False, "_status": 403 if "꺼져" in _dw else 400, "reason": _dw}
            delete_cfg = {"at": time.time(), "ip": str(delete_after.get("ip") or "")[:64],
                          "max": delete_after.get("max")}
        if find_only and find_spec is None:
            # 찾기만인데 찾기가 빠졌다(저장 폴더 · 생성 시각 문제 — 반복의 다음 회차처럼 find_soft 일 때) — 보통 용량 스캔으로
            # 조용히 바꿔 돌지 않는다(2.19.0 리뷰: 반복 회차가 'done' 용량 스캔이 됐다)
            self._log("scan start 거부: 찾기만인데 찾기를 할 수 없음 — %s" % (find_note or ""))
            return {"ok": False, "reason": "찾기만을 할 수 없습니다 — " + (find_note or "찾기 조건이 없습니다")}
        # 분산 마운트(같은 저장소를 다른 노드로 마운트한 경로 — 설정 node_mounts): None=등록된 것 전부,
        # 숫자=앞에서 그 수만큼, 목록=등록된 것 중 그 경로들, 0·빈 목록=쓰지 않음. 빠른 병렬 스캔(pscan)만 쓴다.
        use_mounts = self.pick_mounts(mounts)
        mounts_note = None
        mounts_info = None
        if use_mounts and engine != "pscan":
            mounts_note = "분산 마운트는 빠른 병렬 스캔에서만 씁니다 — 이번 스캔은 마운트 하나로 진행합니다."
            use_mounts = []
        elif use_mounts:
            # 같은 폴더로 확인된 마운트만 쓴다(확인은 제한 시간 안에 — 응답 없는 마운트가 시작을 붙잡지 않게).
            # 하나도 확인되지 않으면 마운트 하나로 진행한다(스캔은 막지 않는다).
            mounts_info = mountsmod.equivalents(path, use_mounts)
            if find_spec is not None and findmod.needs_btime(find_spec):
                # 생성 시각으로 찾을 때는 그 시각을 알려 주는 마운트만 쓴다 — 알려 주지 않는 마운트로 훑은 폴더의
                # 파일이 조용히 빠지지 않게(마운트마다 NFS 버전·옵션이 다를 수 있다).
                _keep = []
                for _e in mounts_info["use"]:
                    _bw = findmod.btime_why(find_spec, _e["path"])
                    if _bw:
                        mounts_info["dropped"].append({"mount": _e["mount"],
                                                       "reason": "생성 시각을 알려 주지 않아 이번 찾기에는 쓰지 않음"})
                    else:
                        _keep.append(_e)
                if len(_keep) != len(mounts_info["use"]):
                    mounts_info["use"] = _keep
                    use_mounts = [_e["mount"] for _e in _keep]
                    mounts_info["distinct"] = len({_e.get("dev") for _e in _keep})
            if not mounts_info["use"]:
                mounts_note = "확인된 분산 마운트가 없어 마운트 하나로 진행합니다."

        mgrmod.init_manager(self.data_dir)
        db_path = mgrmod.make_run_db_path(self.data_dir, path)
        scan_id = mgrmod.register_scan(
            self.data_dir, root_path=path, db_path=db_path,
            backend=("pscan" if engine == "pscan" else backend), size_mode=size_mode,
        )
        readonly = _path_readonly(path) if self.settings.get("check_readonly", True) else None
        find_cfg = None
        if find_spec is not None:           # 스캔마다 따로 저장한다: <저장 폴더>/<스캔 번호>_<시작한 날>
            find_cfg = {"spec": find_spec,
                        "dir": os.path.join(find_base, "%04d_%s" % (scan_id, time.strftime("%Y-%m-%d")))}
            if find_only:                   # 찾기만(2.19.0) — 스캔 기록의 찾기 설정에 남긴다(단일 기준: mgrmod.find_only)
                find_cfg["only"] = True
            if delete_cfg:                  # 찾으면 바로 지우기(2.20.0) — 시작 때의 승인(시각 · 접속 주소 · 상한)을 기록에 남긴다
                find_cfg["delete_after"] = delete_cfg
        if auto_restart:                    # 완료(done) 시 같은 설정으로 자동 재시작(반복)
            with self._lock:
                self._auto_restart[scan_id] = {
                    "path": path, "backend": backend, "size_mode": size_mode,
                    "one_file_system": one_file_system, "engine": engine,
                    "processes": processes, "threads": threads, "exclude": list(exclude),
                    "mounts": list(use_mounts),
                    # 파일 찾기: 직접 고른 조건이면 그대로, 설정에서 온 것이면 다음에도 설정을 다시 읽는다(None)
                    "find": None if (find_arg is None) else (find_keep or False),
                    "find_only": find_only,
                }
            self._save_auto_restart()       # 재시작·업그레이드 후에도 반복이 살아남도록 디스크에 기록
        self._log("scan #%d start: %s (engine=%s, backend=%s, size=%s, x=%s, ro=%s, loop=%s%s)" % (
            scan_id, path, engine, backend, size_mode, one_file_system, readonly, auto_restart,
            (", find=%s → %s" % (findmod.spec_text(find_spec), find_cfg["dir"])) if find_cfg else ""))
        # 이번 시작에 사용한 파라미터 + 적용된 변수를 기억한다(다음 시작 폼 복원·참고용).
        try:
            # 읽기(복사) ~ 저장을 잠금 안에서 — 그 사이에 화면이 바꾼 설정을 옛 복사본으로 되돌리지 않게(2.19.0)
            self._settings_lock.acquire()
            merged = dict(self.settings)
            merged["last_scan"] = {
                "path": path, "backend": backend, "size_mode": size_mode,
                "one_file_system": bool(one_file_system), "engine": engine,
                "auto_restart": bool(auto_restart),
                "workers": int(getattr(self, "workers", None) or self.settings.get("scan_workers", 8) or 8),
                "fold_depth": int(fold_depth if fold_depth is not None else (self.settings.get("fold_depth", 4) or 0)),
                "max_depth": int(self.settings.get("scan_max_depth", 0) or 0),
                "db_max_gb": int(self.settings.get("db_max_gb", 0) or 0),
                "min_free_gb": int(self.settings.get("min_free_gb", 0) or 0),
                "hardlink_dedup": bool(self.settings.get("hardlink_dedup", True)),
                "check_readonly": bool(self.settings.get("check_readonly", True)),
                "exclude": list(exclude),
                "ts": time.time(),
            }
            self._save_settings(merged)
        except Exception:  # noqa: BLE001 — 기억 실패가 스캔을 막지 않는다
            pass
        finally:
            try:
                self._settings_lock.release()
            except RuntimeError:            # 잠그기 전에 실패했으면(일어나지 않지만) 풀 것이 없다
                pass
        if engine == "pscan":
            self._launch_pscan(scan_id, db_path, path, size_mode,
                               processes=processes, threads=threads,
                               one_file_system=one_file_system, exclude=exclude, mounts=use_mounts,
                               find=find_cfg)
        else:
            self._launch(scan_id, db_path, path, backend, size_mode,
                         one_file_system, resume=False, fold_depth=fold_depth, exclude=exclude)
        return {"ok": True, "scan_id": scan_id, "db_path": db_path, "exclude": list(exclude),
                "exclude_dropped": exclude_self,     # 이 폴더 자신에 맞아 이번 스캔에서 뺀 규칙(따로 스캔일 때만)
                "root_path": path, "backend": backend, "size_mode": size_mode,
                "engine": engine, "processes": processes, "threads": threads,
                "mount_readonly": readonly,
                # 분산 마운트: 쓰는 마운트·쓰지 않는 마운트(사유)·서로 다른 연결 수 — 화면이 시작 직후 알린다
                "mounts": ({"use": [e["mount"] for e in mounts_info["use"]], "dropped": mounts_info["dropped"],
                            "distinct": mounts_info["distinct"]} if mounts_info else None),
                "mounts_note": mounts_note,
                # 파일 찾기: 이번 스캔의 조건·저장 폴더(안 하면 None)와 알림(엔진을 바꿨거나 찾기를 건너뛴 사유)
                "find": find_cfg, "find_note": find_note, "find_only": bool(find_cfg and find_cfg.get("only")),
                "delete_after": bool(find_cfg and find_cfg.get("delete_after"))}

    def _known_scan_roots(self) -> list:
        """지금까지 스캔한 경로(중복 없이, 최근 것부터 최대 200개)."""
        out: list = []
        try:
            mc = dbmod.connect(mgrmod.manager_db_path(self.data_dir))
            try:
                for r in mc.execute("SELECT root_path FROM scans ORDER BY id DESC LIMIT 2000"):
                    p = dbmod.fs_text(r[0])
                    if p and p not in out:
                        out.append(p)
                        if len(out) >= 200:
                            break
            finally:
                mc.close()
        except Exception:  # noqa: BLE001 — 관리 DB 가 아직 없음
            pass
        return out

    def find_base_dir(self) -> str:
        """찾은 파일 목록을 저장하는 폴더(설정 find_dir, 비어 있으면 <데이터 폴더>/found). 스캔마다 그 아래에 따로 둔다."""
        d = (self.settings.get("find_dir") or "").strip()
        return d or os.path.join(self.data_dir, "found")

    # ----- 찾은 목록을 서버의 디스크에 저장(2.9.0) -----
    def find_export_dir(self) -> str:
        """찾은 목록을 서버에 저장할 때의 폴더(설정 find_export_dir, 비어 있으면 <데이터 폴더>/export).
        스캔마다 그 아래에 따로 둔다(findsave.sub_dir)."""
        d = (self.settings.get("find_export_dir") or "").strip()
        return d or os.path.join(self.data_dir, "export")

    def find_export_save(self, body: dict, ip: str = "") -> dict:
        """찾은 목록(what="list", 기본) 또는 지운 기록(what="deleted")을 이 서버의 내보내기 폴더에 파일로 쓴다.
        인자·거절 사유·내용은 내려받기와 같다(findexport.plan): path · pi · fmt · todo · files · prefix · rm · guard · compress ·
        lines(항목 N개마다 나눠 ZIP 하나에 — 2.10.0) · parts(K 조각으로 고르게 나눠 ZIP 하나에 — 2.17.0)."""
        row, fi, err = self._find_delete_target(body)
        if err:
            return err
        if fi is None or not fi.get("dir"):
            return {"ok": False, "_status": 404, "reason": "이 스캔은 파일 찾기를 하지 않았습니다."}
        what = body.get("what", "list")
        if what not in findsavemod.WHATS:
            return {"ok": False, "_status": 400, "reason": "what 은 list 또는 deleted 여야 합니다."}
        sid, root, fdir = int(row["id"]), dbmod.fs_text(row["root_path"]), fi["dir"]

        def arg(name):                      # 본문의 값 → 글자(내려받기의 주소 인자와 같은 꼴로 — 준비 함수가 같은 검사를 한다)
            v = body.get(name)
            if isinstance(v, bool):
                return "1" if v else "0"
            if isinstance(v, int):
                return str(v)
            return v if isinstance(v, str) else ""
        # 본문 값의 꼴 — 글자여야 할 값·참/거짓이어야 할 값이 다른 꼴(목록·소수 등)이면 조용히 기본값으로 바꾸지 않고 알린다
        for _k in (("compress",) if what == "deleted" else ("fmt", "prefix", "rm", "compress")):
            if body.get(_k) is not None and not isinstance(body.get(_k), str):
                return {"ok": False, "_status": 400, "reason": "%s 는 글자여야 합니다." % _k}
        for _k in (() if what == "deleted" else ("todo", "files", "guard")):
            if body.get(_k) is not None and not isinstance(body.get(_k), (bool, int, str)):
                return {"ok": False, "_status": 400, "reason": "%s 는 참/거짓이어야 합니다." % _k}
        _n = body.get("lines")              # 참/거짓은 수가 아니다(true 가 '1줄마다'로 읽히지 않게)
        if _n is not None and (isinstance(_n, bool) or not isinstance(_n, (int, str))):
            return {"ok": False, "_status": 400, "reason": "lines 는 정수여야 합니다."}
        _n = body.get("parts")              # (개수로 나눠 담기 — 2.17.0. 같은 까닭)
        if _n is not None and (isinstance(_n, bool) or not isinstance(_n, (int, str))):
            return {"ok": False, "_status": 400, "reason": "parts 는 정수여야 합니다."}
        if what == "deleted":
            plan, perr = findexpmod.plan_deleted(sid, fdir, arg)
            scope = "지운 기록"
        else:
            sub, pi, _picks, err = self._find_scope({"path": body.get("path"), "pi": body.get("pi")}, root, fi)
            if err:
                return err
            plan, perr = findexpmod.plan(sid, root, fdir, fi, sub, pi, arg)
            pats = fi.get("patterns") or []
            scope = sub + ((" · 이름 " + findmod.pattern_label(pats[pi])) if pi is not None else "")
        if perr:
            return {"ok": False, "_status": perr[0], "reason": perr[1]}
        base = self.find_export_dir()
        why = self.find_export_why(base)
        if why:
            return {"ok": False, "_status": why[0], "reason": why[1]}
        out_dir = findsavemod.sub_dir(base, fdir, sid)
        pb = findmod.probe_dir(out_dir)     # 만들 수 있고 쓸 수 있는 폴더인가(없으면 만든다)
        if not pb["ok"]:
            return {"ok": False, "_status": 400, "reason": "내보내기 폴더(%s): %s" % (out_dir, pb["error"])}
        return self.findsave.start(scan_id=sid, found_dir=fdir, what=what, plan=plan, out_dir=out_dir, scope=scope, ip=ip,
                                   min_free=findmod.MIN_FREE_BYTES)

    def find_export_why(self, base: str):
        """지금의 내보내기 폴더(base)에 저장할 수 없는 사유 → (HTTP 상태, 글) 또는 None. 화면의 표시와 시작 검사가 같이 쓴다.
          · 찾은 목록 저장 폴더 안쪽이면 안 된다 — 프로그램이 관리하는 목록 폴더에 내보낸 파일이 섞인다
          · 디스크의 빈 곳이 하한(찾은 목록 저장과 같은 값) 아래면 안 된다 — 끝까지 채우면 스캔 기록도 못 쓴다"""
        fbase = self.find_base_dir()
        if findmod.inside(base, fbase) or findmod.inside(os.path.realpath(base), os.path.realpath(fbase)):
            return 400, ("내보내기 폴더(%s)가 찾은 목록 저장 폴더(%s) 안쪽입니다 — 설정에서 내보내기 폴더를 다른 곳으로 "
                         "정하세요." % (findmod.safe_text(base), findmod.safe_text(fbase)))
        low = findsavemod.low_space_why(findsavemod.free_bytes(base), findmod.MIN_FREE_BYTES)
        if low:
            return 507, low
        return None

    def find_export_save_status(self, row, fi) -> dict:
        """상태 응답에 붙일 '서버에 저장' 값 — 지금 것 또는 마지막 결과(save), 다른 스캔에서 도는 것(save_other),
        이 스캔의 파일이 놓이는 폴더(save_dir)와 그 디스크의 빈 곳(save_free — 알 수 없으면 None),
        지금 저장할 수 있는지(save_can)와 못 하는 사유(save_why)."""
        fdir = fi["dir"]
        base = self.find_export_dir()
        why = self.find_export_why(base)
        return {"save": self.findsave.status(fdir), "save_other": self.findsave.other(fdir),
                "save_dir": findmod.safe_text(findsavemod.sub_dir(base, fdir, int(row["id"]))),
                "save_free": findsavemod.free_bytes(base), "save_can": why is None, "save_why": why[1] if why else None,
                # 콘솔 삭제 전용 목록(2.13.0)을 저장한 뒤 화면이 보여 줄 명령의 'cd <프로그램 폴더>' — 이 서버의 설치 위치
                "app_dir": findmod.safe_text(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))}

    # ----- 찾은 파일 지우기(2.2.0) -----
    def _finddel_audit(self, action: str, ok: bool, detail: str = "", ip: str = "") -> None:
        auditmod.record(self.data_dir, action=action, ok=ok, ip=ip, detail=detail)

    def _finddel_ended(self, job: dict, state: str, hold) -> None:
        """지우기의 한 회차가 끝났다 — 사람이 알아야 할 끝만 알린다(2.11.0): 다 끝남 · 오류 · 스스로 멈춤.
        사람이 멈춘 것·그만둔 것·다음 시간대를 기다리는 것은 알리지 않는다(여러 날에 걸친 작업이 밤마다 메일을 보내지 않게).
        알림 정책은 스캔과 같은 설정을 쓴다(웹훅 주소 · ‘작업 완료시’ · ‘장애 발생시’). 보내는 일은 따로 — 지우기를 붙잡지 않는다."""
        kind = "done" if state == "done" else ("stopped" if (state == "error" or hold in ("trip", "error")) else None)
        if kind is None:
            return
        threading.Thread(target=self._finddel_notify, args=(dict(job), state, hold, kind), name="find-del-notify",
                         daemon=True).start()

    def _finddel_notify(self, job: dict, state: str, hold, kind: str) -> None:
        try:
            from . import notify as notifymod
            why = job.get("err") or job.get("note") or ""
            nums = {k: int(job.get(k) or 0) for k in ("count", "done", "deleted", "deleted_bytes", "gone", "changed",
                                                      "failed", "unsafe", "pending")}
            host = socket.gethostname()
            webhook = self.settings.get("notify_webhook", "")
            if webhook:
                notifymod.send(webhook, dict(nums, event="find_delete_finished", scan_id=job.get("scan_id"),
                                             root_path=job.get("root"), status=state, hold=hold or "",
                                             rounds=int(job.get("round") or 0), hostname=host, error=str(why)[:500],
                                             deleted_human=_human_bytes(nums["deleted_bytes"])))
            gate = ("notify_on_done", True) if kind == "done" else ("notify_on_error", True)
            if not (self.settings.get(gate[0], gate[1]) and self.settings.get("notify_email")
                    and self.settings.get("smtp_host")):
                return
            label = "찾은 파일 지우기 완료" if kind == "done" else "찾은 파일 지우기 멈춤(확인 필요)"
            body = ("%s\n\n스캔 #%s\n경로     : %s\n호스트   : %s\n상태     : %s\n"
                    "지울 파일: %s\n지움     : %s (%s)\n이미 없음: %s\n달라져서 건너뜀: %s\n지우지 못함: %s\n"
                    "경로가 바뀌어 건너뜀: %s\n회차     : %s\n"
                    % (label, job.get("scan_id"), job.get("root"), host, state,
                       "{:,}".format(nums["count"]), "{:,}".format(nums["deleted"]), _human_bytes(nums["deleted_bytes"]),
                       "{:,}".format(nums["gone"]), "{:,}".format(nums["changed"]), "{:,}".format(nums["failed"]),
                       "{:,}".format(nums["unsafe"]), int(job.get("round") or 0)))
            if why:
                body += "사유     : %s\n" % why
            notifymod.send_email(self.settings, "[isilon_usage] %s: %s — %s개 지움" % (
                label, job.get("root"), "{:,}".format(nums["deleted"])), body)
        except Exception:  # noqa: BLE001 — 알림 실패가 다른 일을 막지 않게
            pass

    def _finddel_tick(self) -> None:
        """기다리는 지우기 작업이 이어 할 때가 됐으면 다음 회차를 시작한다. 사람이 ‘이어서 지우기’를 누를 때와 같은 조건을
        본다(설정이 켜져 있는가 · 끝난 스캔인가 · 목록이 있는가 …) — 조건이 안 되면 기다린 채로 사유를 화면에 보인다."""
        j = self.finddel.due()
        if j is None:
            return
        row, fi, err = self._find_delete_target({"scan_id": j.scan_id})
        why = (err.get("reason") if err else None) or self.find_delete_why(row, fi)
        if not why and (fi or {}).get("dir") != j.found_dir:
            why = "이 스캔의 목록 폴더가 바뀌었습니다."
        if why:
            self.finddel.blocked(j.id, why)
            return
        with self._dry_gate:                 # 사람이 이어 할 때와 같게 — 도는 모의 실행을 멈추고 시작한다
            self.finddry.stop_all(10.0)
            self.finddel.wake(j.id)

    def _finddel_restore(self) -> None:
        """서버를 다시 켠 뒤 한 번 — 승인할 때 ‘다시 시작해도 이어 하기’를 켠 지우기 작업을 '기다림'으로 다시 올린다.
        여기서 지우기를 시작하지는 않는다(_finddel_tick 이 때와 조건을 본다). 한 번에 하나라, 여럿이면 가장 나중에 선 것만."""
        mconn = dbmod.connect(mgrmod.manager_db_path(self.data_dir))
        try:
            rows = mgrmod.list_scans(mconn, limit=1000)
        finally:
            mconn.close()
        cands = []
        for row in rows:
            fi = mgrmod.find_info(row)
            if not fi or not fi.get("dir") or row.get("status") not in mgrmod.DONE_STATES:
                continue
            try:                             # 스캔 하나의 작업 파일이 깨져 있어도 나머지는 본다
                at = finddelmod.adoptable(fi["dir"], int(row["id"]))
            except Exception as e:  # noqa: BLE001
                self._log("[find-delete] 스캔 #%s 의 작업 기록을 읽지 못함: %s: %s" % (row.get("id"), type(e).__name__, e))
                continue
            if at is not None:
                cands.append((at, int(row["id"]), row, fi))
        for _at, sid, row, fi in sorted(cands, key=lambda c: (c[0], c[1]), reverse=True):
            why = self.find_delete_why(row, fi)
            if why:
                self._log("[find-delete] 스캔 #%d 의 지우기 작업을 다시 올리지 않음: %s" % (sid, why))
                continue
            try:
                res = self.finddel.adopt(scan_id=sid, root=dbmod.fs_text(row["root_path"]), found_dir=fi["dir"])
            except Exception as e:  # noqa: BLE001
                self._log("[find-delete] 스캔 #%d 의 지우기 작업을 다시 올리지 못함: %s: %s" % (sid, type(e).__name__, e))
                continue
            if res.get("ok"):
                self._log("[find-delete] 스캔 #%d 의 지우기 작업을 다시 올림(허용 시간대에 이어 함)" % sid)
                return
            self._log("[find-delete] 스캔 #%d 의 지우기 작업을 다시 올리지 못함: %s" % (sid, res.get("reason")))

    def _finddel_loop(self) -> None:
        try:
            self._finddel_restore()
        except Exception as e:  # noqa: BLE001
            self._log("[find-delete] 다시 올릴 작업을 확인하지 못함: %s: %s" % (type(e).__name__, e))
        while not self._rate_stop.wait(FINDDEL_TICK_SECS):
            try:
                self._finddel_tick()
            except Exception as e:  # noqa: BLE001 — 한 번의 오류가 이 스레드를 끝내지 않게
                self._log("[find-delete] 기다리는 작업 확인 오류: %s: %s" % (type(e).__name__, e))

    def find_delete_why(self, row, fi, dry: bool = False) -> Optional[str]:
        """이 스캔의 찾은 목록으로 지울 수 없는 사유(지울 수 있으면 None). 화면 표시와 요청 검사가 같은 규칙을 쓴다.
        dry: 모의 실행(지우지 않음)의 사유 — 지우기가 꺼져 있어도 할 수 있고, 나머지 조건은 지우기와 같다."""
        if fi is not None and fi.get("count_only"):   # 목록 없이 수·용량만 센 스캔(2.7.0) — 지울 목록이 없다(모의 실행도 같다).
            return findmod.COUNT_ONLY_WHY             # 설정보다 먼저 본다(지우기를 켜도 되지 않으므로 그 안내를 하지 않는다)
        if not dry and not self.settings.get("find_delete"):
            return "찾은 파일 지우기가 꺼져 있습니다 — 설정의 ‘파일 이름 찾기’에서 켤 수 있습니다."
        if not finddelmod.supported():
            return "이 시스템에서는 안전하게 지우는 데 필요한 기능을 쓸 수 없습니다."
        if row is None or fi is None or not fi.get("dir"):
            return "이 스캔은 파일 찾기를 하지 않았습니다."
        if row.get("status") not in mgrmod.DONE_STATES or int(row["id"]) in self.running_ids():
            return "끝난 스캔의 목록만 지울 수 있습니다 — 스캔을 끝까지 마친 뒤 하세요."
        fdir = fi["dir"]
        if findmod.read_spec(fdir) is None:
            return "찾은 목록이 저장 폴더에 없습니다(%s)." % fdir
        return self._delete_place_why(dbmod.fs_text(row["root_path"]), fdir)

    AUTO_DELETE_COUNT_SECS = 6 * 3600     # 찾으면 바로 지우기: 지울 수를 세는 데 기다리는 시간 상한(넘으면 지우지 않는다)

    def _delete_after_why(self, path, find_spec, from_settings, find_base, auto_restart, d) -> Optional[str]:
        """'찾으면 바로 지우기'(2.20.0)를 시작할 수 없는 까닭(시작할 수 있으면 None). 지우기와 같은 규칙에 더해:
        시작할 때 스캔 경로를 그대로 적어 승인해야 하고, 반복 스캔과는 함께 쓰지 않는다(회차마다 저절로 지우게 된다)."""
        if not isinstance(d, dict):
            return "찾으면 바로 지우기 설정이 올바르지 않습니다."
        if find_spec is None or from_settings:
            return "찾으면 바로 지우기는 찾을 이름(또는 기간)을 적어야 합니다."
        if findmod.count_only(find_spec):
            return findmod.COUNT_ONLY_WHY
        if not self.settings.get("find_delete"):
            return "찾은 파일 지우기가 꺼져 있습니다 — 설정의 ‘파일 이름 찾기’에서 켤 수 있습니다."
        if not finddelmod.supported():
            return "이 시스템에서는 안전하게 지우는 데 필요한 기능을 쓸 수 없습니다."
        if findmod.period_only(find_spec):     # 기간만 = 그 기간의 모든 파일 — 스캔 경로 전체를 한 번에 지우지 않는다(2.5.0 규칙)
            return findmod.BULK_ROOT_WHY
        if auto_restart:
            return "찾으면 바로 지우기는 반복 스캔과 함께 쓸 수 없습니다 — 회차마다 저절로 지우게 되므로 한 번씩 승인하세요."
        typed = d.get("confirm")
        if not isinstance(typed, str) or os.path.abspath(typed.strip() or "/x\0") != path:
            return "확인으로 스캔 경로를 그대로 적어야 합니다(%s)." % path
        mx = d.get("max")
        # 상한은 꼭 적는다(2.20.1 — 사용자 결정): 승인이 '경로 적기' 하나라, 넓은 경로 · 넓은 이름이면 미리 보지 않고 많이 지울 수
        # 있었다. 상한을 넘게 찾으면 지우지 않고 멈춘다(직접 확인한 뒤 지운다)
        if mx is None:
            return "지울 수의 상한을 적어야 합니다 — 찾은 수가 그보다 많으면 지우지 않고 멈춥니다."
        if isinstance(mx, bool) or not isinstance(mx, int) or not (1 <= mx <= 10 ** 12):
            return "지울 수의 상한은 1 이상의 숫자여야 합니다."
        return self._delete_place_why(path, find_base or self.find_base_dir())

    def _auto_delete_start(self, scan_id: int, row: dict) -> None:
        """끝까지 돈 스캔이 '찾으면 바로 지우기'로 시작했으면 곧바로 지우기를 이어 시작한다(따로 도는 스레드)."""
        opt = mgrmod._json_obj(row.get("opt_find")) or {}
        da = opt.get("delete_after")
        if not isinstance(da, dict) or da.get("result"):
            return                          # 바로 지우기가 아니거나 이미 한 번 다뤘다(재개 등으로 다시 끝나도 두 번 하지 않는다)
        # 스레드를 띄우기 전에 '세는 중'을 남긴다 — 그 사이 화면이 '끝까지 돌지 않았다'로 잠깐 잘못 보이지 않게(2.20.0 리뷰)
        self._auto_delete_mark(int(scan_id), {"at": time.time(), "state": "preparing"})
        threading.Thread(target=self._auto_delete_run, args=(int(scan_id),), daemon=True,
                         name="auto-delete-%d" % int(scan_id)).start()

    def _auto_delete_mark(self, scan_id: int, res: dict) -> None:
        """바로 지우기의 결과를 스캔 기록의 찾기 설정에 남긴다(화면 · 다시 끝나도 두 번 하지 않음)."""
        try:
            mc = dbmod.connect(mgrmod.manager_db_path(self.data_dir))
            try:
                row2 = mgrmod.get_scan(mc, scan_id)
                opt2 = mgrmod._json_obj(dict(row2).get("opt_find")) if row2 is not None else None
                if isinstance(opt2, dict) and isinstance(opt2.get("delete_after"), dict):
                    opt2["delete_after"]["result"] = res
                    mgrmod.update_scan(mc, scan_id, opt_find=json.dumps(opt2))
                    mc.commit()
            finally:
                mc.close()
        except Exception:  # noqa: BLE001
            pass

    def _auto_delete_run(self, scan_id: int) -> None:
        """찾은 목록 전체를 기존 '찾은 파일 지우기'로 — 준비(세기) → 센 수로 시작. 화면에서 사람이 하는 것과 같은 길
        (find_delete_prepare · find_delete_op — 같은 검사 · 같은 기록)을 쓰고, 사람이 수를 입력하는 대신 시작 때의 승인을 쓴다.
        결과(시작함 · 지울 것 없음 · 하지 않은 까닭)는 스캔 기록의 찾기 설정에 남겨 화면이 보인다."""
        res = {"at": time.time(), "state": "refused"}
        ip = "auto"
        try:
            mc = dbmod.connect(mgrmod.manager_db_path(self.data_dir))
            try:
                row = mgrmod.get_scan(mc, scan_id)
            finally:
                mc.close()
            row = dict(row) if row is not None else None
            opt = mgrmod._json_obj((row or {}).get("opt_find")) or {}
            da = opt.get("delete_after") if isinstance(opt.get("delete_after"), dict) else {}
            ip = "auto(%s)" % (da.get("ip") or "-")
            fi = mgrmod.find_info(row) if row else None
            if row is None or row.get("status") not in mgrmod.DONE_STATES:
                res["reason"] = "스캔이 끝까지 돌지 않아 지우지 않았습니다."
            elif not fi or not fi.get("ok") or not fi.get("complete") or fi.get("lost") or fi.get("err"):
                res["reason"] = "찾은 목록이 온전하지 않아(일부만 찾음 · 저장 오류) 지우지 않았습니다 — 확인하고 직접 지우세요."
            elif not int(fi.get("total") or 0):
                res["state"], res["reason"] = "nothing", "찾은 파일이 없어 지울 것이 없습니다."
            else:
                root = dbmod.fs_text(row["root_path"])
                end_wait = time.time() + self.AUTO_DELETE_COUNT_SECS
                p = self.find_delete_prepare({"scan_id": scan_id, "path": root}, ip)
                while (not p.get("ok") and isinstance(p.get("busy"), dict) and p["busy"].get("state") in finddelmod.ACTIVE
                       and time.time() < end_wait):
                    # 다른 지우기 작업이 도는 중(지우기는 한 번에 하나) — 끝나면 이어서 한다. 멈춰 둔 작업(사람이 볼 것)은 기다리지 않는다
                    self._auto_delete_mark(scan_id, {"at": res["at"], "state": "preparing",
                                                     "reason": "다른 지우기 작업(스캔 #%s)이 끝나기를 기다리는 중" % p["busy"].get("scan_id")})
                    time.sleep(5.0)
                    p = self.find_delete_prepare({"scan_id": scan_id, "path": root}, ip)
                if not p.get("ok"):
                    res["reason"] = p.get("reason") or "지우기를 준비하지 못했습니다."
                else:
                    jid = p["job"]["id"]
                    end = time.time() + self.AUTO_DELETE_COUNT_SECS
                    j = self.finddel.current()
                    while j is not None and j.id == jid and j.state == "counting" and time.time() < end:
                        time.sleep(0.2)
                        j = self.finddel.current()
                    pub = j.public() if (j is not None and j.id == jid) else {}
                    cnt = int(pub.get("count") or 0)
                    mx = da.get("max")
                    if pub.get("state") != "ready":
                        res["reason"] = "지울 수를 세지 못했습니다(%s)." % (pub.get("state") or "작업 없음")
                        if pub.get("state") == "counting":
                            self.finddel.cancel(jid, found_dir=fi["dir"], ip=ip)
                    elif isinstance(mx, int) and cnt > mx:
                        self.finddel.cancel(jid, found_dir=fi["dir"], ip=ip)
                        res["reason"] = ("찾은 파일 %s개가 정한 상한(%s개)을 넘어 지우지 않았습니다 — 확인하고 직접 지우세요."
                                         % ("{:,}".format(cnt), "{:,}".format(mx)))
                    else:
                        st = self.find_delete_op("start", {"scan_id": scan_id, "job": jid, "count": cnt}, ip)
                        if st.get("ok"):
                            res.update(state="started", count=cnt, job=jid)
                        else:
                            res["reason"] = st.get("reason") or "지우기를 시작하지 못했습니다."
        except Exception as e:  # noqa: BLE001 — 바로 지우기의 실패가 서버를 멈추지 않게(까닭을 남긴다)
            if res.get("state") != "started":   # 지우기를 시작한 뒤의 예외는 '시작함'을 지우지 않는다(진행은 지우기 작업에)
                res["reason"] = "%s: %s" % (type(e).__name__, e)
        res.setdefault("reason", None)
        self._auto_delete_mark(scan_id, res)
        self._log("scan #%d 찾으면 바로 지우기: %s%s" % (scan_id, res["state"],
                                                     (" — " + str(res["reason"])) if res.get("reason") else
                                                     (" — %s개" % "{:,}".format(res.get("count") or 0))))
        try:
            self._finddel_audit("find_delete_auto", res["state"] == "started",
                              "scan=%s %s%s" % (scan_id, res["state"], (" — " + str(res["reason"])) if res.get("reason") else ""), ip)
        except Exception:  # noqa: BLE001
            pass

    def _delete_place_why(self, root: str, fdir: str) -> Optional[str]:
        """목록 저장 폴더나 데이터 폴더가 스캔 경로 안에 있으면 지우지 않는다(그 까닭, 없으면 None) — 지우기 허용 검사와
        '찾으면 바로 지우기'(2.20.0)의 시작 검사가 같은 규칙을 쓴다."""
        for _d in (fdir, self.data_dir):
            try:
                _rd = os.path.realpath(os.path.abspath(_d))
            except OSError:
                _rd = os.path.abspath(_d)
            if findmod.inside(_rd, os.path.realpath(root)) or findmod.inside(os.path.abspath(_d), root):
                return "목록 저장 폴더나 데이터 폴더가 스캔 경로 안에 있어 지우지 않습니다."
        return None

    def _find_delete_target(self, body: dict):
        """요청 본문의 scan_id → (스캔 행, 찾기 요약, 오류 응답 또는 None)."""
        sid = body.get("scan_id") if isinstance(body, dict) else None
        if isinstance(sid, bool) or not isinstance(sid, int) or not (0 < sid < 2 ** 63):
            return None, None, {"ok": False, "_status": 400, "reason": "scan_id 는 1 이상의 숫자여야 합니다."}
        try:
            mconn = dbmod.connect(mgrmod.manager_db_path(self.data_dir))
            try:
                row = mgrmod.get_scan(mconn, sid)
            finally:
                mconn.close()
        except Exception as e:  # noqa: BLE001
            return None, None, {"ok": False, "_status": 500, "reason": "스캔 기록을 읽지 못했습니다: %s" % e}
        if row is None:
            return None, None, {"ok": False, "_status": 404, "reason": "그 스캔이 없습니다."}
        row = dict(row)
        return row, mgrmod.find_info(row), None

    @staticmethod
    def _body_int(v, lo, hi) -> bool:
        return (not isinstance(v, bool)) and isinstance(v, int) and lo <= v <= hi

    def _find_scope(self, body: dict, root: str, fi: dict):
        """요청 본문의 범위 → (폴더, pi, 고른 줄 또는 None, 오류 응답 또는 None). 지우기 준비와 모의 실행이 같은 검사를 쓴다.
        범위: 폴더 path 아래 전부(pi: 찾는 이름 하나로 좁힘) 또는 items=[[조각, 줄]…](하나씩 고른 것)."""
        raw = body.get("path")
        if raw is not None and not isinstance(raw, str):
            return None, None, None, {"ok": False, "_status": 400, "reason": "path 는 문자열이어야 합니다."}
        sub = findmod.scope_path(raw, root)
        if sub is None:
            return None, None, None, {"ok": False, "_status": 400, "reason": "스캔 경로 밖입니다."}
        pi = body.get("pi")
        pats = fi.get("patterns") or []
        if pi is not None and not self._body_int(pi, 0, len(pats) - 1):
            return None, None, None, {"ok": False, "_status": 400, "reason": "pi(찾는 이름 번호)가 올바르지 않습니다."}
        items = body.get("items")
        picks = None
        if items is not None:
            if not isinstance(items, list) or not items or len(items) > finddelmod.MAX_ITEMS:
                return None, None, None, {"ok": False, "_status": 400,
                                          "reason": "items 는 1~%d개의 목록이어야 합니다." % finddelmod.MAX_ITEMS}
            picks = []
            for it in items:
                if not (isinstance(it, list) and len(it) == 2 and isinstance(it[0], str)
                        and self._body_int(it[1], 0, 2 ** 40)
                        and it[0].endswith(findmod.PART_EXT) and findmod.is_ours(it[0])):
                    return None, None, None, {"ok": False, "_status": 400, "reason": "items 의 항목이 올바르지 않습니다."}
                picks.append((it[0], it[1]))
        return sub, pi, picks, None

    def find_delete_dry(self, body: dict, ip: str = "") -> dict:
        """지우기 모의 실행(2.6.0) — 지우지 않고 지우기와 같은 확인만 돌려, 지금 지우면 어떻게 되는지와 걸릴 시간을 추정한다.
        범위는 지우기 준비와 같다(path·pi 또는 items). sample: 확인할 표본 수(없으면 기본값, 0 또는 "all" = 전부).
        지우지 않으므로 지우기가 꺼져 있어도, 기간만으로 찾은 목록의 스캔 경로 전체도 할 수 있다."""
        row, fi, err = self._find_delete_target(body)
        if err:
            return err
        why = self.find_delete_why(row, fi, dry=True)
        if why:
            return {"ok": False, "_status": 403, "reason": why}
        root = dbmod.fs_text(row["root_path"])
        sub, pi, picks, err = self._find_scope(body, root, fi)
        if err:
            return err
        sample = body.get("sample")
        if sample is None:
            sample = finddrymod.DEFAULT_SAMPLE
        elif sample == "all" or (type(sample) is int and sample == 0):
            sample = 0
        elif not self._body_int(sample, finddrymod.MIN_SAMPLE, finddrymod.MAX_SAMPLE):
            return {"ok": False, "_status": 400,
                    "reason": "sample 은 %d~%d 사이의 숫자이거나 \"all\"(전부)이어야 합니다."
                              % (finddrymod.MIN_SAMPLE, finddrymod.MAX_SAMPLE)}
        workers = body.get("workers")
        if workers is not None and not self._body_int(workers, 1, finddelmod.MAX_WORKERS):
            return {"ok": False, "_status": 400,
                    "reason": "workers 는 1~%d 사이여야 합니다." % finddelmod.MAX_WORKERS}
        pats = fi.get("patterns") or []
        with self._dry_gate:                 # 지우기 시작과 엇갈리지 않게(지우기 쪽이 모의 실행을 멈추고 '지우는 중'이 된 뒤에 본다)
            dj = self.finddel.current()
            if dj is not None and dj.state in ("running", "pausing"):
                return {"ok": False, "_status": 409,
                        "reason": "파일을 지우는 중에는 모의 실행을 하지 않습니다(스캔 #%s) — 같은 저장소를 함께 읽으면 잰 값이 "
                                  "틀어집니다." % dj.scan_id}
            return self.finddry.start(scan_id=int(row["id"]), root=root, found_dir=fi["dir"], path=sub, pi=pi,
                                      pattern=(pats[pi] if pi is not None else None), picks=picks, sample=sample,
                                      workers=workers, ip=ip)

    # ── 내용 점검(2.14.0) — 확장자와 실제 내용이 같은지 ──
    def check_options(self) -> dict:
        """시작 양식이 쓰는 값 — 고를 수 있는 깊이·표본·크기 상한·종류와, 이 서버에 있는 검사 명령."""
        return {"depths": [[d, checkmod.DEPTH_NAMES[d]] for d in checkmod.DEPTHS],
                "samples": list(checkmod.SAMPLES), "max_sample": checkmod.MAX_SAMPLE,
                "caps": list(checkmod.CAPS), "default_cap": checkmod.DEFAULT_CAP,
                "max_workers": checkmod.MAX_WORKERS, "default_workers": checkmod.DEFAULT_WORKERS,
                "max_rate": checkmod.MAX_RATE,
                "kinds": [[k, nm, n] for k, nm, n in checkmod.kinds_with_rules()],
                "tools": sorted(checkmod.find_tools()), "tool_formats": sorted(checkmod._TOOLS),
                "exclude_rules": len(self.settings.get("scan_exclude") or []),
                "one_fs": bool(self.settings.get("default_one_file_system")),
                "mount_bases": list(self.mount_bases or []),
                # 끝나면 엑셀 보고서를 어떻게 하는지(2.16.0 — 설정에서 바꾼다)
                "report": {"save": bool(self.settings.get("check_report_save", True)), "dir": self.check_report_dir(),
                           "mail": bool(self.settings.get("check_report_mail", True)),
                           "mail_mb": int(self.settings.get("check_report_mail_mb") or 10), "keep": xlsxmod.SAVE_KEEP}}

    def check_start(self, body: dict, ip: str = "") -> dict:
        """내용 점검을 시작한다. 폴더는 스캔과 같은 규칙으로 받는다(path_allowed — 허용된 마운트 경로 안의 디렉터리).
        스캔의 기본 제외 규칙(scan_exclude)과 ‘다른 파일 시스템으로 넘어가지 않기’ 설정을 그대로 따른다."""
        bad = lambda why: {"ok": False, "_status": 400, "reason": why}   # noqa: E731
        path = body.get("path")
        if not isinstance(path, str) or not path.strip():
            return bad("점검할 폴더를 적으세요.")
        path = os.path.abspath(path.strip())
        ok, why = self.path_allowed(path)
        if not ok:
            return bad(why)
        why = checkmod.refuse_root(path)            # 커널·장치 폴더(/proc · /sys · /dev) — 명령줄과 같은 검사
        if why:
            return bad(why)
        depth = body.get("depth") or checkmod.QUICK
        if depth not in checkmod.DEPTHS:
            return bad("depth 는 %s 가운데 하나여야 합니다." % " · ".join(checkmod.DEPTHS))
        sample = body.get("sample", 0) or 0
        if not self._body_int(sample, 0, checkmod.MAX_SAMPLE):
            return bad("sample 은 0(전부)~%d 사이의 숫자여야 합니다." % checkmod.MAX_SAMPLE)
        cap = body.get("cap", checkmod.DEFAULT_CAP)
        if cap is None:
            cap = checkmod.DEFAULT_CAP
        if not self._body_int(cap, 0, 1 << 50):
            return bad("cap 은 0(상한 없음) 이상의 바이트 수여야 합니다.")
        workers = body.get("workers") or checkmod.DEFAULT_WORKERS
        if not self._body_int(workers, 1, checkmod.MAX_WORKERS):
            return bad("workers 는 1~%d 사이여야 합니다." % checkmod.MAX_WORKERS)
        rate = body.get("rate", 0) or 0
        if not self._body_int(rate, 0, checkmod.MAX_RATE):
            return bad("rate 는 0(제한 없음)~%d 사이여야 합니다." % checkmod.MAX_RATE)
        kinds = body.get("kinds")
        if kinds is not None:
            known = set(k for k, _, _ in checkmod.kinds_with_rules())
            if not isinstance(kinds, list) or any(not isinstance(k, str) or k not in known for k in kinds):
                return bad("kinds 는 %s 가운데 고른 목록이어야 합니다." % " · ".join(sorted(known)))
            if not kinds and not _truthy(body.get("unknown", True)):      # 빈 목록 = 규칙이 없는 확장자만 본다
                return bad("볼 종류를 하나 이상 고르세요.")
            if set(kinds) == known:
                kinds = None
        rules = exclmod.for_root(self.settings.get("scan_exclude") or [], path) + list(checkmod.NEVER)
        return self.contentcheck.start(root=path, depth=depth, sample=sample, cap=cap, workers=workers, rate=rate,
                                       kinds=kinds, unknown=_truthy(body.get("unknown", True)), exclude=rules,
                                       one_fs=bool(self.settings.get("default_one_file_system")), ip=ip)

    def check_report_dir(self) -> str:
        """끝난 점검의 엑셀 보고서를 저절로 저장하는 폴더 — 내보내기 폴더(find_export_dir) 아래 content_check/."""
        return os.path.join(self.find_export_dir(), xlsxmod.SAVE_SUB)

    def _check_ended(self, res: dict) -> None:
        """내용 점검이 끝났다 — 다 끝났거나 오류로 끝난 것만 다룬다(사람이 그만둔 것은 저장도 알림도 하지 않는다).
        보고서를 만드는 데 몇 초 걸릴 수 있어 따로 돈다(점검의 끝을 붙잡지 않는다)."""
        if res.get("state") not in ("done", "error"):
            return
        tok = object()
        with self._check_fin_lock:
            self._check_fin[tok] = (res.get("id"), time.monotonic())
        try:
            threading.Thread(target=self._check_finish_run, args=(res, tok), name="check-finish", daemon=True).start()
        except BaseException:               # 스레드를 못 띄웠다 — 적은 것을 되돌린다(업그레이드를 붙잡아 두지 않게)
            with self._check_fin_lock:
                self._check_fin.pop(tok, None)
            raise

    def _check_finish_run(self, res: dict, tok) -> None:
        try:
            self._check_finish(res)
        finally:
            with self._check_fin_lock:
                self._check_fin.pop(tok, None)

    @property
    def _check_finishing(self) -> int:
        with self._check_fin_lock:
            return len(self._check_fin)

    def _check_fin_busy(self) -> bool:
        """뒷일이 도는 중인가(자동 업그레이드를 미룰지 볼 때). 너무 오래된 것은 세지 않는다 — 응답 없는 저장소나 메일 서버에 붙잡힌
        뒷일 하나가 업그레이드를 끝없이 막지 않게(CHECK_FIN_MAX)."""
        now = time.monotonic()
        with self._check_fin_lock:
            return any(now - t0 < CHECK_FIN_MAX for _, t0 in self._check_fin.values())

    def _check_fin_has(self, rid) -> bool:
        with self._check_fin_lock:
            return any(r == rid for r, _ in self._check_fin.values())

    def _check_finish(self, res: dict) -> None:
        """끝난 뒤의 일(2.16.0): ① 다 끝난 점검이면 엑셀 보고서를 서버에 저장(설정 check_report_save) ② 알림 — 메일에 그 보고서를
        붙이거나(설정 check_report_mail, 상한 check_report_mail_mb) 저장한 곳을 적는다."""
        report = None
        try:
            if res.get("state") == "done" and self.settings.get("check_report_save", True):
                report = self._check_report_save(res.get("id"))
        except Exception:  # noqa: BLE001 — 저장 실패가 알림까지 막지 않게
            report = None
        self._check_notify(res, report)

    def _check_report_save(self, rid) -> dict:
        """보고서를 내보내기 폴더에 저장하고 그 결과를 기록 곁에 적는다 → {"path", "bytes", "at"} 또는 {"err"}."""
        try:
            info = xlsxmod.save_report(self.contentcheck, rid, self.find_export_dir(), min_free=findmod.MIN_FREE_BYTES)
            info["at"] = time.time()
        except Exception as e:  # noqa: BLE001 — 쓸 곳이 없거나 찼다 · 만들다 실패 — 까닭을 남기고 넘어간다
            info = {"err": (getattr(e, "strerror", None) or str(e) or type(e).__name__)[:300], "at": time.time()}
        try:
            self.contentcheck.note_report(rid, info)
        except OSError:
            pass
        self._finddel_audit("content_check_report", "path" in info, info.get("path") or info.get("err") or "")
        return info

    def _check_report_attach(self, rid, report, cap):
        """끝남 메일에 붙일 보고서 → (내용 또는 None, 크기 또는 None). 저장해 둔 파일이 있으면 그것을, 없으면 지금 만든다.
        상한(cap 바이트)을 넘으면 붙이지 않는다(내용 None, 크기는 알림). 만들지 못하면 (None, None).
        지금 만들 때는 임시 파일을 데이터 폴더에 쓴다 — 그 디스크의 빈 곳이 하한 아래면 만들지 않는다(저장할 때와 같은 하한)."""
        try:
            if isinstance(report, dict) and report.get("path"):
                size = os.path.getsize(report["path"])
                if size > cap:
                    return None, size
                with open(report["path"], "rb") as fh:
                    return fh.read(), size
            if findsavemod.low_space_why(findsavemod.free_bytes(self.contentcheck.base), findmod.MIN_FREE_BYTES):
                return None, None
            fh = xlsxmod.open_report(self.contentcheck, rid, tmp_dir=self.contentcheck.base)
            try:
                size = xlsxmod.size_of(fh)
                return (fh.read() if size <= cap else None), size
            finally:
                fh.close()
        except Exception:  # noqa: BLE001 — 붙이지 못해도 메일은 보낸다
            return None, None

    def _check_notify(self, res: dict, report=None) -> None:
        """알림 정책은 스캔과 같은 설정을 쓴다(웹훅 주소 · ‘작업 완료시’ · ‘장애 발생시’). 의심이 지난번보다 늘었으면
        (처음 점검이면 의심이 하나라도 있으면) ‘확인 필요’로 — ‘장애 발생시’만 켜 둔 곳에도 간다.
        report: 서버에 저장한 엑셀 보고서({"path", "bytes"} — 없으면 None). 메일에는 보고서를 붙인다(설정 · 크기 상한)."""
        try:
            from . import notify as notifymod
            n = res.get("n") or {}
            d = res.get("diff") or {}
            sus = int(res.get("suspect") or 0)
            done = res.get("state") == "done"
            grew = done and ((sus > 0) if d.get("first") else (d.get("delta") or 0) > 0)
            host = socket.gethostname()
            saved = report.get("path") if isinstance(report, dict) else None
            webhook = self.settings.get("notify_webhook", "")
            if webhook:
                try:
                    dtxt = "" if (d.get("first") or d.get("delta") is None) else " · 지난번보다 %+d" % d["delta"]
                    notifymod.send(webhook, {
                        # 사람이 읽는 한 줄(Slack 은 text 만 보인다) — 없으면 스캔용 문구가 채워진다
                        "text": "[isilon_usage] 내용 점검 %s: %s — 점검 %s개 · 의심 %s개%s%s" % (
                            "완료" if done else "오류", res.get("root"), "{:,}".format(int(n.get("checked") or 0)),
                            "{:,}".format(sus), dtxt, " (확인 필요)" if grew else ""),
                        "event": "content_check_finished", "root_path": res.get("root"), "status": res.get("state"),
                        "hostname": host, "depth": res.get("depth"), "sample": res.get("sample"),
                        "checked": int(n.get("checked") or 0), "suspect": sus, "encrypted_like": int(n.get("enc") or 0),
                        "mismatch": int(n.get("mis") or 0), "damaged": int(n.get("dmg") or 0),
                        "locked": int(n.get("lock") or 0), "unreadable": int(n.get("unread") or 0),
                        "delta": None if d.get("first") else d.get("delta"), "increased": bool(grew),
                        "report_path": saved, "report_bytes": (report or {}).get("bytes") if saved else None,
                        "error": str(res.get("err") or "")[:500]})
                except Exception:  # noqa: BLE001 — 웹훅을 만들다 난 오류가 메일까지 막지 않게
                    pass
            want = (self.settings.get("notify_on_error", True) if (grew or not done) else False) or \
                   (self.settings.get("notify_on_done", True) if done else False)
            if not (want and self.settings.get("notify_email") and self.settings.get("smtp_host")):
                return
            label = ("내용 점검 오류" if not done else
                     ("내용 점검 — 의심 파일이 늘었습니다(확인 필요)" if grew else "내용 점검 완료"))
            fmt = "{:,}".format
            body = ("%s\n\n경로     : %s\n호스트   : %s\n방식     : %s · %s\n점검함   : %s\n"
                    "의심     : %s (암호화 의심 %s · 내용 불일치 %s · 손상 %s)\n암호 걸림: %s\n못 읽음  : %s\n"
                    % (label, res.get("root"), host, res.get("depth_name") or res.get("depth"),
                       ("확장자마다 %s개" % fmt(int(res.get("sample") or 0))) if res.get("sample") else "전부",
                       fmt(int(n.get("checked") or 0)), fmt(sus), fmt(int(n.get("enc") or 0)), fmt(int(n.get("mis") or 0)),
                       fmt(int(n.get("dmg") or 0)), fmt(int(n.get("lock") or 0)), fmt(int(n.get("unread") or 0))))
            if not d.get("first") and d.get("delta") is not None:
                body += "지난번보다: %+d%s\n" % (d["delta"], "" if d.get("same") else " (점검 방식이 지난번과 다릅니다)")
                if d.get("up"):
                    body += "많이 늘어난 확장자: %s\n" % " · ".join(
                        "%s +%s" % (findextmod.label(e), fmt(k)) for e, k in d["up"])
            if res.get("err"):
                body += "사유     : %s\n" % res["err"]
            # 엑셀 보고서(2.16.0) — 다 끝난 점검이면 붙이고(설정 · 크기 상한), 서버에 저장했으면 그 자리를 적는다
            attach = None
            att = ""
            size = None
            if saved:
                body += "\n엑셀 보고서(서버에 저장): %s\n" % saved
            elif isinstance(report, dict) and report.get("err"):
                body += "\n엑셀 보고서를 서버에 저장하지 못했습니다 — %s\n" % report["err"]
            if done and self.settings.get("check_report_mail", True) and res.get("id"):
                cap = int(self.settings.get("check_report_mail_mb") or 10) << 20
                data, size = self._check_report_attach(res["id"], report, cap)
                if data is not None:
                    attach = [(xlsxmod.file_name(res["id"]), data, "application",
                               "vnd.openxmlformats-officedocument.spreadsheetml.sheet")]
                    att = "엑셀 보고서를 붙였습니다(%s · %s).\n" % (xlsxmod.file_name(res["id"]), _human_bytes(size))
                elif size is not None:
                    att = ("엑셀 보고서가 %s 라 붙이지 않았습니다(상한 %d MB) — %s화면의 ‘엑셀 보고서 내려받기’로 받으세요.\n"
                           % (_human_bytes(size), cap >> 20, "위 경로의 파일이나 " if saved else ""))
                else:
                    att = "엑셀 보고서를 붙이지 못했습니다 — 화면의 ‘엑셀 보고서 내려받기’로 받으세요.\n"
            foot = ("\n의심은 ‘확장자가 말하는 형식과 내용이 다르다’는 뜻이며 감염의 확정이 아닙니다. 화면의 ‘내용 점검’에서 파일을 "
                    "확인하세요 — 그 화면의 ‘엑셀 보고서 내려받기’로 확장자별 수·의심 파일 목록·폴더별 묶음을 한 파일로 받습니다.\n")
            subject = "[isilon_usage] %s: %s — 의심 %s개" % (label, res.get("root"), fmt(sus))
            sent = notifymod.send_email(self.settings, subject, body + att + foot, attachments=attach)
            if not sent and attach:
                # 붙임이 든 메일을 보내지 못했다 — 메일 서버가 크기로 거절하는 일이 흔하다(메일에 실으면 파일보다 1/3쯤 커진다).
                # 알림 자체를 잃지 않게 붙임 없이 한 번 더 보낸다(2.16.1 — 예전에는 그 메일이 통째로 가지 않았다)
                att = ("엑셀 보고서(%s)를 붙인 메일을 보내지 못해 붙이지 않고 다시 보냅니다(메일 서버가 큰 붙임을 받지 않는 것일 수 "
                       "있습니다 — 설정의 상한을 낮추세요). %s화면의 ‘엑셀 보고서 내려받기’로 받으세요.\n"
                       % (_human_bytes(size), "위 경로의 파일이나 " if saved else ""))
                notifymod.send_email(self.settings, subject, body + att + foot)
        except Exception:  # noqa: BLE001 — 알림 실패가 다른 일을 막지 않게
            pass

    def find_delete_dry_status(self, row, fi) -> dict:
        """상태 응답에 붙일 모의 실행 값 — 할 수 있는지(dry_can·dry_why), 지금 것 또는 마지막 결과와 추정(dry), 고르기."""
        fdir = fi["dir"]
        why = self.find_delete_why(row, fi, dry=True)
        hist = self.finddel.timing(fdir)      # 이 목록에서 실제로 지운 마지막 기록(없으면 None)
        return {"dry": self.finddry.status(fdir, hist), "dry_can": why is None, "dry_why": why,
                "dry_other": self.finddry.other(fdir), "dry_samples": list(finddrymod.SAMPLES),
                "dry_default": finddrymod.DEFAULT_SAMPLE}

    def find_delete_prepare(self, body: dict, ip: str = "") -> dict:
        """지울 범위를 정하고 센다(아직 지우지 않는다). 범위: 폴더 path 아래 전부(pi: 찾는 이름 하나로 좁힘) 또는
        items=[[조각, 줄]…](하나씩 고른 것). limit: 앞에서 그 수만큼만(‘먼저 100개만’)."""
        row, fi, err = self._find_delete_target(body)
        if err:
            return err
        why = self.find_delete_why(row, fi)
        if why:
            return {"ok": False, "_status": 403, "reason": why}
        root = dbmod.fs_text(row["root_path"])
        sub, pi, picks, err = self._find_scope(body, root, fi)
        if err:
            return err
        pats = fi.get("patterns") or []
        if sub == root and picks is None and fi.get("period_only"):
            # 기간만으로 찾은 목록(2.5.0) = 그 기간의 모든 파일 — 스캔 경로 전체를 한 번에 지우지 않는다(폴더 하나·고른 줄만)
            return {"ok": False, "_status": 403, "reason": findmod.BULK_ROOT_WHY}
        limit = body.get("limit")
        if limit is not None and not self._body_int(limit, 1, 10 ** 12):
            return {"ok": False, "_status": 400, "reason": "limit 는 1 이상의 숫자여야 합니다."}
        workers = body.get("workers")
        if workers is not None and not self._body_int(workers, 1, finddelmod.MAX_WORKERS):
            return {"ok": False, "_status": 400,
                    "reason": "workers 는 1~%d 사이여야 합니다." % finddelmod.MAX_WORKERS}
        return self.finddel.prepare(scan_id=int(row["id"]), root=root, found_dir=fi["dir"], path=sub, pi=pi,
                                    pattern=(pats[pi] if pi is not None else None), picks=picks, limit=limit,
                                    workers=workers, ip=ip)

    def find_delete_op(self, op: str, body: dict, ip: str = "") -> dict:
        """시작(start: 입력한 수가 맞아야) · 멈춤(pause) · 이어하기(resume) · 그만두기(cancel) · 계획 바꾸기(plan).
        start·resume 의 plan(없어도 된다): 회차 계획 {"win": "22:00-06:00", "per", "secs", "rate", "auto"} —
        start 에 없으면 계획 없이(한 번에), resume 에 없으면 있던 계획 그대로."""
        job = body.get("job") if isinstance(body, dict) else None
        if not isinstance(job, str) or not job:
            return {"ok": False, "_status": 400, "reason": "job(작업 번호)이 없습니다."}
        if op == "pause":                    # 멈추는 쪽은 조건 없이(꺼져 있어도·로그인 없이도 멈출 수 있다)
            return self.finddel.pause(job, ip=ip)
        row, fi, err = self._find_delete_target(body)
        if err:
            return err
        fdir = (fi or {}).get("dir")
        if op == "cancel":
            return self.finddel.cancel(job, found_dir=fdir, ip=ip)
        why = self.find_delete_why(row, fi)
        if why:
            return {"ok": False, "_status": 403, "reason": why}
        plan = None
        if body.get("plan") is not None or op == "plan":
            plan, perr = finddelmod.normalize_plan(body.get("plan")) if body.get("plan") is not None else (None, "plan 이 없습니다.")
            if perr:
                return {"ok": False, "_status": 400, "reason": perr}
        if op == "plan":
            return self.finddel.set_plan(job, plan, ip=ip, scan_id=int(row["id"]), found_dir=fdir)
        if op in ("start", "resume"):
            # 실제로 지우기 전에 도는 모의 실행을 멈춘다(같은 저장소를 함께 두드리지 않게). 멈추기~'지우는 중'이 되기까지를
            # 한 덩어리로 — 그 사이에 새 모의 실행이 끼어들지 못한다(모의 실행 시작도 같은 잠금을 잡는다).
            with self._dry_gate:
                self.finddry.stop_all(10.0)
                if op == "start":
                    return self.finddel.start(job, body.get("count"), ip=ip, scan_id=int(row["id"]), found_dir=fdir,
                                              plan=plan)
                return self.finddel.resume(job, found_dir=fdir, ip=ip, scan_id=int(row["id"]),
                                           root=dbmod.fs_text(row["root_path"]), plan=plan)
        return {"ok": False, "_status": 404, "reason": "unknown_endpoint"}

    def pick_mounts(self, mounts) -> list:
        """이번 스캔에 쓸 분산 마운트(등록된 경로) 목록. None·빈 문자열=등록된 것 전부, 참/거짓=전부/없음,
        숫자=앞에서 그 수만큼, 목록=등록된 것 중 그 경로들(등록되지 않은 경로는 버린다)."""
        reg = mountsmod.normalize(self.settings.get("node_mounts"))
        if mounts is None or mounts == "":
            return reg
        if isinstance(mounts, bool):
            return reg if mounts else []
        if isinstance(mounts, str) and re.match(r"^\s*\d+\s*$", mounts):
            mounts = int(mounts)
        if isinstance(mounts, (int, float)):
            try:
                return reg[:max(0, int(mounts))]
            except (TypeError, ValueError, OverflowError):
                return []
        want = mountsmod.normalize(mounts)
        return [m for m in reg if m in want]

    def _launch(self, scan_id, db_path, path, backend, size_mode,
                one_file_system, *, resume: bool, fold_depth=None, max_depth=None, exclude=None) -> None:
        """워커 스레드에서 스캔을 실행하고, 끝나면 알림/보존 정리를 수행한다.

        fold_depth/max_depth: None 이면 설정값을, 값이 주어지면 이번 스캔만 그 값으로 오버라이드.
        새 스캔은 실제 적용한 값을 관리 DB(opt_*)에 기록해 재개 때 같은 값으로 이어 간다.
        """
        stop = threading.Event()
        eff_fold = int(self.settings.get("fold_depth", 4) or 0) if fold_depth is None else int(fold_depth)
        eff_max = int(self.settings.get("scan_max_depth", 0) or 0) if max_depth is None else int(max_depth)
        if not resume:
            try:
                mc = dbmod.connect(mgrmod.manager_db_path(self.data_dir))
                mgrmod.update_scan(mc, scan_id, opt_one_fs=1 if one_file_system else 0,
                                   opt_fold_depth=eff_fold, opt_max_depth=eff_max,
                                   opt_exclude=json.dumps(list(exclude or []), ensure_ascii=False))
                mc.commit(); mc.close()
            except Exception:  # noqa: BLE001 — 기록 실패가 스캔을 막지 않는다(재개 땐 설정값으로 폴백)
                pass

        def worker():
            try:
                run_scan(
                    db_path, path,
                    backend=backend, size_mode=size_mode,
                    one_file_system=one_file_system,
                    batch_size=self.batch_size, workers=self.workers,
                    check_readonly=bool(self.settings.get("check_readonly", True)),
                    max_depth=eff_max,
                    fold_depth=eff_fold,
                    db_max_bytes=int(self.settings.get("db_max_gb", 0) or 0) * (1024 ** 3),
                    hardlink_dedup=bool(self.settings.get("hardlink_dedup", True)),
                    min_free_bytes=int(self.settings.get("min_free_gb", 0) or 0) * (1024 ** 3),
                    resume=resume, sample_interval=self.sample_interval,
                    stop_event=stop, with_monitor=True,
                    manager_db=mgrmod.manager_db_path(self.data_dir),
                    manager_scan_id=scan_id,
                    on_scanner=_reg_scanner,
                    exclude=exclude,
                )
            except Exception as exc:
                try:
                    mconn = dbmod.connect(mgrmod.manager_db_path(self.data_dir))
                    mgrmod.update_scan(mconn, scan_id, status="error",
                                       phase="error", error=str(exc),
                                       finished_at=time.time())
                    mconn.commit(); mconn.close()
                except Exception:
                    pass
            finally:
                with self._lock:
                    self._scans.pop(scan_id, None)
                self._on_scan_finished(scan_id)

        def _reg_scanner(sc):
            with self._lock:
                rec = self._scans.get(scan_id)
                if rec is not None:
                    rec["scanner"] = sc

        t = threading.Thread(target=worker, name=f"scan-{scan_id}", daemon=True)
        with self._lock:
            self._scans[scan_id] = {"stop": stop, "thread": t, "path": path, "engine": "threads"}
        t.start()

    def live_scanner(self, scan_id=None):
        """실행 중인 threads 스캔의 Scanner 인스턴스(진단 스냅샷용). 없으면 None."""
        with self._lock:
            if scan_id is not None:
                rec = self._scans.get(scan_id)
                return rec.get("scanner") if rec else None
            for rec in self._scans.values():
                if rec.get("scanner") is not None:
                    return rec["scanner"]
        return None

    def scan_engine(self, scan_id=None):
        """실행 중인 스캔의 엔진('threads'/'pscan') — 진단이 자식 프로세스 부하를 볼지 결정."""
        with self._lock:
            if scan_id is not None:
                rec = self._scans.get(scan_id)
                return rec.get("engine") if rec else None
            for rec in self._scans.values():
                return rec.get("engine")
        return None

    def _launch_pscan(self, scan_id, db_path, path, size_mode,
                      processes=None, threads=None, one_file_system=False, resume=False, exclude=None,
                      mounts=None, find=None) -> None:
        """멀티프로세스(pscan) 엔진으로 '빠른 용량' 스캔을 실행한다.

        GIL 우회로 스레드 대비 처리량이 크게 오른다(측정 4워커 5.48배). 깊은 트리는
        만들지 않으므로 용량 개요 + 1단계 드릴다운까지만 표시된다. 작업 단위별 결과를 저장해 중지·재개가 된다(1.99.50).
        processes/threads 를 주면(오토튜닝 결과) 설정 대신 그 값으로 돈다.
        """
        from . import pscan as pscanmod
        stop = threading.Event()
        if not resume:
            try:   # 시작 옵션 기록(재개 때도 같은 -x·제외 규칙으로)
                mc = dbmod.connect(mgrmod.manager_db_path(self.data_dir))
                mgrmod.update_scan(mc, scan_id, opt_one_fs=1 if one_file_system else 0,
                                   opt_exclude=json.dumps(list(exclude or []), ensure_ascii=False),
                                   opt_mounts=json.dumps(list(mounts or [])),   # 재개도 같은 마운트 목록으로
                                   # 파일 찾기 조건·저장 폴더(재개도 같은 조건·같은 폴더로) — ASCII 로 저장(비 UTF-8 이름 대비)
                                   opt_find=json.dumps(find) if find else None, find_stats=None)
                mc.commit(); mc.close()
            except Exception:  # noqa: BLE001
                pass
        mounts = list(mounts or [])
        skip_ctl = _SkipCtl()       # 스캔 중 건너뛰기 요청(화면 → 엔진)
        # 한 폴더에서 이 시간을 넘기면 자동으로 건너뛴다(0=끔). 워커가 응답하지 않으면(같은 시간) 강제로 건너뛴다.
        dir_secs = self._skip_dir_secs()
        base_rules = list(exclude or [])
        hl_dedup = bool(self.settings.get("hardlink_dedup", True))
        procs = max(1, int(processes or self.settings.get("scan_workers", 4) or 4))
        # 프로세스당 stat 스레드(고지연 NAS 왕복 은닉). 오토튜닝 값이 있으면 그것, 없으면 설정.
        tpp = max(1, int(threads or self.settings.get("pscan_threads", 1) or 1))
        mdb = mgrmod.manager_db_path(self.data_dir)

        def worker():
            started = time.time()
            mon_stop = None
            run_id = None
            try:
                mc = dbmod.connect(mdb)
                mgrmod.update_scan(mc, scan_id, status="sizing", phase="sizing")
                mc.commit(); mc.close()
                # per-run DB 에 run 을 미리 만들고(sizing) 자원 모니터를 붙인다 →
                # pscan 중에도 /api/status 가 run 을 찾아 자원 패널·진행이 보인다(끝나면 갱신).
                import socket as _sock
                dbmod.init_db(db_path)
                pc0 = dbmod.connect(db_path)
                run_id = None
                if resume:   # 저장된 단위별 결과가 있는 run 이면 그 run 으로 이어서(끝난 단위는 건너뜀)
                    _lr = dbmod.latest_run_id(pc0)
                    if _lr is not None and pc0.execute("SELECT 1 FROM pscan_meta WHERE run_id=?",
                                                       (_lr,)).fetchone():
                        run_id = _lr
                        pc0.execute("UPDATE scan_runs SET status='sizing', phase='sizing', finished_at=NULL, "
                                    "scanner_pid=?, app_version=?, updated_at=? WHERE id=?",
                                    (os.getpid(), __version__, time.time(), run_id))
                        _sr = pc0.execute("SELECT started_at FROM scan_runs WHERE id=?", (run_id,)).fetchone()
                        if _sr and _sr[0]:
                            started = float(_sr[0])
                if run_id is None:
                    pc0.execute(
                        "INSERT INTO scan_runs (root_path,status,phase,backend,size_mode,"
                        "started_at,updated_at,scanner_pid,hostname,app_version) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?)",
                        (dbmod.db_text(os.path.abspath(path)), "sizing", "sizing", "pscan", size_mode,   # 비 UTF-8 경로(33회차)
                         started, started, os.getpid(), _sock.gethostname(), __version__))
                    run_id = pc0.execute(
                        "SELECT id FROM scan_runs ORDER BY id DESC LIMIT 1").fetchone()[0]
                pc0.commit(); pc0.close()
                mon_stop = threading.Event()
                monmod.ResourceMonitor(db_path, run_id, os.getpid(),
                                       interval=self.sample_interval,
                                       stop_event=mon_stop).start()

                # 분산 마운트: 이 루트와 같은 폴더로 확인된 마운트 안의 경로(…/n3/proj)만 엔진에 넘긴다
                try:
                    eq = mountsmod.equivalents(path, mounts) if mounts else None
                except Exception:  # noqa: BLE001 — 확인 실패가 스캔을 막지 않는다(마운트 하나로 진행)
                    eq = None
                node_paths = [e["path"] for e in eq["use"]] if eq else []
                m_label = {e["path"]: e["mount"] for e in eq["use"]} if eq else {}

                def _mstats(ms, failovers=0, primary=None, dropped=()):
                    """마운트별 처리량을 기록용 JSON 으로(등록한 마운트 이름으로 표시)."""
                    return json.dumps({
                        "mounts": [dict(m_, mount=m_label.get(m_.get("path"), m_.get("path"))) for m_ in ms],
                        "dropped": list(eq["dropped"]) + [{"mount": m_label.get(x.get("path"), x.get("path")),
                                                          "reason": x.get("reason")} for x in dropped],
                        "failovers": int(failovers or 0), "primary": primary,
                        "distinct": eq["distinct"], "registered": len(mounts)})

                try:   # 재개: 앞 세션에서 건너뛴 폴더 기록을 이어 간다
                    _c0 = dbmod.connect(mdb)
                    _r0 = mgrmod.get_scan(_c0, scan_id)
                    _c0.close()
                    prev_skipped = mgrmod._json_list(dict(_r0).get("skipped")) if _r0 is not None else []
                except Exception:  # noqa: BLE001
                    prev_skipped = []
                skips_seen = [0]
                skip_at: dict = {}

                def _save_skips(lst):
                    """엔진이 건너뛴 폴더를 기록한다 — 목록(skipped)과 제외 규칙(opt_exclude). 규칙에 넣어 두면 재개도 그
                    폴더를 빼고, 나중에 '이 폴더만 스캔'한 값이 저장소 합계에 더해진다(제외한 폴더와 같은 흐름).
                    직속 파일만 버린 것(direct)은 하위가 따로 세어졌을 수 있어 규칙에는 넣지 않는다(목록에만)."""
                    if len(lst) == skips_seen[0]:
                        return
                    try:
                        for x in lst:                       # 처음 본 시각을 기억한다(저장할 때마다 바뀌지 않게)
                            skip_at.setdefault((x.get("path"), bool(x.get("direct"))), time.time())
                        have = {(x.get("path"), bool(x.get("direct"))) for x in prev_skipped}
                        merged = prev_skipped + [dict(x, at=skip_at[(x.get("path"), bool(x.get("direct")))])
                                                 for x in lst if (x.get("path"), bool(x.get("direct"))) not in have]
                        rules = list(base_rules)
                        for x in merged:
                            # 이름에 * ? [ 가 든 폴더도 '정확히 그 경로'만 맞게(안 감싸면 자기 자신에 안 맞거나 형제까지 맞는다)
                            r_ = exclmod.literal_path_rule(x["path"]) if x.get("path") else None
                            if (r_ and not x.get("direct") and r_ not in rules
                                    and len(rules) - len(base_rules) < SKIP_RULES_MAX):
                                rules.append(r_)
                        _c = dbmod.connect(mdb)
                        try:
                            # ASCII 로 저장 — 건너뛴 경로가 비 UTF-8 이름이면 대리 문자가 들어 있어, 그대로 넣으면
                            # DB 저장이 실패해 기록이 통째로 사라졌다(2차 리뷰). 읽을 때 원래 문자열로 돌아온다.
                            mgrmod.update_scan(_c, scan_id, skipped=json.dumps(merged),
                                               opt_exclude=json.dumps(rules))
                            _c.commit()
                        finally:
                            _c.close()
                        for x in lst[skips_seen[0]:][-3:]:
                            self._log("scan #%d 건너뜀(%s): %s" % (scan_id, x.get("reason"), x.get("path")))
                        skips_seen[0] = len(lst)
                    except Exception:  # noqa: BLE001
                        pass

                def _save_mstats(ms, failovers=0, primary=None, dropped=()):
                    """마운트별 처리량 기록 — 부가 정보라 실패해도 진행·완료 기록을 막지 않는다(따로 연결·따로 예외 처리)."""
                    try:
                        _c = dbmod.connect(mdb)
                        try:
                            mgrmod.update_scan(_c, scan_id, mount_stats=_mstats(ms, failovers, primary, dropped))
                            _c.commit()
                        finally:
                            _c.close()
                    except Exception:  # noqa: BLE001
                        pass

                def _find_stats(f_, complete):
                    """찾은 수를 기록용 JSON 으로(화면·포털이 읽는 값 — manager.find_info)."""
                    return json.dumps({"n": list(f_.get("n") or []), "total": int(f_.get("total") or 0),
                                       "bytes": int(f_.get("bytes") or 0), "parts": int(f_.get("parts") or 0),
                                       "patterns": f_.get("patterns") or (find or {}).get("spec", {}).get("patterns"),
                                       "err": f_.get("err"), "ok": f_.get("ok", True) is not False,
                                       # 제외할 이름(2.12.0) — 실제로 쓴 것(재개는 처음 조건의 것). 도는 중의 값에는 없다
                                       "exclude": f_.get("exclude") if isinstance(f_.get("exclude"), list) else None,
                                       "lost": int(f_.get("lost") or 0), "complete": bool(complete)})

                def _prog(p):
                    # parallel_scan 이 ≥1초 간격으로 호출(워커 보고를 모아서) — 작업 단위 완료 때만이
                    # 아니라 큰 디렉터리 안에서도 파일 수/바이트/현재 경로가 올라온다.
                    wl = p.get("workers") or []
                    wdirs = [dbmod.db_text(w.get("dir") or "") for w in wl]   # 비 UTF-8 경로도 저장
                    if eq is not None:
                        _save_mstats(p.get("mounts") or [], p.get("failovers"))
                    if p.get("skipped"):
                        _save_skips(p["skipped"])
                    # 워커마다 지금 연 폴더(공유 메모리 칸 — 폴더를 열기 직전에 쓰므로 멈춘 폴더를 정확히 가리킨다).
                    # 화면의 '현재 경로'는 가장 오래 머문 폴더로 — 여러 워커 중 문제가 되는 폴더가 보이게(예전엔 첫 워커 것).
                    slots = [x for x in (p.get("slots") or []) if x.get("dir")]
                    with self._lock:               # 강제 건너뛰기가 '직속 파일만 세는 단위'인지 알 수 있게 최신 값을 둔다
                        _rec = self._scans.get(scan_id)
                        if _rec is not None:
                            _rec["slots"] = slots
                            if p.get("dist") is not None:   # 하위 폴더별 작업 분배(2.4.0 — 화면 '작업 분배', 메모리에만)
                                _rec["dist"] = dict(p["dist"], at=time.time())
                    # 응답 없는 워커(15초 넘게 소식 없음)가 있으면 그중 가장 오래된 것을, 없으면 가장 오래 머문 폴더를 보인다 —
                    # 살아서 큰 폴더를 읽는 워커 때문에 다른 폴더에서 멈춘 워커가 가려지지 않게(2차 리뷰)
                    _stuck = [x for x in slots if float(x.get("stale_secs") or 0) > 15]
                    cur = (max(_stuck, key=lambda x: x.get("stale_secs") or 0) if _stuck
                           else (max(slots, key=lambda x: x.get("in_secs") or 0) if slots else None))
                    cur_dir = dbmod.db_text(cur["dir"]) if cur else (wdirs[0] if wdirs else None)
                    cur_info = (json.dumps({"dir": cur_dir, "in_secs": round(float(cur.get("in_secs") or 0), 1),
                                            "stale_secs": round(float(cur.get("stale_secs") or 0), 1)}) if cur else None)
                    _fx = {}
                    if p.get("find"):              # 지금까지 찾은 수(끝난 단위 + 도는 단위가 알린 수)
                        _fx["find_stats"] = _find_stats(p["find"], False)
                    if dir_secs and tpp == 1:
                        # 응답 없는 워커(마지막 소식이 제한 시간보다 오래됨 — 커널 안에서 멈춘 것) → 그 폴더를 강제로 건너뛴다.
                        # 살아 있는 워커는 폴더를 열 때와 목록을 읽는 중 0.5초마다 소식을 남기므로, 느린 것과 멈춘 것이 구분된다.
                        # 프로세스당 스레드가 여럿이면 칸 하나를 스레드들이 함께 써 어느 폴더인지 확실하지 않다 — 감지하지 않는다.
                        for sl in slots:
                            if float(sl.get("stale_secs") or 0) > dir_secs:
                                self.skip_dir(scan_id, sl["dir"], force=True, reason="hang")
                                break
                    try:
                        c = dbmod.connect(mdb)
                        mgrmod.update_scan(c, scan_id, processed_dirs=int(p.get("done", 0)),
                                           total_dirs=int(p.get("units", 0)),
                                           discovered_dirs=int(p.get("units", 0)),
                                           total_files=int(p.get("files", 0) or 0),
                                           scanned_bytes=int(p.get("bytes", 0) or 0),
                                           # 활성 시간(재개 합산) — 중지·비정상 종료해도 소요 시간이 남는다
                                           active_elapsed=float(p.get("active_secs") or 0),
                                           current_dir=cur_dir, cur_info=cur_info, **_fx)
                        c.commit(); c.close()
                    except Exception:  # noqa: BLE001
                        pass
                    try:
                        pc = dbmod.connect(db_path)
                        dbmod.update_run(pc, run_id, total_files=int(p.get("files", 0) or 0),
                                         scanned_bytes=int(p.get("bytes", 0) or 0),
                                         processed_dirs=int(p.get("done", 0)),
                                         total_dirs=int(p.get("units", 0)),
                                         elapsed_accum=float(p.get("active_secs") or 0),
                                         active_workers=len(wl),
                                         worker_dirs=json.dumps(wdirs, ensure_ascii=False),
                                         current_dir=cur_dir)
                        pc.commit(); pc.close()
                    except Exception:  # noqa: BLE001
                        pass

                # -x·하드링크 중복 제거를 native 와 같은 정책으로(예전엔 둘 다 무시 — 하위 마운트·스냅샷 과대 계상)
                res = pscanmod.parallel_scan(path, processes=procs, threads_per_proc=tpp,
                                             size_mode=size_mode, on_progress=_prog,
                                             one_file_system=bool(one_file_system),
                                             hardlink_dedup=hl_dedup, exclude=exclude,
                                             stop_event=stop, node_mounts=node_paths or None,
                                             skip_ctl=skip_ctl, skip_dir_secs=dir_secs,
                                             skip_direct=[x.get("path") for x in prev_skipped
                                                          if x.get("direct") and x.get("forced") and x.get("path")],
                                             # 단위별 결과 저장 — 중지·재시작 뒤 끝난 단위는 건너뛴다
                                             checkpoint={"db": db_path, "run_id": run_id},
                                             # 파일 찾기(없으면 None) — 훑는 김에 이름을 견줘 목록을 저장 폴더에 남긴다
                                             find=find or None,
                                             # 찾기만(2.19.0) — 이름이 맞은 파일만 stat, 용량은 세지 않는다
                                             find_only=bool(find and find.get("only")))
                if not res.get("ok"):
                    raise RuntimeError(res.get("error") or "pscan 실패")
                if find and find.get("only") and not res.get("find_only"):
                    # 찾기만으로 시작했지만 목록 쓰기를 준비하지 못해 보통 스캔처럼 셌다(용량을 셌다) — 표시를 지워 용량 스캔으로
                    # 남긴다(표시만 남으면 센 용량이 '세지 않음'으로 가려졌다 — 2.19.0 리뷰)
                    try:
                        _mc0 = dbmod.connect(mdb)
                        mgrmod.update_scan(_mc0, scan_id, opt_find=json.dumps({k: v for k, v in find.items() if k != "only"}))
                        _mc0.commit(); _mc0.close()
                    except Exception:  # noqa: BLE001
                        pass
                    self._log("pscan #%d 찾기만: 목록을 쓰지 못해 보통 스캔으로 셌습니다(용량 포함)" % scan_id)
                pscanmod.write_run_db(db_path, path, res, size_mode=size_mode,
                                      started=started, run_id=run_id)
                fs_total = fs_used = fs_free = 0
                try:   # 제한 시간 안에(2.24.1 — 실제 NFS 에서 잼): 서버가 멈춘 채 '중지'하면 워커는 끝났는데 여기서 서버가
                    # 돌아올 때까지 기다려, 화면에는 계속 '진행 중'으로 남았다. 답하지 않으면 이번엔 적지 않는다(예측은 앞선 값을 쓴다).
                    _vd, v = mountsmod.timed_call(lambda: os.statvfs(path), key="statvfs:" + path)
                    if _vd:
                        fs_total = v.f_blocks * v.f_frsize
                        fs_free = v.f_bavail * v.f_frsize
                        fs_used = fs_total - (v.f_bfree * v.f_frsize)
                    else:
                        self._log("pscan #%d: %s — 파일시스템 사용량은 이번에 적지 않습니다" % (scan_id, mountsmod.unresponsive_text(path)))
                except OSError:
                    pass
                # 워커 실패(예외)가 있으면 부분 집계 → 'error' 로 끝낸다(0바이트 성공으로 합치지 않음)
                failed = list(res.get("failed_units") or [])
                # 찾기만(2.19.0)이 끝까지 돌면 'found'(찾기 끝남) — 'done'(용량 스캔 완료)이 아니다: 용량을 세지 않았으니
                # 홈 용량·추세·비교·포탈 합계·보존 정리처럼 'done' 을 용량으로 쓰는 곳이 이 기록을 쓰지 않는다
                fin_status = "paused" if res.get("stopped") else (
                    "error" if failed else ("found" if res.get("find_only") else "done"))
                fin_err = (("워커 실패 %d개(부분 집계): " % len(failed)) + "; ".join(
                    "%s: %s" % (f.get("path"), f.get("error")) for f in failed[:3])) if failed else None
                try:   # 마운트 출처(포탈이 같은 파일시스템을 식별 — 크기만 같은 다른 볼륨을 합치지 않게)
                    from .scanner import mount_info as _mount_info
                    _mi = _mount_info(path)
                    fs_source = _mi[2] or _mi[0]
                except Exception:  # noqa: BLE001
                    fs_source = None
                if eq is not None:
                    _save_mstats(res.get("mounts") or [], res.get("mount_failovers"), res.get("primary"),
                                 res.get("mounts_dropped") or [])
                _save_skips(res.get("skipped") or [])
                c = dbmod.connect(mdb)
                if fs_source:
                    mgrmod.update_scan(c, scan_id, fs_source=fs_source)
                if res.get("find"):          # 파일 찾기 최종 값(중지·워커 실패면 complete=False — 일부만 찾았다)
                    mgrmod.update_scan(c, scan_id, find_stats=_find_stats(res["find"], res.get("complete")))
                    self._log("pscan #%d 파일 찾기: %d개(목록 %s)%s" % (
                        scan_id, int(res["find"].get("total") or 0), res["find"].get("dir"),
                        (" — " + str(res["find"].get("err"))) if res["find"].get("err") else ""))
                if fin_status == "paused" and not res.get("find_only"):   # 중지 결과는 하한값 — 화면의 '부분 값' 배지
                    # (threads 의 멈춘 자료 집계와 같은 칸). 찾기만은 용량 값이 없어 붙이지 않는다(비교·추세에 끼지 않게)
                    mgrmod.update_scan(c, scan_id, partial_agg_at=time.time())
                mgrmod.update_scan(c, scan_id, status=fin_status, phase=fin_status, error=fin_err,
                                   scanned_bytes=int(res["total_bytes"]),
                                   total_files=int(res["total_files"]),
                                   total_dirs=int(res["total_dirs"]),
                                   processed_dirs=int(res["total_dirs"]),   # 끝났으면 전부 처리(작업 단위 수 아님)
                                   current_dir=None,
                                   discovered_dirs=int(res["total_dirs"]),
                                   error_dirs=int(res.get("error_count", 0)),
                                   fs_total_bytes=fs_total, fs_used_bytes=fs_used,
                                   fs_free_bytes=fs_free, finished_at=time.time(),
                                   fs_at=(time.time() if fs_total > 0 else None),   # 잰 시각(용량 예측 — 2.24.0)
                                   active_elapsed=float(res.get("active_secs") or 0),
                                   excluded_dirs=int(res.get("excluded_dirs") or 0))
                c.commit(); c.close()
                try:   # 진행 화면은 per-run 기록을 읽는다 — 디스크 사용량도 같은 값으로(예전엔 '사용 0 B')
                    pc = dbmod.connect(db_path)
                    dbmod.update_run(pc, run_id, fs_total_bytes=fs_total, fs_used_bytes=fs_used,
                                     fs_free_bytes=fs_free)
                    pc.commit(); pc.close()
                except Exception:  # noqa: BLE001
                    pass
                self._log("pscan #%d %s: %s (%d procs, %.0f files/s, 활성 %.0f초, 다시 나눈 폴더 %d, 제외 %d)" % (
                    scan_id, "중지(끝난 단위 저장 — 재개하면 이어서)" if res.get("stopped") else fin_status, path,
                    res.get("processes", 0), res.get("files_per_sec", 0), res.get("active_secs", 0),
                    res.get("spilled_dirs", 0), res.get("excluded_dirs", 0)))
            except Exception as exc:  # noqa: BLE001
                try:
                    c = dbmod.connect(mdb)
                    mgrmod.update_scan(c, scan_id, status="error", phase="error",
                                       error=str(exc), finished_at=time.time())
                    c.commit(); c.close()
                except Exception:  # noqa: BLE001
                    pass
                if run_id is not None:   # 미리 만든 per-run run 도 error 로(‘sizing’ 잔류 → 부분 집계·상세가 실행 중으로 오판)
                    try:
                        pc = dbmod.connect(db_path)
                        dbmod.update_run(pc, run_id, status="error", phase="error",
                                         finished_at=time.time())
                        pc.commit(); pc.close()
                    except Exception:  # noqa: BLE001
                        pass
            finally:
                if mon_stop:
                    mon_stop.set()
                with self._lock:
                    self._scans.pop(scan_id, None)
                self._on_scan_finished(scan_id)

        t = threading.Thread(target=worker, name="pscan-%d" % scan_id, daemon=True)
        with self._lock:
            self._scans[scan_id] = {"stop": stop, "thread": t, "path": path,
                                    "engine": "pscan", "skip": skip_ctl}
        t.start()

    @property
    def workers(self) -> int:
        return int(self.settings.get("scan_workers", 1))

    def _on_scan_finished(self, scan_id: int) -> None:
        """스캔 종료 후: 웹훅 알림 + 보존(retention) 자동 정리."""
        try:   # 진행 중 스냅샷은 끝나면 필요 없다(완료값·멈춘 자료 집계가 원본에 있다)
            from . import livesnap
            livesnap.remove(self.live_snapshot_path(scan_id))
            with self._lock:
                self._live_snaps.pop(int(scan_id), None)
        except Exception:  # noqa: BLE001
            pass
        try:
            mconn = dbmod.connect(mgrmod.manager_db_path(self.data_dir))
            try:
                row = mgrmod.get_scan(mconn, scan_id)
            finally:
                mconn.close()
            if row is None:
                return
            if row["status"] == "done":
                try:   # 완전 집계가 끝났으면 관리 DB 의 '부분 집계 값' 표시도 지운다
                    mc = dbmod.connect(mgrmod.manager_db_path(self.data_dir))
                    mgrmod.update_scan(mc, scan_id, partial_agg_at=None)
                    mc.commit(); mc.close()
                except Exception:  # noqa: BLE001
                    pass
            fo = mgrmod.find_only(row)          # 찾기만(2.19.0) — 용량을 세지 않았다(0 B 로 적지 않는다)
            human = "용량 안 셈(찾기만)" if fo else _human_bytes(row["scanned_bytes"])
            self._log("scan #%d %s: %s (dirs=%s files=%s, %s)" % (
                scan_id, row["status"], row["root_path"],
                row["total_dirs"], row["total_files"], human))
            # 완료 후 자동 재시작(반복): 사용자가 켰고 'done'(정상 완료)이면 같은 설정으로 새 스캔.
            # 중지(paused)·오류(error)면 반복을 멈춘다(꺼내기만). 경로가 사라졌으면 재시작이 실패해 자연히 멈춘다.
            with self._lock:
                ar_cfg = self._auto_restart.pop(scan_id, None)
            if ar_cfg is not None:
                self._save_auto_restart()   # 이 scan_id 의 반복 항목 제거를 디스크에 반영
            if ar_cfg and row["status"] in mgrmod.DONE_STATES:
                self._log("scan #%d %s → 자동 재시작(반복): %s" % (scan_id, row["status"], ar_cfg["path"]))
                self.start_scan(ar_cfg["path"], backend=ar_cfg["backend"],
                                size_mode=ar_cfg["size_mode"],
                                one_file_system=ar_cfg["one_file_system"],
                                engine=ar_cfg["engine"], processes=ar_cfg["processes"],
                                threads=ar_cfg["threads"], confirm_outside=True,
                                auto_restart=True, exclude=ar_cfg.get("exclude"),
                                mounts=ar_cfg.get("mounts"), find=ar_cfg.get("find"), find_soft=True,
                                find_only=bool(ar_cfg.get("find_only")))
            if row["status"] in mgrmod.DONE_STATES:   # 찾으면 바로 지우기(2.20.0) — 끝까지 돌았으면 곧바로 지우기를 이어 시작
                self._auto_delete_start(scan_id, dict(row))
            from . import notify as notifymod
            webhook = self.settings.get("notify_webhook", "")
            if webhook:
                notifymod.send(webhook, {
                    "event": "scan_finished",
                    "scan_id": scan_id,
                    "root_path": row["root_path"],
                    "status": row["status"],
                    "total_dirs": row["total_dirs"],
                    "total_files": row["total_files"],
                    "scanned_bytes": None if fo else row["scanned_bytes"],
                    "scanned_human": human,
                    "find_only": fo,                         # 찾기만(2.19.0) — 용량(scanned_bytes)은 세지 않았다
                    "hostname": row["hostname"],
                    "error": _row_get(row, "error") or "",   # 오류·자동 일시정지 사유(39회차: 왜 멈췄는지 없었다)
                    "find": self._find_notice(row),          # 파일 찾기 결과(2.7.0) — 찾기를 하지 않은 스캔이면 None
                })
            # 메일 알림 — 이벤트(완료/장애/중단)별로 켜진 조건만 발송
            status = row["status"]
            label = {"done": "스캔 완료", "found": "찾기 끝남", "error": "스캔 오류(장애)",
                     "paused": "스캔 중단"}.get(status, "스캔 종료(%s)" % status)
            gate = {"done": ("notify_on_done", True), "found": ("notify_on_done", True),
                    "error": ("notify_on_error", True), "paused": ("notify_on_stopped", False)}.get(status)
            if status == "paused" and (_row_get(row, "error") or ""):
                # 디스크 부족·DB 크기 가드의 자동 일시정지는 '장애' — 사람이 멈춘 것과 달리 기본으로 알린다(39회차 점검:
                # '중단' 알림은 기본 꺼짐이라 디스크가 차서 멈춰도 아무도 몰랐다)
                label = "스캔 자동 중단(장애)"
                gate = ("notify_on_error", True)
            if gate and self.settings.get(gate[0], gate[1]):
                self._email_scan(scan_id, row, label)
            # 중단(paused) 후 N분간 재시작/재개가 없으면 별도 알림 — 감시 등록
            if status == "paused" and self.settings.get("notify_on_stalled", False):
                mins = max(1, int(self.settings.get("notify_stall_minutes", 10) or 10))
                with self._lock:
                    self._pause_watch[scan_id] = {"due": time.time() + mins * 60,
                                                  "root": row["root_path"]}
            keep = int(self.settings.get("retention_per_root", 0))
            if keep > 0 and row["status"] in ("done", "found", "error"):
                mgrmod.prune_scans(self.data_dir, keep_per_root=keep,
                                   running_ids=self._busy_ids())
        except Exception:
            pass

    def _email_scan(self, scan_id, row, label: str) -> None:
        """스캔 한 건에 대한 알림 메일을 보낸다(받는 메일+SMTP 설정 있을 때만)."""
        if not (self.settings.get("notify_email") and self.settings.get("smtp_host")):
            return
        fo = mgrmod.find_only(row)              # 찾기만(2.19.0) — 용량을 세지 않았다
        human = "세지 않음(찾기만)" if fo else _human_bytes(row["scanned_bytes"])
        subject = "[isilon_usage] %s: %s" % (label, row["root_path"])
        bodytxt = (
            "%s\n\n스캔 #%d\n"
            "경로     : %s\n호스트   : %s\n상태     : %s\n"
            "디렉터리 : %s\n파일 수  : %s\n조사 용량: %s\n"
        ) % (label, scan_id, row["root_path"], row["hostname"], row["status"],
             row["total_dirs"], row["total_files"], human)
        _err = _row_get(row, "error") or ""
        if _err:
            bodytxt += "사유     : %s\n" % _err   # 오류·자동 일시정지 사유(39회차 점검)
        fn = self._find_notice(row)             # 파일 찾기 결과(2.7.0) — 찾기를 하지 않은 스캔이면 None
        if fn and (fn["complete"] or fn["total"]):
            # 끝까지 가지 않은 스캔(중단·오류)의 수는 일부다 — 그렇게 적고, 하나도 못 찾았으면 제목에는 적지 않는다(본문에 있다)
            subject += " — 찾은 파일 %s개(%s%s)" % ("{:,}".format(fn["total"]), _human_bytes(fn["bytes"]),
                                                 "" if fn["complete"] else ", 일부만")
        bodytxt += self._find_notice_text(fn)
        from . import notify as notifymod
        notifymod.send_email(self.settings, subject, bodytxt)

    def notify_done_status(self) -> dict:
        """스캔이 끝나면 메일이 가는가 — {"on", "to"(받는 사람 목록), "why"(가지 않는 사유 — 가면 None)}.
        새 스캔 폼이 그대로 보인다(알림 정책은 설정 한 곳 — 스캔마다 따로 두지 않는다)."""
        from . import notify as notifymod
        to = notifymod.parse_recipients((self.settings.get("notify_email") or "").strip())
        if not (self.settings.get("smtp_host") or "").strip():
            why = "메일 서버(SMTP)가 설정되어 있지 않습니다"
        elif not to:
            why = "받는 메일이 설정되어 있지 않습니다"
        elif not self.settings.get("notify_on_done", True):
            why = "알림 조건의 ‘작업 완료시’가 꺼져 있습니다"
        else:
            why = None
        return {"on": why is None, "to": to, "why": why}

    # ----- 주간 사용량 보고 메일(2.24.0) -----
    def weekly_report_status(self) -> dict:
        """설정 · 다음에 보낼 때 · 지난 기록 · 지금 보낼 수 없는 까닭(화면이 그대로 보인다)."""
        cfg = wrmod.normalize_settings(self.settings.get("weekly_report"))
        st = wrmod.load_state(self.data_dir)
        now = time.time()
        return {"ok": True, "cfg": cfg, "state": st, "next_run": wrmod.next_run(cfg, self._wr_effective(st), now), "now": now,
                "to": wrmod.recipients(self.settings, cfg), "why": wrmod.cannot_send(self.settings, cfg),
                "busy": bool(getattr(self, "_wr_busy", False))}

    def weekly_report_build(self) -> dict:
        mconn = dbmod.connect(mgrmod.manager_db_path(self.data_dir))
        try:
            return wrmod.collect(self.data_dir, mconn, dict(self.settings))
        finally:
            mconn.close()

    def _wr_effective(self, st: dict) -> dict:
        """기록 + 메모리의 마지막 예약 시각(기록을 못 쓴 경우) — 예약 판단은 이것으로."""
        return dict(st, last_run=max(wrmod.last_run_of(st), self._wr_mem_last_run))

    def _wr_state_update(self, upd: dict) -> bool:
        """기록 파일을 읽고 고쳐 쓴다(하나씩) — 예약 슬롯 기록과 보내기 결과 기록이 서로의 값을 덮지 않게."""
        with self._wr_state_lock:
            st = wrmod.load_state(self.data_dir)
            st.update(upd)
            return wrmod.save_state(self.data_dir, st)

    def weekly_report_send(self, *, scheduled: bool = False, ip: str = "", _locked: bool = False) -> dict:
        """보고를 만들어 보낸다(한 번에 하나). scheduled 면 '지난 기록'(last_*)에, 아니면 '지금 보내기 기록'(manual_*)에 남긴다."""
        lk = self._wr_lock
        if not _locked and not lk.acquire(False):
            return {"ok": False, "why": "보고를 이미 만들고 있습니다 — 잠시 뒤에 다시 해 주세요."}
        self._wr_busy = True
        try:
            settings = dict(self.settings)
            try:
                rep = self.weekly_report_build()
                res = wrmod.send(settings, rep)
            except Exception as e:  # noqa: BLE001 — 보고 하나의 실패가 예약 루프를 멈추지 않게
                res = {"ok": False, "to": 0, "why": "보고를 만들지 못했습니다: %s" % str(e)[:200]}
            key = "last" if scheduled else "manual"
            self._wr_state_update({key + "_at": time.time(), key + "_ok": bool(res.get("ok")), key + "_why": res.get("why"),
                                   key + "_to": int(res.get("to") or 0), key + "_note": res.get("note") or ""})
            self._finddel_audit("weekly_report_mail", bool(res.get("ok")), detail="%s · 받는 사람 %d명%s" % (
                "예약" if scheduled else "지금 보내기", int(res.get("to") or 0),
                (" · " + res["why"]) if res.get("why") else ""), ip=ip)
            self._log("weekly report %s: %s (%d)" % ("scheduled" if scheduled else "manual",
                                                    "ok" if res.get("ok") else res.get("why"), int(res.get("to") or 0)))
            return res
        finally:
            self._wr_busy = False
            lk.release()

    def _check_weekly_report(self, now: float) -> None:
        """예약 루프(20초)에서 — 정한 요일 · 시각이 지났고 이번 슬롯을 보내지 않았으면 보낸다(따로 도는 스레드에서)."""
        cfg = wrmod.normalize_settings(self.settings.get("weekly_report"))
        if not cfg["on"]:
            return
        st0 = wrmod.load_state(self.data_dir)
        if not wrmod.due(cfg, self._wr_effective(st0), now):
            return
        # '지금 보내기'가 도는 중이면 이번 확인은 넘긴다 — 슬롯을 기록하지 않으므로 다음 확인(20초 뒤)에 보낸다.
        # (예전에는 슬롯을 먼저 기록한 뒤 스레드가 잠금을 못 얻어 그 주의 보고가 아무 기록 없이 사라졌다 — 2.24.0 리뷰)
        if not self._wr_lock.acquire(False):
            return
        handed = False          # 잠금을 보내기 스레드에 넘겼는가(넘겼으면 그 스레드가 푼다)
        prev_mem = self._wr_mem_last_run
        try:
            # 보내기 전에 이번 슬롯을 기록한다 — 메일이 실패해도 20초마다 다시 보내지 않는다(실패는 기록 · 화면에 남는다).
            # 기록 파일을 못 써도 메모리에 남겨 다시 보내지 않는다(다시 시작하면 그 슬롯을 한 번 더 보낼 수 있다)
            self._wr_mem_last_run = now
            if not self._wr_state_update({"last_run": now}):
                self._log("weekly report: 기록 파일(%s)을 쓰지 못했습니다 — 이번 슬롯은 메모리에만 남깁니다" % wrmod.STATE_FILE)
            try:
                threading.Thread(target=self.weekly_report_send, kwargs={"scheduled": True, "_locked": True},
                                 name="weekly-report", daemon=True).start()
                handed = True
            except Exception as e:  # noqa: BLE001 — 스레드를 못 띄웠으면 슬롯 기록을 되돌린다(다음 확인에 다시 — 리뷰)
                self._wr_mem_last_run = prev_mem
                self._wr_state_update({"last_run": wrmod.last_run_of(st0)})
                self._log("weekly report: 보내기 스레드를 시작하지 못했습니다(다음 확인에 다시): %s: %s" % (type(e).__name__, e))
        finally:
            if not handed:
                self._wr_lock.release()

    FIND_NOTICE_NAMES = 20       # 알림에 이름별로 적는 수(많이 찾은 순) — 나머지는 '그 밖에 N개 이름'으로

    def _find_notice(self, row):
        """스캔 끝 알림(웹훅·메일)에 넣을 파일 찾기 결과 — 찾기를 하지 않은 스캔이면 None.
        {"condition"(한 줄 조건), "total", "bytes", "count_only"(목록 없이 수·용량만), "complete"(끝까지 훑었는가),
         "lost"(목록에 남기지 못한 수), "err", "dir"(목록 폴더 — 목록이 없으면 None),
         "names": [{"name", "n", "bytes"(모르면 None)}…](많이 찾은 순, FIND_NOTICE_NAMES 개까지), "names_more": 나머지 이름 수,
         "text": 사람이 읽는 한 줄(웹훅의 text — Slack 등 — 에 붙인다)}"""
        try:
            fi = mgrmod.find_info(dict(row))
        except Exception:  # noqa: BLE001
            fi = None
        if not fi:
            return None
        pats, n = fi.get("patterns") or [], fi.get("n") or []
        nb = None
        try:                                # 이름별 바이트는 목록 폴더의 요약에 있다(없거나 모양이 다르면 수만 적는다)
            sm = findmod.read_summary(fi["dir"]) if fi.get("dir") else None
            if isinstance(sm, dict) and isinstance(sm.get("b"), list) and len(sm["b"]) == len(pats):
                nb = [int(x) for x in sm["b"]]
        except Exception:  # noqa: BLE001
            nb = None
        order = sorted(range(len(pats)), key=lambda i: (-(n[i] if i < len(n) else 0), i))
        names = [{"name": findmod.pattern_label(pats[i]), "n": int(n[i]) if i < len(n) else 0,
                  "bytes": nb[i] if nb is not None else None} for i in order[:self.FIND_NOTICE_NAMES]]
        cond = findmod.spec_text({"patterns": pats, "period": fi.get("period"), "list": not fi.get("count_only"),
                                  "exclude": fi.get("exclude"), "size": fi.get("size"), "owner": fi.get("owner")})
        total, nbytes, complete = int(fi.get("total") or 0), int(fi.get("bytes") or 0), bool(fi.get("complete"))
        return {"condition": cond, "total": total, "bytes": nbytes,
                "text": "찾은 파일 %s개(%s%s) · %s" % ("{:,}".format(total), _human_bytes(nbytes),
                                                   "" if complete else ", 일부만", cond),
                "count_only": bool(fi.get("count_only")), "complete": complete,
                "lost": int(fi.get("lost") or 0), "err": fi.get("err"),
                "dir": None if fi.get("count_only") else fi.get("dir"),
                "names": names, "names_more": max(0, len(pats) - len(names))}

    @staticmethod
    def _find_notice_text(fn) -> str:
        """메일 본문에 붙일 파일 찾기 결과(여러 줄) — 없으면 빈 글."""
        if not fn:
            return ""
        out = ["", "파일 찾기", "조건     : %s" % fn["condition"],
               # '조사 용량'(기본은 디스크 사용량)과 다른 값이다 — 찾은 파일의 크기를 더한 값임을 적는다
               "찾은 파일: %s개 · 크기 합계 %s%s" % ("{:,}".format(fn["total"]), _human_bytes(fn["bytes"]),
                                              "" if fn["complete"] else " — 스캔이 끝까지 가지 않아 일부만 찾은 값"),
               "목록     : %s" % ("저장하지 않음(목록 없이 수·용량만 센 스캔)" if fn["count_only"] else (fn["dir"] or "-"))]
        if len(fn["names"]) > 1 or fn["names_more"]:
            for x in fn["names"]:
                out.append("  %s : %s개%s" % (x["name"], "{:,}".format(x["n"]),
                                             (" (%s)" % _human_bytes(x["bytes"])) if x["bytes"] is not None else ""))
            if fn["names_more"]:
                out.append("  … 그 밖에 이름 %d개" % fn["names_more"])
        if fn["lost"]:
            out.append("목록에 남기지 못한 수: %s개(저장 오류)" % "{:,}".format(fn["lost"]))
        if fn["err"]:
            out.append("찾기 오류: %s" % fn["err"])
        return "\n".join(out) + "\n"

    def _check_pause_watch(self, now: float) -> None:
        """중단(paused)된 스캔이 N분간 재시작/재개되지 않으면 알림 메일을 보낸다.

        같은 스캔이 재개되었거나(running_ids), 같은 루트로 새 스캔이 돌면(running_paths)
        '재시작됨'으로 보고 감시를 해제한다.
        """
        if not self._pause_watch:
            return
        running = set(self.running_ids())
        rpaths = self.running_paths()
        with self._lock:
            items = list(self._pause_watch.items())
        for sid, info in items:
            if sid in running or info.get("root") in rpaths:
                self._pause_watch.pop(sid, None)        # 재시작/재개됨 → 알림 안 함
                continue
            if now < info.get("due", 0):
                continue
            self._pause_watch.pop(sid, None)
            if self._scan_status(sid) != "paused":      # 그새 상태가 바뀌었으면 보류
                continue
            try:
                mc = dbmod.connect(mgrmod.manager_db_path(self.data_dir))
                row = mgrmod.get_scan(mc, sid)
                mc.close()
            except Exception:
                row = None
            if row is not None:
                mins = max(1, int(self.settings.get("notify_stall_minutes", 10) or 10))
                self._email_scan(sid, row, "스캔 중단 후 %d분간 재시작 없음" % mins)

    # ----- 재개 -----
    def resume_scan(self, scan_id: int) -> dict:
        # 시작과 같은 임계 구역 — 재개도 같은 루트 중복 실행을 만들 수 있다(업그레이드 후 자동 재개가
        # 같은 루트의 두 스캔을 둘 다 살려 쌍이 영구화되던 문제). 먼저 재개된 쪽만 계속된다.
        self._wait_stopping(scan_id)   # 멈추는 중이면 끝날 때까지 — 잠금 밖에서(곧바로 '재개'를 눌러도 거절되지 않게)
        with self._start_lock:
            return self._resume_scan_locked(scan_id)

    def _resume_scan_locked(self, scan_id: int) -> dict:
        if scan_id in self.running_ids():
            return {"ok": False, "reason": "이미 실행 중입니다."}
        if scan_id in self.partial_running_ids():
            return {"ok": False, "reason": "부분 집계가 진행 중입니다 — 끝난 뒤(또는 중단 후) 재개하세요."}
        mconn = dbmod.connect(mgrmod.manager_db_path(self.data_dir))
        try:
            row = mgrmod.get_scan(mconn, scan_id)
        finally:
            mconn.close()
        if row is None:
            return {"ok": False, "reason": "없는 scan"}
        # 재개는 멈춘(일시정지/오류) 스캔만 — 완료된 스캔을 '재개'하면 pscan 은 결과 DB 를 지우고 처음부터
        # 다시 돈다(재개는 로그인 없이 허용되는 작업이라 삭제 보호를 우회하는 셈이었다).
        # 단 '진행 중' 상태인데 이 서버가 돌리지 않고 하트비트가 끊긴 스캔(서버가 떠 있는 동안 CLI 스캔 프로세스가
        # 죽은 경우 등)은 멈춘 것과 같다 — 중복 가드와 같은 신선도 기준(_DUP_STALE_SECS)으로 재개를 허용한다.
        st = row["status"]
        if st in ("discovering", "sizing"):
            age = time.time() - float(row["updated_at"] or 0)
            if age < self._DUP_STALE_SECS:
                return {"ok": False, "reason": ("다른 곳(CLI 등)에서 실행 중으로 보입니다(마지막 갱신 %d초 전). "
                                                "%d분 동안 갱신이 없으면 재개할 수 있습니다."
                                                % (int(age), self._DUP_STALE_SECS // 60))}
        elif st not in ("paused", "error"):
            return {"ok": False, "reason": "멈춘(일시정지/오류) 스캔만 재개할 수 있습니다(현재 %s)." % st}
        dup = self._active_scan_on(dbmod.fs_text(row["root_path"]), exclude=scan_id)
        if dup is not None:
            self._log("scan #%s 재개 거부: 같은 경로를 #%s 가 스캔 중(중복 방지)" % (scan_id, dup))
            return {"ok": False, "duplicate": True, "scan_id": dup,
                    "reason": "같은 경로를 다른 스캔(#%s)이 진행 중이라 재개하지 않습니다(중복 스캔 방지)." % dup}
        is_pscan = (row["backend"] == "pscan")
        # threads(native)는 '부분 재개'라 per-run DB 가 있어야 이어서 한다. pscan 은 부분 재개가
        # 없어 어차피 처음부터 다시 스캔하므로 per-run DB 가 없어도 재개(재스캔)할 수 있다 —
        # 업그레이드가 sizing 초기(per-run DB 생성 전)에 끼어든 경우에도 재개되도록 한다.
        if not is_pscan and not os.path.exists(row["db_path"]):
            return {"ok": False, "reason": "per-run DB 가 없어 재개할 수 없습니다."}
        # 멈추기 전에 만든 스냅샷은 재개 뒤 '지금 결과'가 아니다 — 지운다(필요하면 다시 만든다). 재개가 받아들여진
        # 뒤에만: 예전엔 검사 전에 지워 '이미 실행 중' 등으로 거절된 재개도 진행 중 스캔의 스냅샷을 날렸다(18회차 점검).
        try:
            from . import livesnap
            with self._lock:
                self._live_snaps.pop(int(scan_id), None)
            livesnap.remove(self.live_snapshot_path(scan_id))
        except Exception:  # noqa: BLE001
            pass
        # 재개 즉시 매니저 상태를 '진행 중'으로 되돌린다 — 안 그러면 'paused' 로 남아
        # 화면엔 '일시정지'로 보이고 active_scans(포탈 집계)에서도 빠진다(스캐너가 곧 정확히 갱신).
        try:
            mc = dbmod.connect(mgrmod.manager_db_path(self.data_dir))
            # 지난 정지·오류 사유도 지운다 — 남으면 재개 뒤 사람이 멈춘 것까지 '자동 중단(장애)' 알림이 갔다(40회차 점검)
            mgrmod.update_scan(mc, scan_id, status="discovering", phase="discovering",
                               paused_by=None, finished_at=None, error=None)
            mc.commit(); mc.close()
        except Exception:
            pass
        _rx = dict(row).get("opt_exclude")
        try:
            r_excl = json.loads(_rx) if _rx else []
        except (TypeError, ValueError):
            r_excl = []
        if is_pscan:
            # 단위별 결과가 저장된 run 이면 끝난 단위는 건너뛰고 이어서(1.99.50). 저장분이 없는 옛 스캔만 처음부터.
            _ck = False
            try:
                from . import pscan as _ps
                _pc = dbmod.connect(row["db_path"]) if os.path.exists(row["db_path"]) else None
                if _pc is not None:
                    try:
                        _lr = dbmod.latest_run_id(_pc)
                    finally:
                        _pc.close()
                    _ck = _lr is not None and _ps.checkpoint_info(row["db_path"], _lr) is not None
            except Exception:  # noqa: BLE001
                _ck = False
            if not _ck:
                try:
                    os.remove(row["db_path"])   # 깨끗한 per-run DB 로 다시 기록(혼선 방지)
                except OSError:
                    pass
            try:   # 시작 때 고른 분산 마운트 목록으로 이어서(그 사이 멈춘 마운트는 확인에서 빠진다)
                r_mounts = mountsmod.normalize(json.loads(dict(row).get("opt_mounts") or "[]"))
            except (TypeError, ValueError):
                r_mounts = []
            _reg = mountsmod.normalize(self.settings.get("node_mounts"))
            r_mounts = [m_ for m_ in r_mounts if m_ in _reg]   # 그 사이 설정에서 뺀 마운트는 쓰지 않는다
            # 파일 찾기도 시작 때 조건·저장 폴더로 이어 간다(끝난 단위의 목록은 그대로, 남은 단위만 더한다)
            r_find = mgrmod._json_obj(dict(row).get("opt_find"))
            if not (r_find and isinstance(r_find.get("spec"), dict) and r_find["spec"].get("patterns")
                    and isinstance(r_find.get("dir"), str)):
                r_find = None
            self._launch_pscan(scan_id, row["db_path"], dbmod.fs_text(row["root_path"]), row["size_mode"],
                               one_file_system=bool(dict(row).get("opt_one_fs") or 0),
                               resume=_ck, exclude=r_excl, mounts=r_mounts, find=r_find)
        else:
            # 시작 때 옵션으로 이어 간다(예전엔 one_file_system 이 항상 False → 재개분이 하위 마운트로 넘어가
            # 과대 계상, fold/max_depth 는 현재 설정값). 옛 스캔(opt_* 없음)은 기존처럼 설정값.
            _r = dict(row)
            _ofs = _r.get("opt_one_fs")
            self._launch(scan_id, _r["db_path"], dbmod.fs_text(_r["root_path"]), _r["backend"],
                         _r["size_mode"], bool(_ofs) if _ofs is not None else False, resume=True,
                         fold_depth=_r.get("opt_fold_depth"), max_depth=_r.get("opt_max_depth"),
                         exclude=r_excl)
        return {"ok": True, "scan_id": scan_id}

    # ----- 삭제 / 정리 -----
    # ----- 멈춘 자료 집계(부분 집계) — 일시정지/오류 스캔의 현재 행으로 재귀 합계(하한값) -----
    def _partial_running_nolock(self) -> set:
        """self._lock 을 이미 쥔 곳에서 쓰는 변형(_lock 은 재진입 불가 — 중첩 획득하면 교착)."""
        return {sid for sid, j in list(self._partial_jobs.items())
                if j.get("thread") is not None and j["thread"].is_alive()}

    def partial_running_ids(self) -> set:
        with self._lock:
            return self._partial_running_nolock()

    def partial_aggregate_scan(self, scan_id: int) -> dict:
        """일시정지/오류 스캔의 per-run DB 에 지금까지 행으로 total_bytes/total_files(하한값)를 채운다.

        행 status 는 바꾸지 않아 재개하면 완전 집계가 다시 계산한다. 진행 중엔 재개/삭제/자동 업그레이드를
        막는다(같은 DB 를 쓰는 중). 비용은 행 수에 비례(레벨별 일괄 UPDATE).
        """
        # 멈추는 중이면 끝날 때까지 — 잠금 '밖'에서(스캔 종료 경로의 자동 재시작이 같은 잠금을 쓴다, 12회차 점검)
        self._wait_stopping(scan_id)
        # 재개와 같은 임계 구역 — 검사·등록·스레드 시작을 원자적으로(동시 요청 중복 실행·재개와의 경합 방지)
        with self._start_lock:
            return self._partial_aggregate_locked(scan_id)

    def _wait_stopping(self, scan_id: int, timeout: float = 5.0) -> None:
        """중지 요청을 받은(멈추는 중인) 스캔이면 스레드가 끝날 때까지 잠깐 기다린다 — 관리 DB 는 이미 '일시정지'인데
        스레드가 아직 정리 중이라, 화면에서 멈춘 직후 누른 '멈춘 자료 집계'가 '실행 중'으로 거절되던 경합(2026-11)."""
        with self._lock:
            rec = self._scans.get(scan_id)
        if rec and rec.get("stop") is not None and rec["stop"].is_set() and rec.get("thread") is not None:
            try:
                rec["thread"].join(timeout)
            except RuntimeError:
                pass

    def _partial_aggregate_locked(self, scan_id: int) -> dict:
        if scan_id in self.running_ids():
            return {"ok": False, "reason": "실행 중인 스캔입니다(먼저 중지하세요)."}
        if scan_id in self.partial_running_ids():
            return {"ok": False, "reason": "이미 부분 집계가 진행 중입니다."}
        mconn = dbmod.connect(mgrmod.manager_db_path(self.data_dir))
        try:
            row = mgrmod.get_scan(mconn, scan_id)
        finally:
            mconn.close()
        if row is None:
            return {"ok": False, "reason": "없는 scan"}
        if row["status"] not in ("paused", "error"):
            return {"ok": False, "reason": "일시정지/오류 상태의 스캔만 부분 집계할 수 있습니다(현재 %s)."
                    % row["status"]}
        if mgrmod.find_only(row):           # 찾기만(2.19.0) — 집계할 용량이 없다(찾은 수는 이미 찾은 파일 화면에 있다)
            return {"ok": False, "reason": "찾기만 한 스캔은 용량을 세지 않아 부분 집계할 것이 없습니다 — 찾은 파일 화면에서 보세요."}
        if not os.path.exists(row["db_path"]):
            return {"ok": False, "reason": "per-run DB 가 없습니다."}
        stop = threading.Event()
        prog = {"depth": None, "rows": 0, "total_rows": 0, "elapsed": 0.0}
        job = {"stop": stop, "progress": prog, "started": time.time(), "result": None, "thread": None}
        db_path = row["db_path"]

        is_pscan = (row["backend"] == "pscan")

        def _run():
            try:
                if is_pscan:   # pscan: 저장된 작업 단위별 결과로 1단계 폴더 행을 만든다(1.99.50)
                    from . import pscan as _ps
                    res = _ps.partial_from_checkpoint(db_path)
                    if res.get("ok"):
                        try:
                            _mc = dbmod.connect(mgrmod.manager_db_path(self.data_dir))
                            mgrmod.update_scan(_mc, scan_id, partial_agg_at=time.time(),
                                               total_files=int(res["total_files"]), scanned_bytes=int(res["total_bytes"]))
                            _mc.commit(); _mc.close()
                        except Exception:  # noqa: BLE001
                            pass
                else:
                    res = partial_aggregate(db_path, stop_event=stop, on_progress=prog.update,
                                            manager_db=mgrmod.manager_db_path(self.data_dir),
                                            manager_scan_id=scan_id)
            except Exception as exc:  # noqa: BLE001
                res = {"ok": False, "reason": "%s: %s" % (type(exc).__name__, exc)}
            job["result"] = res
            self._log("partial-agg #%d: %s" % (scan_id, res.get("reason") or (
                "%s행 %.1fs" % (res.get("rows"), res.get("elapsed") or 0))))
        t = threading.Thread(target=_run, name="partial-agg-%d" % scan_id, daemon=True)
        job["thread"] = t
        with self._lock:
            self._partial_jobs[scan_id] = job
        t.start()
        return {"ok": True, "scan_id": scan_id}

    # ----- 진행 중 스캔의 '지금까지 결과' 스냅샷(스캔을 멈추지 않고 폴더별 하한값 보기) -----
    def _scan_is_live(self, scan_id) -> bool:
        """지금 실제로 진행 중인가 — 이 서버가 돌리는 스캔이거나, 다른 프로세스(CLI 등)가 돌리며 하트비트가 살아 있는 스캔.
        예전엔 이 서버의 목록만 봐서 CLI 스캔의 스냅샷은 매번 끝까지 만든 뒤 버려졌다(17회차 점검)."""
        try:
            sid = int(scan_id)
        except (TypeError, ValueError):
            return False
        if sid in self.running_ids():
            return True
        try:
            mc = dbmod.connect(mgrmod.manager_db_path(self.data_dir))
            try:
                row = mgrmod.get_scan(mc, sid)
            finally:
                mc.close()
        except Exception:  # noqa: BLE001
            return False
        return bool(row is not None and row["status"] in ("discovering", "sizing")
                    and time.time() - float(row["updated_at"] or 0) < self._DUP_STALE_SECS)

    def _clean_snapshots(self) -> None:
        """기동 때: 진행 중이 아닌 스캔의 스냅샷만 지운다 — 같은 데이터 폴더를 쓰는 다른 서버가 만드는 중인 것은 둔다."""
        d = os.path.join(self.data_dir, "snapshots")
        try:
            names = os.listdir(d)
        except OSError:
            return
        for nm in names:
            m = re.match(r"scan_(\d+)_live\.db", nm)
            if m and self._scan_is_live(int(m.group(1))):
                continue
            try:
                os.remove(os.path.join(d, nm))
            except OSError:
                pass

    def live_snapshot_path(self, scan_id: int) -> str:
        return os.path.join(self.data_dir, "snapshots", "scan_%d_live.db" % int(scan_id))

    def scan_dist(self, scan_id) -> dict:
        """진행 중인 빠른 병렬 스캔의 하위 폴더별 작업 분배(2.4.0) — 워커가 어느 1단계 폴더에 몇 명 붙었는지, 아직 열지
        않은 폴더 수, 넘겨받은 기록. 스캔이 돌 때만 있다(메모리 — 끝나면 사라진다. 기록 DB 에는 넘겨받은 횟수만 남지 않는다)."""
        if scan_id is None:
            return {"ok": False, "reason": "scan 번호가 필요합니다"}
        with self._lock:
            rec = self._scans.get(int(scan_id))
            d = dict(rec.get("dist") or {}) if rec else {}
        return {"ok": True, "scan_id": int(scan_id), "running": int(scan_id) in self.running_ids(), "dist": d or None}

    def live_snapshot_info(self, scan_id) -> dict:
        """스냅샷 상태: building(만드는 중)·at(만든 시각)·rows·error·progress."""
        if scan_id is None:
            return {"building": False, "at": None}
        with self._lock:
            job = dict(self._live_snaps.get(int(scan_id)) or {})
        p = self.live_snapshot_path(scan_id)
        th = job.get("thread")
        return {"building": bool(th and th.is_alive()), "at": job.get("at") if os.path.exists(p) else None,
                "rows": job.get("rows"), "error": job.get("error"), "progress": dict(job.get("progress") or {})}

    def live_snapshot_start(self, scan_id: int) -> dict:
        """진행 중 스캔의 스냅샷을 백그라운드로 만든다(스캔은 계속). 이미 만드는 중이면 그대로."""
        mconn = dbmod.connect(mgrmod.manager_db_path(self.data_dir))
        try:
            row = mgrmod.get_scan(mconn, scan_id)
        finally:
            mconn.close()
        if row is None:
            return {"ok": False, "reason": "없는 scan"}
        row = dict(row)
        if row["status"] not in ("discovering", "sizing"):
            return {"ok": False, "reason": "진행 중인 스캔만 스냅샷을 만듭니다(멈춘 스캔은 '멈춘 자료 집계'를 쓰세요)."}
        if not self._scan_is_live(scan_id):
            return {"ok": False, "reason": "지금 진행 중이 아닙니다(멈췄거나 소식이 끊긴 스캔) — '멈춘 자료 집계'를 쓰거나 재개하세요."}
        with self._lock:
            rec = dict(self._scans.get(int(scan_id)) or {})
        if rec.get("engine") == "pscan":
            return {"ok": False, "reason": "빠르게(pscan) 스캔은 끝날 때 한 번에 기록해 진행 중 폴더 결과가 없습니다."}
        src = row.get("db_path") or ""
        if not os.path.exists(src):
            return {"ok": False, "reason": "아직 스캔 DB 가 없습니다 — 잠시 뒤 다시 시도하세요."}
        try:   # 디스크 여유: 복사본은 원본 정도 크기(+WAL) — 여유가 없으면 만들지 않는다(스캔을 방해하지 않게)
            need = int(os.path.getsize(src) * 1.3) + 64 * 1024 * 1024
            st = os.statvfs(self.data_dir)
            if st.f_bavail * st.f_frsize < need:
                return {"ok": False, "reason": "디스크 여유가 부족합니다(스냅샷에 약 %s 필요)." % _human_bytes(need)}
        except OSError:
            pass
        with self._lock:
            job = self._live_snaps.get(int(scan_id))
            if job and job.get("thread") and job["thread"].is_alive():
                return {"ok": True, "building": True, "scan_id": scan_id}
            job = {"thread": None, "at": (job or {}).get("at"), "rows": (job or {}).get("rows"),
                   "error": None, "progress": {}}
            self._live_snaps[int(scan_id)] = job
        dst = self.live_snapshot_path(scan_id)

        def _prog(pg):
            job["progress"] = dict(pg or {})

        def _run():
            from . import livesnap
            try:
                # 놓기 직전 확인: 아직 진행 중이고, 그 사이 재개 등으로 이 작업이 교체되지 않았을 때만(17회차 점검)
                res = livesnap.build(src, dst, on_progress=_prog,
                                     still_running=lambda: (self._live_snaps.get(int(scan_id)) is job
                                                            and self._scan_is_live(scan_id)))
                if res.get("ok"):
                    job.update(at=res["at"], rows=res["rows"], error=None)
                    self._log("스냅샷 scan #%s: 폴더 %d개 · %.1f초" % (scan_id, res["rows"], res["elapsed"]))
                else:
                    job["error"] = res.get("reason")
            except Exception as exc:  # noqa: BLE001
                job["error"] = str(exc)
        t = threading.Thread(target=_run, name="live-snapshot-%s" % scan_id, daemon=True)
        job["thread"] = t
        t.start()
        return {"ok": True, "building": True, "scan_id": scan_id}

    def live_snapshot_db(self, row):
        """분석 화면용 DB: 스캔이 진행 중이고 스냅샷이 있으면 스냅샷 경로, 아니면 None(원본).
        끝났거나 멈춘 스캔의 스냅샷은 지운다 — 그때는 원본(완료값·멈춘 자료 집계)이 맞다."""
        try:
            sid = int(row["id"])
        except (TypeError, ValueError, KeyError, IndexError):
            return None
        p = self.live_snapshot_path(sid)
        if not os.path.exists(p):
            return None
        if row["status"] in ("discovering", "sizing"):
            return p
        from . import livesnap
        livesnap.remove(p)
        with self._lock:
            self._live_snaps.pop(sid, None)
        return None

    def partial_aggregate_status(self, scan_id) -> dict:
        with self._lock:
            job = self._partial_jobs.get(scan_id) if scan_id is not None else None
        if job is None:
            return {"ok": True, "scan_id": scan_id, "running": False, "result": None}
        return {"ok": True, "scan_id": scan_id, "running": bool(job["thread"] and job["thread"].is_alive()),
                "progress": dict(job["progress"]), "started": job["started"], "result": job["result"]}

    def partial_aggregate_stop(self, scan_id: int) -> dict:
        with self._lock:
            job = self._partial_jobs.get(scan_id)
        if job is None or not (job["thread"] and job["thread"].is_alive()):
            return {"ok": False, "reason": "진행 중인 부분 집계가 없습니다."}
        job["stop"].set()
        return {"ok": True, "scan_id": scan_id}

    def delete_scan(self, scan_id: int) -> dict:
        if scan_id in self.running_ids():
            return {"ok": False, "reason": "실행 중인 스캔은 삭제할 수 없습니다(먼저 중지)."}
        _dj = self.finddel.busy()
        if _dj is not None and _dj.scan_id == scan_id:
            return {"ok": False, "reason": "이 스캔의 찾은 목록으로 파일 지우기 작업이 있습니다 — 끝내거나 그만둔 뒤 삭제하세요."}
        _dr = self.finddry.active()
        if _dr is not None and _dr.scan_id == scan_id:
            return {"ok": False, "reason": "이 스캔의 찾은 목록으로 지우기 모의 실행이 돌고 있습니다 — 끝나거나 그만둔 뒤 삭제하세요."}
        if scan_id in self.partial_running_ids():
            return {"ok": False, "reason": "부분 집계가 진행 중인 스캔은 삭제할 수 없습니다(먼저 중단)."}
        from . import livesnap
        livesnap.remove(self.live_snapshot_path(scan_id))   # 진행 중 스냅샷(있으면)도 함께
        dbf = None
        try:
            mconn = dbmod.connect(mgrmod.manager_db_path(self.data_dir))
            try:
                row = mgrmod.get_scan(mconn, scan_id)
            finally:
                mconn.close()
            dbf = os.path.basename(row["db_path"] or "") if row is not None else None
        except Exception:  # noqa: BLE001
            dbf = None
        res = mgrmod.delete_scan(self.data_dir, scan_id)
        if res.get("ok") and dbf:
            self._record_deleted(dbf)
        return res

    def _record_deleted(self, db_filename: str) -> None:
        try:
            mgrmod.record_deleted(self.data_dir, db_filename)
        except Exception as exc:  # noqa: BLE001
            self._log("삭제 표시 기록 실패: %s" % exc)

    def deleted_db_filenames(self) -> list:
        return mgrmod.deleted_db_filenames(self.data_dir)

    def prune(self, *, keep_per_root=None, older_than_days=None) -> dict:
        return mgrmod.prune_scans(
            self.data_dir, keep_per_root=keep_per_root,
            older_than_days=older_than_days, running_ids=self._busy_ids())

    def _busy_ids(self) -> set:
        """보존 정리에서 제외할 스캔 — 실행 중 + 부분 집계 중(같은 per-run DB 를 쓰는 중)."""
        busy = set(self.running_ids()) | self.partial_running_ids()
        _dj = self.finddel.busy()            # 찾은 목록으로 파일을 지우는 중인 스캔도 정리하지 않는다
        if _dj is not None and isinstance(_dj.scan_id, int):
            busy.add(_dj.scan_id)
        _dr = self.finddry.active()          # 모의 실행이 목록을 읽는 중인 스캔도
        if _dr is not None and isinstance(_dr.scan_id, int):
            busy.add(_dr.scan_id)
        return busy

    # ----- 중지 -----
    def stop_scan(self, scan_id: int) -> dict:
        with self._lock:
            rec = self._scans.get(scan_id)
        if not rec:
            return {"ok": False, "reason": "실행 중인 스캔이 아닙니다(이미 끝났을 수 있음)."}
        rec["user_stop"] = True             # 사용자가 멈춤 — 진행 중이던 강제 건너뛰기가 이 스캔을 되살리지 않는다
        rec["stop"].set()
        if rec.get("engine") == "pscan":
            # pscan 도 멈출 수 있다 — 끝난 작업 단위의 결과는 저장돼 있고, 도는 중이던 단위만 재개 때 다시 훑는다
            return {"ok": True, "scan_id": scan_id, "engine": "pscan",
                    "note": "끝난 작업 단위의 용량·소요 시간은 저장했습니다. 재개하면 남은 단위만 이어서 훑습니다."}
        return {"ok": True, "scan_id": scan_id}

    def _skip_dir_secs(self) -> float:
        """한 폴더의 시간 제한(초) — 설정 skip_dir_minutes(분, 0=끔)."""
        try:
            return max(0.0, float(self.settings.get("skip_dir_minutes", 0) or 0)) * 60.0
        except (TypeError, ValueError):
            return 0.0

    def skip_dir(self, scan_id: int, path, *, force: bool = False, reason: str = "manual") -> dict:
        """진행 중 스캔에서 폴더 하나를 건너뛴다(빠른 병렬 스캔). 그 폴더는 지금부터 훑지 않고 센 값도 없다
        (제외한 폴더와 같다 — 제외 규칙에 기록되어 나중에 따로 스캔하면 합계에 더해진다).
        force=False: 워커에게 알린다(목록을 읽는 중이면 0.5초쯤 안에 그만둔다 — 다른 작업은 그대로 돈다).
        force=True : 워커가 응답하지 않을 때(커널 안에서 멈춤) — 스캔을 멈추고 그 폴더를 제외 규칙에 넣은 뒤 이어서 한다.
                     돌고 있던 작업 단위는 처음부터 다시 훑는다(끝난 단위는 그대로)."""
        with self._lock:
            rec = self._scans.get(scan_id)
        if not rec:
            return {"ok": False, "reason": "실행 중인 스캔이 아닙니다(이미 끝났을 수 있음)."}
        if rec.get("engine") != "pscan" or rec.get("skip") is None:
            return {"ok": False, "reason": "건너뛰기는 빠른 병렬 스캔에서만 됩니다 — 자세히 스캔은 중지한 뒤 그 폴더를 "
                                           "제외 규칙에 넣고 다시 시작하세요."}
        if not isinstance(path, str) or not path.strip():
            return {"ok": False, "reason": "건너뛸 폴더 경로가 필요합니다."}
        if rec["stop"].is_set():
            return {"ok": False, "reason": "멈추는 중인 스캔입니다."}       # 사용자가 멈춘 스캔을 강제 건너뛰기가 되살리지 않게
        path = os.path.abspath(dbmod.fs_text(path.strip()))               # 화면에서 되돌아온 비 UTF-8 경로도 워커 경로와 같게
        root = os.path.abspath(rec["path"])
        if path == root or not path.startswith(root.rstrip("/") + "/") or "\n" in path:
            return {"ok": False, "reason": "이 스캔의 경로 아래에 있는 폴더만 건너뛸 수 있습니다."}
        if not force:
            if not getattr(rec["skip"], "supported", True):
                return {"ok": False, "reason": "이 서버에서는 스캔 중 건너뛰기를 쓸 수 없습니다(프로세스 공유 메모리 준비 실패)."}
            rec["skip"].push(path)
            self._log("scan #%d 건너뛰기 요청: %s" % (scan_id, path))
            return {"ok": True, "scan_id": scan_id, "path": path, "forced": False}
        with self._lock:
            if rec.get("forcing"):
                return {"ok": False, "reason": "이미 강제 건너뛰기를 처리하는 중입니다."}
            rec["forcing"] = True
        # 그 폴더를 '직속 파일만 세는 단위'(하위 폴더는 다른 단위)가 맡고 있으면 직속 파일만 뺀다 — 제외 규칙으로 빼면
        # 하위 폴더까지 빠지는데, 이미 끝난 하위 값은 합계에 남아 '통째로 건너뜀'과 어긋난다(2차 리뷰)
        direct = any(sl.get("dir") == path and sl.get("direct") for sl in (rec.get("slots") or []))
        threading.Thread(target=self._force_skip, args=(scan_id, path, reason, rec, direct),
                         name="skip-%d" % scan_id, daemon=True).start()
        return {"ok": True, "scan_id": scan_id, "path": path, "forced": True}

    def _force_skip(self, scan_id: int, path: str, reason: str, rec: dict, direct: bool = False) -> None:
        """응답 없는 폴더 강제 건너뛰기 = 중지 → 그 폴더를 제외 규칙에 → 재개. 반복(자동 재시작) 설정은 유지한다.
        그 사이 사용자가 직접 멈췄으면 재개하지 않는다."""
        self._log("scan #%d 강제 건너뛰기(%s): %s — 멈추고 그 폴더를 뺀 뒤 이어서 합니다" % (scan_id, reason, path))
        try:
            with self._lock:
                ar = self._auto_restart.get(scan_id)
            if rec.get("user_stop"):
                return
            rec["stop"].set()                   # stop_scan 과 같되 '사용자가 멈춤' 표시는 하지 않는다
            self._wait_stopping(scan_id, timeout=180.0)
            if scan_id in self.running_ids():
                self._log("scan #%d 강제 건너뛰기 실패: 스캔이 멈추지 않았습니다" % scan_id)
                return
            if rec.get("user_stop"):
                self._log("scan #%d 강제 건너뛰기 취소: 그 사이 사용자가 스캔을 멈췄습니다" % scan_id)
                return
            mc = dbmod.connect(mgrmod.manager_db_path(self.data_dir))
            try:
                row = mgrmod.get_scan(mc, scan_id)
                if row is None or row["status"] != "paused":
                    return                      # 그 사이 끝났거나 지워짐 — 할 일 없음
                try:
                    rules = [r for r in json.loads(dict(row).get("opt_exclude") or "[]") if isinstance(r, str)]
                except (TypeError, ValueError):
                    rules = []
                rule = exclmod.literal_path_rule(path)      # 이름에 * ? [ 가 있어도 정확히 그 경로만
                if not direct and rule not in rules:
                    if len(rules) >= exclmod.MAX_RULES + SKIP_RULES_MAX:
                        # 규칙을 더 넣을 수 없다 — 그대로 재개하면 같은 폴더에서 또 멈춘다. 멈춘 채 두고 알린다.
                        mgrmod.update_scan(mc, scan_id, error="건너뛸 폴더를 제외 규칙에 더 넣을 수 없어 멈췄습니다(규칙 수 상한). "
                                                              "스캔을 새로 시작하며 제외 규칙을 정리하세요.")
                        mc.commit()
                        self._log("scan #%d 강제 건너뛰기 실패: 제외 규칙 수 상한" % scan_id)
                        return
                    rules.append(rule)
                sk = mgrmod._json_list(dict(row).get("skipped"))
                if (path, bool(direct)) not in [(x.get("path"), bool(x.get("direct"))) for x in sk]:
                    sk.append({"path": path, "reason": reason, "direct": bool(direct), "forced": True, "at": time.time()})
                # ASCII 로 저장(비 UTF-8 이름의 대리 문자가 DB 저장을 막지 않게 — 실패하면 스캔이 멈춘 채 남았다)
                mgrmod.update_scan(mc, scan_id, opt_exclude=json.dumps(rules), skipped=json.dumps(sk))
                mc.commit()
            finally:
                mc.close()
            res = self.resume_scan(scan_id)
            if res.get("ok") and ar is not None:
                with self._lock:
                    self._auto_restart[scan_id] = ar
                self._save_auto_restart()
            self._log("scan #%d 강제 건너뛰기 뒤 재개: %s" % (scan_id, "성공" if res.get("ok") else res.get("reason")))
        except Exception as exc:  # noqa: BLE001
            self._log("scan #%d 강제 건너뛰기 오류: %s" % (scan_id, exc))
        finally:
            rec["forcing"] = False              # 실패해 스캔이 그대로 돌고 있어도 다음 요청을 받을 수 있게

    def running_ids(self) -> list:
        with self._lock:
            return sorted(self._scans.keys())

    def auto_restart_ids(self) -> list:
        """완료 후 자동 재시작(반복)이 켜진 채 도는 스캔 id 목록."""
        with self._lock:
            return sorted(self._auto_restart.keys())

    def running_paths(self) -> set:
        with self._lock:
            return {rec.get("path") for rec in self._scans.values()}

    # ----- 예약 스캔 스케줄러 -----
    def start_scheduler(self) -> None:
        self._sched_stop = threading.Event()
        self._sched_thread = threading.Thread(
            target=self._scheduler_loop, name="scheduler", daemon=True)
        self._sched_thread.start()

    def _scheduler_loop(self) -> None:
        while not self._sched_stop.wait(20):
            try:
                self._check_schedules()
            except Exception:
                pass
            try:
                self._check_pause_watch(time.time())
            except Exception:
                pass
            try:
                self._check_weekly_report(time.time())   # 주간 사용량 보고(2.24.0)
            except Exception:
                pass

    def _check_schedules(self) -> None:
        schedules = self.settings.get("schedules", [])
        if not schedules:
            return
        now = time.time()
        running = set(self.running_ids())
        running_paths = self.running_paths()
        changed = False
        for sc in schedules:
            # 예약 하나의 오류(잘못된 값·일시적 I/O)가 같은 틱의 나머지 예약까지 멈추지 않게 항목별로 감싼다.
            try:
                # 경로 목록(순차 스캔). 구버전 호환: paths 없으면 [path].
                paths = sc.get("paths") or ([sc["path"]] if sc.get("path") else [])
                if not paths:
                    continue
                csid = sc.get("chain_scan_id")
                # (1) 진행 중인 체인: 현재 단계가 끝났으면 다음 경로로 넘어간다(A 끝나면 B…).
                if csid:
                    if csid in running:
                        continue                       # 현재 단계 아직 진행 중 → 대기
                    if self._scan_status(csid) == "paused":
                        row = self._scan_row(csid) or {}
                        # 비정상 종료(kill -9·OOM·정전) 뒤 재기동 정리로 멈춘 것(paused_by='orphan')만 이어서 재개한다
                        # — 같은 스캔을 이어 가므로 새 스캔이 쌓이지 않는다. 반복 실패(예: 스캔 자체가 OOM)면 3회까지.
                        # 사용자·디스크 가드로 멈춘 것은 기다린다(1.99.40 은 다음 차례마다 새 주기를 시작해, 가드에
                        # 다시 걸린 일시정지 스캔과 DB 가 주기마다 쌓였다).
                        if row.get("paused_by") == "orphan":
                            tries = int(sc.get("chain_resumes", 0) or 0)
                            if tries < self._CHAIN_RESUME_MAX:
                                sc["chain_resumes"] = tries + 1
                                changed = True
                                res = self.resume_scan(int(csid))
                                self._log("예약: 비정상 종료로 멈춘 체인 scan #%s 이어서 재개(%d/%d): %s" % (
                                    csid, tries + 1, self._CHAIN_RESUME_MAX,
                                    "재개됨" if res.get("ok") else res.get("reason")))
                                if res.get("ok"):
                                    running.add(csid)
                        continue
                    nxt = int(sc.get("chain_i", 0) or 0) + 1
                    # 다음 경로를 시작한다. 시작할 수 없는 경로(비었음·마운트 빠짐·실행 중)는 기록을 남기고 건너뛰어
                    # 그다음 경로로 — 예전엔 거기서 체인이 끝나 뒤 경로들이 이번 주기 내내 스캔되지 않았고 기록도 없었다.
                    sc["chain_scan_id"] = None
                    sc["chain_i"] = 0                   # 시작한 경로가 없으면 체인 완료
                    for idx in range(nxt, len(paths)):
                        sid2 = self._chain_start(sc, paths[idx], running, running_paths)
                        if sid2 is not None:
                            sc["chain_scan_id"] = sid2
                            sc["chain_i"] = idx
                            self._mark_chain_skip(sc, paths[idx], False)
                            break
                        self._mark_chain_skip(sc, paths[idx], True)
                        self._log("예약: 체인 %d/%d 경로를 시작하지 못해 건너뜀(비었음·마운트·실행 중 등): %s"
                                  % (idx + 1, len(paths), paths[idx]))
                    sc["chain_resumes"] = 0
                    changed = True
                    continue
                # (2) 진행 중 체인 없음: 활성 + 차례면 첫 경로부터 체인 시작.
                if not sc.get("enabled", True):
                    continue
                if not setmod.schedule_due(sc, now):
                    continue
                sid = self._chain_start(sc, paths[0], running, running_paths)
                if sid is None:
                    if self._mark_chain_skip(sc, paths[0], True):
                        changed = True
                if sid is not None:
                    self._mark_chain_skip(sc, paths[0], False)
                    sc["chain_i"] = 0
                    sc["chain_scan_id"] = sid
                    sc["chain_resumes"] = 0
                    sc["last_run"] = now
                    changed = True
            except Exception as exc:  # noqa: BLE001
                self._log("예약 처리 오류(건너뜀) %s: %s" % ((sc.get("paths") or [sc.get("path")])[:1], exc))

        if changed:
            # last_run / 체인 진행 상태를 settings.json 에 반영.
            # start_scan 이 틱 도중 self.settings 를 새 dict 로 교체(last_scan 저장)하므로, 위에서 갱신한
            # sc 는 옛 객체다 — 런타임 필드를 '최신' 설정의 같은 위치 예약에 옮겨 담아 저장한다.
            with self._settings_lock:      # 읽기 ~ 저장을 한 번에(2.19.0 — 그 사이 화면 저장을 되돌리지 않게)
                merged = dict(self.settings)
                cur = [dict(x) for x in (merged.get("schedules") or [])]
                if len(cur) == len(schedules):
                    for dst, src in zip(cur, schedules):
                        for k in self._SCHED_RUNTIME_KEYS:
                            dst[k] = src.get(k)
                    merged["schedules"] = cur
                # (틱 도중 예약 목록 자체가 바뀌었으면(드묾) 사용자 편집을 우선 — 런타임 필드는 버린다)
                self._save_settings(merged)

    @staticmethod
    def _mark_chain_skip(sc, path, skipped: bool) -> bool:
        """예약 경로를 '시작 못 해 건너뜀'으로 표시/해제한다(화면이 보여 줄 수 있게 — 예전엔 로그 설정이 없으면
        흔적이 전혀 없었다, 2026-11 사용 흐름 점검). 바뀌었으면 True."""
        cur = sc.get("chain_skipped") if isinstance(sc.get("chain_skipped"), dict) else {}
        if skipped:
            if path in cur:
                return False         # 이미 표시(매 틱 다시 저장하지 않게 처음 시각 유지)
            cur = dict(cur, **{path: time.time()})
        else:
            if path not in cur:
                return False
            cur = {k: v for k, v in cur.items() if k != path}
        sc["chain_skipped"] = cur
        return True

    def _chain_start(self, sc, path, running, running_paths):
        """예약 체인의 한 단계를 시작한다. 성공 시 scan_id, 실패 시 None."""
        if path in running_paths:
            return None
        # 예약은 관리자가 미리 지정한 경로라 '지정 경로 밖'이어도 컨펌 없이 진행
        ok, _ = self.scan_path_check(path, confirm_outside=True)
        if not ok:
            return None
        res = self.start_scan(path, backend=sc.get("backend"),
                              size_mode=sc.get("size_mode"),
                              one_file_system=sc.get("one_file_system"),
                              confirm_outside=True)
        if not res.get("ok"):
            return None
        sid = res.get("scan_id")
        running_paths.add(path)             # 같은 틱에서 중복 시작 방지
        if sid is not None:
            running.add(sid)
        return sid

    def _merge_sched_runtime(self, incoming: list) -> list:
        """화면이 보낸 예약 목록에 서버가 관리하는 런타임 필드(마지막 실행·체인 진행)를 현재 값으로 덮는다.

        화면은 불러온 시점의 값을 그대로 돌려보내므로, 그 사이 예약이 돌았으면 옛 last_run/chain_i 로
        되돌아가 같은 예약이 다시 돌거나 순차 체인이 처음부터 다시 시작됐다(2026-11 리뷰).
        같은 예약 판별(예약에 id 가 없어 3단계로 짝짓는다 — 29회차 점검: 경로만으로 짝지어, 같은 경로의 다른 예약을
        지우면 남은 예약이 지운 예약의 마지막 실행을 물려받아 오늘 실행을 건너뛰었고, 경로만 하나 더한 예약은 바로 다시 돌았다):
          ① 경로+주기 설정이 모두 같은 것 ② 경로가 같은 것(주기만 고친 예약) ③ 주기 설정이 같은 것(경로만 고친 예약 —
          마지막 실행·기준 시각만 잇고 체인 진행은 처음부터)."""
        def _paths(sc):
            ps = sc.get("paths") if isinstance(sc.get("paths"), list) else [sc.get("path")]
            return tuple(os.path.abspath(str(p)) for p in ps if str(p or "").strip())

        _skip = set(self._SCHED_RUNTIME_KEYS) | {"anchor", "enabled", "paths", "path"}

        def _cfg(sc):
            return json.dumps({k: v for k, v in sc.items() if k not in _skip}, sort_keys=True, default=str)
        cur_list = [c for c in (self.settings.get("schedules") or []) if isinstance(c, dict)]
        used = set()
        inc = [dict(sc) if isinstance(sc, dict) else sc for sc in incoming]
        pair: dict = {}
        for stage in (lambda a, b: _paths(a) == _paths(b) and _cfg(a) == _cfg(b),
                      lambda a, b: _paths(a) == _paths(b),
                      lambda a, b: _cfg(a) == _cfg(b)):
            for n, sc in enumerate(inc):
                if not isinstance(sc, dict) or n in pair:
                    continue
                for m, cur in enumerate(cur_list):
                    if m not in used and stage(sc, cur):
                        pair[n] = m
                        used.add(m)
                        break
        out = []
        for n, sc in enumerate(inc):
            if isinstance(sc, dict):
                if n in pair:
                    cur = cur_list[pair[n]]
                    same_paths = _paths(sc) == _paths(cur)
                    for k in self._SCHED_RUNTIME_KEYS:
                        if k == "last_run" or same_paths:
                            sc[k] = cur.get(k)
                        else:
                            sc.pop(k, None)   # 경로 목록이 바뀌면 체인 진행은 처음부터
                    if cur.get("anchor"):
                        sc["anchor"] = cur.get("anchor")
                else:                      # 새 예약 — 진행 상태는 처음부터
                    for k in self._SCHED_RUNTIME_KEYS:
                        sc.pop(k, None)
            out.append(sc)
        return out

    # 예약의 런타임 필드(서버가 관리) — 설정 저장·틱 병합에서 같은 목록을 쓴다(단일 소스)
    _SCHED_RUNTIME_KEYS = ("last_run", "chain_i", "chain_scan_id", "chain_resumes", "chain_skipped")
    _CHAIN_RESUME_MAX = 3

    def _scan_row(self, scan_id):
        """매니저 DB 의 스캔 행(dict) — 없거나 읽기 실패면 None."""
        try:
            mc = dbmod.connect(mgrmod.manager_db_path(self.data_dir))
            try:
                row = mgrmod.get_scan(mc, scan_id)
            finally:
                mc.close()
            return dict(row) if row else None
        except Exception:  # noqa: BLE001
            return None

    def _scan_status(self, scan_id):
        """매니저 DB 에서 스캔 상태 문자열을 읽는다(없으면 None)."""
        row = self._scan_row(scan_id)
        return row.get("status") if row else None

    def stop_all(self):
        sched_stop = getattr(self, "_sched_stop", None)
        if sched_stop is not None:
            sched_stop.set()
        with self._lock:
            recs = list(self._scans.values())
        for rec in recs:
            rec["user_stop"] = True         # 종료 중 — 진행 중이던 강제 건너뛰기가 스캔을 다시 띄우지 않는다
            rec["stop"].set()
        try:
            self.findsave.stop_all(5.0)     # 서버에 저장하던 파일은 임시 파일을 지우고 멈춘다(다시 켠 뒤 사람이 다시 한다)
            self.finddry.stop_all(5.0)
            self.contentcheck.stop_all(5.0)  # 내용 점검은 그때까지의 수를 남기고 멈춘다
            findextmod.stop_all(5.0)        # 확장자별 합을 세던 작업(센 단위까지는 남아 있다 — 다시 켠 뒤 이어 센다)
            self.finddel.shutdown()         # 파일을 지우는 중이면 묶음을 끝내고 멈춘다(다시 켠 뒤 사람이 이어 한다)
        except Exception:  # noqa: BLE001
            pass


def _security_headers(h) -> None:
    """모든 응답에 붙이는 보안 헤더(엣지·포탈 공통) — 다른 사이트가 화면을 iframe 에 넣어 버튼을 누르게 하는
    클릭재킹과, 브라우저가 응답 형식을 추측(MIME 스니핑)하는 것을 막는다(27회차 보안 점검)."""
    h.send_header("X-Content-Type-Options", "nosniff")
    h.send_header("X-Frame-Options", "DENY")
    h.send_header("Content-Security-Policy", "frame-ancestors 'none'")
    h.send_header("Referrer-Policy", "same-origin")


_TOKEN_LIMIT = authmod.FailLimiter(max_fails=10, lockout=60.0)   # api_token 추측 방지(IP별, 36회차)


class DashboardHandler(BaseHTTPRequestHandler):
    # 연결 소켓 시간 제한(초) — 없으면 아무것도 안 보내는 연결 하나가 스레드·fd 를 끝없이 잡았다(20회차 점검: 400개 연결
    # → 스레드 404개가 65초 넘게 유지). 계산 시간에는 걸리지 않고, 받기/보내기가 이만큼 멈출 때만 연결을 끊는다.
    timeout = 120

    def setup(self):
        super().setup()
        self.wfile = _ChunkedWriter(self.wfile)   # 큰 응답도 조각마다 시간 제한(전체가 아니라)

    def end_headers(self):
        _security_headers(self)
        super().end_headers()
    data_dir = ""  # 서버 생성 시 클래스 속성으로 주입(manager.db + scans/ 의 상위 폴더)
    controller = None  # ScanController (웹에서 스캔 시작/중지)

    # 표준 로깅을 조용히(대시보드 폴링이 잦아 콘솔이 시끄러워짐)
    def log_message(self, fmt, *args):  # noqa: D401
        pass

    # 느린 요청만 기록 — 어떤 폴링/조회가 스캔(집계)과 DB·GIL 을 다투는지 실측용.
    # 임계 0.3초: 정상 폴링은 수십 ms, 그 이상은 개선 후보(무거운 쿼리)다.
    SLOW_REQ_SEC = 0.3

    def _log_slow(self, method: str, t0: float) -> None:
        elapsed = time.time() - t0
        if elapsed >= self.SLOW_REQ_SEC:
            try:
                # 쿼리의 token=… 값은 가린다 — ?token=<api_token> 으로 부른 느린 요청이 로그에 비밀을 남겼다(21회차 점검)
                _p = re.sub(r"(?i)([?&](?:token|api_token|key|password)=)[^&]*", r"\1***", self.path or "")
                sys.stderr.write("[http] 느린 요청 %.0fms %s %s\n"
                                 % (elapsed * 1000, method, _p))
                sys.stderr.flush()
            except Exception:
                pass

    def do_GET(self) -> None:  # noqa: N802
        t0 = time.time()
        try:
            self._do_GET()
        finally:
            self._log_slow("GET", t0)

    def do_POST(self) -> None:  # noqa: N802
        t0 = time.time()
        self._audit_pending = None
        self._audit_target = ""
        try:
            self._do_POST()
        finally:
            pend, self._audit_pending = self._audit_pending, None
            if pend:                       # JSON 이 아닌 응답(파일 등)으로 끝난 작업
                self._audit(pend, True)
            self._log_slow("POST", t0)

    def _send_json(self, payload: dict, status: int = 200) -> None:
        pend = getattr(self, "_audit_pending", None)
        if pend:
            self._audit_pending = None
            if not (status == 404 and isinstance(payload, dict)
                    and payload.get("reason") == "unknown_endpoint"):
                ok = status < 400 and not (isinstance(payload, dict) and payload.get("ok") is False)
                why = "" if ok else str((payload or {}).get("reason") or (payload or {}).get("error") or status)
                tgt = getattr(self, "_audit_target", "") or ""
                if isinstance(payload, dict) and payload.get("scan_id") is not None and "scan_id=" not in tgt:
                    tgt = (tgt + " " if tgt else "") + "scan_id=%s" % payload.get("scan_id")
                self._audit(pend, ok, " · ".join(x for x in (tgt, why) if x))
        body = _json_bytes(payload)
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
        except OSError:
            # 브라우저가 응답 도중 연결을 끊음(잦은 폴링·새로고침·페이지 이동).
            # BrokenPipe/ConnectionReset 등은 정상 동작이므로 조용히 무시한다.
            pass

    def _send_html(self, path: str) -> None:
        try:
            with open(path, "rb") as fh:
                body = fh.read()
        except OSError:
            self.send_error(404, "dashboard.html not found")
            return
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except OSError:
            pass  # 클라이언트 연결 끊김 — 무시

    def _send_metrics(self) -> None:
        """Prometheus 텍스트 포맷(/metrics) — 루트별 최신 스캔 지표 + 서버 정보."""
        def esc(v):
            return str(v).replace("\\", r"\\").replace('"', r'\"').replace("\n", r"\n")

        lines = [
            "# HELP isilon_usage_info 앱 정보(버전 라벨)",
            "# TYPE isilon_usage_info gauge",
            'isilon_usage_info{version="%s"} 1' % esc(__version__),
        ]
        try:
            mconn = dbmod.connect(mgrmod.manager_db_path(self.data_dir))
            try:
                now = time.time()
                seen = set()
                metr = {
                    "scanned_bytes": [], "total_files": [], "running": [],
                    "heartbeat_age_seconds": [], "fs_total_bytes": [],
                    "fs_used_bytes": [], "fs_free_bytes": [],
                }
                metr["progress_scanned_bytes"] = []
                metr["progress_files"] = []
                # 대시보드와 같은 집계(overall_capacity) — 예전엔 최근 200개 스캔만 봐 오래된 루트가 빠졌고, 다시 스캔하는
                # 동안 진행 값(0 부터)을 내보내 그래프·경보가 0 으로 떨어졌다(37회차 점검). 용량은 마지막 완료 스캔 값.
                for s in mgrmod.overall_capacity(mconn)["roots"]:
                    root = s["root_path"]
                    if root in seen:
                        continue
                    seen.add(root)
                    lbl = '{root="%s"}' % esc(root)
                    running = 1 if s["status"] in ("discovering", "sizing") else 0
                    metr["scanned_bytes"].append((lbl, int(s.get("capacity_bytes") or 0)))
                    metr["total_files"].append((lbl, int(s.get("capacity_files") or 0)))
                    metr["progress_scanned_bytes"].append((lbl, int(s.get("scanned_bytes") or 0)))
                    metr["progress_files"].append((lbl, int(s.get("total_files") or 0)))
                    metr["running"].append((lbl, running))
                    if s.get("updated_at"):
                        metr["heartbeat_age_seconds"].append(
                            (lbl, max(0, int(now - s["updated_at"]))))
                    metr["fs_total_bytes"].append((lbl, int(s["fs_total_bytes"] or 0)))
                    metr["fs_used_bytes"].append((lbl, int(s["fs_used_bytes"] or 0)))
                    metr["fs_free_bytes"].append((lbl, int(s["fs_free_bytes"] or 0)))
                helps = {
                    "scanned_bytes": "루트별 용량(바이트, 마지막 완료 스캔 — 대시보드와 같은 값)",
                    "total_files": "루트별 파일 수(마지막 완료 스캔)",
                    "progress_scanned_bytes": "루트별 최신 스캔의 진행 중 조사 용량(바이트)",
                    "progress_files": "루트별 최신 스캔의 진행 중 파일 수",
                    "running": "스캔 진행 중 여부(1=진행)",
                    "heartbeat_age_seconds": "마지막 진행 갱신 경과(초)",
                    "fs_total_bytes": "대상 FS 전체 크기",
                    "fs_used_bytes": "대상 FS 사용량",
                    "fs_free_bytes": "대상 FS 여유",
                }
                for name, rows in metr.items():
                    full = "isilon_usage_root_" + name
                    lines.append("# HELP %s %s" % (full, helps[name]))
                    lines.append("# TYPE %s gauge" % full)
                    for lbl, val in rows:
                        lines.append("%s%s %d" % (full, lbl, val))
            finally:
                mconn.close()
        except Exception:
            pass
        body = ("\n".join(lines) + "\n").encode("utf-8")
        try:
            self.send_response(200)
            self.send_header("Content-Type",
                             "text/plain; version=0.0.4; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except OSError:
            pass

    def _query_int_or(self, qs: dict, key: str, default: int):
        """정수 쿼리 값, 없거나 잘못되면 default. 0 도 유효한 값으로 받는다(`or default` 는 0 을 기본값으로 바꿨다 —
        coldplan days=0 이 365 로, dups min_size=0 이 4096 으로)."""
        v = self._query_int(qs, key)
        return default if v is None else v

    def _query_int(self, qs: dict, key: str):
        # SQLite 정수 범위(±2^63) 밖이면 바인딩에서 OverflowError(→500) — 없는 값으로 취급(2026-11 리뷰)
        if key in qs and qs[key]:
            try:
                v = int(qs[key][0])
            except (ValueError, OverflowError):
                return None
            return v if -(2 ** 63) <= v < 2 ** 63 else None
        return None

    def _resolve_scan_db(self, mconn, scan_id, *, analysis: bool = False):
        """scan_id(없으면 기본 스캔)에 해당하는 per-run DB 경로와 manager 행을 반환.

        analysis=True(폴더 트리·상위 폴더·리포트·검색·오류·내보내기): 진행 중 스캔에 '지금까지 결과' 스냅샷이 있으면
        그 복사본을 읽는다(스캔은 멈추지 않음, 값은 하한값). 진행 표시(status)는 늘 원본 — 한 곳에서만 고른다."""
        if scan_id is None:
            scan_id = mgrmod.pick_default_scan(mconn)
        if scan_id is None:
            return None, None
        row = mgrmod.get_scan(mconn, scan_id)
        if row is None:
            return None, None
        self._last_scan_row = row        # 'no such table' 판단용(진행 중 스캔만 '초기화 중')
        if analysis and self.controller is not None:
            snap = self.controller.live_snapshot_db(row)
            if snap:
                row = dict(row, db_path=snap, live_snapshot=True)
        return int(row["id"]), row

    def _ask_llm_cfg(self) -> dict:
        """설정에서 로컬 LLM(선택) 구성을 모은다. enabled=False 면 규칙 기반만."""
        s = self._current_settings()
        return {
            "enabled": bool(s.get("ask_llm_enabled")),
            "endpoint": (s.get("ask_llm_endpoint") or "").strip(),
            "model": (s.get("ask_llm_model") or "").strip(),
            "key": (s.get("ask_llm_key") or "").strip(),
            "timeout": float(s.get("ask_llm_timeout") or 20),
        }

    def _gather_ask_data(self, mconn, scan_id) -> dict:
        """질의응답 엔진에 줄 공통 데이터(overall + 선택 스캔 상세)를 모은다."""
        overall = mgrmod.overall_capacity(mconn)
        for r in overall.get("roots", []):
            host = r.get("hostname")
            r["label"] = (host + ":" + r["root_path"]) if host else r["root_path"]
        data = {"scope": "edge", "overall": overall, "detail": None}
        # 분석 화면과 같은 DB(진행 중 스냅샷 포함) — 예전엔 원본을 읽어 스냅샷이 있는데도 '0 B' 로 답했다(24회차 점검)
        scan_id, row = self._resolve_scan_db(mconn, scan_id, analysis=True)
        if row is None or not os.path.exists(row["db_path"]):
            return data
        if str(dict(row).get("backend") or "") == "pscan":
            data["detail_note"] = "pscan"     # 빠른 스캔은 분포·Top 파일을 기록하지 않는다(31회차 점검: '완료되면 채워집니다'로 안내)
        pconn = dbmod.connect(row["db_path"])
        try:
            rid = dbmod.latest_run_id(pconn)
            if rid is None:
                return data
            owners = dbmod.get_scan_stats(pconn, rid, "owner", limit=50)
            for o in owners:
                o["name"] = _uid_name(o["key"])
            topf = dbmod.get_top_files(pconn, rid, limit=30)
            for f in topf:
                f["owner"] = _uid_name(f.get("uid"))
            topdirs = list_top_dirs(pconn, rid, sort="size", order="desc", limit=20).get("rows", [])
            data["detail"] = {
                "scan_id": scan_id, "root_path": row["root_path"],
                "age": dbmod.get_scan_stats(pconn, rid, "age"),
                "atime_age": dbmod.get_scan_stats(pconn, rid, "atime_age"),
                "owners": owners,
                "extensions": dbmod.get_scan_stats(pconn, rid, "ext", limit=50),
                "sizes": dbmod.get_scan_stats(pconn, rid, "size"),
                "top_files": topf,
                "topdirs": [{"path": d.get("path"), "bytes": d.get("total_bytes"),
                             "files": d.get("total_files")} for d in topdirs],
                "forecast": forecast_capacity(mconn, row),
            }
        except sqlite3.OperationalError:
            pass        # 초기화 전 레이스 — 상세 없이 공통만
        finally:
            pconn.close()
        return data

    def _current_settings(self) -> dict:
        if self.controller is not None:
            return self.controller.settings
        return setmod.load(self.data_dir)

    def _authorized(self, qs: dict) -> bool:
        """api_token 이 설정돼 있으면 X-Auth-Token 헤더(또는 ?token=)를 검증한다.

        토큰이 비어 있으면(미설정) 공개로 간주한다(기존 동작 유지).
        """
        tok = (self._current_settings().get("api_token") or "").strip()
        if not tok:
            return True
        given = self.headers.get("X-Auth-Token") or (qs.get("token", [""])[0] or "")
        # 접속 IP별 연속 실패 잠금 — 횟수 제한 없이 토큰을 추측할 수 있었다(36회차 보안 점검).
        # 빈 토큰(토큰 없이 연 화면)은 추측이 아니므로 실패로 세지 않는다.
        ip = self.client_address[0] if self.client_address else ""
        self._auth_wait = _TOKEN_LIMIT.blocked(ip)
        if self._auth_wait:
            return False
        # 바이트로 상수시간 비교 — 비-ASCII 토큰이 와도 compare_digest 가 TypeError(→500) 나지 않게.
        ok = hmac.compare_digest(str(given).encode("utf-8", "ignore"),
                                 str(tok).encode("utf-8", "ignore"))
        if ok:
            _TOKEN_LIMIT.succeeded(ip)
        elif given:
            _TOKEN_LIMIT.failed(ip)
        return ok

    def _send_unauthorized(self) -> None:
        """토큰 인증 실패 응답 — 잠긴 IP 면 맞는 토큰도 거절되므로 401 '토큰 확인' 대신 429 와 남은 초를 알린다(37회차 점검)."""
        wait = int(getattr(self, "_auth_wait", 0) or 0)
        if wait:
            self._send_json({"ok": False, "reason": "토큰 인증 실패가 반복돼 이 주소를 잠시 잠갔습니다(%d초 후 다시 시도)" % wait,
                             "locked": True, "retry_after": wait}, status=429)
        else:
            self._send_json({"ok": False, "reason": "unauthorized"}, status=401)

    def _do_GET(self) -> None:
        self._last_scan_row = None
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)
        if _has_nul(qs):                   # 경로 인자의 NUL → os 호출 ValueError(500) 대신 400
            self._send_json({"ok": False, "reason": "요청에 NUL 문자가 있습니다"}, status=400)
            return

        if path in ("/", "/index.html"):
            self._send_html(DASHBOARD_HTML)
            return

        if path == "/theme.css":   # 공통 화면 테마(단일 소스, 대시보드·포탈 공유)
            try:
                with open(os.path.join(HERE, "theme.css"), "rb") as fh:
                    body = fh.read()
                self.send_response(200)
                self.send_header("Content-Type", "text/css; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except OSError:
                self.send_error(404, "theme.css not found")
            return

        if path in pkgfiles.STATIC:   # 화면 글꼴(패키지에 실린 파일만 — 목록 밖 주소는 내려주지 않는다)
            hit = pkgfiles.static_file(path)
            if hit is None:
                self.send_error(404, "not found")
                return
            body, ctype = hit
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", pkgfiles.STATIC_CACHE)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if path == "/i18n.js":     # 영어 토글 런타임+사전(단일 소스, 대시보드·포탈 공유)
            try:
                with open(os.path.join(HERE, "i18n_en.js"), "rb") as fh:
                    body = fh.read()
                self.send_response(200)
                self.send_header("Content-Type", "application/javascript; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except OSError:
                self.send_error(404, "i18n.js not found")
            return

        if path == "/metrics":
            self._send_metrics()
            return

        if not path.startswith("/api/"):
            self.send_error(404, "not found")
            return

        mconn = dbmod.connect(mgrmod.manager_db_path(self.data_dir))
        try:
            if path == "/api/scans":
                ctrl = self.controller
                overall = overall_live(mconn, self.data_dir, ctrl.finddel if ctrl else None,
                                       ctrl.contentcheck if ctrl else None, ctrl.mountspeed if ctrl else None)
                _scans_with_partial(overall["roots"], ctrl, key="scan_id")
                self._send_json({
                    "ok": True,
                    "version": __version__,
                    "server_time": time.time(),   # 화면이 서버 시계 기준으로 경과를 계산(브라우저 시계와 다를 때)
                    "overall": overall,
                    "scans": _scans_with_partial(_slim_scan_rows(mgrmod.list_scans(mconn)), ctrl),
                    "running": ctrl.running_ids() if ctrl else [],
                    "auto_restart": ctrl.auto_restart_ids() if ctrl else [],
                    "mount_bases": ctrl.mount_bases if ctrl else [],
                    "can_scan": ctrl is not None,
                    "have_psutil": monmod.have_psutil(),
                    "op_required": bool(ctrl and ctrl.op_required()),
                    **(ctrl.op_temp_info() if ctrl else {"op_temp": False, "op_info_path": ""}),
                    "show_update_popup": bool(ctrl and ctrl.settings.get("show_update_popup")),
                })
                return

            # 파일 찾기 결과(읽기 — 스캔 대상에는 쓰지 않는다) — 요약·폴더별 묶음·목록·확장자별·내려받기.
            # 확장자별(/api/find/ext)은 2.11.0 까지 만든 목록이면 뒤에서 그 목록을 한 번 읽어 세고, 결과를 목록 폴더의 곁 파일
            # (ext.jsonl — 이 프로그램이 만든 목록 폴더 안, 목록마다 한 번)에 남긴다. 로그인 없이도 시작된다(읽기 화면의 일부).
            if path.startswith("/api/find/"):
                self._find_api(mconn, path, qs)
                return

            if path.startswith("/api/check/"):    # 내용 점검(2.14.0) 읽기 — 상태·기록·결과·의심 파일 목록·내려받기
                self._check_api(path, qs)
                return

            if path == "/api/mountspeed" or path.startswith("/api/mountspeed/"):   # 마운트 속도(2.21.0) 읽기
                self._mspeed_api(path, qs)
                return

            if path == "/api/mountstats":   # 고른 스캔의 분산 마운트별 처리량(없으면 null)
                _sid = self._query_int(qs, "scan")
                _row = mgrmod.get_scan(mconn, _sid) if _sid is not None else None
                self._send_json({"ok": True, "scan_id": _sid,
                                 "mount_stats": mgrmod._json_obj(dict(_row).get("mount_stats")) if _row is not None else None})
                return

            if path == "/api/mounts":
                self._send_json({
                    "ok": True,
                    "mounts": list_mounts(),
                    "mount_bases": self.controller.mount_bases if self.controller else [],
                })
                return

            if path == "/api/isilon":
                if self.controller is None:
                    self._send_json({"ok": False, "configured": False,
                                     "reason": "이 서버는 웹 스캔/설정이 비활성입니다."})
                else:
                    self._send_json(self.controller.isilon_status(
                        force=(qs.get("force", ["0"])[0] == "1")))
                return

            if path == "/api/storage":
                arrays = (self.controller.storage_status(force=(qs.get("force", ["0"])[0] == "1"))
                          if self.controller else [])
                self._send_json({"ok": True, "arrays": arrays})
                return

            if path == "/api/recommend-workers":
                # 서버 사양(CPU/메모리)을 보고 권장 동시 스캔 스레드 수를 계산.
                specs = monmod.system_specs()
                backend = (self._current_settings() or {}).get("default_backend", "native")
                rec = monmod.recommend_workers(specs, backend=backend)
                rec["ok"] = True
                self._send_json(rec)
                return

            if path == "/api/benchmark-workers/status":
                # 진행 중/완료된 시범 탐색의 단계별 결과 스냅샷(폴링용)
                self._send_json(self.controller.benchmark_status()
                                if self.controller else
                                {"ok": True, "running": False, "results": []})
                return

            if path == "/api/autotune/status":
                # 진행 중/완료된 오토튜닝 스냅샷(첫 화면 실시간 표시용 폴링)
                self._send_json(self.controller.autotune_status()
                                if self.controller else
                                {"ok": True, "running": False, "results": []})
                return

            if path == "/api/upgrade/status":
                # 인터넷 자동 업그레이드 상태(현재/최신 버전·확인시각·로그 — 상세 표시용)
                self._send_json(self.controller.upgrade_status()
                                if self.controller else {"ok": False})
                return

            if path == "/api/gentest/status":
                self._send_json(self.controller.gentest_status()
                                if self.controller else
                                {"ok": True, "running": False, "done": False})
                return

            if path == "/api/analyze/status":
                self._send_json(self.controller.analyze_status()
                                if self.controller else
                                {"ok": True, "running": False, "done": False, "result": None})
                return

            if path == "/api/systune":
                if not self.controller:
                    self._send_json({"ok": False, "error": "웹 스캔 비활성(점검 불가)."})
                    return
                self._send_json(self.controller.systune_check(
                    scan_root=qs.get("path", [None])[0]))
                return

            if path == "/api/scan/partial-aggregate/status":
                self._send_json(self.controller.partial_aggregate_status(self._query_int(qs, "scan"))
                                if self.controller else {"ok": False, "reason": "웹 스캔 비활성"})
                return

            if path == "/api/scan/dist":               # 진행 중 빠른 병렬 스캔의 하위 폴더별 작업 분배(2.4.0)
                self._send_json(self.controller.scan_dist(self._query_int(qs, "scan"))
                                if self.controller else {"ok": False, "reason": "웹 스캔 비활성"})
                return

            if path == "/api/scan/live-snapshot":      # 진행 중 스캔 스냅샷 상태(만드는 중·만든 시각)
                self._send_json(dict({"ok": True}, **self.controller.live_snapshot_info(self._query_int(qs, "scan")))
                                if self.controller else {"ok": False, "reason": "웹 스캔 비활성"})
                return

            if path == "/api/troubleshoot/history":
                self._send_json(self.controller.troubleshoot_history(
                    limit=self._query_int(qs, "limit") or 200)   # 잘못된 limit 값에도 500 안 나게 안전 파싱
                    if self.controller else {"ok": True, "events": []})
                return

            if path == "/api/troubleshoot/samples":
                if not self.controller:
                    self._send_json({"ok": True, "samples": []})
                    return
                try:
                    secs = int(qs.get("seconds", ["86400"])[0])
                    mx = int(qs.get("max", ["600"])[0])
                except (TypeError, ValueError, OverflowError):
                    secs, mx = 86400, 600
                self._send_json(self.controller.rate_samples(
                    seconds=max(5, min(86400, secs)), max_points=max(10, min(2000, mx))))
                return

            if path == "/api/troubleshoot/throughput":
                if not self.controller:
                    self._send_json({"ok": True, "buckets": []})
                    return
                try:
                    bk = int(qs.get("bucket", ["60"])[0])
                    mx = int(qs.get("max", ["60"])[0])
                except (TypeError, ValueError, OverflowError):
                    bk, mx = 60, 60
                self._send_json(self.controller.throughput(
                    bucket_sec=max(60, min(3600, bk)), max_buckets=max(2, min(200, mx))))
                return

            if path == "/api/troubleshoot":
                if not self.controller:
                    self._send_json({"ok": False, "error": "웹 스캔 비활성(진단 불가)."})
                    return
                try:
                    secs = float(qs.get("sample", ["1.2"])[0])
                except (TypeError, ValueError, OverflowError):
                    secs = 1.2
                self._send_json(self.controller.troubleshoot(
                    sample_sec=max(0.2, min(5.0, secs))))
                return

            if path == "/api/settings":
                self._send_json({
                    "ok": True,
                    "settings": _public_settings(self._current_settings()),
                    "editable": (self.controller is not None
                                 and not self.controller.lock_settings),
                    "locked": bool(self.controller and self.controller.lock_settings),
                    "server": {
                        "version": __version__,
                        "schema_version": SCHEMA_VERSION,
                        "data_dir": os.path.abspath(self.data_dir),
                        "host": getattr(self, "bound_host", None),
                        "port": getattr(self, "bound_port", None),
                        "have_psutil": monmod.have_psutil(),
                        "can_scan": self.controller is not None,
                        # 파일 찾기: 지금 쓰는 저장 폴더와, 설정을 비웠을 때의 기본 폴더(화면 안내용)
                        "find_base": (self.controller.find_base_dir() if self.controller is not None else None),
                        "find_default": os.path.join(os.path.abspath(self.data_dir), "found"),
                        # 찾은 목록을 서버에 저장(2.9.0): 지금 쓰는 내보내기 폴더와, 설정을 비웠을 때의 기본 폴더
                        "find_export_base": (self.controller.find_export_dir() if self.controller is not None else None),
                        "find_export_default": os.path.join(os.path.abspath(self.data_dir), "export"),
                        # 스캔이 끝나면 메일이 가는가(2.7.0) — 새 스캔 폼이 받는 사람 또는 가지 않는 사유를 보인다
                        "notify_done": (self.controller.notify_done_status() if self.controller is not None else None),
                    },
                })
                return

            if path == "/api/changelog":
                text = None
                for cand in (os.path.join(os.path.dirname(HERE), "CHANGELOG.md"),
                             os.path.join(safe_cwd(), "CHANGELOG.md")):
                    try:
                        with open(cand, "r", encoding="utf-8") as fh:
                            text = fh.read()
                        break
                    except OSError:
                        continue
                self._send_json({"ok": True, "version": __version__,
                                 "schema_version": SCHEMA_VERSION, "changelog": text})
                return

            if path == "/api/browse":
                qpath = qs.get("path", [""])[0]
                ctrl = self.controller
                if not qpath and ctrl and ctrl.mount_bases:
                    qpath = ctrl.mount_bases[0]         # 지정 경로(mount_bases)는 처음 여는 '기본 경로'
                # 지정 경로 밖도 비밀번호(2.20.3) · 확인창(2.20.4) 없이 연다(사용자 요청). 예전엔 밖이면 'outside_base' 를
                # 돌려줘 확인을 받고 confirm=1 로 다시 불렀고, 확인 전에는 '위로'가 지정 경로에서 멈췄다 — 이제 그대로 올라간다.
                # (confirm 인자는 예전 화면과 맞추려고 받기만 한다.) 탐색은 디렉터리 이름만 나열한다 — 파일 내용은 읽지 않는다.
                # 제한 시간 안에(2.24.1) — 멈춘 NFS 를 열면 요청이 서버가 돌아올 때까지(실측 250초) 끝나지 않았다.
                _bp = os.path.abspath(qpath or "/")
                _done, _res = mountsmod.timed_call(lambda: browse_dir(qpath), key="browse:" + _bp)
                self._send_json(_res if _done else {"ok": False, "path": _bp, "reason": mountsmod.unresponsive_text(_bp),
                                                    "unresponsive": True})
                return

            if path == "/api/status":
                scan_id, row = self._resolve_scan_db(mconn, self._query_int(qs, "scan"))
                if row is None:
                    self._send_json(dict({"ok": False, "reason": "no_runs",
                                          "have_psutil": monmod.have_psutil()},
                                         **_idle_resources()))
                    return
                scan_meta = dict(row)
                _fi = mgrmod.find_info(scan_meta)      # 찾기 조건·통계 원문(이름이 많으면 수십 KB)은 싣지 않는다 — 수만
                scan_meta.pop("opt_find", None)
                scan_meta.pop("find_stats", None)
                scan_meta["find_total"] = _fi["total"] if _fi is not None else None
                scan_meta["find_only"] = bool(_fi and _fi.get("find_only"))   # 찾기만(2.19.0) — 용량은 세지 않는다
                db_path = scan_meta["db_path"]
                if not os.path.exists(db_path):
                    self._send_json({"ok": False, "reason": "initializing",
                                     "scan_id": scan_id, "scan_meta": scan_meta})
                    return
                pconn = dbmod.connect(db_path)
                try:
                    # top=0: 상위 디렉터리 정렬(거대 DB 에서 느림)은 생략한다.
                    # 대시보드는 /api/topdirs(깊이 필터, 빠름)를 따로 쓰므로 불필요.
                    _pd, _pf = mgrmod.prev_totals(mconn, scan_meta.get("root_path"), scan_id,
                                                  opt_exclude=scan_meta.get("opt_exclude"))
                    payload = build_status(pconn, None, top=0, prev_total_dirs=_pd, prev_total_files=_pf)
                except sqlite3.OperationalError:
                    # per-run DB 파일은 생겼지만 아직 테이블 생성 전(스캔 시작 직후 레이스).
                    # 500 대신 "초기화 중"으로 응답해 다음 폴링에 정상 표시되게 한다.
                    self._send_json({"ok": False, "reason": "initializing",
                                     "scan_id": scan_id, "scan_meta": scan_meta})
                    return
                finally:
                    pconn.close()
                payload["scan_id"] = scan_id
                payload["scan_meta"] = scan_meta
                if self.controller is not None:   # 멈춘 자료 집계(부분 집계) 진행/결과 — 있을 때만
                    _pa = self.controller.partial_aggregate_status(scan_id)
                    if _pa.get("running") or _pa.get("result") is not None:
                        payload["partial_agg"] = _pa
                # DB 디스크 사용량 + 한도 — 'DB 살아있는지' 지표로 요약에 표시
                payload["db_usage"] = _db_disk_usage(db_path)
                _st = self._current_settings() or {}
                payload["db_usage"]["limit_bytes"] = (
                    int(_st.get("db_max_gb", 0) or 0) * (1024 ** 3))
                # 로컬 저장 공간 여유: DB(데이터 폴더) + 로그 파일 위치
                local = {"db": _dir_disk_free(self.data_dir)}
                log_path = str(_st.get("log_path") or "").strip()
                if log_path:
                    log_disk = _dir_disk_free(log_path)
                    # DB 와 같은 파일시스템이면 중복 표시 안 함
                    if (log_disk and local["db"]
                            and log_disk["total_bytes"] == local["db"]["total_bytes"]
                            and log_disk["free_bytes"] == local["db"]["free_bytes"]):
                        log_disk = None
                    local["log"] = log_disk
                payload["local_disk"] = local
                self._send_json(payload)
                return

            if path == "/api/children":
                scan_id, row = self._resolve_scan_db(mconn, self._query_int(qs, "scan"), analysis=True)
                if row is None:
                    self._send_json({"ok": False, "reason": "no_runs"})
                    return
                db_path = row["db_path"]
                if not os.path.exists(db_path):
                    self._send_json({"ok": True, "children": []})
                    return
                pconn = dbmod.connect(db_path)
                try:
                    run_id = dbmod.latest_run_id(pconn)
                    parent_id = self._query_int(qs, "parent")
                    if run_id is None:
                        self._send_json({"ok": True, "children": []})
                    else:
                        self._send_json(list_children(pconn, run_id, parent_id))
                finally:
                    pconn.close()
                return

            if path == "/api/topdirs":
                scan_id, row = self._resolve_scan_db(mconn, self._query_int(qs, "scan"), analysis=True)
                if row is None or not os.path.exists(row["db_path"]):
                    self._send_json({"ok": True, "rows": []})
                    return
                pconn = dbmod.connect(row["db_path"])
                try:
                    run_id = dbmod.latest_run_id(pconn)
                    if run_id is None:
                        self._send_json({"ok": True, "rows": []})
                    else:
                        top_n = int(self._current_settings().get("top_n", 20))
                        self._send_json(list_top_dirs(
                            pconn, run_id,
                            under_id=self._query_int(qs, "under"),
                            rel_depth=self._query_int(qs, "rel"),
                            sort=(qs.get("sort", ["size"])[0]),
                            order=(qs.get("order", ["desc"])[0]),
                            limit=top_n,
                        ))
                except sqlite3.OperationalError:
                    self._send_json({"ok": True, "rows": []})  # 초기화 전 레이스 — 빈 목록
                finally:
                    pconn.close()
                return

            if path == "/api/slowdirs":   # 오래 걸린 폴더(디렉터리 분석 — 1.99.52)
                scan_id, row = self._resolve_scan_db(mconn, self._query_int(qs, "scan"), analysis=True)
                if row is None or not os.path.exists(row["db_path"]):
                    self._send_json({"ok": True, "rows": [], "supported": True})
                    return
                done = (row["status"] == "done")
                try:
                    key = (row["db_path"], scan_id, os.path.getmtime(row["db_path"]))
                except OSError:
                    key = None
                if done and key is not None and key in _SLOW_CACHE:
                    self._send_json(_SLOW_CACHE[key])
                    return
                pconn = dbmod.connect(row["db_path"])
                try:
                    run_id = dbmod.latest_run_id(pconn)
                    res = (slow_dirs(pconn, run_id, own_only=not done) if run_id is not None
                           else {"ok": True, "rows": [], "supported": True})
                    res["scan_id"] = scan_id
                    if done and key is not None:
                        if len(_SLOW_CACHE) >= _SLOW_CACHE_MAX:
                            _SLOW_CACHE.pop(next(iter(_SLOW_CACHE)))
                        _SLOW_CACHE[key] = res
                    self._send_json(res)
                except sqlite3.OperationalError:
                    self._send_json({"ok": True, "rows": [], "supported": True})
                finally:
                    pconn.close()
                return

            if path == "/api/excluded":   # 이 스캔이 제외한 폴더 목록(+ 따로 스캔한 기록)
                scan_id, row = self._resolve_scan_db(mconn, self._query_int(qs, "scan"), analysis=True)
                if row is None or not os.path.exists(row["db_path"]):
                    self._send_json({"ok": True, "paths": [], "total": 0})
                    return
                pconn = dbmod.connect(row["db_path"])
                try:
                    run_id = dbmod.latest_run_id(pconn)
                    res = list_excluded(pconn, run_id, mconn) if run_id is not None else {"ok": True, "paths": []}
                    try:
                        res["rules"] = json.loads(dict(row).get("opt_exclude") or "[]")
                    except (TypeError, ValueError):
                        res["rules"] = []
                    res["scan_id"] = scan_id
                    # 스캔 중 건너뛴 폴더(사유) — 화면이 '건너뜀'으로 표시한다
                    res["skipped"] = mgrmod._json_list(dict(row).get("skipped"))
                    self._send_json(res)
                finally:
                    pconn.close()
                return

            if path in ("/api/search", "/api/errors"):
                scan_id, row = self._resolve_scan_db(mconn, self._query_int(qs, "scan"), analysis=True)
                if row is None or not os.path.exists(row["db_path"]):
                    self._send_json({"ok": True, "results": [], "errors": []})
                    return
                pconn = dbmod.connect(row["db_path"])
                try:
                    run_id = dbmod.latest_run_id(pconn)
                    if path == "/api/search":
                        q = (qs.get("q", [""])[0] or "").strip()
                        self._send_json(search_dirs(pconn, run_id, q) if q
                                        else {"ok": True, "results": []})
                    else:
                        self._send_json(list_errors(pconn, run_id))
                finally:
                    pconn.close()
                return

            if path == "/api/stats":
                # 파일 나이/소유자/확장자별 집계 리포트
                scan_id, row = self._resolve_scan_db(mconn, self._query_int(qs, "scan"), analysis=True)
                if row is None or not os.path.exists(row["db_path"]):
                    self._send_json({"ok": True, "age": [], "atime_age": [],
                                     "owners": [], "extensions": [], "sizes": []})
                    return
                pconn = dbmod.connect(row["db_path"])
                try:
                    rid = dbmod.latest_run_id(pconn)
                    age = dbmod.get_scan_stats(pconn, rid, "age")
                    age.sort(key=lambda r: _AGE_ORDER.index(r["key"])
                             if r["key"] in _AGE_ORDER else 99)
                    atime_age = dbmod.get_scan_stats(pconn, rid, "atime_age")
                    atime_age.sort(key=lambda r: _AGE_ORDER.index(r["key"])
                                   if r["key"] in _AGE_ORDER else 99)
                    owners = dbmod.get_scan_stats(pconn, rid, "owner", limit=200)
                    for o in owners:
                        o["name"] = _uid_name(o["key"])
                    exts = dbmod.get_scan_stats(pconn, rid, "ext", limit=200)
                    sizes = dbmod.get_scan_stats(pconn, rid, "size")
                    _so = ["0 (빈 파일)", "1B~1KB", "1KB~1MB", "1~10MB", "10~100MB",
                           "100MB~1GB", "1~10GB", "10GB+"]
                    sizes.sort(key=lambda r: _so.index(r["key"]) if r["key"] in _so else 99)
                    topf = dbmod.get_top_files(pconn, rid, limit=200)   # 저장된 Top-N 전부(‘더 보기’용)
                    for f in topf:
                        f["owner"] = _uid_name(f.get("uid"))
                    try:
                        from . import systune as sysmod
                        atime_info = sysmod.atime_policy(dbmod.fs_text(row["root_path"]))
                    except Exception:   # noqa: BLE001
                        atime_info = {"opt": "unknown", "reliable": None}
                    self._send_json({"ok": True, "scan_id": scan_id, "age": age,
                                     "atime_age": atime_age, "atime_info": atime_info,
                                     "owners": owners, "extensions": exts,
                                     "sizes": sizes, "top_files": topf})
                finally:
                    pconn.close()
                return

            if path == "/api/ask":
                # 자연어 질의응답(규칙 기반 + 선택적 로컬 LLM). 읽기 전용.
                q = (qs.get("q", [""])[0] or "").strip()
                data = self._gather_ask_data(mconn, self._query_int(qs, "scan"))
                cfg = self._ask_llm_cfg()
                # 외부 LLM(저장된 키 사용)은 로그인한 사람만 — 포탈과 같은 규칙. 예전엔 인증 없는 GET 으로 누구나
                # 저장된 키의 호출량을 쓰고, 스캔 데이터를 외부로 보내게 할 수 있었다(27회차 보안 점검). 규칙 기반 답은 누구나.
                ctrl = self.controller
                if ctrl is not None and ctrl.op_required() and not ctrl.op_token_valid(self.headers.get("X-Op-Token")):
                    cfg["enabled"] = False
                self._send_json(askmod.respond(q, data, cfg))
                return

            if path == "/api/atime":
                # 추가 기능: 특정 폴더+그 안 항목의 마지막 접근시각(atime) 라이브 조회.
                # 용량 계산과 무관(별도 로직)이고 스캔 락을 안 잡아 스캔과 동시 실행된다.
                p = (qs.get("path", [""])[0] or "").strip()
                if not p:
                    self._send_json({"ok": False, "error": "path(폴더 경로)가 필요합니다."})
                    return
                ctrl = self.controller
                if ctrl is not None:
                    ok, why = ctrl.path_allowed(p)
                    if not ok:
                        self._send_json({"ok": False, "error": why})
                        return
                rec = qs.get("recursive", ["0"])[0] in ("1", "true", "on", "yes")
                res = atimemod.list_access_times(
                    p, recursive=rec, limit=self._query_int(qs, "limit") or atimemod.DEFAULT_LIMIT)
                if res.get("ok"):
                    for e in res["entries"]:
                        e["owner"] = _uid_name(e.get("uid"))
                    try:
                        from . import systune as sysmod
                        res["atime_info"] = sysmod.atime_policy(p)
                    except Exception:   # noqa: BLE001
                        res["atime_info"] = {"opt": "unknown", "reliable": None}
                self._send_json(res)
                return

            if path == "/api/dups":
                # 추가 기능: 특정 폴더의 내용 기반 중복 파일 탐지(조회 전용·무거운 read I/O).
                # 파일을 변경/삭제하지 않는다. 스캔 락을 안 잡아 스캔과 동시 실행 가능.
                p = (qs.get("path", [""])[0] or "").strip()
                if not p:
                    self._send_json({"ok": False, "error": "path(폴더 경로)가 필요합니다."})
                    return
                ctrl = self.controller
                if ctrl is not None:
                    ok, why = ctrl.path_allowed(p)
                    if not ok:
                        self._send_json({"ok": False, "error": why})
                        return
                from . import dups as dupsmod
                self._send_json(dupsmod.find_duplicates(
                    p, min_size=self._query_int_or(qs, "min_size", 4096),
                    max_files=max(1, self._query_int(qs, "max_files") or 2_000_000)))
                return

            if path == "/api/coldplan":
                # 추가 기능: 콜드데이터(오래 안 쓴 파일) 이동 '계획·스크립트' 생성(조회 전용).
                # 도구는 파일을 절대 옮기지/지우지 않는다 — walk·stat 로 측정 후 관리자가 검토·실행할
                # 셸 스크립트(매니페스트·롤백 포함)를 텍스트로만 만든다. 스캔 락 미사용.
                p = (qs.get("path", [""])[0] or "").strip()
                if not p:
                    self._send_json({"ok": False, "error": "path(폴더 경로)가 필요합니다."})
                    return
                tgt = (qs.get("target", [""])[0] or "").strip()
                ctrl = self.controller
                if ctrl is not None:
                    ok, why = ctrl.path_allowed(p)
                    if not ok:
                        self._send_json({"ok": False, "error": why})
                        return
                    if tgt:
                        ok2, why2 = ctrl.path_allowed(tgt)
                        if not ok2:
                            self._send_json({"ok": False, "error": "타깃: " + why2})
                            return
                field = (qs.get("field", ["mtime"])[0] or "mtime")
                from . import coldtier as coldmod
                res = coldmod.plan_cold_move(
                    p, days=self._query_int_or(qs, "days", 365), field=field,
                    target=tgt, min_size=self._query_int_or(qs, "min_size", 0),
                    max_files=max(1, self._query_int(qs, "max_files") or 2_000_000))
                if field == "atime" and res.get("ok"):
                    # atime 은 noatime 마운트에서 무의미 — /api/atime 과 같은 신뢰도 소스를 공유(단일 소스).
                    try:
                        from . import systune as sysmod
                        res["atime_info"] = sysmod.atime_policy(p)
                    except Exception:   # noqa: BLE001
                        res["atime_info"] = {"opt": "unknown", "reliable": None}
                self._send_json(res)
                return

            if path in ("/api/report/weekly", "/api/report/weekly/xlsx") and self.controller is None:
                self._send_json({"ok": False, "reason": "이 서버는 웹 스캔/설정이 비활성입니다."})
                return

            if path == "/api/report/weekly":       # 주간 사용량 보고(2.24.0) — 상태, ?preview=1 이면 지금 보낼 글까지
                out = self.controller.weekly_report_status()
                if (qs.get("preview") or [""])[0] in ("1", "true"):
                    rep = self.controller.weekly_report_build()
                    out.update(subject=wrmod.subject(rep), text=wrmod.text(rep), report=rep)
                self._send_json(out)
                return

            if path == "/api/report/weekly/xlsx":  # 지금 보낼 엑셀(메일에 붙이는 것과 같은 파일)
                rep = self.controller.weekly_report_build()
                data = wrmod.xlsx_bytes(rep)
                self.send_response(200)
                self.send_header("Content-Type", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
                self.send_header("Content-Disposition", 'attachment; filename="%s"' % wrmod.file_name(rep))
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(data)
                return

            if path == "/api/forecast":
                # 용량 소진 예측: 같은 루트의 완료 스캔 이력으로 선형 추세 계산
                scan_id, row = self._resolve_scan_db(mconn, self._query_int(qs, "scan"))
                if row is None:
                    self._send_json({"ok": False, "reason": "no_runs"})
                    return
                self._send_json(forecast_capacity(mconn, row))
                return

            if path == "/api/growers":
                # 변화 리포트: 직전 완료 스캔 대비 가장 많이 커진/줄어든/신규/삭제
                scan_id, row = self._resolve_scan_db(mconn, self._query_int(qs, "scan"))
                if row is None:
                    self._send_json({"ok": False, "reason": "no_runs"})
                    return
                # 같은 크기 기준(apparent/disk)의 직전 완료 스캔과 비교(29회차 점검: 기준이 다르면 엉뚱한 증가)
                prev = prev_done_scan(mconn, dict(row, id=scan_id))
                if not prev:
                    self._send_json({"ok": True, "has_base": False,
                                     "reason": "비교할 이전 완료 스캔이 없습니다."})
                    return
                limit = max(1, min(1000, self._query_int(qs, "limit") or 15))   # 음수면 끝에서 잘렸다(30회차 점검)
                _md = self._query_int(qs, "max_depth")
                d = diff_scans(self.data_dir, int(prev["id"]), scan_id,
                               limit=400, max_depth=(None if (_md or 0) < 0 else _md))   # 음수 깊이(31회차)
                if not d.get("ok"):
                    if d.get("not_done"):      # 대상이 진행 중·일시정지 — 변화 리포트를 만들지 않는다(오류 아님)
                        self._send_json({"ok": True, "has_base": False, "reason": d.get("reason")})
                        return
                    self._send_json(d)
                    return
                out = {"ok": True, "has_base": True,
                       "base_scan": d["base"], "target_scan": d["target"],
                       "total_delta": d["total_delta"]}
                out.update(split_changes(d["rows"], limit))
                self._send_json(out)
                return

            if path == "/api/diff":
                base = self._query_int(qs, "base")
                target = self._query_int(qs, "target")
                if base is None or target is None:
                    self._send_json({"ok": False, "reason": "base/target 필요"}, status=400)
                    return
                self._send_json(diff_scans(self.data_dir, base, target,
                                           max_depth=(None if (self._query_int(qs, "max_depth") or 0) < 0
                                                      else self._query_int(qs, "max_depth"))))
                return

            if path == "/api/folder-history":
                # 특정 폴더의 크기·파일수가 완료 스캔들에서 어떻게 변해왔는지(이력)
                root = (qs.get("root", [""])[0] or "").strip()
                dpath = (qs.get("path", [""])[0] or "").strip()
                if len(dpath) > 1:
                    dpath = dpath.rstrip("/") or "/"   # 끝 '/' 가 붙으면 늘 0건이었다(21회차 점검)
                if len(root) > 1:
                    root = root.rstrip("/") or "/"     # root 도 같은 규칙(30회차 점검: root 끝 '/' 면 0건)
                if not root or not dpath:
                    self._send_json({"ok": False, "reason": "root/path 필요"}, status=400)
                    return
                limit = max(2, min(self._query_int(qs, "limit") or 30, 100))
                scans = mconn.execute(
                    "SELECT * FROM scans "
                    "WHERE root_path=? AND status='done' ORDER BY id DESC LIMIT ?",
                    (root, limit)).fetchall()
                try:   # 루트 기준 깊이(루트=0) — 그 스캔이 이 깊이를 행으로 남겼는지 판단용
                    _rel = os.path.relpath(dpath, root)
                    _fdepth = 0 if _rel == "." else (_rel.count(os.sep) + 1)
                except ValueError:
                    _fdepth = 0
                points = []
                for s in scans:
                    dbp = s["db_path"]
                    if not dbp or not os.path.exists(dbp):
                        continue
                    try:
                        c = dbmod.connect(dbp)
                        try:
                            r = c.execute(
                                "SELECT total_bytes, total_files FROM directories "
                                "WHERE run_id=(SELECT MAX(id) FROM scan_runs) AND path=?",
                                (dpath,)).fetchone()
                        finally:
                            c.close()
                    except Exception:  # noqa: BLE001
                        continue                     # 읽지 못한 스캔은 건너뜀('없음'과 다름)
                    if r is not None:
                        points.append({
                            "scan_id": int(s["id"]), "started_at": s["started_at"],
                            "total_bytes": int(r["total_bytes"]),
                            "total_files": int(r["total_files"])})
                    else:
                        # 그 스캔엔 행이 없음 — 그 깊이까지 행을 남긴 스캔(fold/최대 깊이 안)일 때만 '지워짐(0)'.
                        # 묶은(fold)·깊이 제한 스캔은 폴더가 있어도 행이 없다 — 건너뛴다(22회차 점검: 있는 폴더가 0 B 로).
                        _sd = dict(s)
                        _fold = int(_sd.get("opt_fold_depth") or 0)
                        _maxd = int(_sd.get("opt_max_depth") or 0)
                        if (_fold and _fdepth > _fold) or (_maxd and _fdepth > _maxd):
                            continue
                        points.append({"scan_id": int(s["id"]), "started_at": s["started_at"],
                                       "total_bytes": 0, "total_files": 0, "absent": True})
                points.reverse()  # 오래된→최신 순으로
                # 처음 나타나기 전의 '없음'은 버리고, 그 뒤 사라진 스캔은 0 으로 — 예전엔 지워진 스캔을 건너뛰어
                # 변화 없음처럼 보였다(21회차 점검: '변화' 화면은 삭제로 보이는데 이력은 그대로)
                while points and points[0].get("absent"):
                    points.pop(0)
                if not any(not p.get("absent") for p in points):
                    points = []
                for i, p in enumerate(points):
                    prev = points[i - 1] if i else None
                    p["bytes_delta"] = (p["total_bytes"] - prev["total_bytes"]) if prev else 0
                    p["files_delta"] = (p["total_files"] - prev["total_files"]) if prev else 0
                self._send_json({"ok": True, "root": root, "path": dpath,
                                 "found": len(points), "points": points})
                return

            if path == "/api/export":
                scan_id, row = self._resolve_scan_db(mconn, self._query_int(qs, "scan"), analysis=True)
                if row is None or not os.path.exists(row["db_path"]):
                    self._send_json({"ok": False, "reason": "no_runs"}, status=404)
                    return
                _fmt = (qs.get("format", ["csv"])[0] or "csv").lower()
                if _fmt not in ("csv", "json"):     # 모르는 형식을 말없이 CSV 로 주던 것(30회차 점검)
                    self._send_json({"ok": False, "reason": "format 은 csv 또는 json 입니다."}, status=400)
                    return
                self._export(row, fmt=_fmt)
                return

            if path == "/api/dbexport":
                # 글로벌 포탈 복제용: 완료된 per-run DB + 노드 요약(meta.json)을 tar.gz 로.
                if not self._authorized(qs):
                    self._send_unauthorized()
                    return
                try:
                    since = float(qs.get("since", ["0"])[0] or 0)
                except (TypeError, ValueError, OverflowError):
                    since = 0.0
                if since != since or since in (float("inf"), float("-inf")):   # nan·inf → meta.json 에 'NaN'(잘못된 JSON)
                    since = 0.0
                self._export_dbs(mconn, since=since)
                return

            self._send_json({"ok": False, "reason": "unknown_endpoint"}, status=404)
        except ConnectionError:
            pass  # 클라이언트가 응답 도중 연결을 끊음 — 무시
        except sqlite3.OperationalError as exc:
            # 스캔 시작 직후 per-run DB 파일은 생겼는데 테이블이 아직 없을 때 — 진행 표시(/api/status)처럼 '초기화 중'으로.
            # 예전엔 내보내기·하위 폴더·검색·오류·통계가 500 'no such table' 을 냈다(20회차 점검: 부하 중 1/14,000).
            _lr = getattr(self, "_last_scan_row", None)
            _st = ""
            try:
                _st = (_lr["status"] if _lr is not None else "") or ""
            except (KeyError, IndexError, TypeError):
                _st = ""
            # 진행 중 스캔일 때만 — 끝난 스캔의 테이블이 없으면 손상·옛 스키마다(그때는 진짜 오류를 그대로, 21회차 점검)
            _young = False
            try:   # 방금 만든 DB 파일(테이블 생성 전)도 — 2분 안이면
                _young = _lr is not None and (time.time() - os.path.getmtime(_lr["db_path"])) < 120
            except (OSError, KeyError, IndexError, TypeError):
                _young = False
            if "no such table" in str(exc) and (_st in ("discovering", "sizing") or _young):
                self._send_json({"ok": False, "reason": "initializing",
                                 "error": "스캔 DB 를 준비하는 중입니다 — 잠시 뒤 다시 시도하세요."})
            else:
                self._send_json({"ok": False, "error": str(exc)}, status=500)
        except Exception as exc:  # API 오류가 서버를 죽이지 않도록
            self._send_json({"ok": False, "error": str(exc)}, status=500)
        finally:
            mconn.close()

    def _find_api(self, mconn, path: str, qs: dict) -> None:
        """파일 찾기 결과 조회. 찾은 목록은 스캔마다 저장 폴더의 조각 파일에 있다(findfiles.py) — 폴더별 묶음은
        장부만 읽고, 줄 단위 목록은 필요한 조각만 읽는다(찾은 파일이 수억 개여도 한 번에 다 읽지 않는다)."""
        if path == "/api/find/times":       # 이 경로가 파일의 '생성된 시각'을 알려 주는가(새 스캔 폼 — 기간 조건의 기준)
            _tp = (qs.get("path", [""])[0] or "").strip()
            if not _tp or not _tp.startswith("/") or "\0" in _tp:
                self._send_json({"ok": False, "reason": "확인할 스캔 경로(절대 경로)를 주세요."}, status=400)
                return
            _tp = os.path.abspath(_tp)
            _ok_t, _why_t = mountsmod.responds(_tp)   # 멈춘 NFS 에서 끝없이 기다리지 않게(2.24.1)
            if not _ok_t:
                self._send_json({"ok": False, "reason": _why_t, "path": _tp, "unresponsive": True})
                return
            if not os.path.isdir(_tp):      # 스캔 시작과 같은 검사(지정 경로 밖도 스캔할 수 있으므로 여기서 막지 않는다)
                self._send_json({"ok": False, "reason": "디렉터리가 아니거나 접근할 수 없습니다.", "path": _tp}, status=400)
                return
            from . import ftimes as _ftimes
            _pr = _ftimes.probe(_tp)
            self._send_json({"ok": True, "path": _tp, "btime": bool(_pr["btime"]), "why": _pr["why"]})
            return
        if path == "/api/find/scans":       # 파일 찾기를 한 스캔 목록(최신순)
            out = []
            for r in mgrmod.list_scans(mconn):
                r = dict(r)
                fi = mgrmod.find_info(r)
                if fi is None:
                    continue
                out.append({"scan_id": r["id"], "root_path": dbmod.fs_text(r["root_path"]),
                            "status": r.get("status"), "started_at": r.get("started_at"),
                            "finished_at": r.get("finished_at"), "total": fi["total"],
                            "complete": fi["complete"], "patterns": fi["patterns"],
                            "period": fi.get("period"), "period_only": bool(fi.get("period_only")),
                            "size": fi.get("size"), "owner": fi.get("owner"), "cond_text": fi.get("cond_text") or "",
                            "exclude": list(fi.get("exclude") or [])})
            out.sort(key=lambda x: -int(x["scan_id"]))
            self._send_json({"ok": True, "scans": out})
            return
        sid = self._query_int(qs, "scan")
        if sid is None and (qs.get("scan", [""])[0] or "").strip():
            self._send_json({"ok": False, "reason": "scan 은 숫자여야 합니다."}, status=400)
            return
        row = None
        if sid is not None:
            row = mgrmod.get_scan(mconn, sid)
            if row is None:
                self._send_json({"ok": False, "reason": "그 스캔이 없습니다."}, status=404)
                return
        else:                               # 고르지 않았으면 파일 찾기를 한 가장 최근 스캔
            for r in sorted(mgrmod.list_scans(mconn), key=lambda x: -int(x["id"])):
                if mgrmod.find_info(dict(r)) is not None:
                    row = r
                    break
        fi = mgrmod.find_info(dict(row)) if row is not None else None
        if fi is None or not fi.get("dir"):
            if path in ("/api/find/export", "/api/find/delete/export"):  # 내려받기는 빈 JSON 을 파일로 주지 않는다
                self._send_json({"ok": False, "reason": "이 스캔은 파일 찾기를 하지 않았습니다."}, status=404)
                return
            self._send_json({"ok": True, "scan_id": (int(row["id"]) if row is not None else None), "find": None})
            return
        row = dict(row)
        root = dbmod.fs_text(row["root_path"])
        fdir = fi["dir"]
        base = {"ok": True, "scan_id": int(row["id"]), "root_path": root, "status": row.get("status")}
        if path == "/api/find/delete/status":   # 지우기 작업(지금 것 또는 마지막 것) · 누적 결과 · 지울 수 있는지
            ctl = self.controller
            if ctl is None:
                base.update(enabled=False, can=False, why="이 서버는 웹 작업이 꺼져 있습니다.", job=None, totals={},
                            other=None, dry=None, dry_can=False, dry_why="이 서버는 웹 작업이 꺼져 있습니다.",
                            dry_other=None, dry_samples=[], dry_default=0)
            else:
                why = ctl.find_delete_why(row, fi)
                st = ctl.finddel.status(fdir)
                base.update(enabled=bool(ctl.settings.get("find_delete")), can=why is None, why=why,
                            job=st["job"], totals=st["totals"], other=st["other"])
                base.update(ctl.find_delete_dry_status(row, fi))
            base.update(trial=finddelmod.TRIAL, max_items=finddelmod.MAX_ITEMS, max_workers=finddelmod.MAX_WORKERS,
                        default_workers=finddelmod.DEFAULT_WORKERS, confirm_ttl=int(finddelmod.CONFIRM_TTL),
                        now=round(finddelmod._wall(), 3),   # 서버 시각(허용 시간대를 보는 그 시계 — 화면이 함께 보인다)
                        tz_off=int(time.localtime().tm_gmtoff or 0),   # 서버 시각이 UTC 보다 몇 초 앞서는가
                        plan_max={"per": finddelmod.PLAN_PER_MAX, "secs": [finddelmod.PLAN_SECS_MIN,
                                                                           finddelmod.PLAN_SECS_MAX],
                                  "rate": finddelmod.PLAN_RATE_MAX})
            self._send_json(base)
            return
        if path == "/api/find/export/save/status":   # 서버에 저장(2.9.0) — 지금 것 또는 마지막 결과 · 놓이는 폴더 · 빈 곳
            ctl = self.controller
            if ctl is None:
                base.update(save=None, save_other=None, save_dir=None, save_free=None, save_can=False,
                            save_why="이 서버는 웹 작업이 꺼져 있습니다.")
            else:
                base.update(ctl.find_export_save_status(row, fi))
            self._send_json(base)
            return

        def _arg(name):                         # 내보내기 인자(글자) — 준비 함수(findexport.plan)가 읽는다
            return qs.get(name, [""])[0] or ""
        if path == "/api/find/delete/export":   # 지운 기록(줄별 결과가 있는 항목) 내려받기 — compress=zip|gz 로 압축(2.8.0)
            plan, perr = findexpmod.plan_deleted(int(row["id"]), fdir, _arg)
            if perr:
                self._send_json({"ok": False, "reason": perr[1]}, status=perr[0])
                return
            self._send_plan(plan)
            return
        if path == "/api/find/summary":
            base["find"] = fi
            # 줄 수로 나눠 담기(2.10.0)의 한계 — 화면이 같은 값으로 안내한다
            base["split"] = {"max_lines": findexpmod.SPLIT_MAX_LINES, "max_parts": findexpmod.SPLIT_MAX_PARTS}
            # ‘경로 앞부분 바꾸기’의 제안(2.17.0) — 스캔 경로가 NFS 마운트 아래면 그 원본(서버:/경로)으로 본 서버 쪽 경로
            base["prefix_hint"] = findexpmod.prefix_hint(root)
            # 스캔 경로 전체를 한 번에 지우기·지우기 스크립트로 내려받기를 막는 사유(기간만으로 찾은 목록) — 화면이 그대로 보인다
            base["root_why"] = findmod.BULK_ROOT_WHY if fi.get("period_only") else None
            # 목록 없이 수·용량만 센 스캔(2.7.0) — 목록 보기·내려받기·지우기를 할 수 없는 사유(화면이 그대로 보인다)
            base["list_why"] = findmod.COUNT_ONLY_WHY if fi.get("count_only") else None
            base["running"] = row.get("status") in ("discovering", "sizing")
            base["started_at"] = row.get("started_at")
            base["finished_at"] = row.get("finished_at")
            self._send_json(base)
            return
        sub = findmod.scope_path(qs.get("path", [""])[0], root)    # 끝의 '/'·겹친 '/'·'.' 은 정리해 준다(2.6.0)
        if sub is None:
            self._send_json({"ok": False, "reason": "스캔 경로 밖입니다."}, status=400)
            return
        pidx = self._query_int(qs, "pi")
        if pidx is not None and not (0 <= pidx < len(fi["patterns"])):
            pidx = None
        if path == "/api/find/tree":
            res = findmod.rollup(fdir, sub, pidx)
            base.update(path=sub, direct=res["direct"], children=res["children"], rest=res["rest"],
                        total=res["total"], partial=res["partial"],
                        parent=(os.path.dirname(sub.rstrip("/")) if sub != root else None))
            self._send_json(base)
            return
        if path == "/api/find/ext":
            # 확장자별 합(2.12.0) — 이 폴더 아래(하위 포함)에서 찾은 파일을 확장자로 묶은 수·크기. 범위·이름 좁히기는
            # 폴더별 묶음·목록과 같은 인자(path · pi)를 쓴다. sort=n(수가 많은 순, 기본)|b(크기가 큰 순)
            res = findextmod.rollup(fdir, sub, pidx, qs.get("sort", ["n"])[0])
            base.update(res, path=sub)
            self._send_json(base)
            return
        if path == "/api/find/list":
            off = max(0, self._query_int(qs, "offset") or 0)
            lim = max(1, min(500, self._query_int(qs, "limit") or 100))
            info: dict = {}
            if fi.get("count_only"):            # 목록 없이 센 스캔 — 항목 줄이 없다. 조각(머리줄 전부)을 읽지 않고 빈 목록으로 답한다
                rows = []
            else:
                rows = findmod.list_found(fdir, sub, pidx, off, lim + 1, info=info)
                finddelmod.status_of(fdir, rows)    # 줄마다 지우기 결과("del": 0=손대지 않음 · 1=지움 · …)
            # timeout: 읽기 시간 상한에 걸려 이 쪽을 다 채우지 못했다(아주 뒤쪽 — CSV 로 내려받도록 화면이 안내한다)
            base.update(path=sub, offset=off, limit=lim, more=len(rows) > lim, rows=rows[:lim],
                        timeout=bool(info.get("timeout")),
                        list_why=findmod.COUNT_ONLY_WHY if fi.get("count_only") else None)
            self._send_json(base)
            return
        if path == "/api/find/export":
            # 여러 형식(2.2.0): fmt=csv(표, 기본) · paths(경로 줄마다 하나) · paths0(NUL 구분, xargs -0 용) · sh(rm 스크립트)
            # · rmlist(콘솔 삭제 전용 — 명령줄의 rmlist 가 읽는다. 줄마다 크기·수정 시각·소유자·경로 — 2.13.0)
            # compress=zip|gz: 만들면서 바로 압축해 보낸다(2.8.0). 인자 검사·거절 사유·이름·내용은 findexport.plan 한 곳에서
            # 정한다 — 서버에 저장(2.9.0, POST /api/find/export/save)이 같은 준비를 쓴다
            # lines=N: 항목 N개마다 파일을 나눠 ZIP 하나에 담는다(2.10.0) · check=1: 파일을 만들지 않고 이 요청이 되는지만
            # 답한다(같은 준비 함수의 결과 — 화면이 누르기 전에 사유·나뉘는 파일 수를 보인다)
            # parts=K: 항목을 K 조각으로 고르게 나눠 ZIP 하나에(2.17.0) — sh 면 조각마다 혼자 실행되는 노드용 스크립트
            plan, perr = findexpmod.plan(int(row["id"]), root, fdir, fi, sub, pidx, _arg)
            if perr:
                self._send_json({"ok": False, "reason": perr[1]}, status=perr[0])
                return
            if _arg("check").strip().lower() in ("1", "true", "on", "yes"):
                base.update(name=plan["name"] + findexpmod.PACK_SUFFIX.get(plan["pack"], ""), fmt=plan["fmt"],
                            compress=plan["pack"], lines=plan["lines"], most=plan.get("most"), exact=plan.get("exact"),
                            parts=plan.get("parts"), left=bool(plan.get("left")), by_parts=plan.get("by_parts") or 0,
                            per=plan.get("per"), node=bool(plan.get("node")))
                self._send_json(base)
                return
            self._send_plan(plan)
            return
        self._send_json({"ok": False, "reason": "unknown_endpoint"}, status=404)

    def _mspeed_api(self, path: str, qs: dict) -> None:
        """마운트 속도(2.21.0) 읽기 — 요약(표)·한 마운트의 추이와 최근 측정·CSV. 읽기 화면이라 로그인 없이."""
        ctl = self.controller
        if ctl is None:
            self._send_json({"ok": False, "reason": "이 서버는 웹 작업이 꺼져 있습니다."}, status=403)
            return
        ms = ctl.mountspeed
        mpath = (qs.get("path", [""])[0] or "").strip() or None
        if path == "/api/mountspeed":
            self._send_json(ms.summary())
            return
        if mpath is not None and mpath not in ms.targets():
            self._send_json({"ok": False, "reason": "측정 대상이 아닌 경로입니다."}, status=404)
            return
        if path == "/api/mountspeed/series":
            metric = qs.get("metric", ["rd"])[0]
            if metric not in msmod.METRICS or mpath is None:
                self._send_json({"ok": False, "reason": "path · metric(lat/ls/wr/rd)이 필요합니다."}, status=400)
                return
            days = self._query_int(qs, "days") or 7
            days = days if days in (1, 7, 30) else 7
            out = ms.series(mpath, metric, days)
            out["recent"] = ms.recent(mpath, 12)
            self._send_json(out)
            return
        if path == "/api/mountspeed/export":
            data = ms.csv(mpath)
            self.send_response(200)
            self.send_header("Content-Type", "text/csv; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Content-Disposition", 'attachment; filename="mount_speed.csv"')
            self.end_headers()
            self.wfile.write(data)
            return
        self._send_json({"ok": False, "reason": "알 수 없는 요청"}, status=404)

    def _check_api(self, path: str, qs: dict) -> None:
        """내용 점검(2.14.0) 읽기. 읽기 화면의 일부라 파일 찾기 결과와 같이 로그인 없이 본다(시작·이어 하기·지우기만 로그인)."""
        ctl = self.controller
        if ctl is None:
            self._send_json({"ok": False, "reason": "이 서버는 웹 작업이 꺼져 있습니다."}, status=403)
            return
        cc = ctl.contentcheck

        def _s(name):
            v = qs.get(name, [""])[0]
            return v if v else None
        if path == "/api/check/status":
            st = cc.status()
            st.update(ok=True, options=ctl.check_options())
            self._send_json(st)
            return
        if path == "/api/check/rules":
            self._send_json({"ok": True, "rules": checkmod.rules_table(),
                             "nojudge": sorted(checkmod.NOJUDGE),
                             "verdicts": [[v, checkmod.VERDICT_NAMES[v]] for v in checkmod.VERDICTS]})
            return
        if path == "/api/check/runs":
            lim = max(1, min(200, self._query_int(qs, "limit") or 30))
            self._send_json({"ok": True, "runs": cc.runs(_s("root"), lim)})
            return
        rid = _s("id")
        if rid is None or not checkmod.ID_RE.match(rid):
            self._send_json({"ok": False, "reason": "기록 번호(id)가 올바르지 않습니다."}, status=400)
            return
        verdict = _s("v")
        if verdict is not None and verdict != "suspect" and verdict not in checkmod.LIST_CAPS:
            self._send_json({"ok": False, "reason": "v 는 suspect · %s 가운데 하나여야 합니다."
                                                    % " · ".join(sorted(checkmod.LIST_CAPS))}, status=400)
            return
        # 확장자: ext=log · 확장자 없는 것은 noext=1(빈 값은 쿼리에서 사라진다)
        ext = "" if _s("noext") else _s("ext")
        under = _s("under")
        if path == "/api/check/result":
            res = cc.result(rid)
            if res is None:
                self._send_json({"ok": False, "reason": "그 기록이 없습니다."}, status=404)
                return
            # 끝난 직후: 보고서를 서버에 저장하는 중일 수 있다(몇 초) — 화면이 잠시 뒤 다시 묻는다. **그 점검의** 뒷일이 도는 동안만
            # 그렇게 본다(2.16.1 — 점검은 뒷일을 적어 둔 뒤에야 ‘끝남’으로 보이므로 틈이 없다. 시간으로 어림하지 않는다)
            res.update(ok=True, report_pending=bool(
                res.get("state") == "done" and res.get("report") is None and ctl.settings.get("check_report_save", True)
                and ctl._check_fin_has(rid)))
            self._send_json(res)
            return
        if cc.raw(rid) is None:
            self._send_json({"ok": False, "reason": "그 기록이 없습니다."}, status=404)
            return
        if path == "/api/check/files":
            off = max(0, self._query_int(qs, "offset") or 0)
            lim = max(1, min(500, self._query_int(qs, "limit") or 100))
            out = cc.files(rid, verdict, ext, under, off, lim)
            out.update(ok=True, limit=lim)
            self._send_json(out)
            return
        if path == "/api/check/export" and _s("fmt") == "xlsx":
            # 엑셀 보고서(2.15.0) — 끝난 점검 하나를 통째로(거르기 값은 쓰지 않는다). 다 만든 뒤에 보낸다
            try:
                fh = xlsxmod.open_report(cc, rid, tmp_dir=cc.base)
            except ValueError as e:
                self._send_json({"ok": False, "reason": str(e)}, status=409)
                return
            except KeyError:
                self._send_json({"ok": False, "reason": "그 기록이 없습니다."}, status=404)
                return
            except xlsxmod.Busy as e:
                self._send_json({"ok": False, "reason": str(e)}, status=503)
                return
            except OSError as e:
                self._send_json({"ok": False, "reason": "보고서를 만들 수 없습니다 — %s" % (e.strerror or e)}, status=500)
                return
            self._send_bytes_stream(xlsxmod.file_name(rid), xlsxmod.MIME, xlsxmod.chunks(fh), length=xlsxmod.size_of(fh))
            return
        if path == "/api/check/export":
            if _s("fmt") not in (None, "csv"):
                self._send_json({"ok": False, "reason": "fmt 는 csv · xlsx 가운데 하나여야 합니다."}, status=400)
                return

            def _chunks():
                buf, size = [], 0
                for line in cc.iter_csv(rid, verdict, ext, under):
                    b = line.encode("utf-8", "replace")
                    buf.append(b)
                    size += len(b)
                    if size >= 262144:
                        yield b"".join(buf)
                        buf, size = [], 0
                if buf:
                    yield b"".join(buf)
            self._send_bytes_stream("content_check_%s.csv" % rid, "text/csv; charset=utf-8", _chunks())
            return
        self._send_json({"ok": False, "reason": "unknown_endpoint"}, status=404)

    def _send_plan(self, plan: dict) -> None:
        """내보내기 계획(findexport.plan)대로 파일을 내려보낸다 — 줄마다 쓰지 않고 모아서(약 256KB).
        압축(2.8.0)·줄 수로 나눠 담기(2.10.0)는 만들면서 바로 한다 — 포장은 서버에 저장과 같은 함수(findexport.pack_plan)가
        하고, 압축하면 이름 끝에 .zip / .gz 가 붙는다."""
        self._send_bytes_stream(*findexpmod.pack_plan(plan))

    def _send_bytes_stream(self, filename: str, ctype: str, chunks, length=None) -> None:
        """바이트 조각을 차례로 내려보낸다(파일 내려받기). 이름은 서버가 만든 ASCII 이름만 쓴다.
        Content-Encoding 은 쓰지 않는다(압축한 것을 브라우저가 풀어서 저장하면 압축한 뜻이 없다).
        length: 전체 크기를 미리 알 때(다 만든 뒤 보내는 것) — 받는 쪽이 진행을 보이고, 끊긴 것을 다 받은 것으로 알지 않는다."""
        try:
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            if length is not None:
                self.send_header("Content-Length", str(int(length)))
            self.send_header("Content-Disposition", 'attachment; filename="%s"' % filename)
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            for b in chunks:
                if b:
                    self.wfile.write(b)
        except OSError:
            pass  # 내려받는 도중 연결이 끊김

    def _export(self, row, *, fmt: str = "csv") -> None:
        """선택한 스캔의 디렉터리 집계를 CSV/JSON 으로 스트리밍 다운로드.

        커서로 한 행씩 흘려보내 대용량에서도 메모리를 적게 쓴다.
        """
        pconn = dbmod.connect(row["db_path"])
        try:
            run_id = dbmod.latest_run_id(pconn)
            cur = pconn.execute(
                """SELECT path, depth, file_count, subdir_count, own_bytes,
                          total_bytes, total_files, status
                   FROM directories WHERE run_id=? ORDER BY total_bytes DESC""",
                (run_id,),
            )
            base = f"scan{row['id']}_{os.path.basename(row['db_filename'])}"
            if fmt == "json":
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Disposition", f'attachment; filename="{base}.json"')
                self.end_headers()
                self.wfile.write(b'{"directories":[')
                first = True
                buf = []   # 행마다 쓰지 않고 모아서(약 2천 행) — 행마다 쓰면 큰 내보내기가 9~20% 느렸다(30회차 성능 측정)
                for r in cur:
                    buf.append(("" if first else ",") + json.dumps(dict(r), ensure_ascii=False))
                    first = False
                    if len(buf) >= 2000:
                        self.wfile.write("".join(buf).encode("utf-8"))
                        buf = []
                if buf:
                    self.wfile.write("".join(buf).encode("utf-8"))
                self.wfile.write(b"]}")
            else:
                self.send_response(200)
                self.send_header("Content-Type", "text/csv; charset=utf-8")
                self.send_header("Content-Disposition", f'attachment; filename="{base}.csv"')
                self.end_headers()
                self.wfile.write("﻿".encode("utf-8"))  # 엑셀 한글용 BOM
                self.wfile.write(b"path,depth,file_count,subdir_count,own_bytes,total_bytes,total_files,status\n")
                buf = []   # 모아서 쓰기(위와 같은 이유)
                for r in cur:
                    p = '"' + str(r["path"]).replace('"', '""') + '"'
                    buf.append(f'{p},{r["depth"]},{r["file_count"]},{r["subdir_count"]},{r["own_bytes"]},{r["total_bytes"]},{r["total_files"]},{r["status"]}\n')
                    if len(buf) >= 2000:
                        self.wfile.write("".join(buf).encode("utf-8"))
                        buf = []
                if buf:
                    self.wfile.write("".join(buf).encode("utf-8"))
        except OSError:
            pass  # 다운로드 도중 클라이언트가 연결을 끊음 — 무시
        finally:
            pconn.close()

    def _export_dbs(self, mconn, *, since: float = 0.0) -> None:
        """완료된 per-run DB(불변) + 노드 요약(meta.json)을 tar.gz 로 스트리밍한다.

        글로벌 포탈(HQ)이 이 번들을 받아 복제한다. 진행 중 스캔의 DB 는
        쓰기 중이라 제외하고, status 가 done/paused/error 인 것만(또는 since
        이후 완료분만) 보낸다. 완료된 DB 는 불변이라 그대로 복사해도 안전하다.
        (Python 3.6·구버전 SQLite 호환: backup API/VACUUM INTO 를 쓰지 않는다.)
        """
        # 전부(기본 200개 제한이면 동기화 사이에 200개 넘게 끝난 스캔이 복제에서 영영 빠졌다 — 37회차 점검)
        scans = mgrmod.list_scans(mconn, limit=-1)
        overall = overall_live(mconn, self.data_dir, self.controller.finddel if self.controller else None,
                               self.controller.contentcheck if self.controller else None,
                               self.controller.mountspeed if self.controller else None, forecast=True)
        # 반복(완료 후 자동 재시작) 중인 루트를 표시해 포탈도 '반복 동작 중'을 알 수 있게 한다.
        if self.controller:
            _ar = set(self.controller.auto_restart_ids())
            if _ar:
                for _r in overall.get("roots", []):
                    if _r.get("scan_id") in _ar:
                        _r["auto_restart"] = True
        terminal = ("done", "paused", "error")
        # DB 파일이 실제로 있는 것만 — 없는 스캔을 meta 에 실으면 포탈이 '복제됨'으로 보고 워터마크를 넘겨
        # 다시는 받지 않았다(2026-11 리뷰).
        finished = [s for s in scans
                    if s.get("status") in terminal
                    and not mgrmod.find_only(s)          # 찾기만(2.19.0) — 폴더 · 용량 자료가 없다(포탈 비교에 끼지 않게)
                    and float(s.get("finished_at") or 0) > since
                    and s.get("db_path") and os.path.exists(s.get("db_path"))]
        meta = {
            "hostname": socket.gethostname(),
            "version": __version__,
            "schema_version": SCHEMA_VERSION,
            "exported_at": time.time(),
            "since": since,
            "overall": overall,
            "isilon": (self.controller.isilon_status() if self.controller else
                       {"ok": False, "configured": False}),
            "storage": (self.controller.storage_status() if self.controller else []),
            "scans": [dict(s, db_filename=os.path.basename(s.get("db_path") or ""))
                      for s in finished],
            # 사용자가 지운 스캔(포탈이 복제본에서도 지운다) — 증분 목록만으론 삭제를 알 수 없다
            "deleted_db_filenames": (self.controller.deleted_db_filenames() if self.controller else []),
        }
        self.send_response(200)
        self.send_header("Content-Type", "application/gzip")
        self.send_header("Content-Disposition", 'attachment; filename="dbexport.tar.gz"')
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            gz = gzip.GzipFile(fileobj=self.wfile, mode="wb")
            tar = tarfile.open(fileobj=gz, mode="w")
            mb = json.dumps(meta, ensure_ascii=False, default=str).encode("utf-8")
            ti = tarfile.TarInfo("meta.json")
            ti.size = len(mb)
            ti.mtime = int(time.time())
            tar.addfile(ti, io.BytesIO(mb))
            for s in finished:
                dbp = s.get("db_path")
                if not dbp or not os.path.exists(dbp):
                    continue
                # 완료 DB 의 WAL 을 본 파일로 합쳐 단일 파일로 복사(안전·일관)
                try:
                    c = dbmod.connect(dbp)
                    c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                    c.close()
                except Exception:
                    pass
                try:
                    tar.add(dbp, arcname="scans/" + os.path.basename(dbp))
                except OSError:
                    continue
            tar.close()
            gz.close()
        except OSError:
            pass  # 전송 중 클라이언트 연결 끊김 — 무시

    def _read_json_body(self) -> dict:
        body, self._body_err = read_json_body(self)
        return body

    def _audit(self, action: str, ok: bool, detail: str = "") -> None:
        try:
            ip = self.client_address[0] if self.client_address else ""
        except Exception:  # noqa: BLE001
            ip = ""
        auditmod.record(self.data_dir, action=action, ok=ok, ip=ip, detail=detail)

    def _handle_upgrade_push(self) -> None:
        """포탈이 푸시한 새 코드 번들(tar.gz)을 적용한다(api_token 인증, 적용 후 재시작)."""
        qs = parse_qs(urlparse(self.path).query)
        tok = (self._current_settings().get("api_token") or "").strip()
        if not tok:
            self._send_json({"ok": False,
                             "reason": "원격 업그레이드는 api_token 설정이 필요합니다."}, status=403)
            return
        if not self._authorized(qs):
            self._send_unauthorized()
            return
        try:
            length = int(self.headers.get("Content-Length", 0))
        except (TypeError, ValueError, OverflowError):
            length = 0
        if length > MAX_BUNDLE_BODY:
            self._send_json({"ok": False, "reason": "번들이 너무 큽니다"}, status=413)
            return
        data = self.rfile.read(length) if length > 0 else b""
        if length > 0 and len(data) < length:
            self._send_json({"ok": False, "reason": "번들이 잘렸습니다"}, status=400)
            return
        if not data:
            self._send_json({"ok": False, "reason": "번들 없음"}, status=400)
            return
        res = upgrademod.upgrade_from_bundle_bytes(
            data, upgrademod.code_dir_of(__file__), __version__)
        self._audit("upgrade_push", bool(res.get("ok")),
                    res.get("version") or res.get("reason") or "")
        self._send_json(res, status=200 if res.get("ok") else 400)
        if res.get("ok"):
            def _later():
                time.sleep(1.0)
                self.controller._restart_for_upgrade()
            threading.Thread(target=_later, name="upgrade-restart", daemon=True).start()

    def _handle_op_password_push(self) -> None:
        """포탈이 푸시한 작업 보호 비밀번호 설정/변경/해제(api_token 인증).

        op_password 가 아니라 api_token(X-Auth-Token)으로 인증한다 — 그래야 포탈이
        엣지 비밀번호를 모르는 상태에서도 설정/변경/해제할 수 있다(/api/upgrade 와 같은 권한 모델).
        """
        qs = parse_qs(urlparse(self.path).query)
        tok = (self._current_settings().get("api_token") or "").strip()
        if not tok:
            self._send_json({"ok": False,
                             "reason": "원격 비밀번호 관리는 api_token 설정이 필요합니다."}, status=403)
            return
        if not self._authorized(qs):
            self._send_unauthorized()
            return
        body = self._read_json_body()
        if self._body_err:
            self._send_json({"ok": False, "reason": self._body_err[1]}, status=self._body_err[0])
            return
        res = self.controller.set_op_password(
            str(body.get("password") or ""), clear=_truthy(body.get("clear")))   # "false" 가 참으로 읽혀 비밀번호가 초기화됐다(37회차)
        self._audit("op_password_push", bool(res.get("ok")), res.get("reason") or "")
        self._send_json(res, status=200 if res.get("ok") else 400)

    def _do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        if cross_site_post(self):
            self._send_json({"ok": False, "reason": "다른 사이트에서 온 요청은 받지 않습니다."}, status=403)
            return
        if self.controller is None:
            self._send_json({"ok": False,
                             "reason": "이 서버는 웹 스캔이 비활성화되어 있습니다."},
                            status=403)
            return
        if path == "/api/upgrade":            # 포탈이 푸시하는 원격 업그레이드(api_token 인증)
            self._handle_upgrade_push()
            return
        if path == "/api/op-password":        # 포탈이 푸시하는 작업 비밀번호 관리(api_token 인증)
            self._handle_op_password_push()
            return
        body = self._read_json_body()
        if self._body_err:
            self._send_json({"ok": False, "reason": self._body_err[1]}, status=self._body_err[0])
            return
        for _k in ("path", "target", "root"):   # 경로 값은 문자열만(배열·숫자면 .strip() 에서 500 이 났다)
            if _k in body and body[_k] is not None and not isinstance(body[_k], str):
                self._send_json({"ok": False, "reason": "%s 는 문자열이어야 합니다." % _k}, status=400)
                return
        try:
            # 작업 잠금 해제: 비밀번호 → 토큰
            if path == "/api/unlock":
                res = self.controller.unlock(body.get("password") or "",
                                             self.client_address[0] if self.client_address else None)
                self._audit("login", res.get("ok"),
                            "" if res.get("ok") else (res.get("reason") or ""))
                self._send_json(res, status=200 if res.get("ok") else 401)
                return
            # 최초 비밀번호 설정(비밀번호가 없을 때만). JSON 본문만 받는다 — 다른 사이트의 폼(CSRF)으로는
            # Content-Type: application/json 을 보낼 수 없다.
            if path == "/api/op-setup":
                if not is_json_ctype(self.headers.get("Content-Type")):
                    self._send_json({"ok": False, "reason": "JSON 요청만 허용"}, status=415)
                    return
                res = self.controller.setup_op_password(body.get("password") or "")
                self._audit("op_setup", bool(res.get("ok")), res.get("reason") or "")
                self._send_json(res, status=200 if res.get("ok") else 400)
                return
            # 인증은 '설정'과 되돌릴 수 없는 작업(삭제·정리·업그레이드 설치 등)에만 — 스캔 시작·중지·재개 등
            # 일반 작업은 자유. 비밀번호가 아직 없으면 need_setup 으로 '처음 비밀번호 만들기'를 유도한다.
            # 토큰은 커스텀 헤더(X-Op-Token)로만 받으므로 다른 사이트(CSRF)가 위조할 수 없다.
            # 지정 경로(mount_bases) 밖 스캔은 로그인 없이(2.20.3) · 확인창도 없이(2.20.4) 시작한다(사용자 요청: "다른 경로를
            # 검색하는 경우도 비밀번호 입력하지 않고 자유롭게", "확인창도 없애기"). 21회차 점검 때 탐색과 같은 등급으로
            # 로그인을 요구했었다 — 지정 경로는 이제 기본 경로(처음 여는 곳)일 뿐 권한 경계가 아니다(SECURITY.md).
            # 찾으면 바로 지우기(2.20.0) — 스캔 시작이지만 끝나면 파일을 지운다: 지우기 시작과 같은 등급(로그인한 사람만)
            _prot = path in OP_PROTECTED_POSTS or (path == "/api/scan/start" and _truthy(body.get("delete_after")))
            if _prot:
                if not self.controller.op_required():
                    self._audit(path, False, "need_setup")
                    self._send_json({"ok": False, "reason": "need_setup", "need_setup": True,
                                     "error": "설정을 쓰려면 먼저 비밀번호를 만드세요."}, status=401)
                    return
                if not self.controller.op_token_valid(self.headers.get("X-Op-Token")):
                    self._audit(path, False, "locked")
                    self._send_json({"ok": False, "reason": "locked", "op_required": True,
                                     "error": "설정을 쓰려면 비밀번호로 로그인하세요."},
                                    status=401)
                    return

            if path == "/api/audit":            # 감사 로그 조회(로그인 필요)
                self._send_json({"ok": True, "events": auditmod.tail(self.data_dir, 300)})
                return
            # 변경 작업 기록 — 처리 '결과'(성공/실패·사유)로 남긴다. 예전엔 처리 전에 무조건 ok 로 남겨,
            # 실패한 작업·없는 경로(404)도 '성공'으로 기록됐다(2026-11 리뷰). _send_json 이 마무리한다.
            self._audit_pending = path
            # 무엇에 대해(경로·스캔 번호) — 예전엔 시작/중지 기록에 대상이 없었다(2026-11 원격 조작 점검). 비밀값 제외.
            self._audit_target = " ".join(
                "%s=%s" % (k, str(body.get(k))[:200]) for k in ("path", "scan_id", "root", "target")
                if isinstance(body, dict) and body.get(k) not in (None, "", []))

            if path == "/api/scan/start":
                target = body.get("path") or ""
                if not isinstance(target, str):     # 배열·숫자 등 → 400(예전엔 500)
                    self._send_json({"ok": False, "reason": "path 는 문자열이어야 합니다."}, status=400)
                    return
                target = target.strip()
                if not target:
                    self._send_json({"ok": False, "reason": "경로를 입력하세요."},
                                    status=400)
                    return
                ofs = body.get("one_file_system")
                result = self.controller.start_scan(
                    target,
                    backend=body.get("backend"),       # None 이면 설정 기본값 사용
                    size_mode=body.get("size_mode"),
                    one_file_system=None if ofs is None else _truthy(ofs),
                    engine=body.get("engine"),
                    confirm_outside=_truthy(body.get("confirm_outside")),
                    auto_restart=_truthy(body.get("auto_restart")),
                    fold_depth=body.get("fold_depth"),   # None 이면 노드 설정값 사용
                    allow_empty=_truthy(body.get("allow_empty")),   # 이전 데이터가 있던 경로가 정말 비었을 때
                    exclude=body.get("exclude"),         # 제외 디렉터리(None 이면 설정 scan_exclude)
                    # '제외해 둔 폴더만 따로 스캔' — 그 폴더 자신에 맞는 규칙은 이 스캔에서 뺀다(1.99.51)
                    excluded_folder=_truthy(body.get("excluded_folder")),
                    mounts=body.get("mounts"),           # 분산 마운트(None=설정대로, 숫자=앞에서 그 수만큼, 0=안 씀)
                    # 파일 찾기(None=설정대로, false=안 함, {"patterns", "case", "mode"}=그 조건)
                    find=body.get("find"),
                    # 찾기만(2.19.0) — 용량 · 폴더 집계 없이 파일만(찾을 이름이 있어야 한다)
                    find_only=_truthy(body.get("find_only")),
                    # 찾으면 바로 지우기(2.20.0) — 확인으로 적은 스캔 경로 · 지울 수의 상한(없어도 된다) · 승인한 접속 주소
                    delete_after=({"confirm": body.get("delete_confirm"), "max": body.get("delete_max"),
                                   "ip": self.client_address[0] if self.client_address else ""}
                                  if _truthy(body.get("delete_after")) else None),
                )
                _st = result.pop("_status", None)
                self._send_json(result, status=_st or (200 if result.get("ok") else 400))
                return

            if path == "/api/mountspeed/run":          # 마운트 속도(2.21.0) — 지금 측정(한 번에 한 회차)
                _ps = body.get("paths")
                res = self.controller.mountspeed.start(
                    "manual", [p for p in _ps if isinstance(p, str)] if isinstance(_ps, list) else None)
                _st = res.pop("_status", None)
                self._send_json(res, status=_st or 200)
                return

            if path.startswith("/api/check/"):         # 내용 점검(2.14.0) — 시작·멈춤·이어 하기·그만두기·기록 지우기
                _op = path[len("/api/check/"):]
                _ip = self.client_address[0] if self.client_address else ""
                _rid = body.get("id") if isinstance(body.get("id"), str) else None
                if _op == "start":
                    res = self.controller.check_start(body, _ip)
                elif _op in ("pause", "resume", "cancel"):
                    res = self.controller.contentcheck.op(_op, _rid, ip=_ip)
                elif _op == "delete":
                    res = self.controller.contentcheck.delete(_rid, ip=_ip)
                else:
                    res = {"ok": False, "_status": 404, "reason": "unknown_endpoint"}
                _st = res.pop("_status", None)
                self._send_json(res, status=_st or (200 if res.get("ok") else 400))
                return

            if path.startswith("/api/find/delete/"):   # 찾은 파일 지우기 — 준비(세기)·시작·멈춤·이어하기·그만두기
                _op = path[len("/api/find/delete/"):]
                _ip = self.client_address[0] if self.client_address else ""
                if _op == "prepare":
                    res = self.controller.find_delete_prepare(body, _ip)
                elif _op in ("start", "pause", "resume", "cancel", "plan"):
                    res = self.controller.find_delete_op(_op, body, _ip)
                elif _op == "dry":               # 모의 실행(지우지 않음) 시작
                    res = self.controller.find_delete_dry(body, _ip)
                elif _op == "dry/cancel":        # 모의 실행 그만두기(누구나 — 멈추는 쪽은 막지 않는다)
                    res = self.controller.finddry.cancel(body.get("job") if isinstance(body.get("job"), str) else None,
                                                         ip=_ip)
                else:
                    res = {"ok": False, "_status": 404, "reason": "unknown_endpoint"}
                _st = res.pop("_status", None)
                self._send_json(res, status=_st or (200 if res.get("ok") else 400))
                return

            if path in ("/api/find/export/save", "/api/find/export/save/cancel"):   # 찾은 목록을 서버의 디스크에 저장(2.9.0)
                _ip = self.client_address[0] if self.client_address else ""
                if path.endswith("/cancel"):     # 그만두기(누구나 — 멈추는 쪽은 막지 않는다)
                    res = self.controller.findsave.cancel(body.get("job") if isinstance(body.get("job"), str) else None,
                                                          ip=_ip)
                else:
                    res = self.controller.find_export_save(body, _ip)
                _st = res.pop("_status", None)
                self._send_json(res, status=_st or (200 if res.get("ok") else 400))
                return

            if path == "/api/find/probe":     # 저장 폴더를 쓸 수 있는지 확인(설정 화면, 로그인 필요)
                # kind="export": 내보내기 폴더(2.9.0) · 그 밖: 찾은 목록 저장 폴더. dir 을 비우면 지금 쓰는 폴더
                _fd = body.get("dir")
                _fd = _fd.strip() if isinstance(_fd, str) else ""
                _fd = _fd or (self.controller.find_export_dir() if body.get("kind") == "export"
                              else self.controller.find_base_dir())
                res = findmod.probe_dir(_fd)
                res["dir"] = _fd
                self._send_json(res, status=200 if res.get("ok") else 400)
                return

            if path == "/api/mounts/check":   # 분산 마운트 확인 — 이 스캔 경로와 같은 폴더인지(설정 화면, 로그인 필요)
                _mp = body.get("path")
                _mp = _mp.strip() if isinstance(_mp, str) else ""
                _ml = body.get("mounts")
                if _ml is None:
                    _ml = self.controller.settings.get("node_mounts") or []
                _me = mountsmod.validate(_ml)
                if _me:
                    self._send_json({"ok": False, "reason": _me}, status=400)
                    return
                if not _mp:
                    self._send_json({"ok": False, "reason": "확인할 스캔 경로를 입력하세요."}, status=400)
                    return
                _ok, _why = self.controller.path_allowed(os.path.abspath(_mp))
                if not _ok:
                    self._send_json({"ok": False, "reason": _why}, status=400)
                    return
                res = mountsmod.equivalents(os.path.abspath(_mp), _ml)
                res["ok"] = True
                self._send_json(res)
                return

            if path == "/api/benchmark-workers":
                # 후보 스레드 수로 짧게 시범 탐색(블로킹 ~수십 초, 스레드 서버라 무방)
                res = self.controller.benchmark_workers(
                    path=(body.get("path") or "").strip() or None,
                    candidates=body.get("candidates"),
                    budget=body.get("budget", 5.0),
                )
                self._send_json(res, status=200 if res.get("ok") else 400)
                return

            if path == "/api/benchmark-workers/start":
                # 백그라운드 시작 → /api/benchmark-workers/status 로 단계별 폴링
                res = self.controller.benchmark_start(
                    path=(body.get("path") or "").strip() or None,
                    candidates=body.get("candidates"),
                    budget=body.get("budget", 5.0),
                    mem_factor=body.get("mem_factor", 2.0),
                )
                self._send_json(res, status=200 if res.get("ok") else 400)
                return

            if path in ("/api/gentest/validate", "/api/gentest/start"):
                try:   # 숫자가 아니면 400(예전엔 int() 변환 중 500)
                    kw = dict(
                        path=(body.get("path") or "").strip(),
                        n_dirs=int(body.get("n_dirs", 0) or 0), n_subdirs=int(body.get("n_subdirs", 0) or 0),
                        n_files=int(body.get("n_files", 0) or 0), file_size=int(body.get("file_size", 0) or 0),
                    )
                except (TypeError, ValueError, OverflowError):
                    self._send_json({"ok": False, "reason": "개수·크기는 정수여야 합니다."}, status=400)
                    return
                if path == "/api/gentest/validate":
                    res = self.controller.gentest_validate(**kw)
                else:
                    res = self.controller.gentest_start(**kw)
                self._send_json(res, status=200 if res.get("ok") else 400)
                return

            if path == "/api/gentest/stop":
                self._send_json(self.controller.gentest_stop())
                return

            if path == "/api/autotune/start":
                # 오토튜닝 측정 시작 → 완료 후 best 로 본 스캔 자동 시작(then_scan)
                res = self.controller.autotune_start(
                    path=(body.get("path") or "").strip() or None,
                    secs=body.get("secs"),
                    then_scan=_truthy(body.get("then_scan", True)),
                    confirm_outside=_truthy(body.get("confirm_outside")),
                    one_file_system=(None if body.get("one_file_system") is None
                                     else _truthy(body.get("one_file_system"))),
                    find=body.get("find"),      # 파일 찾기(본 스캔에 그대로 넘긴다)
                )
                self._send_json(res, status=200 if res.get("ok") else 400)
                return

            if path == "/api/autotune/stop":
                self._send_json(self.controller.autotune_stop())
                return

            if path == "/api/upgrade/check":     # 지금 인터넷에서 최신 버전 확인
                self._send_json(self.controller.upgrade_check()
                                if self.controller else {"ok": False})
                return
            if path == "/api/upgrade/install":   # 지금 최신 버전 다운로드·설치·재시작
                self._send_json(self.controller.upgrade_install()
                                if self.controller else {"ok": False})
                return

            if path == "/api/analyze/start":
                res = self.controller.analyze_start(
                    path=(body.get("path") or "").strip() or None,
                    max_depth=body.get("max_depth", 0),
                    dir_limit=body.get("limit", 0),
                    time_budget=body.get("timeout", 0.0),
                    workers=body.get("workers", 8),
                )
                self._send_json(res, status=200 if res.get("ok") else 400)
                return

            if path == "/api/analyze/stop":
                self._send_json(self.controller.analyze_stop())
                return

            if path == "/api/troubleshoot/history/clear":
                self._send_json(self.controller.troubleshoot_history_clear())
                return

            if path == "/api/scan/live-snapshot":      # 진행 중 스캔의 '지금까지 결과' 만들기(스캔은 계속)
                sid = parse_scan_id(body.get("scan_id"))
                if sid is None:
                    self._send_json({"ok": False, "reason": "scan_id 필요"}, status=400)
                    return
                if not (0 < sid < 2 ** 63):
                    self._send_json({"ok": False, "reason": "scan_id 범위가 올바르지 않습니다"}, status=400)
                    return
                res = self.controller.live_snapshot_start(sid)
                self._send_json(res, status=200 if res.get("ok") else 400)
                return

            if path == "/api/scan/skip":   # 스캔 중 폴더 하나 건너뛰기(중지·재개와 같은 등급 — 로그인 없이)
                scan_id = parse_scan_id(body.get("scan_id"))
                if scan_id is None or not (0 < scan_id < 2 ** 63):
                    self._send_json({"ok": False, "reason": "scan_id 필요(정수)"}, status=400)
                    return
                res = self.controller.skip_dir(scan_id, body.get("path"), force=_truthy(body.get("force")))
                self._audit(path, bool(res.get("ok")), "#%s %s" % (scan_id, str(body.get("path"))[:200]))
                self._send_json(res, status=200 if res.get("ok") else 400)
                return

            if path in ("/api/scan/stop", "/api/scan/resume", "/api/scan/delete",
                        "/api/scan/partial-aggregate"):
                # 정수(또는 숫자만 든 문자열)만 — true·2.9·'3 ' 을 1·2·3번 스캔으로 받아 엉뚱한 스캔을 지웠다(22회차 점검)
                scan_id = parse_scan_id(body.get("scan_id"))
                if scan_id is None:
                    self._send_json({"ok": False, "reason": "scan_id 필요(정수)"}, status=400)
                    return
                if not (0 < scan_id < 2 ** 63):   # SQLite 정수 범위 밖이면 DB 조회에서 500 이 났다(2026-11 퍼징)
                    self._send_json({"ok": False, "reason": "scan_id 범위가 올바르지 않습니다"}, status=400)
                    return
                if path == "/api/scan/stop":
                    res = self.controller.stop_scan(scan_id)
                elif path == "/api/scan/resume":
                    res = self.controller.resume_scan(scan_id)
                elif path == "/api/scan/partial-aggregate":
                    res = (self.controller.partial_aggregate_stop(scan_id) if body.get("stop")
                           else self.controller.partial_aggregate_scan(scan_id))
                else:
                    res = self.controller.delete_scan(scan_id)
                self._send_json(res, status=200 if res.get("ok") else 400)
                return

            if path == "/api/prune":
                kpr, otd = body.get("keep_per_root"), body.get("older_than_days")
                try:      # 숫자(또는 비움)만 — 예전엔 "x"·{} 가 비교 중 500
                    kpr = None if kpr in (None, "") else int(kpr)
                    otd = None if otd in (None, "") else float(otd)
                    if (kpr is not None and kpr < 0) or (otd is not None and not (otd >= 0)):
                        raise ValueError
                except (TypeError, ValueError, OverflowError):
                    self._send_json({"ok": False, "reason": "keep_per_root·older_than_days 는 0 이상의 숫자여야 합니다."},
                                    status=400)
                    return
                res = self.controller.prune(keep_per_root=kpr, older_than_days=otd)
                self._send_json(res)
                return

            if path == "/api/settings":
                result = self.controller.update_settings(body.get("settings") or body)
                self._send_json(result, status=200 if result.get("ok") else int(result.pop("_status", 403)))
                return

            if path == "/api/report/weekly/send":  # 주간 사용량 보고를 지금 보내기(2.24.0 — 예약 기록은 바꾸지 않는다)
                res = self.controller.weekly_report_send(scheduled=False, ip=self.client_address[0])
                self._send_json(res, status=200)
                return

            if path == "/api/schedules/stagger":
                cur = list(self.controller.settings.get("schedules", []))
                staggered = setmod.stagger_schedules(cur)
                # 시차 배치는 서버가 last_run 을 일부러 바꾸는 저장 — 런타임 병합으로 되돌리지 않는다(1.99.41 회귀)
                res = self.controller.update_settings({"schedules": staggered}, merge_runtime=False)
                if res.get("ok"):
                    # 시차 배치는 간격형(분·시간) 예약만 — 일·주·월 예약까지 세어 '4개 배치함'처럼 부풀었다(29회차 점검)
                    res["staggered"] = sum(1 for s in staggered if s.get("enabled", True)
                                           and s.get("unit") in ("minute", "hour"))
                self._send_json(res, status=200 if res.get("ok") else 403)
                return

            self._send_json({"ok": False, "reason": "unknown_endpoint"}, status=404)
        except ConnectionError:
            pass  # 클라이언트가 응답 도중 연결을 끊음 — 무시
        except Exception as exc:
            self._send_json({"ok": False, "error": str(exc)}, status=500)


def _warn_if_insecure(host: str, controller: "ScanController") -> None:
    """비루프백 주소에 '무인증'으로 기동하면 stderr 로 보안 경고를 출력한다.

    --host 0.0.0.0(기본)처럼 외부에 노출되는데 작업 보호 비밀번호도 없으면
    네트워크에서 접근 가능한 누구나 스캔 시작·설정 변경을 할 수 있어 위험하다.
    경고만 하고 기동은 막지 않는다(신뢰망 LAN 운영을 방해하지 않기 위해).
    """
    if host in ("127.0.0.1", "localhost", "::1", ""):
        return
    if (controller.settings.get("op_password") or "").strip():
        return
    lines = [
        "",
        "  ⚠  보안 경고: 비루프백 주소(%s)에 '작업 보호 비밀번호 없이' 기동합니다." % host,
        "     임시 비밀번호(info.MD)도 만들지 못해, 설정은 '처음 들어온 사람'이 비밀번호를 정하게 됩니다.",
        "     실행 폴더 쓰기 권한을 확인하거나, 바로 대시보드 '설정'에서 비밀번호를 만드세요.",
        "     공개망/비신뢰망이라면 다음을 권장합니다:",
        "       - --host 127.0.0.1 로 묶고 리버스 프록시(HTTPS/인증)나 SSH 터널 사용",
        "       - 대시보드 '설정'에서 작업 보호 비밀번호 지정",
        "       - 설정 편집을 막으려면 --lock-settings",
        "       - 스캔 허용 경로를 제한하려면 --mount-base <경로>",
        "",
    ]
    sys.stderr.write("\n".join(lines) + "\n")
    sys.stderr.flush()


def serve(data_dir: str, host: str = "0.0.0.0", port: int = 8765, *,
          initial_settings=None, enable_scan: bool = True,
          lock_settings: bool = False, auto_op_password: bool = False) -> ThreadingHTTPServer:
    """대시보드 HTTP 서버를 만들고 반환한다(호출 측에서 serve_forever).

    data_dir 아래의 manager.db(전체 관리)와 scans/ 의 per-run DB(상세)를 읽는다.
    enable_scan=True 이면 웹에서 스캔을 시작/중지할 수 있다.
    initial_settings(CLI 플래그 등)는 settings.json 이 아직 없을 때만 초기값으로
    저장되며, 이후에는 대시보드에서 편집한 settings.json 이 우선한다.
    lock_settings=True 이면 웹에서 설정 편집을 막는다.
    auto_op_password=True(실서버 기동 — CLI serve/run)면 관리 비밀번호가 없을 때 임시 비밀번호를 실행 디렉터리
    info.MD 에 만든다(결과는 httpd.op_temp_made). 테스트의 serve() 는 기본 False 라 저장소에 파일을 남기지 않는다.
    httpd.controller 로 컨트롤러에 접근한다.
    """
    # 정체 시 현장 진단용: kill -USR1 <pid> 로 전체 스레드의 파이썬 스택을
    # stderr(journalctl)에 덤프한다 — py-spy 없이 "지금 어느 줄에서 도는지" 확인.
    try:
        import faulthandler
        import signal as _signal
        if hasattr(_signal, "SIGUSR1"):
            faulthandler.register(_signal.SIGUSR1, all_threads=True)  # novermin
    except Exception:
        pass

    mgrmod.init_manager(data_dir)
    if initial_settings:
        setmod.seed_if_absent(data_dir, initial_settings)
    controller = (ScanController(data_dir, lock_settings=lock_settings)
                  if enable_scan else None)
    op_temp_made = None
    if controller is not None:
        controller._clean_snapshots()  # 지난 실행이 남긴(진행 중이 아닌 스캔의) 스냅샷 정리
        controller.start_scheduler()   # 예약 스캔 스케줄러 시작
        if auto_op_password:           # 경고보다 먼저 — 임시 비밀번호가 생기면 '비밀번호 없음' 경고는 불필요
            op_temp_made = controller.ensure_op_password()
        _warn_if_insecure(host, controller)
    handler = type("BoundHandler", (DashboardHandler,),
                   {"data_dir": data_dir, "controller": controller,
                    "bound_host": host, "bound_port": port})
    httpd = ThreadingHTTPServer((host, port), handler)
    httpd.controller = controller  # run 모드에서 초기 스캔 시작/정리에 사용
    httpd.op_temp_made = op_temp_made   # 이번 기동에 임시 비밀번호를 만들었으면 {info_path, password}
    return httpd
