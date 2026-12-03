"""분산 마운트 — 같은 저장소(네임스페이스)를 다른 노드로 마운트한 경로들에 스캔을 나눈다(단일 소스).

아이실론 같은 스케일아웃 NAS 는 한 네임스페이스를 여러 노드로 내보낸다. 같은 내보내기를 노드마다 따로 마운트해 두고
(예: /mnt/n1 … /mnt/n8) 등록하면, 빠른 병렬 스캔(pscan)이 작업 단위를 그 마운트들에 나눠 훑는다.

엔진(pscan)·서버·CLI·화면이 여기 한 곳의 규칙을 쓴다:
  normalize / validate  입력(여러 줄 문자열·목록) 정리와 검사
  same_dir              두 경로가 '같은 디렉터리'인가 — 폴더 번호(inode)와 항목 표본(이름·번호·종류)으로 확인.
                        다른 저장소를 잘못 등록하면 다른 트리를 세게 되므로 확인되지 않은 마운트는 쓰지 않는다.
  equivalents           스캔 루트에 대응하는 각 마운트 안의 경로 찾기(/mnt/hadoop/proj ↔ /mnt/n3/proj)
  nested_mounts         스캔 루트 아래에 이 서버가 따로 마운트한 다른 파일시스템 — 다른 마운트로는 보이지 않아
                        분산하면 값이 달라지므로, 있으면 분산하지 않는다.
"""

import os
import stat as _stat
import threading
import time
from typing import List, Optional, Tuple

MAX_MOUNTS = 64
MAX_LEN = 1024
SAMPLE = 32            # 같은 디렉터리인지 견줄 항목 수(앞에서부터)
PROBE_TIMEOUT = 8.0    # 마운트 확인 제한 시간(초) — 응답 없는 마운트가 스캔 시작을 붙잡지 않게
_NO_REPLY = "응답 없음(%d초 안에 확인하지 못함 — 마운트가 멈춰 있을 수 있습니다)"


def _run_all(jobs, timeout: float) -> list:
    """jobs(인자 없는 함수들)를 동시에 돌려 결과 목록을 돌려준다 — 제한 시간 안에 못 끝난 것은 None, 예외는 None.

    응답 없는 NFS 마운트(hard)에서는 stat 이 끝없이 기다린다. 확인을 그냥 부르면 스캔 시작(잠금을 쥔 채)이나
    코디네이터가 통째로 멈추므로 별도 스레드에서 돌리고 기다리는 시간을 제한한다. 멈춘 스레드는 데몬으로 남는다."""
    res = [None] * len(jobs)

    def run(i, fn):
        try:
            res[i] = (fn(),)
        except Exception:  # noqa: BLE001
            res[i] = None

    ts = []
    for i, fn in enumerate(jobs):
        t = threading.Thread(target=run, args=(i, fn), daemon=True, name="mount-probe")
        t.start()
        ts.append(t)
    end = time.time() + max(0.1, float(timeout))
    for t in ts:
        t.join(max(0.0, end - time.time()))
    return [r[0] if r is not None else None for r in list(res)]


def normalize(mounts) -> List[str]:
    """문자열(한 줄에 하나) 또는 목록 → 정리된 절대 경로 목록(중복 제거, 순서 유지)."""
    if mounts is None:
        return []
    if isinstance(mounts, str):
        items = mounts.splitlines()
    elif isinstance(mounts, (list, tuple)):
        items = []
        for m in mounts:
            if isinstance(m, str):
                items.extend(m.splitlines())
    else:
        return []
    out: List[str] = []
    for raw in items:
        m = raw.strip()
        if not m or m.startswith("#"):
            continue
        if m.startswith("/"):
            m = os.path.normpath(m)
        if m not in out:
            out.append(m)
    return out


def validate(mounts) -> Optional[str]:
    """문제(사유) 또는 None."""
    if mounts is not None and not isinstance(mounts, (str, list, tuple)):
        return "분산 마운트는 문자열(한 줄에 하나) 또는 목록이어야 합니다."
    if isinstance(mounts, (list, tuple)) and any(not isinstance(m, str) for m in mounts):
        return "분산 마운트 목록에는 경로(문자열)만 넣을 수 있습니다."
    norm = normalize(mounts)
    if len(norm) > MAX_MOUNTS:
        return "분산 마운트는 %d개까지 지정할 수 있습니다." % MAX_MOUNTS
    for m in norm:
        if len(m) > MAX_LEN:
            return "분산 마운트 경로가 너무 깁니다(%d자 이하)." % MAX_LEN
        if "\x00" in m:
            return "분산 마운트 경로에 NUL 문자가 있습니다."
        if not m.startswith("/"):
            return "'%s' — 분산 마운트는 '/' 로 시작하는 전체 경로로 쓰세요." % m
        if m == "/":
            return "'/' 는 분산 마운트로 쓸 수 없습니다."
    return None


def same_dir(a: str, b: str, sample: int = SAMPLE) -> Tuple[bool, str]:
    """a 와 b 가 같은 디렉터리(같은 저장소의 같은 폴더)인가 → (참/거짓, 아니면 사유).

    NFS 는 같은 파일이면 어느 노드로 마운트해도 번호(inode = fileid)가 같다. 폴더 번호가 같고, a 의 앞쪽 항목들이
    b 에도 같은 번호·같은 종류로 있으면 같은 폴더로 본다(번호 하나만 보면 서로 다른 파일시스템의 최상위 폴더가
    우연히 같을 수 있다). 견주는 사이 지워진 항목은 건너뛴다. 확인할 수 없으면 거짓(쓰지 않는 쪽이 안전)."""
    try:
        sa = os.stat(a)
        sb = os.stat(b)
    except OSError as exc:
        return False, "읽을 수 없음(%s)" % (exc.strerror or type(exc).__name__)
    if not (_stat.S_ISDIR(sa.st_mode) and _stat.S_ISDIR(sb.st_mode)):
        return False, "폴더가 아님"
    if sa.st_ino != sb.st_ino:
        return False, "다른 폴더(폴더 번호가 다름)"
    names = []
    try:
        with os.scandir(a) as it:
            for e in it:
                names.append(e.name)
                if len(names) >= max(1, int(sample)):
                    break
    except OSError as exc:
        return False, "읽을 수 없음(%s)" % (exc.strerror or type(exc).__name__)
    compared = 0
    for n in names:
        try:
            ea = os.lstat(os.path.join(a, n))
        except OSError:
            continue                              # 그 사이 지워짐
        try:
            eb = os.lstat(os.path.join(b, n))
        except OSError:
            if not os.path.lexists(os.path.join(a, n)):
                continue                          # 양쪽에서 지워짐
            return False, "항목이 없음(%s)" % n
        if ea.st_ino != eb.st_ino or _stat.S_IFMT(ea.st_mode) != _stat.S_IFMT(eb.st_mode):
            return False, "항목이 다름(%s)" % n
        compared += 1
    if names and not compared:
        return False, "확인할 항목이 없음(변경 중)"
    return True, ""


def probe_many(root: str, paths, timeout: float = PROBE_TIMEOUT) -> list:
    """paths 각각이 root 와 같은 디렉터리인지 동시에 확인 → [(참/거짓, 사유, 장치 번호 또는 None)] (제한 시간 적용)."""
    def one(p):
        ok, why = (True, "") if p == root else same_dir(root, p)
        dev = None
        if ok:
            try:
                dev = os.stat(p).st_dev
            except OSError:
                dev = None
        return ok, why, dev
    out = []
    for r in _run_all([(lambda p=p: one(p)) for p in paths], timeout):
        out.append(r if r is not None else (False, _NO_REPLY % int(timeout), None))
    return out


def nested_mounts(root: str) -> List[str]:
    """root 아래에 이 서버가 따로 마운트한 '다른' 파일시스템의 마운트 지점들.

    같은 서버의 하위 경로가 자동으로 붙은 것(NFS 하위 마운트 — 어느 노드 마운트로 들어가도 똑같이 생긴다)은 뺀다.
    마운트 표를 못 읽으면 빈 목록."""
    try:
        from .scanner import mount_table, mount_info
        table = mount_table()
        if not table:
            return []
        r = os.path.realpath(root)
        pre = "/" if r == "/" else r + "/"
        src = (mount_info(r)[2] or "").rstrip("/")
        out = []
        for mp, (_fs, s) in table.items():
            if mp != r and mp.startswith(pre):
                if src and (s or "").startswith(src + "/"):
                    continue                      # 같은 내보내기의 하위 경로(자동 하위 마운트)
                out.append(mp)
        return sorted(out)
    except Exception:  # noqa: BLE001 — 판별 실패가 스캔을 막지 않는다
        return []


def equivalents(root: str, mounts, limit=None, timeout: float = PROBE_TIMEOUT) -> dict:
    """root 와 같은 디렉터리를 각 분산 마운트 안에서 찾는다.

    마운트를 어느 수준에서 붙였든 찾는다: 마운트 자신이 root 와 같거나(…/n3/proj), 마운트 아래 같은 상대 경로
    (/mnt/hadoop/proj ↔ /mnt/n3/proj)에 있으면 된다 — 가까운 조상부터 차례로 맞춰 보고 same_dir 로 확인한다.
    반환: {"root", "use": [{"mount", "path", "dev", "same_conn_as"}], "dropped": [{"mount", "reason"}],
           "nested": [...], "distinct": 서로 다른 연결 수}. limit: 앞에서부터 이 수만 쓴다(None=전부).
    same_conn_as: 장치 번호가 같은 앞선 마운트 — 같은 서버·같은 내보내기라 연결을 함께 쓴다(분산 효과 없음).
    확인은 마운트마다 동시에, timeout 초 안에 — 응답 없는 마운트는 '응답 없음'으로 뺀다."""
    root = os.path.abspath(root)
    out = {"root": root, "use": [], "dropped": [], "nested": [], "distinct": 0}
    ms = normalize(mounts)
    if not ms:
        return out
    if limit is not None:
        try:
            limit = max(0, int(limit))
        except (TypeError, ValueError, OverflowError):
            limit = None
    nested = nested_mounts(root)
    if nested:
        out["nested"] = nested[:5]
        why = "스캔 경로 아래에 따로 마운트된 파일시스템이 있어 분산하지 않습니다(%s)" % nested[0]
        out["dropped"] = [{"mount": m, "reason": why} for m in ms]
        return out
    try:
        rst = os.stat(root)
    except OSError as exc:
        why = "스캔 경로를 읽을 수 없음(%s)" % (exc.strerror or type(exc).__name__)
        out["dropped"] = [{"mount": m, "reason": why} for m in ms]
        return out
    parts = [x for x in root.split("/") if x]
    rels = ["."] + ["/".join(parts[i:]) for i in range(len(parts) - 1, -1, -1)]   # '.', 'proj', 'hadoop/proj', …

    def find(m):
        if not os.path.isdir(m):
            return None, "마운트 경로가 없거나 폴더가 아님", None
        why = "이 마운트 안에서 같은 폴더를 찾지 못함"
        for rel in rels:
            cand = m if rel == "." else os.path.join(m, rel)
            try:
                if os.stat(cand).st_ino != rst.st_ino:
                    continue
            except OSError:
                continue
            ok, r = same_dir(root, cand)
            if ok:
                try:
                    return cand, "", os.stat(cand).st_dev
                except OSError:
                    return cand, "", None
            why = r
        return None, why, None

    found_all = _run_all([(lambda m=m: find(m)) for m in ms], timeout)
    seen = set()
    devs: dict = {}
    for m, r in zip(ms, found_all):
        found, why, dev = r if r is not None else (None, _NO_REPLY % int(timeout), None)
        if found is None:
            out["dropped"].append({"mount": m, "reason": why})
            continue
        if found in seen:
            out["dropped"].append({"mount": m, "reason": "같은 경로가 이미 목록에 있음"})
            continue
        if limit is not None and len(out["use"]) >= limit:
            out["dropped"].append({"mount": m, "reason": "사용할 수(%d개)를 넘어 쓰지 않음" % limit})
            continue
        seen.add(found)
        out["use"].append({"mount": m, "path": found, "dev": dev, "same_conn_as": devs.get(dev)})
        devs.setdefault(dev, m)
    out["distinct"] = len({e["dev"] for e in out["use"]})
    return out
