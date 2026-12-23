"""pscan — 멀티프로세스 병렬 스캔 PoC (GIL/단일 락 직렬화 회피).

진단 결론: 기존 스레드 스캐너는 **GIL + 단일 `_dlock` + 단일 DB 커넥션**으로
직렬화돼 8 워커가 사실상 1~2개 속도(≈1,000 stat/s)에 묶였다. 이 PoC는 **스레드가
아니라 프로세스**로 분리해 각 프로세스가 자기 GIL로 진짜 병렬 실행되는지(=처리량이
프로세스 수에 비례하는지)를 보인다.

핵심 설계:
  1) 루트의 **1단계 자식 디렉터리를 작업 단위**로 쪼갠다(서로 disjoint → 중복 없음).
  2) 각 단위를 **별도 프로세스**(ProcessPoolExecutor)가 재귀로 훑어 용량/파일/디렉터리
     수를 집계한다. 프로세스 간 공유 락이 없다(각자 결과만 반환).
  3) **멀티노드**: node_mounts 가 주어지면 각 단위 경로의 루트 접두사를 노드 마운트로
     라운드로빈 치환 → 같은 아이실론을 **여러 노드로 동시 접근**해 메타데이터 부하 분산.
  4) 코디네이터가 루트 직속 파일 + 단위별 결과를 합산한다.

하드링크(1.99.41): native 와 같은 정책 — 용량은 inode 당 한 번, 파일 수는 링크마다. 단위 안에서는
(dev, ino) 집합으로, 단위 사이는 '단위 안에서 링크를 다 못 본 inode' 목록을 코디네이터가 모아 두 번째부터
차감한다(예전엔 중복 제거가 없어 스냅샷/백업 트리가 몇 배로 부풀었다 — 재현 6.9배). one_file_system(-x)도
native 처럼 다른 파일시스템 디렉터리를 세지도 내려가지도 않는다(예전엔 무시해 하위 마운트까지 합산).
한계: 1단계 분할이라 한 자식이 거대하면 그 프로세스가 straggler 가 된다(적응형 분할로 완화).
"""

import bisect
import os
import sys
import threading
import time
from typing import Callable, List, Optional

from . import excludes as _excl
from . import findfiles as _find

# 마운트·전송 문제로 볼 오류 번호 — 권한 없음·없는 파일처럼 '어느 마운트로 가도 같은' 오류와 구분한다. 분산 마운트로 훑던
# 단위에서 나오면 그 단위의 값은 버리고 기본 경로로 다시 훑는다(스캔 도중 죽은 마운트의 작은 값을 받아들이지 않게 —
# 2.0.0 리뷰). ESTALE 은 뺀다: 훑는 사이 지워진 파일에서도 흔하다(단위 루트가 그러면 목록 실패로 따로 잡힌다).
import errno as _errno
# 분산 마운트 장애로 보는 오류(그 단위를 기본 경로로 다시 훑는다 — 이 판정에만 쓴다). EINVAL(2.24.1): 실제 NFS 에서 잰 것 —
# 노드 주소로 가는 길이 막히면(blackhole 경로) 열려 있던 연결은 응답 없이 기다리다(~180초) 끊기고, 다시 연결하려는 호출은
# EINVAL 로 끝났다. 목록에 없어 도중에 끊긴 하위 폴더가 보통 읽기 오류로 세져 그 아래 파일이 빠졌다(파일 125개).
_MOUNT_ERRNOS = frozenset(getattr(_errno, _n) for _n in (
    "EIO", "ETIMEDOUT", "ENOTCONN", "ECONNRESET", "ECONNREFUSED", "EHOSTDOWN", "EHOSTUNREACH",
    "ENETDOWN", "ENETUNREACH", "ENXIO", "ENODEV", "EREMOTEIO", "EINVAL") if hasattr(_errno, _n))


def _mount_trouble(exc) -> bool:
    return getattr(exc, "errno", None) in _MOUNT_ERRNOS


def _entry_bytes(st, size_mode: str) -> int:
    if size_mode == "apparent":
        return st.st_size
    # disk 점유(du 기본): 512B 블록 단위
    return getattr(st, "st_blocks", 0) * 512


# ---- 워커(자식 프로세스) → 부모 진행 보고 ----
# 부모가 parallel_scan 에서 큐를 만들어 모듈 전역에 두면 fork 로 뜬 자식이 그대로 물려받는다
# (spawn 방식이면 None 이라 보고를 건너뛴다 — 동작엔 영향 없음). 작업 단위가 끝날 때만이 아니라
# 큰 디렉터리 안에서도 REPORT_FILES 파일 또는 REPORT_SECS 초마다 (pid, 단위 경로, 파일 수, 바이트,
# 현재 디렉터리) 를 보내, 부모가 워커별 진행/현재 경로를 화면에 배치로 반영한다.
_PROG_Q = None
_PROG_LAST = [0.0]
# ---- 작업 분배(2.4.0): 노는 워커가 생기면 '아직 열지 않은 폴더가 가장 많은' 워커가 그 일부를 넘긴다 ----
# 워커는 자기 칸(공유 메모리)에 지금 맡은 단위 번호(useq)·시작 시각·아직 열지 않은 폴더 수(pend)를 적는다. 코디네이터는
# 넘겨줄 단위가 없는데 노는 프로세스가 있으면 pend 가 가장 큰 워커의 칸에 '넘겨 달라'(ask=그 단위 번호, need=개수)를 쓴다.
# 그 워커는 할 일 목록에서 가장 얕은 폴더(가장 큰 하위 트리) need 개를 떼어 진행 큐로 보내고 **하던 일을 계속한다**.
# 코디네이터는 받은 폴더를 새 단위로 만들어(저장분에 '넘겨준 단위' 번호와 함께) 노는 워커에게 준다.
# 예전(1.99.50~2.3)엔 노는 프로세스가 있으면 2초 넘게 돈 **모든** 단위가 남은 폴더를 **전부** 돌려보내고 끝냈다 — 2초가
# 지나야 해서 그 사이 프로세스가 놀았고(측정: 한쪽으로 쏠린 트리에서 8개 중 2개가 1.7초), 끝 무렵 짧은 단위만 남으면
# 아예 나뉘지 않았다(무거운 하위 폴더 둘 — 마지막 1.3초를 1개가 혼자).
# 넘겨준 폴더는 넘긴 단위가 다시 훑을 때(마운트 장애로 기본 경로로 다시·중지 뒤 재개) 건너뛴다(gave_skip) — 두 번 세지 않는다.
GIVE_MIN_SECS = 0.1         # 단위가 이만큼 돈 뒤에만 넘겨 달라고 한다(곧 끝날 단위를 쪼개지 않게 — 단위 수에 따라 늘림)
DIST_TOPS = 12              # 진행 보고의 '하위 폴더별 분배' 표에 싣는 1단계 폴더 수(나머지는 한 줄로 묶는다)
DIST_EVENTS = 8             # 〃 '방금 넘겨받은 일' 기록 수
GIVE_MAX = 64               # 한 번에 넘기는 폴더 수 상한(노는 워커 수가 더 많으면 그만큼) — 넘긴 폴더는 하나하나 단위(저장 행)가 된다
ASK_TTL = 3.0               # '넘겨 달라' 요청을 이만큼 기다려도 답이 없으면(큰 폴더 하나를 오래 읽는 중) 없던 것으로 보고 다른 워커에게
DIST_SECS = 2.0             # 분배 현황을 새로 세는 간격(초) — 1단계 폴더가 아주 많을 수 있어 매번 세지 않는다


def _give_msg(unit: str, useq: int, dirs: list) -> bool:
    """넘겨줄 폴더를 코디네이터에게 보낸다(진행 큐). 못 보내면 False — 그 폴더는 넘기지 않고 이 워커가 그대로 훑는다."""
    q = _PROG_Q
    if q is None:
        return False
    try:
        q.put_nowait(("give", unit, int(useq), list(dirs)))
        return True
    except Exception:  # noqa: BLE001
        return False


REPORT_FILES = 4096
REPORT_SECS = 2.0
# 분산 마운트 응답 확인(2.24.1) — 스캔하는 동안 이 초마다 각 마운트에 제한 시간(HUNG_PROBE_TIMEOUT) 있는 statvfs 를 보낸다.
# 답하지 않는 마운트엔 새 단위를 보내지 않는다. 실제 NFS(hard)에서 잰 것: 노드 하나가 답하지 않으면 그 마운트의 단위는 오류 없이
# 멈추고, 끝난 워커가 다음 단위를 받으며 차례로 그 마운트로 가 몇 초 만에 **모든 워커**가 거기서 멈췄다(진행 150초 동안 0).
HUNG_PROBE_SECS = 5.0
HUNG_PROBE_TIMEOUT = 3.0
XP_UNIT_MAX = 500           # 작업 단위 하나가 경로까지 돌려주는 제외 폴더 수 상한(수는 정확히 센다)

# ---- 스캔 중 건너뛰기(2.0.1) ----
# 코디네이터가 '건너뛸 폴더' 목록을 공유 메모리에 쓰고 세대 번호를 올린다(fork 로 물려받음). 워커는 폴더를 열 때와
# 목록을 읽는 중(0.5초마다) 세대 번호만 보고(값 하나 읽기 — 싸다), 바뀌었으면 목록을 다시 읽는다.
# 건너뛰는 것은 '정확히 그 폴더'다: 목록을 읽는 중이면 거기서 센 값·찾은 하위를 버리고, 아직 열지 않았으면 열지 않는다
# → 그 폴더는 '센 것 없음'(처음부터 제외한 것과 같다). 이미 목록을 다 읽은 폴더는 건너뛰지 않는다 — 하위 폴더만 빼면
# 그 폴더가 일부만 세어져, 나중에 따로 스캔한 값을 합계에 더할 때 어긋난다(2.0.1 리뷰).
# 공유 상태는 스캔마다 따로 둔다(_SKIP_REG[토큰]) — 서로 다른 스캔이 동시에 돌아도 섞이지 않게.
#   gen·len·buf : 건너뛸 경로 목록(줄바꿈으로 이은 UTF-8, 스캔 루트 기준 경로)
#   pids·enter·beat·plen·pbuf : 워커마다 '지금 연 폴더'와 그 시각·마지막으로 살아 있던 시각(단조 시계).
#     폴더를 열기 직전에 쓰므로(간격 제한 없음) 폴더 안에서 응답이 멈추면 이 칸이 그 폴더를 가리킨다 — 큐로 보내는
#     진행 보고는 간격 제한이 있어 '멈춘 폴더'가 아닌 직전 폴더를 가리킬 수 있었다(2.0.1 리뷰).
_SKIP_REG: dict = {}
_MY_SLOT: dict = {}         # 이 프로세스가 맡은 워커 칸(토큰 → 번호)
SKIP_BUF_SIZE = 65536       # 건너뛸 경로 목록 크기 상한
SLOT_PATH = 4096            # 워커 칸의 경로 크기(넘는 경로는 비워 둔다 — 감지에서 빠진다)
SPLIT_LIST_MAX = 200000     # 처음 나눌 때 코디네이터가 한 폴더에서 읽는 항목 수 상한(넘으면 워커에게 통째로)
SPLIT_LIST_SECS = 2.0       # 〃 시간 상한(초) — 느린·응답 없는 폴더는 여기서 걸린다


def _bind_worker(opts) -> None:
    """워커 프로세스가 '자기 스캔'의 진행 큐를 쓰게 한다. 큐는 fork 때 모듈 전역으로 물려받는데,
    풀은 워커를 필요할 때 띄우므로(파이썬 3.9+) 그 사이 다른 스캔이 전역을 바꿨으면 엉뚱한 스캔의 것을 물려받는다
    (서로 다른 경로를 동시에 스캔할 때 — 진행 보고·건너뜀 알림이 다른 스캔 큐로 갔다). 스캔별 등록부에서 다시 잡는다."""
    global _PROG_Q
    tok = _opt(opts, "skip_token", None)
    sh = _SKIP_REG.get(tok) if tok else None
    if sh is None or _MY_SLOT.get("bound") == tok:
        return
    try:
        import multiprocessing
        if multiprocessing.current_process().name == "MainProcess":
            return                              # 서버(코디네이터) 자신의 전역은 건드리지 않는다
    except Exception:  # noqa: BLE001
        return
    _MY_SLOT["bound"] = tok
    if "q" in sh:
        _PROG_Q = sh["q"]


def _skip_shared(ctx, nprocs: int) -> dict:
    """스캔 하나의 건너뛰기 공유 메모리(코디네이터가 풀을 만들기 전에 준비 — fork 로 물려받는다)."""
    n = max(1, int(nprocs))
    return {"n": n, "gen": ctx.RawValue("i", 0), "len": ctx.RawValue("i", 0), "buf": ctx.RawArray("c", SKIP_BUF_SIZE),
            "pids": ctx.RawArray("i", n), "enter": ctx.RawArray("d", n), "beat": ctx.RawArray("d", n),
            "plen": ctx.RawArray("i", n), "pbuf": ctx.RawArray("c", n * SLOT_PATH), "lock": ctx.Lock(),
            "flag": ctx.RawArray("i", n),        # 1 = 직속 파일만 세는 단위(펼친 부모)
            "seq": ctx.RawArray("q", n),         # 칸을 쓰는 동안 홀수 — 읽는 쪽이 '쓰는 중'·'그 사이 바뀜'을 알아챈다
            # 작업 분배(2.4.0) — 워커가 쓴다: 지금 단위 번호(0=없음)·시작 시각(단조)·아직 열지 않은 폴더 수
            "useq": ctx.RawArray("q", n), "ustart": ctx.RawArray("d", n), "pend": ctx.RawArray("q", n),
            # 코디네이터가 쓴다: '넘겨 달라' — 그 단위 번호일 때만 따른다(늦게 닿은 요청이 다음 단위를 쪼개지 않게)·개수
            "ask": ctx.RawArray("q", n), "need": ctx.RawArray("i", n)}


_SLOT_WLOCK = threading.Lock()   # 스레드판은 한 프로세스의 여러 스레드가 같은 칸을 쓴다 — 순번이 엇갈리지 않게


def _reset_slot_lock() -> None:
    """fork 로 생긴 워커는 새 잠금으로 시작한다(부모의 다른 스레드가 잠근 채로 물려받으면 영영 풀리지 않는다)."""
    global _SLOT_WLOCK
    _SLOT_WLOCK = threading.Lock()


def _forget_parent_pools() -> None:
    """fork 로 생긴 프로세스는 부모의 프로세스 풀(ProcessPoolExecutor)들을 깨우지 않는다(2.18.1).
    파이썬 3.9+ 는 프로세스가 끝날 때(threading._shutdown — fork 된 워커도 multiprocessing 이 부른다)
    concurrent.futures.process._python_exit 로 '알고 있는 풀 관리 스레드'를 모두 깨우는데, 그 목록
    (_threads_wakeups)과 깨우기 잠금을 fork 때 부모에게서 그대로 물려받는다. 서로 다른 경로의 pscan 이 함께 돌면
    부모에 풀이 여럿이고, 다른 스캔의 스레드가 그 잠금을 쥔 순간 fork 되면 워커는 일을 다 끝내고도 나가는 길에서
    영영 기다린다 → 코디네이터의 shutdown 이 워커를 기다리다 스캔이 '집계 중'에 멈춘다(측정: 스캔 셋을 함께 — 되풀이
    25~30번에 한 번, 워커 스택 = _python_exit → _ThreadWakeup.wakeup 의 잠금). 자식에는 부모의 관리 스레드가 없으니
    (스레드는 fork 를 넘어오지 않는다) 깨울 대상도 없다 — 목록을 비운다. 이미 불러온 모듈일 때만(fork 처리 안에서 import 하지 않는다)."""
    cfp = sys.modules.get("concurrent.futures.process")
    tw = getattr(cfp, "_threads_wakeups", None) if cfp is not None else None
    if tw is not None:
        try:
            tw.clear()
        except Exception:  # noqa: BLE001
            pass


def _after_fork_child() -> None:
    _reset_slot_lock()
    _forget_parent_pools()


if hasattr(os, "register_at_fork"):     # 파이썬 3.7+
    os.register_at_fork(after_in_child=_after_fork_child)


def _slot_write(sh, i: int, data, direct: bool = False) -> None:
    """칸 i 에 '지금 연 폴더'(data: 경로 바이트, None 이면 비움)를 쓴다. 쓰는 동안 순번을 홀수로 두고 끝나면 짝수로
    올린다. 예전엔 길이만 0 으로 내렸다 올렸는데, 길이가 같은 두 경로가 이어지면 읽는 쪽이 '옛 경로 + 새 표시(직속
    여부·들어간 시각)'를 한 묶음으로 받았다(2.0.1 CI 에서 발견 — 강제 건너뛰기가 '직속만'을 잘못 고를 수 있는 값)."""
    with _SLOT_WLOCK:
        seq = sh["seq"]
        seq[i] = seq[i] | 1
        try:
            if data is None:
                sh["plen"][i] = 0
            else:
                sh["flag"][i] = 1 if direct else 0
                sh["pbuf"][i * SLOT_PATH:i * SLOT_PATH + len(data)] = data
                now = time.monotonic()
                sh["enter"][i] = now
                sh["beat"][i] = now
                sh["plen"][i] = len(data)
        finally:
            seq[i] = (seq[i] | 1) + 1


def _slots_snapshot(sh) -> list:
    """워커들이 지금 연 폴더 [{pid, dir(스캔 루트 기준), in_secs(그 폴더에 머문 시간), stale_secs(마지막 소식 뒤)}]."""
    out = []
    if sh is None:
        return out
    now = time.monotonic()
    try:
        seq = sh["seq"]
        for i in range(sh["n"]):
            for _try in range(3):                   # 쓰는 중이거나 읽는 사이 바뀌었으면 다시(그래도 안 되면 다음 보고에)
                s1 = seq[i]
                if s1 & 1:
                    continue
                n = sh["plen"][i]
                if n <= 0:
                    break
                raw = sh["pbuf"][i * SLOT_PATH:i * SLOT_PATH + n]
                direct, t_in, t_beat = bool(sh["flag"][i]), sh["enter"][i], sh["beat"][i]
                if seq[i] != s1:
                    continue
                out.append({"pid": int(sh["pids"][i]), "dir": raw.decode("utf-8", "surrogateescape"), "direct": direct,
                            "in_secs": max(0.0, now - t_in), "stale_secs": max(0.0, now - max(t_beat, t_in))})
                break
    except Exception:  # noqa: BLE001
        pass
    return out


class _Skips:
    """워커 쪽 건너뛰기 상태. lroot/mroot: 분산 마운트로 훑을 때 훑는 경로 → 스캔 루트 기준 경로로 바꾸는 접두사.
    limit: 한 폴더의 목록 읽기 시간 제한(초, 0=없음 — 넘으면 스스로 건너뛴다)."""
    __slots__ = ("gen", "paths", "lroot", "mroot", "limit", "roots", "dropped", "unit", "sh", "slot", "useq")

    def __init__(self, opts, unit: str = "") -> None:
        self.gen = 0
        self.paths = frozenset()
        self.lroot = str(_opt(opts, "lroot", "") or "").rstrip("/")
        self.mroot = str(_opt(opts, "mroot", "") or "").rstrip("/")
        self.limit = float(_opt(opts, "dir_secs", 0) or 0)
        self.roots = set()          # 이 단위에서 건너뛴 것으로 남긴 폴더(스캔 루트 기준 경로)
        self.dropped = []           # [(훑던 경로, 사유)] — 앞 XP_UNIT_MAX 개(수는 호출한 쪽이 센다)
        self.unit = unit
        tok = _opt(opts, "skip_token", None)
        self.sh = _SKIP_REG.get(tok) if tok else None
        self.slot = None
        if self.sh is not None:
            self.slot = _MY_SLOT.get(tok, -1)
            if self.slot == -1:                     # 이 프로세스의 칸을 한 번만 정한다
                self.slot = None
                try:
                    pid = os.getpid()
                    with self.sh["lock"]:
                        pids = self.sh["pids"]
                        for i in range(self.sh["n"]):
                            if pids[i] == pid:
                                self.slot = i
                                break
                            if pids[i] == 0 and self.slot is None:
                                self.slot = i
                        if self.slot is not None:
                            pids[self.slot] = pid
                except Exception:  # noqa: BLE001
                    self.slot = None
                _MY_SLOT[tok] = self.slot
        # 작업 분배: 이 칸에 지금 맡은 단위 번호·시작 시각을 적는다(코디네이터가 어느 1단계 폴더에 몇 명이 붙었는지·
        # 누구에게 넘겨 달라고 할지 본다). 번호가 없으면(분배 끔·단독 호출) 넘기지 않는다.
        self.useq = int(_opt(opts, "useq", 0) or 0)
        if self.useq and self.sh is not None and self.slot is not None and "useq" in self.sh:
            try:
                self.sh["pend"][self.slot] = 0
                self.sh["ustart"][self.slot] = time.monotonic()
                self.sh["useq"][self.slot] = self.useq
            except Exception:  # noqa: BLE001
                self.useq = 0
        else:
            self.useq = 0

    def give_from(self, todo: list, front: bool = True):
        """할 일 목록(todo — 아직 열지 않은 폴더)의 길이를 칸에 적고, 코디네이터가 이 단위에 '넘겨 달라'고 했으면
        가장 얕은 폴더(front=True: 목록 앞 — 깊이 우선 스택의 바닥) need 개를 떼어 보낸다. 넘긴 폴더 목록(없으면 None).
        자기 몫은 하나 이상 남긴다. 보내지 못하면 떼지 않는다(그대로 이 워커가 훑는다)."""
        sh, i = self.sh, self.slot
        try:
            n = len(todo)
            sh["pend"][i] = n
            if sh["ask"][i] != self.useq:
                return None
            sh["ask"][i] = 0
            k = min(max(1, int(sh["need"][i])), n - 1)
            if k <= 0:
                return None
            gv = todo[:k] if front else todo[-k:]
            if not _give_msg(self.unit, self.useq, gv):
                return None
            if front:
                del todo[:k]
            else:
                del todo[-k:]
            sh["pend"][i] = n - k
            return gv
        except Exception:  # noqa: BLE001
            return None

    def give_q(self, q):
        """스레드판: 할 일 큐(queue.Queue — 먼저 들어온 것이 얕다)에서 give_from 과 같이 넘긴다. 부르는 쪽이 스캔 락을
        쥔 채 부르고, 넘긴 수만큼 '남은 일' 수를 줄인다. 보내지 못하면 큐 앞에 되돌린다."""
        sh, i = self.sh, self.slot
        try:
            n = q.qsize()
            sh["pend"][i] = n
            if sh["ask"][i] != self.useq:
                return None
            sh["ask"][i] = 0
            k = min(max(1, int(sh["need"][i])), n - 1)
            if k <= 0:
                return None
            gv = []
            with q.mutex:
                dq = q.queue
                while dq and len(gv) < k and dq[0] is not None:
                    gv.append(dq.popleft())
            if not gv:
                return None
            if not _give_msg(self.unit, self.useq, gv):
                with q.mutex:
                    q.queue.extendleft(reversed(gv))
                    q.not_empty.notify(len(gv))
                return None
            sh["pend"][i] = max(0, n - len(gv))
            return gv
        except Exception:  # noqa: BLE001
            return None

    def _poll(self) -> None:
        sh = self.sh
        if sh is None:
            return
        try:
            v = sh["gen"].value
            if v == self.gen:
                return
            raw = b""
            for _ in range(3):                  # 쓰는 중에 읽었으면 다시(쓰는 쪽은 목록 → 길이 → 세대 순)
                raw = sh["buf"][:sh["len"].value]
                if sh["gen"].value == v:
                    break
                v = sh["gen"].value
            self.gen = v
            self.paths = frozenset(x for x in raw.decode("utf-8", "surrogateescape").split("\n") if x)
        except Exception:  # noqa: BLE001
            pass

    def live(self) -> bool:
        self._poll()
        return bool(self.paths)

    def logical(self, d: str) -> str:
        if self.mroot and (d == self.mroot or d.startswith(self.mroot + "/")):
            return self.lroot + d[len(self.mroot):]
        return d

    def hit(self, d: str) -> bool:
        return self.logical(d) in self.paths    # 정확히 그 폴더만(하위는 건너뛰지 않는다 — 위 설명)

    def enter(self, d: str, direct: bool = False) -> None:
        """폴더 d 를 열기 직전 — 이 워커의 칸에 '지금 이 폴더'와 시각을 쓴다(멈추면 이 칸이 그 폴더를 가리킨다).
        direct: 직속 파일만 세는 단위(하위 폴더는 다른 단위가 맡는다)."""
        sh, i = self.sh, self.slot
        if sh is None or i is None:
            return
        try:
            data = self.logical(d).encode("utf-8", "surrogateescape")
            if len(data) >= SLOT_PATH:
                data = b""
            _slot_write(sh, i, data, direct)
        except Exception:  # noqa: BLE001
            pass

    def idle(self) -> None:
        sh, i = self.sh, self.slot
        if sh is not None and i is not None:
            try:
                _slot_write(sh, i, None)
            except Exception:  # noqa: BLE001
                pass

    def in_dir(self, d: str, t_dir: float):
        """목록을 읽는 중인 폴더 d 를 건너뛸 사유(없으면 None) — 요청("manual") 또는 시간 제한("timeout").
        부를 때마다 '살아 있음' 시각도 갱신한다."""
        sh, i = self.sh, self.slot
        if sh is not None and i is not None:
            try:
                sh["beat"][i] = time.monotonic()
            except Exception:  # noqa: BLE001
                pass
        self._poll()
        if self.paths and self.hit(d):
            return "manual"
        if self.limit and t_dir and (time.time() - t_dir) > self.limit:
            return "timeout"
        return None

    def record(self, d: str, why: str) -> bool:
        """건너뛴 폴더로 남긴다(같은 폴더는 한 번만). 참이면 호출한 쪽이 수를 센다. 코디네이터에게 바로 알린다 —
        단위가 끝날 때까지 기다리면 그 사이 중지·재시작 때 '건너뛴 사실'이 사라져 재개가 같은 폴더를 다시 훑는다."""
        lp = self.logical(d)
        if lp in self.roots:
            return False
        self.roots.add(lp)
        if len(self.dropped) < XP_UNIT_MAX:
            self.dropped.append((d, why))
        q = _PROG_Q
        if q is not None:
            try:
                q.put_nowait(("skip", self.unit, d, why))
            except Exception:  # noqa: BLE001
                pass
        return True


# ---- 파일 찾기(2.1.0) ----
# 워커 프로세스는 한 번에 단위 하나를 훑는다 — 그 단위의 목록 쓰기(findfiles.UnitWriter)를 여기에 둔다.
# 진행 보고가 '지금까지 찾은 수'를 함께 보내고(화면에 실시간 표시), 단위가 예외로 끝나면 비운다.
_FIND_CUR = [None]


def _find_open(opts, path: str):
    """이 단위의 목록 쓰기 — 찾기를 안 하면 None(파일마다 드는 비용은 `is not None` 비교 하나)."""
    spec = _opt(opts, "find", None)
    part = _opt(opts, "find_part", None)
    fw = None
    if spec and part:
        try:
            fw = _find.UnitWriter(spec, part, path)
        except Exception:  # noqa: BLE001 — 찾기 준비 실패가 용량 스캔을 막지 않는다
            fw = None
    _FIND_CUR[0] = fw
    return fw


def _find_only(opts, fm) -> bool:
    """찾기만(2.19.0)으로 훑는가 — 찾기가 실제로 준비됐을 때만(목록 쓰기를 못 열었으면 보통 스캔처럼 센다)."""
    return bool(fm is not None and _opt(opts, "find_only", False))


def _find_close(fw):
    _FIND_CUR[0] = None
    if fw is None:
        return None
    try:
        return fw.close()
    except Exception as e:  # noqa: BLE001 — 찾기 쪽 오류가 용량 결과를 막지 않는다(센 수는 넘기고 목록은 없음으로)
        try:
            fw.abort()
        except Exception:  # noqa: BLE001
            pass
        return {"n": list(fw.n), "b": list(fw.b), "file": None, "err": "%s: %s" % (type(e).__name__, e),
                "part": fw.part, "lost": max(0, sum(fw.n))}


def _maybe_report(unit: str, files: int, nbytes: int, cur_dir: str, force: bool = False) -> None:
    q = _PROG_Q
    if q is None:
        return
    now = time.time()
    if not force and (now - _PROG_LAST[0]) < REPORT_SECS:
        return
    _PROG_LAST[0] = now
    fw = _FIND_CUR[0]
    try:
        q.put_nowait((os.getpid(), unit, int(files), int(nbytes), cur_dir, now,
                      tuple(fw.n) if fw is not None else None))
    except Exception:  # noqa: BLE001 — 큐가 차거나 닫혔으면 이번 보고는 버린다
        pass


def _expired(deadline: float) -> bool:
    return bool(deadline) and time.time() >= deadline


class _HardLinks:
    """단위 하나의 하드링크(st_nlink>1) 집계 — 용량은 inode 당 한 번, 파일 수는 링크마다(native 와 같음).

    open() = 이 단위에서 링크를 다 보지 못한 inode → 다른 단위에도 링크가 있을 수 있어 코디네이터가 합친다.
    """
    __slots__ = ("seen", "alias", "mark", "inc")

    def __init__(self, alias=None) -> None:
        self.mark = 0
        self.inc = None   # begin() 이후 '이미 본 inode'의 링크 수를 올린 항목들(rollback 용)
        self.seen = {}    # (dev, ino) -> [counted_bytes, links_seen, nlink]
        # 분산 마운트: 같은 저장소라도 마운트마다 장치 번호(st_dev)가 다르다 → 기본 경로의 번호로 바꿔 같은 파일이
        # 같은 키가 되게 한다(안 바꾸면 마운트가 다른 단위 사이의 하드링크가 중복으로 세어진다)
        self.alias = alias or None

    def bytes_for(self, st, eb: int) -> int:
        dev = st.st_dev
        if self.alias:
            dev = self.alias.get(dev, dev)
        k = (dev, st.st_ino)
        e = self.seen.get(k)
        if e is None:
            self.seen[k] = [eb, 1, st.st_nlink]
            return eb
        e[1] += 1
        if self.inc is not None:
            self.inc.append(e)
        return 0

    def begin(self) -> None:
        """폴더 하나를 읽기 시작 — rollback() 이 이 시점으로 되돌린다(건너뛴 폴더에서 본 하드링크는 없던 일로)."""
        self.mark = len(self.seen)
        self.inc = []

    def rollback(self) -> None:
        for e in (self.inc or ()):
            e[1] -= 1
        while len(self.seen) > self.mark:   # dict 는 넣은 순서를 지킨다 — 뒤에서부터 = begin() 뒤에 처음 본 것들
            self.seen.popitem()
        self.inc = None

    def open(self) -> dict:
        return {k: v[0] for k, v in self.seen.items() if v[1] < v[2]}


def _opt(opts, key, default):
    return (opts or {}).get(key, default)


def _other_fs(e, ref_dev) -> bool:
    """디렉터리 항목이 기준과 다른 파일시스템(하위 마운트)인가 — one_file_system 용."""
    if ref_dev is None:
        return False
    try:
        return e.stat(follow_symlinks=False).st_dev != ref_dev
    except OSError:
        return True


_BOUND_TO_PARENT = False


def _bind_to_parent() -> None:
    """워커 프로세스가 부모(서버)와 함께 죽게 한다(리눅스 PR_SET_PDEATHSIG). 서버가 강제 종료(kill -9)되면
    fork 로 물려받은 '듣기 소켓'을 쥔 워커가 남아 다음 기동이 'Address already in use' 로 실패했다
    (2026-11 강제 종료 점검, 12회 중 2회). 워커 안에서만, 프로세스당 한 번. 다른 OS·실패는 무시."""
    global _BOUND_TO_PARENT
    if _BOUND_TO_PARENT:
        return
    _BOUND_TO_PARENT = True
    try:
        import multiprocessing
        if multiprocessing.current_process().name == "MainProcess":
            return                          # 서버 자신에는 걸지 않는다(단일 프로세스로 부를 때)
        import ctypes
        import signal
        ppid = os.getppid()
        libc = ctypes.CDLL(None, use_errno=True)
        libc.prctl(1, int(signal.SIGKILL), 0, 0, 0)   # 1 = PR_SET_PDEATHSIG
        # 걸기 직전에 부모가 이미 죽었으면 바로 끝낸다. 'ppid == 1' 은 보지 않는다 — 서버가 컨테이너의 PID 1 이면
        # 정상 워커의 부모가 1 이라 모든 워커가 죽어 스캔이 비었다(16회차 점검, 15회차 수정의 회귀).
        if os.getppid() != ppid:
            os._exit(1)
    except Exception:  # noqa: BLE001
        pass


def _idle_slot(opts) -> None:
    """이 워커의 '지금 연 폴더' 칸을 비운다(단위가 어떻게 끝났든) — 맡은 단위 번호·열지 않은 폴더 수도."""
    tok = _opt(opts, "skip_token", None)
    sh = _SKIP_REG.get(tok) if tok else None
    i = _MY_SLOT.get(tok) if tok else None
    if sh is not None and isinstance(i, int) and i >= 0:
        try:
            _slot_write(sh, i, None)
            if "useq" in sh:
                sh["useq"][i] = 0
                sh["pend"][i] = 0
        except Exception:  # noqa: BLE001
            pass


def scan_subtree(path: str, size_mode: str = "disk", per_file_work: int = 0,
                 threads: int = 1, recursive: bool = True, deadline: float = 0.0,
                 opts: Optional[dict] = None) -> tuple:
    """작업 단위 하나를 훑는다(_scan_unit) — 예외로 끝나도 이 워커의 '지금 연 폴더' 칸을 비운다. 칸이 남으면 노는
    워커가 그 폴더에서 멈춘 것처럼 보여 멀쩡한 폴더가 강제로 건너뛰어질 수 있다(2.0.1 2차 리뷰)."""
    try:
        return _scan_unit(path, size_mode, per_file_work, threads, recursive, deadline, opts)
    finally:
        fw = _FIND_CUR[0]
        _FIND_CUR[0] = None
        if fw is not None:                     # 예외로 끝난 단위 — 쓰던 찾기 조각을 치운다(정상 종료면 이미 비어 있다)
            try:
                fw.abort()
            except Exception:  # noqa: BLE001
                pass
        _idle_slot(opts)


def _scan_unit(path: str, size_mode: str = "disk", per_file_work: int = 0,
               threads: int = 1, recursive: bool = True, deadline: float = 0.0,
               opts: Optional[dict] = None) -> tuple:
    """path 아래 전체(자기 포함)를 재귀로 훑어 (path, bytes, files, dirs, errors, open_hardlinks).

    프로세스 워커가 호출하는 모듈 레벨 함수(피클 가능). 스택 기반 반복(재귀 깊이 무제한).
    per_file_work>0 이면 파일마다 그만큼 CPU 연산을 더 한다(벤치마크 전용 — 실제
    스캐너의 '파일당 파이썬 처리 비용'을 모사해 GIL 효과를 보이기 위함).
    threads>1 이면 이 단위를 프로세스 안에서 다시 T 스레드로 훑어 **NFS 왕복 지연을
    은닉**한다(os.stat/scandir 는 syscall 동안 GIL 을 풀어 다른 스레드가 진행). 고지연
    NAS 에서 프로세스(=GIL 회피)×스레드(=지연 은닉) 2단 병렬의 핵심 레버.
    recursive=False 면 직속 파일만 센다(적응형 깊이 분할에서 '펼친 부모' 단위 — 자식
    디렉터리는 각각 별도 단위로 처리되므로 부모는 내려가지 않는다).
    deadline>0(절대 epoch 시각)이면 그 시각에 멈춘다(오토튜닝의 시간상자 측정 — 부분
    결과 + files_per_sec 만 쓰고 합계는 버린다).
    opts: {"one_fs": 다른 파일시스템 디렉터리 제외, "hardlink_dedup": 하드링크 용량 1회(기본 True)}.
    open_hardlinks: {(dev, ino): bytes} — 이 단위에서 링크를 다 못 본 inode(코디네이터가 단위 간 중복 차감).
    """
    _bind_to_parent()
    _bind_worker(opts)
    if _opt(opts, "mroot", None):
        # 분산 마운트로 훑는 단위 — 그 마운트가 답하는지 먼저 본다(2.24.1, 실제 NFS 에서 잼). 답하지 않으면 바로 '루트를 못 읽음'
        # 으로 돌려보내 코디네이터가 기본 경로로 다시 훑게 한다(원래 있던 장애 넘김 길). 그러지 않으면 그 마운트로 정해져 줄에
        # 서 있던 단위를 받은 워커가 차례로 거기서 멈춰 스캔 전체가 섰다. 묻는 곳은 단위 경로가 아니라 그 마운트의 스캔 루트
        # (mroot) — 한 번 답하지 않으면 그 확인이 끝날 때까지 이 워커는 다시 묻지 않고 바로 '답하지 않음'(mounts 의 멈춘 확인
        # 표시, 프로세스마다)이라 워커마다 처음 한 번만 기다린다.
        from . import mounts as _m
        if not _m.responds(_opt(opts, "mroot", None), timeout=HUNG_PROBE_TIMEOUT)[0]:
            return (path, 0, 0, 0, 0, {}, [], 0.0, 0, [], True, [], None, [])
    if not recursive:
        return _scan_shallow(path, size_mode, deadline, opts)
    if threads and threads > 1 and not per_file_work:
        return _scan_subtree_threaded(path, size_mode, threads, deadline, opts)
    dedup = _opt(opts, "hardlink_dedup", True)
    hl = _HardLinks(_opt(opts, "dev_alias", None))
    total_bytes = 0
    files = 0
    dirs = 0
    errors = 0
    acc = 0
    ref_dev = None
    root_err = False                           # 단위 루트 목록을 못 읽었거나 마운트·전송 오류가 있었다(분산 마운트 장애 판별)
    t_unit = time.time()
    gave: list = []                            # 이 단위가 다른 워커에게 넘긴 폴더(작업 분배 — 이 단위 값엔 들어가지 않는다)
    gskip = frozenset(_opt(opts, "gave_skip", ()) or ())   # 예전에 넘긴 폴더(다시 훑는 단위 — 그 폴더는 따로 단위다)
    exc = _excl.Matcher(_opt(opts, "exclude", ()))
    n_excl = 0
    xpaths: list = []                          # 제외한 폴더 [(경로, 규칙)] — 단위당 앞 XP_UNIT_MAX 개만
    try:                                       # 단위 기준 파일시스템(노드 마운트 치환 경로도 자기 기준)
        dst0 = os.stat(path, follow_symlinks=False)
        if _opt(opts, "one_fs", False):
            ref_dev = dst0.st_dev
    except OSError:
        pass
    sk = _Skips(opts, path)
    fw = _find_open(opts, path)                    # 파일 찾기(없으면 None)
    fm = fw.match if fw is not None else None
    ft = fw.when if fw is not None else None       # 기간 조건(없으면 None) — 이름이 맞은 파일에만 견준다
    fo = _find_only(opts, fm)                      # 찾기만(2.19.0) — 이름이 맞은 파일만 stat, 용량은 세지 않는다
    _maybe_report(path, 0, 0, path, force=True)    # 시작 보고 — 단위가 돌기 시작했음을 알린다
    stack = [path]
    give_on = bool(sk.useq)                        # 작업 분배(코디네이터가 단위 번호를 줬을 때만)
    while stack:
        if deadline and time.time() >= deadline:   # 시간상자 만료(오토튜닝)
            break
        if give_on:                                # 열지 않은 폴더 수를 알리고, 넘겨 달라는 요청이면 가장 얕은 것부터 넘긴다
            _gv = sk.give_from(stack)
            if _gv:
                gave.extend(_gv)
        d = stack.pop()
        if sk.live() and sk.hit(d):                # 건너뛰기로 한 폴더 — 열지 않는다
            if sk.record(d, "manual"):
                n_excl += 1
            continue
        sk.enter(d)                                # 지금 여는 폴더 — 여기서 멈추면 이 폴더가 가리켜진다
        # 이 폴더의 값은 목록을 끝까지 읽은 뒤에 합친다 — 읽는 중에 건너뛰면 통째로 버릴 수 있게
        lb = lf = le = lx = 0
        lxp: list = []
        subs: list = []
        lm: list = []                              # 이 폴더에서 찾은 파일(목록을 끝까지 읽은 뒤에 확정)
        fblk = None
        skip_why = None
        t_dir = time.time() if sk.limit else 0.0
        hl.begin()
        stat_failed = False
        try:                                   # 디렉터리 자기 inode 분(du 와 동일). 단위 루트가 심볼릭 링크(스캔 루트를
            # 링크로 준 경우)면 가리키는 디렉터리를 센다 — 스레드 엔진과 같은 값(예전엔 링크 자체 95B)
            if not fo:                         # 찾기만이면 폴더를 stat 하지 않는다(용량을 세지 않는다)
                dst = os.stat(d, follow_symlinks=(d == path))
                lb += _entry_bytes(dst, size_mode)
        except OSError as _e:
            le += 1
            stat_failed = True
            if _mount_trouble(_e):
                root_err = True
        try:
            with os.scandir(d) as it:
                hb = time.time() + 0.5
                for e in it:
                    _t = time.time()           # 항목마다 시각만 본다(싸다) — 0.5초마다 살아 있음 보고 + 건너뛰기 확인.
                    if _t >= hb:               # 항목 수로 세면 항목 하나가 몇 초씩 걸리는 폴더에서 반응이 몇 분씩 늦는다
                        hb = _t + 0.5
                        _maybe_report(path, files + lf, total_bytes + lb, d)
                        skip_why = sk.in_dir(d, t_dir)
                        if skip_why:
                            break
                        if give_on and stack:  # 거대 폴더를 읽는 동안에도 기다리는 폴더는 넘길 수 있다
                            _gv = sk.give_from(stack)
                            if _gv:
                                gave.extend(_gv)
                    try:
                        if e.is_dir(follow_symlinks=False):
                            if not _other_fs(e, ref_dev):
                                _xr = exc.which(e.path) if exc.active else None
                                if _xr is not None:
                                    lx += 1             # 제외 디렉터리 — 내려가지도 세지도 않는다
                                    if len(lxp) < XP_UNIT_MAX:
                                        lxp.append((e.path, _xr))
                                else:
                                    subs.append(e.path)
                        elif fo:                       # 찾기만 — 이름을 먼저 견주고 맞은 파일만 stat(목록 줄 · 기간 조건 · 지우기 확인에 쓴다)
                            lf += 1
                            _pi = fm(e.name)
                            if _pi >= 0:
                                st = e.stat(follow_symlinks=False)
                                _x = ft(e.path, st) if ft is not None else -1
                                if _x is not None:
                                    lm.append((e.name, st.st_size, int(st.st_mtime), st.st_uid, _pi, st.st_mode, _x))
                                    if len(lm) >= _find.FLUSH_ITEMS:
                                        fblk = fw.add(fblk, d, lm)
                                        lm = []
                            if ((files + lf) & 4095) == 0:
                                _maybe_report(path, files + lf, 0, d)
                                if deadline and time.time() >= deadline:
                                    break
                        else:
                            st = e.stat(follow_symlinks=False)
                            eb = _entry_bytes(st, size_mode)
                            if dedup and st.st_nlink > 1:
                                eb = hl.bytes_for(st, eb)
                            lb += eb
                            lf += 1
                            if fm is not None:
                                _pi = fm(e.name)
                                if _pi >= 0:
                                    _x = ft(e.path, st) if ft is not None else -1
                                    if _x is not None:
                                        lm.append((e.name, st.st_size, int(st.st_mtime), st.st_uid, _pi, st.st_mode,
                                                   _x))
                                        if len(lm) >= _find.FLUSH_ITEMS:   # 한 폴더에서 아주 많이 찾으면 그때그때 적는다
                                            fblk = fw.add(fblk, d, lm)
                                            lm = []
                            if per_file_work:          # 파일당 처리 비용 모사(벤치 전용)
                                for k in range(per_file_work):
                                    acc += k * k
                            if ((files + lf) & 4095) == 0:
                                _maybe_report(path, files + lf, total_bytes + lb, d)   # 거대 평면 디렉터리 안에서도
                                if deadline and time.time() >= deadline:
                                    break              # 시간상자(커널 안 NFS 호출은 끊지 못함)
                    except OSError as _e:
                        le += 1
                        if _mount_trouble(_e):
                            root_err = True
        except OSError as _e:
            if not stat_failed:                # 같은 폴더를 두 번 세지 않는다(경로가 너무 긴 폴더 등 — 2026-11 점검)
                le += 1
            if d == path or _mount_trouble(_e):
                root_err = True
        if skip_why:
            # 목록을 읽던 폴더를 건너뛴다 — 여기서 센 값·찾은 하위 폴더·처음 본 하드링크를 모두 버린다(센 것 없음)
            hl.rollback()
            if fw is not None:
                fw.cancel(fblk)                    # 이 폴더에서 찾은 것도 버린다(센 것 없음과 같게)
            if sk.record(d, skip_why):
                n_excl += 1
            continue
        if lm:
            fw.add(fblk, d, lm)
        total_bytes += lb
        files += lf
        errors += le
        n_excl += lx
        if lxp and len(xpaths) < XP_UNIT_MAX:
            xpaths.extend(lxp[:XP_UNIT_MAX - len(xpaths)])
        if gskip:                                  # 예전에 넘긴 폴더 — 그 단위가 따로 센다. 할 일에 넣지도 않는다
            subs = [s_ for s_ in subs if sk.logical(s_) not in gskip]   # (넣으면 다시 넘겨 같은 폴더가 두 단위가 된다)
        stack.extend(subs)
        dirs += 1
        if (dirs & 255) == 0:
            _maybe_report(path, files, total_bytes, d)
    sk.idle()
    _maybe_report(path, files, total_bytes, path, force=True)
    return (path, total_bytes, files, dirs, errors, hl.open(), [], time.time() - t_unit, n_excl, xpaths,
            root_err, sk.dropped, _find_close(fw), gave)


def _scan_subtree_threaded(path: str, size_mode: str, threads: int,
                           deadline: float = 0.0, opts: Optional[dict] = None) -> tuple:
    """scan_subtree 의 스레드판 — 디렉터리 작업큐를 T 스레드가 당겨 지연을 은닉한다.

    임계구역은 카운터/큐/하드링크 집합 갱신뿐(작게) — stat/scandir(I/O)는 락 밖. 결과는 직렬판과
    동일한 6-튜플. 프로세스 내부에서만 도는 스레드라 프로세스 간 공유 상태는 없다.
    deadline>0 이면 그 절대 시각에 워커가 멈춘다(오토튜닝의 시간상자 측정).
    """
    import queue
    import threading

    dedup = _opt(opts, "hardlink_dedup", True)
    hl = _HardLinks(_opt(opts, "dev_alias", None))
    ref_dev = None
    if _opt(opts, "one_fs", False):
        try:
            ref_dev = os.stat(path, follow_symlinks=False).st_dev
        except OSError:
            ref_dev = None
    q: "queue.Queue[str]" = queue.Queue()
    q.put(path)
    lock = threading.Lock()
    tot = {"b": 0, "f": 0, "d": 0, "e": 0, "pending": 1, "rerr": 0}
    t_unit = time.time()
    gave: list = []                             # 다른 워커에게 넘긴 폴더(작업 분배)
    gskip = frozenset(_opt(opts, "gave_skip", ()) or ())   # 예전에 넘긴 폴더(다시 훑는 단위)
    nthreads = max(2, int(threads))
    exc = _excl.Matcher(_opt(opts, "exclude", ()))
    tot["x"] = 0
    xpaths: list = []
    sk = _Skips(opts, path)                     # 건너뛰기(목록 갱신·기록은 락 안에서)
    give_on = bool(sk.useq)
    fw = _find_open(opts, path)                 # 파일 찾기(없으면 None) — 쓰기는 자체 락으로 스레드 안전
    fm = fw.match if fw is not None else None
    ft = fw.when if fw is not None else None       # 기간 조건(없으면 None) — 이름이 맞은 파일에만 견준다
    fo = _find_only(opts, fm)                      # 찾기만(2.19.0)
    _maybe_report(path, 0, 0, path, force=True)

    def worker():
        while True:
            if deadline and time.time() >= deadline:   # 시간상자 만료(오토튜닝)
                return
            try:
                d = q.get(timeout=0.1)
            except queue.Empty:
                with lock:
                    if tot["pending"] == 0:
                        return
                continue
            if d is None:                               # 끝(할 일 0) — 바로 깬다
                return
            lb = lf = le = lx = 0
            lxp = []
            subs = []
            links = []                          # (st, eb) — 하드링크는 공유 집합이라 락 안에서 판정
            lm = []                             # 이 폴더에서 찾은 파일
            fblk = None
            stat_failed = False
            with lock:
                skip_why = "manual" if (sk.live() and sk.hit(d)) else None
                if not skip_why:
                    sk.enter(d)                         # 스레드가 여럿이면 마지막으로 연 폴더가 남는다
            t_dir = time.time() if sk.limit else 0.0
            hb = time.time() + 0.5
            if skip_why:                                # 건너뛰기로 한 폴더(또는 그 하위) — 열지 않는다
                with lock:
                    if sk.record(d, skip_why):
                        tot["x"] += 1
                    tot["pending"] -= 1
                    if tot["pending"] == 0:
                        for _ in range(nthreads):
                            q.put(None)
                continue
            try:                                # 디렉터리 자기 inode 분(단위 루트가 링크면 가리키는 디렉터리)
                if not fo:                      # 찾기만이면 폴더를 stat 하지 않는다
                    dst = os.stat(d, follow_symlinks=(d == path))
                    lb += _entry_bytes(dst, size_mode)
            except OSError as _e:
                le += 1
                stat_failed = True
                if _mount_trouble(_e):
                    tot["rerr"] = 1
            try:
                with os.scandir(d) as it:       # I/O — 락 밖
                    for e in it:
                        _t = time.time()
                        if _t >= hb:
                            hb = _t + 0.5
                            with lock:          # 느린 폴더 안에서도 살아 있음을 알리고, 건너뛰기를 본다
                                _maybe_report(path, tot["f"] + lf, tot["b"] + lb, d)
                                skip_why = sk.in_dir(d, t_dir)
                            if skip_why:
                                break
                        try:
                            if e.is_dir(follow_symlinks=False):
                                if not _other_fs(e, ref_dev):
                                    _xr = exc.which(e.path) if exc.active else None
                                    if _xr is not None:
                                        lx += 1         # 제외 디렉터리
                                        if len(lxp) < XP_UNIT_MAX:
                                            lxp.append((e.path, _xr))
                                    else:
                                        subs.append(e.path)
                            elif fo:                    # 찾기만 — 이름이 맞은 파일만 stat
                                lf += 1
                                _pi = fm(e.name)
                                if _pi >= 0:
                                    st = e.stat(follow_symlinks=False)
                                    _x = ft(e.path, st) if ft is not None else -1
                                    if _x is not None:
                                        lm.append((e.name, st.st_size, int(st.st_mtime), st.st_uid, _pi,
                                                   st.st_mode, _x))
                                        if len(lm) >= _find.FLUSH_ITEMS:
                                            fblk = fw.add(fblk, d, lm)
                                            lm = []
                                if (lf & 4095) == 0:
                                    with lock:
                                        _maybe_report(path, tot["f"] + lf, 0, d)
                                    if deadline and time.time() >= deadline:
                                        break
                            else:
                                st = e.stat(follow_symlinks=False)
                                eb = _entry_bytes(st, size_mode)
                                if dedup and st.st_nlink > 1:
                                    links.append((st, eb))
                                else:
                                    lb += eb
                                lf += 1
                                if fm is not None:
                                    _pi = fm(e.name)
                                    if _pi >= 0:
                                        _x = ft(e.path, st) if ft is not None else -1
                                        if _x is not None:
                                            lm.append((e.name, st.st_size, int(st.st_mtime), st.st_uid, _pi,
                                                       st.st_mode, _x))
                                            if len(lm) >= _find.FLUSH_ITEMS:
                                                fblk = fw.add(fblk, d, lm)
                                                lm = []
                                if (lf & 4095) == 0:
                                    with lock:   # 큰 디렉터리 안에서도 진행 보고 + 시간상자
                                        _maybe_report(path, tot["f"] + lf, tot["b"] + lb, d)
                                    if deadline and time.time() >= deadline:
                                        break
                        except OSError as _e:
                            le += 1
                            if _mount_trouble(_e):
                                tot["rerr"] = 1
            except OSError as _e:
                if not stat_failed:             # 같은 폴더를 두 번 세지 않는다
                    le += 1
                if d == path or _mount_trouble(_e):
                    tot["rerr"] = 1             # 단위 루트 목록을 못 읽었거나 마운트·전송 오류
            if fw is not None:                  # 찾은 것 확정/버림 — 파일 쓰기라 스캔 락 밖에서
                if skip_why:
                    fw.cancel(fblk)
                elif lm:
                    fw.add(fblk, d, lm)
            with lock:                          # 카운터/큐/하드링크만 — 짧게
                if skip_why:
                    # 목록을 읽던 폴더를 건너뛴다 — 여기서 센 값·찾은 하위 폴더를 모두 버린다(센 것 없음)
                    if sk.record(d, skip_why):
                        tot["x"] += 1
                    subs = []
                else:
                    for st, eb in links:
                        lb += hl.bytes_for(st, eb)
                    tot["b"] += lb
                    tot["f"] += lf
                    tot["d"] += 1
                    tot["e"] += le
                    tot["x"] += lx
                    if lxp and len(xpaths) < XP_UNIT_MAX:
                        xpaths.extend(lxp[:XP_UNIT_MAX - len(xpaths)])
                    if (tot["d"] & 255) == 0:
                        _maybe_report(path, tot["f"], tot["b"], d)
                if gskip:                       # 예전에 넘긴 폴더 — 그 단위가 따로 센다(큐에 넣으면 다시 넘길 수 있다)
                    subs = [s_ for s_ in subs if sk.logical(s_) not in gskip]
                for s_ in subs:
                    q.put(s_)
                    tot["pending"] += 1
                tot["pending"] -= 1
                if tot["pending"] == 0:
                    # 기다리는 스레드를 즉시 깨운다 — 예전엔 0.1초 대기 시간이 지나야 끝나, 작은 단위 하나에도
                    # 최소 0.1초가 들었다(롱테일 분할로 작은 단위가 많아지면 오히려 느려졌다)
                    for _ in range(nthreads):
                        q.put(None)
                elif give_on:                   # 작업 분배 — 큐 앞쪽(먼저 들어온 = 얕은) 폴더를 넘긴다
                    _gv = sk.give_q(q)
                    if _gv:
                        gave.extend(_gv)
                        tot["pending"] -= len(_gv)

    ts = [threading.Thread(target=worker, name="pscan-stat", daemon=True)
          for _ in range(nthreads)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    sk.idle()
    _maybe_report(path, tot["f"], tot["b"], path, force=True)
    return (path, tot["b"], tot["f"], tot["d"], tot["e"], hl.open(), [], time.time() - t_unit, tot["x"], xpaths,
            bool(tot["rerr"]), sk.dropped, _find_close(fw), gave)


def _remap(child: str, root: str, node_mount: str) -> str:
    """child 경로의 root 접두사를 node_mount 로 치환(멀티노드 분산용)."""
    rel = os.path.relpath(child, root)
    return os.path.join(node_mount, rel) if rel != "." else node_mount


def _scan_shallow(path: str, size_mode: str, deadline: float = 0.0,
                  opts: Optional[dict] = None) -> tuple:
    """path 직속 파일만 센다(자식 디렉터리로 내려가지 않음 — 적응형 분할의 '부모' 단위).

    자식 디렉터리들은 각각 별도 단위로 재귀 스캔되므로, 부모는 자기 inode + 직속 파일만
    세면 누락/중복이 없다. dirs=1(자기 자신). 반환은 scan_subtree 와 같은 튜플.
    """
    _bind_to_parent()
    t_unit = time.time()
    dedup = _opt(opts, "hardlink_dedup", True)
    hl = _HardLinks(_opt(opts, "dev_alias", None))
    root_err = False
    total_bytes = files = errors = 0
    n_excl = 0
    xpaths: list = []
    exc = _excl.Matcher(_opt(opts, "exclude", ()))
    stat_failed = False
    sk = _Skips(opts, path)
    fw = _find_open(opts, path)                    # 파일 찾기(없으면 None)
    fm = fw.match if fw is not None else None
    ft = fw.when if fw is not None else None       # 기간 조건(없으면 None) — 이름이 맞은 파일에만 견준다
    fo = _find_only(opts, fm)                      # 찾기만(2.19.0)
    lm: list = []
    fst = [None]                                   # 이 폴더의 찾기 블록(건너뛰면 버린다)
    _maybe_report(path, 0, 0, path, force=True)

    def _skipped(why):
        # 직속 파일만 세는 단위를 건너뜀 — 센 값을 버린다. 하위 폴더는 따로 단위라 여기서 정하지 않는다(":direct")
        sk.record(path, why + ":direct")
        sk.idle()
        if fw is not None:
            fw.cancel(fst[0])                      # 찾은 것도 버린다
        return (path, 0, 0, 0, 0, {}, [], time.time() - t_unit, 1, [], False, sk.dropped, _find_close(fw), [])
    if sk.live() and sk.hit(path):
        return _skipped("manual")
    sk.enter(path, True)
    hb = time.time() + 0.5
    try:
        if not fo:                                 # 찾기만이면 폴더를 stat 하지 않는다
            dst = os.stat(path, follow_symlinks=True)   # 단위 루트(링크로 준 스캔 루트면 가리키는 디렉터리)
            total_bytes += _entry_bytes(dst, size_mode)
    except OSError as _e:
        errors += 1
        stat_failed = True
        if _mount_trouble(_e):
            root_err = True
    try:
        with os.scandir(path) as it:
            for e in it:
                _t = time.time()
                if _t >= hb:
                    hb = _t + 0.5
                    _maybe_report(path, files, total_bytes, path)
                    _why = sk.in_dir(path, t_unit)
                    if _why:
                        return _skipped(_why)
                try:
                    if e.is_dir(follow_symlinks=False):
                        _xr = exc.which(e.path) if exc.active else None
                        if _xr is not None:
                            n_excl += 1                  # 펼친 부모의 제외 하위 폴더(자식 단위는 따로 훑는다)
                            if len(xpaths) < XP_UNIT_MAX:
                                xpaths.append((e.path, _xr))
                    elif fo:                             # 찾기만 — 이름이 맞은 파일만 stat
                        files += 1
                        _pi = fm(e.name)
                        if _pi >= 0:
                            st = e.stat(follow_symlinks=False)
                            _x = ft(e.path, st) if ft is not None else -1
                            if _x is not None:
                                lm.append((e.name, st.st_size, int(st.st_mtime), st.st_uid, _pi, st.st_mode, _x))
                                if len(lm) >= _find.FLUSH_ITEMS:
                                    fst[0] = fw.add(fst[0], path, lm)
                                    lm = []
                        if (files & 4095) == 0:
                            _maybe_report(path, files, 0, path)
                            if _expired(deadline):
                                break
                    else:
                        st = e.stat(follow_symlinks=False)
                        eb = _entry_bytes(st, size_mode)
                        if dedup and st.st_nlink > 1:
                            eb = hl.bytes_for(st, eb)
                        total_bytes += eb
                        files += 1
                        if fm is not None:
                            _pi = fm(e.name)
                            if _pi >= 0:
                                _x = ft(e.path, st) if ft is not None else -1
                                if _x is not None:
                                    lm.append((e.name, st.st_size, int(st.st_mtime), st.st_uid, _pi, st.st_mode, _x))
                                    if len(lm) >= _find.FLUSH_ITEMS:
                                        fst[0] = fw.add(fst[0], path, lm)
                                        lm = []
                        if (files & 4095) == 0:
                            _maybe_report(path, files, total_bytes, path)
                            if _expired(deadline):
                                break
                except OSError as _e:
                    errors += 1
                    if _mount_trouble(_e):
                        root_err = True
    except OSError:
        if not stat_failed:                    # 같은 폴더를 두 번 세지 않는다
            errors += 1
        root_err = True
    sk.idle()
    if lm:
        fw.add(fst[0], path, lm)
    return (path, total_bytes, files, 1, errors, hl.open(), [], time.time() - t_unit, n_excl, xpaths, root_err,
            sk.dropped, _find_close(fw), [])


def _peek_subdirs(upath: str, ref_dev, exclude):
    """upath 바로 아래 폴더 목록(제외 규칙에 맞는 것은 뺌) — 항목이 SPLIT_LIST_MAX 를 넘거나, SPLIT_LIST_SECS 안에
    다 읽지 못하거나(응답 없음 포함), 읽을 수 없으면 None(펼치지 않는다 — 워커가 통째로 훑는다)."""
    import threading
    box: list = []

    def run():
        subs = []
        try:
            n = 0
            with os.scandir(upath) as it:
                for e in it:
                    n += 1
                    if n > SPLIT_LIST_MAX or done.is_set():
                        return                      # 너무 많음·시간 초과 — 결과 없이 끝낸다
                    if e.is_dir(follow_symlinks=False) and not _other_fs(e, ref_dev):
                        if not (exclude is not None and exclude.active and exclude(e.path)):
                            subs.append(e.path)
        except OSError:
            return
        box.append(subs)

    done = threading.Event()
    t = threading.Thread(target=run, name="pscan-peek", daemon=True)
    t.start()
    t.join(SPLIT_LIST_SECS)
    done.set()                                      # 아직 읽는 중이면 다음 항목에서 그만둔다(멈춘 호출은 데몬으로 남는다)
    return box[0] if (box and not t.is_alive()) else None


def _split_units(child_dirs: List[str], procs: int, target_factor: int = 4,
                 deadline: float = 0.0, ref_dev=None, exclude=None, counter=None, stop_event=None) -> list:
    """1단계 자식이 프로세스 수보다 적으면 더 깊이 펼쳐 병렬 단위를 늘린다.

    반환: [(scan_path, top_label, recursive)]. 펼친 부모는 recursive=False(직속 파일만),
    그 자식들은 recursive=True(재귀). top_label 은 원래 1단계 자식 — per_top(드릴다운)
    집계가 바뀌지 않게 유지한다. 단위가 잘게 쪼개져 자식 적은 영역의 작업 불균형이
    완화된다(예: 자식 16개 영역도 프로세스를 꽉 채움).

    목표(procs×target_factor)는 **재귀 단위 수**로 센다. 예전엔 펼친 부모(shallow — 직속 파일만,
    일이 거의 없음)까지 세어, 깊은 공통 경로(a/b/c/…) 뒤에 독립 작업이 많아도 체인을 몇 단
    펼치고 멈춰 재귀 단위 1개에 일이 몰렸다(재현: 체인 40단 뒤 잎 16개 → 재귀 단위 1개).
    deadline 이 지나면 더 펼치지 않는다(오토튜닝 시간상자).
    """
    units = [(c, c, True) for c in child_dirs]
    target = max(int(procs) * max(1, int(target_factor)), int(procs))
    n_rec = len(units)
    i = 0
    while n_rec < target and i < len(units):
        if _expired(deadline):
            break
        upath, top, rec = units[i]
        if not rec:
            i += 1
            continue
        if stop_event is not None and stop_event.is_set():
            break                    # 중지 — 지금까지 나눈 단위로(곧 코디네이터가 멈춘다)
        # 처음 나눌 때는 폴더를 '가볍게만' 본다 — 항목이 많거나(SPLIT_LIST_MAX) 오래 걸리거나(SPLIT_LIST_SECS) 응답이 없는
        # 폴더는 펼치지 않고 워커에게 통째로 맡긴다. 예전엔 코디네이터가 거대 폴더의 목록을 혼자 끝까지 읽어, 그동안
        # 다른 프로세스가 놀고 진행·중지·건너뛰기가 반응하지 않았다(2.0.1 — 워커는 살아 있음을 알리고 건너뛸 수 있다).
        # 읽기는 별도 스레드에서 — 폴더를 여는 순간 멈추는(응답 없는) 경우에도 코디네이터가 같이 멈추지 않게.
        subs = _peek_subdirs(upath, ref_dev, exclude) or []
        n_x = 0
        # 제외 수는 여기서 세지 않는다 — 펼친 부모는 '얕은 단위'가 자기 바로 아래 제외 폴더를 센다(한 번만, 50회차)
        del n_x
        if not subs:                 # 더 못 펼침(파일만 있는 잎 디렉터리)
            i += 1
            continue
        units[i] = (upath, top, False)                  # 부모: 직속 파일만
        units.extend((s, top, True) for s in subs)      # 자식: 재귀(top 라벨 유지)
        n_rec += len(subs) - 1
        i += 1
    return units


class _Checkpoint:
    """단위별 결과 저장(per-run DB 의 pscan_units·pscan_hl·pscan_meta) — 중지·비정상 종료 뒤 끝난 단위는 건너뛰고
    남은 단위만 이어서 훑는다. 예전엔 결과를 끝날 때 한 번에 써서, 멈추면 며칠치(현장 7일) 결과가 모두 사라졌다."""

    def __init__(self, cfg: dict) -> None:
        self.db = cfg["db"]
        self.run_id = int(cfg["run_id"])
        self.c = None
        self.dirty = False
        self._last_flush = time.time()
        self._xp_n = 0             # excluded_paths 에 남긴 수

    def _open(self):
        if self.c is None:
            from . import db as dbmod
            dbmod.init_db(self.db)
            self.c = dbmod.connect(self.db)
        return self.c

    def load(self) -> Optional[dict]:
        from . import db as dbmod
        c = self._open()
        m = c.execute("SELECT * FROM pscan_meta WHERE run_id=?", (self.run_id,)).fetchone()
        if m is None:
            return None
        units = []
        for r in c.execute("SELECT * FROM pscan_units WHERE run_id=? ORDER BY id", (self.run_id,)):
            units.append({"id": int(r["id"]), "path": dbmod.fs_text(r["path"]), "top": dbmod.fs_text(r["top"]),
                          "rec": bool(r["rec"]), "state": r["state"], "bytes": int(r["bytes"] or 0),
                          "files": int(r["files"] or 0), "dirs": int(r["dirs"] or 0),
                          "errors": int(r["errors"] or 0), "secs": float(r["secs"] or 0),
                          "excluded": int(r["excluded"] or 0),
                          "mount": (dbmod.fs_text(r["mount"]) if ("mount" in r.keys() and r["mount"]) else None),
                          "parent": (int(r["parent"]) if ("parent" in r.keys() and r["parent"] is not None) else None)})
        hl = {(int(r[0]), int(r[1])) for r in c.execute(
            "SELECT dev, ino FROM pscan_hl WHERE run_id=?", (self.run_id,))}
        try:
            self._xp_n = int(c.execute("SELECT COUNT(*) FROM excluded_paths WHERE run_id=?",
                                       (self.run_id,)).fetchone()[0])
        except Exception:  # noqa: BLE001
            self._xp_n = 0
        return {"root_bytes": int(m["root_bytes"] or 0), "root_files": int(m["root_files"] or 0),
                "root_errors": int(m["root_errors"] or 0), "root_excluded": int(m["root_excluded"] or 0),
                "active_secs": float(m["active_secs"] or 0), "hl_dup_bytes": int(m["hl_dup_bytes"] or 0),
                "spilled": int(m["spilled"] or 0), "units": units, "hl": hl}

    def log_excluded(self, xpaths) -> None:
        """제외한 폴더 경로(와 맞은 규칙)를 남긴다 — 화면 목록·'이 폴더만 따로 스캔'용. 상한까지만."""
        if not xpaths or self._xp_n >= _excl.LOG_MAX:
            return
        from . import db as dbmod
        take = list(xpaths)[:_excl.LOG_MAX - self._xp_n]
        try:
            self._open().executemany("INSERT OR IGNORE INTO excluded_paths (run_id, path, rule) VALUES (?,?,?)",
                                     [(self.run_id, dbmod.db_text(p), dbmod.db_text(r)) for p, r in take])
            self._xp_n += len(take)
            self.dirty = True
        except Exception:  # noqa: BLE001 — 옛 DB(표 없음)
            self._xp_n = _excl.LOG_MAX

    def init(self, root_b, root_f, root_e, root_x, hl_keys, units, root_xp=()) -> list:
        from . import db as dbmod
        c = self._open()
        c.execute("DELETE FROM pscan_units WHERE run_id=?", (self.run_id,))
        c.execute("DELETE FROM pscan_hl WHERE run_id=?", (self.run_id,))
        try:
            c.execute("DELETE FROM excluded_paths WHERE run_id=?", (self.run_id,))
        except Exception:  # noqa: BLE001
            pass
        self._xp_n = 0
        self.log_excluded(root_xp)
        c.execute("INSERT OR REPLACE INTO pscan_meta(run_id, root_bytes, root_files, root_errors, root_excluded, "
                  "active_secs, hl_dup_bytes, spilled, updated_at) VALUES (?,?,?,?,?,0,0,0,?)",
                  (self.run_id, int(root_b), int(root_f), int(root_e), int(root_x), time.time()))
        c.executemany("INSERT OR IGNORE INTO pscan_hl(run_id, dev, ino) VALUES (?,?,?)",
                      [(self.run_id, int(k[0]), int(k[1])) for k in hl_keys])
        ids = []
        for path, top, rec in units:
            cur = c.execute("INSERT INTO pscan_units(run_id, path, top, rec, state) VALUES (?,?,?,?, 'pending')",
                            (self.run_id, dbmod.db_text(path), dbmod.db_text(top), 1 if rec else 0))
            ids.append(int(cur.lastrowid))
        c.commit()
        return ids

    def add(self, path, top, rec, parent=None) -> int:
        """새 단위(작업 분배로 넘겨받은 폴더). parent: 넘긴 단위의 id — 그 단위를 다시 훑을 때(재개) 이 폴더를 건너뛴다.
        같은 거래(commit)에 들어가므로 '새 단위'와 '넘긴 단위가 건너뛸 폴더'가 함께 저장되거나 함께 빠진다."""
        from . import db as dbmod
        cur = self._open().execute(
            "INSERT INTO pscan_units(run_id, path, top, rec, state, parent) VALUES (?,?,?,?, 'pending', ?)",
            (self.run_id, dbmod.db_text(path), dbmod.db_text(top), 1 if rec else 0,
             int(parent) if parent is not None else None))
        self.dirty = True
        return int(cur.lastrowid)

    def done(self, uid, b, f, d, e, secs, x, hl_keys, mount=None) -> None:
        from . import db as dbmod
        c = self._open()
        c.execute("UPDATE pscan_units SET state='done', bytes=?, files=?, dirs=?, errors=?, secs=?, excluded=?, "
                  "err=NULL WHERE id=?", (int(b), int(f), int(d), int(e), float(secs), int(x), int(uid)))
        if mount:
            try:   # 이 단위를 훑은 분산 마운트(옛 DB 엔 칸이 없다 — 통계만 빠진다)
                c.execute("UPDATE pscan_units SET mount=? WHERE id=?", (dbmod.db_text(mount), int(uid)))
            except Exception:  # noqa: BLE001
                pass
        if hl_keys:
            c.executemany("INSERT OR IGNORE INTO pscan_hl(run_id, dev, ino) VALUES (?,?,?)",
                          [(self.run_id, int(k[0]), int(k[1])) for k in hl_keys])
        self.dirty = True

    def fail(self, uid, err) -> None:
        self._open().execute("UPDATE pscan_units SET state='failed', err=? WHERE id=?", (str(err)[:500], int(uid)))
        self.dirty = True

    def flush(self, active_secs, hl_dup_bytes, spilled, force=False) -> None:
        # 끝나는 단위가 없어도 30초마다 활성 시간을 남긴다 — 며칠 도는 단위 하나만 남은 채 강제 종료되면
        # 소요 시간이 마지막 단위 완료 시점에 멈춰 크게 모자랐다(50회차 점검)
        now = time.time()
        if not (self.dirty or force or now - self._last_flush >= 30.0):
            return
        self._last_flush = now
        c = self._open()
        c.execute("UPDATE pscan_meta SET active_secs=?, hl_dup_bytes=?, spilled=?, updated_at=? WHERE run_id=?",
                  (float(active_secs), int(hl_dup_bytes), int(spilled), time.time(), self.run_id))
        c.commit()
        self.dirty = False

    def close(self) -> None:
        if self.c is not None:
            try:
                self.c.close()
            except Exception:  # noqa: BLE001
                pass
            self.c = None


def checkpoint_info(db_path: str, run_id: int) -> Optional[dict]:
    """저장된 단위별 결과 요약(없으면 None) — 재개 가능 여부·멈춘 뒤 부분 결과 표시용."""
    if not db_path or not os.path.exists(db_path):
        return None
    try:
        ck = _Checkpoint({"db": db_path, "run_id": run_id})
        try:
            r = ck.load()
        finally:
            ck.close()
    except Exception:  # noqa: BLE001
        return None
    if r is None:
        return None
    done = [u for u in r["units"] if u["state"] == "done"]
    return {"units": len(r["units"]), "done": len(done),
            "bytes": r["root_bytes"] + sum(u["bytes"] for u in done),
            "files": r["root_files"] + sum(u["files"] for u in done),
            "active_secs": r["active_secs"]}


def partial_from_checkpoint(db_path: str) -> dict:
    """멈춘(비정상 종료 포함) pscan 스캔의 저장된 단위별 결과로 루트 + 1단계 폴더 행을 만든다(하한값).

    '멈춘 자료 집계'의 pscan 판 — 서버가 강제 종료돼 중지 처리를 못 하고 끝난 스캔도, 끝난 작업 단위까지의
    용량·파일 수·소요 시간을 볼 수 있다. 실행 행의 상태(일시정지·오류)는 바꾸지 않는다."""
    from . import db as dbmod
    t0 = time.time()
    c = dbmod.connect(db_path)
    try:
        rid = dbmod.latest_run_id(c)
        run = dbmod.get_run(c, rid) if rid is not None else None
    finally:
        c.close()
    if run is None:
        return {"ok": False, "reason": "실행 기록이 없습니다."}
    ck = _Checkpoint({"db": db_path, "run_id": rid})
    try:
        r = ck.load()
    finally:
        ck.close()
    if r is None:
        return {"ok": False, "reason": "이 스캔에는 작업 단위별 저장 결과가 없습니다(1.99.50 이전 pscan) — 재개하면 처음부터 다시 훑습니다."}
    tops: dict = {}
    tb, tf, td, te, tx = r["root_bytes"], r["root_files"], 1, r["root_errors"], r["root_excluded"]
    for u in r["units"]:
        a = tops.setdefault(u["top"], {"path": u["top"], "bytes": 0, "files": 0, "dirs": 0, "failed_units": 0,
                                       "errors": 0, "scan_secs": 0.0, "pending_units": 0, "excluded": 0})
        if u["state"] == "done":
            a["bytes"] += u["bytes"]
            a["files"] += u["files"]
            a["dirs"] += u["dirs"]
            a["errors"] += u["errors"]
            a["scan_secs"] += u["secs"]
            tb += u["bytes"]
            tf += u["files"]
            td += u["dirs"]
            te += u["errors"]
            tx += u["excluded"]
            a["excluded"] += u["excluded"]
        else:
            a["pending_units"] += 1
    try:
        import json as _json
        excl = _json.loads(dict(run).get("exclude_rules") or "[]")
    except (TypeError, ValueError):
        excl = []
    res = {"total_bytes": tb, "total_files": tf, "total_dirs": td, "error_count": te, "per_top": list(tops.values()),
           "failed_units": [], "stopped": True, "active_secs": r["active_secs"], "excluded_dirs": tx,
           "root_excluded": r["root_excluded"],
           "exclude": excl, "processes": int(dict(run).get("workers") or 0)}
    write_run_db(db_path, dbmod.fs_text(run["root_path"]), res, size_mode=run["size_mode"] or "disk",
                 started=run["started_at"], run_id=rid, status=run["status"])
    try:   # '부분 집계 값' 표시(화면 배지) — threads 엔진의 멈춘 자료 집계와 같은 칸
        c = dbmod.connect(db_path)
        try:
            dbmod.update_run(c, rid, partial_agg_at=time.time(), total_files=tf, scanned_bytes=tb)
            c.commit()
        finally:
            c.close()
    except Exception:  # noqa: BLE001
        pass
    pend = sum(t["pending_units"] for t in tops.values())
    return {"ok": True, "rows": 1 + len(tops), "elapsed": time.time() - t0, "bytes": tb, "files": tf,
            "pending_units": pend, "total_bytes": tb, "total_files": tf}


def _kill_pool(ex) -> None:
    """돌고 있는 워커 프로세스를 끝낸다(중지). NFS 응답을 기다리는(D 상태 'killable') 워커도 SIGKILL 로 끝난다.
    ProcessPoolExecutor 에 공개 종료 API 가 없어(3.6~) 내부 _processes 를 본다 — 없으면 아무것도 안 한다."""
    import signal
    for p in list((getattr(ex, "_processes", None) or {}).values()):
        try:
            os.kill(p.pid, signal.SIGKILL)
        except Exception:  # noqa: BLE001
            pass


def parallel_scan(root: str, *, processes: int = 4, size_mode: str = "disk",
                  node_mounts: Optional[List[str]] = None,
                  threads_per_proc: int = 1, max_seconds: float = 0.0,
                  on_progress: Optional[Callable[[dict], None]] = None,
                  one_file_system: bool = False, hardlink_dedup: bool = True,
                  spill_secs: float = GIVE_MIN_SECS, exclude=None, stop_event=None,
                  checkpoint: Optional[dict] = None, skip_ctl=None, skip_dir_secs: float = 0.0,
                  skip_direct=None, find: Optional[dict] = None, find_only: bool = False) -> dict:
    """root 를 1단계 자식 단위로 쪼개 processes 개 프로세스로 병렬 스캔한다.

    node_mounts: root 와 같은 디렉터리를 가리키는 다른 마운트 경로들(분산 마운트 — 같은 저장소를 다른 노드로 마운트).
    같은 폴더로 확인된 것만 쓰고(mounts.same_dir), 단위를 **한가한 마운트**에 맡긴다. 마운트가 단위 루트를 읽지 못하면
    그 값은 버리고 기본 경로(root)로 다시 훑는다(합계는 마운트 수와 무관하게 같다). 결과의 경로는 모두 root 기준.
    threads_per_proc>1 이면 각 프로세스가 자기 단위를 다시 T 스레드로 훑어 **NFS 왕복
    지연을 은닉**한다(고지연 NAS 에서 프로세스×스레드 2단 병렬 = 동시 in-flight stat 을
    processes×T 로 키워 처리량을 끌어올림). 로컬 빠른 저장소에선 스레드가 이득 없으니 1 유지.
    spill_secs: 작업 분배(2.4.0) — 넘겨줄 단위가 없는데 노는 프로세스가 있으면, 이보다 오래 돈 단위 중 **아직 열지 않은
    폴더가 가장 많은** 워커에게 가장 얕은 폴더를 (할 일의 절반까지) 넘겨 달라고 한다. 넘긴 워커는 하던 일을 계속하고,
    넘겨받은 폴더는 같은 1단계 폴더 몫의 새 단위가 되어 같은 규칙을 따른다. 기본 0.1초(GIVE_MIN_SECS — 2.0.0~2.3.0 은
    2초 뒤 오래 돈 단위 모두가 할 일을 통째로 돌려보내고 끝냈다). 단위가 많아질수록 기다리는 시간을 늘린다
    (단위 5,000개마다 +1배) — 며칠 도는 거대 스캔에서 단위 수(저장 행·메모리)가 끝없이 불어나지 않게. 0 = 끔.
    exclude: 제외 디렉터리 규칙(excludes.py) — 내려가지도 세지도 않는다.
    stop_event: 설정되면 새 단위를 넣지 않고 도는 워커를 끝내 '중지(부분)' 결과를 돌려준다.
    skip_ctl: 스캔 중 건너뛰기 요청 통로 — take() 가 새로 요청된 폴더 경로(스캔 루트 기준) 목록을 돌려주는 객체.
    요청된 폴더는 지금부터 훑지 않는다: 목록을 읽던 중이면 그 폴더에서 센 값을 버리고, 아직 열지 않은 폴더·기다리는
    단위도 건너뛴다(이미 끝까지 훑은 폴더의 값은 그대로). 건너뛴 폴더는 결과의 skipped·제외 수·제외 경로에 남는다.
    skip_dir_secs: 한 폴더의 목록 읽기가 이 초를 넘으면 스스로 건너뛴다(0=끔).
    skip_direct: 재개할 때 '직속 파일만 세는 단위'로 남아 있으면 훑지 않을 폴더들(그 폴더의 직속 파일에서 응답이 멈춰
    강제로 건너뛴 경우 — 하위 폴더 단위는 그대로 훑는다. 제외 규칙으로 빼면 하위까지 빠져 값이 어긋난다).
    checkpoint={"db", "run_id"}: 단위가 끝날 때마다 결과를 저장하고, 같은 run 의 저장분이 있으면 끝난 단위를 건너뛰고
    남은 단위만 이어서 훑는다(중지·비정상 종료 뒤 재개). 도는 중이던 단위는 처음부터 다시 훑는다.
    find={"spec": {"patterns", "case", "mode"}, "dir": 저장 폴더, "min_free": 바이트}: 훑는 김에 파일 이름을 찾아
    그 목록을 저장 폴더에 남긴다(findfiles.py). 워커가 단위마다 조각 파일을 쓰고, 코디네이터는 단위가 끝날 때 합계만
    받는다 — 용량 값을 합치는 바로 그 자리에서 받아들이므로, 버려지는 단위(분산 마운트 장애로 다시 훑기·중지로 끝낸
    워커)의 찾은 목록도 함께 버려져 겹치지 않는다. 결과의 "find" 에 요약, 진행 보고의 "find" 에 지금까지 찾은 수.
    find_only(2.19.0): 찾기만 — 용량을 세지 않는다. 파일마다 stat 하지 않고 이름을 먼저 견줘 **맞은 파일만** stat 한다
    (찾은 목록의 크기·시각·소유자 · 기간 조건 · 지우기 전 확인에 쓴다). 폴더 stat · 하드링크 중복 차감도 하지 않는다.
    결과의 total_files 는 훑은 파일 수(이름만 본 것 포함), total_bytes 는 0, "find_only": True. 찾기(find)가 없으면 무시한다.
    """
    root = os.path.abspath(root)
    if not os.path.isdir(root):
        return {"ok": False, "error": "디렉터리가 아니거나 접근 불가: %s" % root}
    t0 = time.time()
    tpp = max(1, int(threads_per_proc or 1))
    deadline = (t0 + max_seconds) if max_seconds else 0.0   # 오토튜닝 시간상자(0=무제한)
    exc = _excl.Matcher(exclude or ())

    opts = {"one_fs": bool(one_file_system), "hardlink_dedup": bool(hardlink_dedup),
            # 롱테일 분할: 이 초보다 오래 돈 단위가 노는 프로세스를 보면 안 연 하위 폴더를 돌려보낸다.
            # 오토튜닝(시간상자)에선 끈다 — 짧은 측정이 쪼개지면 처리량 비교가 흔들린다.
            "spill_secs": 0.0 if deadline else max(0.0, float(spill_secs or 0)),
            "exclude": _excl.normalize(exclude or []),
            # 한 폴더의 목록 읽기 시간 제한(자동 건너뛰기) — 오토튜닝(시간상자)에선 끈다
            "dir_secs": 0.0 if deadline else max(0.0, float(skip_dir_secs or 0))}
    # ---- 분산 마운트: 같은 폴더로 확인된 것만 쓴다(다른 저장소를 잘못 주면 다른 트리를 세게 된다) ----
    pool: list = []             # [{path, dev, inflight, assigned, suspect, units, files, bytes, secs, errors, fails, dead}]
    watch_stop = threading.Event()   # 분산 마운트 응답 감시를 끝낸다(2.24.1)
    mounts_dropped: list = []   # 쓰지 않는 마운트 [{path, reason}]
    prim = {"units": 0, "files": 0, "bytes": 0, "secs": 0.0, "errors": 0}   # 기본 경로(root)로 훑은 단위
    prior_m: dict = {}          # 이전 세션(재개 전)에 마운트별로 끝낸 몫
    n_failover = 0              # 마운트가 단위 루트를 못 읽어 기본 경로로 다시 훑은 단위 수
    dev_alias: dict = {}        # 마운트의 장치 번호 → 기본 경로의 장치 번호(하드링크 키를 하나로)
    if node_mounts:
        from . import mounts as _mounts
        _nested = _mounts.nested_mounts(root)
        try:
            _rdev = os.stat(root).st_dev
        except OSError:
            _rdev = None
        _cands = []
        for _nm in node_mounts:
            _nm = os.path.abspath(str(_nm))
            if _nm not in _cands:
                _cands.append(_nm)
        if _nested:
            mounts_dropped.extend({"path": _nm, "reason": "스캔 경로 아래에 따로 마운트된 파일시스템이 있어 "
                                                          "분산하지 않습니다(%s)" % _nested[0]} for _nm in _cands)
            _cands = []
        # 확인은 동시에·제한 시간으로 — 응답 없는 마운트(hard)가 스캔 시작을 붙잡지 않게
        for _nm, (_ok, _why, _dev) in zip(_cands, _mounts.probe_many(root, _cands)):
            if not _ok:
                mounts_dropped.append({"path": _nm, "reason": _why})
                continue
            if _dev is not None and _rdev is not None and _dev != _rdev:
                dev_alias[_dev] = _rdev
            pool.append({"path": _nm, "dev": _dev, "inflight": 0, "assigned": 0, "suspect": 0, "units": 0,
                         "files": 0, "bytes": 0, "secs": 0.0, "errors": 0, "fails": 0, "revived": 0, "dead": None})

    # ---- 스캔 중 건너뛰기 ----
    skip_paths: list = []       # 건너뛰기로 한 폴더(스캔 루트 기준 경로) — 워커에게 알린 순서
    skip_set: set = set()
    skipped_all: list = []      # 실제로 건너뛴 폴더 [{"path", "reason", "direct"}] — direct: 직속 파일만 버림(하위는 따로)
    skip_seen: set = set()      # skipped_all 에 넣은 (경로, direct) — 같은 폴더는 한 번만
    skip_sh = None              # 이 스캔의 건너뛰기 공유 메모리(_skip_shared) — 풀을 만들 때 준비
    skip_tok = None

    def _note_skip(lp, why) -> bool:
        """건너뛴 폴더로 남긴다(같은 폴더는 한 번만 — 워커의 즉시 알림과 단위 결과가 같은 폴더를 두 번 보낸다)."""
        direct = why.endswith(":direct")
        if (lp, direct) in skip_seen:
            return False
        skip_seen.add((lp, direct))
        skipped_all.append({"path": lp, "reason": why.split(":")[0], "direct": direct})
        if len(xp_all) < _excl.LOG_MAX:
            xp_all.append((lp, lp))
        if ck is not None:
            try:
                ck.log_excluded([(lp, lp)])
            except Exception:  # noqa: BLE001
                pass
        return True

    def _mstat(st, f_, b_, secs_, e_):
        st["units"] += 1
        st["files"] += f_
        st["bytes"] += b_
        st["secs"] += secs_
        st["errors"] += e_

    total_bytes = 0
    total_files = 0
    errors = 0
    total_dirs = 1   # 루트 자신
    n_excl = [0]     # 제외한 디렉터리 수(안내용)
    xp_all: list = []   # 이번 세션에 제외한 폴더 [(논리 경로, 규칙)] — 앞 excludes.LOG_MAX 개만
    per_top = []
    failed_units: list = []     # 워커 실패(예외) — 0바이트 성공으로 합치지 않고 따로 보고한다
    workers_live: dict = {}     # 단위 경로 → 마지막 진행 보고(파일/바이트/현재 경로/pid/시각)
    n_spilled = 0               # 작업 분배로 다른 워커에게 넘어간 폴더 수(진단용 — 예전 '롱테일 분할로 다시 나눈 폴더')
    n_moves = [0]               # 넘겨받은 횟수(노는 워커가 다른 단위의 일을 나눠 받음)
    gave_set: set = set()       # 넘겨받아 따로 단위가 된 폴더(논리 경로 — 재개 땐 저장분의 parent 가 있는 단위)
    gave_sorted: list = []      # 같은 것을 정렬해 둔다 — 어떤 경로 '아래'의 것을 이분 탐색으로 찾는다

    def _gave_add(lp: str) -> None:
        if lp not in gave_set:
            gave_set.add(lp)
            bisect.insort(gave_sorted, lp)

    def _gave_under(p: str) -> list:
        """p 아래(자기 제외)에서 따로 단위가 된 폴더 전부 — 누가 넘겼든. p 를 훑는 단위는 이 폴더들을 열지도 세지도
        않는다(그 단위가 따로 센다). 넘긴 단위 자신만의 목록이면 부족하다: 다시 훑는 단위(재개·마운트 재시도)가 예전에
        넘긴 폴더 E 의 조상 D 를 새로 넘기면, D 를 맡은 단위도 E 를 건너뛰어야 한다(2.4.0 리뷰에서 재현한 이중 집계)."""
        pre = p.rstrip("/") + "/"
        i = bisect.bisect_left(gave_sorted, pre)
        j = bisect.bisect_left(gave_sorted, pre[:-1] + "0")      # '/' 다음 글자 — 접두사가 pre 인 것은 [i, j) 에 모인다
        return gave_sorted[i:j]
    top_found: dict = {}        # 1단계 폴더 → 끝난 단위에서 찾은 파일 수(분배 표)
    hl_dup_bytes = 0
    top_acc: dict = {}          # 1단계 폴더 → [bytes, files, dirs, 실패 단위, 오류, 작업 시간(초)]
    top_pending: dict = {}      # 1단계 폴더 → 아직 끝나지 않은 단위 수(중지 시 '부분 값' 표시)
    prior_secs = 0.0            # 이전 세션까지의 활성 시간(재개)
    done_n = 0
    ck = _Checkpoint(checkpoint) if checkpoint else None
    resumed = None
    try:
        resumed = ck.load() if ck is not None else None
    except Exception:  # noqa: BLE001 — 저장분을 못 읽으면 처음부터(정확성 우선)
        resumed = None

    def _acc(top):
        return top_acc.setdefault(top, [0, 0, 0, 0, 0, 0.0, 0])

    # ---- 파일 찾기: 저장 폴더 준비(재개면 끝난 단위의 값만 이어받는다). 오토튜닝(시간상자)에선 하지 않는다 ----
    fcol = None
    if find and find.get("spec") and find.get("dir") and not deadline:
        fcol = _find.Collector(find["spec"], find["dir"], find.get("min_free"))
        if fcol.start({u["id"] for u in resumed["units"] if u["state"] == "done"}
                      if resumed is not None else None):
            opts["find"] = fcol.worker_spec()
    f_on = fcol is not None and fcol.ok
    fo_root = bool(find_only and f_on)          # 찾기만(2.19.0) — 워커에도 알린다(찾기가 없으면 보통 스캔)
    if fo_root:
        opts["find_only"] = True

    units: list = []            # [(논리 경로, 1단계 폴더, 재귀 여부, 저장 id 또는 None)]
    resumed_dropped: list = []
    resumed_direct: list = []
    _skip_direct = {os.path.abspath(str(x)) for x in (skip_direct or [])}
    if resumed is not None:
        total_bytes = resumed["root_bytes"]          # 단위 값은 단위 간 하드링크 중복을 뺀 뒤 저장했다
        total_files = resumed["root_files"]
        errors = resumed["root_errors"]
        n_excl[0] = resumed["root_excluded"]
        root_x = resumed["root_excluded"]
        hl_dup_bytes = resumed["hl_dup_bytes"]
        n_spilled = resumed["spilled"]
        prior_secs = resumed["active_secs"]
        hl_seen = set(resumed["hl"])
        _id_path = {u["id"]: u["path"] for u in resumed["units"]}
        for u in resumed["units"]:                     # 넘겨받은 단위 — 그 위를 훑는 단위는 이 폴더를 건너뛴다
            if u.get("parent") in _id_path:
                _gave_add(u["path"])
        for u in resumed["units"]:
            if u["state"] == "done":
                total_bytes += u["bytes"]
                total_files += u["files"]
                total_dirs += u["dirs"]
                errors += u["errors"]
                n_excl[0] += u["excluded"]
                a = _acc(u["top"])
                a[0] += u["bytes"]
                a[1] += u["files"]
                a[2] += u["dirs"]
                a[4] += u["errors"]
                a[5] += u["secs"]
                a[6] += u["excluded"]
                done_n += 1
                _mstat(prior_m.setdefault(u["mount"], {"units": 0, "files": 0, "bytes": 0, "secs": 0.0, "errors": 0})
                       if u.get("mount") else prim, u["files"], u["bytes"], u["secs"], u["errors"])
            else:                                      # pending·failed(다시 시도)
                if (not u["rec"]) and u["path"] in _skip_direct:
                    n_excl[0] += 1                     # 직속 파일에서 멈춰 강제로 건너뛴 단위 — 직속 파일만 뺀다
                    _acc(u["top"])[6] += 1
                    resumed_direct.append((u["id"], u["path"]))
                    done_n += 1
                    continue
                _xr = exc.which_under(root, u["path"]) if exc.active else None
                if _xr is not None:
                    # 멈춘 뒤 제외 규칙에 든 단위(강제 건너뛰기: 중지 → 규칙 추가 → 재개) — 다시 훑지 않는다.
                    # 단위의 루트 자신에는 워커가 규칙을 대지 않으므로 여기서 걸러야 같은 폴더에서 또 멈추지 않는다.
                    n_excl[0] += 1
                    _acc(u["top"])[6] += 1
                    if len(xp_all) < _excl.LOG_MAX:
                        xp_all.append((u["path"], _xr))
                    resumed_dropped.append((u["id"], u["path"], _xr))
                    done_n += 1
                    continue
                units.append((u["path"], u["top"], u["rec"], u["id"]))
                top_pending[u["top"]] = top_pending.get(u["top"], 0) + 1
                _acc(u["top"])
        for _uid, _up, _xr in resumed_dropped:
            try:
                ck.done(_uid, 0, 0, 0, 0, 0.0, 1, [])
                ck.log_excluded([(_up, _xr)])
            except Exception:  # noqa: BLE001
                pass
        for _uid, _up in resumed_direct:
            try:
                ck.done(_uid, 0, 0, 0, 0, 0.0, 1, [])
            except Exception:  # noqa: BLE001
                pass
            _note_skip(_up, "hang:direct")
    else:
        child_dirs: List[str] = []
        root_dev = None
        root_hl = _HardLinks()
        fw_root = None             # 루트 직속 파일의 찾기(코디네이터가 직접 훑으므로 여기서 견준다)
        if f_on:
            try:
                fw_root = _find.UnitWriter(opts["find"], _find.ROOT_UID, root)
            except Exception:  # noqa: BLE001
                fw_root = None
        fm_root = fw_root.match if fw_root is not None else None
        ft_root = fw_root.when if fw_root is not None else None
        root_lm: list = []
        root_blk = None
        try:
            rst = os.stat(root)   # 루트가 심볼릭 링크면 대상 폴더 — 단위 스캔·threads 엔진과 같게(23회차 점검: 링크 자체 95B)
            if not fo_root:       # 찾기만이면 용량을 세지 않는다(-x 의 기준 장치는 그대로 쓴다)
                total_bytes += _entry_bytes(rst, size_mode)
            if one_file_system:
                root_dev = rst.st_dev
        except OSError:
            pass
        try:
            with os.scandir(root) as it:
                for e in it:
                    try:
                        if e.is_dir(follow_symlinks=False):
                            if not _other_fs(e, root_dev):
                                _xr = exc.which(e.path) if exc.active else None
                                if _xr is not None:
                                    n_excl[0] += 1
                                    if len(xp_all) < _excl.LOG_MAX:
                                        xp_all.append((e.path, _xr))
                                else:
                                    child_dirs.append(e.path)
                        elif fo_root:              # 찾기만 — 이름이 맞은 파일만 stat(목록 쓰기를 못 열었으면 세기만)
                            total_files += 1
                            _pi = fm_root(e.name) if fm_root is not None else -1
                            if _pi >= 0:
                                st = e.stat(follow_symlinks=False)
                                _x = ft_root(e.path, st) if ft_root is not None else -1
                                if _x is not None:
                                    root_lm.append((e.name, st.st_size, int(st.st_mtime), st.st_uid, _pi,
                                                    st.st_mode, _x))
                                    if len(root_lm) >= _find.FLUSH_ITEMS:
                                        root_blk = fw_root.add(root_blk, root, root_lm)
                                        root_lm = []
                            if (total_files & 4095) == 0 and _expired(deadline):
                                break
                        else:
                            st = e.stat(follow_symlinks=False)
                            eb = _entry_bytes(st, size_mode)
                            if hardlink_dedup and st.st_nlink > 1:
                                eb = root_hl.bytes_for(st, eb)
                            total_bytes += eb
                            total_files += 1
                            if fm_root is not None:
                                _pi = fm_root(e.name)
                                if _pi >= 0:
                                    _x = ft_root(e.path, st) if ft_root is not None else -1
                                    if _x is not None:
                                        root_lm.append((e.name, st.st_size, int(st.st_mtime), st.st_uid, _pi,
                                                        st.st_mode, _x))
                                        if len(root_lm) >= _find.FLUSH_ITEMS:
                                            root_blk = fw_root.add(root_blk, root, root_lm)
                                            root_lm = []
                            if (total_files & 4095) == 0 and _expired(deadline):
                                break                      # 루트 직속 파일이 거대해도 시간상자 준수
                    except OSError:
                        errors += 1
        except OSError as exc_:
            if fw_root is not None:
                fcol.discard(_find_close(fw_root))
            if fcol is not None:
                fcol.finish(False)
            return {"ok": False, "error": "%s: %s" % (type(exc_).__name__, exc_)}
        if fw_root is not None:
            # 저장분(체크포인트)을 만들기 전에 확정한다 — 그 사이에 죽으면 저장분이 없어 처음부터 다시 훑는다(빠짐 없음)
            if root_lm:
                fw_root.add(root_blk, root, root_lm)
            fcol.accept(_find.ROOT_UID, root, root, False, _find_close(fw_root))
        # 단위 간 하드링크 중복 차감: 먼저 끝난 단위(또는 루트 직속 파일)가 용량을 갖고, 나중 단위는 차감한다.
        hl_seen = set(root_hl.open().keys())
        root_x = n_excl[0]                             # 루트 바로 아래 제외 폴더 수
        if child_dirs:
            # 적응형 깊이 분할: 1단계 자식이 프로세스보다 적으면 더 깊이 펼쳐 병렬 단위를
            # 늘린다(자식 적은 영역의 작업 불균형 완화). 펼친 부모는 직속 파일만, 자식은
            # 재귀로 스캔 → 누락/중복 없음. per_top 은 원래 1단계 자식(top)으로 합산.
            # 목표는 요청한 프로세스 수 기준이다(예전엔 min(processes, 최초 자식 수) 로 묶어,
            # 자식이 1~2개인 루트에선 목표 4~8 에서 펼치기를 멈춰 프로세스가 놀았다).
            plan = _split_units(child_dirs, int(processes or 1), deadline=deadline, ref_dev=root_dev,
                                exclude=exc, counter=n_excl, stop_event=stop_event)
        else:
            plan = []
        ids = [None] * len(plan)
        if ck is not None:
            ids = ck.init(total_bytes, total_files, errors, n_excl[0], hl_seen, plan, xp_all)
        for (up, top, rec), uid in zip(plan, ids):
            units.append((up, top, rec, uid))
            top_pending[top] = top_pending.get(top, 0) + 1
            _acc(top)

    for _m in pool:                                    # 재개: 같은 마운트의 이전 몫을 이어 붙인다
        _pv = prior_m.pop(_m["path"], None)
        if _pv:
            for _k in ("units", "files", "bytes", "secs", "errors"):
                _m[_k] += _pv[_k]
    procs = max(1, min(int(processes or 1), len(units) or 1))
    stopped = False

    if units:
        import multiprocessing
        from concurrent.futures import ProcessPoolExecutor
        global _PROG_Q
        q = None
        ex = None
        try:
            ctx = multiprocessing.get_context("fork")
            q = ctx.Queue()
            _PROG_Q = q                       # fork 자식이 물려받는다
            # 이 스캔의 공유 상태(건너뛸 폴더 목록·워커별 '지금 연 폴더'·맡은 단위와 열지 않은 폴더 수·진행 큐)를 토큰으로
            # 등록한다 — 동시에 도는 다른 스캔과 섞이지 않는다. 풀을 만들기 전에 등록해야 fork 된 워커가 물려받는다.
            try:
                skip_sh = _skip_shared(ctx, procs)
                skip_sh["q"] = q
                skip_tok = "%d-%d-%d" % (os.getpid(), id(skip_sh), int(t0 * 1000))
                _SKIP_REG[skip_tok] = skip_sh
                opts["skip_token"] = skip_tok
            except Exception:  # noqa: BLE001 — 공유 메모리를 못 쓰는 환경: 건너뛰기만 못 쓰고 스캔은 그대로 돈다
                skip_sh = skip_tok = None
                opts.pop("skip_token", None)
            try:
                ex = ProcessPoolExecutor(max_workers=procs, mp_context=ctx)
            except TypeError:                 # Python 3.6: mp_context 없음(리눅스 기본 fork)
                ex = ProcessPoolExecutor(max_workers=procs)
        except (ValueError, AttributeError, OSError):   # fork 불가 환경 — 진행 보고 없이 진행
            _PROG_Q = None
            if skip_tok is not None:
                _SKIP_REG.pop(skip_tok, None)
            skip_sh = skip_tok = None
            opts.pop("skip_token", None)
            q = None
            ex = ProcessPoolExecutor(max_workers=procs)
        if skip_ctl is not None:
            try:
                skip_ctl.supported = skip_sh is not None     # fork 를 못 쓰는 환경이면 요청을 받을 수 없다(요청 쪽이 알린다)
            except Exception:  # noqa: BLE001
                pass
        try:
            # 한꺼번에 다 넣고 wait(남은 전부)를 반복하면 완료마다 남은 수만큼 돌아 O(N²)였다 — 루트 아래 폴더 4만 개에 74초,
            # 30만 개는 5분 넘게 안 끝났다(23회차 점검). 진행 중 작업 수를 창(window)으로 묶고, 끝난 작업은 콜백이 큐에
            # 넣어 하나씩 꺼낸다(선형).
            import queue as _queue
            futs = {}
            doneq = _queue.Queue()
            # 분산 마운트를 쓰면 창을 줄인다 — 마운트는 넣을 때 정하므로, 미리 많이 넣어 두면 느려진 노드에 일이 묶인다
            window = max(8, procs * 4) if pool else max(64, procs * 8)
            next_j = 0
            retry: list = []            # 기본 경로로 다시 훑을 단위 [(논리 경로, top, rec, uid, 실패한 마운트 번호)]
            sp_nm: dict = {}            # 훑는 경로 → 그 마운트 경로(진행 보고의 경로를 논리 경로로 되돌린다)
            live_sp: set = set()        # 지금 돌고 있는 단위의 훑는 경로 — 끝난 단위의 늦은 보고를 버린다
            # ---- 작업 분배(2.4.0) ----
            give_ok = bool(opts["spill_secs"]) and skip_sh is not None and q is not None and "useq" in skip_sh
            useq_next = [0]
            seq_run: dict = {}          # 단위 번호 → (1단계 폴더, 논리 경로, 훑는 경로, 마운트 경로 또는 None, 저장 id)
            seq_live: set = set()       # 넣었고 아직 결과를 받지 않은 단위 번호
            sp_top: dict = {}           # 훑는 경로 → 1단계 폴더(분배 표 — 도는 단위의 진행 파일 수)
            ask_at: dict = {}           # 칸 → 마지막으로 넘겨 달라고 한 시각(같은 칸을 연달아 조르지 않게)
            ask_info: dict = {}         # 단위 번호 → (그때 열지 않은 폴더 수, 노는 프로세스 수)
            dist_ev: list = []          # 최근 넘겨받은 일 [{t, top, n, pend, idle}] (앞 DIST_EVENTS 개)
            dist_cache = [0.0, None]

            opts_by_nm: dict = {}

            def _opts_for(nm):
                """분산 마운트로 바꾼 경로에서 훑는 워커엔 (1) 절대 경로 제외 규칙도 같은 이름공간으로 — 예전엔 워커가
                /mnt/node2/... 경로로 비교해 '/mnt/hadoop/...' 규칙이 하나도 맞지 않았다(50회차 점검)
                (2) 하드링크 키의 장치 번호를 기본 경로 것으로(dev_alias)."""
                if not nm or nm == root:
                    return opts
                o = opts_by_nm.get(nm)
                if o is None:
                    o = dict(opts)
                    if opts["exclude"]:
                        rr = root.rstrip("/")
                        o["exclude"] = [(nm.rstrip("/") + r[len(rr):]) if (r.startswith("/") and
                                        (r == rr or r.startswith(rr + "/"))) else r
                                        for r in opts["exclude"]]
                    if dev_alias:
                        o["dev_alias"] = dev_alias
                    o["lroot"], o["mroot"] = root, nm          # 건너뛰기 목록은 스캔 루트 기준 경로다
                    opts_by_nm[nm] = o
                return o

            skip_data = [b""]

            def _take_skips():
                """새 건너뛰기 요청을 받아 워커에게 알린다(공유 메모리에 목록 → 길이 → 세대 순으로 쓴다 — 목록은 뒤에만
                붙으므로 쓰는 중에 읽혀도 앞부분은 그대로다). 목록에 다 못 싣는 요청은 받지 않는다(워커와 코디네이터가
                다른 목록을 보지 않게)."""
                if skip_ctl is None or skip_sh is None:
                    return
                try:
                    new = list(skip_ctl.take() or [])
                except Exception:  # noqa: BLE001
                    new = []
                data = skip_data[0]
                changed = False
                for p_ in new:
                    p_ = os.path.abspath(str(p_))
                    if p_ == root or not p_.startswith(root.rstrip("/") + "/") or p_ in skip_set or "\n" in p_:
                        continue
                    line = p_.encode("utf-8", "surrogateescape") + b"\n"
                    if len(data) + len(line) > SKIP_BUF_SIZE:
                        continue
                    data += line
                    skip_paths.append(p_)
                    skip_set.add(p_)
                    changed = True
                if not changed:
                    return
                skip_data[0] = data
                skip_sh["buf"][:len(data)] = data
                skip_sh["len"].value = len(data)
                skip_sh["gen"].value += 1

            def _pick():
                """한가한 마운트(맡은 단위가 가장 적은 곳) — 느린 노드엔 일이 쌓여 덜 간다. 같으면 지금까지 덜 받은 곳.
                방금 단위 루트를 못 읽은 마운트(확인 중 3개 이상)는 잠시 건너뛴다 — 고장 난 마운트는 일이 금방 끝나
                '한가해' 보여 일을 다 끌어간다."""
                best = None
                for i, m_ in enumerate(pool):
                    if m_["dead"] or m_["suspect"] >= 3 or m_.get("hung"):
                        continue
                    if best is None or (m_["inflight"], m_["assigned"]) < (pool[best]["inflight"], pool[best]["assigned"]):
                        best = i
                return best

            def _submit_more():
                nonlocal next_j, done_n
                while len(futs) < window and (retry or next_j < len(units)):
                    from_retry = bool(retry)
                    if from_retry:
                        upath, top, rec, uid, retry_of = retry[0]
                        mi = None
                    else:
                        upath, top, rec, uid = units[next_j]
                        retry_of = None
                        mi = _pick() if pool else None
                    if skip_set and upath in skip_set:
                        # 건너뛰기로 한 폴더가 아직 기다리는 단위다 — 훑지 않는다(센 것 없음)
                        if _note_skip(upath, "manual" if rec else "manual:direct"):
                            n_excl[0] += 1
                            _acc(top)[6] += 1
                        top_pending[top] = max(0, top_pending.get(top, 1) - 1)
                        if ck is not None and uid is not None:
                            ck.done(uid, 0, 0, 0, 0, 0.0, 1, [])
                        done_n += 1
                        if from_retry:
                            pool[retry_of]["suspect"] = max(0, pool[retry_of]["suspect"] - 1)
                            retry.pop(0)
                        else:
                            next_j += 1
                        continue
                    nm = pool[mi]["path"] if mi is not None else None
                    if nm == root:
                        nm = None
                    sp = _remap(upath, root, nm) if nm else upath
                    _o = _opts_for(nm)
                    useq_next[0] += 1
                    seq = useq_next[0]
                    if give_ok:                        # 단위 번호 — 워커가 칸에 적고, 그 번호로 온 '넘겨 달라'만 따른다
                        _o = dict(_o, useq=seq)
                    _gs = _gave_under(upath) if (rec and gave_sorted) else None
                    if _gs:                            # 이 단위 아래에서 따로 단위가 된 폴더 — 열지도 세지도 않는다
                        _o = dict(_o, gave_skip=_gs)
                    if f_on:                           # 찾은 목록의 조각 이름 — 단위 id 로(다시 훑으면 덮어쓴다)
                        _o = dict(_o, find_part=fcol.part_name(uid))
                    try:
                        f = ex.submit(scan_subtree, sp, size_mode, 0, tpp if rec else 1, rec, deadline, _o)
                    except (RuntimeError, OSError) as exc_:   # BrokenProcessPool(워커가 죽음)도 RuntimeError
                        # 워커가 죽어 풀이 깨지면 남은 단위는 '실패'로 남기고 멈춘다 — 예전처럼 부분 결과를 돌려준다
                        # (창으로 바꾼 뒤 BrokenProcessPool 이 전체를 중단시켰다, 24회차 점검)
                        _msg = "%s: %s" % (type(exc_).__name__, exc_)
                        for _u, _top, _uid in ([(x[0], x[1], x[3]) for x in retry]
                                               + [(x[0], x[1], x[3]) for x in units[next_j:]]):
                            failed_units.append({"path": _u, "top": _top, "error": _msg})
                            _acc(_top)[3] += 1
                            if ck is not None and _uid is not None:
                                ck.fail(_uid, _msg)
                        del retry[:]
                        next_j = len(units)
                        return
                    futs[f] = (top, upath, sp, mi, uid, rec, retry_of, seq)
                    seq_run[seq] = (top, upath, sp, nm, uid)
                    seq_live.add(seq)
                    sp_top[sp] = top
                    live_sp.add(sp)
                    if nm:
                        sp_nm[sp] = nm
                    if mi is not None:
                        pool[mi]["inflight"] += 1
                        pool[mi]["assigned"] += 1
                    f.add_done_callback(doneq.put)
                    if from_retry:
                        retry.pop(0)
                    else:
                        next_j += 1

            def _take_gave(seq, dirs) -> int:
                """워커가 넘긴 폴더를 새 단위로(같은 1단계 폴더 몫). 진행 큐 알림과 단위 결과 둘 다로 오므로 한 번만 받는다.
                저장분에 '넘긴 단위' id 를 함께 적는다 — 그 위를 다시 훑는 단위(재개·마운트 재시도)가 이 폴더를 건너뛰게."""
                nonlocal n_spilled
                info = seq_run.get(seq)
                if info is None or not dirs:
                    return 0
                top, _upath, _sp, nm, uid = info
                new = 0
                for p_ in dirs:
                    lp = os.path.join(root, os.path.relpath(p_, nm)) if nm else p_
                    if lp in gave_set:                 # 큐 알림과 결과로 두 번 받음 — 이미 단위다(한 번만)
                        continue
                    _gave_add(lp)
                    nid = ck.add(lp, top, True, parent=uid) if ck is not None else None
                    units.append((lp, top, True, nid))
                    top_pending[top] = top_pending.get(top, 0) + 1
                    new += 1
                if new:
                    n_spilled += new
                    n_moves[0] += 1
                    pd_, idle_ = ask_info.get(seq, (0, 0))
                    dist_ev.insert(0, {"t": time.time(), "top": top, "n": new, "pend": pd_, "idle": idle_})
                    del dist_ev[DIST_EVENTS:]
                return new

            def _ask_idle() -> None:
                """넘겨줄 단위가 없는데 노는 프로세스가 있으면, 아직 열지 않은 폴더가 가장 많은 워커에게 필요한 만큼 넘겨
                달라고 한다(그 워커는 하던 일을 계속한다). 막 시작한 단위는 곧 끝날 수 있어 GIVE_MIN_SECS 뒤부터 —
                단위가 많아질수록 더 기다린다(단위 수 폭증 방지)."""
                if not give_ok or next_j < len(units) or retry:
                    return
                idle = procs - len(futs)
                if idle <= 0:
                    return
                sh = skip_sh
                now = time.monotonic()
                age_min = opts["spill_secs"] * (1.0 + len(units) / 5000.0)
                outstanding = 0
                cands = []
                for i in range(sh["n"]):
                    us, a = sh["useq"][i], sh["ask"][i]
                    if a:
                        if a == us and us in seq_live:
                            if now - ask_at.get(i, 0.0) < ASK_TTL:
                                outstanding += max(1, sh["need"][i])
                                continue
                            # 답이 없는 요청(큰 폴더 하나를 오래 읽는 중) — 없던 것으로 보고 아래에서 다시 고른다
                        else:
                            sh["ask"][i] = 0               # 이미 끝난 단위에 남은 요청
                    if not us or us not in seq_live:
                        continue
                    pd = sh["pend"][i]
                    if pd >= 2 and now - sh["ustart"][i] >= age_min and now - ask_at.get(i, 0.0) >= 0.1:
                        cands.append((pd, i, us))
                want = idle - outstanding
                if want <= 0 or not cands:
                    return
                cands.sort(reverse=True)
                for pd, i, us in cands:
                    # 노는 수만큼이 아니라 할 일의 절반까지 넘긴다(얕은 것부터) — 넘겨받은 것이 금방 끝나 또 조르는 왕복을
                    # 줄인다. 남는 것은 기다리는 단위가 되어 다음에 노는 워커가 바로 가져간다.
                    k = min(max(want, min(pd // 2, GIVE_MAX)), pd - 1)
                    sh["need"][i] = k                      # 개수 먼저, 요청은 나중에(워커가 요청을 보면 개수는 이미 적혀 있다)
                    sh["ask"][i] = us
                    ask_at[i] = now
                    ask_info[us] = (int(pd), int(idle))
                    want -= k
                    if want <= 0:
                        break

            def _dist():
                """하위 폴더(1단계)별 작업 분배 — 붙은 워커 수·아직 열지 않은 폴더 수(기다리는 단위 + 도는 워커의 할 일)·훑은
                파일·찾은 파일. 큰 순서로 앞 DIST_TOPS 개, 나머지는 한 줄. 2초마다 새로 센다(1단계 폴더가 아주 많을 수 있다)."""
                now_ = time.time()
                if dist_cache[1] is not None and now_ - dist_cache[0] < DIST_SECS:
                    return dist_cache[1]
                run_top: dict = {}
                busy = 0
                sh = skip_sh
                if sh is not None and "useq" in sh:
                    for i in range(sh["n"]):
                        us = sh["useq"][i]
                        if not us or us not in seq_live:
                            continue
                        busy += 1
                        rt = run_top.setdefault(seq_run[us][0], [0, 0])
                        rt[0] += 1
                        rt[1] += max(0, int(sh["pend"][i]))
                live_f: dict = {}
                live_n: dict = {}
                for spk, w in workers_live.items():
                    t_ = sp_top.get(spk)
                    if t_ is None:
                        continue
                    live_f[t_] = live_f.get(t_, 0) + int(w.get("files") or 0)
                    if w.get("fnd"):
                        live_n[t_] = live_n.get(t_, 0) + sum(w["fnd"])
                rows = []
                for t_ in set(top_acc) | set(top_pending):
                    rt = run_top.get(t_, (0, 0))
                    left = max(0, top_pending.get(t_, 0) - rt[0]) + rt[1]
                    st_ = "reading" if rt[0] else ("waiting" if top_pending.get(t_, 0) else "done")
                    rows.append((t_, st_, rt[0], left, top_acc.get(t_, (0, 0))[1] + live_f.get(t_, 0),
                                 top_found.get(t_, 0) + live_n.get(t_, 0)))
                order = {"reading": 0, "waiting": 1, "done": 2}
                rows.sort(key=lambda r_: (order[r_[1]], -r_[3], -r_[4]))
                def _rel(t_):
                    return "." if t_ == root else os.path.relpath(t_, root)
                out = [{"top": _rel(r_[0]), "state": r_[1], "workers": r_[2], "unopened": r_[3], "files": r_[4],
                        "found": r_[5]} for r_ in rows[:DIST_TOPS]]
                rest = rows[DIST_TOPS:]
                cnt = {"reading": 0, "waiting": 0, "done": 0}
                for r_ in rows:
                    cnt[r_[1]] += 1
                d_ = {"tops": out, "n_tops": len(rows), "reading": cnt["reading"], "waiting": cnt["waiting"],
                      "done": cnt["done"], "unopened": sum(r_[3] for r_ in rows), "procs": procs, "busy": busy,
                      "moves": n_moves[0], "gave_dirs": n_spilled, "on": give_ok, "find": bool(f_on),
                      "more": ({"n": len(rest), "workers": sum(r_[2] for r_ in rest), "unopened": sum(r_[3] for r_ in rest),
                                "files": sum(r_[4] for r_ in rest), "found": sum(r_[5] for r_ in rest)} if rest else None),
                      "events": [dict(e_, top=_rel(e_["top"])) for e_ in dist_ev]}
                dist_cache[0], dist_cache[1] = now_, d_
                return d_

            last_prog = 0.0

            def _drain():
                if q is None:
                    return
                while True:
                    try:
                        _item = q.get_nowait()
                    except Exception:  # noqa: BLE001 — 비었거나 닫힘
                        return
                    if _item and _item[0] == "give":
                        # 워커가 넘긴 폴더(작업 분배) — 바로 새 단위로 만들어 노는 워커에게 준다
                        _take_gave(_item[2], _item[3])
                        continue
                    if _item and _item[0] == "skip":
                        # 워커가 폴더를 건너뛰었다는 즉시 알림 — 단위가 끝나기 전에 남긴다(그 사이 중지·재시작해도
                        # 재개가 그 폴더를 다시 훑지 않게 서버가 바로 제외 규칙에 넣는다). 끝난 단위 것은 결과로 이미 받았다.
                        _, unit, _sp, _why = _item
                        if unit in live_sp:
                            _nmu = sp_nm.get(unit)
                            if _nmu:
                                _nmr = _nmu.rstrip("/")
                                if _sp == _nmr or _sp.startswith(_nmr + "/"):
                                    _sp = root.rstrip("/") + _sp[len(_nmr):]
                            _note_skip(_sp, _why)
                        continue
                    pid, unit, f, b, cur, ts = _item[:6]
                    if unit not in live_sp:
                        # 이미 끝난 단위의 늦은 보고(워커의 마지막 보고가 결과보다 늦게 도착) — 받으면 끝난 단위가
                        # '도는 중'으로 남아 현재 경로·진행 파일 수가 어긋난다(분산 마운트에선 마운트 경로 그대로 보였다)
                        continue
                    _nmu = sp_nm.get(unit)
                    if _nmu and cur:               # 분산 마운트 경로 → 스캔 루트 기준 경로(화면·기록은 한 이름공간)
                        _nmr = _nmu.rstrip("/")
                        if cur == _nmr or cur.startswith(_nmr + "/"):
                            cur = root.rstrip("/") + cur[len(_nmr):]
                    workers_live[unit] = {"pid": pid, "files": f, "bytes": b, "dir": cur, "ts": ts,
                                          "fnd": _item[6] if len(_item) > 6 else None}

            def _handle(fut):
                nonlocal total_bytes, total_files, total_dirs, errors, hl_dup_bytes, n_spilled, done_n, n_failover
                top, upath, sp, mi, uid, rec, retry_of, seq = futs.pop(fut)
                seq_live.discard(seq)
                live_sp.discard(sp)
                sp_top.pop(sp, None)
                workers_live.pop(sp, None)
                nm = sp_nm.pop(sp, None)       # 기본 경로와 다른 마운트로 훑었으면 그 경로
                m = pool[mi] if mi is not None else None
                if m is not None:
                    m["inflight"] -= 1
                if fut.cancelled():
                    return                     # 중지로 시작 못 한 단위 — 저장분엔 '미완료'로 남아 재개 때 훑는다
                try:
                    res_t = fut.result()
                    _, b, f, d, e = res_t[:5]
                    open_hl = res_t[5] if len(res_t) > 5 else {}
                    spill = res_t[6] if len(res_t) > 6 else []
                    usecs = float(res_t[7]) if len(res_t) > 7 else 0.0
                    ux = int(res_t[8]) if len(res_t) > 8 else 0
                    uxp = list(res_t[9]) if len(res_t) > 9 else []
                    root_err = bool(res_t[10]) if len(res_t) > 10 else False
                    uskip = list(res_t[11]) if len(res_t) > 11 else []
                    fres = res_t[12] if len(res_t) > 12 else None
                    ugave = list(res_t[13]) if len(res_t) > 13 else []
                except Exception as exc_:    # noqa: BLE001 — 한 단위 실패가 전체를 막지 않되, 성공으로 위장하지 않는다
                    # 이 단위가 죽기 전에 넘긴 폴더(진행 큐에 와 있는 것)는 새 단위로 받아 둔다 — 못 받은 것은 이 단위를
                    # 다시 훑을 때(재개) 함께 훑는다(받은 것만 '넘긴 폴더'로 저장되므로 빠지거나 겹치지 않는다)
                    _drain()
                    if stopped:
                        return                 # 중지하며 끝낸 워커 — 실패가 아니라 미완료(재개 때 다시)
                    if retry_of is not None:   # 다시 훑던 단위가 예외로 끝남 — 그 마운트의 '확인 중' 표시를 푼다
                        pool[retry_of]["suspect"] = max(0, pool[retry_of]["suspect"] - 1)
                    failed_units.append({"path": upath, "top": top,
                                         "error": "%s: %s" % (type(exc_).__name__, exc_)})
                    _acc(top)[3] += 1
                    top_pending[top] = max(0, top_pending.get(top, 1) - 1)
                    if ck is not None and uid is not None:
                        ck.fail(uid, "%s: %s" % (type(exc_).__name__, exc_))
                    done_n += 1
                    return
                # 넘긴 폴더는 이 단위 값과 따로다 — 이 단위의 값을 버리고 다시 훑더라도 그 폴더들은 새 단위로 훑는다
                # (다시 훑는 이 단위는 그 폴더를 건너뛴다 — gave_skip). '끝남' 저장보다 먼저.
                _take_gave(seq, ugave)
                if nm and root_err:
                    # 분산 마운트로 이 단위의 루트를 읽지 못했거나 마운트·전송 오류가 있었다 → 그 값은 버린다(어디에도
                    # 더하지 않으므로 중복·누락이 없다). 중지 중이면 저장분에 '미완료'로 남겨 재개 때 다시 훑고 —
                    # 예전 초안은 중지 순간 도착한 빈 값을 '완료'로 저장해 그 폴더가 재개 뒤에도 빠졌다(2.0.0 리뷰) —
                    # 아니면 기본 경로로 다시 훑는다. 마운트 탓인지는 다시 훑은 결과로 판단한다.
                    if f_on:
                        fcol.discard(fres)     # 버리는 값 — 찾은 목록도 함께 버린다(다시 훑을 때 새로 쓴다)
                    if stopped:
                        return
                    m["suspect"] += 1
                    retry.append((upath, top, rec, uid, mi))
                    return
                if retry_of is not None:
                    _bm = pool[retry_of]
                    _bm["suspect"] = max(0, _bm["suspect"] - 1)
                    if not root_err:               # 기본 경로로는 읽힌다 → 그 마운트의 문제
                        n_failover += 1
                        _bm["fails"] += 1
                        if _bm["fails"] >= 3 and not _bm["dead"]:
                            # 잠깐 끊겼다 돌아온 마운트를 스캔 끝까지 버리지 않게, 빼기 전에 지금 상태를 한 번 더 본다
                            # (같은 폴더로 확인되면 다시 쓴다 — 최대 3번). 응답이 없거나 다른 폴더면 뺀다.
                            _again = False
                            if _bm["revived"] < 3 and not stopped:
                                try:
                                    _again = bool(_mounts.probe_many(root, [_bm["path"]], timeout=3.0)[0][0])
                                except Exception:  # noqa: BLE001
                                    _again = False
                            if _again:
                                _bm["revived"] += 1
                                _bm["fails"] = 0
                            else:
                                _bm["dead"] = "단위 3개를 연속으로 읽지 못해 쓰지 않음(기본 경로로 이어서 스캔)"
                elif m is not None:
                    m["fails"] = 0
                new_hl = []
                for k, kb in open_hl.items():   # 다른 단위가 이미 센 inode 면 이 단위 몫에서 뺀다
                    if k in hl_seen:
                        b -= kb
                        hl_dup_bytes += kb
                    else:
                        hl_seen.add(k)
                        new_hl.append(k)
                total_bytes += b
                total_files += f
                total_dirs += d
                errors += e
                n_excl[0] += ux
                a = _acc(top)
                a[0] += b
                a[1] += f
                a[2] += d
                a[4] += e                  # 이 1단계 폴더 아래 읽기 오류 수(오류 목록에 이름이 보이게)
                a[5] += usecs              # 이 1단계 폴더를 훑는 데 든 작업 시간(초, 단위 합)
                a[6] += ux                 # 이 1단계 폴더 아래(전체)에서 제외한 폴더 수
                _mstat(m if m is not None else prim, f, b, usecs, e)   # 마운트별 처리(작업 시간 기준)
                if spill:                  # (2.3 이하 워커의 '남은 폴더 전부 돌려보내기' — 지금 워커는 보내지 않는다)
                    n_spilled += len(spill)
                    for p_ in spill:
                        lp = os.path.join(root, os.path.relpath(p_, nm)) if nm else p_
                        nid = ck.add(lp, top, True, parent=uid) if ck is not None else None
                        units.append((lp, top, True, nid))
                        top_pending[top] = top_pending.get(top, 0) + 1
                top_pending[top] = max(0, top_pending.get(top, 1) - 1)
                for _sp, _why in uskip:    # 워커가 건너뛴 폴더(분산 마운트 경로면 스캔 루트 기준으로) — 수는 워커가 세어 보냈다
                    if nm:
                        _nmr, _rr = nm.rstrip("/"), root.rstrip("/")
                        if _sp == _nmr or _sp.startswith(_nmr + "/"):
                            _sp = _rr + _sp[len(_nmr):]
                    _note_skip(_sp, _why)
                if uxp:                    # 제외한 폴더 경로 — 노드 마운트 경로면 논리 경로·원래 규칙으로 되돌려 남긴다
                    if nm:
                        _nmr, _rr = nm.rstrip("/"), root.rstrip("/")
                        uxp = [(_rr + p_[len(_nmr):] if (p_ == _nmr or p_.startswith(_nmr + "/")) else p_,
                                _rr + r_[len(_nmr):] if (r_ == _nmr or r_.startswith(_nmr + "/")) else r_)
                               for p_, r_ in uxp]
                    if len(xp_all) < _excl.LOG_MAX:
                        xp_all.extend(uxp[:_excl.LOG_MAX - len(xp_all)])
                    if ck is not None:
                        ck.log_excluded(uxp)
                if f_on:
                    # '끝남' 저장보다 먼저 확정한다 — 그 사이에 죽으면 재개가 이 단위를 다시 훑고 조각을 덮어쓴다(겹침 없음)
                    fcol.accept(uid, upath, top, rec, fres)
                    if fres:
                        top_found[top] = top_found.get(top, 0) + sum(int(x_ or 0) for x_ in (fres.get("n") or []))
                if ck is not None and uid is not None:
                    ck.done(uid, b, f, d, e, usecs, ux, new_hl, mount=(m["path"] if m is not None else None))
                done_n += 1

            def _find_live():
                """지금까지 찾은 수 = 끝난 단위 합 + 도는 단위가 마지막으로 알린 수."""
                n_ = list(fcol.n)
                for w in workers_live.values():
                    v = w.get("fnd")
                    if v and len(v) == len(n_):
                        for i_ in range(len(n_)):
                            n_[i_] += v[i_]
                return {"n": n_, "total": sum(n_), "bytes": sum(fcol.b), "parts": fcol.parts, "err": fcol.err,
                        "lost": fcol.lost}

            def _watch_mounts():
                """분산 마운트가 답하는지 — 답하지 않으면 hung(새 단위를 보내지 않음), 다시 답하면 푼다(2.24.1).
                이미 그 마운트에서 멈춘 단위는 그대로 기다린다(오류가 나면 지금처럼 기본 경로로 다시 훑는다)."""
                while not watch_stop.wait(HUNG_PROBE_SECS):
                    for m_ in pool:
                        if m_["dead"]:
                            continue
                        ok_, _ = _mounts.responds(m_["path"], timeout=HUNG_PROBE_TIMEOUT)
                        if not ok_ and not m_.get("hung"):
                            m_["hung"] = time.time()
                            m_["hung_n"] = m_.get("hung_n", 0) + 1
                        elif ok_ and m_.get("hung"):
                            m_["hung_secs"] = m_.get("hung_secs", 0.0) + (time.time() - m_["hung"])
                            m_["hung"] = None

            if pool:
                threading.Thread(target=_watch_mounts, name="pscan-mount-watch", daemon=True).start()
            _submit_more()
            while futs:
                if stop_event is not None and stop_event.is_set():
                    stopped = True
                    # 이미 끝난 결과는 받아 두고(저장), 시작 전 작업은 취소, 도는 워커는 끝낸다 — 그 단위들은
                    # 저장분에 '미완료'로 남아 재개 때 처음부터 훑는다(부분 값을 섞지 않아 합계가 정확하다)
                    try:
                        while True:
                            _handle(doneq.get_nowait())
                    except _queue.Empty:
                        pass
                    _drain()                   # 방금 도착한 '건너뜀' 알림을 받아 둔다(결과에 실려 서버가 기록 — 재개가 다시 훑지 않게)
                    # 취소(cancel)는 하지 않는다 — 워커를 끝내면 풀이 남은 작업에 '깨진 풀' 오류를 넣는데, 이미 취소된
                    # 작업이면 파이썬 내부에서 InvalidStateError 가 났다(결과엔 영향 없지만 관리 스레드가 죽음)
                    _kill_pool(ex)
                    futs.clear()
                    workers_live.clear()
                    break
                done = []
                try:
                    # 작업 분배를 쓰면 0.1초마다 둘러본다 — 노는 워커를 알아채고 넘겨받은 폴더를 바로 넣기 위해
                    done.append(doneq.get(timeout=0.1 if give_ok else 0.5))
                    while True:
                        done.append(doneq.get_nowait())
                except _queue.Empty:
                    pass
                _drain()
                _take_skips()
                for fut in done:
                    if fut in futs:
                        _handle(fut)
                _submit_more()
                _ask_idle()                    # 넘겨줄 단위가 없고 노는 프로세스가 있으면 — 열지 않은 폴더가 가장 많은 워커에게
                now = time.time()
                if ck is not None:
                    ck.flush(prior_secs + (now - t0), hl_dup_bytes, n_spilled)
                if on_progress and (done or (now - last_prog) >= 1.0):
                    last_prog = now
                    live = sorted(workers_live.values(), key=lambda w: w["pid"])
                    on_progress({"done": done_n, "units": done_n + (len(units) - next_j) + len(futs) + len(retry),
                                 "mounts": [{"path": m_["path"], "inflight": m_["inflight"], "units": m_["units"],
                                             "files": m_["files"], "bytes": m_["bytes"], "secs": round(m_["secs"], 3),
                                             "errors": m_["errors"], "dead": m_["dead"],
                                             "hung": bool(m_.get("hung"))} for m_ in pool],
                                 "failovers": n_failover,
                                 "skipped": list(skipped_all),
                                 # 워커마다 지금 연 폴더·머문 시간·마지막 소식 뒤 시간(멈춘 폴더 찾기 — 큐 보고와 별개)
                                 "slots": _slots_snapshot(skip_sh),
                                 "elapsed": now - t0, "active_secs": prior_secs + (now - t0),
                                 "files": total_files + sum(w["files"] for w in live),
                                 "bytes": total_bytes + sum(w["bytes"] for w in live),
                                 "workers": [{"pid": w["pid"], "dir": w["dir"], "files": w["files"],
                                              "bytes": w["bytes"], "ts": w["ts"]} for w in live],
                                 "find": _find_live() if f_on else None,
                                 "dist": _dist(),     # 하위 폴더별 작업 분배(2.4.0 — 화면 '작업 분배')
                                 "failed": len(failed_units)})
        finally:
            watch_stop.set()
            try:
                ex.shutdown(wait=not stopped)
            except Exception:  # noqa: BLE001
                pass
            _PROG_Q = None
            if skip_tok is not None:
                _SKIP_REG.pop(skip_tok, None)
            if q is not None:
                try:
                    q.close()
                except Exception:  # noqa: BLE001
                    pass
    elapsed = time.time() - t0
    if fcol is not None:
        fcol.finish(not failed_units and not stopped)    # 임시 파일 정리 + 요약 기록(워커가 모두 끝난 뒤)
    if ck is not None:
        try:
            ck.flush(prior_secs + elapsed, hl_dup_bytes, n_spilled, force=True)
        finally:
            ck.close()
    for top, v in top_acc.items():
        per_top.append({"path": top, "bytes": v[0], "files": v[1], "dirs": v[2],
                        "failed_units": v[3], "errors": v[4],
                        "scan_secs": round(v[5], 6),
                        "excluded": v[6],
                        # 중지로 끝나지 않은 단위가 남은 1단계 폴더 — 값은 하한(재개하면 채워진다)
                        "pending_units": top_pending.get(top, 0) if stopped else 0})
    per_top.sort(key=lambda x: x["bytes"], reverse=True)
    return {
        # 중지면 끝난 단위 + 남은 단위(예전엔 이번 세션 목록 전체를 더해 이중으로 셌다 — 50회차 점검)
        "ok": True, "root": root, "processes": procs,
        "units": done_n + (sum(top_pending.values()) if stopped else 0),
        "threads_per_proc": tpp,
        "size_mode": size_mode, "node_mounts": list(node_mounts or []),
        # 분산 마운트별 처리 — 단위 수·파일·용량·작업 시간(초, 그 마운트로 훑은 단위의 합)·작업 시간당 파일 수.
        # dead: 스캔 중 쓰지 않게 된 사유. prior: 이전 세션(재개 전)에만 쓰인 마운트.
        # hung_n: 스캔 중 답하지 않아 새 단위를 보내지 않은 횟수(2.24.1)
        "mounts": ([dict({k_: m_[k_] for k_ in ("path", "units", "files", "bytes", "errors", "dead")},
                         secs=round(m_["secs"], 3), hung_n=m_.get("hung_n", 0),
                         files_per_sec=(m_["files"] / m_["secs"]) if m_["secs"] > 0 else 0.0) for m_ in pool]
                   + [dict(v_, path=k_, secs=round(v_["secs"], 3), dead=None, prior=True,
                           files_per_sec=(v_["files"] / v_["secs"]) if v_["secs"] > 0 else 0.0)
                      for k_, v_ in sorted(prior_m.items())]),
        "mounts_dropped": mounts_dropped,            # 확인되지 않아 쓰지 않은 마운트 [{path, reason}]
        "mount_failovers": n_failover,               # 마운트가 못 읽어 기본 경로로 다시 훑은 단위 수
        "primary": dict(prim, secs=round(prim["secs"], 3)),   # 기본 경로로 훑은 단위(분산을 안 쓰면 전부)
        "total_bytes": total_bytes, "total_files": total_files, "total_dirs": total_dirs,
        "error_count": errors, "elapsed": elapsed,
        "active_secs": prior_secs + elapsed,         # 이전 세션 포함 실제로 훑은 시간(재개 합산)
        "resumed": resumed is not None,
        "stopped": stopped,
        "dirs_per_sec": (total_dirs / elapsed) if elapsed > 0 else 0,
        "files_per_sec": (total_files / elapsed) if elapsed > 0 else 0,
        "per_top": per_top,
        # 워커 실패(예외로 끝난 단위) — 합계에 들어가지 않은 부분. 비어 있지 않으면 결과는 '부분'이다.
        "failed_units": failed_units,
        "complete": not failed_units and not stopped,
        "one_file_system": bool(one_file_system),
        "hardlink_dedup": bool(hardlink_dedup),
        "hardlink_cross_unit_bytes": hl_dup_bytes,   # 단위 사이에서 중복이라 뺀 용량(진단용)
        "spilled_dirs": n_spilled,                   # 작업 분배로 다른 워커에게 넘어간 폴더 수
        "dist": {"moves": n_moves[0]},               # 노는 워커가 다른 단위의 일을 넘겨받은 횟수
        "excluded_dirs": n_excl[0],                  # 제외 규칙으로 뺀 디렉터리 수(전체)
        "root_excluded": root_x,                     # 그중 루트 바로 아래(루트 행 표시 — threads 엔진과 같은 뜻)
        "excluded_paths": [list(x) for x in xp_all],  # 이번 세션에 뺀 폴더 [경로, 규칙](앞 일부) — 따로 스캔·목록용
        # 스캔 중 건너뛴 폴더 [{"path", "reason": manual|timeout, "direct"}] — 센 것 없음(제외 수·제외 경로에도 들어 있다)
        "skipped": list(skipped_all),
        "exclude": opts["exclude"],
        # 파일 찾기 요약(요청하지 않았으면 None) — ok=False 면 저장 폴더를 못 써 찾기 없이 용량만 쟀다(err 에 사유)
        "find": dict(fcol.summary(), ok=fcol.ok) if fcol is not None else None,
        "find_only": fo_root,                  # 찾기만(2.19.0) — 용량(total_bytes)은 세지 않았다
    }


def write_run_db(db_path: str, root: str, result: dict, *,
                 size_mode: str = "disk", started: Optional[float] = None,
                 run_id: Optional[int] = None, status: Optional[str] = None) -> int:
    """parallel_scan 결과(루트 + 1단계 자식)를 표준 per-run DB 로 기록한다.

    pscan 은 깊은 트리를 만들지 않으므로 directories 에 **루트 + 1단계 자식만** 넣는다
    (용량 개요 + 1단계 드릴다운까지 표시, 더 깊은 드릴다운은 없음). 대시보드/매니저가
    스레드 스캐너 결과와 동일하게 읽을 수 있다. 생성된(또는 갱신된) run_id 를 반환한다.

    run_id 가 주어지면 그 run(미리 'sizing' 으로 만들어 둔 행)을 'done' 으로 **갱신**한다 —
    _launch_pscan 이 스캔 시작 시 run 을 만들고 ResourceMonitor 를 붙여, 스캔 중에도 자원
    패널/진행이 보이게 하기 위함이다(같은 run 에 자원 샘플이 쌓이므로 끝나도 유지).
    """
    import socket

    from . import __version__
    from . import db as dbmod

    root = os.path.abspath(root)
    started = float(started or time.time())
    now = time.time()
    per_top = result.get("per_top", [])
    total_bytes = int(result.get("total_bytes", 0))
    total_files = int(result.get("total_files", 0))
    total_dirs = int(result.get("total_dirs", 0))
    child_bytes = sum(int(c.get("bytes", 0)) for c in per_top)
    child_files = sum(int(c.get("files", 0)) for c in per_top)
    root_own = max(0, total_bytes - child_bytes)
    root_files = max(0, total_files - child_files)
    _dcols = ("run_id,parent_id,path,name,depth,status,file_count,subdir_count,"
              "own_bytes,total_bytes,total_files,scanned_at")
    _ph = "?,?,?,?,?,?,?,?,?,?,?,?"

    # 워커 실패가 있으면 '완료'가 아니라 'error'(부분 집계)로 저장한다 — 0바이트 성공으로 위장하지 않는다.
    failed = list(result.get("failed_units") or [])
    if status is None:
        status = "paused" if result.get("stopped") else ("error" if failed else "done")
    err_text = None
    if failed:
        err_text = "워커 실패 %d개(부분 집계): " % len(failed) + "; ".join(
            "%s: %s" % (f.get("path"), f.get("error")) for f in failed[:3])
    active_secs = float(result.get("active_secs") or result.get("elapsed") or 0)
    sum_secs = sum(float(c.get("scan_secs") or 0) for c in per_top)
    import json as _json
    excl_rules = _json.dumps(list(result.get("exclude") or []), ensure_ascii=False) if result.get("exclude") else None

    # 비 UTF-8 이름(EUC-KR 등)도 저장되게 DB 경계 변환(단일 소스 db.db_text) — 예전엔 스캔이 다 끝난 뒤
    # 여기서 UnicodeEncodeError 로 결과 전체가 버려졌다.
    root = dbmod.db_text(root)
    per_top = [dict(c, path=dbmod.db_text(c.get("path", ""))) for c in per_top]
    err_text = dbmod.db_text(err_text)
    dbmod.init_db(db_path)
    conn = dbmod.connect(db_path)
    try:
        if run_id is None:
            conn.execute(
                "INSERT INTO scan_runs (root_path,status,phase,backend,size_mode,started_at,"
                "updated_at,finished_at,total_dirs,processed_dirs,discovered_dirs,scanned_bytes,"
                "total_files,workers,hostname,app_version,error) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (root, status, status, "pscan", size_mode, started, now, now, total_dirs,
                 total_dirs, total_dirs, total_bytes, total_files,
                 int(result.get("processes", 0)), socket.gethostname(), __version__, err_text))
            run_id = conn.execute("SELECT id FROM scan_runs ORDER BY id DESC LIMIT 1").fetchone()[0]
        else:                       # 미리 만든 run(sizing) 을 갱신
            conn.execute(
                "UPDATE scan_runs SET status=?,phase=?,backend='pscan',size_mode=?,"
                "updated_at=?,finished_at=?,total_dirs=?,processed_dirs=?,discovered_dirs=?,"
                "scanned_bytes=?,total_files=?,workers=?,hostname=?,app_version=?,error=? WHERE id=?",
                (status, status, size_mode, now, now, total_dirs, total_dirs, total_dirs, total_bytes,
                 total_files, int(result.get("processes", 0)), socket.gethostname(),
                 __version__, err_text, run_id))
            conn.execute("DELETE FROM directories WHERE run_id=?", (run_id,))
            # 진행 중에만 의미 있는 칸(워커별 현재 폴더)을 비운다 — 예전엔 끝난 스캔이 '9개 워커가 탐색 중'으로
            # 보였고, 처리 수가 작업 단위 수(150)라 '150/3,151 · 4.8%' 로 보였다(2026-11 사용 흐름 점검).
            try:
                conn.execute("UPDATE scan_runs SET worker_dirs=NULL, current_dir=NULL, active_workers=0 WHERE id=?",
                             (run_id,))
            except Exception:  # noqa: BLE001 — 옛 DB 에 칸이 없으면 무시
                pass
        try:   # 소요 시간(재개 합산 활성 시간)·제외 조건 — 중지해도 남는다(사용자 요청)
            conn.execute("UPDATE scan_runs SET elapsed_accum=?, exclude_rules=?, excluded_dirs=? WHERE id=?",
                         (active_secs, excl_rules, int(result.get("excluded_dirs") or 0), run_id))
        except Exception:  # noqa: BLE001 — 옛 스키마
            pass
        conn.execute(
            "INSERT INTO directories (%s) VALUES (%s)" % (_dcols, _ph),
            (run_id, None, root, os.path.basename(root.rstrip("/")) or root, 0, "done",
             root_files, len(per_top), root_own, total_bytes, total_files, now))
        root_id = conn.execute(
            "SELECT id FROM directories WHERE run_id=? AND parent_id IS NULL", (run_id,)
        ).fetchone()[0]
        # 실행 행에도 오류 수 — 매니저 행에만 있어 상태 화면의 '오류 디렉터리'가 0 으로 보였다(33회차 점검, 스레드 엔진과 같게)
        try:
            conn.execute("UPDATE scan_runs SET error_dirs=? WHERE id=?", (int(result.get("error_count", 0) or 0), run_id))
        except Exception:   # noqa: BLE001 — 옛 스키마(칸 없음)는 건너뜀
            pass
        # 읽기 오류는 1단계 폴더 단위로 이름을 남긴다 — 예전엔 오류 수(error_dirs)만 있고 오류 목록이 비어
        # 어디서 났는지 알 수 없었다(2026-11 점검). 정확한 하위 경로는 일반(스레드) 스캔으로 확인.
        unit_err = 0
        for c in per_top:
            cp = c.get("path", "")
            nfail = int(c.get("failed_units", 0) or 0)
            nerr = int(c.get("errors", 0) or 0)
            unit_err += nerr
            msg = []
            npend = int(c.get("pending_units", 0) or 0)
            if npend:
                msg.append("중지로 %d개 작업이 남음 — 부분 값(재개하면 채워짐)" % npend)
            if nfail:
                msg.append("워커 실패 %d개 — 부분 집계(이 아래 일부 미포함)" % nfail)
            if nerr:
                msg.append("이 아래 읽기 오류 %d개(빠른 스캔은 폴더별 경로를 남기지 않음 — 일반 스캔으로 확인)" % nerr)
            conn.execute(
                "INSERT INTO directories (%s,error) VALUES (%s,?)" % (_dcols, _ph),
                (run_id, root_id, cp, os.path.basename(cp.rstrip("/")) or cp, 1, "done",
                 # 하위 폴더 행은 저장하지 않으므로 0 — 예전엔 아래 폴더 총수(dirs-1)를 넣어, 화면이 들어갈 수 없는 폴더에
                 # '하위 7개'·드릴다운 링크를 보였다(29회차 점검)
                 int(c.get("files", 0)), 0,
                 int(c.get("bytes", 0)), int(c.get("bytes", 0)), int(c.get("files", 0)), now,
                 " · ".join(msg) or None))
            try:   # 이 1단계 폴더를 훑는 데 든 작업 시간(초) — 하위 폴더 행이 없어 자기분=합계. 제외 수는 그 아래 전체
                conn.execute("UPDATE directories SET scan_secs=?, total_scan_secs=?, excluded_count=? "
                             "WHERE run_id=? AND path=? AND depth=1",
                             (float(c.get("scan_secs") or 0), float(c.get("scan_secs") or 0),
                              int(c.get("excluded") or 0), run_id, cp))
            except Exception:  # noqa: BLE001
                pass
        try:
            conn.execute("UPDATE directories SET total_scan_secs=?, excluded_count=? WHERE id=?",
                         (sum_secs, int(result.get("root_excluded", result.get("excluded_dirs")) or 0), root_id))
        except Exception:  # noqa: BLE001
            pass
        try:
            conn.executemany("INSERT OR IGNORE INTO excluded_paths (run_id, path, rule) VALUES (?,?,?)",
                             [(run_id, dbmod.db_text(x[0]), dbmod.db_text(x[1]))
                              for x in (result.get("excluded_paths") or [])[:_excl.LOG_MAX]])
        except Exception:  # noqa: BLE001
            pass
        root_err = int(result.get("error_count", 0) or 0) - unit_err
        root_msg = []
        if status == "paused" and any(int(c.get("pending_units", 0) or 0) for c in per_top):
            root_msg.append("중지로 일부 작업이 남음 — 부분 값(재개하면 채워짐)")   # 하한값임을 루트에도(50회차)
        if root_err > 0:                       # 루트 자신(직속 파일·1단계 폴더 목록) 읽기 오류
            root_msg.append("이 폴더(직속 항목) 읽기 오류 %d개" % root_err)
        if root_msg:
            conn.execute("UPDATE directories SET error=? WHERE id=?", (" · ".join(root_msg), root_id))
        conn.commit()
        return run_id
    finally:
        conn.close()
