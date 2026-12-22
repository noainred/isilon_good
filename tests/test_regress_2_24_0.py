#!/usr/bin/env python3
"""2.24.0 회귀 — 주간 사용량 보고 메일(엣지).

  A  설정(기본 꺼짐 · 값 보정 · 저장 검사 사유) · 받는 사람 · 보낼 수 없는 까닭 · 언제(정한 요일 · 시각, 놓친 날은 넘기지 않음) ·
     다음 시각 · 보낸 기록 파일
  B  실제 스캔으로 모으기: 일반 스캔 3회(8일 전 · 3일 전 · 지금) → ‘지난주’ 기준은 6.5일 넘게 앞선 스캔 · 변화량 = 두 스캔의 차 ·
     많이 커진 폴더 = 분석 리포트와 같은 함수(split_changes) · 소유자별 · 확장자별(일반 스캔이 기록한 값, 손으로 센 값과 같음) ·
     pscan 경로는 합계가 없다는 까닭 · 6.5일 넘은 스캔이 없으면 가장 오래된 앞 스캔과(날수를 적는다) · 글 · 엑셀
  C  서버: 설정 저장(일부만 · 잘못된 값) · 상태 · 미리 보기 · 엑셀 받기 · 지금 보내기(로그인 필요 · 가짜 메일 서버에 실제로 도착 ·
     붙인 엑셀 · 예약 기록은 그대로 · 감사 기록) · 예약(차례에 한 번만, 실패도 한 번만 시도하고 기록) · 분석 리포트의 /api/growers 그대로
  D  화면 · 영어 · 문서 · 버전
"""
import datetime as _dt
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, REPO)
sys.path.insert(0, HERE)

import test_regress_2_15_0 as T15  # noqa: E402 — 만든 xlsx 를 읽는 도구(Xlsx)
import test_regress_2_16_0 as T16  # noqa: E402 — 가짜 메일 서버(_smtp · _mail)
from isilon_usage import __version__  # noqa: E402
from isilon_usage import audit as AU  # noqa: E402
from isilon_usage import db as D  # noqa: E402
from isilon_usage import manager as M  # noqa: E402
from isilon_usage import server as SV  # noqa: E402
from isilon_usage import settings as ST  # noqa: E402
from isilon_usage import weeklyreport as WR  # noqa: E402


def _read(name) -> str:
    with open(os.path.join(REPO, "isilon_usage", name), encoding="utf-8") as fh:
        return fh.read()


def _doc(*p) -> str:
    with open(os.path.join(REPO, *p), encoding="utf-8") as fh:
        return fh.read()


WR_SHEETS = ["요약", "많이 커진 폴더", "소유자별", "확장자별"]


def _xlsx(data):
    """2.15.0 의 엄격한 짜임 검사(엑셀이 고치겠다고 묻지 않는지)를 이 보고의 시트 목록으로 — 읽은 것을 돌려준다."""
    xl = T15.Xlsx(data)
    keep = T15.SHEETS
    T15.SHEETS = WR_SHEETS
    try:
        xl.check_package()
    finally:
        T15.SHEETS = keep
    return xl


def _ts(y, mo, d, h, mi) -> float:
    return time.mktime(_dt.datetime(y, mo, d, h, mi).timetuple())


# ───────────────────────────── A ─────────────────────────────

def check_a_settings_schedule() -> None:
    assert ST.DEFAULTS["weekly_report"] == {} and ST.sanitize({})["weekly_report"] == WR.DEFAULTS
    assert WR.DEFAULTS["on"] is False                                       # 자동 설치로 올라가도 아무도 받지 않는다
    n = WR.normalize_settings({"on": "yes", "weekday": 9, "at": "7:5", "top_n": 999, "to": 3, "xlsx": 0})
    assert n == dict(WR.DEFAULTS, top_n=WR.TOP_MAX), n                     # 잘못된 칸은 기본값, 줄 수는 끝으로 맞춤
    assert WR.normalize_settings({"at": "7:05", "weekday": 0, "top_n": 1})["at"] == "07:05"
    assert WR.normalize_settings({"top_n": 1})["top_n"] == WR.TOP_MIN
    assert WR.validate_settings({"on": True, "weekday": 3, "at": "23:59", "top_n": 20, "to": "a@x.kr, b@y.kr", "xlsx": False}) is None
    for bad, why in (({"zz": 1}, "모르는 칸"), ({"on": 1}, "참/거짓"), ({"weekday": 7}, "요일"), ({"weekday": True}, "요일"),
                     ({"at": "24:00"}, "00:00~23:59"), ({"at": "9시"}, "00:00~23:59"), ({"top_n": 2}, "3~50"),
                     ({"top_n": "10"}, "3~50"), ({"to": "nobody"}, "메일 주소가 아닙니다"), ({"to": "a@x.kr, 담당자"}, "담당자"),
                     ({"to": ",".join("u%d@x.kr" % i for i in range(51))}, "50명"), ("x", "올바르지 않습니다")):
        r = WR.validate_settings(bad)
        assert r and why in r, (bad, r)
    s = {"smtp_host": "", "notify_email": "ops@x.kr"}
    assert "SMTP" in WR.cannot_send(s, WR.DEFAULTS)
    s["smtp_host"] = "127.0.0.1"
    assert WR.cannot_send(s, WR.DEFAULTS) is None and WR.recipients(s, WR.DEFAULTS) == ["ops@x.kr"]
    assert WR.recipients(s, dict(WR.DEFAULTS, to="a@x.kr; b@x.kr")) == ["a@x.kr", "b@x.kr"]   # 보고의 받는 사람이 먼저
    assert "받는 사람" in WR.cannot_send(dict(s, notify_email=""), WR.DEFAULTS)

    # 언제 — 2026-12-21 은 월요일(0=일 … 1=월)
    assert _dt.date(2026, 12, 21).weekday() == 0
    cfg = dict(WR.DEFAULTS, on=True, weekday=1, at="09:00")
    mon_8, mon_905, tue_10 = _ts(2026, 12, 21, 8, 0), _ts(2026, 12, 21, 9, 5), _ts(2026, 12, 22, 10, 0)
    assert not WR.due(cfg, {}, mon_8) and WR.next_run(cfg, {}, mon_8) == _ts(2026, 12, 21, 9, 0)
    assert WR.due(cfg, {}, mon_905) and WR.next_run(cfg, {}, mon_905) == mon_905           # 지금 차례
    st = {"last_run": mon_905}
    assert not WR.due(cfg, st, mon_905 + 600)                                               # 같은 슬롯은 한 번
    assert WR.next_run(cfg, st, mon_905 + 600) == _ts(2026, 12, 28, 9, 0)                   # 다음 주 월요일
    assert not WR.due(cfg, {}, tue_10) and WR.next_run(cfg, {}, tue_10) == _ts(2026, 12, 28, 9, 0)   # 놓친 월요일은 넘기지 않음
    assert WR.due(cfg, {"last_run": _ts(2026, 12, 14, 9, 1)}, _ts(2026, 12, 21, 23, 59))  # 놓친 슬롯은 같은 날 안에만 늦게
    assert not WR.due(dict(cfg, on=False), {}, mon_905) and WR.next_run(dict(cfg, on=False), {}, mon_905) is None
    sun = dict(cfg, weekday=0, at="00:00")
    assert WR.due(sun, {}, _ts(2026, 12, 20, 0, 0)) and not WR.due(sun, {}, _ts(2026, 12, 19, 23, 59))

    d = tempfile.mkdtemp(prefix="iu2240a_")
    try:
        assert WR.load_state(d) == {}
        WR.save_state(d, {"last_run": 5.0, "last_ok": True})
        assert WR.load_state(d) == {"last_run": 5.0, "last_ok": True}
        assert not [f for f in os.listdir(d) if f.endswith(".tmp")]
        with open(os.path.join(d, WR.STATE_FILE), "w") as fh:
            fh.write("{broken")
        assert WR.load_state(d) == {}                                                       # 깨진 기록은 없는 것으로
    finally:
        shutil.rmtree(d, ignore_errors=True)
    # 바이트 표기는 서버(화면 · CLI)와 같은 함수 — 음수는 '-' 만 붙인다
    for v in (0, 1023, 1024, 1536, 10 << 20, 5 << 40):
        assert WR.human(v) == SV._human_bytes(v) and WR.human(-v) == (("-" + SV._human_bytes(v)) if v else SV._human_bytes(0))
    assert WR.signed(2048) == "+2.0 KB" and WR.signed(-2048) == "-2.0 KB" and WR.signed(0) == "0 B"
    print("A 설정 · 언제 · 기록 OK")


# ───────────────────────────── B · C ─────────────────────────────

def _mk(p, n, uid=None):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "wb") as fh:
        fh.write(b"x" * n)
    if uid is not None and os.geteuid() == 0:
        os.chown(p, uid, -1)


def check_bc_collect_server() -> None:
    d = tempfile.mkdtemp(prefix="iu2240b_")
    srv = T16._smtp()
    httpd = None
    try:
        ra, rb = d + "/mnt/nas01/projects", d + "/mnt/nas02/media"
        for i in range(4):
            _mk("%s/a/f%d.dat" % (ra, i), 300_000, 1001)
        for i in range(2):
            _mk("%s/b/g%d.mp4" % (ra, i), 500_000, 1002)
        _mk(ra + "/README", 1000)
        _mk(rb + "/x/one.bin", 200_000)
        data_dir = os.path.join(d, "data")
        httpd = SV.serve(data_dir, host="127.0.0.1", port=0, enable_scan=True)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        base = "http://127.0.0.1:%d" % httpd.server_address[1]
        ctl = httpd.RequestHandlerClass.controller
        ctl.setup_op_password("test1234")
        tok = ctl.unlock("test1234")["token"]
        hdr = {"Content-Type": "application/json", "X-Requested-With": "isilon-usage"}

        def req(path, body=None, token=True, raw=False):
            h = dict(hdr, **({"X-Op-Token": tok} if token else {}))
            r = urllib.request.Request(base + path, data=None if body is None else json.dumps(body).encode(), headers=h)
            try:
                with urllib.request.urlopen(r, timeout=60) as resp:
                    b = resp.read()
                    return resp.status, (b if raw else json.loads(b.decode())), dict(resp.headers)
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read().decode() or "{}"), {}

        def scan(root, engine):
            end = time.time() + 30
            while True:
                st, j, _h = req("/api/scan/start", {"path": root, "engine": engine})
                if j.get("ok") or not j.get("duplicate") or time.time() > end:
                    break
                time.sleep(0.1)
            assert j.get("ok"), j
            sid = j["scan_id"]
            end = time.time() + 60
            while time.time() < end:
                sc = req("/api/scans")[1]
                if [s for s in sc["scans"] if s["id"] == sid and s["status"] == "done"] and sid not in sc["running"]:
                    return sid
                time.sleep(0.05)
            raise AssertionError("스캔이 끝나지 않음")

        mc = D.connect(M.manager_db_path(data_dir))

        def back(sid, days):
            mc.execute("UPDATE scans SET started_at=started_at-?, finished_at=finished_at-? WHERE id=?",
                       (days * 86400, days * 86400, sid))
            mc.commit()

        s1 = scan(ra, "threads")
        back(s1, 8)
        _mk(ra + "/a/sub/n1.dat", 700_000, 1001)                   # 8일 전 → 3일 전: +700 000
        s2 = scan(ra, "threads")
        back(s2, 3)
        _mk(ra + "/a/sub/n2.dat", 400_000, 1001)                   # 3일 전 → 지금: +400 000, b 는 줄어듦
        os.unlink(ra + "/b/g1.mp4")
        s3 = scan(ra, "threads")
        b1 = scan(rb, "pscan")
        back(b1, 2)
        _mk(rb + "/x/two.bin", 100_000)
        b2 = scan(rb, "pscan")

        rep = WR.collect(data_dir, mc, dict(ctl.settings))
        by = {x["root_path"]: x for x in rep["roots"]}
        assert set(by) == {ra, rb} and rep["skipped"] == [], (list(by), rep["skipped"])
        xa, xb = by[ra], by[rb]
        assert xa["scan_id"] == s3 and xa["base"]["scan_id"] == s1                      # 6.5일 넘게 앞선 스캔(3일 전 것이 아니라)
        assert 7.9 < xa["span_days"] < 8.1, xa["span_days"]
        dd = SV.diff_scans(data_dir, s1, s3, limit=400)
        assert xa["delta"] == dd["total_delta"] and xa["delta"] > 0
        sm = {r["id"]: dict(r) for r in mc.execute("SELECT * FROM scans").fetchall()}
        assert xa["bytes"] == sm[s3]["scanned_bytes"], (xa["bytes"], sm[s3]["scanned_bytes"])
        assert xa["delta"] == sm[s3]["scanned_bytes"] - sm[s1]["scanned_bytes"]           # 변화량 = 두 스캔 용량의 차
        assert xa["growers"] == SV.split_changes(dd["rows"], rep["top_n"])["growers"]       # 분석 리포트와 같은 함수 · 같은 줄
        assert [g["path"] for g in xa["growers"]][:1] in ([ra + "/a/sub"], [ra + "/a"], [ra]) and all(g["delta"] > 0 for g in xa["growers"])
        assert ra + "/a/sub" in [g["path"] for g in xa["growers"]] and ra + "/b" not in [g["path"] for g in xa["growers"]]
        # 소유자별 · 확장자별 = 일반 스캔이 기록한 값 — 손으로 센 값과 같아야 한다(크기 기준에 따라 바이트는 스캔이 센 값)
        st_ = xa["stats"]
        assert st_ and st_["scan_id"] == s3, xa.get("stats_why")
        files_by_uid, files_by_ext = {}, {}
        for dp, _dn, fn in os.walk(ra):
            for f in fn:
                ls = os.lstat(os.path.join(dp, f))
                files_by_uid[ls.st_uid] = files_by_uid.get(ls.st_uid, 0) + 1
                ext = os.path.splitext(f)[1].lower()
                files_by_ext[ext] = files_by_ext.get(ext, 0) + 1
        assert {int(o["uid"]): o["files"] for o in st_["owners"]} == files_by_uid, (st_["owners"], files_by_uid)
        got_ext = {}
        for e in st_["exts"]:
            got_ext["" if e["ext"] == "(없음)" else e["ext"]] = e["files"]          # 스캐너는 확장자 없음을 '(없음)'으로
        assert got_ext == files_by_ext, (st_["exts"], files_by_ext)
        assert st_["owner_total"] == sum(o["bytes"] for o in st_["owners"])
        # pscan 은 합계를 기록하지 않는다 — 감추지 않고 까닭을 적는다
        assert xb["stats"] is None and "pscan" in xb["stats_why"], xb["stats_why"]
        assert xb["base"]["scan_id"] == b1 and 1.9 < xb["span_days"] < 2.1                 # 6.5일 넘은 것이 없으면 가장 오래된 앞 스캔
        assert xb["delta"] == SV.diff_scans(data_dir, b1, b2, limit=400)["total_delta"]
        # 예측 = 분석 리포트 · 포탈과 같은 함수
        fc = SV.forecast_capacity(mc, {"root_path": ra})
        assert all(xa["forecast"][k] == fc.get(k) for k in ("enough", "growth_per_day", "days_to_90pct", "days_to_full")), (xa["forecast"], fc)
        t = rep["totals"]
        assert t["roots"] == 2 and t["compared"] == 2 and t["delta"] == xa["delta"] + xb["delta"]
        assert t["bytes"] == xa["bytes"] + xb["bytes"]                                      # 겹치지 않는 두 경로

        # 글
        txt, sj = WR.text(rep), WR.subject(rep)
        assert sj.startswith("[isilon_usage] 주간 사용량 보고 — ") and WR.human(t["bytes"]) in sj and WR.signed(t["delta"]) in sj
        for want in ("■ 요약", "경로 2곳", ra, rb, "스캔 #%d" % s3, "(스캔 #%d, " % s1, "가장 많이 커진 폴더", "a/sub",
                     "소유자별 상위", "확장자별 상위", ".dat", ".mp4", "pscan", WR.signed(xa["delta"])):
            assert want in txt, want
        assert "..dat" not in txt and "None" not in txt and "(확장자 없음)" in txt and ".(없음)" not in txt
        # 엑셀
        xl = _xlsx(WR.xlsx_bytes(rep))
        for nm in ("요약", "많이 커진 폴더", "소유자별", "확장자별"):
            assert xl.cells(nm), nm
        summ = xl.cells("요약")
        assert ra in summ.values() and rb in summ.values()
        assert xa["delta"] in summ.values() and xa["bytes"] in summ.values(), list(summ.values())[:30]

        # ── C 서버 ──
        st, j, _h = req("/api/report/weekly")
        assert st == 200 and j["ok"] and j["cfg"] == WR.DEFAULTS and j["next_run"] is None and "SMTP" in j["why"]
        st, j, _h = req("/api/settings", {"settings": {"weekly_report": {"on": True, "weekday": 9}}})
        assert st == 400 and "요일" in j["reason"], (st, j)
        st, j, _h = req("/api/settings", {"settings": {"weekly_report": {"on": True}}}, token=False)
        assert st == 401                                                                    # 설정은 로그인한 사람만
        ctl.settings.update(notify_email="ops@example.com", smtp_host="127.0.0.1", smtp_port=srv.server_address[1], smtp_tls=False)
        st, j, _h = req("/api/settings", {"settings": {"weekly_report": {"on": True, "top_n": 5, "to": "team@example.com"}}})
        assert st == 200 and j.get("ok"), j
        w = ctl.settings["weekly_report"]
        assert w == dict(WR.DEFAULTS, on=True, top_n=5, to="team@example.com"), w            # 보낸 칸만 바뀌고 나머지는 그대로
        assert ST.load(data_dir)["weekly_report"] == w                                       # 파일에도
        st, j, _h = req("/api/settings", {"settings": {"weekly_report": {"weekday": 3}}})
        assert ctl.settings["weekly_report"] == dict(w, weekday=3)
        st, j, _h = req("/api/report/weekly")
        assert j["why"] is None and j["to"] == ["team@example.com"] and j["next_run"] and j["next_run"] > time.time() - 30
        st, j, _h = req("/api/report/weekly?preview=1")
        assert j["ok"] and j["subject"] and "■ 요약" in j["text"] and j["report"]["top_n"] == 5
        assert all(len(x["growers"]) <= 5 for x in j["report"]["roots"])
        st, xb_, h = req("/api/report/weekly/xlsx", raw=True)
        assert st == 200 and xb_[:2] == b"PK" and "weekly_report_" in h.get("Content-Disposition", "")
        _xlsx(xb_)

        # 지금 보내기 — 로그인 필요, 실제로 도착, 엑셀 붙임, 예약 기록(last_run)은 그대로
        st, j, _h = req("/api/report/weekly/send", {}, token=False)
        assert st == 401 and not srv.box
        st, j, _h = req("/api/report/weekly/send", {})
        assert st == 200 and j["ok"] and j["to"] == 1 and j["attached"], j
        assert T16._until(lambda: len(srv.box) == 1)
        subj, body, att = T16._mail(srv.box[0])
        assert subj.startswith("[isilon_usage] 주간 사용량 보고") and "■ 요약" in body and ra in body
        assert len(att) == 1 and att[0][0].startswith("weekly_report_") and att[0][0].endswith(".xlsx")
        assert att[0][1] == "application/" + T16.SUBTYPE
        _xlsx(att[0][2])
        sv = WR.load_state(data_dir)
        assert sv.get("manual_ok") is True and sv.get("manual_to") == 1 and "last_run" not in sv
        aud = [e for e in AU.tail(data_dir, 50) if e.get("action") == "weekly_report_mail"]
        assert aud and aud[-1]["ok"] and "지금 보내기" in aud[-1].get("detail", ""), aud

        # 예약 — 차례에 한 번만(보내기 전에 슬롯을 적는다), 다음 틱엔 보내지 않는다
        now_wd = (_dt.datetime.now().weekday() + 1) % 7
        ctl.settings["weekly_report"] = dict(ctl.settings["weekly_report"], weekday=now_wd, at="00:00", xlsx=False)
        tick = time.time()
        ctl._check_weekly_report(tick)
        assert T16._until(lambda: len(srv.box) == 2 and WR.load_state(data_dir).get("last_at"))
        sv = WR.load_state(data_dir)
        assert sv["last_run"] == tick and sv["last_ok"] is True and sv["last_to"] == 1
        assert not T16._mail(srv.box[1])[2]                                                  # 엑셀 끔 → 붙이지 않음
        ctl._check_weekly_report(tick + 30)
        ctl._check_weekly_report(tick + 3600)
        time.sleep(0.5)
        assert len(srv.box) == 2                                                             # 같은 슬롯은 다시 보내지 않음
        # 메일 서버가 죽었어도 한 번만 시도하고 실패를 기록한다(20초마다 다시 보내지 않음)
        WR.save_state(data_dir, {})
        ctl.settings.update(smtp_port=9)
        ctl._check_weekly_report(tick)
        assert T16._until(lambda: WR.load_state(data_dir).get("last_at") is not None, 40)
        sv = WR.load_state(data_dir)
        assert sv["last_ok"] is False and "보내지 못했습니다" in sv["last_why"], sv
        ctl._check_weekly_report(tick + 30)
        time.sleep(0.3)
        assert WR.load_state(data_dir)["last_at"] == sv["last_at"]
        st, j, _h = req("/api/report/weekly")
        assert j["state"]["last_ok"] is False
        # 꺼 두면 보내지 않는다
        WR.save_state(data_dir, {})
        ctl.settings["weekly_report"] = dict(ctl.settings["weekly_report"], on=False)
        ctl._check_weekly_report(tick)
        time.sleep(0.3)
        assert WR.load_state(data_dir) == {}

        # 분석 리포트의 /api/growers 는 예전 그대로(직전 완료 스캔과 · 같은 함수로 고른 줄)
        st, g, _h = req("/api/growers?scan=%d&limit=3" % s3)
        assert g["ok"] and g["has_base"] and g["base_scan"]["scan_id"] == s2, g.get("base_scan")
        dd2 = SV.diff_scans(data_dir, s2, s3, limit=400)
        assert {k: g[k] for k in ("growers", "shrinkers", "added", "removed")} == SV.split_changes(dd2["rows"], 3)
        assert [r for r in g["shrinkers"] if r["path"] == ra + "/b"]
        st, g, _h = req("/api/growers?scan=%d" % s1)
        assert g["ok"] and g["has_base"] is False
        mc.close()
        print("B 모으기 · 글 · 엑셀 OK / C 서버 · 보내기 · 예약 OK")
    finally:
        if httpd is not None:
            try:
                httpd.RequestHandlerClass.controller.stop_all()
            except Exception:  # noqa: BLE001
                pass
            httpd.shutdown()
            httpd.server_close()
        srv.shutdown()
        srv.server_close()
        shutil.rmtree(d, ignore_errors=True)


def check_b_empty() -> None:
    """스캔이 하나도 없는 엣지 — 빈 보고도 오류 없이."""
    d = tempfile.mkdtemp(prefix="iu2240e_")
    try:
        dd = os.path.join(d, "data")
        mc = D.connect(M.init_manager(dd))
        try:
            rep = WR.collect(dd, mc, ST.sanitize({}))
        finally:
            mc.close()
        assert rep["roots"] == [] and rep["totals"]["roots"] == 0
        assert "아직 스캔한 경로가 없습니다" in WR.text(rep) and "비교 없음" in WR.subject(rep)
        _xlsx(WR.xlsx_bytes(rep))
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("B 빈 보고 OK")


# ───────────────────────────── D ─────────────────────────────

def check_d_ui_docs() -> None:
    h, en = _read("dashboard.html"), _read("i18n_en.js")
    for i in ("setWrOn", "setWrDay", "setWrAt", "setWrTop", "setWrXlsx", "setWrTo", "setWrState", "setWrPreview",
              "setWrXlsxDl", "setWrSend", "setWrMsg", "setWrText"):
        assert 'id="%s"' % i in h, i
    assert h.index('id="wrBox"') > h.index('id="setCheckReportMail"')                     # 설정 → 알림(메일 칸 아래)
    assert '"/api/report/weekly/send"' in h and '"/api/report/weekly?preview=1"' in h and '"/api/report/weekly/xlsx"' in h
    assert "weekly_report: $(\"setWrOn\")" in h and "wrStatus()" in h
    assert "/api/report/weekly/send" in SV.OP_PROTECTED_POSTS and "/api/report/weekly/send" in _read("server.py")
    for k in ("주간 사용량 보고 메일", "매주 보내기", "같은 내용을 엑셀로 붙이기", "미리 보기", "엑셀 받기", "지금 보내기",
              "받는 사람 — 쉼표로 여러 명, 비우면 위의 알림 메일 받는 사람", "줄까지", "월요일", "일요일"):
        assert ('"%s":' % k) in en, k
    assert __version__ == "2.24.0"
    ch = _doc("CHANGELOG.md")
    assert "## [2.24.0]" in ch and "주간 사용량 보고" in ch.split("## [2.24.0]")[1].split("## [")[0]
    ug = _doc("docs", "USER_GUIDE.md")
    assert "주간 사용량 보고" in ug and "weekly_report" in ug and "pscan" in ug
    assert "2.24.0" in _doc("docs", "PROMPT_HISTORY.md")
    print("D 화면 · 영어 · 문서 · 버전 OK")


def main() -> int:
    check_a_settings_schedule()
    check_b_empty()
    check_bc_collect_server()
    check_d_ui_docs()
    print("2.24.0 회귀: 전부 통과")
    return 0


if __name__ == "__main__":
    sys.exit(main())
