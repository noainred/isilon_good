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
        ctl._wr_mem_last_run = 0.0          # (기록 파일을 지워도 메모리에 남은 슬롯은 다시 보내지 않는다 — 처음부터 흉내)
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
    v = tuple(int(x) for x in __version__.split(".")[:3])
    assert v >= (2, 24, 0), __version__
    ch = _doc("CHANGELOG.md")
    assert "## [2.24.0]" in ch and "주간 사용량 보고" in ch.split("## [2.24.0]")[1].split("## [")[0]
    ug = _doc("docs", "USER_GUIDE.md")
    assert "주간 사용량 보고" in ug and "weekly_report" in ug and "pscan" in ug
    assert "2.24.0" in _doc("docs", "PROMPT_HISTORY.md")
    print("D 화면 · 영어 · 문서 · 버전 OK")

# ───────────────────────────── E ─────────────────────────────
# 독립 리뷰(2.21.1 ~ 2.24.0)에서 나온 버그 — 고친 뒤 그 상황을 다시 만들어 본다

def check_e1_find_conditions() -> None:
    """2.23.0: 아주 큰 'N일보다 오래된'이 조건에서 빠져 새 파일까지 찾고 지웠다 · 깨진 저장 조건 · 유니코드 숫자."""
    from isilon_usage import findfiles as FF
    from isilon_usage import portal as P
    t0 = 1797000000
    p, e = FF.normalize_period({"older_days": 36500}, now=t0)
    assert e is None and p["end"] == t0 - 36500 * 86400 - 1 < 0, p
    assert FF._period_of({"period": p}) == p                       # 저장된 값을 다시 읽어도 그대로(예전: 버려져 '조건 없음')
    tf = FF.time_filter(FF._period_of({"period": p}))
    assert tf is not None and tf(REPO, os.stat(REPO)) is None       # 지금 파일은 맞지 않는다
    assert P._sanitize_period(dict(p))["end"] == p["end"]           # 포탈도 상대 기간이면 1970년 앞을 받는다
    assert P._sanitize_period({"basis": "m", "start": None, "end": -5}) is None   # 날짜로 적은 기간은 예전처럼 0 이상만
    assert FF.normalize_period({"end": -5})[0] is None
    # 읽지 못하는 저장 조건은 '아무 파일도 고르지 않음'(예전: 조건이 빠져 더 많이 찾음)
    assert FF._period_of({"period": {"basis": "zz", "start": 5}}) == FF.NEVER_PERIOD
    assert FF.size_of({"size": {"min": -1}}) == FF.NEVER_SIZE
    assert FF.owner_of({"owner": ["a"]})["uids"] == [FF.UID_MAX] and FF.owner_of({"owner": {"uids": "x"}})["uids"] == [FF.UID_MAX]
    assert FF._period_of({}) is None and FF.size_of({}) is None and FF.owner_of({"owner": None}) is None
    o, e = FF.normalize_owner(["²"])                                # isdigit() 은 참, int() 은 실패하던 글자
    assert o is None and isinstance(e, str), (o, e)
    assert FF.normalize_owner(["0012"])[0]["uids"] == [12]
    # 실제 스캔: 30000일보다 오래된 *.dat — 방금 만든 파일은 0개, '찾기만 + 바로 지우기'여도 아무것도 지우지 않는다
    d = tempfile.mkdtemp(prefix="iu2240f_")
    httpd = None
    try:
        root = d + "/tree"
        for n in ("a.dat", "sub/b.dat", "c.log"):
            _mk(root + "/" + n, 10)
        httpd = SV.serve(d + "/data", host="127.0.0.1", port=0, enable_scan=True)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        ctl = httpd.RequestHandlerClass.controller
        ctl.settings["find_delete"] = True
        r = ctl.start_scan(root, find={"patterns": ["*.dat"], "period": {"older_days": 30000}}, confirm_outside=True,
                           find_only=True, delete_after={"confirm": root, "max": 100}, engine="pscan")
        assert r.get("ok"), r
        end = time.time() + 60
        while r["scan_id"] in ctl.running_ids() and time.time() < end:
            time.sleep(0.05)
        time.sleep(1.0)                                              # (바로 지우기가 시작될 틈)
        base = "http://127.0.0.1:%d" % httpd.server_address[1]
        with urllib.request.urlopen(base + "/api/find/scans", timeout=30) as resp:
            fs = [x for x in json.loads(resp.read().decode())["scans"] if x["scan_id"] == r["scan_id"]]
        assert fs and fs[0]["total"] == 0 and fs[0]["period"]["end"] < 0 and "30000일보다 오래전에" in fs[0]["cond_text"], fs
        left = sorted(os.path.relpath(os.path.join(a, f), root) for a, _dn, fn in os.walk(root) for f in fn)
        assert left == ["a.dat", "c.log", "sub/b.dat"], left
    finally:
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()
        shutil.rmtree(d, ignore_errors=True)
    print("E1 찾기 조건(큰 N일 · 깨진 조건 · 유니코드 숫자) OK")


def check_e2_forecast_portal_mounts() -> None:
    """2.22.0 · 2.21.1: 다시 스캔하는 동안 예측이 빠짐 · 100% 찬 곳 · 오래된 값 · 안쪽 경로 두 번 · 거대한 수 · 거짓 '다시 연결됨'."""
    import test_regress_2_22_0 as T22
    from isilon_usage import mountspeed as MS
    from isilon_usage import portal as P
    day, now = 86400, time.time()
    with tempfile.TemporaryDirectory() as dd:
        M.init_manager(dd)
        mc = D.connect(M.manager_db_path(dd))
        try:
            for i, t in enumerate((now - 10 * day, now - 5 * day)):
                T22._scan(mc, dd, "/nas", "done", t, int(9e12) + i * 10 ** 11, fs_used=int(9.3e12) + i * 10 ** 11)
            f1 = SV.forecast_capacity(mc, {"root_path": "/nas"})
            T22._scan(mc, dd, "/nas", "sizing", now, 1000, fs_total=0, fs_used=0,
                      extra={"finished_at": None, "fs_free_bytes": 0})   # 다시 스캔하는 중(pscan 은 끝날 때 fs 를 적는다)
            f2 = SV.forecast_capacity(mc, {"root_path": "/nas"})
            assert f2["fs_total_bytes"] == f1["fs_total_bytes"] > 0 and f2["days_to_90pct"] == f1["days_to_90pct"] == 0.0, (f1, f2)
            assert f2["days_to_full"] is not None and f2["fs_at"], f2
            for i, t in enumerate((now - 10 * day, now - day)):          # 100% 찬 곳 — 늘지 않아도 0
                T22._scan(mc, dd, "/full", "done", t, 9 * 10 ** 12, fs_used=10 ** 13)
            ff = SV.forecast_capacity(mc, {"root_path": "/full"})
            assert ff["days_to_90pct"] == 0.0 and ff["days_to_full"] == 0.0, ff
            # 사용량을 잰 뒤 지난 날수를 뺀다: 4일 전 → 2일 전 +1 TB(하루 0.5 TB), 그때 6 TB/10 TB → 90%까지 그때부터 6일, 지금부터 약 4일
            for i, t in enumerate((now - 4 * day, now - 2 * day)):
                T22._scan(mc, dd, "/age", "done", t, 10 ** 12 + i * 10 ** 12, fs_used=5 * 10 ** 12 + i * 10 ** 12)
            fa = SV.forecast_capacity(mc, {"root_path": "/age"})
            assert 3.9 <= fa["days_to_90pct"] <= 4.1 and 5.9 <= fa["days_to_full"] <= 6.1, fa
        finally:
            mc.close()
    # 포탈: 거대한 수 · 안쪽 경로 · 지금부터 센 날수
    assert P._count(10 ** 400) is None and P._count(5) == 5 and P._count(-1) is None
    P._sanitize_overall({"roots": [{"root_path": "/x", "forecast": {"points": 10 ** 400}}]})   # 예외 없이
    with tempfile.TemporaryDirectory() as pd:
        pc = P.PortalController(pd)
        pc.nodes = [T22._node("A", "http://h:1"), T22._node("B", "http://h:2")]
        ov = P._sanitize_overall({"roots": [dict(T22._root("/nas", 1, 5, used_pct=95)),
                                            dict(T22._root("/nas/sub", 1, 5, used_pct=95), nested_in="/nas")]})
        ovb = P._sanitize_overall({"roots": [dict(T22._root("/b", 7, 40, used_pct=50))]})
        pc._cache = {"A": {"online": True, "ts": now, "overall": ov},
                     "B": {"online": False, "ts": now - 5 * day, "overall": ovb}}   # 5일 전에 받은 '7일 뒤'
        fc = pc.capacity_forecast()
        assert fc["totals"]["over90"] == 1 and fc["totals"]["full90"] == 1, fc["totals"]   # 안쪽 경로는 칩에 세지 않는다
        rb = [x for x in fc["rows"] if x["node"] == "B"][0]
        assert 1.9 <= rb["days_to_90pct"] <= 2.1 and 34.9 <= rb["days_to_full"] <= 35.1 and rb["stale"], rb
        assert len(fc["rows"]) == 3
        # 폴링: 거대한 수가 와도 예외 없이 캐시를 새로 쓴다(예전: 예외 — 예전 값이 '연결됨'으로 남음)
        orig = P._probe_meta
        try:
            P._probe_meta = lambda *a, **k: {"overall": {"roots": [{"root_path": "/x", "forecast": {"points": 10 ** 400}}]}}
            pc._cache["A"]["ts"] = now - 9 * day
            assert pc._poll_one("A") is True and time.time() - pc._cache["A"]["ts"] < 60
        finally:
            P._probe_meta = orig
    # 마운트: 잴 목록에서 뺐다가 다시 넣은 경로가 몇 주 전의 끊김을 이어받아 '다시 연결됨'을 거짓으로 알리지 않는다
    with tempfile.TemporaryDirectory() as d:
        st = {"mount_bases": ["/m"], "mount_speed": {}}
        sent = []
        ms = MS.MountSpeed(d, settings=lambda: st, notify=sent.append)

        def add(ts, err):
            ms._insert([{"ts": ts, "path": "/m", "error": err, "skipped": None, "lat": None if err else 1.0}])
        add(now - 41 * day, "x")
        add(now - 40 * day, "x")
        ms._check_alerts(ms.targets())
        assert [x["event"] for x in sent] == ["mount_speed_down"], sent
        st["mount_bases"] = []
        ms._check_alerts(ms.targets())
        st["mount_bases"] = ["/m"]
        add(now, None)
        ms._check_alerts(ms.targets())
        assert [x["event"] for x in sent] == ["mount_speed_down"], sent       # 거짓 'mount_speed_up' 없음
    print("E2 예측 · 포탈 · 마운트 알림 OK")


def check_e3_weekly() -> None:
    """2.24.0: 조사 용량 합 · 찾기만 스캔을 기준으로 · 깨진 기준 DB · 잠금 경합 · 기록 못 씀 · 이상한 기록 · 보기 전용 서버."""
    d = tempfile.mkdtemp(prefix="iu2240w_")
    srv = T16._smtp()
    httpd = view = None
    try:
        ra = d + "/mnt/p"
        rn = ra + "/sub"
        _mk(ra + "/a/f", 500_000)
        _mk(rn + "/g", 300_000)
        dd = os.path.join(d, "data")
        httpd = SV.serve(dd, host="127.0.0.1", port=0, enable_scan=True)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()   # (shutdown 은 돌고 있는 서버만 기다린다)
        ctl = httpd.RequestHandlerClass.controller
        mc = D.connect(M.manager_db_path(dd))

        def scan(root, **kw):
            j = ctl.start_scan(root, engine="threads", **kw)
            assert j.get("ok"), j
            end = time.time() + 60
            while time.time() < end:
                r = mc.execute("SELECT status FROM scans WHERE id=?", (j["scan_id"],)).fetchone()
                if r["status"] == "done" and j["scan_id"] not in ctl.running_ids():
                    return j["scan_id"]
                time.sleep(0.05)
            raise AssertionError("스캔이 끝나지 않음")

        def back(sid, days):
            mc.execute("UPDATE scans SET started_at=started_at-?, finished_at=finished_at-? WHERE id=?",
                       (days * 86400, days * 86400, sid))
            mc.commit()
        cols = [c[1] for c in mc.execute("PRAGMA table_info(scans)") if c[1] != "id"]

        def clone(src, **ov_):
            row = dict(mc.execute("SELECT * FROM scans WHERE id=?", (src,)).fetchone())
            row.update(ov_)
            cur = mc.execute("INSERT INTO scans(%s) VALUES(%s)" % (",".join(cols), ",".join("?" * len(cols))), [row[c] for c in cols])
            mc.commit()
            return cur.lastrowid
        s1 = scan(ra)
        back(s1, 14)
        _mk(ra + "/a/n", 100_000)
        s2 = scan(ra)
        back(s2, 7.5)
        s3 = scan(ra)
        scan(rn)
        S = dict(ctl.settings)
        # 조사 용량 = 홈의 total_capacity_bytes(안쪽 경로를 빼고) — 진행 중인 스캔이 있어도 같다
        ov = SV.overall_live(mc, dd)
        rep = WR.collect(dd, mc, S)
        assert rep["totals"]["bytes"] == ov["total_capacity_bytes"] and ov["total_capacity_bytes"] != ov["total_scanned_bytes"], (
            rep["totals"], ov["total_capacity_bytes"], ov["total_scanned_bytes"])
        assert rep["totals"]["weekly"] and "지난주보다" in WR.subject(rep)
        rep0 = WR.collect(dd, mc, S)
        run = clone(s3, status="sizing", scanned_bytes=7, finished_at=None, fs_total_bytes=0, fs_used_bytes=0, fs_free_bytes=0)
        rep1 = WR.collect(dd, mc, S)                                # 바깥 경로를 다시 스캔하는 중(pscan 처럼 사용량 0)
        assert rep1["totals"]["bytes"] == ov["total_capacity_bytes"]
        fsids = {x["root_path"]: x["fsid"]["fs_total_bytes"] for x in rep1["roots"]}
        assert fsids[ra] == fsids[rn] > 0, fsids                    # 같은 FS 판별은 예측이 쓴 값으로 — 진행 중 0 으로 갈라지지 않음
        assert all(rep1["totals"][k] == rep0["totals"][k] for k in ("over90", "soon30", "full90")), (rep0["totals"], rep1["totals"])
        mc.execute("DELETE FROM scans WHERE id=?", (run,))
        mc.commit()
        # '지난주' 후보 중 가장 새 것이 찾기만 한 스캔이면 건너뛰고 그 앞의 스캔과 견준다
        fo = clone(s2, opt_find=json.dumps({"patterns": ["*"], "only": True}), scanned_bytes=0,
                   finished_at=float(mc.execute("SELECT finished_at FROM scans WHERE id=?", (s2,)).fetchone()[0]) + 3600)
        mc.execute("UPDATE scans SET id=? WHERE id=?", (s3 + 1000, s3))
        mc.commit()
        s3b = s3 + 1000
        x = [a for a in WR.collect(dd, mc, S)["roots"] if a["root_path"] == ra][0]
        assert x["scan_id"] == s3b and x["base"] and x["base"]["scan_id"] == s2 and x["change_why"] is None, (x["base"], x["change_why"], fo)
        prev = SV.prev_done_scan(mc, dict(mc.execute("SELECT * FROM scans WHERE id=?", (s3b,)).fetchone()))
        assert prev["id"] == s2, prev["id"]                          # 분석 리포트의 변화 기준도 찾기만 스캔을 건너뛴다
        mc.execute("DELETE FROM scans WHERE id=?", (fo,))
        mc.commit()
        # 기준 스캔의 DB 가 깨져도 보고 전체가 죽지 않는다 — 그 경로는 용량 · 예측은 그대로, 변화만 까닭
        bp = mc.execute("SELECT db_path FROM scans WHERE id=?", (s2,)).fetchone()[0]
        for suf in ("-wal", "-shm"):
            if os.path.exists(bp + suf):
                os.remove(bp + suf)
        with open(bp, "wb") as fh:
            fh.write(b"garbage" * 1000)
        x = [a for a in WR.collect(dd, mc, S)["roots"] if a["root_path"] == ra][0]
        assert x["delta"] is None and "견주지 못했습니다" in (x["change_why"] or "") and x["bytes"] > 0, x["change_why"]
        WR.text(WR.collect(dd, mc, S))
        mc.execute("DELETE FROM scans WHERE id=?", (s2,))
        mc.commit()
        # 예약: 이상한 기록 값 · 잠금 경합 · 기록을 못 쓸 때
        ctl.settings.update(notify_email="a@example.com", smtp_host="127.0.0.1", smtp_port=srv.server_address[1], smtp_tls=False)
        ctl.settings["weekly_report"] = dict(WR.DEFAULTS, on=True, weekday=(_dt.datetime.now().weekday() + 1) % 7, at="00:00", xlsx=False)
        assert WR.last_run_of({"last_run": "x"}) == 0.0 and WR.last_run_of({"last_run": float("nan")}) == 0.0
        assert WR.last_run_of({"last_run": 1e300}) == 0.0 and WR.last_run_of(None) == 0.0
        WR.save_state(dd, {"last_run": "x"})
        ctl.weekly_report_status()                                  # 예외 없이
        n0 = len(srv.box)
        ctl._wr_lock.acquire()                                      # '지금 보내기'가 도는 중
        try:
            ctl._check_weekly_report(time.time())
            time.sleep(0.5)
            assert len(srv.box) == n0 and WR.last_run_of(WR.load_state(dd)) == 0.0   # 슬롯을 기록하지 않고 넘긴다
        finally:
            ctl._wr_lock.release()
        ctl._check_weekly_report(time.time() + 20)                  # 다음 확인에 보낸다
        assert T16._until(lambda: len(srv.box) == n0 + 1 and WR.load_state(dd).get("last_ok") is not None, 60)
        assert WR.load_state(dd)["last_ok"] is True
        ctl._check_weekly_report(time.time() + 40)
        time.sleep(0.5)
        assert len(srv.box) == n0 + 1                               # 같은 슬롯은 한 번만
        # 기록 파일을 못 써도(디스크 가득 흉내 — .tmp 자리에 폴더) 20초마다 다시 보내지 않는다
        WR.save_state(dd, {})
        ctl._wr_mem_last_run = 0.0
        tmpd = os.path.join(dd, WR.STATE_FILE + ".tmp")
        os.mkdir(tmpd)
        try:
            assert WR.save_state(dd, {"a": 1}) is False
            n1 = len(srv.box)
            t = time.time()
            for i in range(3):
                ctl._check_weekly_report(t + 20 * i)
                time.sleep(0.6)
            assert T16._until(lambda: len(srv.box) == n1 + 1, 30)
            time.sleep(0.5)
            assert len(srv.box) == n1 + 1, len(srv.box) - n1
        finally:
            os.rmdir(tmpd)
        # 보기 전용 서버(웹 스캔 꺼짐) — 500 이 아니라 까닭
        view = SV.serve(dd, host="127.0.0.1", port=0, enable_scan=False)
        threading.Thread(target=view.serve_forever, daemon=True).start()
        vb = "http://127.0.0.1:%d" % view.server_address[1]
        for path in ("/api/report/weekly", "/api/report/weekly/xlsx"):
            with urllib.request.urlopen(vb + path, timeout=30) as resp:
                assert resp.status == 200 and json.loads(resp.read().decode())["ok"] is False, path
        mc.close()
    finally:
        srv.shutdown()
        for h in (httpd, view):
            if h is not None:
                h.shutdown()
                h.server_close()
        shutil.rmtree(d, ignore_errors=True)
    print("E3 주간 보고(합 · 기준 스캔 · 깨진 DB · 잠금 · 기록 못 씀 · 보기 전용) OK")



def check_f_second_review() -> None:
    """2.24.0 두 번째 리뷰: 재개한 스캔의 시작 시각 · 추세로 센 날이 지남 vs 잰 값으로 넘음 · 다른 파일시스템인 안쪽 경로 ·
    읽지 못한 조건 표시 · 잴 경로를 다 뺐을 때 마운트 기록 · 회차 중 뺀 경로 · 보내기 스레드 실패 · 끝날 때 다시 잰 사용량."""
    import types
    import test_regress_2_22_0 as T22
    from isilon_usage import ask as AK
    from isilon_usage import findfiles as FF
    from isilon_usage import mountspeed as MS
    from isilon_usage import portal as P
    from isilon_usage import scanner as SC
    day, now = 86400, time.time()
    with tempfile.TemporaryDirectory() as dd:
        M.init_manager(dd)
        mc = D.connect(M.manager_db_path(dd))
        try:
            # 재개한 스캔: 40일 전에 시작해 지금 새로 잰 70% — 잰 시각(fs_at)으로 센다(처음 시작한 시각이 아니다 → '이미 넘음' 아님)
            for i, t in enumerate((now - 3 * day, now - 2 * day)):
                T22._scan(mc, dd, "/A", "done", t, 10 ** 12 + i * 10 ** 11, fs_used=6 * 10 ** 12 + i * 10 ** 11)
            T22._scan(mc, dd, "/A", "sizing", now, 5, fs_used=7 * 10 ** 12,
                      extra={"started_at": now - 40 * day, "finished_at": None, "updated_at": now, "fs_at": now - 3600})
            fa = SV.forecast_capacity(mc, {"root_path": "/A"})
            # 지금 7 TB, 하루 +0.1 TB → 90%(9 TB)까지 약 20일
            assert 19.5 <= fa["days_to_90pct"] <= 20.5 and not fa["over90_now"] and abs(fa["fs_at"] - (now - 3600)) < 1, fa
            mc.execute("UPDATE scans SET fs_at=NULL WHERE root_path='/A' AND status='sizing'")   # 잰 시각이 없는 예전 기록
            mc.commit()
            fa2 = SV.forecast_capacity(mc, {"root_path": "/A"})
            assert 19.5 <= fa2["days_to_90pct"] <= 20.5, fa2              # 마지막 갱신 시각(처음 시작한 40일 전이 아님)
            # 정리한 뒤 멈춘 스캔(50%)이 예전 완료 스캔(95%)보다 새로 잰 값 — 새 값을 쓴다('이미 넘음'이 남지 않음)
            for i, t in enumerate((now - 9 * day, now - 8 * day)):
                T22._scan(mc, dd, "/E", "done", t, 10 ** 12 + i * 10 ** 10, fs_used=int(9.5e12))
            T22._scan(mc, dd, "/E", "paused", now - day, 5, fs_used=5 * 10 ** 12, extra={"finished_at": None, "fs_at": now - day})
            fe = SV.forecast_capacity(mc, {"root_path": "/E"})
            assert not fe["over90_now"] and fe["fs_used_bytes"] == 5 * 10 ** 12, fe
            # 85% 로 잰 지 30일 — 추세로 센 날이 지났다: 0 이지만 잰 값으로 넘은 것은 아니다
            for i, t in enumerate((now - 31 * day, now - 30 * day)):
                T22._scan(mc, dd, "/B", "done", t, 10 ** 12 + i * 10 ** 11, fs_used=int(8.4e12) + i * 10 ** 11)
            fb = SV.forecast_capacity(mc, {"root_path": "/B"})
            assert fb["days_to_90pct"] == 0.0 and fb["days_to_full"] == 0.0 and not fb["over90_now"] and not fb["full_now"], fb
            # 잰 값으로 넘음 — 늘지 않아도
            for i, t in enumerate((now - 3 * day, now - day)):
                T22._scan(mc, dd, "/C", "done", t, 10 ** 12, fs_used=int(9.5e12))
            fcc = SV.forecast_capacity(mc, {"root_path": "/C"})
            assert fcc["days_to_90pct"] == 0.0 and fcc["over90_now"] and not fcc["full_now"] and fcc["days_to_full"] is None, fcc
            # 추세가 아직 없어도(한 번 스캔) 잰 값으로 넘은 것은 준다
            T22._scan(mc, dd, "/D", "done", now - day, 10 ** 12, fs_used=10 ** 13)
            fd = SV.forecast_capacity(mc, {"root_path": "/D"})
            assert not fd["enough"] and fd["full_now"] and fd["days_to_full"] == 0.0, fd
        finally:
            mc.close()
    assert "full_now" in SV.FORECAST_KEYS
    # 표기: 화면 · 보고 · 질의응답 — 0 일은 잰 값이면 '이미', 아니면 '예상일 지남'
    assert WR._days_text(0.0, now, True) == "이미" and WR._days_text(0.0, now, False) == "예상일 지남"
    det = {"forecast": dict(fb, ok=True)}
    orig_nd = AK._need_detail
    try:
        AK._need_detail = lambda data: det
        a1 = AK._h_forecast("언제 가득 차? 예측", {})["answer"]
        det["forecast"] = dict(fcc, ok=True, growth_per_day=-5)
        a2 = AK._h_forecast("언제 가득 차? 예측", {})["answer"]
    finally:
        AK._need_detail = orig_nd
    assert "약 0일" not in a1 and "예상일 지남" in a1 and "이미 넘음" not in a1, a1
    assert "약 0일" not in a2 and "FS 90%: **이미 넘음**" in a2, a2
    dash, ptl = _read("dashboard.html"), _read("portal.html")
    assert "_when(fc.days_to_90pct, fc.over90_now)" in dash and "fc.full_now ?" in dash and "f.cond_bad ?" in dash
    assert 'measured ? "이미 넘음" : "예상일 지남"' in ptl and "x.cond_bad?" in ptl and "x.full_now)" in ptl
    # 포탈: 안쪽 경로라도 다른 파일시스템이면 칩에 센다 · 같은 파일시스템이면 한 번만
    f95 = P._sanitize_forecast({"points": 3, "enough": True, "growth_per_day": 1e9, "days_to_90pct": 0, "days_to_full": 3,
                                "fs_total_bytes": 5 * 10 ** 12, "fs_used_bytes": int(4.8e12), "full_now": "yes"})
    assert f95["full_now"] is False and P._sanitize_forecast(dict(f95, full_now=True))["full_now"] is True
    with tempfile.TemporaryDirectory() as pd:
        pc = P.PortalController(pd)
        pc.nodes = [T22._node("A", "http://h:1")]
        outer = dict(T22._root("/mnt", 400, 900, used_pct=50))
        other = dict(T22._root("/mnt/nas2", 1, 5, used_pct=95), nested_in="/mnt")
        other["forecast"] = dict(other["forecast"], fs_total_bytes=5 * 10 ** 12, fs_used_bytes=int(4.75e12))
        same = dict(T22._root("/mnt/sub", 400, 900, used_pct=50), nested_in="/mnt")
        deep = dict(T22._root("/mnt/nas2/proj", 2, 6, used_pct=95), nested_in="/mnt")   # 세 단계 — nas2 와 같은 FS
        deep["forecast"] = dict(deep["forecast"], fs_total_bytes=5 * 10 ** 12, fs_used_bytes=int(4.75e12))
        pc._cache = {"A": {"online": True, "ts": now, "overall": P._sanitize_overall({"roots": [outer, other, same, deep]})}}
        t = pc.capacity_forecast()["totals"]
        assert t["over90"] == 1 and t["full90"] == 1, t                  # /mnt/nas2 · proj 는 하나, /mnt · /mnt/sub 도 하나
        other2 = dict(other, root_path="/x/nas2", nested_in=None, fs_source="isilon-b:/ifs/b")
        deep2 = dict(deep, root_path="/y/proj", nested_in=None, fs_source="isilon-b:/ifs/b")
        deep2["forecast"] = dict(deep2["forecast"], fs_used_bytes=int(4.5e12))   # 숫자가 조금 달라도 마운트 출처가 같으면 같은 FS
        pc._cache = {"A": {"online": True, "ts": now, "overall": P._sanitize_overall({"roots": [other2, deep2]})}}
        assert pc.capacity_forecast()["totals"]["over90"] == 1
    fsr = [{"fs_total_bytes": 10, "fs_used_bytes": 9, "fs_source": "a", "k": 1}, {"fs_total_bytes": 10, "fs_used_bytes": 9, "k": 1},
           {"fs_total_bytes": 20, "fs_used_bytes": 1, "k": 1}, {"fs_total_bytes": 0, "k": 1}, {"fs_total_bytes": 0, "k": 0}]
    assert M.fs_count(fsr, lambda x: x["k"]) == 3 and M.fs_capacity(fsr) == (30, 10)   # 같은 판별 · 합계는 예전 그대로
    # 찾기: 읽지 못한 조건 → 화면 · 포탈에 cond_bad 와 그 글
    sp = {"patterns": ["a"], "case": True, "mode": "exact", "period": "garbage", "size": None, "owner": None}
    sc = FF.shown_cond(sp)
    assert sc["cond_bad"] is True and sc["period"] is None and "읽지 못한 기간 조건" in FF.extra_cond_text(sp)
    pf = P._sanitize_find({"patterns": ["a"], "n": [0], "cond_bad": True, "cond_text": FF.extra_cond_text(sp)[3:]})
    assert pf["cond_bad"] is True and "읽지 못한" in pf["cond_text"], pf
    assert P._sanitize_find({"patterns": ["a"], "n": [0], "cond_bad": "1"})["cond_bad"] is False
    # 마운트: 잴 경로를 다 빼 회차가 돌지 않아도(예약 꺼짐) 기록을 지운다 → 다시 넣어도 거짓 '다시 연결됨' 없음
    with tempfile.TemporaryDirectory() as d:
        st = {"mount_bases": ["/m"], "mount_speed": {"interval_min": 0}}
        sent = []
        ms = MS.MountSpeed(d, settings=lambda: st, notify=sent.append)

        def add(ts, err, p="/m"):
            ms._insert([{"ts": ts, "path": p, "error": err, "skipped": None, "lat": None if err else 1.0}])
        add(now - 41 * day, "x")
        add(now - 40 * day, "x")
        ms._check_alerts(ms.targets())
        assert [x["event"] for x in sent] == ["mount_speed_down"], sent
        st["mount_bases"] = []
        assert ms.start().get("ok") is False                     # 잴 경로가 없어 시작 거절 — 그래도 기록은 지운다
        st["mount_bases"] = ["/m"]
        ms.tick(now)
        st["mount_bases"] = []
        ms.tick(now)                                             # 예약이 꺼져 있어도(주기 0) 정리
        c = ms._conn()
        try:
            assert c.execute("SELECT COUNT(*) FROM down_alerts").fetchone()[0] == 0
        finally:
            c.close()
        st["mount_bases"] = ["/m"]
        add(now, None)
        ms._check_alerts(ms.targets())
        assert [x["event"] for x in sent] == ["mount_speed_down"], sent
        # 회차 도중에 잴 목록에서 뺀 경로는 판정하지 않는다(뺀 경로의 알림 · 기록을 되살리지 않음)
        add(now - 41 * day, "x", "/gone")
        add(now - 40 * day, "x", "/gone")
        ms._check_alerts(["/m", "/gone"])
        assert [x["event"] for x in sent] == ["mount_speed_down"], sent
    # 주간 보고: 보내기 스레드를 못 띄우면 슬롯 기록을 되돌리고 잠금을 푼다(그 주 보고를 잃지 않음)
    with tempfile.TemporaryDirectory() as d:
        ctl = SV.ScanController.__new__(SV.ScanController)
        ctl.data_dir, logs = d, []
        ctl.settings = {"weekly_report": dict(WR.DEFAULTS, on=True, weekday=(_dt.datetime.now().weekday() + 1) % 7, at="00:00")}
        ctl._wr_lock, ctl._wr_state_lock, ctl._wr_mem_last_run, ctl._log = threading.Lock(), threading.Lock(), 0.0, logs.append
        WR.save_state(d, {"last_run": 5.0})

        def boom(*a, **k):
            raise RuntimeError("can't start new thread")
        orig_th = SV.threading
        try:
            SV.threading = types.SimpleNamespace(Thread=boom)
            ctl._check_weekly_report(time.time())
        finally:
            SV.threading = orig_th
        assert ctl._wr_lock.acquire(False) and ctl._wr_mem_last_run == 0.0 and WR.load_state(d)["last_run"] == 5.0, logs
        ctl._wr_lock.release()
        assert any("시작하지 못했습니다" in x for x in logs), logs
    # 스캐너(스레드 방식): 끝날 때 파일시스템 사용량을 다시 잰다 — 끝난 시각 = 잰 시각
    with tempfile.TemporaryDirectory() as d:
        root = os.path.join(d, "r")
        _mk(root + "/a", 10)
        dbp = os.path.join(d, "s.db")
        D.init_db(dbp)
        calls = []
        orig = SC.Scanner._statvfs

        def fake(self):
            calls.append(1)
            return (10 ** 12, (100 if len(calls) == 1 else 700) * 10 ** 9, 10 ** 12 - (100 if len(calls) == 1 else 700) * 10 ** 9)

        class Unmounted(SC.Scanner):          # 끝날 때 NAS 가 풀려 마운트 폴더(다른 장치)만 남은 흉내
            def _finish(self, conn, status):
                self._root_dev = -1
                return super()._finish(conn, status)
        try:
            SC.Scanner._statvfs = fake
            sc1 = SC.Scanner(dbp, root, batch_size=2)
            rid = sc1.run()
            calls.clear()
            sc2 = Unmounted(dbp, root, batch_size=2)
            rid2 = sc2.run()
        finally:
            SC.Scanner._statvfs = orig
        c = D.connect(dbp)
        try:
            run, run2 = D.get_run(c, rid), D.get_run(c, rid2)
        finally:
            c.close()
        assert run["status"] == "done" and run["fs_used_bytes"] == 700 * 10 ** 9 and sc1._fs_at and time.time() - sc1._fs_at < 60
        assert run2["status"] == "done" and run2["fs_used_bytes"] == 100 * 10 ** 9, dict(run2)   # 다른 장치의 숫자는 쓰지 않음
    print("F 두 번째 리뷰(예측 시각 · 예상일 지남 · 안쪽 파일시스템 · 읽지 못한 조건 · 마운트 · 스레드 실패 · 끝날 때 사용량) OK")


def main() -> int:
    check_a_settings_schedule()
    check_b_empty()
    check_bc_collect_server()
    check_d_ui_docs()
    check_e1_find_conditions()
    check_e2_forecast_portal_mounts()
    check_e3_weekly()
    check_f_second_review()
    print("2.24.0 회귀: 전부 통과")
    return 0


if __name__ == "__main__":
    sys.exit(main())
