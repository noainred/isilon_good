#!/usr/bin/env python3
"""2.20.2 회귀 — 콘솔(rmlist) 메뉴 2번 '빠른 검증'을 앞 100,000줄에서 앞 100줄로.

사용자 요청: "콘솔에서 삭제 가능 검증을 100000에서 100개로 줄여줘".

  A  상수 · 메뉴 글(‘검증 - 앞 100개’, 값이 없을 때의 기본도 100)
  B  실제로 돌리면 앞 100줄만 확인하고 ‘정한 수만큼’으로 끝난다 — 그래도 지우기는 열리고(일부만 검증), 확인 화면이 알린다
  C  문서
"""
import os
import re
import shutil
import sys
import tempfile

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, REPO)
sys.path.insert(0, os.path.join(REPO, "tests"))

from isilon_usage import __version__                    # noqa: E402
from isilon_usage import rmlist as RM                   # noqa: E402
from isilon_usage import rmlistui as UI                 # noqa: E402
import test_regress_2_13_0 as T13                       # noqa: E402  — 같은 나무 · 내보내기 · 작업 도우미를 쓴다


def check_a_menu() -> None:
    assert RM.QUICK == 100, RM.QUICK
    UI.set_lang("ko")
    items = UI.menu_items(T13._view(quick=RM.QUICK))
    assert items[1][0] == "2" and items[1][1] == "검증 - 앞 100개", items[1]
    v = T13._view()
    v.pop("quick", None)
    assert UI.menu_items(v)[1][1] == "검증 - 앞 100개"          # 값이 없을 때의 기본도 같다
    print("A 상수 · 메뉴: ‘검증 - 앞 100개’")


def check_b_run() -> None:
    d = tempfile.mkdtemp(prefix="iu2202b_")
    try:
        lst, root, files = T13._scenario(d, "rmlist")
        assert len(files) > RM.QUICK, len(files)
        ctx = T13._ctx([lst])
        rc, eng = T13._run(ctx, "dry", RM.QUICK, restart=True)      # 메뉴 2번이 하는 그대로(start_job(ctx, "dry", QUICK, restart=True))
        rec = T13._rec(ctx, "dry")
        seen = sum(int(v or 0) for k, v in (rec.get("c") or {}).items() if k != "deleted")
        assert rc == 0 and rec["why"] == "limit" and seen == RM.QUICK, (rc, rec.get("why"), rec.get("c"))
        assert T13._left(root) == set(files)                           # 검증은 지우지 않는다
        v = RM.build_view(ctx)
        assert RM.gate(v) is None                                      # 일부만 검증해도 지우기는 열린다
        assert "100줄만" in UI.part_text(v), UI.part_text(v)
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("B 실제 실행: 앞 100줄만 확인 · ‘정한 수만큼’으로 끝남 · 지우지 않음 · 지우기는 열리고 ‘100줄만 검증’ 안내")


def check_c_docs() -> None:
    assert tuple(int(v) for v in __version__.split(".")[:3]) >= (2, 20, 2), __version__
    ch = open(os.path.join(REPO, "CHANGELOG.md"), encoding="utf-8").read()
    sec = ch.split("## [2.20.2]", 1)[1].split("\n## [", 1)[0]
    assert "100" in sec and "rmlist" in sec
    ug = open(os.path.join(REPO, "docs", "USER_GUIDE.md"), encoding="utf-8").read()
    assert "[2]  검증 - 앞 100개" in ug and "[2]  검증 - 앞 100,000개" not in ug
    assert re.search(r"2\.20\.2", open(os.path.join(REPO, "docs", "PROMPT_HISTORY.md"), encoding="utf-8").read())
    print("C 문서: CHANGELOG · 사용 설명서(메뉴 그림) · 요청 기록")


def main() -> int:
    check_a_menu()
    check_b_run()
    check_c_docs()
    print("\n2.20.2 회귀: 전부 통과")
    return 0


if __name__ == "__main__":
    sys.exit(main())
