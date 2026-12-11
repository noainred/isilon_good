"""rmlist 의 화면(2.13.0) — 아스키 메뉴와 모니터.

사용자 요청: "아스키 메뉴로 삭제 상태를 모니터링 할 수 있게 해줘 … 아스키 메뉴는 가독성 있게 멋있게 만들어줘".

그리는 방식 — 표준 라이브러리만(curses 없이 ANSI 제어 글자):
  · **틀과 막대는 아스키 글자만**(``+ - = | # .``) 쓴다. 선 그리기 글자(─ │ █)는 한국어 환경의 터미널에서 폭이 한 칸으로도
    두 칸으로도 그려져(‘폭이 모호한 글자’ — PuTTY 의 CJK 설정 등) 틀이 어긋난다. 같은 까닭으로 화면의 글에는 가운뎃점·
    줄표·화살표도 쓰지 않는다. 한글은 어디서나 두 칸이다
  · 줄의 폭은 글자의 표시 폭(한글 2칸)으로 센다. 터미널이 폭을 다르게 그려도 오른쪽 틀이 제자리에 오도록, 터미널에
    그릴 때는 오른쪽 틀 앞에 ‘그 칸으로 가기’를 넣는다
  · 파일 이름의 제어 글자·결합 글자는 ``?`` 로 바꿔 보인다(화면을 깨는 이름이 있다)
  · 색은 터미널일 때만(NO_COLOR 가 있으면 끔). 색 없이도 읽히게 상태마다 글자 표시(``>>`` ``||`` ``!!`` ``OK``)를 함께 둔다
  · 한글을 못 쓰는 터미널(LANG=C 등)에서는 영어로 그린다(``--lang`` 으로 고를 수 있다)

화면을 만드는 함수(``*_lines``)는 글 줄의 목록만 돌려준다 — 터미널 없이 시험할 수 있다. 터미널을 다루는 것은 Term 하나다.
"""

import codecs
import os
import select
import shutil
import sys
import time
import unicodedata

LANG = "ko"

BANNER = (r" ____  __  __ _     ___ ____ _____ ",
          r"|  _ \|  \/  | |   |_ _/ ___|_   _|",
          r"| |_) | |\/| | |    | |\___ \ | |  ",
          r"|  _ <| |  | | |___ | | ___) || |  ",
          r"|_| \_\_|  |_|_____|___|____/ |_|  ")
RAMP = " .:-=+*#"                 # 속도 추이(낮음 → 높음)
MIN_W = 64
MAX_W = 100
STYLES = {"title": "1;36", "ok": "1;32", "warn": "1;33", "bad": "1;31", "dim": "2", "b": "1", "key": "1;33",
          "info": "1;36", "bar": "32", "frame": "36", "num": "1"}
# 한글 자판 상태에서 누른 글쇠(두벌식) → 영문 글쇠
JAMO = {"ㅔ": "p", "ㄴ": "s", "ㅂ": "q", "ㅡ": "m", "ㅣ": "l", "ㄱ": "r", "ㅛ": "y", "ㅜ": "n"}

EN = {
    "내보낸 목록으로 지우기": "delete files from an exported list",
    "목록": "List", "범위": "Root", "방식": "Mode", "확인": "Check", "계정": "User",
    "파일 %s개": "%s files", "%s줄": "%s lines", "아직 세지 않음": "not counted yet",
    "검증 (지우지 않음)": "dry run (nothing is deleted)", "지우기": "delete",
    "크기 + 수정 시각 + 소유자가 목록과 같을 때만": "size + mtime + owner must match the list",
    "일반 파일인지만 (경로 목록 - 크기와 시각은 목록에 없음)": "regular file only (path list has no size/mtime)",
    "전용 목록과 표는 크기 + 수정 시각 + 소유자, 경로 목록은 일반 파일인지만":
        "rmlist/CSV: size + mtime + owner / path list: regular file only",
    "콘솔 삭제 전용 목록이 아니거나 이 판이 모르는 형식입니다: %s": "not an rmlist file, or a version this program does not know: %s",
    "이름 없이 기간만으로 찾은 스캔 경로 전체의 목록입니다 - 그 기간의 거의 모든 파일일 수 있습니다.":
        "This list is the whole scan root found by period only - it may be nearly every file of that period.",
    "%s 이후에 수정된 파일은 지우지 않음": "files modified at/after %s are kept",
    "일꾼 %d": "%d workers", "초당 %s개까지": "up to %s/s", "속도 상한 없음": "no rate cap", "앞에서 %s개만": "first %s only",
    "목록 세는 중": "counting the list", "검증 중 (지우지 않음)": "dry run in progress (nothing is deleted)",
    "지우는 중": "deleting", "일시정지": "paused", "멈추는 중...": "stopping...", "멈춤": "stopped", "끝남": "finished",
    "오류": "error", "시작하는 중": "starting", "작업 프로세스가 없습니다 (중간에 끊김)": "no worker process (it was interrupted)",
    "경과": "elapsed", "남은 시간": "time left", "계산 중": "estimating", "줄": "lines", "줄/초": "lines/s",
    "속도": "Speed", "평균": "avg", "추이": "trend", "파일 %d / %d 읽는 중": "reading file %d of %d",
    "%s줄 읽음": "%s lines read",
    "목록 파일 %d / %d": "list file %d of %d", "지운 크기": "freed", "지울 수 있는 크기": "deletable size",
    "지움": "Deleted", "지울 수 있음": "Deletable", "이미 없음": "Already gone", "달라져서 건너뜀": "Changed - skipped",
    "일반 파일 아님": "Not a regular file", "범위 밖/경로 바뀜": "Outside root/unsafe", "지우지 못함": "Failed",
    "확인하지 못함": "Check failed", "읽지 못한 줄": "Unreadable lines",
    "지금": "Now", "문제": "Issue", "%s건": "x %s", "알림": "Note",
    "[P] 일시정지": "[P] pause", "[P] 계속": "[P] continue", "[S] 긴급 중단": "[S] EMERGENCY STOP",
    "[L] 기록 위치": "[L] log files", "[Q] 화면만 닫기 (작업은 계속 돕니다)": "[Q] close this screen (job keeps running)",
    "[M] 메뉴": "[M] menu", "[Q] 나가기": "[Q] quit", "Ctrl-C 도 긴급 중단입니다": "Ctrl-C is also an emergency stop",
    "사람이 멈춤 (긴급 중단)": "stopped by the operator (emergency stop)", "신호를 받고 멈춤": "stopped by a signal",
    "정한 수만큼 처리하고 멈춤": "stopped after the requested number of lines",
    "스스로 멈춤": "stopped itself", "끝까지 처리하지 못함": "did not reach the end",
    "검증": "Dry run", "아직 하지 않음": "not done yet", "끝": "finished", "중간": "partial", "도는 중": "running",
    "%s줄 확인": "%s lines checked", "%s줄 처리": "%s lines processed", "다음은 %s번째 줄": "next is line %s",
    "검증 - 전체": "Dry run - whole list", "지우지 않고 목록 전체를 확인합니다": "check every line, delete nothing",
    "검증 - 앞 %s개": "Dry run - first %s", "빠르게 앞부분만 확인합니다": "quick check of the beginning",
    "먼저 %d개만 지우기": "Delete the first %d only", "조금 지워 보고 결과를 확인합니다": "delete a few and look at the result",
    "전부 지우기": "Delete everything", "이어서 지우기": "Continue deleting", "멈춘 자리부터 끝까지": "from where it stopped",
    "목록의 처음부터 끝까지": "from the first line to the last", "결과와 기록 보기": "Results and log files",
    "나가기": "Quit", "번호를 누르세요": "Press a number", "먼저 [1] 또는 [2] 검증을 하세요": "run a dry run first: [1] or [2]",
    "지우기 확인": "CONFIRM DELETE", "이번에 처리할 줄": "Lines in this run",
    "지운 파일은 되살릴 수 없습니다.": "Deleted files cannot be restored.",
    "계속하려면 이번에 처리할 줄 수 %s 을(를) 입력하고 Enter 를 누르세요.": "To continue, type the number of lines %s and press Enter.",
    "취소: Esc": "cancel: Esc", "수가 다릅니다. 다시 입력하세요.": "The number does not match. Try again.",
    "결과와 기록": "RESULTS AND LOG FILES", "아무 글쇠나 누르면 돌아갑니다": "press any key to go back",
    "기록 위치": "LOG FILES", "상태 폴더": "State folder", "건너뛴 기록": "Skipped log", "다시 시도할 목록": "Retry list",
    "작업 기록": "Job log", "결과 요약": "Report", "없음": "none",
    "일": "d", "시간": "h", "분": "m", "초": "s",
    "터미널이 좁습니다 (가로 %d칸 이상 필요)": "terminal too narrow (need %d columns)",
    # 까닭(작업 프로세스가 적는 글 — 화면에 보일 때 옮긴다)
    "크기나 소유자가 목록과 다름": "size/owner differs from the list", "수정 시각이 목록과 다름": "mtime differs from the list",
    "기준 시각 뒤에 수정됨": "modified at/after the cutoff", "폴더": "directory", "링크": "symlink", "특수 파일": "special file",
    "스캔 경로 밖": "outside the root", "이름이 올바르지 않음": "invalid name", "목록의 값이 올바르지 않음": "invalid values in the list",
    "검증은 전체 %s줄 가운데 %s줄만 했습니다 - 나머지 줄은 지울 때 파일마다 같은 확인을 합니다.":
        "The dry run covered only part of the list (%s lines in total, %s checked) - the rest gets the same per-file check when deleted.",
    "검증이 오류로 끝났습니다 - 검증을 다시 하세요.": "the dry run ended with an error - run it again.",
    "화면을 그리지 못했습니다(%s) - 작업은 그대로입니다. S: 긴급 중단, Q: 화면 닫기":
        "could not draw the screen (%s) - the job is not affected. S: emergency stop, Q: close",
    "확인한 줄 수(%s)와 실제로 처리할 줄 수(%s)가 다릅니다 - 그 사이 상태가 바뀌었습니다. 다시 실행하세요.":
        "the confirmed number of lines (%s) differs from what would be processed (%s) - the state changed meanwhile. Run again.",
    "상황이 바뀌었습니다 - 다시 확인하세요.": "the situation changed - please confirm again.",
    "아직 시작한 작업이 없습니다: %s": "nothing has been started yet: %s",
    "상태 폴더를 읽을 권한이 없습니다(작업을 시작한 계정이나 root 로 실행하세요): %s":
        "no permission to read the state folder (run as the user who started the job, or as root): %s",
    "목록의 공통 폴더 이름에 화면에 적을 수 없는 글자가 있습니다 - --root 를 직접 주세요.":
        "the common folder name has characters that cannot be shown - give --root yourself.", "폴더 이름이 올바르지 않음": "invalid folder name",
    "폴더가 아님(링크로 바뀜)": "not a directory (became a link)", "칸이 모자람": "too few columns",
    "크기나 소유자 값이 숫자가 아님": "size/owner is not a number", "절대 경로가 아님": "not an absolute path",
    "나타낼 수 없는 이름(표에는 바꾼 글자로 적힘)": "name cannot be represented in CSV",
    "끝이 잘린 줄": "truncated last line", "기타": "other",
    # 명령의 안내 · 거절 사유 · 결과 요약
    "--mtime-before 의 시각을 읽을 수 없습니다: %s (예: 2025-01-01 또는 '2025-01-01 00:00:00')":
        "cannot read the --mtime-before time: %s (e.g. 2025-01-01 or '2025-01-01 00:00:00')",
    "지우기 스크립트(.sh)는 읽지 않습니다 - 경로 목록이나 표(CSV)로 내보낸 파일을 주세요: %s":
        "rm scripts (.sh) are not read - give a path list or a CSV export: %s",
    "--format 은 paths · paths0 · csv 가운데 하나여야 합니다.": "--format must be paths, paths0 or csv.",
    "폴더에 목록 파일(.txt · .csv · .zip · .gz)이 없습니다: %s": "no list file (.txt .csv .zip .gz) in the folder: %s",
    "목록 파일이 없습니다: %s": "list file not found: %s",
    "ZIP 파일을 열 수 없습니다(끝까지 받지 못한 파일일 수 있습니다): %s (%s)":
        "cannot open the ZIP file (it may be an incomplete download): %s (%s)",
    "ZIP 파일이 비어 있습니다: %s": "the ZIP file is empty: %s",
    "줄 하나가 너무 깁니다(%s 바이트 넘음) - 목록의 형식이 맞는지 확인하세요(--format): %s":
        "a line is too long (over %s bytes) - check the list format (--format): %s",
    "목록을 끝까지 읽지 못했습니다 - 받다가 끊겼거나 깨진 압축 파일입니다: %s (%s)":
        "could not read the list to the end - an incomplete or corrupt compressed file: %s (%s)",
    "목록 파일을 열 수 없습니다: %s (%s)": "cannot open the list file: %s (%s)",
    "표(CSV)를 읽지 못했습니다: %s (%s)": "cannot read the CSV: %s (%s)",
    "--root 는 절대 경로여야 합니다: %s": "--root must be an absolute path: %s",
    "--root 로 쓸 수 없는 경로입니다(시스템 폴더): %s": "this path cannot be used as --root (system folder): %s",
    "--root 폴더가 없습니다(마운트를 확인하세요): %s": "the --root folder does not exist (check the mount): %s",
    "상태를 적지 못해 멈췄습니다(%s) - 상태 폴더의 빈 곳을 확인하세요":
        "stopped: cannot write the state (%s) - check free space of the state folder",
    "목록이 센 때와 다릅니다(%s: %d줄 -> %d줄) - 목록 파일이 바뀌었습니다. 검증부터 다시 하세요":
        "the list differs from when it was counted (%s: %d -> %d lines) - the list file changed. Run the dry run again",
    "처음 %d줄을 하나도 지우지 못해 멈췄습니다(이미 없음 %d, 달라짐 %d, 지우지 못함 %d, 범위 밖 %d) - "
    "마운트와 권한, 범위(--root)를 확인하세요. 그래도 계속하려면 --keep-going":
        "stopped: none of the first %d lines could be deleted (gone %d, changed %d, failed %d, outside %d) - "
        "check the mount, permissions and --root. To go on anyway: --keep-going",
    "지우지 못한 파일이 절반을 넘어 멈췄습니다(%d / %d) - 권한을 확인하세요. 그래도 계속하려면 --keep-going":
        "stopped: more than half could not be deleted (%d / %d) - check permissions. To go on anyway: --keep-going",
    "목록 파일이 바뀌었습니다 - 명령을 다시 실행하세요(검증부터 다시 합니다)":
        "the list file changed - run the command again (the dry run starts over)",
    "검증 결과 (지우지 않음)": "dry run result (nothing was deleted)", "지우기 결과": "delete result",
    "상태": "Status", "걸린 시간": "took", "까닭 (많은 순)": "Reasons (most frequent first)", "예": "e.g.",
    "!! 수정 시각이 정확히 %s시간 어긋난 파일이 %s개입니다 - 목록을 내보낸 서버와 시간대(TZ)가 다른 것 같습니다. "
    "같은 시간대로 맞춰(예: TZ=Asia/Seoul) 다시 실행하세요.":
        "!! mtime is off by exactly %s hours for %s files - the time zone (TZ) seems to differ from the server that "
        "exported the list. Run again with the same time zone (e.g. TZ=Asia/Seoul).",
    "!! 목록 %s줄 가운데 %s줄이 범위(--root) 밖입니다 - 그 줄은 지우지 않습니다.":
        "!! %s lines in the list, %s of them are outside --root - those are not deleted.",
    "건너뛴 기록은 %s줄까지만 남겼습니다(%s줄은 수만 셌습니다).": "the skipped log keeps %s lines (%s more were only counted).",
    "다음: 같은 명령에 --delete 를 붙이거나, 메뉴에서 지우기를 고르세요.":
        "Next: add --delete to the same command, or choose delete in the menu.",
    "먼저 검증(--dry-run)을 하세요 - 같은 목록과 같은 범위로 한 검증이 있어야 지울 수 있습니다.":
        "run a dry run first (--dry-run) - deleting needs a dry run of the same list and root.",
    "검증에서 지울 수 있는 파일이 하나도 없었습니다 - 범위(--root), 마운트, 시간대를 확인하고 검증을 다시 하세요.":
        "the dry run found nothing deletable - check --root, the mount and the time zone, then run the dry run again.",
    "남은 줄이 없습니다 - 목록 전체를 이미 처리했습니다(처음부터 다시 하려면 --restart).":
        "nothing left - the whole list was already processed (use --restart to start over).",
    "이미 작업이 돌고 있습니다.": "a job is already running.",
    "작업 프로세스가 시작하지 못했습니다(코드 %s) - %s 를 보세요.": "the worker process failed to start (code %s) - see %s.",
    "작업은 계속 돕니다. 다시 보려면:  %s": "The job keeps running. To watch it again:  %s",
    "긴급 중단:  %s --stop": "Emergency stop:  %s --stop",
    "긴급 중단을 보냈습니다 - 하던 파일만 끝내고 멈춥니다.": "emergency stop sent - it stops after the file in hand.",
    "목록 파일을 주세요:  python3 -m isilon_usage rmlist <목록> --root <범위>":
        "give a list file:  python3 -m isilon_usage rmlist <list> --root <root>",
    "--root(지울 수 있는 범위)가 필요합니다.": "--root (the folder under which files may be deleted) is required.",
    "목록 앞부분 %s줄의 경로가 함께 든 폴더는 %s 입니다. 맞으면:  --root %s":
        "the first %s lines share the folder %s. If that is right:  --root %s",
    "--rate 는 0 보다 크고 %d 이하여야 합니다.": "--rate must be above 0 and at most %d.",
    "--limit 은 1 이상이어야 합니다.": "--limit must be 1 or more.",
    "이 시스템에서는 쓸 수 없습니다(링크를 따라가지 않고 폴더를 여는 기능이 필요합니다 - 리눅스).":
        "not supported on this system (needs no-follow directory opens - Linux).",
    "돌고 있는 작업이 없습니다: %s": "no job is running: %s",
    "일시정지를 보냈습니다.": "pause sent.", "계속하라고 보냈습니다.": "continue sent.",
    "아직 멈추는 중입니다(파일 서버의 응답을 기다리는 중일 수 있습니다).":
        "still stopping (it may be waiting for the file server).",
    "멈췄습니다.": "stopped.",
    "상태 폴더를 쓸 수 없습니다(--state 로 다른 곳을 주세요): %s (%s)": "cannot write the state folder (give another with --state): %s (%s)",
    "--dry-run 과 --delete 는 함께 쓸 수 없습니다.": "--dry-run and --delete cannot be used together.",
    "지우려면 이번에 처리할 줄 수를 --confirm 으로 주세요:  --confirm %d":
        "to delete, give the number of lines in this run with --confirm:  --confirm %d",
    "할 일을 주세요: --dry-run(검증) 또는 --delete(지우기). 터미널에서 그냥 실행하면 메뉴가 열립니다.":
        "say what to do: --dry-run or --delete. Run it in a terminal without them to open the menu.",
}


def set_lang(lang) -> None:
    global LANG
    LANG = "en" if lang == "en" else "ko"


def auto_lang() -> str:
    """한글을 쓸 수 있는 터미널인가 — 로캘이 UTF-8 이면 한글, 아니면 영어."""
    for k in ("LC_ALL", "LC_CTYPE", "LANG"):
        v = os.environ.get(k)
        if v:
            return "ko" if "utf" in v.lower() else "en"
    return "en"


def T(s: str) -> str:
    return EN.get(s, s) if LANG == "en" else s


# ---------------------------------------------------------------- 글자 폭 · 숫자

def _cw(ch: str) -> int:
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def clean(s) -> str:
    """화면에 그릴 글 — 제어 글자·결합 글자·짝 없는 서로게이트는 ? 로(줄이 깨지거나 폭이 어긋난다)."""
    if not isinstance(s, str):
        s = str(s)
    out = []
    for ch in s:
        cat = unicodedata.category(ch)
        out.append("?" if (cat[0] in "CM" or cat in ("Zl", "Zp")) else ch)
    return "".join(out)


def width(s: str) -> int:
    return sum(_cw(ch) for ch in s)


def clip(s: str, n: int) -> str:
    """표시 폭 n 칸 안으로 자른다(넘으면 끝에 ..)."""
    if n <= 0:
        return ""
    if width(s) <= n:
        return s
    out, w = [], 0
    lim = max(0, n - 2)
    for ch in s:
        cw = _cw(ch)
        if w + cw > lim:
            break
        out.append(ch)
        w += cw
    return "".join(out) + ".."[:max(0, n - w)]


def tail(s: str, n: int) -> str:
    """표시 폭 n 칸 안으로 — 넘으면 앞을 줄이고 끝(파일 이름 쪽)을 남긴다."""
    if n <= 0:
        return ""
    if width(s) <= n:
        return s
    out, w = [], 0
    lim = max(0, n - 3)
    for ch in reversed(s):
        cw = _cw(ch)
        if w + cw > lim:
            break
        out.append(ch)
        w += cw
    return "..."[:max(0, n - w)] + "".join(reversed(out))


def wrap(s: str, n: int, most: int = 3) -> list:
    """표시 폭 n 칸으로 줄을 나눈다(most 줄까지 — 넘으면 마지막 줄을 자른다)."""
    lines, cur, w = [], [], 0
    for ch in s:
        cw = _cw(ch)
        if w + cw > n:
            lines.append("".join(cur))
            cur, w = [], 0
        cur.append(ch)
        w += cw
    if cur:
        lines.append("".join(cur))
    if len(lines) > most:
        lines = lines[:most - 1] + [clip("".join(lines[most - 1:]), n)]
    return lines


def lpad(s: str, n: int) -> str:
    """표시 폭 n 칸이 되게 오른쪽을 빈칸으로 채운다(이름 칸)."""
    return s + " " * max(0, n - width(s))


def num(n) -> str:
    try:
        return "{:,}".format(int(n))
    except (TypeError, ValueError, OverflowError):
        return "-"


def size_text(b) -> str:
    try:
        v = float(b)
    except (TypeError, ValueError):
        return "-"
    for unit in ("B", "KiB", "MiB", "GiB", "TiB", "PiB"):
        if v < 1024.0 or unit == "PiB":
            return ("%d %s" % (v, unit)) if unit == "B" else ("%.2f %s" % (v, unit))
        v /= 1024.0
    return "-"


def clock(secs) -> str:
    try:
        s = max(0, int(secs))
    except (TypeError, ValueError, OverflowError):
        return "--:--:--"
    d, s = divmod(s, 86400)
    h, s = divmod(s, 3600)
    m, s = divmod(s, 60)
    return ("%d%s " % (d, T("일")) if d else "") + "%02d:%02d:%02d" % (h, m, s)


def dur_text(secs) -> str:
    """남은 시간 같은 대강의 길이 — 큰 단위 둘까지."""
    try:
        s = max(0, int(secs))
    except (TypeError, ValueError, OverflowError):
        return "-"
    d, s = divmod(s, 86400)
    h, s = divmod(s, 3600)
    m, s = divmod(s, 60)
    parts = [(d, T("일")), (h, T("시간")), (m, T("분")), (s, T("초"))]
    while len(parts) > 1 and parts[0][0] == 0:
        parts.pop(0)
    return " ".join("%d%s" % p for p in parts[:2])


def spark(hist, n: int) -> str:
    """속도 추이 — 최근 n 개를 아스키 농담으로."""
    vals = [max(0.0, float(x)) for x in (hist or [])][-n:]
    if not vals:
        return ""
    top = max(vals)
    if top <= 0:
        return RAMP[0] * len(vals)
    last = len(RAMP) - 1
    return "".join(RAMP[min(last, int(v / top * last + 0.5))] if v > 0 else RAMP[0] for v in vals)


def bar(frac, n: int) -> tuple:
    """진행 막대의 (찬 부분, 빈 부분) — 전체 n 칸."""
    try:
        f = min(1.0, max(0.0, float(frac)))
    except (TypeError, ValueError):
        f = 0.0
    k = int(n * f)
    if f > 0 and k == 0:
        k = 1
    if f < 1.0 and k >= n:
        k = n - 1
    return "#" * k, "." * (n - k)


# ---------------------------------------------------------------- 그리기

class Canvas(object):
    """틀 안에 줄을 쌓는다. 줄은 조각의 목록 — 조각은 글 또는 (글, 꾸밈)."""

    def __init__(self, w: int, color: bool = False, tty: bool = False) -> None:
        self.w = max(MIN_W, int(w))
        self.inner = self.w - 4
        self.color = color
        self.tty = tty
        self.rows = []

    def _sty(self, text: str, style) -> str:
        if not self.color or not style or not text:
            return text
        return "\x1b[%sm%s\x1b[0m" % (STYLES.get(style, style), text)

    @staticmethod
    def _norm(segs) -> list:
        """줄의 조각들 — 목록이면 조각 여럿, 글이나 (글, 꾸밈) 하나면 조각 하나."""
        out = []
        for s in (segs if isinstance(segs, list) else [segs]):
            if isinstance(s, tuple):
                out.append((clean(s[0]), s[1]))
            else:
                out.append((clean(s), None))
        return out

    def _fit(self, segs, n: int) -> tuple:
        """조각들을 n 칸 안으로 — (꾸민 글, 쓴 칸 수)."""
        out, used = [], 0
        for text, style in segs:
            room = n - used
            if room <= 0:
                break
            if width(text) > room:
                text = clip(text, room)
            out.append(self._sty(text, style))
            used += width(text)
        return "".join(out), used

    def rule(self, heavy: bool = False) -> None:
        self.rows.append(self._sty("+" + ("=" if heavy else "-") * (self.w - 2) + "+", "frame"))

    def row(self, left="", right=None) -> None:
        ls = self._norm(left)
        rs = self._norm(right) if right is not None else []
        rw = min(self.inner, sum(width(t) for t, _ in rs))
        rtxt, rw = self._fit(rs, rw)
        ltxt, lw = self._fit(ls, self.inner - rw - (1 if rw else 0))
        gap = self.inner - lw - rw
        edge = self._sty("|", "frame")
        jump = ("\x1b[%dG" % self.w) if self.tty else ""
        self.rows.append("%s %s%s%s %s%s" % (edge, ltxt, " " * gap, rtxt, jump, edge))

    def blank(self) -> None:
        self.row("")

    def two(self, left, right) -> None:
        """두 칸 — 가운데에 세로줄."""
        half = (self.inner - 3) // 2
        ltxt, lw = self._fit(self._norm(left), half)
        rtxt, rw = self._fit(self._norm(right), self.inner - 3 - half)
        edge = self._sty("|", "frame")
        jump = ("\x1b[%dG" % self.w) if self.tty else ""
        self.rows.append("%s %s%s %s %s%s %s%s" % (edge, ltxt, " " * (half - lw), self._sty("|", "frame"), rtxt,
                                                  " " * (self.inner - 3 - half - rw), jump, edge))

    def cell(self, label: str, value: str, style=None) -> list:
        """두 칸 줄의 한 칸: 이름(왼쪽) … 수(오른쪽 끝에 맞춤 — 줄마다 수의 자리가 같다)."""
        n = (self.inner - 3) // 2 - 1
        lab = clip(label, max(4, n - width(value) - 1))
        return [lab, " " * max(1, n - width(lab) - width(value)), (value, style)]


def screen_width(cols: int) -> int:
    return max(MIN_W, min(MAX_W, int(cols)))


def level_text(v: dict) -> str:
    lv = v.get("level")
    if lv == "meta":
        s = T("크기 + 수정 시각 + 소유자가 목록과 같을 때만")
    elif lv == "mixed":
        s = T("전용 목록과 표는 크기 + 수정 시각 + 소유자, 경로 목록은 일반 파일인지만")
    else:
        s = T("일반 파일인지만 (경로 목록 - 크기와 시각은 목록에 없음)")
    if v.get("before_text"):
        s += " | " + T("%s 이후에 수정된 파일은 지우지 않음") % v["before_text"]
    return s


def _job_rows(cv: Canvas, v: dict, brief: bool = False) -> None:
    total = v.get("total")
    info = T("파일 %s개") % num(v.get("nsrc") or 0) + ", " + (T("%s줄") % num(total) if total is not None
                                                             else T("아직 세지 않음"))
    lw = 6 if LANG == "ko" else 7
    name = clean(v.get("lists_label") or "")
    room = cv.inner - lw - width(info) - 4
    cv.row([(lpad(T("목록"), lw), "dim"), (tail(name, max(8, room)), "b"), "  (%s)" % info])
    cv.row([(lpad(T("범위"), lw), "dim"), (tail(clean(v.get("root") or "-"), cv.inner - lw), "b")])
    if not brief:
        cv.row([(lpad(T("확인"), lw), "dim"), level_text(v)])


def _mode_text(lv: dict) -> str:
    bits = [T("검증 (지우지 않음)") if lv.get("mode") == "dry" else T("지우기")]
    if lv.get("workers"):
        bits.append(T("일꾼 %d") % int(lv["workers"]))
    bits.append(T("초당 %s개까지") % num(lv["rate_cap"]) if lv.get("rate_cap") else T("속도 상한 없음"))
    if lv.get("limit"):
        bits.append(T("앞에서 %s개만") % num(lv["limit"]))
    return " | ".join(bits)


WHY = {"user": "사람이 멈춤 (긴급 중단)", "signal": "신호를 받고 멈춤", "limit": "정한 수만큼 처리하고 멈춤",
       "break": "스스로 멈춤", "incomplete": "끝까지 처리하지 못함"}
LABELS = (("deleted", "지움", "ok"), ("ok", "지울 수 있음", "ok"), ("gone", "이미 없음", "dim"),
          ("changed", "달라져서 건너뜀", "warn"), ("notfile", "일반 파일 아님", "warn"),
          ("unsafe", "범위 밖/경로 바뀜", "warn"), ("failed", "지우지 못함", "bad"), ("bad", "읽지 못한 줄", "bad"))


def label_of(key: str, mode=None) -> str:
    if key == "failed" and mode == "dry":
        return T("확인하지 못함")
    for k, ko, _ in LABELS:
        if k == key:
            return T(ko)
    return key


def why_text(why) -> str:
    """까닭(작업 프로세스가 한글로 적은 것)을 화면의 말로 — 폴더 이름 같은 덧붙은 부분은 그대로 둔다."""
    if not why:
        return ""
    s = str(why)
    head, sep, rest = s.partition(": ")
    if head in EN:
        return T(head) + sep + rest
    return T(s)


def status_of(v: dict) -> tuple:
    """→ (표시, 글, 꾸밈, 도는 중인가)."""
    lv = v.get("live") or {}
    st = lv.get("status")
    run = bool(v.get("running"))
    if st in ("starting", "counting", "running", "paused", "stopping") and not run:
        return "??", T("작업 프로세스가 없습니다 (중간에 끊김)"), "bad", False
    if st == "starting":
        return ">>", T("시작하는 중"), "info", True
    if st == "counting":
        return ">>", T("목록 세는 중"), "info", True
    if st == "running":
        return ">>", (T("검증 중 (지우지 않음)") if lv.get("mode") == "dry" else T("지우는 중")), "ok", True
    if st == "paused":
        return "||", T("일시정지"), "warn", True
    if st == "stopping":
        return "!!", T("멈추는 중..."), "bad", True
    if st == "done":
        return "OK", T("끝남"), "ok", False
    if st == "error":
        return "XX", T("오류"), "bad", False
    if st == "stopped":
        return "[]", T("멈춤") + " - " + T(WHY.get(lv.get("why"), "멈춤")), "warn", False
    return "--", T("아직 하지 않음"), "dim", False


def _counter_rows(cv: Canvas, c: dict, mode) -> None:
    cells = []
    for key, _ko, style in LABELS:
        if (key == "ok" and mode != "dry") or (key == "deleted" and mode == "dry"):
            continue
        n = int((c or {}).get(key) or 0)
        cells.append(cv.cell(label_of(key, mode), num(n), style if n else "dim"))
    for i in range(0, len(cells), 2):
        cv.two(cells[i], cells[i + 1] if i + 1 < len(cells) else "")


def _fit(build, rows: int) -> list:
    """화면을 터미널의 줄 수 안에 — 넉넉한 모양부터 차례로 그려 보고 처음 들어가는 것을 쓴다(작은 터미널에서도 맨 아래의
    글쇠 안내가 잘리지 않게: 긴급 중단 글쇠가 거기 있다)."""
    lines = []
    for level in (0, 1, 2, 3):
        lines = build(level)
        if len(lines) <= max(1, int(rows) - 1):
            break
    return lines


def monitor_lines(v: dict, cols: int, rows: int = 40, color: bool = False, tty: bool = False, panel=None) -> list:
    """모니터 화면의 줄들. v: rmlist.build_view 의 결과."""
    return _fit(lambda level: _monitor(v, cols, level, color, tty, panel), rows)


def _monitor(v: dict, cols: int, level: int, color: bool, tty: bool, panel) -> list:
    """level 0: 넉넉하게(빈 줄 · 문제 둘과 예) → 1: 빈 줄 없이 문제 하나 → 2: 확인·방식 줄도 빼고 → 3: 속도 줄도 뺀다."""
    cv = Canvas(screen_width(cols), color, tty)
    lv = v.get("live") or {}
    mode = lv.get("mode")
    roomy = level == 0
    cv.rule(True)
    cv.row([("RMLIST", "title"), "  ", T("내보낸 목록으로 지우기")],
           [("isilon_usage %s" % v.get("version", ""), "dim"), "  ", time.strftime("%H:%M:%S")])
    cv.rule(True)
    _job_rows(cv, v, brief=level >= 2)
    lw = 6 if LANG == "ko" else 7
    if level < 2:
        cv.row([(lpad(T("방식"), lw), "dim"), _mode_text(lv), (" | %s" % clean(v.get("by") or ""), "dim")])
    cv.rule()
    mark, text, style, live = status_of(v)
    if roomy:
        cv.blank()
    src = lv.get("src") or {}
    part = ""
    if live and lv.get("status") in ("running", "paused") and int(src.get("n") or 0) > 1:
        part = "   (" + T("목록 파일 %d / %d") % (int(src.get("i") or 0) + 1, int(src["n"])) + ")"
    cv.row(["  ", (mark, style), "  ", (text, style), (part, "dim")],
           [T("경과"), "  ", (clock(lv.get("secs")), "num"), "  "])
    if roomy:
        cv.blank()
    total = lv.get("total")
    done = int(lv.get("done") or 0)
    if lv.get("status") == "counting" or total is None:
        cnt = lv.get("count") or {}
        cv.row(["  ", T("%s줄 읽음") % num(cnt.get("n") or 0), "   ",
                (T("파일 %d / %d 읽는 중") % (int(cnt.get("src") or 0) + 1, max(1, int(cnt.get("nsrc") or 1))), "dim")])
    else:
        frac = (float(done) / total) if total else 1.0
        full, empty = bar(frac, cv.inner - 6)
        cv.row(["  [", (full, "bar"), (empty, "dim"), "]"])
        eta = lv.get("eta")
        right = []
        if live and lv.get("status") in ("running", "paused"):
            right = [T("남은 시간"), "  ", ((dur_text(eta) if eta is not None else T("계산 중")), "num"), "  "]
        row = ["   ", ("%5.1f%%" % (frac * 100.0), "num"), "    ", (num(done), "num"), " / ", num(total), " ", T("줄")]
        if lv.get("bytes"):
            row += ["    ", (T("지울 수 있는 크기") if mode == "dry" else T("지운 크기"), "dim"), " ",
                    (size_text(lv["bytes"]), "num")]
        cv.row(row, right)
        if level < 3:
            sp = spark(lv.get("hist"), max(10, min(40, cv.inner - 56)))
            if live:
                row = ["   ", T("속도"), "  ", (num(lv.get("rate") or 0), "num"), " ", T("줄/초"),
                       ("   (%s %s)" % (T("평균"), num(lv.get("avg") or 0)), "dim")]
            else:
                secs = float(lv.get("secs") or 0)
                row = ["   ", T("평균"), "  ", (num(done / secs) if secs >= 1 else "-", "num"), " ", T("줄/초")]
            cv.row(row, ([(T("추이"), "dim"), " [", (sp, "bar"), "]  "] if sp else None))
    if roomy:
        cv.blank()
    cv.rule()
    if not (panel == "logs" and level >= 3):
        _counter_rows(cv, lv.get("c"), mode)
        cv.rule()
    if panel == "logs":
        _log_rows(cv, v)
    else:
        cur = clean(lv.get("cur") or "")
        cv.row([(lpad(T("지금"), lw), "dim"), tail(cur, cv.inner - lw) if cur else "-"])
        note = lv.get("error") or lv.get("note")
        if note:
            for i, ln in enumerate(wrap(clean(note), cv.inner - lw, (3, 2, 1, 1)[level])):
                cv.row([(lpad(T("알림") if i == 0 else "", lw), "bad"), (ln, "warn")])
        for i, r in enumerate((lv.get("reasons") or [])[:(2, 1, 0, 0)[level]]):
            key, why, cnt, sample = (list(r) + ["", "", 0, ""])[:4]
            cv.row([(lpad(T("문제") if i == 0 else "", lw), "dim"),
                    (label_of(key, mode), "bad" if key in ("failed", "bad") else "warn"), ": ", why_text(why)],
                   [(T("%s건") % num(cnt), "num"), "  "])
            if roomy and sample:
                cv.row([" " * lw, (tail(clean(sample), cv.inner - lw), "dim")])
    cv.rule()
    if live:
        keys = [(T("[P] 계속") if lv.get("status") == "paused" else T("[P] 일시정지"), "key"), "   ",
                (T("[S] 긴급 중단"), "bad"), "   ", (T("[L] 기록 위치"), "key")]
        cv.row(["  "] + keys)
        cv.row(["  ", (T("[Q] 화면만 닫기 (작업은 계속 돕니다)"), "key"), "   ", (T("Ctrl-C 도 긴급 중단입니다"), "dim")])
    else:
        cv.row(["  ", (T("[M] 메뉴"), "key"), "   ", (T("[L] 기록 위치"), "key"), "   ", (T("[Q] 나가기"), "key")])
    cv.rule(True)
    return cv.rows


def _log_rows(cv: Canvas, v: dict) -> None:
    files = v.get("files") or {}
    lw = max(width(T(x)) for x in ("상태 폴더", "건너뛴 기록", "다시 시도할 목록", "작업 기록", "결과 요약")) + 2
    for ko, key in (("상태 폴더", "sdir"), ("건너뛴 기록", "skip"), ("다시 시도할 목록", "retry"),
                    ("작업 기록", "runlog"), ("결과 요약", "report")):
        val = files.get(key)
        cv.row([(lpad(T(ko), lw), "dim"), tail(clean(val), cv.inner - lw) if val else (T("없음"), "dim")])


def _summary(rec, mode, running: bool) -> list:
    """메뉴의 한 줄 요약(검증 · 지우기)."""
    if not rec:
        return [(T("아직 하지 않음"), "dim")]
    c = rec.get("c") or {}
    done = sum(int(x or 0) for x in c.values())
    st = rec.get("status")
    state = T("도는 중") if running else (T("끝") if st == "done" else T("중간"))
    when = time.strftime("%m-%d %H:%M", time.localtime(rec.get("updated") or 0))
    head = [(state, "ok" if st == "done" else "warn"), " %s  " % when,
            (T("%s줄 확인") if mode == "dry" else T("%s줄 처리")) % num(done), "  "]
    key = "ok" if mode == "dry" else "deleted"
    head += [(label_of(key, mode) + " " + num(c.get(key) or 0), "ok")]
    for k in ("gone", "changed", "notfile", "unsafe", "failed", "bad"):
        if c.get(k):
            head += ["  ", (label_of(k, mode) + " " + num(c[k]), "bad" if k in ("failed", "bad") else None)]
    return head


def menu_items(v: dict) -> list:
    """메뉴 줄 — (글쇠, 이름, 설명, 쓸 수 있는가)."""
    can = bool(v.get("can_delete"))
    more = bool(v.get("del_resume"))
    return [("1", T("검증 - 전체"), T("지우지 않고 목록 전체를 확인합니다"), True),
            ("2", T("검증 - 앞 %s개") % num(v.get("quick") or 100000), T("빠르게 앞부분만 확인합니다"), True),
            ("3", T("먼저 %d개만 지우기") % int(v.get("trial") or 100), T("조금 지워 보고 결과를 확인합니다"), can),
            ("4", T("이어서 지우기") if more else T("전부 지우기"),
             T("멈춘 자리부터 끝까지") if more else T("목록의 처음부터 끝까지"), can),
            ("5", T("결과와 기록 보기"), "", True),
            ("0", T("나가기"), "", True)]


def menu_lines(v: dict, cols: int, rows: int = 40, color: bool = False, tty: bool = False, msg=None) -> list:
    return _fit(lambda level: _menu(v, cols, level, color, tty, msg), rows)


def _menu(v: dict, cols: int, level: int, color: bool, tty: bool, msg) -> list:
    cv = Canvas(screen_width(cols), color, tty)
    cv.rule(True)
    side = [(T("내보낸 목록으로 지우기"), "b"), ("isilon_usage %s" % v.get("version", ""), "dim"), "", "", ""]
    if level == 0:
        for i, ln in enumerate(BANNER):
            cv.row(["  ", (ln, "title"), "    ", side[i]])
    else:
        cv.row([("RMLIST", "title"), "  ", T("내보낸 목록으로 지우기")], [("isilon_usage %s" % v.get("version", ""), "dim")])
    cv.rule(True)
    _job_rows(cv, v)
    cv.rule()
    lw = max(width(T("검증")), width(T("지우기"))) + 2
    for ko, mode in (("검증", "dry"), ("지우기", "del")):
        segs = _summary(v.get(mode), mode, False)
        if mode == "del" and v.get("del_resume") and v.get("del_next") is not None:
            segs = segs + ["  ", (T("다음은 %s번째 줄") % num(v["del_next"]), "dim")]
        cv.row([(lpad(T(ko), lw), "dim")] + segs)
    cv.rule()
    if level <= 1:
        cv.blank()
    for key, name, hint, ok in menu_items(v):
        cv.row(["   ", ("[%s]" % key, "key" if ok else "dim"), "  ", (lpad(name, 26) + " ", "b" if ok else "dim"),
                (hint, "dim")])
    if level <= 1:
        cv.blank()
    cv.rule()
    cv.row(["  ", (clean(msg), "warn") if msg else (T("번호를 누르세요"), "dim")])
    cv.rule(True)
    return cv.rows


def confirm_lines(v: dict, need: int, what: str, typed: str, cols: int, color: bool = False, tty: bool = False,
                  msg=None, rows: int = 40) -> list:
    return _fit(lambda level: _confirm(v, need, what, typed, cols, color, tty, msg, level), rows)


def part_text(v: dict) -> str:
    """검증이 목록의 일부만 본 경우의 알림(전체를 봤으면 빈 글) — 확인 화면과 명령이 같은 말을 쓴다."""
    dry, total = v.get("dry") or {}, v.get("total")
    try:
        done = sum(int(x or 0) for x in (dry.get("c") or {}).values())
        total = int(total)
    except (TypeError, ValueError, AttributeError):
        return ""
    if not dry or done >= total:
        return ""
    return T("검증은 전체 %s줄 가운데 %s줄만 했습니다 - 나머지 줄은 지울 때 파일마다 같은 확인을 합니다.") % (num(total), num(done))


def _confirm(v: dict, need: int, what: str, typed: str, cols: int, color: bool, tty: bool, msg, level: int) -> list:
    cv = Canvas(screen_width(cols), color, tty)
    cv.rule(True)
    cv.row([("RMLIST", "title"), "  ", (T("지우기 확인"), "bad")], [("isilon_usage %s" % v.get("version", ""), "dim")])
    cv.rule(True)
    _job_rows(cv, v)
    cv.rule()
    lw = max(width(T("검증")), width(T("이번에 처리할 줄"))) + 2
    cv.row([(lpad(T("검증"), lw), "dim")] + _summary(v.get("dry"), "dry", False))
    cv.row([(lpad(T("이번에 처리할 줄"), lw), "dim"), (num(need), "num"), "  ", (what, "dim")])
    cv.rule()
    if level == 0:
        cv.blank()
    cv.row(["  ", ("!!", "bad"), "  ", (T("지운 파일은 되살릴 수 없습니다."), "bad")])
    notes = [part_text(v)]
    if v.get("bulk"):
        notes.append(T("이름 없이 기간만으로 찾은 스캔 경로 전체의 목록입니다 - 그 기간의 거의 모든 파일일 수 있습니다."))
    for note in notes:
        for ln in wrap(note, cv.inner - 8, 2) if note else ():
            cv.row(["      ", (ln, "warn")])
    if level <= 1:
        cv.blank()
    for ln in wrap(T("계속하려면 이번에 처리할 줄 수 %s 을(를) 입력하고 Enter 를 누르세요.") % need, cv.inner - 4, 2):
        cv.row(["  ", ln])
    cv.row(["  ", (T("취소: Esc"), "dim")])
    if level == 0:
        cv.blank()
    cv.row(["  > ", (typed, "num"), ("_", "key")])
    cv.row(["  ", (clean(msg), "warn")] if msg else "")
    cv.rule(True)
    return cv.rows


def text_lines(title: str, body, cols: int, rows: int = 40, color: bool = False, tty: bool = False) -> list:
    """글 한 쪽(결과 요약 · 기록 위치)."""
    cv = Canvas(screen_width(cols), color, tty)
    cv.rule(True)
    cv.row([("RMLIST", "title"), "  ", (title, "b")])
    cv.rule(True)
    room = max(5, rows - 6)
    lines = []
    for ln in body:
        lines.extend(wrap(clean(ln), cv.inner, 4) or [""])
    for ln in lines[:room]:
        cv.row(ln)
    cv.rule()
    cv.row(["  ", (T("아무 글쇠나 누르면 돌아갑니다"), "dim")])
    cv.rule(True)
    return cv.rows


# ---------------------------------------------------------------- 터미널

class Term(object):
    """터미널 하나 — 글쇠를 하나씩 읽고(줄 단위가 아니게), 화면을 통째로 다시 그린다."""

    def __init__(self, enc=None) -> None:
        self.fd_in = sys.stdin.fileno()
        self.fd_out = sys.stdout.fileno()
        self.enc = enc or ("utf-8" if LANG == "ko" else "ascii")
        self._saved = None
        self._on = False
        self._keys = []
        self._dec = codecs.getincrementaldecoder("utf-8")("ignore")

    def enter(self) -> None:
        import termios
        import tty
        self._saved = termios.tcgetattr(self.fd_in)
        tty.setcbreak(self.fd_in)
        self._on = True
        self._write("\x1b[?1049h\x1b[?25l\x1b[2J")

    def leave(self) -> None:
        if not self._on:
            return
        self._on = False
        try:
            self._write("\x1b[?25h\x1b[?1049l")
        except OSError:                  # 터미널이 이미 없어졌다(접속이 끊김) — 되돌릴 화면도 없다
            pass
        finally:
            import termios
            try:
                termios.tcsetattr(self.fd_in, termios.TCSADRAIN, self._saved)
            except (termios.error, OSError):
                pass

    def _write(self, s: str) -> None:
        data = s.encode(self.enc, "replace")
        while data:
            try:
                n = os.write(self.fd_out, data)
            except InterruptedError:
                continue
            data = data[n:]

    def size(self) -> tuple:
        sz = shutil.get_terminal_size((80, 24))
        return max(20, sz.columns), max(8, sz.lines)

    def draw(self, lines) -> None:
        cols, rows = self.size()
        if cols < MIN_W:
            lines = [T("터미널이 좁습니다 (가로 %d칸 이상 필요)") % MIN_W]
        body = "\x1b[K\r\n".join(lines[:rows - 1])
        self._write("\x1b[H" + body + "\x1b[K\x1b[J")

    def key(self, timeout: float = 0.25):
        """글쇠 하나(없으면 None) — 소문자 영문·숫자, 'enter' · 'esc' · 'bs'. 한글 자판 상태의 글쇠도 영문으로 본다.
        한꺼번에 들어온 글자(빠르게 친 수 · 붙여넣기)는 쌓아 두고 하나씩 내준다."""
        if not self._keys:
            try:
                r, _, _ = select.select([self.fd_in], [], [], timeout)
            except (InterruptedError, OSError):
                return None
            if not r:
                return None
            try:
                data = os.read(self.fd_in, 256)
            except (InterruptedError, OSError):
                return None
            if not data:
                return "eof"
            self._keys.extend(parse_keys(self._dec.decode(data)))
        return self._keys.pop(0) if self._keys else None


def parse_keys(s: str) -> list:
    """터미널에서 읽은 글 → 글쇠 목록. 화살표 같은 묶음(ESC [ … · ESC O …)은 버리고, ESC 하나만 온 것은 'esc'."""
    out = []
    i, n = 0, len(s)
    while i < n:
        ch = s[i]
        i += 1
        if ch == "\x1b":
            if i < n and s[i] in "[O":
                i += 1
                while i < n and not ("@" <= s[i] <= "~"):
                    i += 1
                i += 1
                continue
            out.append("esc")
        elif ch in ("\r", "\n"):
            out.append("enter")
        elif ch in ("\x7f", "\x08"):
            out.append("bs")
        elif ch == "\x03":
            out.append("ctrl-c")
        elif ch >= " ":
            out.append(JAMO.get(ch, ch.lower()))
    return out
