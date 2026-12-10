"""2.3.0 회귀 테스트 — 중앙 포탈 ‘파일 찾기 종합’(사용자 요청: "중앙 포탈에서 전체 법인의 파일 찾는 상태를 종합해서 보는 기능",
"전체 포탈에는 전체 법인에서 찾기 적용 같이 보여줘").

  A. 끝에서 끝: 실제 엣지 서버에서 이름 찾기 스캔 → 지우기 준비·실행 → 엣지 overall(화면·복제 meta 같은 값)에 지운 수·
     지금 작업이 실리고, 포탈이 그 엣지를 폴링해 법인별 상태·합계·이름별 합계를 만든다. 목록 위치·작업 범위 경로는
     포탈로 가지 않는다. 포탈 HTTP(/api/portal/find · /find/export)도 확인.
  B. 포탈 입력 검사: 엣지가 보낸 찾기 요약·지우기 작업의 이상한 값(문자열·음수·NaN·bool·너무 긴 목록·모르는 상태)이
     종합을 깨지 않는다.
  C. 종합 규칙: 상태 판정(찾는 중·지우기·끝남·멈춤·찾기 안 함·연결 끊김·꺼짐·응답 없음), 연결 끊긴 법인은 마지막 값을
     합계에 넣고 표시, 같은 엣지를 두 번 등록하면 한 번만, 이전 버전 엣지(지운 수 없음)는 ‘모름’, 이름별 합계는 조건
     (대소문자·포함)이 다르면 따로, 엣지 시계 보정, 노드 하나의 이상 값이 전체를 멈추지 않음, CSV(수식 주입 방지·BOM).
  D. 화면·설정·문서: 메뉴·화면 목록 단일 소스(P_VIEWS·NAV_VIEWS), 숨김 설정, 버전·CHANGELOG·안내서.
  E. 리뷰(sonnet 2개)에서 나와 고친 것: 찾는 중 경로의 지운 수, 엉뚱한 시각에도 CSV, 지운 수 세기 중복·캐시, 키보드·포커스.
직접 실행: python3 tests/test_regress_2_3_0.py
"""

import io
import json
import os
import re
import shutil
import sys
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.request

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
HERE = os.path.join(REPO, "isilon_usage")

from isilon_usage import server as SV, portal as P, __version__  # noqa: E402


def _read(name, base=HERE):
    with open(os.path.join(base, name), encoding="utf-8") as fh:
        return fh.read()


def _mk(p, size=3):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "wb") as fh:
        fh.write(b"x" * size)


def _tree(root):
    """teamA/B/C × 4 폴더 × (*.tmp 6개 + !Readme.txt + keep.dat) — *.tmp 72개, !Readme.txt 12개."""
    for t in ("teamA", "teamB", "teamC"):
        for s in range(4):
            d = "%s/%s/sub%d" % (root, t, s)
            for i in range(6):
                _mk("%s/f%d.tmp" % (d, i), 4)
            _mk(d + "/!Readme.txt", 7)
            _mk(d + "/keep.dat", 9)


def check_a_end_to_end() -> None:
    d = tempfile.mkdtemp(prefix="iu230a_")
    root = d + "/mnt/nas01/projects"
    _tree(root)
    httpd = SV.serve(os.path.join(d, "edge"), host="127.0.0.1", port=0, enable_scan=True)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = "http://127.0.0.1:%d" % httpd.server_address[1]
    ctl = httpd.RequestHandlerClass.controller
    hdr = {"Content-Type": "application/json", "X-Requested-With": "isilon-usage"}
    phttpd = None

    def post(path, body, tok=None):
        h = dict(hdr)
        if tok:
            h["X-Op-Token"] = tok
        req = urllib.request.Request(base + path, data=json.dumps(body).encode(), headers=h)
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.status, json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode() or "{}")

    def get(path):
        with urllib.request.urlopen(base + path, timeout=30) as r:
            return json.loads(r.read().decode())

    def meta():
        with urllib.request.urlopen(base + "/api/dbexport?since=%d" % P.FAR_FUTURE, timeout=30) as r:
            tf = tarfile.open(fileobj=io.BytesIO(r.read()), mode="r:gz")
            return json.loads(tf.extractfile("meta.json").read().decode())

    def wait(fn, t=60):
        end = time.time() + t
        while time.time() < end:
            v = fn()
            if v:
                return v
            time.sleep(0.05)
        raise AssertionError("시간 초과")

    try:
        st, j = post("/api/scan/start", {"path": root, "engine": "pscan",
                                         "find": {"patterns": ["*.tmp", "!Readme.txt"]}})
        assert st == 200 and j["ok"], j
        sid = j["scan_id"]
        wait(lambda: (lambda sc: [s for s in sc["scans"] if s["id"] == sid and s["status"] == "done"]
                      and sid not in sc["running"])(get("/api/scans")))
        ov = get("/api/scans")["overall"]
        fi = ov["roots"][0]["find"]
        assert fi["total"] == 84 and fi["n"] == [72, 12] and fi["deleted"] == 0, fi       # 아직 지운 것 없음 → 0
        assert ov["find_delete"] is None, ov["find_delete"]
        # 지우기 준비(‘먼저 10개만’) → 확인 기다림 — 화면과 복제 meta 가 같은 값
        ctl.setup_op_password("test1234")
        tok = ctl.unlock("test1234")["token"]
        st, j = post("/api/settings", {"find_delete": True}, tok)
        assert st == 200, (st, j)
        st, j = post("/api/find/delete/prepare", {"scan_id": sid, "path": root + "/teamA", "limit": 10}, tok)
        assert st == 200 and j["ok"], (st, j)
        job = j["job"]["id"]
        wait(lambda: get("/api/find/delete/status?scan=%d" % sid)["job"]["state"] == "ready")
        for src in (get("/api/scans")["overall"], meta()["overall"]):
            fd = src["find_delete"]
            assert fd["state"] == "ready" and fd["count"] == 10 and fd["scan_id"] == sid and fd["root_path"] == root, fd
            assert not ({"path", "picks", "root_id", "pattern", "id"} & set(fd)), sorted(fd)   # 작업 범위 경로는 안 보낸다
        # 포탈이 이 엣지를 폴링 → ‘지우기’(확인 기다림)
        pd = tempfile.mkdtemp(prefix="iu230p_")
        try:
            pc = P.PortalController(pd)
            assert pc.upsert_node({"id": "법인A", "url": base, "region": "아시아"})["ok"]
            assert pc._poll_one("법인A") is True
            c = pc._cache["법인A"]
            assert "dir" not in c["overall"]["roots"][0]["find"], c["overall"]["roots"][0]["find"]   # 목록 위치는 버린다
            fo = pc.find_overview()
            r = fo["nodes"][0]
            assert r["state"] == "deleting" and r["find_delete"]["state"] == "ready" and r["find_delete"]["count"] == 10, r
            assert r["found"] == 84 and r["files"] == 84 + 12 and r["deleted"] == 0 and not r["stale"], r
            # 시작 → 끝 → 지운 수 10
            st, j = post("/api/find/delete/start", {"scan_id": sid, "job": job, "count": 10}, tok)
            assert st == 200 and j["ok"], (st, j)
            wait(lambda: get("/api/find/delete/status?scan=%d" % sid)["job"]["state"] == "done")
            ov = get("/api/scans")["overall"]
            assert ov["find_delete"] is None and ov["roots"][0]["find"]["deleted"] == 10, ov["roots"][0]["find"]
            assert pc._poll_one("법인A") is True
            fo = pc.find_overview()
            r = fo["nodes"][0]
            assert r["state"] == "done" and r["deleted"] == 10 and r["find_delete"] is None, r
            t = fo["totals"]
            assert (t["nodes"], t["found"], t["deleted"], t["found_nodes"], t["states"]["done"]) == (1, 84, 10, 1, 1), t
            pats = {x["pattern"]: x for x in fo["patterns"]}
            assert pats["*.tmp"]["total"] == 72 and pats["*.tmp"]["nodes"] == 1 and pats["*.tmp"]["top"] == "법인A", pats
            assert pats["!Readme.txt"]["total"] == 12, pats
            print("[A1~A5] OK  엣지 찾기 요약에 지운 수·지금 작업(화면=복제 meta) · 포탈 폴링→지우기/끝남·합계·이름별 · 목록 위치 미전송")
            # 연결이 끊기면 마지막 값을 합계에 넣고 표시
            pc.upsert_node({"id": "법인A", "url": "http://127.0.0.1:1", "region": "아시아"})
            assert pc._poll_one("법인A") is False
            r = pc.find_overview()["nodes"][0]
            assert r["state"] == "offline" and r["stale"] and r["found"] == 84 and r["deleted"] == 10, r
            print("[A6] OK  연결이 끊긴 법인은 마지막 값(표시)")
        finally:
            shutil.rmtree(pd, ignore_errors=True)
        # 포탈 HTTP — 화면이 읽는 주소와 CSV
        pd2 = tempfile.mkdtemp(prefix="iu230h_")
        try:
            phttpd = P.serve_portal(os.path.join(pd2, "data"), host="127.0.0.1", port=0)
            threading.Thread(target=phttpd.serve_forever, daemon=True).start()
            pbase = "http://127.0.0.1:%d" % phttpd.server_address[1]
            ppc = phttpd.controller
            assert ppc.upsert_node({"id": "법인A", "url": base, "region": "아시아"})["ok"]
            assert ppc._poll_one("법인A") is True
            with urllib.request.urlopen(pbase + "/api/portal/find", timeout=10) as rr:
                jj = json.loads(rr.read().decode())
            assert jj["ok"] and jj["totals"]["found"] == 84 and jj["nodes"][0]["id"] == "법인A", jj["totals"]
            with urllib.request.urlopen(pbase + "/api/portal/find/export", timeout=10) as rr:
                ct, cd, raw = rr.headers.get("Content-Type"), rr.headers.get("Content-Disposition"), rr.read()
            assert ct.startswith("text/csv") and "find_summary.csv" in cd, (ct, cd)
            txt = raw.decode("utf-8")
            assert txt.startswith("﻿법인,지역,상태"), txt[:40]
            line = txt.splitlines()[1]
            assert line.startswith("법인A,아시아,끝남,") and ",84," in line and ",10," in line, line
            print("[A7] OK  포탈 HTTP /api/portal/find · /find/export(CSV·BOM)")
        finally:
            if phttpd is not None:
                phttpd.shutdown()
                phttpd.server_close()
                phttpd.controller.stop()
            shutil.rmtree(pd2, ignore_errors=True)
    finally:
        httpd.shutdown()
        httpd.server_close()
        try:
            ctl.shutdown()
        except Exception:  # noqa: BLE001
            pass
        shutil.rmtree(d, ignore_errors=True)


def check_b_sanitize() -> None:
    S = P._sanitize_overall
    nan = float("nan")
    ov = S({"roots": [
        {"root_path": "/a", "status": "done", "find": "x"},                                   # dict 아님 → None
        {"root_path": "/b", "status": "done", "find": {"patterns": []}},                       # 이름 없음 → None
        {"root_path": "/c", "status": "done", "find": {
            "patterns": ["p%d" % i for i in range(100)] + ["z" * 999],                         # 64개·256자까지
            "n": [5, "7", -3, nan, True, None, 2.5] + [1] * 200, "total": 10 ** 18,
            "bytes": -1, "lost": "x", "deleted": True, "dir": "/srv/found/0001", "err": 123,
            "case": "no", "mode": "regex", "ok": 0, "complete": "yes"}},
        {"root_path": "/d", "status": "done", "find": {"patterns": ["a", "b"], "n": [3], "deleted": "4",
                                                       "err": "e" * 999}},
    ], "find_delete": {"state": "running", "count": "100", "done": -5, "deleted": nan, "rate": float("inf"),
                       "eta": 1.5, "root_path": ["x"], "scan_id": True, "path": "/secret/path"}})
    r = ov["roots"]
    assert r[0]["find"] is None and r[1]["find"] is None, r[:2]
    f = r[2]["find"]
    assert len(f["patterns"]) == 64 and len(f["n"]) == 64 and "dir" not in f, (len(f["patterns"]), f.keys())
    assert f["n"][:7] == [5, 7, 0, 0, 0, 0, 0] and f["total"] == sum(f["n"]), f["n"][:8]    # total 은 n 으로 다시 셈
    assert f["bytes"] == 0 and f["lost"] == 0 and f["deleted"] is None and f["err"] is None, f
    assert f["case"] is True and f["mode"] == "exact" and f["ok"] is True and f["complete"] is False, f
    g = r[3]["find"]
    assert g["n"] == [3, 0] and g["total"] == 3 and g["deleted"] == 4 and len(g["err"]) == 300, g
    fd = ov["find_delete"]
    assert fd["state"] == "running" and fd["count"] == 100 and fd["done"] is None and fd["deleted"] is None, fd
    assert fd["rate"] is None and fd["eta"] is None and fd["root_path"] is None and fd["scan_id"] is None, fd
    assert "path" not in fd, fd
    for bad in ({"state": "deleted"}, {"state": None}, "running", [], {"count": 1}):
        assert S({"roots": [], "find_delete": bad})["find_delete"] is None, bad
    assert "find_delete" not in S({"roots": []})                     # 이전 버전 엣지 — 키가 없으면 그대로 없음
    long_name = "ä" * 300
    assert len(S({"roots": [{"find": {"patterns": [long_name], "n": [1]}}]})["roots"][0]["find"]["patterns"][0]) == 256
    print("[B1~B4] OK  찾기 요약·지우기 작업의 이상한 값 보정(문자열·음수·NaN·bool·긴 목록·모르는 상태·목록 위치 버림)")


def _root(path, status, pats, n, **kw):
    fi = {"patterns": pats, "n": n, "case": kw.pop("case", True), "mode": kw.pop("mode", "exact"),
          "bytes": kw.pop("fbytes", 100), "deleted": kw.pop("deleted", 0), "complete": kw.pop("complete", True),
          "lost": kw.pop("lost", 0), "err": kw.pop("err", None)}
    if fi["deleted"] == "absent":
        fi.pop("deleted")
    r = {"root_path": path, "status": status, "scan_id": kw.pop("scan_id", 1), "total_files": kw.pop("files", 1000),
         "find": fi}
    r.update(kw)
    return r


def check_c_rules() -> None:
    d = tempfile.mkdtemp(prefix="iu230c_")
    try:
        pc = P.PortalController(d)
        for nid, url, reg in (("A", "http://a:8765", "아시아"), ("B", "http://b:8765", "유럽"), ("C", "http://c:8765", "유럽"),
                              ("D", "http://d:8765", "미주"), ("E", "http://e:8765", "미주"), ("B2", "http://B:8765/", "유럽"),
                              ("G", "http://g:8765", "아시아"), ("H", "http://h:8765", "아시아"), ("I", "http://i:8765", "미주"),
                              ("J", "http://j:8765", "미주"), ("K", "http://k:8765", "아시아")):
            assert pc.upsert_node({"id": nid, "url": url, "region": reg})["ok"], nid
        pc.upsert_node({"id": "G", "url": "http://g:8765", "region": "아시아", "enabled": False})
        now = time.time()

        def cache(nid, roots, online=True, ts=None, edge_now=None, fd=None):
            ov = {"roots": roots}
            if fd is not None:
                ov["find_delete"] = fd
            pc._cache[nid] = {"online": online, "ts": ts or now, "edge_now": edge_now or (ts or now),
                              "overall": P._sanitize_overall(ov)}
        # A: 찾는 중(pscan 진행률 + 다른 경로는 집계 단계 dirs 비율) · 초당 처리
        cache("A", [_root("/a1", "discovering", ["*.tmp", "!Readme.txt"], [100, 5], progress_pct=40.0,
                          recent_files_per_sec=2000.0, files=5000),
                    _root("/a2", "sizing", ["*.tmp"], [10], phase="sizing", processed_dirs=30, total_dirs=60,
                          files_per_sec=500.0, files=700),
                    {"root_path": "/a3", "status": "done", "find": None, "total_files": 99999}])   # 찾기 안 한 경로는 빠짐
        # B: 끝남(경로 둘, 지운 수 합) — 엣지 시계 2시간 늦음 → 끝난 시각을 포탈 시계로
        cache("B", [_root("/b1", "done", ["*.tmp"], [300], deleted=20, finished_at=now - 7200 - 60),
                    _root("/b2", "done", ["*.TMP"], [7], case=False, deleted=1, finished_at=now - 7200 - 600)],
              edge_now=now - 7200)
        # C: 지우기(지우는 중) — 찾는 중인 경로가 있어도 지우기가 먼저
        cache("C", [_root("/c1", "done", ["*.tmp"], [1000], deleted=400),
                    _root("/c2", "sizing", ["*.tmp"], [3], phase="sizing")],
              fd={"state": "running", "scan_id": 1, "count": 1000, "done": 410, "deleted": 400, "rate": 50.0,
                  "root_path": "/c1"})
        # D: 연결 끊김 — 마지막 값(지우던 작업은 끊긴 노드에서 보이지 않음)
        cache("D", [_root("/d1", "done", ["*.tmp"], [50], deleted=5)], online=False, ts=now - 3600,
              fd={"state": "running", "count": 9})
        # E: 찾기 안 함
        cache("E", [{"root_path": "/e1", "status": "done", "find": None}])
        # B2: B 와 같은 엣지(주소 대소문자·끝 슬래시만 다름) — 한 번만
        cache("B2", [_root("/b1", "done", ["*.tmp"], [300], deleted=20)])
        # G: 꺼짐(운영자가 끔) — 마지막 값은 남지만 온라인이 아니다
        cache("G", [_root("/g1", "done", ["*.tmp"], [8])])
        # H: 응답한 적 없음(캐시 없음)
        # I: 이전 버전 엣지(지운 수 없음) + 멈춘 경로(일부만) + 저장 오류
        cache("I", [_root("/i1", "paused", ["*.tmp"], [12], deleted="absent", complete=False, lost=3,
                          err="목록 폴더가 가득 찼습니다")])
        # J: 이름 조건이 다른 같은 이름(이름에 들어 있음) — 따로 센다
        cache("J", [_root("/j1", "done", ["*.tmp"], [9], mode="contains")])
        # K: (보정을 거치지 않은) 이상한 캐시 값으로 집계 중 예외 → 그 노드만 ‘집계 오류’, 나머지는 그대로
        pc._cache["K"] = {"online": True, "ts": now, "edge_now": "bad",
                          "overall": {"roots": [{"status": "done", "find": {"patterns": ["x"]}}]}}
        fo = pc.find_overview()
        by = {r["id"]: r for r in fo["nodes"]}
        assert "B2" not in by and fo["totals"]["duplicates"] == 1, sorted(by)
        assert by["A"]["state"] == "finding" and by["A"]["running"] == 2 and by["A"]["pct"] == 45.0, by["A"]
        assert by["A"]["rate"] == 2500.0 and by["A"]["found"] == 115 and by["A"]["files"] == 5700, by["A"]
        assert [x["root_path"] for x in by["A"]["roots"]] == ["/a1", "/a2"], by["A"]["roots"]
        assert by["B"]["state"] == "done" and by["B"]["deleted"] == 21 and by["B"]["found"] == 307, by["B"]
        assert abs(by["B"]["last_done_at"] - (now - 60)) < 2, (by["B"]["last_done_at"], now)          # 엣지 시계 보정
        assert by["C"]["state"] == "deleting" and by["C"]["find_delete"]["done"] == 410, by["C"]
        assert by["D"]["state"] == "offline" and by["D"]["stale"] and by["D"]["find_delete"] is None, by["D"]
        assert by["D"]["found"] == 50 and by["D"]["rate"] is None, by["D"]
        assert by["E"]["state"] == "none" and by["E"]["roots"] == [] and by["E"]["deleted"] is None, by["E"]
        assert by["G"]["state"] == "off" and by["G"]["stale"], by["G"]
        assert by["H"]["state"] == "never" and by["H"]["roots"] == [], by["H"]
        assert by["I"]["state"] == "stopped" and by["I"]["deleted"] is None and by["I"]["lost"] == 3, by["I"]
        assert by["I"]["incomplete"] == 1 and by["I"]["roots"][0]["err"] == "목록 폴더가 가득 찼습니다", by["I"]
        assert by["K"]["state"] == "offline" and "집계 오류" in by["K"]["error"] and by["K"]["roots"] == [], by["K"]
        order = [r["state"] for r in fo["nodes"]]
        rank = {s: i for i, s in enumerate(P.PortalController.FIND_STATE_ORDER)}
        assert order == sorted(order, key=lambda s: rank.get(s, 99)), order          # 지우기·찾는 중이 먼저
        t = fo["totals"]
        assert t["nodes"] == 10 and t["found"] == 115 + 307 + 1003 + 50 + 8 + 12 + 9, t
        assert t["deleted"] == 21 + 400 + 5, t
        assert t["deleted_unknown"] == 1 and t["stale_nodes"] == 2, t                 # I(모름) · D·G(마지막 값)
        assert t["states"]["deleting"] == 1 and t["states"]["finding"] == 1 and t["states"]["never"] == 1, t
        assert t["states"]["offline"] == 2 and t["states"]["off"] == 1 and t["states"]["stopped"] == 1, t
        pk = {(x["pattern"], x["case"], x["mode"]): x for x in fo["patterns"]}
        tmp = pk[("*.tmp", True, "exact")]
        assert tmp["total"] == 100 + 10 + 300 + 1000 + 3 + 50 + 8 + 12, tmp
        assert tmp["nodes"] == 6 and tmp["top"] == "C" and tmp["top_n"] == 1003, tmp       # 법인 합계(경로 둘)로 비교
        assert pk[("*.TMP", False, "exact")]["total"] == 7 and pk[("*.tmp", True, "contains")]["total"] == 9, pk.keys()
        assert fo["patterns"][0]["pattern"] == "*.tmp" and fo["patterns"][0]["mode"] == "exact", fo["patterns"][0]
        print("[C1~C9] OK  상태 판정·진행률·초당 처리·연결 끊김/꺼짐/응답 없음·중복 엣지 한 번·이전 버전 ‘모름’·이름 조건별 합계·시계 보정·정렬")
        # CSV — 수식 주입 방지(이름이 = 로 시작) · 상태 한글 · 마지막 값 표시
        cache("J", [_root("/j1", "done", ["=HYPERLINK(1).txt", "+x.tmp"], [1, 2])])
        txt = pc.find_overview_csv().decode("utf-8")
        assert txt.startswith("﻿") and "\r\n" in txt, repr(txt[:20])
        lines = txt.lstrip("﻿").split("\r\n")
        assert lines[0].split(",")[:3] == ["법인", "지역", "상태"], lines[0]
        jl = [x for x in lines if x.startswith("J,")][0]
        assert ",'+x.tmp ; =HYPERLINK(1).txt," in jl or "'+x.tmp" in jl, jl
        assert not re.search(r",[=+@-][^,]", jl.replace(",-", ",X")), jl
        dl = [x for x in lines if x.startswith("D,")][0]
        assert ",연결 끊김," in dl and ",예," in dl, dl
        cl = [x for x in lines if x.startswith("C,")][0]
        assert cl.startswith("C,유럽,지우기,41.0,"), cl
        print("[C10] OK  법인별 합계 CSV — 수식 주입 방지·BOM·상태·지우기 진행률·마지막 값")
    finally:
        shutil.rmtree(d, ignore_errors=True)


class _FakeDel:
    """find_delete_overall 이 부르는 것만(totals·current)."""
    def __init__(self, deleted=0, job=None, boom=False):
        self.deleted, self.job, self.boom, self.asked = deleted, job, boom, []

    def totals(self, d):
        if self.boom:
            raise RuntimeError("관리자 오류")
        self.asked.append(d)
        return {"deleted": self.deleted}

    def current(self):
        return self.job


def check_e_review() -> None:
    from isilon_usage import finddelete as FD
    # E1 엣지: 끝나지 않은 스캔은 지운 수 0(‘모름’과 구분) · 끝난 스캔만 센다 · 관리자 오류에도 개요는 그대로
    ov = {"roots": [{"status": "sizing", "find": {"dir": "/f/run", "n": [1]}},
                    {"status": "done", "find": {"dir": "/f/done", "n": [2]}},
                    {"status": "paused", "find": {"dir": "/f/p", "n": [3]}},
                    {"status": "done", "find": None}]}
    fk = _FakeDel(deleted=7)
    SV.find_delete_overall(ov, fk)
    r = ov["roots"]
    assert (r[0]["find"]["deleted"], r[1]["find"]["deleted"], r[2]["find"]["deleted"]) == (0, 7, 0), r
    assert fk.asked == ["/f/done"] and ov["find_delete"] is None, (fk.asked, ov)
    ov2 = {"roots": [{"status": "done", "find": {"dir": "/x"}}]}
    SV.find_delete_overall(ov2, _FakeDel(boom=True))
    assert ov2["find_delete"] is None, ov2
    # 포탈: 찾는 중인 2.3 엣지는 ‘모름’으로 세지 않는다
    d = tempfile.mkdtemp(prefix="iu230e_")
    try:
        pc = P.PortalController(d)
        pc.upsert_node({"id": "N", "url": "http://n:8765"})
        pc._cache["N"] = {"online": True, "ts": time.time(), "overall": P._sanitize_overall(
            {"roots": [{"root_path": "/a", "status": "sizing", "find": {"patterns": ["x"], "n": [4], "deleted": 0}}]})}
        fo = pc.find_overview()
        assert fo["totals"]["deleted_unknown"] == 0 and fo["nodes"][0]["deleted"] == 0, fo["totals"]
        # E2 엉뚱한 시각(1e18·1e300·음수)이 CSV 전체를 실패시키지 않는다
        for bad in (1e18, 1e300, -5, "x", 10 ** 30):
            pc._cache["N"]["overall"] = P._sanitize_overall({"roots": [
                {"root_path": "/a", "status": "done", "finished_at": bad, "updated_at": bad,
                 "find": {"patterns": ["x"], "n": [4]}}]})
            row = pc.find_overview()["nodes"][0]
            assert row["last_done_at"] is None and row["roots"][0]["finished_at"] is None, (bad, row)
            txt = pc.find_overview_csv().decode("utf-8")
            assert txt.count("\r\n") == 2 and ",끝남," in txt, (bad, txt)
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("[E1~E2] OK  리뷰: 찾는 중 경로 지운 수 0(모름과 구분)·관리자 오류에도 개요 유지·엉뚱한 시각에도 CSV")
    # E3 지운 수 세기: 같은 폴더를 여럿이 동시에 세지 않는다 · 세는 사이 결과가 바뀌면 옛 값을 남기지 않는다 · 64개 넘으면 오래된 것만
    calls = []
    gate = threading.Event()
    orig = FD.count_status

    def slow_count(fd):
        calls.append(fd)
        gate.wait(5)
        return {"deleted": len(calls), "gone": 0, "changed": 0, "failed": 0, "unsafe": 0, "pending": 0}
    FD.count_status = slow_count
    try:
        m = FD.Manager()
        outs = []
        ths = [threading.Thread(target=lambda: outs.append(m.totals("/dir/a"))) for _ in range(6)]
        for t in ths:
            t.start()
        time.sleep(0.3)
        gate.set()
        for t in ths:
            t.join(5)
        assert len(calls) == 1 and len(outs) == 6 and all(o["deleted"] == 1 for o in outs), (calls, outs)
        # 세는 사이에 작업이 끝나 다시 셌으면(_recount) 늦게 끝난 옛 세기가 덮어쓰지 않는다
        gate.clear()
        res = []
        t = threading.Thread(target=lambda: res.append(m.totals("/dir/b")))
        t.start()
        time.sleep(0.2)
        FD.count_status = lambda fd: {"deleted": 99, "gone": 0, "changed": 0, "failed": 0, "unsafe": 0, "pending": 0}
        m._recount("/dir/b")
        FD.count_status = slow_count
        gate.set()
        t.join(5)
        assert m.totals("/dir/b")["deleted"] == 99, m._totals.get("/dir/b")
        # 오래 안 쓴 것부터 뺀다(예전엔 64개를 넘으면 통째로 비웠다)
        FD.count_status = lambda fd: {"deleted": 1}
        for i in range(70):
            m.totals("/many/%d" % i)
        m.totals("/dir/a")
        assert len(m._totals) == 64 and "/dir/a" in m._totals and "/many/69" in m._totals, len(m._totals)
        assert "/many/0" not in m._totals and not m._counting, (list(m._totals)[:3], m._counting)
    finally:
        FD.count_status = orig
    print("[E3] OK  리뷰: 같은 폴더 동시 세기 한 번·세는 사이 바뀐 값 보존·64개 넘으면 오래된 것만 뺌")
    h = _read("portal.html")
    assert 'data-foexp="${escAttr(r.id)}" aria-expanded=' in h and "_foRefocus(fk);" in h, "키보드 펼치기·포커스 유지"
    assert "불러오지 못했습니다 — 5초 뒤 다시 시도합니다" in h, "첫 조회 실패 안내"
    assert "Object.prototype.hasOwnProperty.call(FO_DEL" in h, "모르는 상태 값"
    print("[E4] OK  리뷰: 키보드로 펼치기·다시 그려도 포커스 유지·첫 조회 실패 안내")


def check_d_ui_docs() -> None:
    h = _read("portal.html")
    assert 'data-view="finds"' in h and 'id="view-finds"' in h, "메뉴·화면"
    assert 'const P_VIEWS=["dash","netmon","compare","finds","nodes"];' in h, "화면 목록 단일 소스"
    assert '"dash","compare"' not in h and '["dash","compare","netmon"]' not in h, "화면 목록을 다시 복제하지 않는다"
    assert '"/api/portal/find"' in h and '"/api/portal/find/export"' in h, "주소"
    assert "findsStart()" in h and "findsStop()" in h, "보는 동안만 다시 읽기"
    assert P.NAV_VIEWS == ("dash", "netmon", "compare", "finds"), P.NAV_VIEWS
    d = tempfile.mkdtemp(prefix="iu230d_")
    try:
        pc = P.PortalController(d)
        assert pc.set_nav_hidden(["finds", "nodes", "x"])["nav_hidden"] == ["finds"]           # 숨길 수 있다(설정은 못 숨김)
    finally:
        shutil.rmtree(d, ignore_errors=True)
    v = tuple(int(x) for x in __version__.split(".")[:2])
    assert v >= (2, 3), __version__
    ch = _read("CHANGELOG.md", REPO)
    assert "## [2.3.0]" in ch and "/api/portal/find" in ch, "CHANGELOG"
    ug = _read(os.path.join("docs", "USER_GUIDE.md"), REPO)
    assert "/api/portal/find" in ug and "파일 찾기 종합" in ug, "안내서"
    en = _read("i18n_en.js")
    for k in ("파일 찾기 종합", "찾는 이름별 합계", "법인별 합계 내려받기(CSV)"):
        assert '"%s"' % k in en, k
    print("[D1~D4] OK  메뉴·화면 목록 단일 소스·숨김 설정·버전·문서·영어")


def main() -> int:
    for fn in (check_b_sanitize, check_c_rules, check_a_end_to_end, check_e_review, check_d_ui_docs):
        fn()
    print("모든 테스트 통과 ✅")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
