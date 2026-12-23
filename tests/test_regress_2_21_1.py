#!/usr/bin/env python3
"""2.21.1 회귀 — 마운트 끊김 · 다시 연결됨 알림.

사용자 요청: 추천 기능 1번 "마운트 끊김·응답 없음 알림"(2.21.0 은 '느림'만 알렸다 — 끊긴 동안은 값이 없어 느림 판정이
아무것도 알리지 못했다).

  A  판정: 두 번 잇달아 재지 못하면 끊김 한 번 · 세 번째도 다시 알리지 않음 · 건너뛴 줄은 끊김을 끊지 않음
     · 다시 재지면 '다시 연결됨' 한 번 · 한 번만 실패하면 알리지 않음 · 끄면 상태만 남기고 알리지 않음
  B  요약·포탈: 엣지 요약의 down · down_since · 포탈 정리(2.21.0 엣지는 키가 없어 False) · 합계(끊긴 법인의 값은 빼고)
  C  서버 알림 제목(‘마운트 연결’) · 설정 검사 · 화면 구조 · 영어 · 버전 · 문서
"""
import os
import sys
import tempfile
import time
import types

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, REPO)

from isilon_usage import __version__                    # noqa: E402
from isilon_usage import mountspeed as M                # noqa: E402
from isilon_usage import notify as NT                   # noqa: E402
from isilon_usage import portal as P                    # noqa: E402
from isilon_usage import server as SV                   # noqa: E402

M.ROOT_FS_OK = True     # (시험의 임시 폴더는 루트 파일시스템에 있다 — 2.21.0 시험과 같은 이유)


def _read(name) -> str:
    with open(os.path.join(REPO, name), encoding="utf-8") as fh:
        return fh.read()


def _ms(d, mounts, extra=None, notes=None):
    st = {"mount_bases": list(mounts), "mount_speed": dict(extra or {})}
    return M.MountSpeed(d, settings=lambda: st, notify=(notes.append if notes is not None else None),
                        log=lambda m: None), st


def _row(path, ts, error=None, skipped=None, lat=1.0):
    r = {"ts": ts, "path": path, "trig": "auto", "dur": 1.0}
    if skipped:
        r["skipped"] = skipped
    elif error:
        r["error"] = error
    else:
        r.update(lat=lat, ls=3000.0, ls_n=5000)
    return r


def check_a_judge() -> None:
    with tempfile.TemporaryDirectory() as td:
        a = "/mnt/nas_a"
        notes = []
        ms, st = _ms(td, [a], notes=notes)
        t = time.time() - 3600
        ms._insert([_row(a, t), _row(a, t + 60)])
        ms._check_alerts([a])
        assert notes == []
        # 한 번만 실패 → 알리지 않음(일시적인 실패에 울리지 않게)
        ms._insert([_row(a, t + 120, error="응답 없음(180초 넘음)")])
        ms._check_alerts([a])
        assert notes == [], notes
        assert ms.mount_summary(a)["down"] is False and ms.mount_summary(a)["state"] == "error"
        # 건너뛴 줄(스캔 중)은 끊김의 흐름을 끊지 않는다 → 두 번째 실패에서 끊김
        ms._insert([_row(a, t + 180, skipped="scan"), _row(a, t + 240, error="마운트되어 있지 않음 — 루트 파일시스템")])
        ms._check_alerts([a])
        assert len(notes) == 1 and notes[0]["event"] == "mount_speed_down", notes
        assert "2번 잇달아 재지 못했습니다" in notes[0]["text"] and "마운트되어 있지 않음" in notes[0]["text"], notes[0]
        assert abs(notes[0]["since"] - (t + 120)) < 1e-6, "끊김이 시작된 첫 실패 시각"
        s = ms.mount_summary(a)
        assert s["down"] is True and abs(s["down_since"] - (t + 120)) < 1e-6 and s["state"] == "error"
        # 세 번째 실패 — 다시 알리지 않는다
        ms._insert([_row(a, t + 300, error="응답 없음(180초 넘음)")])
        ms._check_alerts([a])
        assert len(notes) == 1, notes
        # 다시 재지면 '다시 연결됨' 한 번(한 번 성공으로 충분 — 재졌다는 것이 곧 연결됨)
        ms._insert([_row(a, t + 360)])
        ms._check_alerts([a])
        assert len(notes) == 2 and notes[1]["event"] == "mount_speed_up" and "다시 재집니다" in notes[1]["text"], notes
        ms._check_alerts([a])
        assert len(notes) == 2
        assert ms.mount_summary(a)["down"] is False and ms.mount_summary(a)["down_since"] is None
        # 끄면 상태는 남기되 알리지 않는다(켜면 다음 변화부터 알림)
        st["mount_speed"] = {"alert_down": False}
        ms._insert([_row(a, t + 420, error="x"), _row(a, t + 480, error="x")])
        ms._check_alerts([a])
        assert len(notes) == 2 and ms.mount_summary(a)["down"] is True, notes
        # 한 번도 잰 적이 없는 마운트 · 기록이 하나뿐 → 아무 일도 없음
        b = "/mnt/nas_b"
        ms._insert([_row(b, t, error="경로가 없거나 폴더가 아님")])
        ms._check_alerts([b, "/mnt/never"])
        assert len(notes) == 2
        # 느림 판정과 따로 — 느림 알림이 꺼져 있어도 끊김 알림은 간다
        notes2 = []
        ms2, _ = _ms(os.path.join(td, "z"), [a], extra={"alert": False}, notes=notes2)
        os.makedirs(os.path.join(td, "z"), exist_ok=True)
        ms2._insert([_row(a, t, error="x"), _row(a, t + 60, error="x")])
        ms2._check_alerts([a])
        assert [n["event"] for n in notes2] == ["mount_speed_down"], notes2
    print("[A] OK  두 번 잇달아 실패 → 끊김 한 번 · 건너뜀은 흐름 유지 · 다시 재지면 연결됨 · 한 번 실패는 조용히 · 끄기 · 느림 알림과 따로")


def check_b_summary_portal() -> None:
    with tempfile.TemporaryDirectory() as td:
        a = "/mnt/nas_a"
        ms, _ = _ms(td, [a])
        t = time.time() - 600
        ms._insert([_row(a, t, error="응답 없음"), _row(a, t + 60, error="응답 없음")])
        ms._check_alerts([a])
        ps = ms.portal_summary()
        m0 = ps["mounts"][0]
        assert m0["down"] is True and m0["down_since"] and m0["error"] == "응답 없음" and m0["state"] == "error", m0
    s = P._sanitize_mount_speed({"mounts": [{"path": "/m", "state": "error", "down": True, "down_since": 1.7e9,
                                             "error": "x" * 999},
                                            {"path": "/n", "state": "ok", "down": "yes"},     # 참/거짓이 아님 → False
                                            {"path": "/o", "state": "ok"}]})               # 2.21.0 엣지(키 없음)
    assert s["mounts"][0]["down"] is True and s["mounts"][0]["down_since"] == 1.7e9 and len(s["mounts"][0]["error"]) == 300
    assert s["mounts"][1]["down"] is False and s["mounts"][2]["down"] is False and s["mounts"][2]["error"] is None
    with tempfile.TemporaryDirectory() as pd:
        pc = P.PortalController(pd)
        now = time.time()

        def mnt(path, down=False):
            met = {k: {"last": 1.0, "avg24": 1.0, "avg7": 1.0, "avg30": 1.0, "n7": 10, "slow": False} for k in P.MS_METRICS}
            return {"path": path, "state": "error" if down else "ok", "last_ts": now - 100, "since": None, "metrics": met,
                    "down": down, "down_since": (now - 3600) if down else None, "error": "응답 없음" if down else None}
        pc.nodes = [{"id": "A", "region": "KR", "url": "http://10.0.0.1:8080", "enabled": True},
                    {"id": "B", "region": "US", "url": "http://10.0.0.2:8080", "enabled": True}]
        pc._cache = {
            "A": {"online": True, "ts": now, "edge_now": now - 7200, "version": "2.21.1",
                  "overall": {"roots": [], "mount_speed": {"at": now, "interval_min": 30, "mounts": [mnt("/x", True), mnt("/y")]}}},
            "B": {"online": False, "ts": now - 86400, "version": "2.21.1",
                  "overall": {"roots": [], "mount_speed": {"at": now, "interval_min": 30, "mounts": [mnt("/z", True)]}}},
        }
        o = pc.mount_speed_overview()
        assert o["totals"]["down"] == 1, "연결이 끊긴 법인(B)의 마지막 값은 '지금 끊김'으로 세지 않는다"
        ra = next(r for r in o["nodes"] if r["id"] == "A")
        assert abs(ra["mounts"][0]["down_since"] - (now - 3600 + 7200)) < 1, "끊긴 시각도 포탈 시계로 옮긴다"
    print("[B] OK  엣지 요약의 끊김 · 포탈 정리(구버전·이상한 값) · 합계(연결 끊긴 법인은 뺌) · 시계 보정")


def check_c_server_ui_docs() -> None:
    sent = []
    real = NT.send_email, NT.send
    NT.send_email = lambda st, subj, body, **kw: sent.append(("mail", subj)) or True
    NT.send = lambda url, payload, **kw: sent.append(("hook", payload.get("text"))) or True
    try:
        fake = types.SimpleNamespace(settings={"notify_webhook": "http://127.0.0.1:9/h", "notify_email": "a@example.com"})
        SV.ScanController._mspeed_notify(fake, {"event": "mount_speed_down", "path": "/m", "text": "/m 를 2번 잇달아 재지 못했습니다"})
        SV.ScanController._mspeed_notify(fake, {"event": "mount_speed_slow", "path": "/m", "text": "/m 가 평소보다 느립니다"})
    finally:
        NT.send_email, NT.send = real
    subj = [s for k, s in sent if k == "mail"]
    assert subj[0].startswith("[isilon_usage] 마운트 연결: ") and subj[1].startswith("[isilon_usage] 마운트 속도: "), subj
    assert any(k == "hook" and s.startswith("[isilon_usage] /m 를 2번") for k, s in sent), sent
    assert M.DEFAULTS["alert_down"] is True
    assert M.validate_settings({"alert_down": False}) is None and M.validate_settings({"alert_down": 1})
    assert M.normalize_settings({"alert_down": False})["alert_down"] is False
    assert M.normalize_settings({"alert_down": "no"})["alert_down"] is True
    h = _read("isilon_usage/dashboard.html")
    assert 'id="msAd"' in h and "alert_down: $(\"msAd\").checked" in h and "의 연결이 끊겼습니다" in h
    ph = _read("isilon_usage/portal.html")
    assert "연결 끊긴 마운트" in ph and "t.down" in ph
    en = _read("isilon_usage/i18n_en.js")
    for k in ("의 연결이 끊겼습니다", "마운트가 끊기면 알림"):
        assert '"%s":' % k in en, k
    v = tuple(int(x) for x in __version__.split(".")[:3])
    assert v >= (2, 21, 1), __version__
    ch = _read("CHANGELOG.md")
    assert "## [2.21.1]" in ch and "끊김" in ch.split("## [2.21.1]")[1].split("## [")[0]
    assert "mount_speed_down" in _read("docs/USER_GUIDE.md")
    print("[C] OK  알림 제목(마운트 연결) · 웹훅 · 설정 검사 · 화면 · 포탈 · 영어 · 버전 · 문서")


SECTIONS = [check_a_judge, check_b_summary_portal, check_c_server_ui_docs]

if __name__ == "__main__":
    for f in SECTIONS:
        f()
    print("모든 테스트 통과 ✅")
