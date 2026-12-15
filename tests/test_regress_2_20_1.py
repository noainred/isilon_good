#!/usr/bin/env python3
"""2.20.1 회귀 — '찾으면 바로 지우기'의 지울 수의 상한을 꼭 적는다.

사용자 결정(2.20.0 리뷰의 정책 의견에 답함 — "응 적어줘"): 승인이 '스캔 경로 적기' 하나라, 위쪽 경로 · 넓은 이름이면 미리 보지
않고 많이 지울 수 있었다. 이제 상한을 적지 않으면 시작하지 않고, 찾은 수가 상한을 넘으면 지우지 않고 멈춘다(2.20.0 그대로).

  A  서버: 상한 없이 → 거부(400) · 아무것도 시작하지 않음 · 상한이 있으면 그대로 지움
  B  화면 · 영어 · 문서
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


def _read(name, base=None) -> str:
    with open(os.path.join(base or os.path.join(REPO, "isilon_usage"), name), encoding="utf-8") as fh:
        return fh.read()


def check_a_server() -> None:
    d = tempfile.mkdtemp(prefix="iu2201a_")
    root = d + "/nas/proj"
    for a in range(2):
        dd = "%s/a%d" % (root, a)
        os.makedirs(dd)
        for k in range(10):
            with open("%s/f%d.%s" % (dd, k, "tmp" if k % 2 else "dat"), "wb") as fh:
                fh.write(b"x" * (k + 1))
    httpd = SV.serve(d + "/data", host="127.0.0.1", port=0, enable_scan=True)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = "http://127.0.0.1:%d" % httpd.server_address[1]
    ctl = httpd.RequestHandlerClass.controller
    ctl.setup_op_password("test1234")
    tok = ctl.unlock("test1234")["token"]

    def post(path, body):
        h = {"Content-Type": "application/json", "X-Requested-With": "isilon-usage", "X-Op-Token": tok}
        req = urllib.request.Request(base + path, data=json.dumps(body).encode(), headers=h)
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.status, json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode() or "{}")

    def get(path):
        with urllib.request.urlopen(base + path, timeout=60) as r:
            return json.loads(r.read().decode())

    def tmps():
        return sum(1 for dp, _dn, fn in os.walk(root) for f in fn if f.endswith(".tmp"))
    try:
        assert post("/api/settings", {"find_delete": True})[0] == 200
        body = {"path": root, "find_only": True, "find": {"patterns": ["*.tmp"]}, "delete_after": True, "delete_confirm": root}
        for b in (body, dict(body, delete_max=None)):
            st, j = post("/api/scan/start", b)
            assert st == 400 and not j.get("ok") and "상한을 적어야" in j["reason"], (st, j)
        assert not get("/api/scans")["scans"] and tmps() == 10            # 아무것도 시작하지 않았다
        st, j = post("/api/scan/start", dict(body, delete_max=10))
        assert st == 200 and j["ok"], (st, j)
        sid = j["scan_id"]
        end = time.time() + 120
        job = None
        while time.time() < end:
            job = get("/api/find/delete/status?scan=%d" % sid)["job"]
            if job and job["state"] in ("done", "paused", "error"):
                break
            time.sleep(0.1)
        assert job and job["state"] == "done" and job["deleted"] == 10 and tmps() == 0, job
    finally:
        httpd.shutdown()
        httpd.server_close()
        shutil.rmtree(d, ignore_errors=True)
    print("A 서버: 상한 없이 시작하면 거부(아무것도 시작하지 않음) · 상한을 적으면 그대로 지움")


def check_b_screen_docs() -> None:
    h = _read("dashboard.html")
    assert "<span>지울 수의 상한(꼭 적기)</span>" in h and 'placeholder="예: 10000"' in h
    assert 'if (deleteNowMax() == null) return "지울 수의 상한을 적어 주세요' in h
    assert "(상한 없음)" not in h and "비우면 상한 없음" not in h
    en = _read("i18n_en.js")
    assert '"지울 수의 상한(꼭 적기)":' in en and '"예: 10000":' in en and "비우면 상한 없음" not in en
    srv = _read("server.py")
    assert 'return "지울 수의 상한을 적어야 합니다' in srv
    assert tuple(int(v) for v in __version__.split(".")[:3]) >= (2, 20, 1), __version__
    ch = _read("CHANGELOG.md", REPO)
    sec = ch.split("## [2.20.1]", 1)[1].split("\n## [", 1)[0]
    assert "상한" in sec and "꼭" in sec
    ug = _read("docs/USER_GUIDE.md", REPO)
    assert "지울 수의 상한**(꼭 적기" in ug
    assert re.search(r"2\.20\.1", _read("docs/PROMPT_HISTORY.md", REPO))
    print("B 화면 · 영어 · 문서: 상한 칸 ‘꼭 적기’ · 비우면 시작 전에 막음 · ‘상한 없음’ 문구가 남지 않음")


def main() -> int:
    check_b_screen_docs()
    check_a_server()
    print("\n2.20.1 회귀: 전부 통과")
    return 0


if __name__ == "__main__":
    sys.exit(main())
