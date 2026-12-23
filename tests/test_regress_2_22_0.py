#!/usr/bin/env python3
"""2.22.0 회귀 — 포탈 ‘현황’의 법인별 용량 소진 예측(가장 먼저 찰 곳부터).

사용자 요청: 추천 기능 2번 "포탈 법인별 용량 소진 예측"(엣지는 가득 찰 예상일을 이미 계산하지만 포탈엔 모아 보는 곳이 없었다).

  A  엣지: 포탈 동기화 요약(overall)에만 루트별 예측을 붙인다(화면이 자주 부르는 /api/scans 에는 붙이지 않는다)
     · 값은 엣지 '분석 리포트'의 forecast_capacity 와 같은 함수 · 같은 값(단일 소스) · 찾기만 한 루트는 빼고
  B  포탈: 예측 값 정리(이상한 값 거름) · 가장 먼저 찰 곳 순 · 예상일 = 받은 시각 + 남은 날수 · 합계(끊긴 법인은 '지금' 숫자에서 뺌)
     · 구버전 엣지(예측 없음) · 같은 엣지 두 번 등록 · 꺼 둔 노드
  C  실제 엣지 → 포탈 동기화 경로(엣지의 meta 응답) · 화면 구조 · 버전 · 문서
"""
import io
import json
import os
import sys
import tarfile
import tempfile
import time
import urllib.request

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, REPO)

from isilon_usage import __version__                    # noqa: E402
from isilon_usage import db as dbmod                    # noqa: E402
from isilon_usage import manager as mgrmod              # noqa: E402
from isilon_usage import portal as P                    # noqa: E402
from isilon_usage import server as SV                   # noqa: E402

DAY = 86400.0


def _read(name) -> str:
    with open(os.path.join(REPO, name), encoding="utf-8") as fh:
        return fh.read()


def _scan(mc, data, root, status, ts, nbytes, fs_total=10 ** 13, fs_used=None, extra=None):
    fs_used = fs_used if fs_used is not None else nbytes
    cols = {"db_path": os.path.join(data, "s%d.db" % int(ts)), "db_filename": "s%d.db" % int(ts), "root_path": root,
            "status": status, "phase": status, "started_at": ts - 60, "updated_at": ts, "finished_at": ts,
            "scanned_bytes": nbytes, "fs_total_bytes": fs_total, "fs_used_bytes": fs_used,
            "fs_free_bytes": fs_total - fs_used}
    cols.update(extra or {})
    mc.execute("INSERT INTO scans(%s) VALUES(%s)" % (",".join(cols), ",".join("?" * len(cols))), tuple(cols.values()))
    mc.commit()


def check_a_edge() -> None:
    with tempfile.TemporaryDirectory() as data:
        mgrmod.init_manager(data)
        mc = dbmod.connect(mgrmod.manager_db_path(data))
        now = time.time()
        # /nas/a: 10일 동안 하루 100 GB 씩 — 예측이 나온다
        for i in range(5):
            _scan(mc, data, "/nas/a", "done", now - (10 - i * 2.5) * DAY, 5 * 10 ** 12 + i * 250 * 10 ** 9)
        # /nas/b: 완료 스캔 1번 — 예측 못 함
        _scan(mc, data, "/nas/b", "done", now - DAY, 10 ** 12)
        ov_ui = SV.overall_live(mc, data)
        assert all("forecast" not in r for r in ov_ui["roots"]), "화면용(/api/scans) 개요에는 붙이지 않는다"
        ov = SV.overall_live(mc, data, forecast=True)
        fa = next(r for r in ov["roots"] if r["root_path"] == "/nas/a")["forecast"]
        fb = next(r for r in ov["roots"] if r["root_path"] == "/nas/b")["forecast"]
        ref = SV.forecast_capacity(mc, {"root_path": "/nas/a"})
        assert {k: ref.get(k) for k in SV.FORECAST_KEYS} == fa, "엣지 '분석 리포트'와 같은 함수 · 같은 값"
        assert fa["enough"] and abs(fa["growth_per_day"] - 100 * 10 ** 9) < 10 ** 6 and fa["days_to_full"] > 0, fa
        assert fb["enough"] is False and fb["points"] == 1 and fb["days_to_full"] is None
        assert set(fa) == set(SV.FORECAST_KEYS) and "history" not in fa, "포탈로는 숫자만(이력 점은 보내지 않는다)"
        mc.close()
    print("[A] OK  동기화 요약에만 · 분석 리포트와 같은 값 · 예측 못 함 · 숫자만")


def _node(nid, url, enabled=True):
    return {"id": nid, "region": "KR", "url": url, "enabled": enabled}


def _root(path, d90, dfull, used_pct=50.0, enough=True, points=4, growth=1e11):
    tot = 10 ** 13
    used = int(tot * used_pct / 100)
    # 루트의 fs 값은 일부러 다르게 — 포탈은 예측이 쓴 숫자(forecast 안)를 써야 한다(같은 값)
    return {"root_path": path, "fs_total_bytes": 1, "fs_used_bytes": 1,
            "forecast": {"points": points, "enough": enough, "growth_per_day": growth, "days_to_90pct": d90,
                         "days_to_full": dfull, "reason": None if enough else "완료 스캔들이 하루 이상 걸쳐 있어야",
                         "fs_total_bytes": tot, "fs_used_bytes": used}}


def _root2(path, d90, dfull, tot, **kw):
    """다른 크기의 파일시스템 — 2.24.0 부터 칩은 같은 파일시스템을 한 번만 센다(홈 합계와 같은 판별: 마운트 출처 → 크기 · 사용량)."""
    r = _root(path, d90, dfull, **kw)
    pct = kw.get("used_pct", 50.0)
    r["forecast"] = dict(r["forecast"], fs_total_bytes=tot, fs_used_bytes=int(tot * pct / 100))
    return r


def check_b_portal() -> None:
    assert P._sanitize_forecast("x") is None
    f = P._sanitize_forecast({"points": "3", "enough": "yes", "growth_per_day": 10 ** 400, "days_to_90pct": -1,
                              "days_to_full": 1e9, "reason": 5})
    assert f == {"points": 3, "enough": False, "reason": None, "growth_per_day": None, "days_to_90pct": None,
                 "days_to_full": None, "fs_total_bytes": 0, "fs_used_bytes": 0, "fs_at": None, "full_now": False}, f   # fs_at · full_now: 2.24.0
    ov = P._sanitize_overall({"roots": [dict(_root("/a", 10.0, 20.0)), {"root_path": "/b", "forecast": "bad"}]})
    assert ov["roots"][0]["forecast"]["days_to_90pct"] == 10.0 and ov["roots"][1]["forecast"] is None
    with tempfile.TemporaryDirectory() as pd:
        pc = P.PortalController(pd)
        now = time.time()
        pc.nodes = [_node("A", "http://10.0.0.1:8080"), _node("A2", "http://10.0.0.1:8080"),
                    _node("B", "http://10.0.0.2:8080"), _node("C", "http://10.0.0.3:8080"),
                    _node("D", "http://10.0.0.4:8080"), _node("E", "http://10.0.0.5:8080", enabled=False)]
        ov_a = P._sanitize_overall({"roots": [_root("/a/fast", 12.0, 40.0, used_pct=85), _root("/a/full", 0.0, 3.0, used_pct=95),
                                              _root("/a/flat", None, None, growth=0.0),
                                              _root2("/a/over_flat", None, None, used_pct=96, growth=0.0, tot=2 * 10 ** 13),
                                              _root("/a/new", None, None, enough=False, points=1)]})
        pc._cache = {
            "A": {"online": True, "ts": now, "version": "2.22.0", "overall": ov_a},
            "A2": {"online": True, "ts": now, "version": "2.22.0", "overall": ov_a},
            "B": {"online": True, "ts": now - 100, "version": "2.22.0",
                  "overall": P._sanitize_overall({"roots": [_root("/b/x", 25.0, 120.0)]})},
            "C": {"online": True, "ts": now, "version": "2.21.1",
                  "overall": P._sanitize_overall({"roots": [{"root_path": "/c", "fs_total_bytes": 1}]})},
            "D": {"online": False, "ts": now - 5 * DAY, "version": "2.22.0",
                  "overall": P._sanitize_overall({"roots": [_root("/d/old", 2.0, 5.0, used_pct=89)]})},
            "E": {"online": True, "ts": now, "version": "2.22.0",
                  "overall": P._sanitize_overall({"roots": [_root("/e", 1.0, 2.0)]})},
        }
        r = pc.capacity_forecast()
        order = [(x["node"], x["root_path"]) for x in r["rows"]]
        assert order == [("A", "/a/over_flat"), ("A", "/a/full"), ("D", "/d/old"), ("A", "/a/fast"), ("B", "/b/x"),
                         ("A", "/a/flat"), ("A", "/a/new")], order   # 90% 넘은 곳(늘지 않아도) → 이른 예상일 → 늘지 않음 → 예측 못 함
        assert r["rows"][0]["over90"] and r["rows"][0]["days_to_90pct"] is None
        assert r["duplicates"] == 1 and r["unsupported"] == ["C"] and r["offline"] == ["D"]
        d = r["rows"][2]
        assert d["stale"] and abs(d["at_90pct"] - (now - 5 * DAY + 2 * DAY)) < 1, "끊긴 법인은 받은 시각 + 남은 날수(이미 지난 날)"
        af = r["rows"][3]
        assert abs(af["at_90pct"] - (now + 12 * DAY)) < 1 and af["used_pct"] == 85.0 and af["url"].startswith("http://10.0.0.1")
        t = r["totals"]
        assert t == {"roots": 7, "predicted": 4, "over90": 2, "soon30": 2, "full90": 2, "flat": 2, "not_enough": 1,
                     "unsupported": 1, "offline": 1}, t
    print("[B] OK  값 정리 · 가장 먼저 찰 곳 순 · 예상일(받은 시각 기준) · 합계(끊긴 법인 뺌) · 구버전 · 중복 · 꺼짐")


def check_c_live_ui_docs() -> None:
    # 실제 엣지 서버의 포탈 동기화 응답(meta)에 예측이 실리는지 — 화면용 /api/scans 에는 없다
    import threading
    with tempfile.TemporaryDirectory() as td:
        data = os.path.join(td, "data")
        os.makedirs(data)
        mgrmod.init_manager(data)
        mc = dbmod.connect(mgrmod.manager_db_path(data))
        now = time.time()
        for i in range(3):
            _scan(mc, data, "/nas/live", "done", now - (6 - i * 3) * DAY, 10 ** 12 + i * 3 * 10 ** 11)
        mc.close()
        httpd = SV.serve(data, host="127.0.0.1", port=0, enable_scan=True)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        base = "http://127.0.0.1:%d" % httpd.server_address[1]
        try:
            j = json.loads(urllib.request.urlopen(base + "/api/scans", timeout=10).read())
            assert all("forecast" not in r for r in j["overall"]["roots"])
            with urllib.request.urlopen(base + "/api/dbexport?since=%d" % P.FAR_FUTURE, timeout=30) as resp:
                tf = tarfile.open(fileobj=io.BytesIO(resp.read()), mode="r:gz")
                m = json.loads(tf.extractfile("meta.json").read().decode())
            fr = m["overall"]["roots"][0]["forecast"]
            assert fr["enough"] and fr["points"] == 3 and fr["growth_per_day"] > 0 and fr["fs_total_bytes"] == 10 ** 13, fr
        finally:
            httpd.shutdown()
            httpd.server_close()
            ctl = getattr(httpd.RequestHandlerClass, "controller", None)
            if ctl:
                ctl.stop_all()
    ph = _read("isilon_usage/portal.html")
    for s in ('id="fcCard"', 'id="fcBody"', "/api/portal/forecast", "function _fcRender", "loadForecast(false)"):
        assert s in ph, s
    assert '"/api/portal/forecast"' in _read("isilon_usage/portal.py")
    en = _read("isilon_usage/i18n_en.js")
    for k in ("용량 소진 예측", "가장 먼저 찰 8곳만 보기", "엣지에서 열기 ↗"):
        assert '"%s":' % k in en, k
    v = tuple(int(x) for x in __version__.split(".")[:3])
    assert v >= (2, 22, 0), __version__
    ch = _read("CHANGELOG.md")
    assert "## [2.22.0]" in ch and "소진 예측" in ch.split("## [2.22.0]")[1].split("## [")[0]
    assert "/api/portal/forecast" in _read("docs/USER_GUIDE.md")
    print("[C] OK  실제 엣지 동기화 응답에 예측 · 화면용 응답엔 없음 · 화면 구조 · 영어 · 버전 · 문서")


SECTIONS = [check_a_edge, check_b_portal, check_c_live_ui_docs]

if __name__ == "__main__":
    for f in SECTIONS:
        f()
    print("모든 테스트 통과 ✅")
