"""1.99.52 회귀 테스트 — 시안(Claude 스타일) 전체 적용과 함께 들어간 기능.

  A. 느려짐 판정(troubleshoot.slow_info): 같은 스캔의 최근 1시간 속도가 평균의 20% 미만일 때만 slow.
     기록이 모자라면(활성 2시간 미만·표본이 창의 절반 미만·끝난 스캔·다른 스캔의 표본) 판정하지 않는다.
  B. 오래 걸린 폴더(server.slow_dirs): 시간이 한 줄기로 몰리면 가장 깊은 '원인' 폴더만, 이미 보인 폴더의 하위는 빼고,
     루트는 빼고, 옛 DB(소요 시간 칸 없음)는 supported=False. /api/slowdirs 실제 스캔 결과.
  C. overall_live: 진행 중 루트에만 느려짐 값을 붙이고, 판정이 실패해도 개요는 그대로.
  D. 포탈: 엣지가 보낸 slow 는 참/거짓만, 숫자 칸은 숫자만 · 진행 목록에 느려짐 값 전달.
  E. 화면: 진행 카드(큰 %·정보 칸·느려짐·제외 규칙에 추가), 분석의 오래 걸린 폴더, 포탈의 확인이 필요한 엣지,
     사이드바 '디렉터리 분석', 테마 토큰.
직접 실행: python3 tests/test_regress_1_99_52.py
"""

import json
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import urllib.request

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
HERE = os.path.join(REPO, "isilon_usage")

from isilon_usage import troubleshoot as T, server as SV, db as DB, portal as P  # noqa: E402


def _read(name):
    with open(os.path.join(HERE, name), encoding="utf-8") as fh:
        return fh.read()


def _samples(data, scan_id, rf, span, step=10):
    now = time.time()
    t = now - span
    while t <= now:
        T.append_rate_sample(data, t, 1, rf, 0, scan_id)
        t += step


def check_a_slow_info() -> None:
    d = tempfile.mkdtemp(prefix="iu52a_")
    try:
        _samples(d, 5, 1.0, 3500)                       # 최근 1시간 거의 전부 1 파일/초
        root = {"scan_id": 5, "status": "sizing", "phase": "sizing", "backend": "pscan",
                "active_elapsed": 3 * 3600, "total_files": 3 * 3600 * 100}
        s = T.slow_info(d, root)
        assert s["slow"] is True and abs(s["slow_ratio"] - 0.01) < 1e-6, s                     # A1 평균 100/초 → 1%
        assert 3400 <= s["recent_hour_files"] <= 3600 and abs(s["avg_files_per_sec"] - 100) < 1e-9, s
        fast = dict(root, total_files=3 * 3600 * 4)                                              # 평균 4/초 → 25%
        assert T.slow_info(d, fast)["slow"] is False and abs(T.slow_info(d, fast)["slow_ratio"] - 0.25) < 1e-6
        young = dict(root, active_elapsed=3600, total_files=3600 * 100)                         # A2 활성 1시간
        sy = T.slow_info(d, young)
        assert sy["slow"] is False and "slow_ratio" not in sy and sy["recent_hour_files"] is not None, sy
        assert T.slow_info(d, dict(root, status="done"))["slow"] is False                       # A3 끝난 스캔
        assert T.slow_info(d, dict(root, scan_id=6))["slow"] is False                           # A4 다른 스캔의 표본
        d2 = tempfile.mkdtemp(prefix="iu52a2_")
        try:
            _samples(d2, 5, 1.0, 600)                    # A5 표본이 10분뿐(창의 절반 미만) — 판정하지 않음
            assert T.slow_info(d2, root)["slow"] is False and "slow_ratio" not in T.slow_info(d2, root)
            assert T.slow_info(os.path.join(d2, "없음"), root)["slow"] is False                 # metrics.db 없음
        finally:
            shutil.rmtree(d2, ignore_errors=True)
        assert T.slow_info(d, {"status": "sizing", "active_elapsed": "x"})["slow"] is False      # 이상한 값
        # A6 일반 스캔의 용량 집계 단계 — 파일 수가 늘지 않는 단계라 판정하지 않는다(리뷰: '평균의 1% 미만' 오탐)
        th = dict(root, backend="native")
        st = T.slow_info(d, th)
        assert st["slow"] is False and "slow_ratio" not in st and st["recent_hour_files"] is None, st
        sd = T.slow_info(d, dict(th, status="discovering", phase="discovering"))                # A7 폴더 찾기 단계는 판정
        assert sd["slow"] is True, sd
        # A8 마지막 표본이 2분보다 오래됨(동시에 도는 다른 스캔이 표본을 가져감) — 판정·표시 안 함
        so = T.slow_info(d, root, now=time.time() + 600)
        assert so["slow"] is False and so["recent_hour_files"] is None, so
        d3 = tempfile.mkdtemp(prefix="iu52a3_")
        try:                                                                                     # A9 표본 2개뿐(50분 간격)
            T.append_rate_sample(d3, time.time() - 3000, 1, 1.0, 0, 5)
            T.append_rate_sample(d3, time.time() - 30, 1, 1.0, 0, 5)
            s9 = T.slow_info(d3, root)
            assert s9["slow"] is False and "slow_ratio" not in s9, s9
        finally:
            shutil.rmtree(d3, ignore_errors=True)
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("[A1~A9] OK  느려짐 = 같은 스캔 최근 1시간 < 평균 20% · 기록 모자라면·집계 단계·오래된/드문 표본이면 판정 안 함")


def _mkdb(path, rows, with_cols=True):
    DB.init_db(path)
    c = DB.connect(path)
    c.execute("INSERT INTO scan_runs (id, root_path, started_at, updated_at, status) VALUES (1,'/r',0,0,'done')")
    for (i, par, p, secs) in rows:
        c.execute("INSERT INTO directories (id, run_id, parent_id, path, name, depth, status, own_bytes, total_bytes, "
                  "file_count, total_files, scan_secs, total_scan_secs) VALUES (?,1,?,?,?,?,'done',1,1,1,1,?,?)",
                  (i, par, p, os.path.basename(p), p.count("/") - 1, secs, secs))
    c.commit()
    return c


def check_b_slow_dirs() -> None:
    d = tempfile.mkdtemp(prefix="iu52b_")
    try:
        c = _mkdb(os.path.join(d, "a.db"), [
            (1, None, "/r", 300), (2, 1, "/r/a", 200), (3, 2, "/r/a/b", 190), (4, 3, "/r/a/b/c1", 100),
            (5, 3, "/r/a/b/c2", 80), (6, 1, "/r/x", 60), (7, 4, "/r/a/b/c1/d", 10), (8, 1, "/r/ab", 5), (9, 1, "/r/z", 0)])
        res = SV.slow_dirs(c, 1)
        got = [r["path"] for r in res["rows"]]
        # /r/a 는 /r/a/b 가 95% → 빠짐, /r/a/b 의 하위(c1·c2·d)는 이미 보인 폴더 안이라 빠짐, /r/ab 는 /r/a 의 하위가 아님
        assert got == ["/r/a/b", "/r/x", "/r/ab"], got                                          # B1
        assert res["root_secs"] == 300 and res["supported"] is True, res
        assert [r["path"] for r in SV.slow_dirs(c, 1, limit=1)["rows"]] == ["/r/a/b"]          # B2 개수 제한
        # B5 진행 중(own_only): 자기 시간만 — 위·아래 거르기 없이 자기 시간 많은 순, 루트 비율 없음
        c.execute("UPDATE directories SET total_scan_secs=NULL")
        c.execute("UPDATE directories SET scan_secs=? WHERE path=?", (3, "/r/a"))
        oo = SV.slow_dirs(c, 1, own_only=True)
        assert [r["path"] for r in oo["rows"]] == ["/r/a/b", "/r/a/b/c1", "/r/a/b/c2", "/r/x", "/r/a/b/c1/d"], oo
        assert oo["own_only"] is True and oo["root_secs"] == 0.0, oo
        c.close()
        o = sqlite3.connect(os.path.join(d, "old.db"))                                          # B3 옛 DB
        o.row_factory = sqlite3.Row
        o.execute("CREATE TABLE directories (id INTEGER, run_id INTEGER, parent_id INTEGER, path TEXT)")
        assert SV.slow_dirs(o, 1) == {"ok": True, "rows": [], "supported": False}
        o.close()
    finally:
        shutil.rmtree(d, ignore_errors=True)
    # B4 실제 스캔 → /api/slowdirs (끝난 스캔은 같은 응답을 다시 쓴다)
    d = tempfile.mkdtemp(prefix="iu52b4_")
    try:
        m = os.path.join(d, "m")
        for i in range(8):
            p = os.path.join(m, "t", "many", "d%d" % i)
            os.makedirs(p)
            for f in range(30):
                with open(os.path.join(p, "f%d" % f), "w") as fh:
                    fh.write("x")
        os.makedirs(os.path.join(m, "t", "few"))
        with open(os.path.join(m, "t", "few", "f"), "w") as fh:
            fh.write("y" * 100)
        httpd = SV.serve(os.path.join(d, "data"), host="127.0.0.1", port=0,
                         initial_settings={"mount_bases": [m]}, enable_scan=True)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        base = "http://127.0.0.1:%d" % httpd.server_address[1]
        ctl = httpd.RequestHandlerClass.controller
        try:
            sid = ctl.start_scan(os.path.join(m, "t"), engine="threads", size_mode="apparent")["scan_id"]
            t0 = time.time()
            while ctl.running_ids() and time.time() - t0 < 60:
                time.sleep(0.1)
            j = json.loads(urllib.request.urlopen(base + "/api/slowdirs?scan=%d" % sid).read().decode())
            assert j["ok"] and j["supported"] and j["scan_id"] == sid and j["rows"], j
            paths = [r["path"] for r in j["rows"]]
            assert os.path.join(m, "t") not in paths, paths                                      # 루트는 빠짐
            assert all(r["secs"] > 0 for r in j["rows"]), j["rows"]
            assert any(k[1] == sid for k in SV._SLOW_CACHE), list(SV._SLOW_CACHE)              # 끝난 스캔은 캐시
            j2 = json.loads(urllib.request.urlopen(base + "/api/slowdirs?scan=%d" % sid).read().decode())
            assert j2 == j
            j3 = json.loads(urllib.request.urlopen(base + "/api/slowdirs?scan=99999").read().decode())
            assert j3["ok"] and j3["rows"] == [], j3                                             # 없는 스캔
        finally:
            httpd.shutdown()
            httpd.server_close()
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("[B1~B5] OK  오래 걸린 폴더 = 원인 폴더만·하위 중복 없음·루트 빼기·옛 DB·API·끝난 스캔 캐시·진행 중은 자기 시간")


def check_c_overall_live() -> None:
    orig_oc, orig_si = SV.mgrmod.overall_capacity, T.slow_info
    try:
        SV.mgrmod.overall_capacity = lambda mc: {"roots": [{"scan_id": 1, "status": "sizing"},
                                                           {"scan_id": 2, "status": "done"}]}
        T.slow_info = lambda data, r, **kw: {"slow": True, "slow_ratio": 0.1, "recent_hour_files": 7}
        ov = SV.overall_live(None, "/없음")
        assert ov["roots"][0]["slow"] is True and ov["roots"][0]["recent_hour_files"] == 7, ov   # C1 진행 중만
        assert "slow" not in ov["roots"][1], ov
        T.slow_info = lambda data, r, **kw: 1 / 0
        ov = SV.overall_live(None, "/없음")
        assert ov["roots"][0] == {"scan_id": 1, "status": "sizing"}, ov                          # C2 실패해도 개요 그대로
    finally:
        SV.mgrmod.overall_capacity, T.slow_info = orig_oc, orig_si
    src = _read("server.py")
    assert "overall = overall_live(mconn, self.data_dir)" in src                                  # C3 /api/scans 에서 사용
    print("[C1~C3] OK  overall_live — 진행 중 루트에만 느려짐 값, 실패해도 개요 유지, /api/scans 사용")


def check_d_portal() -> None:
    ov = P._sanitize_overall({"roots": [
        {"root_path": "/a", "status": "sizing", "slow": "yes", "slow_ratio": "0.1", "recent_hour_files": "nan",
         "current_dir": 5},
        {"root_path": "/b", "status": "sizing", "slow": True, "slow_ratio": 0.05, "recent_hour_files": 12}]})
    a, b = ov["roots"]
    assert a["slow"] is False and a["slow_ratio"] == 0.1 and a["recent_hour_files"] is None and a["current_dir"] == "5", a  # D1
    assert b["slow"] is True and b["slow_ratio"] == 0.05 and b["recent_hour_files"] == 12, b
    src = _read("portal.py")
    assert '"slow": rt.get("slow") is True, "slow_ratio": rt.get("slow_ratio")' in src          # D2 진행 목록에 전달
    print("[D1~D2] OK  포탈 — slow 는 참/거짓만·숫자 칸 검증·진행 목록에 느려짐 값")


def check_e_ui() -> None:
    dh, ph, css = _read("dashboard.html"), _read("portal.html"), _read("theme.css")
    # E1 진행 카드
    for s in ('<span class="runpct">', '<dl class="rundl">', "<dt>지금까지</dt>", "<dt>최근 1시간</dt>",
              'class="slowbox" role="status"', "느려졌습니다 — 최근 1시간 속도가 평균의", 'data-exclfrom="${escHtml(r.current_dir)}"',
              "이 폴더를 제외 규칙에 추가"):
        assert s in dh, s
    # E2 제외 규칙에 추가 = 설정의 같은 규칙 창(단일 소스) — 경로 종류로 채우고 저장은 사용자가
    assert "async function exclAddFromPath(path)" in dh and 'exclOpen("setExclude"' in dh and 'exclSetKind("path");' in dh
    assert 'closest("button[data-exclfrom]")' in dh and "ensureSettingsAuth()" in dh
    # E3 오래 걸린 폴더
    assert 'id="slowCard"' in dh and "async function loadSlowDirs()" in dh and '"/api/slowdirs?scan="' in dh
    assert '"secTopDirs", "slowCard", "mountCard", "secTree"' in dh and "loadErrors(); loadExcluded(); loadSlowDirs();" in dh
    # E4 사이드바 이름
    assert '</svg>디렉터리 분석</button>' in dh and '</svg>탐색</button>' not in dh
    # E5 포탈 확인이 필요한 엣지
    assert 'id="attnCard"' in ph and "function renderAttn(j)" in ph and "renderAttn(j);" in ph
    assert "function _edgeHref(n)" in ph and ph.count("_edgeHref(n)") >= 3       # 정의 + 표 '열기' + 느려진 엣지
    assert "— 응답하지 않습니다" in ph and "— 스캔이 느려졌습니다" in ph and "대가 이전 버전입니다" in ph
    # E6 테마 토큰(Claude 스타일)
    for s in ("--bg:#FAF9F5", "--text:#141413", "--accent:#AE5335", "--clay:#D97757", "--serif:",
              ".runcard .runpct", ".slowbox", ".slowlist", ".attnlist", "body.portal{ --side:#141413"):
        assert s in css, s
    assert "fonts.googleapis" not in css and "@import" not in css     # 엣지는 오프라인 — 웹 글꼴 없음
    print("[E1~E6] OK  화면 — 진행 카드·제외 규칙에 추가(같은 창)·오래 걸린 폴더·사이드바·포탈 확인 카드·테마")


SECTIONS = [check_a_slow_info, check_b_slow_dirs, check_c_overall_live, check_d_portal, check_e_ui]


def main() -> int:
    for fn in SECTIONS:
        fn()
    print("모든 테스트 통과 ✅")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
