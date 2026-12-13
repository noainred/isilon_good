#!/usr/bin/env python3
"""2.18.0 회귀 — 스캔 여러 개 동시에.

사용자 요청: "지금은 엣지 포탈에서 1번에 1개의 스켄만 돌아가는데, 2개 이상의 스켄을 동시에 돌리는 기능 추가해줘".

측정해 보니 서버(API · 예약)는 원래 경로가 다르면 스캔을 함께 돌렸다 — 한 번에 하나로 묶은 것은 엣지 화면(스캔이 하나라도
돌면 ‘새 스캔’ 카드를 숨기고 시작 단추를 막음)과 포탈의 노드 스캔(그 노드에 아무 스캔이나 돌면 건너뜀)이었다.

  A  서버: 서로 다른 경로 셋을 동시에 — threads · pscan 모두 함께 돌고 끝까지 맞게 센다 · 같은 경로는 거부(경로 끝의 / ·
     심볼릭 링크로 가리킨 같은 폴더도)
  B  포탈 노드 스캔: ‘그 경로’를 스캔 중일 때만 건너뜀 · 다른 경로를 스캔 중인 노드는 시작 · ‘멈추고 다시 시작’은 그 경로의
     스캔만 멈춤(다른 경로는 그대로) · 경로 끝의 / 는 같은 경로
  C  화면: 스캔 중에도 시작 카드·단추가 그대로 · 진행 패널이 따를 스캔 고르기(단일 정책 runningProgressScan) · 안내 · 확인창 ·
     영어 사전 · 낡은 메뉴 이름이 남지 않음
  D  문서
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
from isilon_usage import portal as portalmod            # noqa: E402
from isilon_usage import server as SV                   # noqa: E402


def _read(name, base=None) -> str:
    with open(os.path.join(base or os.path.join(REPO, "isilon_usage"), name), encoding="utf-8") as fh:
        return fh.read()


# ───────────────────────────── A ─────────────────────────────

def check_a_server() -> None:
    d = tempfile.mkdtemp(prefix="iu2180a_")
    httpd = None
    try:
        roots = []
        for r in ("nasA", "nasB", "nasC"):
            root = "%s/%s/proj" % (d, r)
            for a in range(30):
                for b in range(10):
                    dd = "%s/t%02d/s%d" % (root, a, b)
                    os.makedirs(dd)
                    for k in range(40):
                        with open("%s/f%d" % (dd, k), "wb") as fh:
                            fh.write(b"x" * (k % 5))
            roots.append(root)
        os.symlink(roots[0], d + "/alias")
        httpd = SV.serve(os.path.join(d, "data"), host="127.0.0.1", port=0, enable_scan=True)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        base = "http://127.0.0.1:%d" % httpd.server_address[1]
        ctl = httpd.RequestHandlerClass.controller
        hdr = {"Content-Type": "application/json", "X-Requested-With": "isilon-usage"}

        def post(path, body):
            req = urllib.request.Request(base + path, data=json.dumps(body).encode(), headers=hdr)
            try:
                with urllib.request.urlopen(req, timeout=60) as r:
                    return r.status, json.loads(r.read().decode())
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read().decode() or "{}")

        def get(path):
            with urllib.request.urlopen(base + path, timeout=60) as r:
                return json.loads(r.read().decode())
        for engine in ("threads", "pscan"):
            ids = []
            for root in roots:
                st, j = post("/api/scan/start", {"path": root, "engine": engine})
                assert st == 200 and j["ok"], (engine, root, st, j)
                ids.append(j["scan_id"])
            # 같은 경로는 거부(이미 도는 중) — 끝의 / 와 심볼릭 링크로 가리킨 같은 폴더도
            for again in (roots[1] + "/", d + "/alias"):
                st, j = post("/api/scan/start", {"path": again, "engine": engine})
                if j.get("ok"):                       # 너무 작은 트리라 앞 스캔이 이미 끝났을 수 있다 — 그 경우만 허용
                    assert again.rstrip("/") in (roots[1], d + "/alias"), j
                    ids.append(j["scan_id"])
                else:
                    assert j.get("duplicate") is True and "이미 같은 경로" in j["reason"], (engine, again, j)
            peak = 0
            end = time.time() + 120
            while time.time() < end:
                run = [s for s in get("/api/scans")["running"] if s in ids]
                peak = max(peak, len(run))
                if not run:
                    break
                time.sleep(0.02)
            rows = {s["id"]: s for s in get("/api/scans")["scans"]}
            assert peak >= 2, (engine, "함께 돈 적이 없다", peak)
            for i in ids[:3]:
                assert rows[i]["status"] == "done" and rows[i]["total_files"] == 12000, (engine, rows[i])
            assert ctl.running_ids() == [] or not [x for x in ctl.running_ids() if x in ids]
        print("A 서버: 서로 다른 경로 셋을 동시에(threads · pscan 모두 함께 돌고 끝까지 맞게 셈) · 같은 경로 거부(끝의 / · 링크)")
    finally:
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()
        shutil.rmtree(d, ignore_errors=True)


# ───────────────────────────── B ─────────────────────────────

def check_b_portal() -> None:
    d = tempfile.mkdtemp(prefix="iu2180b_")
    try:
        pc = portalmod.PortalController(d)
        for nid in ("a", "b", "c", "e"):
            pc.upsert_node({"id": nid, "url": "http://%s:8765" % nid, "token": "T"})
        # a: 마지막 경로 /data/b 는 쉬고, 다른 경로 /data/a 가 도는 중 → /data/b 를 시작한다(예전엔 건너뜀)
        pc._cache["a"] = {"online": True, "overall": {"roots": [
            {"scan_id": 4, "root_path": "/data/a", "status": "sizing"},
            {"scan_id": 5, "root_path": "/data/b", "status": "done"}]}}
        # b: 마지막 경로 /data/b/ 가 도는 중(끝의 / — 같은 경로) → 건너뜀
        pc._cache["b"] = {"online": True, "overall": {"roots": [
            {"scan_id": 7, "root_path": "/data/b/", "status": "discovering"},
            {"scan_id": 6, "root_path": "/data/x", "status": "done"}]}}
        # c: 두 경로가 모두 도는 중, 마지막은 /data/c — ‘멈추고 다시 시작’은 /data/c(#9)만 멈춘다
        pc._cache["c"] = {"online": True, "overall": {"roots": [
            {"scan_id": 8, "root_path": "/data/other", "status": "sizing"},
            {"scan_id": 9, "root_path": "/data/c", "status": "sizing"}]}}
        pc._cache["e"] = {"online": True, "overall": {"roots": [{"scan_id": 1, "root_path": "/data/e", "status": "done"}]}}
        calls = []

        def fake_post(node, path, payload, *, timeout=20):
            calls.append((node["id"], path, dict(payload)))
            return {"ok": True, "scan_id": 99}
        pc._edge_post = fake_post   # type: ignore[assignment]
        polled = []

        def fake_poll(nid):
            polled.append(nid)
            return True
        pc._poll_one = fake_poll    # (캐시를 그대로 둔다 — 새로 받아도 같은 값)

        r = pc.node_scan("a")
        assert r["ok"] and r["path"] == "/data/b", r
        assert calls == [("a", "/api/scan/start", {"path": "/data/b"})], calls
        calls.clear()
        r = pc.node_scan("b")
        assert not r["ok"] and "이미 같은 경로를 스캔 중" in r["reason"] and "/data/b/" in r["reason"], r
        assert calls == [] and polled == ["b"], (calls, polled)     # 낡은 캐시일 수 있어 한 번 새로 받아 본다(예전과 같다)
        r = pc.node_scan("c", restart_busy=True)
        assert r["ok"] and r["path"] == "/data/c", r
        assert [c for c in calls if c[1] == "/api/scan/stop"] == [("c", "/api/scan/stop", {"scan_id": 9})], calls
        assert ("c", "/api/scan/start", {"path": "/data/c"}) in calls, calls
        # 전체 노드 스캔(진행 중이면 건너뜀): a 는 다른 경로만 돌아 시작 · b 는 같은 경로라 건너뜀 · c 는 같은 경로 · e 는 쉼
        calls.clear()
        r = pc.node_scan_all(restart_busy=False)
        started = sorted(c[0] for c in calls if c[1] == "/api/scan/start")
        assert r["count"] == 2 and started == ["a", "e"], (r, calls)
        assert not [c for c in calls if c[1] == "/api/scan/stop"], calls
        reasons = {x["id"]: x["reason"] for x in r["results"] if not x["ok"]}
        assert set(reasons) == {"b", "c"} and all("같은 경로" in v for v in reasons.values()), reasons
        print("B 포탈 노드 스캔: 그 경로를 스캔 중일 때만 건너뜀(끝의 / 포함) · 다른 경로가 돌아도 시작 · ‘멈추고 다시 시작’은 "
              "그 경로만 멈춤 · 전체 노드 스캔도 같은 규칙")
    finally:
        shutil.rmtree(d, ignore_errors=True)


# ───────────────────────────── C ─────────────────────────────

def _func(src, name) -> str:
    a = src.index("function %s(" % name)
    b = src.index("\nfunction ", a + 10)
    c = src.find("\n// ", a + 10)
    return src[a:min(b, c) if c > 0 else b]


def check_c_screen() -> None:
    html = _read("dashboard.html")
    usb = _func(html, "updateStartButton")
    usb = "\n".join(x.split("//")[0] for x in usb.split("\n"))     # 주석은 빼고 코드만(예전 동작을 적은 주석이 있다)
    # 스캔 중에도 시작 카드를 숨기지 않고 단추를 막지 않는다(예전: scanning ? "none" · btn.disabled = true · '● 스캔 중…')
    assert 'card.style.display = "block"' in usb and "스캔 중…" not in usb and "btn.disabled = true" not in usb, usb
    assert "btn.disabled = !canScan || _startBusy" in usb and "_startRunNote()" in usb
    assert 'scanning ? "none"' not in usb
    # 진행 패널·작업 분배가 따르는 스캔 — 한 곳(runningProgressScan)에서 정하고, 고른 것이 끝나면 가장 최근 것으로
    rps = _func(html, "runningProgressScan")
    assert "_progPick != null && runningSet.has(_progPick)" in rps and "Math.max(...runningSet)" in rps, rps
    assert html.count("runningProgressScan()") >= 3 and html.count("let _progPick = null;") == 1
    assert 'id="progPick"' in html and html.count('id="progPick"') == 1 and "function renderProgPick(" in html
    assert "renderProgPick();" in html and 'data-progpick="${id}"' in html
    assert html.index('id="progPick"') < html.index('id="progressRow"')
    # 시작 직후 진행 패널은 방금 시작한 스캔을 따른다
    assert "_progPick = j.scan_id;" in html and "updateStartButton(1)" not in html
    # 같은 경로는 시작 전에 막는다(서버도 거부) — 그대로
    assert "const _runId = _scanRunningOn(path);" in html
    # 안내 · 확인창
    note = _func(html, "_startRunNote")
    for t in ("지금 도는 스캔:", "다른 경로는 함께 시작할 수 있습니다(같은 경로는 그 스캔이 끝나거나 멈춘 뒤에).",
              "같은 서버에서 함께 돌리면 서버의 CPU 를 나눠 써서 스캔마다 느려지고",
              "‘자동 추천’의 측정도 도는 스캔과 섞여 정확하지 않습니다"):
        assert t in note, t
    assert 'id="startRunNote"' in html and "_startRunNote();\n}" in html          # 방식이 바뀌면(syncScanMethod) 다시
    assert "지금 도는 스캔 \" + runningSet.size + \"개와 함께 돕니다" in html
    # 영어 사전 — 화면의 고정 문장마다
    en = _read("i18n_en.js")
    for t in ("지금 도는 스캔:", "다른 경로는 함께 시작할 수 있습니다(같은 경로는 그 스캔이 끝나거나 멈춘 뒤에).",
              "같은 서버에서 함께 돌리면 서버의 CPU 를 나눠 써서 스캔마다 느려지고, 모두 끝나는 시간도 차례로 돌릴 때보다 빠르지 않을 수 있습니다.",
              "‘자동 추천’의 측정도 도는 스캔과 섞여 정확하지 않습니다 — ‘빠르게’나 ‘꼼꼼하게’를 직접 고르길 권합니다.",
              "진행 상황에 보일 스캔:", "그 경로를 스캔 중인 노드:", "건너뜀", "빠르게", "꼼꼼하게"):
        assert ('"%s":' % t) in en, t
    # 포탈 화면 — 전체 노드 스캔의 선택 문구가 새 규칙과 같다
    ph = _read("portal.html")
    assert "그 경로를 스캔 중인 노드:" in ph and "안 하는 노드만" not in ph and "작업 안 하는 노드만" not in ph
    assert "다른 경로를 스캔 중인 노드는 함께 시작합니다" in ph
    # 낡은 메뉴 이름이 화면·안내 글·설치 스크립트에 남지 않는다
    srcs = {n: _read(n) for n in ("dashboard.html", "portal.html", "server.py", "cli.py", "portal.py")}
    srcs["install_edge.sh"] = _read("install_edge.sh", os.path.join(REPO, "tools"))
    for n, src in srcs.items():
        for bad in ("보안·감사 → 접속 보안", "설정 → 작업 보호", "설치·구성에서", "<b>Summary</b>의", "‘전체 용량 관리 개요’에서"):
            assert bad not in src, (n, bad)
    assert "노드·설정 → 계정 · 보안 → 접속 보안" in srcs["server.py"] and "설정 → 보안·연동 → 작업 보호" in srcs["server.py"]
    print("C 화면: 스캔 중에도 시작 카드·단추 그대로 · 진행 패널이 따를 스캔 고르기(단일 정책) · 안내 · 확인창 · 영어 · "
          "포탈 문구 · 낡은 메뉴 이름 없음")


# ───────────────────────────── D ─────────────────────────────

def check_d_docs() -> None:
    assert tuple(int(v) for v in __version__.split(".")[:2]) >= (2, 18), __version__
    log = _read("CHANGELOG.md", REPO)
    sec = log.split("## [2.18.0]")[1].split("## [2.17.0]")[0]
    for t in ("동시에", "0.83", "1.01", "같은 경로", "포탈", "진행 상황에 보일 스캔"):
        assert t in sec, t
    docs = os.path.join(REPO, "docs")
    guide = _read("USER_GUIDE.md", docs)
    assert "여러 개를 함께" in guide and "진행 상황에 보일 스캔" in guide
    assert "2.18.0" in _read("PROMPT_HISTORY.md", docs)
    assert re.search(r"동시에|함께", _read("README.md", REPO))
    print("D 문서: CHANGELOG(측정값 포함) · 사용 설명서 · 요청 기록 · README")


def main() -> int:
    check_c_screen()
    check_b_portal()
    check_a_server()
    check_d_docs()
    print("\n2.18.0 회귀: 전부 통과")
    return 0


if __name__ == "__main__":
    sys.exit(main())
