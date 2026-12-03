"""스캔 제외 디렉터리 — threads(native)·pscan 두 엔진, CLI, 서버(시작·재개·예약)가 같은 규칙을 쓴다(단일 소스).

입력 한 줄(또는 목록 항목) = 규칙 하나:
  - '/' 로 시작                 → 그 절대 경로의 디렉터리(와 그 아래 전체). '*'·'?'·'[' 가 있으면 전체 경로 패턴.
      예) /mnt/hadoop/NFS/airflow/airflow_cluster_logs
          /mnt/hadoop/*/tmp
  - '/' 가 없음                 → 어디에 있든 그 이름의 디렉터리(패턴 가능).
      예) airflow_cluster_logs ,  .snapshot ,  *_bak
  - '이름에 포함' = 이름 패턴 `*단어*` — 이름에 그 단어가 든 폴더(예: `*airflow*` → airflow, airflow_logs, my_airflow).
      화면·CLI 는 단어만 받아 contains_rule() 로 이 꼴을 만든다(패턴 문자는 글자 그대로 맞게 감싼다).
제외한 디렉터리는 내려가지도 세지도 않는다(그 폴더 자신의 크기도 빠진다). 스캔 루트 자체는 제외하지 않는다 —
스캔 루트 자신에 맞는 규칙은 그 스캔에서 뺀다(for_root): 제외해 둔 폴더를 '그 폴더만' 따로 스캔할 수 있게.
"""

import fnmatch
import os
from typing import Iterable, List, Optional

MAX_RULES = 200
LOG_MAX = 5000          # 스캔 한 번에 경로를 기록해 두는 제외 폴더 수 상한(수는 따로 정확히 센다)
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


def contains_rule(word: str) -> str:
    """단어 → '이름에 그 단어가 든 폴더' 규칙(`*단어*`). 단어 속 패턴 문자(* ? [)는 글자 그대로 맞게 감싼다."""
    w = str(word or "").strip().strip("/")
    return "*" + "".join("[" + c + "]" if c in "*?[" else c for c in w) + "*"


def literal_path_rule(path: str) -> str:
    """절대 경로 → '정확히 그 경로'만 맞는 규칙. 이름에 패턴 문자(* ? [)가 든 폴더를 그대로 규칙으로 넣으면 패턴으로
    읽혀 자기 자신에 맞지 않거나(a[1]) 형제 폴더까지 맞는다(x*) — 글자 그대로 맞게 감싼다(스캔 중 건너뛴 폴더용)."""
    p = os.path.normpath(str(path))
    if not any(c in p for c in _GLOB):
        return p
    return "".join("[" + c + "]" if c in "*?[" else c for c in p)


def _contains_word(rule: str) -> Optional[str]:
    """`*단어*` 꼴(안쪽에 다른 패턴 없음)이면 그 단어, 아니면 None."""
    if rule.startswith("/") or len(rule) < 3 or not (rule.startswith("*") and rule.endswith("*")):
        return None
    inner, out, i = rule[1:-1], [], 0
    while i < len(inner):
        c = inner[i]
        if c == "[" and inner[i + 1:i + 3] in ("*]", "?]", "[]"):
            out.append(inner[i + 1])
            i += 3
            continue
        if c in "*?[":
            return None
        out.append(c)
        i += 1
    return "".join(out) or None


def describe(rule: str) -> dict:
    """규칙 한 줄의 종류와 화면 표시용 값 — kind: path(그 경로)·path_glob(경로 패턴)·name(그 이름)·
    contains(이름에 포함)·name_glob(이름 패턴). 화면의 입력 창과 같은 분류(테스트로 두 구현을 맞춘다)."""
    r = (normalize([rule]) or [""])[0]
    glob = any(c in r for c in _GLOB)
    if r.startswith("/"):
        return {"rule": r, "kind": "path_glob" if glob else "path", "word": None}
    w = _contains_word(r) if glob else None
    if w is not None:
        return {"rule": r, "kind": "contains", "word": w}
    return {"rule": r, "kind": "name_glob" if glob else "name", "word": None}


class Matcher:
    """matcher(path) → 제외 대상이면 True. 규칙이 없으면 항상 False(비용 거의 없음).
    which(path) 는 맞은 규칙(없으면 None) — 어떤 규칙이 그 폴더를 뺐는지 기록하는 데 쓴다."""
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
        return self.active and self.which(path) is not None

    def which(self, path: str) -> Optional[str]:
        if not self.active:
            return None
        p = path.rstrip("/") or "/"
        if p in self.exact:
            return p
        name = os.path.basename(p)
        if name in self.names:
            return name
        for g in self.name_globs:
            if fnmatch.fnmatchcase(name, g):
                return g
        for g in self.path_globs:
            if fnmatch.fnmatchcase(p, g):
                return g
        return None

    def which_under(self, root: str, path: str) -> Optional[str]:
        """root 아래 path 가 이 규칙들로 제외되는가 — path 자신이나 root 와 path 사이의 어느 폴더든 맞으면 그 규칙.
        (스캔은 맞는 폴더에서 내려가지 않으므로 그 아래 전체가 빠진다.) root 자신은 보지 않는다."""
        if not self.active:
            return None
        root = (root.rstrip("/") or "/")
        p = (path.rstrip("/") or "/")
        pref = "/" if root == "/" else root + "/"
        if not p.startswith(pref):
            return None
        cur = root
        for part in p[len(pref):].split("/"):
            cur = (cur.rstrip("/") + "/" + part)
            r = self.which(cur)
            if r is not None:
                return r
        return None


def split_for_root(rules, root: str, drop_self: bool = False):
    """(이 스캔에 적용할 규칙, 이 스캔에서 빠지는 규칙). 늘 빠지는 것: 루트 밖·루트 자신의 절대 경로(의미 없음).
    drop_self=True('제외해 둔 폴더만 따로 스캔')면 루트 자신에 맞는 규칙도 뺀다 — 두면 그 안의 같은 이름·같은 단어
    폴더까지 빠진다. 평소 스캔은 그대로 둔다: 루트 자신에는 규칙을 대지 않고 하위 폴더에만 대는 것이 원래 동작이다
    (51회차 점검: 늘 빼면 이름이 규칙에 걸리는 루트(airflow_prod)를 스캔할 때 하위 제외가 모두 꺼졌다)."""
    root = os.path.normpath(root)
    keep, drop = [], []
    for r in normalize(rules):
        if r.startswith("/") and not any(c in r for c in _GLOB):
            if r == root or not (r + "/").startswith(root.rstrip("/") + "/"):
                drop.append(r)
                continue
        elif drop_self and Matcher([r]).which(root) is not None:
            drop.append(r)
            continue
        keep.append(r)
    return keep, drop


def self_matching(rules, root: str) -> List[str]:
    """루트 자신에 맞는 규칙들(절대 경로 그대로·경로 패턴·이름·포함) — 화면 안내용."""
    root = os.path.normpath(root)
    return [r for r in normalize(rules) if Matcher([r]).which(root) is not None]


def for_root(rules, root: str) -> List[str]:
    """이 루트에 적용할 규칙만(split_for_root 의 앞쪽)."""
    return split_for_root(rules, root)[0]
