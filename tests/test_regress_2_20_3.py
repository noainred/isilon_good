#!/usr/bin/env python3
"""2.20.3 회귀 — 지정 경로(mount_bases) 밖도 비밀번호 없이 탐색 · 스캔.

사용자 요청: "검색할때 /mnt/hadoop 이외의 디렉터리로 경로를 변경하면 관리자 비밀번호를 넣게 되어 있는데, 비밀번호 넣는 창이
없어, 검색 경로를 기본 경로는 /mnt/hadoop 으로 유지하고, 다른 경로를 검색하는 경우도 비밀번호 입력하지 않고 자유롭게".

원인: 지정 경로 밖 탐색(GET /api/browse?confirm=1)은 비밀번호가 있으면 401 을 돌려줬는데, 화면은 POST 의 401 에만 로그인
창을 띄워 '탐색 실패: 작업 비밀번호가 필요합니다'만 보였다(창이 없음).

  A  비밀번호가 설정된 서버에서 로그인 없이: 밖 탐색(확인 뒤) · 밖 스캔(확인 뒤) 모두 된다 · 확인 전에는 여전히
     '지정 경로 밖'(확인창 신호) · 기본 경로는 지정 경로 · 지우기 · 설정은 여전히 로그인
  B  문서
"""
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, REPO)

from isilon_usage import __version__                    # noqa: E402
from isilon_usage import server as SV                   # noqa: E402


def _read(name) -> str:
    with open(os.path.join(REPO, name), encoding="utf-8") as fh:
        return fh.read()


def check_a_server() -> None:
    d = tempfile.mkdtemp(prefix="iu2203a_")
    base = d + "/mnt/hadoop"
    other = d + "/other/data"
    for p in (base + "/x", other + "/y"):
        os.makedirs(p)
        with open(p + "/f.tmp", "w") as fh:
            fh.write("1")
    httpd = SV.serve(d + "/data", host="127.0.0.1", port=0, enable_scan=True,
                     initial_settings={"mount_bases": [base]})
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    url = "http://127.0.0.1:%d" % httpd.server_address[1]
    ctl = httpd.RequestHandlerClass.controller
    ctl.setup_op_password("test1234")                                 # 비밀번호가 있는 서버(엣지의 보통 상태)
    assert ctl.op_required()

    def get(path):
        req = urllib.request.Request(url + path, headers={"X-Requested-With": "isilon-usage"})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.status, json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode() or "{}")

    def post(path, body):
        h = {"Content-Type": "application/json", "X-Requested-With": "isilon-usage"}       # 로그인 토큰 없음
        req = urllib.request.Request(url + path, data=json.dumps(body).encode(), headers=h)
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.status, json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode() or "{}")
    try:
        st, j = get("/api/browse")                                                         # 기본 경로 = 지정 경로
        assert st == 200 and j["ok"] and j["path"] == base, (st, j)
        st, j = get("/api/browse?path=" + urllib.request.quote(other))                    # 확인 전 — 확인창 신호
        assert j.get("reason") == "outside_base" and not j.get("ok"), (st, j)
        st, j = get("/api/browse?path=" + urllib.request.quote(other) + "&confirm=1")     # 확인 뒤 — 로그인 없이
        assert st == 200 and j["ok"] and j["path"] == other and any(x["name"] == "y" for x in j["dirs"]), (st, j)
        st, j = post("/api/scan/start", {"path": other})                                  # 확인 전 — 확인창 신호
        assert j.get("reason") == "outside_base", (st, j)
        st, j = post("/api/scan/start", {"path": other, "confirm_outside": True})         # 확인 뒤 — 로그인 없이 스캔
        assert st == 200 and j["ok"], (st, j)
        sid = j["scan_id"]
        end = time.time() + 120
        while time.time() < end:
            sc = get("/api/scans")[1]
            if sid not in sc["running"] and [s for s in sc["scans"] if s["id"] == sid][0]["status"] not in ("discovering", "sizing"):
                break
            time.sleep(0.1)
        row = [s for s in get("/api/scans")[1]["scans"] if s["id"] == sid][0]
        assert row["status"] == "done" and row["total_files"] == 1, row
        # 그대로 로그인이 필요한 것 — 설정 · 지우기 · 찾으면 바로 지우기
        assert post("/api/settings", {"find_delete": True})[0] == 401
        assert post("/api/find/delete/prepare", {"scan_id": sid, "path": other})[0] == 401
        assert post("/api/scan/start", {"path": other, "confirm_outside": True, "find": {"patterns": ["*.tmp"]},
                                        "delete_after": True, "delete_confirm": other, "delete_max": 10})[0] == 401
        assert os.path.exists(other + "/y/f.tmp")
    finally:
        httpd.shutdown()
        httpd.server_close()
        shutil.rmtree(d, ignore_errors=True)
    print("A 비밀번호가 있는 서버에서 로그인 없이: 밖 탐색 · 밖 스캔 됨(확인 한 번) · 기본 경로는 지정 경로 · 설정 · 지우기는 여전히 로그인")


def check_b_docs() -> None:
    assert tuple(int(v) for v in __version__.split(".")[:3]) >= (2, 20, 3), __version__
    srv = _read("isilon_usage/server.py")
    assert "작업 비밀번호가 필요합니다(지정 경로 밖 탐색)" not in srv and "지정 경로 밖을 스캔하려면 비밀번호로" not in srv
    sec = _read("CHANGELOG.md").split("## [2.20.3]", 1)[1].split("\n## [", 1)[0]
    assert "비밀번호" in sec and "GET" in sec
    assert "로그인 없이" in _read("SECURITY.md") and "**비밀번호 없이** 다른 경로도" in _read("docs/USER_GUIDE.md")
    assert re.search(r"2\.20\.3", _read("docs/PROMPT_HISTORY.md"))
    print("B 문서: CHANGELOG(원인) · SECURITY · 사용 설명서 · 요청 기록")


def main() -> int:
    check_a_server()
    check_b_docs()
    print("\n2.20.3 회귀: 전부 통과")
    return 0


if __name__ == "__main__":
    sys.exit(main())
