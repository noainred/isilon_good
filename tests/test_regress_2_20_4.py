#!/usr/bin/env python3
"""2.20.4 회귀 — 지정 경로(mount_bases) 밖도 확인창 없이 탐색 · 스캔.

사용자 요청(2.20.3 에 이어): "확인창도 없애기" — 2.20.3 은 비밀번호를 없앴지만 밖을 고르면 ‘지정한 경로를
벗어났습니다’ 확인창이 한 번 떴다(서버가 outside_base 를 주고 화면이 confirm 으로 다시 요청).

  A  비밀번호가 설정된 서버에서 로그인 없이, 확인 인자 없이: 밖 탐색 · 루트(/) 탐색 · 기본 경로에서 ‘위로’(묶지 않음)
     · 밖 스캔(끝까지) · 디렉터리가 아니면 여전히 거부 · 설정은 여전히 로그인 · outside_base 신호는 어디에도 없음
  B  화면: 확인창 · 다시 요청 코드가 없음 · 설정 라벨 ‘기본 경로’ · 영어
  C  문서: --mount-base 를 ‘스캔 제한’이라 하던 설명을 ‘기본 경로’로
"""
import json
import os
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
    d = tempfile.mkdtemp(prefix="iu2204a_")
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
    q = urllib.request.quote
    try:
        st, j = get("/api/browse")                                                         # 기본 경로 = 지정 경로
        assert st == 200 and j["ok"] and j["path"] == base, (st, j)
        assert j["parent"] == os.path.dirname(base), j                                      # ‘위로’를 묶지 않음
        st, j = get("/api/browse?path=" + q(other))                                       # 확인 인자 없이 밖
        assert st == 200 and j["ok"] and j["path"] == other and [x["name"] for x in j["dirs"]] == ["y"], (st, j)
        st, j = get("/api/browse?path=" + q("/"))                                         # 루트까지
        assert st == 200 and j["ok"] and j["path"] == "/", (st, j)
        assert ctl.scan_path_check(other) == (True, None)                                  # 단일 소스(스캔 · 오토튜닝 · 제외 폴더)
        st, j = post("/api/scan/start", {"path": other})                                  # 확인 인자 없이 밖 스캔
        assert st == 200 and j["ok"], (st, j)
        sid = j["scan_id"]
        end = time.time() + 120
        while time.time() < end:
            sc = get("/api/scans")[1]
            if sid not in sc["running"] and [s for s in sc["scans"] if s["id"] == sid][0]["status"] not in ("discovering", "sizing"):
                break
            time.sleep(0.1)
        row = [s for s in get("/api/scans")[1]["scans"] if s["id"] == sid][0]
        assert row["status"] == "done" and row["total_files"] == 1 and row["root_path"] == other, row
        st, j = post("/api/scan/start", {"path": other + "/no-such"})                     # 거부는 디렉터리가 아닐 때뿐
        assert not j.get("ok") and "디렉터리" in j.get("reason", ""), (st, j)
        assert post("/api/settings", {"top_n": 9})[0] == 401                               # 설정은 여전히 로그인
    finally:
        httpd.shutdown()
        httpd.server_close()
        shutil.rmtree(d, ignore_errors=True)
    srv = _read("isilon_usage/server.py")
    code = "\n".join(ln for ln in srv.splitlines() if not ln.lstrip().startswith("#"))
    assert '"reason": "outside_base"' not in code and "'reason': 'outside_base'" not in code
    print("A 로그인 · 확인 없이: 밖 탐색 · 루트 탐색 · ‘위로’ 묶지 않음 · 밖 스캔 끝까지 · 디렉터리가 아니면 거부 · 설정은 로그인")


def check_b_dashboard() -> None:
    h = _read("isilon_usage/dashboard.html")
    for gone in ("outside_base", "confirmOutside", "_browseOutsideOK", "confirm_outside", "지정한 경로(",
                 "취소됨 — 지정 경로 밖", "지정 경로 밖이라 탐색을 취소했습니다", 'p.set("confirm", "1")'):
        assert gone not in h, gone
    assert "async function doBrowse(path) {" in h
    assert "const j = await reqScanStart(path);" in h and "const j = await reqAutotune(path);" in h
    assert "JSON.stringify({path: path, exclude: rules, excluded_folder: true})" in h
    lab = "기본 경로(mount_bases) — 폴더 탐색기가 처음 여는 곳, 한 줄에 하나(스캔은 그 밖도 됩니다)"
    assert lab in h and "웹에서 스캔 허용 경로(mount_bases)" not in h
    assert '"' + lab + '":' in _read("isilon_usage/i18n_en.js")
    print("B 화면: 확인창 · 다시 요청 없음 · 설정 라벨 ‘기본 경로’ · 영어")


def check_c_docs() -> None:
    assert tuple(int(v) for v in __version__.split(".")[:3]) >= (2, 20, 4), __version__
    sec = _read("CHANGELOG.md").split("## [2.20.4]", 1)[1].split("\n## [", 1)[0]
    assert "확인창" in sec and "outside_base" in sec
    assert "**비밀번호 · 확인창 없이**" in _read("docs/USER_GUIDE.md")
    assert "로그인 · 확인창 없이" in _read("SECURITY.md") and "확인창 한 번" not in _read("SECURITY.md")
    for name, stale in (("README.md", "스캔 가능한 경로를 제한"), ("README.md", "스캔 가능한 경로를 마운트 지점으로 제한"),
                        ("docs/GETTING_STARTED.md", "이 안으로 제한"), ("docs/INSTALL.md", "스캔 가능 경로 제한"),
                        ("docs/INSTALL.md", "안전 제한"), ("docs/DOCKER.md", "스캔 허용 범위를 그 경로로 제한"),
                        ("docs/SERVICE.md", "(스캔 허용 경로)"), ("docs/USER_GUIDE.md", "로 경로를 제한**하세요")):
        assert stale not in _read(name), (name, stale)
    assert "2.20.4" in _read("docs/PROMPT_HISTORY.md")
    print("C 문서: CHANGELOG · 사용 설명서 · SECURITY · README · 시작 · 설치 · 도커 · 서비스(‘제한’ → ‘기본 경로’) · 요청 기록")


def main() -> int:
    check_a_server()
    check_b_dashboard()
    check_c_docs()
    print("\n2.20.4 회귀: 전부 통과")
    return 0


if __name__ == "__main__":
    sys.exit(main())
