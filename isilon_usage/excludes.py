"""스캔 제외 디렉터리 — threads(native)·pscan 두 엔진, CLI, 서버(시작·재개·예약)가 같은 규칙을 쓴다(단일 소스).

입력 한 줄(또는 목록 항목) = 규칙 하나:
  - '/' 로 시작                 → 그 절대 경로의 디렉터리(와 그 아래 전체). '*'·'?'·'[' 가 있으면 전체 경로 패턴.
      예) /mnt/hadoop/NFS/airflow/airflow_cluster_logs
          /mnt/hadoop/*/tmp
  - '/' 가 없음                 → 어디에 있든 그 이름의 디렉터리(패턴 가능).
      예) airflow_cluster_logs ,  .snapshot ,  *_bak
제외한 디렉터리는 내려가지도 세지도 않는다(그 폴더 자신의 크기도 빠진다). 스캔 루트 자체는 제외하지 않는다.
"""

import fnmatch
import os
from typing import Iterable, List, Optional

MAX_RULES = 200
MAX_RULE_LEN = 1024
_GLOB = ("*", "?", "[")


def normalize(rules) -> List[str]:
    """문자열(여러 줄·쉼표 아님 — 경로에 쉼표가 있을 수 있다) 또는 목록 → 정리된 규칙 목록(중복 제거, 순서 유지)."""
    if rules is None:
        return []
    if isinstance(rules, str):
        items = rules.splitlines()
    elif isinstance(rules, (list, tuple)):
        items = []
        for r in rules:
            if isinstance(r, str):
                items.extend(r.splitlines())
    else:
        return []
    out: List[str] = []
    for raw in items:
        r = raw.strip()
        if not r or r.startswith("#"):
            continue
        if r.startswith("/") and not any(c in r for c in _GLOB):
            r = os.path.normpath(r)
        elif r.startswith("/"):
            r = r.rstrip("/") or "/"
        else:
            r = r.strip("/")
        if r and r not in out:
            out.append(r)
    return out


def validate(rules) -> Optional[str]:
    """문제(사유) 또는 None."""
    if rules is not None and not isinstance(rules, (str, list, tuple)):
        return "제외 디렉터리는 문자열(한 줄에 하나) 또는 목록이어야 합니다."
    norm = normalize(rules)
    if len(norm) > MAX_RULES:
        return "제외 디렉터리는 %d개까지 지정할 수 있습니다." % MAX_RULES
    for r in norm:
        if len(r) > MAX_RULE_LEN:
            return "제외 디렉터리 규칙이 너무 깁니다(%d자 이하)." % MAX_RULE_LEN
        if "\x00" in r:
            return "제외 디렉터리에 NUL 문자가 있습니다."
        if r in ("/", "*") or (r.strip("/") and set(r.strip("/")) <= set("*?/")):
            return "'%s' 는 모든 폴더를 제외해 스캔할 것이 없습니다." % r
        if not r.startswith("/") and "/" in r:
            # 'big/d3' 같은 상대 경로는 이름 규칙으로 읽혀 아무것도 맞지 않았다(50회차 점검) — 거부하고 고칠 방법을 알린다
            return ("'%s' — 경로 규칙은 '/' 로 시작하는 전체 경로로 쓰세요(이름만 쓰면 어디에 있든 그 이름의 폴더)." % r)
    return None


class Matcher:
    """matcher(path) → 제외 대상이면 True. 규칙이 없으면 항상 False(비용 거의 없음)."""
    __slots__ = ("exact", "path_globs", "names", "name_globs", "active")

    def __init__(self, rules: Iterable[str] = ()) -> None:
        self.exact = set()
        self.path_globs: List[str] = []
        self.names = set()
        self.name_globs: List[str] = []
        for r in normalize(list(rules or [])):
            glob = any(c in r for c in _GLOB)
            if r.startswith("/"):
                (self.path_globs.append(r) if glob else self.exact.add(r))
            else:
                (self.name_globs.append(r) if glob else self.names.add(r))
        self.active = bool(self.exact or self.path_globs or self.names or self.name_globs)

    def __call__(self, path: str) -> bool:
        if not self.active:
            return False
        p = path.rstrip("/") or "/"
        if p in self.exact:
            return True
        name = os.path.basename(p)
        if name in self.names:
            return True
        for g in self.name_globs:
            if fnmatch.fnmatchcase(name, g):
                return True
        for g in self.path_globs:
            if fnmatch.fnmatchcase(p, g):
                return True
        return False


def for_root(rules, root: str) -> List[str]:
    """이 루트에 의미 있는 규칙만(절대 경로 규칙 중 루트 밖·루트 자신은 뺀다 — 화면 안내·기록용)."""
    root = os.path.normpath(root)
    out = []
    for r in normalize(rules):
        if r.startswith("/") and not any(c in r for c in _GLOB):
            if r == root or not (r + "/").startswith(root.rstrip("/") + "/"):
                continue
        out.append(r)
    return out
