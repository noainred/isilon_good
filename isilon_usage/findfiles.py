"""findfiles — 스캔하면서 파일 찾기(2.1.0 이름 · 2.5.0 기간 · 2.12.0 제외할 이름 · 확장자별 합계).

용량 스캔(pscan)이 폴더를 훑는 김에 파일 이름을 '찾는 이름' 목록과 견줘, 맞는 파일의 목록을 지정한 폴더에 남긴다.
따로 한 번 더 훑지 않는다(이름 비교만 더한다).

기간 조건(2.5.0): 파일의 시각(수정된 · 생성된 · 변경된)이 시작~끝 사이인 파일만 남긴다. 이름 조건과 함께 주면 둘 다
맞는 파일만, 기간만 주면 이름과 상관없이 찾는다(그때 '찾는 이름'은 ``*`` 하나로 둔다 — 합계·목록의 모양이 같게).
수정·변경 시각은 스캔이 이미 읽은 값으로 견주고, 생성 시각만 파일마다 한 번 더 묻는다(ftimes.py).

제외할 이름(2.12.0): 조건에 맞아도 이름이 '제외할 이름' 중 하나에 맞으면 찾지 않는다(``*.log`` · ``Thumbs.db``).
이름 규칙은 찾을 이름과 같다(``*`` ``?`` 만 와일드카드). 언제나 이름 전체로 견주고 **대소문자는 구분하지 않는다**
(``*.log`` 는 ``.LOG`` 도 뺀다) — 확장자별 합계가 대소문자를 묶어 세는 것과 같은 기준이라, 제외한 확장자가 표에 남지 않는다.

규모(훑는 파일 수십억 · 찾은 파일 수억)를 전제로 한 설계:
  * 찾은 목록은 **워커(프로세스)가 작업 단위마다 따로** 조각 파일로 쓴다 — 코디네이터·단일 DB 를 거치지 않는다
    (단일 락·단일 DB 연결이 병목이라는 기존 측정 결과를 피한다). 코디네이터는 단위가 끝날 때 합계(숫자 몇 개)만 받는다.
  * 메모리에 쌓지 않는다 — 폴더 하나에서 찾은 것이 FLUSH_ITEMS 를 넘으면 그때그때 파일에 적는다.
  * 화면은 조각 파일을 다 읽지 않는다 — 단위별 합계 장부(manifest)로 폴더별 묶음을 만들고, 줄 단위 목록은
    필요한 조각만 읽는다.

이름 규칙: 특수문자(! # [ ] 등)는 **글자 그대로** 견준다. ``*``(아무 글자 0개 이상)와 ``?``(아무 글자 1개)만
와일드카드다. 대소문자는 기본으로 구분한다.

조각 파일(``<단위>.jsonl.gz``) 한 줄:
  {"d": "단위 루트 기준 폴더", "k": 블록 번호, "c": [[찾는 이름 번호, 수, 바이트]…]}   ← 아래 줄들이 속한 폴더와 그 묶음의 합
  ["이름", 크기, 수정 시각, 소유자 uid, 찾는 이름 번호, "f|l|o"]   ← 찾은 항목(f 일반 파일 · l 심볼릭 링크 · o 그 밖)
  기간의 기준이 생성(b·mb)·변경(c) 시각이면 끝에 그 시각을 하나 더 적는다(생성 시각을 모르면 0) — 화면·CSV 의 둘째 시각.
  폴더 머리줄의 "y": [[찾는 이름 번호, 확장자, 수, 바이트]…] 는 그 묶음의 확장자별 합(2.12.0 — 없으면 예전 목록).
경로를 단위 루트 기준으로 적으므로 분산 마운트로 훑어도 내용이 같다(단위의 논리 경로는 장부에 있다).
폴더 머리줄에 그 묶음의 합을 적어 두므로, 폴더별 묶음·쪽 넘김은 항목 줄을 풀지 않고 머리줄만 읽는다.
"""

import gzip
import json
import math
import os
import re
import stat as _stat
import threading
import time
import zlib

from . import ftimes as _ftimes

MAX_PATTERNS = 64
MAX_PATTERN_LEN = 255
PART_EXT = ".jsonl.gz"
TMP_EXT = ".tmp"
FILTER_EXT = ".filter" + TMP_EXT
MANIFEST = "manifest.jsonl"
SPEC = "spec.json"
SUMMARY = "summary.json"
FLUSH_ITEMS = 20000              # 한 폴더에서 찾은 것이 이만큼 모이면 파일에 적는다(메모리 상한)
MIN_FREE_BYTES = 256 * 1024 * 1024   # 저장 폴더 여유가 이보다 적으면 목록 쓰기를 멈춘다(수는 계속 센다)
GZ_LEVEL = 3
ROOT_UID = "root"                # 스캔 루트 직속 파일 조각의 단위 id
READ_BUDGET_SECS = 8.0           # 화면 요청 하나가 조각 파일을 읽는 데 쓰는 시간 상한(넘으면 '일부만'으로 답한다)
MAX_KIDS = 100000                # 폴더별 묶음에서 이름을 따로 세는 하위 폴더 수 상한(넘는 것은 '그 밖'으로 합친다)
MAX_CHILD_ROWS = 2000            # 한 번에 돌려주는 하위 폴더 줄 수(찾은 수가 많은 순)
ALL_NAMES = "*"                  # 기간만으로 찾을 때의 '찾는 이름'(모든 이름)
BASES = ("m", "b", "mb", "c")    # 기간의 기준: 수정된 시각 · 생성된 시각 · 수정 또는 생성 · 변경된 시각
BASIS_KO = {"m": "수정된", "b": "생성된", "mb": "수정되었거나 생성된", "c": "변경된"}
EXTRA_KO = {"b": "생성된 시각", "mb": "생성된 시각", "c": "변경된 시각"}   # 목록에 함께 적는 둘째 시각의 이름
MAX_EPOCH = 10 ** 11             # 기간 시각의 상한(초) — 그 너머는 잘못 적은 값으로 본다
MAX_EXCLUDES = 64                # 제외할 이름 수(2.12.0)
# 찾기 조건 확장(2.23.0) — 상대 기간 · 크기 · 소유자
REL_KEYS = ("older_days", "newer_days")   # 상대 기간: N일보다 오래된 · 최근 N일 안에(스캔을 시작할 때마다 그때부터 센다)
REL_DAYS_MAX = 36500             # 상대 기간 날수 상한(100년)
SIZE_MAX = (1 << 63) - 1         # 크기 조건 상한(바이트)
MAX_OWNERS = 64                  # 소유자 조건의 수
UID_MAX = (1 << 32) - 1

# 확장자별 합계(2.12.0) — 찾은 파일을 확장자로 묶어 수·바이트를 함께 남긴다(화면의 '확장자별').
EXT_MAX_LEN = 12                 # 마지막 점 뒤가 이보다 길면 확장자로 보지 않는다(이름의 일부)
EXT_NONE = ""                    # 확장자 없음(점이 없음 · 점으로 시작 · 점으로 끝남 · 확장자로 볼 수 없는 꼬리)
EXT_NUM = "#"                    # 글자 없이 숫자·기호뿐인 꼬리(.1 · .001 · .20261201) — 종류가 끝없이 늘어 하나로 묶는다
EXT_REST = "*"                   # 종류가 너무 많아 따로 세지 못한 나머지
EXT_DIR_MAX = 200                # 폴더 묶음 하나(머리줄)에 따로 적는 확장자 종류 수 — 넘으면 수가 적은 것을 나머지로
EXT_UNIT_MAX = 500               # 작업 단위 하나가 따로 세는 종류 수 — 넘으면 새로 나온 것을 나머지로(메모리·장부 상한)
EXT_ROWS_MAX = EXT_UNIT_MAX + MAX_PATTERNS   # 한 줄(머리줄·장부·곁 파일)에서 읽는 확장자별 합의 줄 수 상한(나머지 묶음은 이름마다 하나)

# 찾은 파일 지우기(finddelete.py)가 같은 폴더에 남기는 파일 — 조각마다 줄별 결과(<조각>.del), 작업 상태, 작업 기록
DEL_EXT = ".del"
DEL_JOB = "delete_job.json"
DEL_LOG = "delete_log.jsonl"
# 확장자별 보기(findext.py)가 예전 목록(2.12.0 이전 — 확장자별 합이 적혀 있지 않다)을 세어 단위마다 한 줄 남기는 곁 파일
EXT_SIDE = "ext.jsonl"
# 조각 파일을 읽다가 날 수 있는 오류 — 없음·권한·끊김(OSError) · 끝이 잘림(EOFError) · 압축이 깨짐(zlib.error — OSError 가 아니다)
READ_ERRORS = (OSError, EOFError, zlib.error)

# 이 프로그램이 저장 폴더에 만드는 파일 이름 — 정리(새 스캔·임시 파일 청소·스캔 기록 삭제)는 이 이름만 지운다
_OURS_RX = re.compile(r"^(?:(?:u\d+|s\d+|root)\.(?:jsonl\.gz(?:\.tmp|\.filter\.tmp)?|del)|summary\.json\.tmp"
                      r"|delete_job\.json\.tmp|\.probe-\d+\.tmp)$")


def is_ours(name: str) -> bool:
    return name in (MANIFEST, SPEC, SUMMARY, DEL_JOB, DEL_LOG, EXT_SIDE) or _OURS_RX.match(name) is not None


def has_delete_records(found_dir: str) -> bool:
    """이 폴더의 목록으로 파일을 지운 적이 있는가(줄별 결과 파일이 있다). 그런 폴더는 정리하지 않는다 — 무엇을 지웠는지의
    기록이 목록(조각)과 줄별 결과가 함께 있어야 읽히기 때문이다."""
    try:
        return any(n.endswith(DEL_EXT) and is_ours(n) for n in os.listdir(found_dir))
    except OSError:
        return False


class _Budget(Exception):
    """읽기 시간 상한을 넘었다."""


# ---------------------------------------------------------------- 찾는 이름

def _rel_of(raw):
    """기간의 상대 조건(2.23.0) → ({"older_days": N} 또는 {"newer_days": N} 또는 None, 오류 문장 또는 None)."""
    rel = raw.get("rel") if isinstance(raw.get("rel"), dict) else raw
    got = [(k, rel.get(k)) for k in REL_KEYS if rel.get(k) not in (None, "")]
    if not got:
        return None, None
    if len(got) > 1:
        return None, "상대 기간은 ‘N일보다 오래된’과 ‘최근 N일 안에’ 중 하나만 적습니다"
    k, v = got[0]
    if isinstance(v, bool) or not isinstance(v, int) or not (1 <= v <= REL_DAYS_MAX):
        return None, "상대 기간의 날수는 1~%d 사이의 정수여야 합니다" % REL_DAYS_MAX
    return {k: v}, None


def normalize_period(raw, resolve: bool = True, now=None):
    """기간 조건을 정리한다 → (period 또는 None, 오류 문장 또는 None).

    raw: {"basis": "m"(수정된 시각, 기본) | "b"(생성된 시각) | "mb"(수정 또는 생성 — 하나라도) | "c"(변경된 시각),
          "start": 시작(epoch 초 — 없으면 제한 없음), "end": 끝(epoch 초 — 그 초까지 넣는다. 없으면 제한 없음),
          "older_days" | "newer_days": 상대 기간(2.23.0 — N일보다 오래된 · 최근 N일 안에. 적으면 시작·끝은 쓰지 않는다)}.
    상대 기간은 resolve 이면(스캔을 시작할 때 — normalize_spec) 지금(now)부터 세어 시작·끝을 새로 정하고, 저장된 조건을
    읽을 때(resolve=False — 워커 · 화면 · 재개)는 그때 정한 시작·끝을 그대로 쓴다(스캔 도중에 기준이 움직이지 않게).
    결과에는 {"rel": {...}} 로 남겨 반복 · 예약 스캔이 다음 회차에 다시 센다.
    시작·끝이 둘 다 없으면 기간 조건이 없는 것이다 → (None, None).
    """
    if raw is None or raw is False or raw == {} or raw == "":
        return None, None
    if not isinstance(raw, dict):
        return None, "기간 조건이 올바르지 않습니다"
    rel, rerr = _rel_of(raw)
    if rerr:
        return None, rerr
    if rel is not None and (resolve or (raw.get("start") is None and raw.get("end") is None)):
        basis = raw.get("basis") or "m"
        if basis not in BASES:
            return None, "기간의 기준(수정·생성·변경)이 올바르지 않습니다"
        t = int(time.time() if now is None else now)
        if "older_days" in rel:             # N일보다 오래된 = 지금-N일 보다 앞(그 초는 넣지 않는다 — 끝은 그 초까지 넣으므로 -1)
            return {"basis": basis, "start": None, "end": t - rel["older_days"] * 86400 - 1, "rel": rel}, None
        return {"basis": basis, "start": t - rel["newer_days"] * 86400, "end": None, "rel": rel}, None
    vals = []
    for key in ("start", "end"):
        v = raw.get(key)
        if v is None or v == "":
            vals.append(None)
            continue
        # 상대 기간에서 센 값은 1970년 앞(음수)도 받는다(2.24.0) — 'N일보다 오래된'의 N 이 크면(약 2만 일 넘게) 끝이 1970년
        # 앞이 되는데, 0 이상만 받아 워커가 읽을 때 조건이 통째로 빠지고 '모든 파일'을 찾았다(리뷰에서 실측: 30000일 → 새 파일까지
        # 찾아 바로 지우기로 지움). 날짜로 적은 기간은 예전처럼 0 이상만(음수는 잘못 적은 값).
        lo = -MAX_EPOCH if rel is not None else 0
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not (lo <= v <= MAX_EPOCH):   # NaN·무한대도 걸린다
            return None, "기간의 시작·끝 시각이 올바르지 않습니다"
        vals.append(int(v))
    start, end = vals
    if start is None and end is None:
        return None, None
    basis = raw.get("basis") or "m"
    if basis not in BASES:
        return None, "기간의 기준(수정·생성·변경)이 올바르지 않습니다"
    if start is not None and end is not None and start > end:
        return None, "기간의 시작이 끝보다 늦습니다"
    out = {"basis": basis, "start": start, "end": end}
    if rel is not None:
        out["rel"] = rel
    return out, None


# 저장된 조건을 읽지 못하면(깨진 spec.json 등) 조건을 빼지 않고 '아무 파일도 고르지 않는' 조건으로 읽는다(2.24.0) —
# 예전에는 빼서(없는 것으로) 그 조건이 없던 것처럼 더 많은 파일을 찾았다. 찾은 파일은 지울 수 있으므로 닫힌 쪽이 안전하다.
NEVER_PERIOD = {"basis": "m", "start": MAX_EPOCH, "end": MAX_EPOCH}
NEVER_SIZE = {"min": SIZE_MAX, "max": SIZE_MAX}
NEVER_OWNER = {"uids": [UID_MAX], "names": ["(읽지 못한 조건)"]}


def _period_of(spec):
    """저장돼 있던 조건(spec.json·스캔 기록)의 기간 — 없으면 None, 읽지 못하면 아무 파일도 고르지 않는 기간.
    상대 기간은 그 스캔을 시작할 때 정한 시작·끝을 그대로 쓴다(다시 세지 않는다)."""
    p, err = normalize_period(spec.get("period") if isinstance(spec, dict) else None, resolve=False)
    return dict(NEVER_PERIOD) if err else p


def normalize_size(raw):
    """크기 조건(2.23.0) → ({"min": 바이트 또는 None, "max": 바이트 또는 None} 또는 None, 오류 문장 또는 None).
    둘 다 그 크기를 넣는다(이상 · 이하). 둘 다 비면 크기 조건이 없는 것이다."""
    if raw is None or raw is False or raw == {} or raw == "":
        return None, None
    if not isinstance(raw, dict):
        return None, "크기 조건이 올바르지 않습니다"
    vals = []
    for k in ("min", "max"):
        v = raw.get(k)
        if v is None or v == "":
            vals.append(None)
            continue
        if isinstance(v, bool) or not isinstance(v, int) or not (0 <= v <= SIZE_MAX):
            return None, "크기는 0 이상의 정수(바이트)여야 합니다"
        vals.append(int(v))
    lo, hi = vals
    if lo is None and hi is None:
        return None, None
    if lo is not None and hi is not None and lo > hi:
        return None, "크기의 ‘이상’이 ‘이하’보다 큽니다"
    return {"min": lo, "max": hi}, None


def _uid_of_name(name):
    """사용자 이름 → uid(이 서버의 사용자 목록 — /etc/passwd · LDAP 등 NSS). 없으면 None."""
    try:
        import pwd
        return pwd.getpwnam(name).pw_uid
    except (ImportError, KeyError, OSError):
        return None


def normalize_owner(raw):
    """소유자 조건(2.23.0) → ({"uids": [uid…], "names": [적은 글…]} 또는 None, 오류 문장 또는 None).

    raw: 사용자 이름 · uid 숫자의 목록(또는 쉼표 · 줄바꿈으로 나눈 글), 또는 저장된 {"uids", "names"}.
    이름은 이 서버의 사용자 목록으로 uid 로 바꾼다 — NAS 의 파일은 uid 숫자로 견주므로, 이 서버와 NAS 의 uid 가 다르면
    숫자로 적어야 한다(화면 안내). 저장된 조건(uids 가 있는 dict)은 다시 바꾸지 않는다(반복 · 예약 스캔이 이름 조회 실패로
    멈추지 않게)."""
    if raw is None or raw is False or raw == "" or raw == [] or raw == {}:
        return None, None
    if isinstance(raw, dict):
        uids, names = raw.get("uids"), raw.get("names")
        if (not isinstance(uids, list) or not uids or len(uids) > MAX_OWNERS
                or any(isinstance(u, bool) or not isinstance(u, int) or not (0 <= u <= UID_MAX) for u in uids)):
            return None, "소유자 조건이 올바르지 않습니다"
        names = [str(x)[:64] for x in names][:MAX_OWNERS] if isinstance(names, list) else [str(u) for u in uids]
        return {"uids": sorted(set(uids)), "names": names}, None
    if isinstance(raw, str):
        raw = re.split(r"[,\n]", raw)
    if not isinstance(raw, (list, tuple)):
        return None, "소유자 목록이 올바르지 않습니다"
    uids, names = [], []
    for x in raw:
        if isinstance(x, bool) or not isinstance(x, (str, int)):
            return None, "소유자 목록이 올바르지 않습니다"
        t = str(x).strip()
        if not t:
            continue
        if re.match(r"[0-9]+\Z", t):      # ASCII 숫자만 — '²' 같은 글자도 isdigit() 은 참이라 int() 에서 죽었다(2.24.0)
            u = int(t)
            if u > UID_MAX:
                return None, "uid 가 너무 큽니다: %s" % t[:20]
        else:
            if len(t) > 64 or "/" in t or ":" in t or "\x00" in t:
                return None, "소유자 이름이 올바르지 않습니다: %s" % t[:30]
            u = _uid_of_name(t)
            if u is None:
                return None, ("이 서버에서 사용자 ‘%s’ 를 찾지 못했습니다 — uid 숫자로 적어 주세요"
                              "(NAS 의 파일은 uid 숫자로 견줍니다)" % t)
        if t not in names:
            names.append(t)
        if u not in uids:
            uids.append(u)
    if not uids:
        return None, None
    if len(names) > MAX_OWNERS:
        return None, "소유자는 %d명까지 적을 수 있습니다" % MAX_OWNERS
    return {"uids": sorted(uids), "names": names}, None


def size_of(spec):
    """저장된 조건의 크기 조건(2.23.0) — 없으면 None, 읽지 못하면 아무 파일도 고르지 않는 크기."""
    s, err = normalize_size(spec.get("size") if isinstance(spec, dict) else None)
    return dict(NEVER_SIZE) if err else s


def owner_of(spec):
    """저장된 조건의 소유자 조건(2.23.0) — 없으면 None, 읽지 못하면 아무 파일도 고르지 않는 소유자(이름을 다시 조회하지 않는다)."""
    o = spec.get("owner") if isinstance(spec, dict) else None
    if o is None or o is False or o == "" or o == [] or o == {}:
        return None
    if not isinstance(o, dict):
        return dict(NEVER_OWNER, uids=list(NEVER_OWNER["uids"]))
    o, err = normalize_owner(o)
    return dict(NEVER_OWNER, uids=list(NEVER_OWNER["uids"])) if err else o


def period_only(spec) -> bool:
    """이름 없이 찾은 조건인가(찾는 이름이 '모든 이름' 하나뿐 — 기간 · 크기 · 소유자만으로 찾았다. 이름으로는 아무것도
    거르지 않는다). 이름은 2.5.0(기간만) 때의 것을 그대로 쓴다."""
    return bool(isinstance(spec, dict) and [str(x) for x in (spec.get("patterns") or [])] == [ALL_NAMES])


def needs_btime(spec) -> bool:
    """이 조건이 파일의 '생성된 시각'을 읽어야 하는가(기준이 생성 · 수정 또는 생성)."""
    per = _period_of(spec)
    return bool(per and per["basis"] in ("b", "mb"))


def btime_why(spec, path):
    """생성 시각이 필요한 조건인데 이 경로가 알려 주지 않으면 그 사유(문장) — 문제없으면 None."""
    if not needs_btime(spec):
        return None
    pr = _ftimes.probe(path)
    if pr["btime"]:
        return None
    return "생성된 시각으로는 찾을 수 없습니다 — %s 기준을 ‘수정된 시각’이나 ‘변경된 시각’으로 바꾸세요." % pr["why"]


def count_only(spec) -> bool:
    """목록 없이 수·용량만 센 조건인가(2.7.0) — 파일마다의 줄이 없어 목록 보기·내려받기·지우기를 할 수 없다."""
    return bool(isinstance(spec, dict) and spec.get("list") is False)


COUNT_ONLY_WHY = ("목록 없이 수·용량만 센 스캔입니다 — 파일마다의 목록이 없어 목록 보기·내려받기·지우기를 할 수 없습니다. "
                  "목록이 필요하면 ‘목록으로 저장’으로 다시 스캔하세요.")


BULK_ROOT_WHY = ("이름 없이 기간 · 크기 · 소유자만으로 찾은 목록입니다 — 스캔 경로 전체를 한 번에 지우거나 지우기 스크립트로 내려받을 수 없습니다. "
                 "폴더를 하나 골라 그 아래만 하거나, 목록에서 골라서 하세요.")


def bulk_root_why(spec):
    """스캔 경로 전체를 한 번에 지우지 못하게 막는 사유(기간만으로 찾은 목록 — 사실상 그 기간의 모든 파일) — 아니면 None."""
    return BULK_ROOT_WHY if period_only(spec) else None


def exclude_of(spec) -> list:
    """저장돼 있던 조건의 '제외할 이름'(2.12.0) — 없거나 읽지 못하는 값은 빈 목록(예전 조건에는 없다)."""
    ex = spec.get("exclude") if isinstance(spec, dict) else None
    if not isinstance(ex, (list, tuple)):
        return []
    return [x for x in ex if isinstance(x, str) and x][:MAX_EXCLUDES]


def spec_text(spec) -> str:
    """찾는 조건을 한 줄로(기록·스크립트 머리말) — 예: '이름 3개 · 2026-12-01 00:00:00 이후에 수정된 · 제외할 이름 2개'."""
    if not isinstance(spec, dict):
        return ""
    names = "모든 이름" if period_only(spec) else "이름 %d개" % len(spec.get("patterns") or [])
    ex = exclude_of(spec)
    return (names + extra_cond_text(spec) + ((" · 제외할 이름 %d개" % len(ex)) if ex else "")
            + (" · 목록 없이 수·용량만" if count_only(spec) else ""))


def extra_cond_text(spec) -> str:
    """이름 밖의 조건(기간 · 크기 · 소유자)을 ' · ' 로 이은 글(앞에 ' · ' 를 붙인다) — 없으면 빈 글. 스크립트 머리말 ·
    기록 · 알림이 같은 글을 쓴다(2.23.0)."""
    if not isinstance(spec, dict):
        return ""
    out = []
    per = _period_of(spec)
    if per:
        out.append(BAD_COND_TEXT % "기간" if per == NEVER_PERIOD else period_text(per))
    sz = size_of(spec)
    if sz:
        out.append(BAD_COND_TEXT % "크기" if sz == NEVER_SIZE else size_text(sz))
    ow = owner_of(spec)
    if ow:
        out.append(BAD_COND_TEXT % "소유자" if ow == NEVER_OWNER else owner_text(ow))
    return "".join(" · " + x for x in out)


BAD_COND_TEXT = "읽지 못한 %s 조건(아무 파일도 고르지 않음)"


def shown_cond(spec) -> dict:
    """화면 · 포탈에 보낼 기간 · 크기 · 소유자 — 읽지 못한 조건은 값 대신 None 과 cond_bad(찾을 때는 아무 파일도 고르지
    않는다 — 날짜 '5138년' 같은 자리 값을 그대로 보이지 않게)."""
    per, sz, ow = _period_of(spec), size_of(spec), owner_of(spec)
    bad = per == NEVER_PERIOD or sz == NEVER_SIZE or ow == NEVER_OWNER
    return {"period": None if per == NEVER_PERIOD else per, "size": None if sz == NEVER_SIZE else sz,
            "owner": None if ow == NEVER_OWNER else ow, "cond_bad": bad}


def human_size(n) -> str:
    """바이트 → '1.5 GB'(1024 단위). 소수 한 자리에서 반올림(.x5 는 올림), 딱 떨어지면 소수 없이.
    엣지 화면(condBytes) · 포탈 화면(condBytes)과 같은 규칙 · 같은 연산이라 세 곳의 글이 같다(시험이 견준다)."""
    units = ("B", "KB", "MB", "GB", "TB", "PB")
    v, u = float(n), 0
    while v >= 1024 and u < len(units) - 1:
        v /= 1024.0
        u += 1
    if u == 0:
        return "%d B" % int(n)
    q = math.floor(v * 10 + 0.5) / 10.0
    return ("%d %s" % (q, units[u])) if q == int(q) else ("%.1f %s" % (q, units[u]))


def size_text(sz) -> str:
    """크기 조건 → '크기 1 GB 이상' · '크기 10 MB ~ 1 GB' · '크기 100 KB 이하'(정확한 바이트는 기록에)."""
    lo, hi = sz.get("min"), sz.get("max")
    if lo is not None and hi is not None:
        return "크기 %s ~ %s" % (human_size(lo), human_size(hi))
    return ("크기 %s 이상" % human_size(lo)) if lo is not None else ("크기 %s 이하" % human_size(hi))


def owner_text(ow) -> str:
    """소유자 조건 → '소유자 alice, 1001' (많으면 앞 3개 + 'N명')."""
    names = ow.get("names") or [str(u) for u in ow.get("uids") or []]
    return "소유자 " + ", ".join(names[:3]) + ((" 외 %d명" % (len(names) - 3)) if len(names) > 3 else "")


def pattern_label(p) -> str:
    """찾는 이름을 사람이 읽는 글로 — 기간만으로 찾을 때의 '*' 는 '모든 이름'."""
    return "모든 이름" if p == ALL_NAMES else str(p)


def period_text(period) -> str:
    """기간 조건을 한 줄로(기록·안내용, 이 서버의 시각으로) — 예: '2026-12-01 00:00:00 ~ 2026-12-03 06:00:59 사이에 수정된'.
    상대 기간(2.23.0)은 '30일보다 오래전에 수정된(2026-11-22 14:00:00 이전)'."""
    if not period:
        return ""
    rel = period.get("rel") if isinstance(period.get("rel"), dict) else None
    basis = BASIS_KO.get(period.get("basis"), "수정된")
    if rel and rel.get("older_days") and period.get("end") is not None:
        return "%d일보다 오래전에 %s(%s 이전)" % (rel["older_days"], basis, when_text(period["end"]))
    if rel and rel.get("newer_days") and period.get("start") is not None:
        return "최근 %d일 안에 %s(%s 이후)" % (rel["newer_days"], basis, when_text(period["start"]))
    s, e = period.get("start"), period.get("end")
    if s is not None and e is not None:
        rng = "%s ~ %s 사이에" % (when_text(s), when_text(e))
    elif s is not None:
        rng = "%s 이후에" % when_text(s)
    else:
        rng = "%s 이전에" % when_text(e)
    return "%s %s" % (rng, BASIS_KO.get(period.get("basis"), "수정된"))


def normalize_spec(raw):
    """입력을 정리한다 → (spec 또는 None, 오류 문장 또는 None).

    raw: {"patterns": [이름…] 또는 줄바꿈으로 나눈 문자열, "case": 대소문자 구분(기본 True),
          "mode": "exact"(이름 전체) | "contains"(이름에 들어 있음), "period": 기간 조건(normalize_period, 없어도 된다),
          "list": False 면 목록 없이 수·용량만 센다(2.7.0 — 파일마다의 줄을 쓰지 않고 폴더별 합계만 남긴다),
          "exclude": [제외할 이름…] 또는 줄바꿈으로 나눈 문자열(2.12.0 — 조건에 맞아도 이 이름에 맞으면 찾지 않는다.
          언제나 이름 전체로 견주고 대소문자는 구분하지 않는다 — "case" 는 찾을 이름에만 쓴다),
          "size": {"min", "max"}(2.23.0 — 바이트, 그 크기를 넣는다), "owner": [사용자 이름 · uid…](2.23.0)}.
    이름 · 기간 · 크기 · 소유자를 함께 주면 모두 맞는 파일만 찾는다. 이름 없이 다른 조건만 주면 이름과 상관없이 찾는다
    (찾는 이름 = ``*`` 하나). 상대 기간은 여기서(스캔을 시작할 때) 지금부터 세어 시작·끝을 정한다.
    찾을 조건이 하나도 없으면 (None, None) — 제외할 이름만 적었으면 오류(무엇을 찾을지가 없다).
    """
    if not raw:
        return None, None
    if not isinstance(raw, dict):
        return None, "파일 찾기 설정이 올바르지 않습니다"
    period, perr = normalize_period(raw.get("period"))
    if perr:
        return None, perr
    size, serr = normalize_size(raw.get("size"))
    if serr:
        return None, serr
    owner, oerr = normalize_owner(raw.get("owner"))
    if oerr:
        return None, oerr
    other = period is not None or size is not None or owner is not None   # 이름 밖의 조건이 있는가
    pats = raw.get("patterns")
    if isinstance(pats, str):
        pats = pats.split("\n")
    if pats is None:
        pats = []
    if not isinstance(pats, (list, tuple)):
        return None, "찾을 이름 목록이 올바르지 않습니다"
    mode = "contains" if raw.get("mode") == "contains" else "exact"
    out = []
    for p in pats:
        if not isinstance(p, str):
            return None, "찾을 이름 목록이 올바르지 않습니다"
        p = p.strip()
        if not p:
            continue
        if len(p) > MAX_PATTERN_LEN:
            return None, "찾을 이름이 너무 깁니다(%d자까지): %s…" % (MAX_PATTERN_LEN, p[:30])
        if "/" in p or "\x00" in p or "\n" in p or "\r" in p:
            return None, "찾을 이름에는 / 를 쓸 수 없습니다 — 경로가 아니라 파일 이름만 적습니다: %s" % p
        lit = p.replace("*", "").replace("?", "")
        if not lit and "*" in p:
            if not other:
                return None, "모든 파일에 맞는 이름(%s)은 쓸 수 없습니다 — 기간 · 크기 · 소유자 조건과 함께라면 쓸 수 있습니다" % p
            out = [ALL_NAMES]               # 다른 조건과 함께면 '모든 이름' — 다른 이름은 뜻이 없으므로 이것 하나로 둔다
            break
        if mode == "contains" and len(lit) < 2:
            return None, "‘이름에 들어 있을 때’는 글자를 2자 이상 적어야 합니다: %s" % p
        if p not in out:
            out.append(p)
    excl, xerr = _normalize_exclude(raw.get("exclude"))
    if xerr:
        return None, xerr
    if not out:
        if not other:
            if excl:
                return None, "제외할 이름만으로는 찾을 수 없습니다 — 찾을 이름이나 기간 · 크기 · 소유자를 함께 적어 주세요"
            return None, None
        out = [ALL_NAMES]
    if len(out) > MAX_PATTERNS:
        return None, "찾을 이름은 %d개까지 적을 수 있습니다" % MAX_PATTERNS
    if out == [ALL_NAMES]:
        mode = "exact"                      # '모든 이름'은 맞는 기준과 상관없다
    spec = {"patterns": out, "case": raw.get("case", True) is not False, "mode": mode}
    if period is not None:
        spec["period"] = period
    if size is not None:                    # 크기 · 소유자(2.23.0) — 적었을 때만 적는다(예전 조건과 같은 모양)
        spec["size"] = size
    if owner is not None:
        spec["owner"] = owner
    if raw.get("list") is False:            # 목록 없이 수·용량만(2.7.0) — 켰을 때만 적는다(예전 조건과 같은 모양)
        spec["list"] = False
    if excl:                                # 제외할 이름(2.12.0) — 적었을 때만 적는다(예전 조건과 같은 모양)
        spec["exclude"] = excl
    return spec, None


def _normalize_exclude(raw):
    """'제외할 이름'을 정리한다 → (목록, 오류 문장 또는 None). 이름 규칙은 찾을 이름과 같다(경로가 아니라 파일 이름)."""
    if raw is None or raw == "" or raw == []:
        return [], None
    if isinstance(raw, str):
        raw = raw.split("\n")
    if not isinstance(raw, (list, tuple)):
        return [], "제외할 이름 목록이 올바르지 않습니다"
    out: list = []
    seen: set = set()
    for p in raw:
        if not isinstance(p, str):
            return [], "제외할 이름 목록이 올바르지 않습니다"
        p = p.strip()
        if not p:
            continue
        if len(p) > MAX_PATTERN_LEN:
            return [], "제외할 이름이 너무 깁니다(%d자까지): %s…" % (MAX_PATTERN_LEN, p[:30])
        if "/" in p or "\x00" in p or "\n" in p or "\r" in p:
            return [], ("제외할 이름에는 / 를 쓸 수 없습니다 — 경로가 아니라 파일 이름만 적습니다"
                        "(폴더는 ‘제외할 디렉터리’에 적습니다): %s" % p)
        if not p.replace("*", "").replace("?", "") and "*" in p:     # 찾을 이름의 '모든 이름'과 같은 기준
            return [], "모든 파일을 제외하는 이름(%s)은 쓸 수 없습니다" % p
        if p.lower() not in seen:           # 대소문자를 구분하지 않고 견주므로 *.log 와 *.LOG 는 같은 줄이다(먼저 적은 것만 둔다)
            seen.add(p.lower())
            out.append(p)
    if len(out) > MAX_EXCLUDES:
        return [], "제외할 이름은 %d개까지 적을 수 있습니다" % MAX_EXCLUDES
    return out, None


def _rx(p: str) -> str:
    return "".join(".*" if c == "*" else "." if c == "?" else re.escape(c) for c in p)


def _glob_fn(p: str, contains: bool):
    """``*`` 가 둘 이상인 이름(또는 ‘이름에 들어 있을 때’의 와일드카드)을 견주는 함수 — 조각을 왼쪽부터 차례로 찾는다.

    정규식 ``.*a.*a.*b`` 꼴은 맞지 않는 이름에서 되돌아가며 다시 견줘, 걸리는 시간이 이름 길이의 거듭제곱으로 는다
    (2.1.0 리뷰 측정: 별 9개 · 같은 글자 40자 이름에서 한 번에 1.3초 — 워커가 멈춘 것처럼 보인다).
    이 방식은 되돌아가지 않는다: 첫 조각은 앞에, 끝 조각은 뒤에 붙고, 가운데 조각은 가장 왼쪽 것을 차례로 잡는다.
    """
    if contains:
        p = "*" + p + "*"
    segs = p.split("*")

    def _seg(x):
        if "?" in x:
            return len(x), None, re.compile("".join("." if c == "?" else re.escape(c) for c in x), re.S)
        return len(x), x, None
    hl, hs, hr = _seg(segs[0])
    tl, ts, tr = _seg(segs[-1])
    mid = [_seg(x) for x in segs[1:-1] if x]
    need = hl + tl + sum(m[0] for m in mid)

    def fn(name):
        n = len(name)
        if n < need:
            return False
        if hl:
            if hs is not None:
                if not name.startswith(hs):
                    return False
            elif hr.match(name) is None:
                return False
        end = n - tl
        if tl:
            if ts is not None:
                if not name.endswith(ts):
                    return False
            elif tr.match(name, end) is None:
                return False
        pos = hl
        for ln, x, rx in mid:
            if x is not None:
                i = name.find(x, pos, end)
            else:
                m = rx.search(name, pos, end)
                i = m.start() if m is not None else -1
            if i < 0:
                return False
            pos = i + ln
        return True
    return fn


def compile_matcher(spec):
    """이름 → 맞은 '찾는 이름'의 번호(없으면 -1)를 돌려주는 함수.

    '제외할 이름'(2.12.0)이 있으면 찾는 이름에 맞은 파일만 한 번 더 견줘, 제외할 이름에 맞으면 -1 로 돌린다
    (기간만으로 찾을 때는 모든 파일을 견준다 — 이름 비교 한 번이 더 든다). 부르는 쪽(스캔 워커)은 바뀌지 않는다.
    제외는 언제나 이름 전체로, 대소문자를 구분하지 않고 견준다("case" 는 찾을 이름에만 쓴다).
    """
    case = spec.get("case", True) is not False
    excl = exclude_of(spec)
    drop = _compile_names(excl, False, False) if excl else None
    if [str(x) for x in spec["patterns"]] == [ALL_NAMES]:
        if drop is None:
            return lambda name: 0           # 기간만으로 찾기 — 이름은 견주지 않는다
        return lambda name: -1 if drop(name) >= 0 else 0
    keep = _compile_names(spec["patterns"], case, spec.get("mode") == "contains")
    if drop is None:
        return keep

    def match(name):
        i = keep(name)
        if i >= 0 and drop(name) >= 0:
            return -1
        return i
    return match


def _compile_names(names, case: bool, contains: bool):
    """이름 목록 하나를 견주는 함수: 이름 → 맞은 이름의 번호(없으면 -1).

    파일마다 불리므로 싼 길부터 본다: 와일드카드 없는 이름은 사전 조회 한 번, ``*.locked`` 처럼 앞·뒤에 ``*`` 하나만
    있는 이름은 끝/앞 글자 비교, ``*`` 가 하나 이하인 나머지는 정규식 하나로 묶어 한 번에, ``*`` 가 둘 이상이면
    되돌아가지 않는 조각 찾기(_glob_fn)로 견준다. 여러 이름에 맞아도 하나로만 센다
    (정확한 이름 → 끝 글자 → 앞 글자 → 부분 문자열 → 별 하나 이하 와일드카드 → 별 둘 이상 순).
    대소문자를 구분하지 않을 때는 이름과 찾는 이름을 모두 소문자로 바꿔 견준다(모든 길이 같은 규칙).
    """
    pats = [p if case else p.lower() for p in names]
    exact: dict = {}
    subs: list = []
    sufs: list = []
    pres: list = []
    rxs: list = []
    globs: list = []
    for i, p in enumerate(pats):
        while "**" in p:
            p = p.replace("**", "*")
        stars = p.count("*")
        wild = stars > 0 or "?" in p
        if not wild and not contains:
            exact.setdefault(p, i)
        elif not wild:
            subs.append((p, i))
        elif contains or stars >= 2:
            globs.append((_glob_fn(p, contains), i))
        elif "?" not in p and p[0] == "*":
            sufs.append((p[1:], i))
        elif "?" not in p and p[-1] == "*":
            pres.append((p[:-1], i))
        else:
            rxs.append((i, _rx(p)))          # 별이 하나 이하 — 되돌아가도 이름 길이에 비례한다
    get = exact.get
    if not (subs or sufs or pres or rxs or globs):
        if case:
            return lambda name: get(name, -1)
        return lambda name: get(name.lower(), -1)
    fm = None
    rx_idx: list = []
    if rxs:
        fm = re.compile("|".join("(%s)" % b for _, b in rxs), re.S).fullmatch
        rx_idx = [i for i, _ in rxs]
    suf_t = tuple(x for x, _ in sufs)
    pre_t = tuple(x for x, _ in pres)

    def match(name):
        key = name if case else name.lower()
        i = get(key, -1)
        if i >= 0:
            return i
        if suf_t and key.endswith(suf_t):
            for x, j in sufs:
                if key.endswith(x):
                    return j
        if pre_t and key.startswith(pre_t):
            for x, j in pres:
                if key.startswith(x):
                    return j
        for x, j in subs:
            if x in key:
                return j
        if fm is not None:
            m = fm(key)
            if m is not None:
                return rx_idx[m.lastindex - 1]
        for fn, j in globs:
            if fn(key):
                return j
        return -1
    return match


_MATCHERS: dict = {}


def cached_matcher(spec):
    """프로세스마다 한 번만 컴파일한다(워커는 단위마다 같은 조건으로 불린다)."""
    key = json.dumps([spec["patterns"], bool(spec.get("case", True)), spec.get("mode"), exclude_of(spec)],
                     sort_keys=True)
    fn = _MATCHERS.get(key)
    if fn is None:
        if len(_MATCHERS) > 32:
            _MATCHERS.clear()
        fn = _MATCHERS[key] = compile_matcher(spec)
    return fn


_EXT_OK = frozenset("_-+~$")          # 글자·숫자 말고 확장자에 올 수 있는 기호
_EXT_MEMO: dict = {}


def _ext_norm(e: str) -> str:
    """마지막 점 뒤의 글(길이 1~EXT_MAX_LEN) → 확장자 이름. 글자·숫자·몇몇 기호만으로 된 것만 확장자로 본다
    (공백·괄호·깨진 글자가 섞이면 이름의 일부다). 글자가 하나도 없으면(.1 · .001 · .2026-12-01) 한 묶음으로 둔다."""
    alpha = False
    for c in e:
        if c.isalpha():
            alpha = True
        elif not (c.isdigit() or c in _EXT_OK):
            return EXT_NONE
    if not alpha:
        return EXT_NUM
    low = e.lower()
    if low != e:                        # 소문자로 바꾸면 글자 수가 달라지는 글자가 있다(İ → i + 붙는 점) — 그런 꼬리는 확장자로 보지 않는다
        if len(low) > EXT_MAX_LEN:
            return EXT_NONE
        for c in low:
            if not (c.isalpha() or c.isdigit() or c in _EXT_OK):
                return EXT_NONE
    return low


def ext_of(name: str) -> str:
    """파일 이름 → 확장자(소문자 — ``.JPG`` 와 ``.jpg`` 는 한 종류). 마지막 점 뒤만 본다(``a.tar.gz`` → ``gz``).
    확장자가 없으면 EXT_NONE, 숫자뿐이면 EXT_NUM. 스캔이 쓰는 쪽과 예전 목록을 읽는 쪽이 이 함수 하나를 쓴다."""
    i = name.rfind(".")
    if i <= 0:                          # 점이 없거나 점으로 시작한다(.bashrc)
        return EXT_NONE
    e = name[i + 1:]
    if not e or len(e) > EXT_MAX_LEN:
        return EXT_NONE
    r = _EXT_MEMO.get(e)
    if r is None:
        r = _ext_norm(e)
        if len(_EXT_MEMO) >= 8192:      # 꼬리가 제각각인 이름이 쏟아져도 끝없이 쌓지 않는다
            _EXT_MEMO.clear()
        _EXT_MEMO[e] = r
    return r


def ext_ok(x) -> bool:
    """스캔이 적을 수 있는 확장자 이름인가 — 묶음 셋(없음·숫자뿐·나머지)이거나, 글자·숫자·몇몇 기호로 된 12자 이하의 소문자."""
    if x in (EXT_NONE, EXT_NUM, EXT_REST):
        return True
    return isinstance(x, str) and len(x) <= EXT_MAX_LEN and _ext_norm(x) == x


def ext_rows(y) -> list:
    """머리줄·장부·곁 파일에 적힌 확장자별 합 → 믿을 수 있는 줄만 [(이름 번호, 확장자, 수, 바이트)…].
    스캔이 적을 수 있는 모양만 받는다 — 줄 수는 EXT_ROWS_MAX 까지, 확장자는 ext_ok 인 것만(깨졌거나 손댄 파일이 화면에
    엉뚱한 글을 내거나 메모리를 끝없이 쓰게 하지 못한다)."""
    out = []
    if isinstance(y, list):
        for r in y[:EXT_ROWS_MAX]:
            if (isinstance(r, list) and len(r) == 4 and type(r[0]) is int and isinstance(r[1], str)
                    and type(r[2]) is int and type(r[3]) is int and 0 <= r[0] < MAX_PATTERNS and r[2] > 0 and r[3] >= 0
                    and ext_ok(r[1])):
                out.append((r[0], r[1], r[2], r[3]))
    return out


def _typ(mode: int) -> str:
    if _stat.S_ISREG(mode):
        return "f"
    if _stat.S_ISLNK(mode):
        return "l"
    return "o"


# ---------------------------------------------------------------- 워커 쪽: 단위 하나의 목록 쓰기

_NS = 1000000000
_FAR = 1 << 90                      # 어떤 파일 시각(나노초)보다도 큰 수 — 한쪽이 빈 기간의 끝


def time_filter(period):
    """기간 조건 → 함수 (경로, os.stat 결과) → 기간에 들면 '목록에 함께 적을 둘째 시각'(없으면 -1), 안 들면 None.
    기간 조건이 없으면 None(부르는 쪽이 이름만 견준다).

    수정된 시각(m)·변경된 시각(c)은 스캔이 이미 읽은 값으로 견준다(더 묻지 않는다). 생성된 시각(b·mb)은 파일마다 한 번
    더 묻는다(ftimes.btime) — 이름 조건이 있으면 이름이 맞은 파일에만 묻는다(부르는 쪽이 이름부터 견준다).
    생성 시각을 알 수 없는 파일은 b 에서는 맞지 않는 것으로, mb 에서는 수정 시각만으로 가린다(둘째 시각은 0 = 모름).
    끝 시각은 그 초까지 넣는다(시작 <= 시각 < 끝+1) — 정수 나노초로 견준다.
    """
    if not period:
        return None
    basis = period.get("basis") or "m"
    t0, t1 = period.get("start"), period.get("end")
    # 정수 나노초로 견준다(2.6.0) — 초를 소수(float)로 견주면 끝 초의 맨 끝 약 100나노초가 다음 초로 올림돼 빠졌다.
    # 한쪽이 비었으면 아주 작은/큰 정수를 둔다(파일마다 불리는 함수라 견주는 식을 하나로 둔다).
    lo = int(t0) * _NS if t0 is not None else -_FAR
    hi = (int(t1) + 1) * _NS if t1 is not None else _FAR
    bt = _ftimes.btime_ns
    if basis == "c":
        def fn(path, st):
            t = st.st_ctime_ns
            return max(0, t // _NS) if lo <= t < hi else None
    elif basis == "b":
        def fn(path, st):
            t = bt(path)
            return max(0, t // _NS) if (t is not None and lo <= t < hi) else None
    elif basis == "mb":
        def fn(path, st):
            if lo <= st.st_mtime_ns < hi:
                t = bt(path)
                return max(0, t // _NS) if t is not None else 0
            t = bt(path)
            return max(0, t // _NS) if (t is not None and lo <= t < hi) else None
    else:
        def fn(path, st):
            return -1 if lo <= st.st_mtime_ns < hi else None
    return fn


def file_filter(spec):
    """이름 밖의 조건(기간 · 크기 · 소유자, 2.23.0) → 함수 (경로, os.stat 결과) → 맞으면 '목록에 함께 적을 둘째 시각'
    (없으면 -1), 안 맞으면 None. 조건이 없으면 None(부르는 쪽이 이름만 견준다 — 스캐너는 이름이 맞은 파일에만 부른다).
    싼 것부터 본다: 소유자(uid) · 크기는 스캔이 이미 읽은 stat 값, 기간의 생성 시각만 파일마다 한 번 더 묻는다."""
    tf = time_filter(_period_of(spec))
    sz, ow = size_of(spec), owner_of(spec)
    if sz is None and ow is None:
        return tf
    lo = sz["min"] if (sz and sz["min"] is not None) else -1
    hi = sz["max"] if (sz and sz["max"] is not None) else _FAR
    uids = frozenset(ow["uids"]) if ow else None

    def fn(path, st):
        if uids is not None and st.st_uid not in uids:
            return None
        if not (lo <= st.st_size <= hi):
            return None
        return tf(path, st) if tf is not None else -1
    return fn


class UnitWriter:
    """작업 단위 하나에서 찾은 파일을 조각 파일로 쓴다(워커 프로세스 안, 스레드 여럿이 함께 써도 된다).

    폴더 하나의 값은 '블록'으로 묶는다 — 그 폴더를 읽다가 건너뛰면(cancel) 그 블록에서 센 수를 빼고, 이미 적은 줄은
    닫을 때 걸러 낸다(용량 스캔이 그 폴더를 '센 것 없음'으로 하는 것과 같게). 조각은 처음부터 압축해서 쓴다 —
    건너뛴 폴더가 있을 때만(드물다) 닫으면서 한 번 다시 쓴다. 쓰기 오류(디스크 가득 등)는 스캔을 멈추지 않는다 —
    수는 계속 세고, 그 단위의 목록은 통째로 남기지 않는다(err 와 lost 로 알린다: 센 수와 목록이 어긋난 만큼).
    """

    def __init__(self, spec, part: str, unit_path: str) -> None:
        self.match = cached_matcher(spec)
        self.when = file_filter(spec)                  # 기간 · 크기 · 소유자(없으면 None) — 이름이 맞은 파일에만 부른다
        self.nolist = count_only(spec)                 # 목록 없이 수·용량만 — 폴더 머리줄(이름별 수·바이트)만 쓴다
        self.dir = spec["dir"]
        self.part = part
        self.min_free = int(spec.get("min_free", MIN_FREE_BYTES) or 0)
        self.unit = unit_path
        self._base = unit_path if unit_path.endswith("/") else unit_path + "/"
        npat = len(spec["patterns"])
        self.n = [0] * npat
        self.b = [0] * npat
        self.x: dict = {}                              # 확장자별 합 {(이름 번호, 확장자): [수, 바이트]} — 2.12.0
        self.err = None
        self._fh = None
        self._lock = threading.Lock()
        self._seq = 0
        self._chunks = 0
        self._cancel: set = set()
        self._tmp = os.path.join(self.dir, part + PART_EXT + TMP_EXT)

    def add(self, blk, d: str, items):
        """폴더 d 에서 찾은 항목 [(이름, 크기, 수정 시각, uid, 이름 번호, st_mode[, 둘째 시각])] 을 적는다.
        둘째 시각(기간의 기준이 생성·변경 시각일 때)은 0 이상일 때만 적는다(-1·없음 = 적지 않는다).
        → 블록(같은 폴더의 다음 조각·cancel 에 다시 넘긴다)."""
        if not items:
            return blk
        # 파일마다 도는 곳 — 확장자별로 한 번만 더하고(이름 번호별 합은 그것을 더해 얻는다), 자주 나오는 꼬리는
        # 함수를 부르지 않고 기억해 둔 값을 쓴다(ext_of 와 같은 답 — 기억에 없을 때만 부른다).
        by: dict = {}                               # {이름 번호: {확장자: [수, 바이트]}}
        memo = _EXT_MEMO
        lp = xd = None
        for it in items:
            pi = it[4]
            if pi != lp:
                lp = pi
                xd = by.get(pi)
                if xd is None:
                    xd = by[pi] = {}
            nm = it[0]
            i = nm.rfind(".")
            if i > 0:
                e = memo.get(nm[i + 1:])
                if e is None:
                    e = ext_of(nm)
            else:
                e = EXT_NONE
            a = xd.get(e)
            if a is None:
                xd[e] = [1, it[1]]
            else:
                a[0] += 1
                a[1] += it[1]
        agg = {pi: [sum(a[0] for a in xd.values()), sum(a[1] for a in xd.values())] for pi, xd in by.items()}
        xg = {(pi, e): a for pi, xd in by.items() for e, a in xd.items()}   # 이 조각의 확장자별 합
        if len(xg) > EXT_DIR_MAX:
            xg = _ext_top(xg, EXT_DIR_MAX)
        with self._lock:
            if blk is None:
                self._seq += 1
                blk = [self._seq, False, {}, {}]    # 번호, 파일에 적었는가, {이름 번호: [수, 바이트]}, {확장자 키: [수, 바이트]}
            cnt = blk[2]
            n, b = self.n, self.b
            for pi, a in agg.items():
                c = cnt.get(pi)
                if c is None:
                    c = cnt[pi] = [0, 0]
                c[0] += a[0]
                c[1] += a[1]
                n[pi] += a[0]
                b[pi] += a[1]
            # 확장자별 합 — 단위의 종류 수 상한을 넘으면 새로 나온 종류는 '나머지'로 센다. 머리줄에도 그 이름으로 적어
            # 머리줄을 모두 더한 값과 단위의 합(장부)이 종류마다 같게 둔다(어느 쪽으로 읽어도 같은 수).
            xs, bx, ym = self.x, blk[3], {}
            for k, a in xg.items():
                if k not in xs and len(xs) >= EXT_UNIT_MAX and k[1] != EXT_REST:
                    k = (k[0], EXT_REST)
                for tgt in (xs, bx, ym):
                    c = tgt.get(k)
                    if c is None:
                        c = tgt[k] = [0, 0]
                    c[0] += a[0]
                    c[1] += a[1]
            if self.err is None:
                blk[1] = True                       # 쓰다 실패해도 일부 줄이 남을 수 있다 — 건너뛰면 걸러 내게 먼저 표시
                try:
                    self._write(blk, d, items, agg, ym)
                except (OSError, ValueError) as e:
                    self.err = "%s: %s" % (type(e).__name__, e)
        return blk

    def _free_check(self) -> None:
        if self.min_free:
            st = os.statvfs(self.dir)
            if st.f_bavail * st.f_frsize < self.min_free:
                raise OSError("저장 폴더 여유 공간 부족(%s)" % self.dir)

    def _write(self, blk, d: str, items, agg, ym) -> None:
        if self._fh is None:
            self._fh = gzip.open(self._tmp, "wb", compresslevel=GZ_LEVEL)
        self._chunks += 1
        if (self._chunks & 63) == 1:
            self._free_check()
        rel = d[len(self._base):] if d.startswith(self._base) else ("" if d == self.unit else d)
        out = [json.dumps({"d": rel, "k": blk[0], "c": [[pi, a[0], a[1]] for pi, a in sorted(agg.items())],
                           "y": [[k[0], k[1], a[0], a[1]] for k, a in sorted(ym.items())]})]
        for it in (() if self.nolist else items):       # 목록 없이: 폴더별 합계(머리줄)만 — 하위 폴더별 표는 그대로 나온다
            row = [it[0], it[1], it[2], it[3], it[4], _typ(it[5])]
            if len(it) > 6 and it[6] >= 0:
                row.append(it[6])
            out.append(json.dumps(row))
        self._fh.write(("\n".join(out) + "\n").encode("ascii"))

    def cancel(self, blk) -> None:
        """그 폴더를 건너뛰었다 — 거기서 센 수를 빼고, 적은 줄은 닫을 때 걸러 낸다."""
        if blk is None:
            return
        with self._lock:
            for pi, c in blk[2].items():
                self.n[pi] -= c[0]
                self.b[pi] -= c[1]
            blk[2].clear()                          # 같은 블록을 두 번 버려도 한 번만 뺀다
            for k, c in blk[3].items():             # 확장자별 합에서도 뺀다(센 수와 같이 움직인다)
                t = self.x.get(k)
                if t is not None:
                    t[0] -= c[0]
                    t[1] -= c[1]
                    if t[0] <= 0:
                        del self.x[k]
            blk[3].clear()
            if blk[1]:
                self._cancel.add(blk[0])

    def _filter(self) -> None:
        """건너뛴 폴더의 블록을 걸러 조각을 다시 쓴다(그 단위에서 폴더를 건너뛰었을 때만)."""
        self._free_check()
        out = os.path.join(self.dir, self.part + PART_EXT + FILTER_EXT)
        try:
            with gzip.open(self._tmp, "rb") as src, gzip.open(out, "wb", compresslevel=GZ_LEVEL) as dst:
                keep = True
                for line in src:
                    if line[:1] == b"{":
                        try:
                            keep = json.loads(line.decode("ascii")).get("k") not in self._cancel
                        except ValueError:
                            keep = False
                    if keep:
                        dst.write(line)
            os.replace(out, self._tmp)
        except BaseException:
            _rm(out)
            raise

    def close(self):
        """단위 끝 — 조각 파일을 닫는다 → {"n", "b", "file"(임시 이름 또는 None), "err", "part", "lost"(목록에 못 남긴 수),
        "y"(확장자별 합 [[이름 번호, 확장자, 수, 바이트]…] — 2.12.0)} / 찾은 것도 오류도 없으면 None."""
        with self._lock:
            fh, self._fh = self._fh, None
            total = sum(self.n)
            err = self.err
            if fh is not None:
                try:
                    fh.close()
                except (OSError, ValueError) as e:
                    err = err or "%s: %s" % (type(e).__name__, e)
            keep = fh is not None and err is None and total > 0
            if keep and self._cancel:
                try:
                    self._filter()
                except (OSError, ValueError, EOFError) as e:
                    err = "%s: %s" % (type(e).__name__, e)
                    keep = False
            if not keep:
                _rm(self._tmp)
            self.err = err
            if total <= 0 and not err:
                return None
            return {"n": list(self.n), "b": list(self.b), "file": (self.part + PART_EXT + TMP_EXT) if keep else None,
                    "err": err, "part": self.part, "lost": 0 if keep else max(0, total),
                    "y": [[k[0], k[1], a[0], a[1]] for k, a in sorted(self.x.items()) if a[0] > 0]}

    def abort(self) -> None:
        """단위가 예외로 끝났다 — 쓰던 조각을 닫고 지운다(결과는 어차피 받아들여지지 않는다)."""
        with self._lock:
            fh, self._fh = self._fh, None
            try:
                if fh is not None:
                    fh.close()
            except (OSError, ValueError):
                pass
            _rm(self._tmp)


def _ext_top(xg: dict, cap: int) -> dict:
    """확장자별 합에서 수가 많은 cap 종류만 남기고 나머지는 이름 번호별 '나머지'로 합친다(합계는 그대로)."""
    order = sorted(xg.items(), key=lambda kv: (-kv[1][0], kv[0]))
    out = dict(order[:cap])
    for k, a in order[cap:]:
        r = out.get((k[0], EXT_REST))
        if r is None:
            r = out[(k[0], EXT_REST)] = [0, 0]
        r[0] += a[0]
        r[1] += a[1]
    return out


def _rm(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


# ---------------------------------------------------------------- 코디네이터 쪽: 조각 확정 · 합계

class Collector:
    """스캔 하나의 찾기 결과를 모은다 — 단위가 끝날 때마다 조각 파일을 확정하고 장부(manifest)에 한 줄 적는다.

    조각 파일 이름은 단위 id 로 정한다(``u<id>``) — 중지·재개로 같은 단위를 다시 훑으면 같은 이름을 덮어써 목록이
    겹치지 않는다. 장부는 뒤에만 붙이고, 같은 단위의 줄이 여럿이면 마지막 줄이 맞는 값이다.
    """

    def __init__(self, spec: dict, out_dir: str, min_free=None) -> None:
        self.spec = self._clean(spec)
        self.dir = os.path.abspath(out_dir)
        self.min_free = MIN_FREE_BYTES if min_free is None else int(min_free)
        self.ok = False
        self.err = None
        self.parts = 0
        self.lost = 0                   # 찾았지만 목록에 남기지 못한 수(저장 오류)
        self.per_top: dict = {}         # 1단계 폴더 → [찾은 수, 바이트]
        self._seq = 0
        self._mf = None
        self._torn = False              # 장부에 쓰다 실패했다 — 다음에 쓸 때 줄부터 끝낸다
        self._pending: list = []        # 아직 장부에 못 적은 줄(다음 기회에 다시 적는다)
        self._zero()

    @staticmethod
    def _clean(spec: dict) -> dict:
        out = {"patterns": list(spec["patterns"]), "case": spec.get("case", True) is not False,
               "mode": "contains" if spec.get("mode") == "contains" else "exact"}
        per = _period_of(spec)
        if per is not None:
            out["period"] = per
        for k, v in (("size", size_of(spec)), ("owner", owner_of(spec))):   # 2.23.0 — 재개도 처음 조건으로
            if v is not None:
                out[k] = v
        if count_only(spec):
            out["list"] = False
        ex = exclude_of(spec)
        if ex:                              # 제외할 이름(2.12.0) — 재개도 처음 조건의 것을 쓴다(spec.json)
            out["exclude"] = ex
        return out

    def _zero(self) -> None:
        k = len(self.spec["patterns"])
        self.n = [0] * k
        self.b = [0] * k

    # -- 시작/끝
    def start(self, resumed_done=None) -> bool:
        """저장 폴더를 준비한다. resumed_done: 재개면 '끝난 단위 id' 모음(새 스캔이면 None).
        폴더를 쓸 수 없으면 False(찾기 없이 스캔만 한다 — err 에 사유)."""
        try:
            os.makedirs(self.dir, exist_ok=True)
            if resumed_done is None:
                self._wipe()
                self._write_spec()
            else:
                self._heal_manifest()
                self._resume(set(resumed_done))
            self._sweep_tmp()
            self._mf = open(os.path.join(self.dir, MANIFEST), "ab", buffering=0)
            self.ok = True
        except (OSError, ValueError) as e:
            self.err = "저장 폴더를 쓸 수 없습니다(%s): %s" % (self.dir, e)
            self.ok = False
        return self.ok

    def worker_spec(self) -> dict:
        """워커에게 넘길 조건(피클 가능)."""
        return dict(self.spec, dir=self.dir, min_free=self.min_free)

    def _write_spec(self) -> None:
        with open(os.path.join(self.dir, SPEC), "w", encoding="utf-8") as fh:
            json.dump(self.spec, fh, ensure_ascii=True)

    def _wipe(self) -> None:
        """새 스캔 — 이 폴더에 남은 우리 파일만 지운다(이름이 우리 것인 파일만 — 다른 파일은 건드리지 않는다).
        이 폴더의 목록으로 파일을 지운 기록이 있으면 덮어쓰지 않는다(찾기 없이 스캔만 한다 — 기록을 지키는 쪽)."""
        if has_delete_records(self.dir):
            raise ValueError("이 폴더에는 파일을 지운 기록이 있어 새 목록으로 덮어쓰지 않습니다")
        for name in os.listdir(self.dir):
            if is_ours(name):
                _rm(os.path.join(self.dir, name))

    def _sweep_tmp(self) -> None:
        for name in os.listdir(self.dir):
            if name.endswith(TMP_EXT) and is_ours(name):
                _rm(os.path.join(self.dir, name))

    def _heal_manifest(self) -> None:
        """장부의 마지막 줄이 쓰다 끊겼으면(디스크 가득·강제 종료) 줄을 끝낸다 — 그대로 두면 다음 줄이 거기에 붙어
        둘 다 읽지 못한다(그 단위는 '끝남'으로 저장돼 다시 훑지도 않으므로 찾은 것이 목록에서 빠진다, 2.1.0 리뷰)."""
        try:
            with open(os.path.join(self.dir, MANIFEST), "rb+") as fh:
                fh.seek(0, 2)
                if fh.tell() > 0:
                    fh.seek(-1, 2)
                    if fh.read(1) != b"\n":
                        fh.seek(0, 2)
                        fh.write(b"\n")
        except FileNotFoundError:
            pass

    def _resume(self, done: set) -> None:
        """재개 — 조건은 처음 스캔 때 것을 쓴다(이름 번호가 바뀌면 합계가 어긋난다). 끝난 단위의 값만 이어받고,
        끝나지 않은 단위의 조각(끝났다고 적기 직전에 멈춘 경우)은 지운다 — 그 단위는 다시 훑는다."""
        st = read_spec(self.dir)
        if st is not None:
            self.spec = self._clean(st)
            self._zero()
        else:
            # 이전 세션의 찾기 결과가 없다(저장 폴더를 못 썼거나 지워졌다) — 이미 끝난 단위는 다시 훑지 않으므로 일부만
            # 찾는다. 조건을 모르는 옛 장부·조각은 이름 번호가 맞는지 알 수 없으니 섞지 않고 지운다.
            self._wipe()
            self._write_spec()
            self.err = "이전에 훑은 부분의 찾기 결과가 없어 이어받지 못했습니다 — 이번에 훑는 부분만 찾습니다"
            return
        prev = _read_json(os.path.join(self.dir, SUMMARY))
        if isinstance(prev, dict) and prev.get("err"):
            self.err = str(prev["err"])[:300]     # 이전 세션의 저장 오류는 재개해도 남긴다(목록 일부가 빠졌다는 사실)
        k = len(self.spec["patterns"])
        stale = []
        for e in read_manifest(self.dir):
            if e["u"] == ROOT_UID or e["u"] in done:
                if len(e["n"]) != k:
                    continue
                for i in range(k):
                    self.n[i] += e["n"][i]
                    self.b[i] += e["b"][i]
                t = self.per_top.setdefault(e["t"], [0, 0])
                t[0] += sum(e["n"])
                t[1] += sum(e["b"])
                if e.get("f"):
                    self.parts += 1
                self.lost += e["x"]
                if e.get("e") and not self.err:
                    self.err = e["e"]
            else:
                stale.append(e)
        if stale:
            with open(os.path.join(self.dir, MANIFEST), "ab") as mf:
                for e in stale:
                    if e.get("f"):
                        _rm(os.path.join(self.dir, e["f"]))
                    mf.write((json.dumps({"u": e["u"], "p": e["p"], "t": e["t"], "r": e["r"], "f": None,
                                          "n": [0] * len(e["n"]), "b": [0] * len(e["b"])}) + "\n").encode("ascii"))

    def _flush_log(self) -> None:
        """못 적은 장부 줄을 적는다. 쓰다 실패하면 다음 기회에 줄부터 끝내고(끊긴 줄에 붙지 않게) 다시 적는다."""
        if not self._pending or self._mf is None:
            return
        data = (b"\n" if self._torn else b"") + b"".join(self._pending)
        try:
            self._torn = True                       # 일부만 써지고 실패해도 다음에 줄부터 끝낸다
            done = 0
            while done < len(data):
                w = self._mf.write(data[done:])
                if not w:
                    raise OSError("장부에 쓰지 못했습니다")
                done += w
            self._pending = []
            self._torn = False
        except (OSError, ValueError) as e:
            self.err = self.err or "%s: %s" % (type(e).__name__, e)
            if len(self._pending) > 20000:          # 계속 못 쓰는 상태 — 메모리에 끝없이 쌓지 않는다
                del self._pending[:-20000]

    def finish(self, complete: bool = True) -> None:
        """스캔(세션) 끝 — 워커가 모두 끝난 뒤에 부른다. 임시 파일을 치우고 요약을 남긴다."""
        if self._mf is not None:
            self._flush_log()
            try:
                self._mf.close()
            except OSError:
                pass
            self._mf = None
        if not self.ok:
            return
        try:
            self._sweep_tmp()
            tmp = os.path.join(self.dir, SUMMARY + TMP_EXT)
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(dict(self.summary(), complete=bool(complete), at=time.time()), fh, ensure_ascii=True)
            os.replace(tmp, os.path.join(self.dir, SUMMARY))
        except OSError as e:
            self.err = self.err or "%s: %s" % (type(e).__name__, e)

    # -- 단위 결과
    def part_name(self, uid) -> str:
        if uid is not None:
            return "u%d" % int(uid)
        self._seq += 1
        return "s%d" % self._seq

    def accept(self, uid, upath: str, top: str, rec: bool, res) -> None:
        """끝난 단위의 결과를 받아들인다(용량 값을 합계에 더하는 바로 그때 부른다)."""
        if not res or not self.ok:
            return
        n, b = list(res["n"]), list(res["b"])
        if len(n) != len(self.n):
            self.discard(res)
            return
        name = None
        err = res.get("err")
        lost = int(res.get("lost") or 0)
        if res.get("file"):
            final = res["file"][:-len(TMP_EXT)]
            try:
                os.replace(os.path.join(self.dir, res["file"]), os.path.join(self.dir, final))
                name = final
            except OSError as e:
                err = err or "%s: %s" % (type(e).__name__, e)
                lost = max(lost, sum(n))            # 조각을 확정하지 못했다 — 그 단위의 목록은 없다
                _rm(os.path.join(self.dir, res["file"]))
        if err and not self.err:
            self.err = str(err)[:300]
        for i in range(len(n)):
            self.n[i] += n[i]
            self.b[i] += b[i]
        t = self.per_top.setdefault(top, [0, 0])
        t[0] += sum(n)
        t[1] += sum(b)
        if name:
            self.parts += 1
        self.lost += lost
        ent = {"u": uid if uid is not None else (res.get("part") or name or "s?"), "p": upath, "t": top,
               "r": bool(rec), "f": name, "n": n, "b": b}
        if lost:
            ent["x"] = lost
        if err:
            ent["e"] = str(err)[:300]
        y = [list(r) for r in ext_rows(res.get("y")) if r[0] < len(n)]
        if y:                               # 확장자별 합(2.12.0) — 화면의 '확장자별'이 단위 전체를 조각을 열지 않고 더한다
            ent["y"] = y
        try:
            self._pending.append((json.dumps(ent) + "\n").encode("ascii"))
        except ValueError as e:
            self.err = self.err or "%s: %s" % (type(e).__name__, e)
        self._flush_log()

    def discard(self, res) -> None:
        """버리는 단위 결과(분산 마운트 장애로 다시 훑는 단위 등) — 임시 조각을 지운다."""
        if res and res.get("file"):
            _rm(os.path.join(self.dir, res["file"]))

    def summary(self) -> dict:
        return {"patterns": list(self.spec["patterns"]), "case": self.spec["case"], "mode": self.spec["mode"],
                "period": self.spec.get("period"), "size": size_of(self.spec), "owner": owner_of(self.spec),
                "list": not count_only(self.spec),
                "exclude": exclude_of(self.spec), "dir": self.dir, "n": list(self.n), "b": list(self.b), "total": sum(self.n),
                "bytes": sum(self.b), "parts": self.parts, "err": self.err, "lost": self.lost,
                "per_top": [{"path": k_, "n": v[0], "b": v[1]} for k_, v in sorted(self.per_top.items())]}


# ---------------------------------------------------------------- 읽기(서버 쪽)

def safe_text(s: str) -> str:
    """화면·JSON 용 — UTF-8 이 아닌 이름(surrogateescape)을 깨지지 않는 글자로 바꾼다(지울 때는 줄 번호로 가리킨다)."""
    try:
        s.encode("utf-8")
        return s
    except UnicodeEncodeError:
        return s.encode("utf-8", "surrogateescape").decode("utf-8", "replace")


def _read_json(path: str):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def _ints(v) -> bool:
    return isinstance(v, list) and all(isinstance(x, int) and not isinstance(x, bool) for x in v)


_MAN_CACHE: dict = {}
_MAN_LOCK = threading.Lock()


def _man_key(found_dir: str):
    try:
        st = os.stat(os.path.join(found_dir, MANIFEST))
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


_Y_MARK = b', "y": [['                # 장부 줄에서 확장자별 합이 시작하는 자리(글 안의 따옴표는 \\" 로 적히므로 글 안에는 나오지 않는다)


def _man_line(raw: bytes):
    """장부의 한 줄 → dict(못 읽으면 None). 확장자별 합("y")은 줄의 맨 끝에 적히고 단위마다 수백 줄일 수 있어 풀지 않는다 —
    그 앞까지만 풀고 "y" 에는 True 를 둔다(있다는 표시). 스캔이 도는 동안 장부는 단위가 끝날 때마다 바뀌고 그때마다 화면
    요청이 장부를 처음부터 다시 읽으므로, 여기서 푸는 양이 요청의 비용이 된다."""
    i = raw.find(_Y_MARK)
    if i > 0 and raw.rstrip().endswith(b"]]}"):
        try:
            e = json.loads((raw[:i] + b"}").decode("ascii"))
            if isinstance(e, dict):
                e["y"] = True
                return e
        except ValueError:
            pass
    try:
        e = json.loads(raw.decode("ascii"))
    except ValueError:
        return None
    if isinstance(e, dict) and "y" in e and not isinstance(e["y"], list):
        e.pop("y")
    return e


def read_manifest(found_dir: str) -> list:
    """장부 → 단위별 마지막 줄만 [{"u","p","t","r","f","n","b","x"(목록에 못 남긴 수),"e"(오류),"yi"}] (값이 0 인 줄 제외).
    확장자별 합("y", 2.12.0)은 단위마다 수백 줄일 수 있어 여기에 기억해 두지 않는다 — 그 줄의 번호("yi", 없으면 None)만
    남기고, 확장자별 보기(findext)가 필요한 줄만 다시 읽는다."""
    path = os.path.join(found_dir, MANIFEST)
    key = _man_key(found_dir)
    if key is None:
        return []
    with _MAN_LOCK:
        c = _MAN_CACHE.get(found_dir)
        if c is not None and c[0] == key:
            return c[1]
    last: dict = {}
    try:
        with open(path, "rb") as fh:
            for ln, raw in enumerate(fh):
                e = _man_line(raw)
                if e is None:
                    continue                          # 쓰다 끊긴 줄
                if not (isinstance(e, dict) and "u" in e and _ints(e.get("n")) and _ints(e.get("b"))
                        and len(e["n"]) == len(e["b"]) and isinstance(e.get("p"), str)):
                    continue
                e["yi"] = ln if e.pop("y", None) is not None else None
                f = e.get("f")
                if f is not None and not (isinstance(f, str) and f.endswith(PART_EXT)
                                          and os.path.basename(f) == f and is_ours(f)):
                    continue                          # 조각 이름은 이 폴더 안의 우리 파일만
                e["t"] = e.get("t") if isinstance(e.get("t"), str) else e["p"]
                e["r"] = bool(e.get("r"))
                x = e.get("x")
                e["x"] = x if isinstance(x, int) and not isinstance(x, bool) and x > 0 else 0
                e["e"] = e.get("e") if isinstance(e.get("e"), str) else None
                last[str(e["u"])] = e
    except OSError:
        return []
    out = [e for e in last.values() if sum(e["n"]) > 0]
    out.sort(key=lambda e: (e["p"], not e["r"]))
    with _MAN_LOCK:
        if len(_MAN_CACHE) > 16:
            _MAN_CACHE.clear()
        _MAN_CACHE[found_dir] = (key, out)
    return out


def read_spec(found_dir: str):
    st = _read_json(os.path.join(found_dir, SPEC))
    if (isinstance(st, dict) and isinstance(st.get("patterns"), list) and st["patterns"]
            and all(isinstance(p, str) for p in st["patterns"])):
        return st
    return None


def read_summary(found_dir: str):
    """끝난(또는 멈춘) 스캔의 요약. 요약 파일이 없으면(스캔 중·비정상 종료) 장부에서 계산한다."""
    spec = read_spec(found_dir)
    if spec is None:
        return None
    s = _read_json(os.path.join(found_dir, SUMMARY))
    if isinstance(s, dict) and _ints(s.get("n")):
        return s
    k = len(spec["patterns"])
    n, b, parts, lost, err = [0] * k, [0] * k, 0, 0, None
    for e in read_manifest(found_dir):
        if len(e["n"]) != k:
            continue
        for i in range(k):
            n[i] += e["n"][i]
            b[i] += e["b"][i]
        parts += 1 if e.get("f") else 0
        lost += e["x"]
        err = err or e["e"]
    return {"patterns": spec["patterns"], "case": spec.get("case", True), "mode": spec.get("mode", "exact"),
            "period": _period_of(spec), "size": size_of(spec), "owner": owner_of(spec),
            "list": not count_only(spec), "exclude": exclude_of(spec), "dir": found_dir, "n": n, "b": b, "total": sum(n), "bytes": sum(b), "parts": parts, "err": err,
            "lost": lost, "complete": False}


def _join(unit: str, rel: str) -> str:
    if not rel:
        return unit
    return unit + rel if unit.endswith("/") else unit + "/" + rel


def _under(path: str, base: str) -> bool:
    """path 가 base 자신이거나 그 아래인가."""
    if path == base:
        return True
    b = base if base.endswith("/") else base + "/"
    return path.startswith(b)


def inside(path: str, base: str) -> bool:
    """path 가 base 자신이거나 그 아래인가(끝의 / 는 무시)."""
    return _under(path.rstrip("/") or "/", base.rstrip("/") or "/")


def scope_path(raw, root: str):
    """요청이 준 폴더 경로를 정리한다 → 스캔 경로 안의 경로(정리된 글), 아니면 None(스캔 경로 밖 · ``..`` · 상대 경로).
    비었으면 스캔 경로 자신. 끝의 ``/`` · 겹친 ``/`` · ``.`` 은 정리한다 — 예전(2.5 이하)에는 그대로 견줘서 ``경로/.`` 이
    거절도 아니고 스캔 경로로도 보지 않아 '0개'로 답했다. 앞뒤 공백은 지우지 않는다(이름이 공백으로 끝나는 폴더가 있다)."""
    if raw is None:
        return root
    if not isinstance(raw, str):
        return None
    if not raw.strip() or raw == root:
        return root
    if not raw.startswith("/") or "\x00" in raw:
        return None
    parts = raw.split("/")
    if ".." in parts:
        return None
    s = "/" + "/".join(x for x in parts if x not in ("", "."))
    if s == (root.rstrip("/") or "/"):      # 스캔 경로 자신(적는 법만 다름) — 저장된 글 그대로 돌려준다('스캔 경로 전체'를
        return root                         # 가리는 쪽이 글이 같은지로 본다. 스캔 경로가 / 로 끝나 있어도 어긋나지 않게)
    return s if inside(s, root) else None


def _child(path: str, base: str) -> str:
    """base 아래 path 의 첫 구성요소(이름)."""
    b = base if base.endswith("/") else base + "/"
    rest = path[len(b):]
    i = rest.find("/")
    return rest if i < 0 else rest[:i]


def _head(raw: bytes):
    """폴더 머리줄 → (단위 기준 폴더, [[이름 번호, 수, 바이트]…], 확장자별 합 또는 None(예전 목록)) / 읽지 못하면 None."""
    try:
        rec = json.loads(raw.decode("ascii"))
    except ValueError:
        return None
    if not isinstance(rec, dict):
        return None
    d = rec.get("d")
    c = rec.get("c")
    y = rec.get("y")
    return (d if isinstance(d, str) else ""), (c if isinstance(c, list) else ()), (y if isinstance(y, list) else None)


def _item(raw: bytes):
    try:
        rec = json.loads(raw.decode("ascii"))
    except ValueError:
        return None
    return rec if isinstance(rec, list) and len(rec) >= 6 else None


def iter_part(path: str):
    """조각 파일 → (폴더(단위 루트 기준), 줄 번호, 이름, 크기, 수정 시각, uid, 이름 번호, 종류).
    줄 번호는 머리줄을 뺀 줄의 차례다(읽지 못하는 줄도 센다 — 어느 읽기 방식으로도 같은 번호)."""
    rel = ""
    i = 0
    with gzip.open(path, "rb") as fh:
        for raw in fh:
            if raw[:1] == b"{":
                h = _head(raw)
                rel = h[0] if h is not None else ""
                continue
            rec = _item(raw)
            if rec is not None:
                yield rel, i, rec[0], rec[1], rec[2], rec[3], rec[4], rec[5]
            i += 1


def _part_dirs(path: str, deadline=None):
    """조각 파일의 폴더 머리줄만 차례로 → (단위 기준 폴더, [[이름 번호, 수, 바이트]…]). 항목 줄은 풀지 않는다."""
    with gzip.open(path, "rb") as fh:
        for raw in fh:
            if raw[:1] == b"{":
                h = _head(raw)
                if h is not None:
                    yield h[0], h[1]
                if deadline is not None and time.monotonic() > deadline:
                    raise _Budget()


def _part_items(path: str, unit: str, whole: bool, sub: str, pidx, skip: list, deadline=None, done=None):
    """조각 파일에서 sub 아래(whole 이면 전부)의 항목을 차례로 → (폴더 경로, 줄 번호, 항목).
    머리줄의 합을 보고 묶음을 통째로 넘긴다(다른 폴더 · 그 이름이 없는 묶음 · 건너뛸 수 skip[0] 안쪽) —
    그런 묶음의 항목 줄은 풀지 않는다.
    done(2.11.0 — 줄 번호 자리의 바이트가 0 이 아니면 '끝난 줄'): 그런 줄은 풀지 않고 항목 자리에 None 을 낸다
    (순서·줄 번호는 같다). 찾는 이름 하나로 좁힐 때(pidx)는 줄을 풀어야 그 이름인지 알므로 쓰지 않는다."""
    if pidx is not None:
        done = None
    nd = len(done) if done is not None else 0
    i = 0
    on = False
    d = unit
    with gzip.open(path, "rb") as fh:
        for raw in fh:
            if raw[:1] == b"{":
                h = _head(raw)
                on = False
                if h is not None:
                    d = _join(unit, h[0])
                    if whole or _under(d, sub):
                        cnt = 0
                        for c in h[1]:
                            if pidx is None or c[0] == pidx:
                                cnt += c[1]
                        if cnt > 0:
                            if skip[0] >= cnt:
                                skip[0] -= cnt
                            else:
                                on = True
                if deadline is not None and time.monotonic() > deadline:
                    raise _Budget()
                continue
            if on:
                if i < nd and done[i]:
                    if skip[0] > 0:
                        skip[0] -= 1
                    else:
                        yield d, i, None
                else:
                    rec = _item(raw)
                    if rec is not None and (pidx is None or rec[4] == pidx):
                        if skip[0] > 0:
                            skip[0] -= 1
                        else:
                            yield d, i, rec
            i += 1


_ROLL_CACHE: dict = {}
_ROLL_LOCK = threading.Lock()


def rollup(found_dir: str, path: str, pidx=None, budget: float = READ_BUDGET_SECS) -> dict:
    """폴더 path 바로 아래의 묶음: {"direct": [수, 바이트], "children": [{"name","path","n","b"}], "total": [수, 바이트],
    "rest": [수, 바이트, 폴더 수(-1 = 모름)] (children 에 싣지 않은 하위 폴더의 합), "partial": 시간 상한에 걸려 일부만}.

    단위 루트보다 위(또는 같은) 폴더는 장부만으로 계산한다(파일을 읽지 않는다). 단위 안쪽 폴더는 그 단위의 조각에서
    폴더 머리줄만 읽는다(항목 줄은 풀지 않는다). 그래도 budget 초를 넘으면 멈추고 partial 로 알린다 — 화면 요청
    하나가 서버를 오래 붙잡지 않게(결과는 잠깐 기억해 둔다).
    """
    ents = read_manifest(found_dir)
    ck = (found_dir, path, pidx, _man_key(found_dir))
    now = time.monotonic()
    with _ROLL_LOCK:
        hit = _ROLL_CACHE.get(ck)
    if hit is not None and (not hit[0]["partial"] or now - hit[1] < 120):
        return hit[0]
    direct = [0, 0]
    kids: dict = {}
    over = [0, 0]                                   # 이름을 따로 세지 못한 하위 폴더(MAX_KIDS 초과)의 합
    partial = False
    deadline = now + max(0.0, float(budget))

    def _cnt(e):
        if pidx is None:
            return sum(e["n"]), sum(e["b"])
        if 0 <= pidx < len(e["n"]):
            return e["n"][pidx], e["b"][pidx]
        return 0, 0

    def _add(name, n, b):
        k = kids.get(name)
        if k is None:
            if len(kids) >= MAX_KIDS:
                over[0] += n
                over[1] += b
                return
            k = kids[name] = [0, 0]
        k[0] += n
        k[1] += b

    for e in ents:
        u = e["p"]
        n, b = _cnt(e)
        if not n:
            continue
        if u == path and not e["r"]:
            direct[0] += n
            direct[1] += b
        elif u != path and _under(u, path):
            _add(_child(u, path), n, b)
        elif e["r"] and _under(path, u) and e.get("f"):
            # path 가 이 단위 안쪽(또는 단위 루트) — 조각의 폴더 머리줄을 읽어 path 바로 아래로 묶는다
            if partial:
                continue
            try:
                for rel, cs in _part_dirs(os.path.join(found_dir, e["f"]), deadline):
                    d = _join(u, rel)
                    if d != path and not _under(d, path):
                        continue
                    cn = cb = 0
                    for c in cs:
                        if pidx is None or c[0] == pidx:
                            cn += c[1]
                            cb += c[2]
                    if not cn:
                        continue
                    if d == path:
                        direct[0] += cn
                        direct[1] += cb
                    else:
                        _add(_child(d, path), cn, cb)
            except _Budget:
                partial = True
            except READ_ERRORS + (ValueError, TypeError, IndexError):
                pass
    base = path if path.endswith("/") else path + "/"
    order = sorted(kids.items(), key=lambda kv: (-kv[1][0], kv[0]))
    children = [{"name": safe_text(k), "path": safe_text(base + k), "n": v[0], "b": v[1]}
                for k, v in order[:MAX_CHILD_ROWS]]
    rest = [over[0] + sum(v[0] for _, v in order[MAX_CHILD_ROWS:]),
            over[1] + sum(v[1] for _, v in order[MAX_CHILD_ROWS:]),
            -1 if over[0] else max(0, len(order) - MAX_CHILD_ROWS)]
    tot = [direct[0] + sum(v[0] for v in kids.values()) + over[0],
           direct[1] + sum(v[1] for v in kids.values()) + over[1]]
    res = {"direct": direct, "children": children, "total": tot, "rest": rest, "partial": partial}
    with _ROLL_LOCK:
        if len(_ROLL_CACHE) > 64:
            _ROLL_CACHE.clear()
        _ROLL_CACHE[ck] = (res, now)
    return res


def _units_for(found_dir: str, path: str, pidx):
    """path 아래 항목이 있을 수 있는 단위를 차례로 → (장부 줄, 단위 전체가 path 아래인가, 그 단위의 수)."""
    for e in read_manifest(found_dir):
        if not e.get("f"):
            continue
        u = e["p"]
        whole = _under(u, path)                    # 단위 전체가 path 아래
        if not whole and not (e["r"] and _under(path, u)):
            continue
        cnt = sum(e["n"]) if pidx is None else (e["n"][pidx] if 0 <= pidx < len(e["n"]) else 0)
        if cnt > 0:
            yield e, whole, cnt


def extra_time(rec):
    """항목 줄의 둘째 시각(생성·변경 시각) — 없으면 None, 0 은 '알 수 없음'."""
    if len(rec) > 6:
        x = rec[6]
        if isinstance(x, int) and not isinstance(x, bool) and x >= 0:
            return x
    return None


def iter_found(found_dir: str, path: str, pidx=None, extra: bool = False):
    """path 아래(하위 포함)에서 찾은 항목을 차례로: (조각 이름, 줄 번호, 폴더 경로, 이름, 크기, 수정 시각, uid, 이름 번호, 종류).
    extra 면 끝에 둘째 시각(extra_time)을 하나 더 붙인다.
    순서는 늘 같다(단위 경로순 → 조각 안의 순서) — 줄 번호로 항목을 가리킬 수 있다."""
    for e, whole, _cnt in _units_for(found_dir, path, pidx):
        f = e["f"]
        try:
            for d, i, rec in _part_items(os.path.join(found_dir, f), e["p"], whole, path, pidx, [0]):
                if extra:
                    yield f, i, d, rec[0], rec[1], rec[2], rec[3], rec[4], rec[5], extra_time(rec)
                else:
                    yield f, i, d, rec[0], rec[1], rec[2], rec[3], rec[4], rec[5]
        except READ_ERRORS:
            continue


def iter_picked(found_dir: str, picks):
    """고른 줄만 차례로: picks = [(조각 이름, 줄 번호)…] → iter_found 와 같은 모양. 장부에 없는 조각 이름은 버린다
    (조각 이름은 장부를 읽을 때 '이 폴더 안의 우리 파일'로 확인된 것만 남는다)."""
    want: dict = {}
    for f, i in picks:
        want.setdefault(f, set()).add(int(i))
    ents = {e["f"]: e for e in read_manifest(found_dir) if e.get("f")}
    for f in sorted(want):
        e = ents.get(f)
        if e is None:
            continue
        lines = want[f]
        last = max(lines)
        try:
            for d, i, rec in _part_items(os.path.join(found_dir, f), e["p"], True, e["p"], None, [0]):
                if i in lines:
                    yield f, i, d, rec[0], rec[1], rec[2], rec[3], rec[4], rec[5]
                if i >= last:
                    break
        except READ_ERRORS:
            continue


def list_found(found_dir: str, path: str, pidx=None, offset: int = 0, limit: int = 100,
               budget: float = READ_BUDGET_SECS, info=None) -> list:
    """path 아래에서 찾은 항목의 한 쪽(page). 단위 전체가 path 아래면 장부의 수만 보고 통째로 건너뛰고, 조각 안에서는
    폴더 머리줄의 합으로 묶음을 통째로 건너뛴다(항목 줄을 풀지 않는다). budget 초를 넘으면 거기까지만 돌려주고
    info["timeout"] = True 로 알린다(아주 뒤쪽 쪽은 CSV 로 내려받는 편이 낫다)."""
    offset = max(0, int(offset))
    limit = max(1, min(int(limit), 1000))
    rows: list = []
    skip = [offset]
    deadline = time.monotonic() + max(0.0, float(budget))
    for e, whole, cnt in _units_for(found_dir, path, pidx):
        if whole and skip[0] >= cnt:
            skip[0] -= cnt
            continue
        f = e["f"]
        try:
            for d, i, rec in _part_items(os.path.join(found_dir, f), e["p"], whole, path, pidx, skip, deadline):
                row = {"part": f, "line": i, "dir": safe_text(d), "name": safe_text(rec[0]), "size": rec[1],
                       "mtime": rec[2], "uid": rec[3], "pi": rec[4], "type": rec[5]}
                xt = extra_time(rec)
                if xt is not None:
                    row["xtime"] = xt       # 둘째 시각(생성·변경 시각 — 조건의 기준에 따라), 0 = 알 수 없음
                rows.append(row)
                if len(rows) >= limit:
                    return rows
        except _Budget:
            if info is not None:
                info["timeout"] = True
            return rows
        except READ_ERRORS:
            continue
    return rows


def extra_name(spec):
    """이 조건의 목록에 함께 적힌 둘째 시각의 이름('생성된 시각' · '변경된 시각') — 없으면 None."""
    per = _period_of(spec)
    return EXTRA_KO.get(per["basis"]) if per else None


def when_text(t) -> str:
    """시각(초) → 'YYYY-MM-DD HH:MM:SS'(이 서버의 시각). 나타낼 수 없으면 빈 글."""
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t))
    except (OverflowError, ValueError, OSError, TypeError):
        return ""


def csv_cell(v) -> str:
    """CSV 칸 — 따옴표·쉼표·줄바꿈을 감싸고, 표 계산 프로그램이 수식으로 읽을 글자(= + - @)로 시작하면 ' 를 붙인다."""
    s = safe_text(str(v))
    if s[:1] in ("=", "+", "-", "@", "\t", "\r"):
        s = "'" + s
    if any(c in s for c in (",", '"', "\n", "\r")):
        s = '"' + s.replace('"', '""') + '"'
    return s


def iter_csv(found_dir: str, path: str, pidx=None):
    """내려받기용 CSV 줄(문자열)을 차례로 — 메모리에 다 올리지 않는다."""
    spec = read_spec(found_dir) or {"patterns": []}
    pats = spec["patterns"]
    xname = extra_name(spec)
    yield "﻿경로,크기(바이트),수정한 날,소유자(uid),찾는 이름,종류" + (("," + xname) if xname else "") + "\r\n"
    kinds = {"f": "파일", "l": "링크", "o": "기타"}
    for _f, _i, d, nm, size, mt, uid, pi, t, xt in iter_found(found_dir, path, pidx, extra=True):
        cells = [csv_cell(_join(d, nm)), str(size), when_text(mt), str(uid),
                 csv_cell(pattern_label(pats[pi]) if 0 <= pi < len(pats) else ""), kinds.get(t, t)]
        if xname:
            cells.append(when_text(xt) if xt else "")
        yield ",".join(cells) + "\r\n"


def probe_dir(path: str, scan_roots=()) -> dict:
    """저장 폴더로 쓸 수 있는지 확인한다 → {"ok", "error", "free_bytes"}.
    스캔하는 경로 안쪽은 안 된다 — 저장한 목록이 NAS 용량을 쓰고 다음 스캔에 섞인다."""
    if not path or not os.path.isabs(path):
        return {"ok": False, "error": "절대 경로로 적어 주세요"}
    p = os.path.abspath(path)
    rp = os.path.realpath(p)
    for r in scan_roots or ():
        try:
            rr = os.path.realpath(os.path.abspath(r))
        except OSError:
            continue
        if _under(rp, rr) or _under(p, os.path.abspath(r)):
            return {"ok": False, "error": "스캔하는 경로(%s) 안쪽은 저장 폴더로 쓸 수 없습니다" % r}
    try:
        os.makedirs(p, exist_ok=True)
        probe = os.path.join(p, ".probe-%d%s" % (os.getpid(), TMP_EXT))
        with open(probe, "wb") as fh:
            fh.write(b"ok")
        os.unlink(probe)
        st = os.statvfs(p)
        return {"ok": True, "error": None, "free_bytes": st.f_bavail * st.f_frsize}
    except OSError as e:
        return {"ok": False, "error": "쓸 수 없습니다: %s" % e}


def free_bytes(path: str):
    """그 폴더가 있는 디스크의 빈 곳(바이트) — 알 수 없으면 None."""
    try:
        st = os.statvfs(path)
        return st.f_bavail * st.f_frsize
    except (OSError, AttributeError):
        return None


def remove_run_dir(found_dir: str) -> bool:
    """스캔 하나의 찾기 결과 폴더를 지운다(스캔 기록을 지울 때) — 우리가 만든 파일만 지우고, 다른 파일이 있으면
    폴더는 남긴다. 조건 파일(spec.json)이 없는 폴더는 우리 것이 아니므로 건드리지 않는다. 이 목록으로 파일을 지운
    기록이 있으면 통째로 남긴다(무엇을 지웠는지의 기록 — 스캔 기록을 지워도 사라지지 않게)."""
    if not found_dir or not os.path.isfile(os.path.join(found_dir, SPEC)):
        return False
    if has_delete_records(found_dir):
        return False
    try:
        names = os.listdir(found_dir)
    except OSError:
        return False
    for name in names:
        if is_ours(name):
            _rm(os.path.join(found_dir, name))
    try:
        os.rmdir(found_dir)
    except OSError:
        return False
    return True
