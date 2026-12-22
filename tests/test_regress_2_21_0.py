#!/usr/bin/env python3
"""2.21.0 회귀 — 마운트 속도(엣지 '도구 → 마운트 속도') + 포탈 '비교'의 법인별 마운트 속도.

사용자 요청: "마운트한 디렉터리의 속도 체크하는 기능 추가, 주기적으로 속도 체크해서 평균 속도 내는 기능도 추가"
→ 시안 확인 → "다른 법인과 비교하는 기능을 중앙 포탈에 넣어줘" → "둘 다 구현".

  A  측정 엔진(임시 폴더): 네 가지 값 · 임시 파일을 남기지 않음 · 블록마다 다른 내용(압축·중복 제거 방지)
     · 읽기 전용이면 쓰기 건너뜀 · 남은 임시 파일은 이 서버 것 중 1시간 넘은 것만 지움 · 없는 경로는 오류 문구
  B  기록·판정·알림·예약: 평소(7일 평균) 대비 느림 · 기준 쌓는 중 · 두 번 잇달아 느리면 한 번 알림 · 회복 알림
     · 작업 중이면 건너뛴 줄 · 주기 경계 · 이미 도는 중 409 · 응답 없는 마운트는 시간 상한 뒤 다음으로 · 보관 기간
  C  엣지 서버: 읽기 API · 지금 측정(로그인 없이) · 측정 대상이 아닌 경로 404 · 개요(overall)에 요약 · 설정 검사와 부분 저장
  D  포탈: 엣지 값 정리(이상한 값 거름) · 법인별 종합(구버전·연결 끊김·꺼짐·같은 엣지 중복) · 엣지 시계 차이 보정
     · 겹쳐 보기 대리 요청(실제 엣지에서) · 잘못된 요청
  E  화면 구조(단일 소스: 표·알림 줄·자세히가 같은 요약 하나 · 포탈 카드·표·겹쳐 보기가 같은 종합 하나) · 영어 · 버전 · 문서
"""
import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import types
import urllib.error
import urllib.request

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, REPO)

from isilon_usage import __version__                    # noqa: E402
from isilon_usage import mountspeed as M                # noqa: E402
from isilon_usage import portal as P                    # noqa: E402
from isilon_usage import server as SV                   # noqa: E402
from isilon_usage import settings as setmod             # noqa: E402

# 시험의 임시 폴더는 이 서버의 루트 파일시스템(/)에 있다 — 운영에서는 '마운트되어 있지 않음'으로 보는 곳이라 시험에서만 허용한다
# ('마운트되어 있지 않음' 판정 자체는 check_a_review 에서 따로 본다)
M.ROOT_FS_OK = True


def _read(name) -> str:
    with open(os.path.join(REPO, name), encoding="utf-8") as fh:
        return fh.read()


def _tree(root, n=300):
    for i in range(n):
        d = os.path.join(root, "d%02d" % (i % 12))
        os.makedirs(d, exist_ok=True)
        open(os.path.join(d, "f%d" % i), "w").close()


def _ms(d, mounts, extra=None, busy=None, notes=None):
    st = {"mount_bases": list(mounts), "mount_speed": dict(extra or {})}
    return M.MountSpeed(d, settings=lambda: st, busy=busy or (lambda: None),
                        notify=(notes.append if notes is not None else None), log=lambda m: None), st


# ---------------------------------------------------------------- A
def check_a_engine() -> None:
    assert M.DEFAULTS["wr"] is False and M.DEFAULTS["rd"] is False, "쓰기·읽기는 기본 꺼짐(운영 NAS 에 파일을 쓴다)"
    assert M.DEFAULTS["interval_min"] == 30 and M.DEFAULTS["write_mb"] == 256
    assert M.validate_settings({"interval_min": 7}) and M.validate_settings({"write_mb": 300})
    assert M.validate_settings({"alert_pct": 99}) and M.validate_settings({"wr": "yes"})
    assert M.validate_settings({"paths": ["relative"]}) and M.validate_settings({"nope": 1})
    assert M.validate_settings({"interval_min": False}) and M.validate_settings({"write_mb": 64.0}), "참/거짓·소수는 받지 않는다"
    assert M.validate_settings({"interval_min": 10, "wr": True, "paths": ["/mnt/a"]}) is None
    n = M.normalize_settings({"interval_min": 7, "write_mb": 64, "keep_days": 5, "wr": True})
    assert n["interval_min"] == 30 and n["write_mb"] == 64 and n["keep_days"] == 90 and n["wr"] is True
    with tempfile.TemporaryDirectory() as td:
        _tree(td, 300)
        r = M.measure(td, dict(M.DEFAULTS, wr=True, rd=True, write_mb=64))
        assert r["error"] is None, r
        for k in ("lat", "ls", "wr", "rd"):
            assert isinstance(r[k], float) and r[k] > 0, (k, r)
        assert r["ls_n"] >= 300, r
        assert not os.path.exists(os.path.join(td, M.TMP_DIR)), "잰 뒤 임시 폴더를 지운다"
        # 블록마다 다른 내용 — 8KB 단위로 같은 덩어리가 두 번 나오지 않는다(NAS 압축·중복 제거가 값을 부풀리지 않게)
        got = []
        real_write = os.write

        def cap(fd, b):
            got.append(bytes(b))
            return real_write(fd, b)
        os.write = cap
        try:
            M.probe_write_read(td, 4, True, False)
        finally:
            os.write = real_write
        data = b"".join(got)
        assert len(data) == 4 << 20
        blocks = [data[i:i + 8192] for i in range(0, len(data), 8192)]
        assert len(set(blocks)) == len(blocks), "같은 8KB 블록이 다시 나왔다"
        # 읽기 전용 마운트 → 쓰기·읽기 건너뜀(파일을 만들지 않는다)
        real_statvfs = M.os.statvfs
        M.os.statvfs = lambda p: types.SimpleNamespace(f_flag=os.ST_RDONLY)
        try:
            r = M.measure(td, dict(M.DEFAULTS, wr=True, rd=True, write_mb=64))
        finally:
            M.os.statvfs = real_statvfs
        assert r["wr"] is None and r["rd"] is None and r["note"] == "읽기 전용 마운트" and r["ls"], r
        assert not os.path.exists(os.path.join(td, M.TMP_DIR))
        # 남은 임시 파일: 이 서버 것 중 1시간 넘은 것만 지운다(다른 엣지가 지금 쓰는 것은 그대로)
        tdir = os.path.join(td, M.TMP_DIR)
        os.mkdir(tdir)
        host = socket.gethostname()[:40]
        old, new, other = ("probe-%s-old.bin" % host, "probe-%s-new.bin" % host, "probe-otherhost-x.bin")
        for nm in (old, new, other):
            open(os.path.join(tdir, nm), "wb").close()
        past = time.time() - 7200
        os.utime(os.path.join(tdir, old), (past, past))
        os.utime(os.path.join(tdir, other), (past, past))
        assert M.cleanup_leftovers(td) == 1
        assert sorted(os.listdir(tdir)) == sorted([new, other])
    # 끝없이 긴 맨 위 폴더(파일 수백만인 납작한 마운트) · lstat 이 계속 실패하는 항목 — 정한 시간 안에 끝나야 한다
    #  (만들며 잡은 것: 처음에는 맨 위 목록을 시간 제한 없이 다 읽었고, lstat 이 실패하면 시간을 보지 않았다)
    class _E:
        def __init__(self, i):
            self.name, self.path = "f%d" % i, "/nonexistent/f%d" % i

        def is_dir(self, follow_symlinks=True):
            return False

    class _It:
        def __iter__(self):
            i = 0
            while True:
                i += 1
                yield _E(i)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False
    real_scandir = M.os.scandir
    M.os.scandir = lambda p: _It()
    try:
        t0 = time.time()
        r = M.probe_list("/fake", seconds=0.6)
        took = time.time() - t0
    finally:
        M.os.scandir = real_scandir
    assert took < 2.0 and r["n"] == 0 and r["fps"] is None, (took, r)
    r = M.measure("/nonexistent/x/y", M.DEFAULTS)
    assert r["error"] == "경로가 없거나 폴더가 아님" and r["lat"] is None
    mi = M.mount_info("/proc/self")
    assert mi["fstype"] == "proc" and mi["point"] == "/proc", mi
    print("[A] OK  네 가지 값 · 임시 파일 정리 · 블록 중복 없음 · 읽기 전용 건너뜀 · 남은 파일 정리 · 없는 경로 · 마운트 정보")


def check_a_review() -> None:
    """독립 리뷰(2.21.0)가 찾은 것 — 고치기 전에는 모두 실패하던 경우."""
    host = socket.gethostname()[:40]
    with tempfile.TemporaryDirectory() as base:
        td, outside = os.path.join(base, "nas"), os.path.join(base, "outside")
        os.mkdir(td)
        os.mkdir(outside)
        _tree(td, 50)
        # 1) NAS 가 풀려 마운트 지점이 루트 파일시스템의 빈 폴더로 남으면 재지 않는다(이 서버 디스크 값이 NAS 값으로 쌓이지 않게)
        mf = os.path.join(base, "mounts")
        with open(mf, "w") as fh:
            fh.write("/dev/vda / ext4 rw 0 0\nnas:/ifs/x /mnt/nas nfs4 rw 0 0\n")
        M.ROOT_FS_OK = False
        real_mi = M.mount_info
        try:
            assert M.not_mounted("/mnt/nas/sub", mf) is False and M.not_mounted("/mnt/nasX", mf) is True
            assert M.not_mounted("/", mf) is False
            M.mount_info = lambda p, mfile="/proc/self/mounts": real_mi(p, mf)
            r = M.measure(td, dict(M.DEFAULTS, wr=True, rd=True, write_mb=64))
            assert r["error"].startswith("마운트되어 있지 않음") and r["lat"] is None and r["wr"] is None, r
            assert not os.path.exists(os.path.join(td, M.TMP_DIR)), "쓰지도 않는다"
        finally:
            M.mount_info = real_mi
            M.ROOT_FS_OK = True
        # 2) 임시 폴더가 심볼릭 링크면 따라가 마운트 밖에 쓰지 않고, 정리도 링크 너머를 지우지 않는다
        #    3) 쓰기·읽기만 실패하면 지연·목록 읽기 값은 그대로(예전에는 행 전체가 오류)
        os.symlink(outside, os.path.join(td, M.TMP_DIR))
        old = os.path.join(outside, "probe-%s-old.bin" % host)
        open(old, "wb").close()
        past = time.time() - 7200
        os.utime(old, (past, past))
        r = M.measure(td, dict(M.DEFAULTS, wr=True, rd=True, write_mb=64))
        assert r["error"] is None and r["lat"] and r["ls"] and r["wr"] is None and r["rd"] is None, r
        assert "쓰기·읽기 못 함" in r["note"], r
        assert os.listdir(outside) == [os.path.basename(old)], "링크 너머에 쓰거나 지우지 않는다"
        assert M.cleanup_leftovers(td) == 0 and os.path.exists(old)
        os.unlink(os.path.join(td, M.TMP_DIR))
        # 4) 시간 상한을 넘기면 거기까지 쓴 양으로 계산하고 메모(읽기는 건너뜀) — 예전에는 상한 없이 끝까지 써 '응답 없음'
        t0 = time.time()
        w = M.probe_write_read(td, 1024, True, True, deadline=time.time() + 0.05)
        assert time.time() - t0 < 20, "상한 뒤 곧 멈춘다"
        assert "시간 안에 다 쓰지 못함" in w["note"] and "읽기는 건너뜀" in w["note"] and w["rd"] is None, w
        assert not os.path.exists(os.path.join(td, M.TMP_DIR)), "멈춰도 임시 파일을 지운다"
        # 5) 기록 DB 가 깨져도 서버 기동(MountSpeed 생성)을 막지 않는다 — 옆으로 치우고 새로
        dd = os.path.join(base, "data")
        os.mkdir(dd)
        with open(os.path.join(dd, "mountspeed.db"), "wb") as fh:
            fh.write(b"this is not a database" * 400)
        logs = []
        ms = M.MountSpeed(dd, settings=lambda: {"mount_bases": [td]}, log=logs.append)
        assert any(n.startswith("mountspeed.db.corrupt-") for n in os.listdir(dd)) and logs, os.listdir(dd)
        ms._insert([{"ts": time.time(), "path": td, "lat": 1.0}])
        assert len(ms.recent(td)) == 1
        # 6) 판정할 지표가 하나도 없으면(7일 기준 부족) '회복' 알림을 보내지 않는다 — 예전에는 not any([]) 로 회복
        notes = []
        ms6, _ = _ms(os.path.join(base, "d6"), [td], notes=notes)
        c = ms6._conn()
        with c:
            c.execute("INSERT INTO alerts(path,slow,since,at) VALUES(?,?,?,?)", (td, 1, time.time() - 600, time.time() - 600))
        c.close()
        ms6._insert(_rows(td, time.time(), 2, rd=10.0, step=60))
        ms6._check_alerts([td])
        assert notes == [], notes
        # 7) 예약 측정은 경계에서 서버마다 정해진 만큼 늦춘다(여러 엣지가 같은 NAS 를 같은 순간에 재지 않게)
        ms6._jitter_frac = 0.999
        assert ms6.jitter(1800) == 179.8 and ms6.jitter(21600) == 299.7 and ms6.jitter(600) == 59.9
        ms6._jitter_frac = 0.0
        assert ms6.jitter(1800) == 0.0
        # 8) 상태 조회가 응답 없는 마운트 목록을 복사해 읽는다(측정 스레드가 바꾸는 중에 RuntimeError 가 나지 않게)
        assert "list(self._hung.items())" in _read("isilon_usage/mountspeed.py")
    print("[A2] OK 리뷰 반영 — 마운트 풀림 · 심볼릭 링크 · 쓰기 실패와 다른 값 · 시간 상한 · 깨진 DB · 거짓 회복 · 서버마다 늦춤")


# ---------------------------------------------------------------- B
def _rows(path, now, n, rd=500.0, lat=1.0, step=1800, start_ago=None, **kw):
    t = now - (start_ago if start_ago is not None else n * step)
    out = []
    for i in range(n):
        out.append(dict({"ts": t + i * step, "path": path, "lat": lat, "ls": 3000.0, "ls_n": 5000, "rd": rd, "wr": rd * 0.7,
                         "trig": "auto", "dur": 1.0}, **kw))
    return out


def check_b_stats_alerts_schedule() -> None:
    with tempfile.TemporaryDirectory() as td:
        a = os.path.join(td, "a")
        os.mkdir(a)
        notes = []
        ms, st = _ms(td, [a], notes=notes)
        now = time.time()
        ms._insert(_rows(a, now - 600, 5))
        assert ms.mount_summary(a)["state"] == "learning", "7일 안에 6번이 안 되면 판정하지 않는다"
        ms._insert(_rows(a, now - 300, 20, start_ago=6 * 86400, step=6 * 3600))
        s = ms.mount_summary(a)
        assert s["state"] == "ok" and s["slow"] == [] and s["metrics"]["rd"]["n7"] == 25, s["state"]
        assert abs(s["metrics"]["rd"]["avg7"] - 500) < 1e-6 and len(s["spark"]) == 84 and s["spark_metric"] == "rd"
        # 한 번 느림(평소의 20%) → 상태는 느림, 알림은 아직(두 번 잇달아일 때만)
        ms._insert(_rows(a, now, 1, rd=100.0, start_ago=120))
        s = ms.mount_summary(a)
        assert s["state"] == "slow" and "rd" in s["slow"] and "wr" in s["slow"] and s["since"], s
        ms._check_alerts([a])
        assert notes == [], notes
        ms._insert(_rows(a, now, 1, rd=90.0, start_ago=60))
        ms._check_alerts([a])
        assert len(notes) == 1 and notes[0]["event"] == "mount_speed_slow" and "평소보다 느립니다" in notes[0]["text"], notes
        ms._check_alerts([a])
        assert len(notes) == 1, "같은 느려짐을 두 번 알리지 않는다"
        # 지연은 평소의 3배를 넘으면 느림
        ms._insert(_rows(a, now, 2, rd=500.0, lat=9.0, start_ago=40, step=10))
        s = ms.mount_summary(a)
        assert s["slow"] == ["lat"], s["slow"]
        ms._insert(_rows(a, now, 2, rd=500.0, lat=1.0, start_ago=15, step=5))
        ms._check_alerts([a])
        assert len(notes) == 2 and notes[1]["event"] == "mount_speed_recovered", notes
        assert ms.mount_summary(a)["state"] == "ok"
        # CSV(엑셀 BOM) · 추이 · 포탈 요약
        cv = ms.csv(a)
        assert cv.startswith(b"\xef\xbb\xbftime,path,latency_ms") and cv.count(b"\r\n") >= 30
        se = ms.series(a, "rd", 7)
        assert se["ok"] and se["n"] >= 30 and se["avg"] and se["p10"] <= se["p90"] and "now" in se
        ps = ms.portal_summary()
        assert set(ps) == {"at", "interval_min", "mounts"} and ps["mounts"][0]["path"] == a
        assert set(ps["mounts"][0]["metrics"]["rd"]) == {"last", "avg24", "avg7", "avg30", "n7", "slow"}, "포탈엔 평균 숫자만"
        # 보관 기간
        ms._insert([{"ts": now - 100 * 86400, "path": a, "rd": 1.0}])
        assert ms.prune(now) == 1
        # 예약: 주기 경계 · 작업 중이면 건너뛴 줄 · 끄기
        busy = {"why": "scan"}
        ms2, st2 = _ms(os.path.join(td, "x"), [a], busy=lambda: busy["why"])
        os.makedirs(os.path.join(td, "x"), exist_ok=True)
        t = 1_800_000_000.0 + 17
        jt = ms2.jitter(1800)
        assert 0 <= jt <= 180
        assert ms2.tick(t) is None
        nd = ms2._next_due
        assert t < nd <= t + 1800 and abs(((nd - jt) / 1800) - round((nd - jt) / 1800)) < 1e-9, \
            "30분 경계(:00·:30) + 서버마다 정해진 늦춤"
        assert ms2.tick(nd - 1) is None
        assert ms2.tick(nd + 1) == "skipped"
        rr = ms2._rows(a, 0)
        assert len(rr) == 1 and rr[0]["skipped"] == "scan" and rr[0]["trig"] == "auto"
        st2["mount_speed"] = {"skip_busy": False, "interval_min": 30}
        busy["why"] = None
        st2["mount_speed"] = {"interval_min": 0}
        assert ms2.tick(1_800_003_600.0 + 1) is None and ms2._next_due is None, "끄기"
        # 지금 측정: 대상 없음 400 · 도는 중 409 · 끝까지
        ms3, st3 = _ms(os.path.join(td, "y"), [])
        os.makedirs(os.path.join(td, "y"), exist_ok=True)
        r = ms3.start("manual")
        assert r["_status"] == 400 and "기본 경로" in r["reason"]
        _tree(a, 50)
        st3["mount_bases"] = [a]
        r1, r2 = ms3.start("manual"), ms3.start("manual")
        assert r1["ok"] and r2["_status"] == 409, (r1, r2)
        assert ms3.wait(30) and ms3.status()["last"]["n"] == 1
        # 응답 없는 마운트: 시간 상한 뒤 '응답 없음', 다음 회차는 '이전 측정이 아직 끝나지 않음'(같은 마운트를 또 잡지 않는다)
        real_measure, real_to = M.measure, M.MOUNT_TIMEOUT
        gate = threading.Event()
        M.measure = lambda p, c, d=None: (gate.wait(5), {"lat": 1.0})[1]
        M.MOUNT_TIMEOUT = 0.3
        try:
            assert ms3.start("manual")["ok"] and ms3.wait(10)
            assert ms3.start("manual")["ok"] and ms3.wait(10)
        finally:
            gate.set()
            M.measure, M.MOUNT_TIMEOUT = real_measure, real_to
        errs = [r["error"] for r in ms3.recent(a, 2)]
        assert errs[1].startswith("응답 없음(") and errs[0] == "이전 측정이 아직 끝나지 않음(응답 없음)", errs
        assert ms3.mount_summary(a)["state"] == "error"
    print("[B] OK  기준 쌓는 중 · 느림/지연 판정 · 두 번 잇달아 알림 · 회복 알림 · CSV · 보관 · 예약 경계 · 건너뜀 · 409 · 응답 없음")


# ---------------------------------------------------------------- C
_EDGE = {}


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def _get(url):
    return json.loads(urllib.request.urlopen(url, timeout=20).read().decode("utf-8"))


def _post(url, body):
    req = urllib.request.Request(url, json.dumps(body).encode(), {"Content-Type": "application/json",
                                                                 "X-Requested-With": "isilon-usage"})
    try:
        return json.loads(urllib.request.urlopen(req, timeout=20).read().decode("utf-8")), 200
    except urllib.error.HTTPError as e:
        return json.loads(e.read().decode("utf-8") or "{}"), e.code


def check_c_server() -> None:
    td = tempfile.mkdtemp(prefix="ms_edge_")
    a = os.path.join(td, "mnt", "a")
    os.makedirs(a)
    _tree(a, 80)
    port = _free_port()
    httpd = SV.serve(os.path.join(td, "data"), "127.0.0.1", port, enable_scan=True, initial_settings={"mount_bases": [a]})
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    B = "http://127.0.0.1:%d" % port
    _EDGE.update(httpd=httpd, base=B, path=a, td=td)
    j = _get(B + "/api/mountspeed")
    assert j["ok"] and j["targets"] == [a] and j["mounts"][0]["state"] == "none" and j["settings"]["wr"] is False
    assert "/api/mountspeed/run" not in SV.OP_PROTECTED_POSTS and "/api/settings" in SV.OP_PROTECTED_POSTS
    r, code = _post(B + "/api/mountspeed/run", {})
    assert code == 200 and r["ok"] and r["paths"] == [a], (code, r)
    assert httpd.controller.mountspeed.wait(30)
    j = _get(B + "/api/mountspeed")
    m = j["mounts"][0]
    assert m["metrics"]["lat"]["last"] is not None and m["metrics"]["ls"]["last"] is not None and m["count24"] == 1
    assert m["metrics"]["wr"]["last"] is None, "쓰기는 기본 꺼짐"
    se = _get(B + "/api/mountspeed/series?path=%s&metric=ls&days=7" % urllib.request.quote(a))
    assert se["ok"] and se["n"] == 1 and len(se["recent"]) == 1
    try:
        urllib.request.urlopen(B + "/api/mountspeed/series?path=/etc&metric=ls", timeout=10)
        raise AssertionError("측정 대상이 아닌 경로가 열렸다")
    except urllib.error.HTTPError as e:
        assert e.code == 404
    raw = urllib.request.urlopen(B + "/api/mountspeed/export?path=" + urllib.request.quote(a), timeout=10).read()
    assert raw.startswith(b"\xef\xbb\xbf") and raw.count(b"\r\n") == 2
    ov = _get(B + "/api/scans")["overall"]
    assert ov["mount_speed"]["mounts"][0]["path"] == a, "포탈로 가는 개요(overall)에 요약이 실린다"
    ctl = httpd.controller
    r = ctl.update_settings({"mount_speed": {"interval_min": 7}})
    assert r.get("ok") is False and r["_status"] == 400 and "주기" in r["reason"], r
    r = ctl.update_settings({"mount_speed": {"wr": True}})
    assert r.get("ok") is not False, r
    cur = ctl.settings["mount_speed"]
    assert cur["wr"] is True and cur["interval_min"] == 30 and cur["rd"] is False, "보낸 키만 바뀐다"
    assert ctl._mspeed_busy() is None
    with open(os.path.join(td, "data", "settings.json")) as fh:
        assert json.load(fh)["mount_speed"]["wr"] is True
    assert setmod.sanitize({"mount_speed": {"interval_min": 7, "wr": 1}})["mount_speed"]["interval_min"] == 30
    print("[C] OK  읽기 API · 지금 측정(로그인 없이) · 404 · CSV · 개요에 요약 · 설정 검사·부분 저장 · 디스크 저장")


# ---------------------------------------------------------------- D
def check_d_portal() -> None:
    assert P._sanitize_mount_speed("x") is None and P._sanitize_mount_speed(None) is None
    bad = {"at": 1e30, "interval_min": -3, "mounts": [
        "x", {"path": "rel"}, {"path": "/m", "state": "evil", "last_ts": "abc",
                               "metrics": {"rd": {"last": float("nan"), "avg7": -5, "avg24": "12.5", "n7": 3.5, "slow": "yes"},
                                           "lat": "junk"}}] + [{"path": "/p%d" % i} for i in range(100)]}
    s = P._sanitize_mount_speed(bad)
    assert s["at"] is None and s["interval_min"] is None and len(s["mounts"]) == P.MS_MOUNTS_MAX
    m = s["mounts"][0]
    assert m["path"] == "/m" and m["state"] == "none" and m["last_ts"] is None
    assert m["metrics"]["rd"] == {"last": None, "avg24": 12.5, "avg7": None, "avg30": None, "n7": 0, "slow": False}
    assert m["metrics"]["lat"]["slow"] is False and set(m["metrics"]) == set(P.MS_METRICS)
    ov = P._sanitize_overall({"roots": []})
    assert "mount_speed" not in ov, "키가 없는 것(구버전)과 값이 없는 것(None)을 구별한다"
    assert P._sanitize_overall({"roots": [], "mount_speed": None})["mount_speed"] is None
    with tempfile.TemporaryDirectory() as pd:
        pc = P.PortalController(pd)
        now = time.time()

        def mnt(path, rd, slow=False, state="ok"):
            met = {k: {"last": rd, "avg24": rd, "avg7": rd, "avg30": rd, "n7": 10, "slow": False} for k in P.MS_METRICS}
            met["rd"]["slow"] = slow
            return {"path": path, "state": state, "last_ts": now - 100, "since": None, "metrics": met}
        pc.nodes = [{"id": "A", "region": "KR", "url": "http://10.0.0.1:8080", "enabled": True},
                    {"id": "A2", "region": "KR", "url": "http://10.0.0.1:8080", "enabled": True},
                    {"id": "B", "region": "US", "url": "http://10.0.0.2:8080", "enabled": True},
                    {"id": "C", "region": "EU", "url": "http://10.0.0.3:8080", "enabled": True},
                    {"id": "D", "region": "VN", "url": "http://10.0.0.4:8080", "enabled": True},
                    {"id": "E", "region": "IN", "url": "http://10.0.0.5:8080", "enabled": False},
                    {"id": "F", "region": "CN", "url": "http://10.0.0.6:8080", "enabled": True}]
        ms_a = {"at": now, "interval_min": 30, "mounts": [mnt("/mnt/x", 600.0, slow=True, state="slow"), mnt("/mnt/y", 200.0)]}
        pc._cache = {
            "A": {"online": True, "ts": now, "edge_now": now - 3 * 3600, "version": "2.21.0", "overall": {"roots": [], "mount_speed": ms_a}},
            "A2": {"online": True, "ts": now, "version": "2.21.0", "overall": {"roots": [], "mount_speed": ms_a}},
            "B": {"online": True, "ts": now, "version": "2.21.0", "overall": {"roots": [], "mount_speed": {"at": now, "interval_min": 30, "mounts": [mnt("/mnt/z", 400.0)]}}},
            "C": {"online": True, "ts": now, "version": "2.20.5", "overall": {"roots": []}},
            "D": {"online": False, "ts": now - 86400, "version": "2.21.0", "overall": {"roots": [], "mount_speed": {"at": now, "interval_min": 30, "mounts": [mnt("/mnt/w", 300.0)]}}},
            "E": {"online": True, "ts": now, "overall": {"roots": [], "mount_speed": {"at": now, "interval_min": 30, "mounts": [mnt("/mnt/v", 1.0)]}}},
            "F": {"online": True, "ts": now, "version": "2.21.0", "overall": {"roots": [], "mount_speed": {"at": now, "interval_min": 30, "mounts": []}}},
        }
        o = pc.mount_speed_overview()
        st = {r["id"]: r["state"] for r in o["nodes"]}
        assert o["duplicates"] == 1 and "A2" not in st, "같은 엣지를 두 번 등록하면 한 번만"
        assert st == {"A": "ok", "B": "ok", "C": "unsupported", "D": "offline", "E": "off", "F": "nomount"}, st
        t = o["totals"]
        want = {"nodes": 6, "with_values": 4, "mounts": 5, "slow": 1, "unsupported": 1, "offline": 1}
        assert {k: t[k] for k in want} == want, t          # (2.21.1 에 down 이 더해졌다)
        assert o["medians"]["rd"]["avg7"] == 300.0, o["medians"]["rd"]      # 1·200·300·400·600 → 300
        ra = next(r for r in o["nodes"] if r["id"] == "A")
        assert abs(ra["mounts"][0]["last_ts"] - (now - 100 + 3 * 3600)) < 1, "엣지 시계 차이(3시간)를 포탈 시계로 옮긴다"
        assert pc._cache["A"]["overall"]["mount_speed"]["mounts"][0]["last_ts"] == now - 100, "원본(캐시)은 바꾸지 않는다"
        rd_ = next(r for r in o["nodes"] if r["id"] == "D")
        assert rd_["stale"] and rd_["mounts"], "연결이 끊긴 법인은 마지막으로 받은 값"
        # 겹쳐 보기 대리 요청 — 잘못된 요청 · 없는 노드 · 연결 안 되는 엣지 · 실제 엣지
        assert pc.mount_speed_series("B", "/mnt/z", "xx", 7)["_status"] == 400
        assert pc.mount_speed_series("B", "rel", "rd", 7)["_status"] == 400
        assert pc.mount_speed_series("B", "/mnt/z", "rd", 3)["_status"] == 400
        assert pc.mount_speed_series("nope", "/mnt/z", "rd", 7)["_status"] == 404
        assert pc.mount_speed_series("E", "/mnt/v", "rd", 7)["_status"] == 409
        pc.nodes.append({"id": "G", "url": "http://127.0.0.1:%d" % _free_port(), "enabled": True})
        assert pc.mount_speed_series("G", "/mnt/z", "rd", 7)["_status"] == 502
        pc.nodes.append({"id": "R", "url": _EDGE["base"], "enabled": True})
        r = pc.mount_speed_series("R", _EDGE["path"], "lat", 7)
        assert r["ok"] and r["node"] == "R" and len(r["points"]) == 1 and r["points"][0][1] is not None, r
        r = pc.mount_speed_series("R", "/etc", "lat", 7)
        assert r["_status"] == 502 and "거절" in r["reason"], r
        # 이상한 엣지 응답(문자열 시각 · 거대한 수) — 예전에는 TypeError·OverflowError
        body = json.dumps({"ok": True, "now": 10 ** 400, "avg": 10 ** 400, "n": 3,
                           "points": [["1700000000", 5.0], [1700000100, 10 ** 400], ["x", 1], [1700000200, "7"]]})
        real_get = P._http_get
        P._http_get = lambda url, tok=None, timeout=10.0: types.SimpleNamespace(read=lambda n=-1: body.encode())
        try:
            r = pc.mount_speed_series("R", "/mnt/z", "rd", 7)
        finally:
            P._http_get = real_get
        assert r["ok"] and r["avg"] is None and r["points"] == [[1700000000, 5.0], [1700000100, None], [1700000200, 7.0]], r
        big = P._sanitize_mount_speed({"mounts": [{"path": "/m", "metrics": {"rd": {"last": 10 ** 400, "avg7": 1e13}}}]})
        assert big["mounts"][0]["metrics"]["rd"]["last"] is None and big["mounts"][0]["metrics"]["rd"]["avg7"] is None
    print("[D] OK  엣지 값 정리 · 법인별 종합(구버전·끊김·꺼짐·마운트 없음·중복) · 중앙값 · 시계 보정 · 겹쳐 보기 대리 요청")


# ---------------------------------------------------------------- E
def _run_js(script: str) -> str:
    return subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30, check=True).stdout


def check_e_ui_docs() -> None:
    dash, portal, theme, en = _read("isilon_usage/dashboard.html"), _read("isilon_usage/portal.html"), \
        _read("isilon_usage/theme.css"), _read("isilon_usage/i18n_en.js")
    assert dash.count('data-view="mspeed"') == 1 and dash.count('id="view-mspeed"') == 1
    assert '"tune", "mspeed",' in dash and "mspeed: \"tools\"" in dash
    assert 'if (name === "mspeed") msLoad(true); else msLeave();' in dash
    for needle in ('id="msAlert"', 'id="msRun"', 'id="msBody"', 'id="msDetail"', 'id="msChart"', 'id="msRecent"',
                   'id="msCsv"', 'id="msSet"', 'id="msSave"', "/api/mountspeed/series?path=", "/api/mountspeed/run",
                   "JSON.stringify({settings: {mount_speed: ms}})"):
        assert dash.count(needle) == 1, needle
    # 단일 소스: 표·알림 줄·자세히가 같은 요약 하나(/api/mountspeed 한 번)
    assert dash.count('_ckGet("/api/mountspeed")') == 1
    assert portal.count('fetch("/api/portal/mountspeed"') == 1 and portal.count("/api/portal/mountspeed/series?node=") == 1
    assert 'if(v==="compare"){ loadCompare(); loadMountSpeedCmp(); }' in portal
    i = portal.index('id="view-compare"')
    assert i < portal.index('id="pmKpis"') < portal.index('id="pmRows"') < portal.index('id="pmChart"') < portal.index('id="cmpPath"'), \
        "기존 '비교' 화면 맨 위에(새 화면을 따로 만들지 않는다)"
    assert portal.count('h + "#mspeed"') == 1, "엣지에서 열기 → 엣지의 마운트 속도 화면"
    for cls in (".ms-alert{", ".ms-tab{", ".pm-bar{", ".ms-nw{"):
        assert theme.count(cls) == 1 and cls in dash and cls in portal, cls
    # 화면 함수(node 로 실제 코드 실행): 느림 판정이 엔진과 같은 규칙 · 겹쳐 보기 이름표는 경로 뒷부분
    s = dash[dash.index("function _msSlowVal"):dash.index("function _msBadge")]
    pl = portal[portal.index("function _pmLabel"):portal.index("async function loadMountSpeedCmp")]
    out = _run_js(s + pl + """
const c = {alert_pct: 50, alert_lat_x: 3};
console.log(JSON.stringify([_msSlowVal("rd", 240, 500, c), _msSlowVal("rd", 260, 500, c), _msSlowVal("lat", 3.1, 1, c),
  _msSlowVal("lat", 2.9, 1, c), _msSlowVal("rd", null, 500, c), _pmLabel("A\\n/mnt/very/long/path/name", 12), _pmLabel("A\\n/mnt/x", 12)]));""")
    assert json.loads(out) == [True, False, True, False, False, "A …g/path/name", "A /mnt/x"], out
    for ko in ("마운트 속도", "지금 측정", "응답 지연", "목록 읽기", "주기 측정 설정", "법인별 마운트 속도", "중앙값 대비",
               "자기 평소 대비", "겹쳐 보기", "측정 기능 없음", "엣지에서 열기 ↗", "평소보다 느림", "기준 쌓는 중"):
        assert en.count('"%s":' % ko) == 1, ko
    vt = tuple(int(x) for x in __version__.split(".")[:3])
    assert vt >= (2, 21, 0), __version__
    ch = _read("CHANGELOG.md")
    assert "## [2.21.0]" in ch and "마운트 속도" in ch
    assert "마운트 속도" in _read("docs/USER_GUIDE.md")
    print("[E] OK  화면 구조 · 단일 소스 · 공통 CSS · 화면 함수 · 영어 · 버전 %s · CHANGELOG · 안내서" % __version__)


SECTIONS = [check_a_engine, check_a_review, check_b_stats_alerts_schedule, check_c_server, check_d_portal, check_e_ui_docs]


def main() -> int:
    try:
        for fn in SECTIONS:
            fn()
    finally:
        if _EDGE.get("httpd"):
            _EDGE["httpd"].shutdown()
    print("모든 테스트 통과 ✅")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
