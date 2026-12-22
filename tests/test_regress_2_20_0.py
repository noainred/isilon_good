#!/usr/bin/env python3
"""2.20.0 회귀 — 찾으면 바로 지우기.

사용자 요청: "찾으면 바로 지우는 기능 추가해줘".

설계: 스캔 도중에는 지우지 않는다(찾은 목록 조각은 단위가 버려지면 함께 버려지는 구조라, 도중에 지우면 무엇을 지웠는지 기록이
사라질 수 있다). 시작할 때 승인받고(로그인 + 스캔 경로를 그대로 적기), 찾기가 끝까지 돌면 그 목록 전체를 기존 '찾은 파일
지우기'로 곧바로 지운다 — 화면에서 사람이 하는 것과 같은 길(준비 → 센 수로 시작)이라 같은 검사 · 같은 기록을 거친다.

  A  승인 조건: 로그인 · 설정 '찾은 파일 지우기' · 경로를 그대로 · 반복 · 기간만 · 목록 없이 · 상한 형식 · 목록 폴더가 스캔 경로 안
  B  정상: 찾기만 + 바로 지우기 → 끝나자마자 찾은 파일만 모두 지움(다른 파일은 그대로) · 줄마다 결과 · 감사 기록 · 결과 표시
  C  상한을 넘으면 지우지 않고 멈춤(작업도 남기지 않음)
  D  찾은 뒤 바뀐 파일은 지우지 않는다(지우기 직전 재확인 — '달라져서 건너뜀')
  E  보통 스캔(용량 + 찾기)에서도 · 찾은 것이 없으면 '지울 것 없음'
  F  화면 · 영어 · 문서
  G  (리뷰) 다른 지우기 작업이 있으면 끝나기를 기다렸다가 이어 한다(기다리는 동안은 지우지 않는다)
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
from isilon_usage import audit as AU                    # noqa: E402
from isilon_usage import server as SV                   # noqa: E402


def _read(name, base=None) -> str:
    with open(os.path.join(base or os.path.join(REPO, "isilon_usage"), name), encoding="utf-8") as fh:
        return fh.read()


def _tree(root):
    for a in range(3):
        for b in range(3):
            dd = "%s/a%d/b%d" % (root, a, b)
            os.makedirs(dd)
            for k in range(20):
                with open("%s/f%d.%s" % (dd, k, "tmp" if k % 5 == 0 else "dat"), "wb") as fh:
                    fh.write(b"z" * (k + 1))


class _Srv:
    def __init__(self, d):
        self.httpd = SV.serve(d + "/data", host="127.0.0.1", port=0, enable_scan=True)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.base = "http://127.0.0.1:%d" % self.httpd.server_address[1]
        self.ctl = self.httpd.RequestHandlerClass.controller
        self.ctl.setup_op_password("test1234")
        self.tok = self.ctl.unlock("test1234")["token"]
        self.data = d + "/data"

    def post(self, path, body, tok=True):
        h = {"Content-Type": "application/json", "X-Requested-With": "isilon-usage"}
        if tok:
            h["X-Op-Token"] = self.tok
        req = urllib.request.Request(self.base + path, data=json.dumps(body).encode(), headers=h)
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.status, json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode() or "{}")

    def get(self, path):
        with urllib.request.urlopen(self.base + path, timeout=60) as r:
            return json.loads(r.read().decode())

    def scan_row(self, sid):
        return [s for s in self.get("/api/scans")["scans"] if s["id"] == sid][0]

    def da(self, sid):
        for r in self.get("/api/scans")["overall"]["roots"]:
            if r["scan_id"] == sid and r.get("find"):
                return r["find"].get("delete_after")
        return None

    def wait_result(self, sid, t=120):
        end = time.time() + t
        while time.time() < end:
            da = self.da(sid)
            res = (da or {}).get("result")
            if res and res["state"] != "preparing":
                if res["state"] != "started":
                    return res, None
                j = self.get("/api/find/delete/status?scan=%d" % sid)["job"]
                if j and j["state"] in ("done", "paused", "error"):
                    return res, j
            time.sleep(0.1)
        raise AssertionError("시간 초과: %s" % self.da(sid))

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def _files(root, ext):
    return sorted(os.path.join(dp, f) for dp, _dn, fn in os.walk(root) for f in fn if f.endswith(ext))


# ───────────────────────────── A ─────────────────────────────

def check_a_approval() -> None:
    d = tempfile.mkdtemp(prefix="iu2200a_")
    root = d + "/nas/proj"
    _tree(root)
    s = _Srv(d)
    try:
        body = {"path": root, "find_only": True, "find": {"patterns": ["*.tmp"]}, "delete_after": True, "delete_confirm": root,
                "delete_max": 1000}
        st, j = s.post("/api/scan/start", body, tok=False)
        assert st == 401 and j.get("reason") == "locked", (st, j)                     # A1 로그인
        st, j = s.post("/api/scan/start", body)
        assert st == 403 and "꺼져" in j["reason"], (st, j)                            # A2 설정 꺼짐
        st, j = s.post("/api/settings", {"find_delete": True})
        assert st == 200, (st, j)
        bad = [(dict(body, delete_confirm=root + "/a0"), "경로를 그대로"),          # A3 경로
               (dict(body, delete_confirm=None), "경로를 그대로"),
               (dict(body, auto_restart=True), "반복"),                                # A4
               (dict(body, find={"patterns": [], "period": {"basis": "m", "end": time.time()}}), "기간 · 크기 · 소유자만"),   # A5(2.23.0 문구)
               (dict(body, find={"patterns": ["*.tmp"], "list": False}), "목록"),      # A6
               (dict(body, delete_max=0), "상한"), (dict(body, delete_max="10"), "상한"), (dict(body, delete_max=True), "상한"),
               (dict(body, find=None), "찾을 이름")]
        for b, w in bad:
            st, j = s.post("/api/scan/start", b)
            assert st in (400, 403) and not j.get("ok") and w in j.get("reason", ""), (b, st, j)
        assert not s.get("/api/scans")["scans"]                                         # 하나도 시작하지 않았다
        # A7 목록 폴더가 스캔 경로 안이면 거부(지우기와 같은 규칙)
        s.ctl.settings["find_dir"] = root + "/a0"
        st, j = s.post("/api/scan/start", body)
        assert not j.get("ok"), (st, j)
        s.ctl.settings["find_dir"] = ""
        assert len(_files(root, ".tmp")) == 36
    finally:
        s.close()
        shutil.rmtree(d, ignore_errors=True)
    print("A 승인 조건: 로그인 · 설정 · 경로를 그대로 · 반복 · 기간만 · 목록 없이 · 상한 형식 · 목록 폴더 위치 — 모두 시작하지 않음")


# ───────────────────────────── B·C·D·E ─────────────────────────────

def check_bcde_flow() -> None:
    d = tempfile.mkdtemp(prefix="iu2200b_")
    root = d + "/nas/proj"
    _tree(root)
    s = _Srv(d)
    try:
        assert s.post("/api/settings", {"find_delete": True})[0] == 200
        dats = _files(root, ".dat")
        # B 정상
        body = {"path": root, "find_only": True, "find": {"patterns": ["*.tmp"]}, "delete_after": True, "delete_confirm": root + "/",
                "delete_max": 1000}
        st, j = s.post("/api/scan/start", body)
        assert st == 200 and j["ok"] and j["delete_after"] is True and j["find_only"] is True, (st, j)
        sid = j["scan_id"]
        res, job = s.wait_result(sid)
        assert res["state"] == "started" and res["count"] == 36 and job["state"] == "done" and job["deleted"] == 36, (res, job)
        assert _files(root, ".tmp") == [] and _files(root, ".dat") == dats                # 찾은 것만 지웠다
        assert s.scan_row(sid)["status"] == "found"
        rows = s.get("/api/find/list?scan=%d&limit=500" % sid)["rows"]
        assert len(rows) == 36 and all(r["del"] == 1 for r in rows), rows[:2]            # 줄마다 '지움'
        ev = AU.tail(s.data, 300)
        acts = [e.get("action") for e in ev]
        assert "find_delete_auto" in acts and "find_delete_prepare" in acts and "find_delete_start" in acts, acts[-8:]
        auto = [e for e in ev if e.get("action") == "find_delete_auto"][-1]
        assert auto.get("ok") is True and str(auto.get("ip", "")).startswith("auto("), auto
        # C 상한을 넘으면 지우지 않는다
        _tree(d + "/nas/q")
        st, j = s.post("/api/scan/start", {"path": d + "/nas/q", "find_only": True, "find": {"patterns": ["*.tmp"]},
                                           "delete_after": True, "delete_confirm": d + "/nas/q", "delete_max": 10})
        sid2 = j["scan_id"]
        res2, _ = s.wait_result(sid2)
        assert res2["state"] == "refused" and "상한(10개)" in res2["reason"] and "36개" in res2["reason"], res2
        assert len(_files(d + "/nas/q", ".tmp")) == 36
        st2 = s.get("/api/find/delete/status?scan=%d" % sid2)
        assert st2["job"] is None or st2["job"]["state"] in ("cancelled",), st2["job"]          # 남은 작업 없음
        # D 찾은 뒤 바뀐 파일은 지우지 않는다 — 지우기 시작 직전에 파일 하나를 바꿔 놓는다
        _tree(d + "/nas/r")
        victim = sorted(_files(d + "/nas/r", ".tmp"))[0]
        real_op = s.ctl.find_delete_op

        def op(o, b, ip=""):
            if o == "start":
                with open(victim, "ab") as fh:
                    fh.write(b"changed")
            return real_op(o, b, ip)
        s.ctl.find_delete_op = op
        try:
            st, j = s.post("/api/scan/start", {"path": d + "/nas/r", "find_only": True, "find": {"patterns": ["*.tmp"]},
                                               "delete_after": True, "delete_confirm": d + "/nas/r", "delete_max": 1000})
            res3, job3 = s.wait_result(j["scan_id"])
        finally:
            s.ctl.find_delete_op = real_op
        assert res3["state"] == "started" and job3["deleted"] == 35 and job3.get("changed") == 1, (res3, job3)
        assert _files(d + "/nas/r", ".tmp") == [victim]
        # E 보통 스캔(용량 + 찾기)에서도 · 찾은 것이 없으면 '지울 것 없음'
        _tree(d + "/nas/s")
        st, j = s.post("/api/scan/start", {"path": d + "/nas/s", "engine": "pscan", "find": {"patterns": ["*.tmp"]},
                                           "delete_after": True, "delete_confirm": d + "/nas/s", "delete_max": 1000})
        res4, job4 = s.wait_result(j["scan_id"])
        assert s.scan_row(j["scan_id"])["status"] == "done" and res4["state"] == "started" and job4["deleted"] == 36
        st, j = s.post("/api/scan/start", {"path": d + "/nas/s", "find_only": True, "find": {"patterns": ["*.nothing"]},
                                           "delete_after": True, "delete_confirm": d + "/nas/s", "delete_max": 1000})
        res5, _ = s.wait_result(j["scan_id"])
        assert res5["state"] == "nothing", res5
        # G (리뷰) 다른 지우기 작업이 있으면 포기하지 않고 끝나기를 기다렸다가 이어 한다 — C 의 목록으로 사람이 준비만 해 둔 작업
        st, j = s.post("/api/find/delete/prepare", {"scan_id": sid2, "path": d + "/nas/q"})
        assert st == 200 and j["ok"], (st, j)
        end = time.time() + 30
        while time.time() < end and (s.get("/api/find/delete/status?scan=%d" % sid2)["job"] or {}).get("state") != "ready":
            time.sleep(0.05)
        manual = s.get("/api/find/delete/status?scan=%d" % sid2)["job"]
        _tree(d + "/nas/t")
        st, j = s.post("/api/scan/start", {"path": d + "/nas/t", "find_only": True, "find": {"patterns": ["*.tmp"]},
                                           "delete_after": True, "delete_confirm": d + "/nas/t", "delete_max": 1000})
        sid6 = j["scan_id"]
        end = time.time() + 60
        waiting = None
        while time.time() < end:
            r6 = (s.da(sid6) or {}).get("result") or {}
            if r6.get("state") == "preparing" and "기다리는" in (r6.get("reason") or ""):
                waiting = r6
                break
            time.sleep(0.1)
        assert waiting and ("#%d" % sid2) in waiting["reason"], (waiting, s.da(sid6))
        assert len(_files(d + "/nas/t", ".tmp")) == 36                        # 기다리는 동안은 지우지 않는다
        st, j = s.post("/api/find/delete/cancel", {"scan_id": sid2, "job": manual["id"]})
        assert st == 200 and j["ok"], (st, j)
        res6, job6 = s.wait_result(sid6)
        assert res6["state"] == "started" and job6["deleted"] == 36 and _files(d + "/nas/t", ".tmp") == [], (res6, job6)
        assert len(_files(d + "/nas/q", ".tmp")) == 36                        # 사람이 그만둔 쪽은 그대로
    finally:
        s.close()
        shutil.rmtree(d, ignore_errors=True)
    print("B 정상: 끝나자마자 찾은 36개만 지움 · 줄마다 결과 · 감사 기록 · C 상한을 넘으면 지우지 않음 · "
          "D 찾은 뒤 바뀐 파일은 남김(35개 지움 · 1개 달라져서 건너뜀) · E 보통 스캔에서도 · 찾은 것 없으면 지울 것 없음 · "
          "G 다른 지우기 작업이 끝나기를 기다렸다가 이어 함")


# ───────────────────────────── F ─────────────────────────────

def check_f_screen_docs() -> None:
    h = _read("dashboard.html")
    assert 'id="findDeleteNow"' in h and 'id="findDeleteMax"' in h
    assert "delete_after: _dn, delete_confirm: _dn ? _delConfirm : undefined," in h
    assert "승인하려면 스캔 경로를 그대로 적으세요" in h and '"▶ 찾고 바로 지우기 시작"' in h
    assert "function _delAfterHtml(da, running)" in h and "${_delAfterHtml(f.delete_after, s.running)}" in h
    assert '$("optAutotune").checked && !findOnlyOn() && !deleteNowOn();' in h          # (리뷰) 자동 추천 길은 지우기를 넘기지 않는다
    en = _read("i18n_en.js")
    for k in ("찾으면 바로 지우기", "▶ 찾고 바로 지우기 시작", "지울 수의 상한(꼭 적기)"):
        assert '"%s":' % k in en, k
    srv = _read("server.py")
    assert '_prot = path in OP_PROTECTED_POSTS or (path == "/api/scan/start" and _truthy(body.get("delete_after")))' in srv
    assert 'self.find_delete_prepare({"scan_id": scan_id, "path": root}, ip)' in srv            # 사람과 같은 길
    assert 'self.find_delete_op("start", {"scan_id": scan_id, "job": jid, "count": cnt}, ip)' in srv
    assert tuple(int(v) for v in __version__.split(".")[:2]) >= (2, 20), __version__
    ch = _read("CHANGELOG.md", REPO)
    sec = ch.split("## [2.20.0]", 1)[1].split("\n## [", 1)[0]
    for w in ("찾으면 바로 지우기", "스캔 도중에는 지우지 않", "승인", "상한", "달라져서"):
        assert w in sec, w
    assert "찾으면 바로 지우기" in _read("docs/USER_GUIDE.md", REPO) and "찾으면 바로 지우기" in _read("README.md", REPO)
    assert re.search(r"2\.20\.0", _read("docs/PROMPT_HISTORY.md", REPO))
    print("F 화면 · 영어 · 서버(사람과 같은 지우기 길) · 문서")


def main() -> int:
    check_f_screen_docs()
    check_a_approval()
    check_bcde_flow()
    print("\n2.20.0 회귀: 전부 통과")
    return 0


if __name__ == "__main__":
    sys.exit(main())
