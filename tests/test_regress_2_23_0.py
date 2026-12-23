#!/usr/bin/env python3
"""2.23.0 회귀 — 찾기 조건 확장: 크기 · 소유자 · 상대 기간(N일보다 오래된 · 최근 N일 안에).

사용자 요청: 추천 기능 3번 "찾기 조건 확장 — 크기·소유자·N일 넘은".

  A  조건 정리: 상대 기간은 시작할 때 지금부터 세고(rel 을 남김), 저장된 조건을 읽을 때는 그때 정한 시각을 그대로
     (워커 · 재개가 스캔 도중에 기준을 바꾸지 않게) · 반복 스캔은 다시 정리하며 다시 센다 · 크기 · 소유자(이름 → uid,
     모르는 이름은 사유) · 이름 없이 다른 조건만 · 잘못된 값
  B  실제 스캔(병렬 엔진): 크기 · 소유자 · 상대 기간 · 이름과 함께 · 찾기만 — 손으로 센 답과 같다 · 재개용 조건(spec.json)
  C  서버 · 포탈 · 화면 · 문서: 시작 거절 사유 · 찾은 파일 요약 · 반복 스캔 기록에 rel · 포탈 경로별 줄 · 화면 칸 · 영어
"""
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
REPO = os.path.abspath(os.path.join(HERE, ".."))
sys.path.insert(0, REPO)

from isilon_usage import __version__                    # noqa: E402
from isilon_usage import findfiles as FF                # noqa: E402
from isilon_usage import portal as P                    # noqa: E402
from isilon_usage import pscan                          # noqa: E402
from isilon_usage import server as SV                   # noqa: E402

DAY = 86400
MB = 1024 * 1024


def _read(name) -> str:
    with open(os.path.join(REPO, name), encoding="utf-8") as fh:
        return fh.read()


def check_a_spec() -> None:
    now = 1_800_000_000
    p, err = FF.normalize_period({"basis": "c", "older_days": 30}, now=now)
    assert not err and p == {"basis": "c", "start": None, "end": now - 30 * DAY - 1, "rel": {"older_days": 30}}, p
    p2, _ = FF.normalize_period({"newer_days": 7}, now=now)
    assert p2 == {"basis": "m", "start": now - 7 * DAY, "end": None, "rel": {"newer_days": 7}}, p2
    # 저장된 조건을 읽을 때는 다시 세지 않는다(워커 · 재개 · 화면) — 정리할 때(반복 스캔의 다음 회차)는 다시 센다
    stored = {"patterns": [FF.ALL_NAMES], "period": p}
    assert FF._period_of(stored)["end"] == now - 30 * DAY - 1
    again, _ = FF.normalize_spec(stored)
    assert again["period"]["rel"] == {"older_days": 30}, again
    assert abs(again["period"]["end"] - (time.time() - 30 * DAY)) < 5, again            # 지금(실제 시각)부터 다시 셌다
    # 오류
    for raw, why in (({"older_days": 0}, "1~36500"), ({"older_days": 1.5}, "정수"), ({"older_days": True}, "정수"),
                     ({"older_days": 3, "newer_days": 4}, "하나만"), ({"basis": "x", "older_days": 3}, "기준")):
        _, e = FF.normalize_period(raw)
        assert e and why in e, (raw, e)
    # 크기
    assert FF.normalize_size({"min": MB}) == ({"min": MB, "max": None}, None)
    for raw, why in (({"min": -1}, "0 이상"), ({"min": 1.5}, "정수"), ({"min": True}, "정수"), ({"min": 5, "max": 4}, "보다 큽니다"),
                     ("x", "올바르지")):
        _, e = FF.normalize_size(raw)
        assert e and why in e, (raw, e)
    assert FF.normalize_size({"min": None, "max": ""}) == (None, None)
    # 소유자 — 이름은 이 서버의 사용자 목록으로 uid 로(root = 0), 모르는 이름은 사유
    o, e = FF.normalize_owner("root, 1001\n1001")
    assert not e and o == {"uids": [0, 1001], "names": ["root", "1001"]}, o
    _, e = FF.normalize_owner(["no_such_user_zz9"])
    assert e and "uid 숫자로" in e, e
    for raw in ([True], [{"x": 1}], ["a/b"], [str(1 << 33)], 5):
        _, e = FF.normalize_owner(raw)
        assert e, raw
    assert FF.normalize_owner({"uids": [7], "names": ["seven"]}) == ({"uids": [7], "names": ["seven"]}, None)   # 저장된 것은 다시 조회하지 않는다
    # 이름 없이 다른 조건만 → 모든 이름 · '*' 도 다른 조건과 함께면 됨
    sp, e = FF.normalize_spec({"size": {"min": 10}})
    assert not e and sp["patterns"] == [FF.ALL_NAMES] and FF.period_only(sp) and sp["size"] == {"min": 10, "max": None}
    sp, e = FF.normalize_spec({"patterns": ["*"], "owner": ["0"]})
    assert not e and sp["patterns"] == [FF.ALL_NAMES] and sp["owner"]["uids"] == [0]
    _, e = FF.normalize_spec({"patterns": ["*"]})
    assert e and "크기" in e, e
    _, e = FF.normalize_spec({"exclude": ["*.log"]})
    assert e and "크기 · 소유자" in e, e
    sp, e = FF.normalize_spec({"patterns": ["*.dat"], "size": {"max": 100}, "owner": [1]})
    assert FF.spec_text(sp) == "이름 1개 · 크기 100 B 이하 · 소유자 1", FF.spec_text(sp)
    assert FF.size_text({"min": MB, "max": int(1.5 * 1024 * MB)}) == "크기 1 MB ~ 1.5 GB"
    assert FF.period_text(p).startswith("30일보다 오래전에 변경된(") and FF.period_text(p).endswith(" 이전)")
    # 예전 조건(크기 · 소유자 없음)은 모양이 그대로
    sp, _ = FF.normalize_spec({"patterns": ["a"]})
    assert set(sp) == {"patterns", "case", "mode"}, sp
    print("[A] OK  상대 기간(시작 때 세고 · 저장된 것은 그대로 · 반복은 다시) · 크기 · 소유자 · 이름 없이 · 오류 · 예전 모양")


def _mk(path, size, uid, age_days, now):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        fh.truncate(size)              # 듬성한 파일 — 크기(st_size)만 필요하다
    if os.geteuid() == 0:              # 소유자는 root 일 때만 바꿀 수 있다 — 아니면 내 uid 그대로(답은 실제 uid 로 센다)
        os.chown(path, uid, -1)
    t = now - age_days * DAY
    os.utime(path, (t, t))
    return os.lstat(path).st_uid


def _tree(root, now):
    # (경로, 크기, uid, 며칠 전)
    spec = [("a/old_big.dat", 5 * MB, 4242, 100), ("a/old_small.dat", 1000, 4242, 100),
            ("a/new_big.dat", 3 * MB, 4343, 2), ("b/mid.dat", 2 * MB, 4242, 40), ("b/mid.log", 2 * MB, 4343, 40),
            ("b/c/zero.dat", 0, 0, 200), ("b/c/huge.bin", 9 * MB, 4343, 10), ("top.dat", 1 * MB, 4242, 31)]
    return [(os.path.join(root, r), sz, _mk(os.path.join(root, r), sz, uid, age, now), now - age * DAY)
            for r, sz, uid, age in spec]


def _answer(files, *, names=None, lo=None, hi=None, uids=None, before=None, after=None):
    import fnmatch
    out = []
    for p, sz, uid, mt in files:
        if names is not None and not any(fnmatch.fnmatchcase(os.path.basename(p), n) for n in names):
            continue
        if lo is not None and sz < lo or hi is not None and sz > hi:
            continue
        if uids is not None and uid not in uids:
            continue
        if before is not None and not mt < before or after is not None and not mt >= after:
            continue
        out.append(p)
    return sorted(out)


def _listed(fdir, root):
    return sorted(os.path.join(d, nm) for _f, _i, d, nm, *_rest in FF.iter_found(fdir, root))


def check_b_scan() -> None:
    d = tempfile.mkdtemp(prefix="iu2230b_")
    try:
        root = d + "/nas"
        now = int(time.time())
        files = _tree(root, now)
        cases = [
            ("크기 1~4MB", {"size": {"min": MB, "max": 4 * MB}}, dict(lo=MB, hi=4 * MB)),
            ("소유자 4343", {"owner": "4343"}, dict(uids={4343})),
            ("소유자 나", {"owner": [str(os.geteuid())]}, dict(uids={os.geteuid()})),
            ("30일보다 오래된", {"period": {"older_days": 30}}, dict(before=now - 30 * DAY)),
            ("최근 30일", {"period": {"newer_days": 30}}, dict(after=now - 30 * DAY)),
            ("이름 + 크기 + 소유자 + 오래된", {"patterns": ["*.dat"], "size": {"min": 1}, "owner": ["4242"],
                                          "period": {"older_days": 35}},
             dict(names=["*.dat"], lo=1, uids={4242}, before=now - 35 * DAY)),
            ("root 이름", {"patterns": ["*.dat"], "owner": "root"}, dict(names=["*.dat"], uids={0})),
        ]
        for i, (tag, raw, ans) in enumerate(cases):
            for only in (False, True):
                fdir = "%s/f%d_%d" % (d, i, only)
                sp, err = FF.normalize_spec(raw)
                assert sp and not err, (tag, err)
                res = pscan.parallel_scan(root, processes=2, size_mode="apparent",
                                          find={"spec": sp, "dir": fdir, "only": only} if only else {"spec": sp, "dir": fdir})
                want = _answer(files, **ans)
                got = _listed(fdir, root)
                assert got == want, (tag, only, got, want)
                assert res["find"]["total"] == len(want), (tag, res["find"]["total"])
                rs = FF.read_spec(fdir)        # 재개는 이 조건으로 이어 간다 — 크기 · 소유자 · 정한 시각이 그대로 남아야
                for k in ("size", "owner", "period"):
                    assert rs.get(k) == sp.get(k), (tag, k, rs.get(k), sp.get(k))
        print("[B] OK  실제 스캔: 크기 · 소유자(uid · 이름) · 오래된 · 최근 · 함께 · 찾기만 — 손으로 센 답과 같음 · 재개 조건")
    finally:
        shutil.rmtree(d, ignore_errors=True)


def check_c_server_portal_ui() -> None:
    d = tempfile.mkdtemp(prefix="iu2230c_")
    httpd = phttpd = None
    try:
        root = d + "/mnt/nas01/projects"
        now = int(time.time())
        files = _tree(root, now)
        httpd = SV.serve(os.path.join(d, "data"), host="127.0.0.1", port=0, enable_scan=True)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        base = "http://127.0.0.1:%d" % httpd.server_address[1]
        ctl = httpd.RequestHandlerClass.controller
        hdr = {"Content-Type": "application/json", "X-Requested-With": "isilon-usage"}

        def post(path, body):
            req = urllib.request.Request(base + path, data=json.dumps(body).encode(), headers=hdr)
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    return r.status, json.loads(r.read().decode())
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read().decode() or "{}")

        def get(path):
            with urllib.request.urlopen(base + path, timeout=30) as r:
                return json.loads(r.read().decode())

        def start(body):                    # (멈춘 반복 스캔이 다 내려갈 때까지는 같은 경로를 다시 시작할 수 없다)
            end = time.time() + 30
            while True:
                st, j = post("/api/scan/start", body)
                if j.get("ok") or not j.get("duplicate") or time.time() > end:
                    return st, j
                time.sleep(0.1)

        def wait_done(sid):
            end = time.time() + 60
            while time.time() < end:
                sc = get("/api/scans")
                if [s for s in sc["scans"] if s["id"] == sid and s["status"] == "done"] and sid not in sc["running"]:
                    return
                time.sleep(0.05)
            raise AssertionError("스캔이 끝나지 않음")

        for find, why in (({"owner": ["no_such_user_zz9"]}, "uid 숫자로"), ({"size": {"min": 9, "max": 1}}, "보다 큽니다"),
                          ({"period": {"older_days": 0}}, "1~36500")):
            st, j = post("/api/scan/start", {"path": root, "engine": "pscan", "find": find})
            assert j.get("ok") is False and why in (j.get("reason") or ""), (find, st, j)
        assert get("/api/scans")["scans"] == []
        find = {"patterns": ["*.dat"], "size": {"min": 1}, "owner": ["4242"], "period": {"older_days": 35}}
        st, j = post("/api/scan/start", {"path": root, "engine": "pscan", "find": find, "auto_restart": True})
        assert st == 200 and j["ok"], j
        sid = j["scan_id"]
        sp = j["find"]["spec"]
        assert sp["period"]["rel"] == {"older_days": 35} and sp["size"] == {"min": 1, "max": None} and sp["owner"]["uids"] == [4242]
        with ctl._lock:                     # 반복 스캔의 다음 회차에 넘길 조건 — rel 이 남아 그때 다시 센다
            ar = dict(ctl._auto_restart.get(sid) or {})
        ctl.stop_all()
        assert ar and ar["find"]["period"]["rel"] == {"older_days": 35}, ar
        nxt, _ = FF.normalize_spec(ar["find"])
        assert nxt["period"]["end"] >= sp["period"]["end"] and nxt["size"] == sp["size"] and nxt["owner"] == sp["owner"]
        with ctl._lock:
            ctl._auto_restart.clear()
        # 설정의 기본 찾기 — 'N일보다 오래된'(예약 · 포털 · 반복 스캔이 시작할 때마다 센다)
        for bad in (-1, 36501, 1.5, True, "30"):
            r = ctl.update_settings({"find_older_days": bad})
            assert r.get("ok") is False and "0~36500" in r.get("reason", ""), (bad, r)
        assert ctl.update_settings({"find_auto": True, "find_patterns": [], "find_older_days": 35})["ok"]
        assert ctl.settings["find_older_days"] == 35
        from isilon_usage import settings as SET
        assert SET.sanitize({"find_older_days": "9"})["find_older_days"] == 0 and SET.sanitize({"find_older_days": 9})["find_older_days"] == 9
        st, j = start({"path": root, "engine": "pscan"})     # find 없음 → 설정의 기본 찾기
        assert st == 200 and j["ok"], j
        dsp = j["find"]["spec"]
        assert dsp["patterns"] == [FF.ALL_NAMES] and dsp["period"]["rel"] == {"older_days": 35}, dsp
        assert abs(dsp["period"]["end"] - (time.time() - 35 * DAY)) < 5, dsp
        wait_done(j["scan_id"])
        want0 = _answer(files, before=now - 35 * DAY)
        assert get("/api/find/summary?scan=%d" % j["scan_id"])["find"]["total"] == len(want0)
        assert ctl.update_settings({"find_auto": False, "find_older_days": 0})["ok"]
        # 반복 없이 한 번 — 찾은 파일 요약 · 목록 · 조건 글
        st, j = start({"path": root, "engine": "pscan", "find": find})
        assert st == 200 and j["ok"], j
        sid = j["scan_id"]
        wait_done(sid)
        want = _answer(files, names=["*.dat"], lo=1, uids={4242}, before=now - 35 * DAY)
        sm = get("/api/find/summary?scan=%d" % sid)
        f = sm["find"]
        assert f["total"] == len(want) and f["size"] == sp["size"] and f["owner"]["uids"] == [4242], f
        assert f["period"]["rel"] == {"older_days": 35} and f["cond_text"].startswith("35일보다 오래전에 수정된("), f["cond_text"]
        assert "크기 1 B 이상" in f["cond_text"] and f["cond_text"].endswith("소유자 4242"), f["cond_text"]
        row = [x for x in get("/api/find/scans")["scans"] if x["scan_id"] == sid][0]
        assert row["size"] == sp["size"] and row["owner"]["names"] == ["4242"], row
        # 포탈 — 경로별 줄에 크기 · 소유자 · 상대 기간(화면이 읽는 값)
        phttpd = P.serve_portal(os.path.join(d, "pdata"), host="127.0.0.1", port=0)
        threading.Thread(target=phttpd.serve_forever, daemon=True).start()
        ppc = phttpd.controller
        assert ppc.upsert_node({"id": "법인A", "url": base, "region": "아시아"})["ok"] and ppc._poll_one("법인A") is True
        with urllib.request.urlopen("http://127.0.0.1:%d/api/portal/find" % phttpd.server_address[1], timeout=10) as rr:
            pj = json.loads(rr.read().decode())
        pr = pj["nodes"][0]["roots"][0]
        assert pr["size"] == {"min": 1, "max": None} and pr["owner"]["uids"] == [4242] and pr["period"]["rel"] == {"older_days": 35}, pr
        assert P._sanitize_size({"min": True, "max": -3}) is None and P._sanitize_owner({"uids": ["x"]}) is None
        assert P._sanitize_period({"basis": "m", "end": 5, "rel": {"older_days": 10 ** 9}}) == {"basis": "m", "start": None, "end": 5}
    finally:
        if phttpd is not None:
            phttpd.shutdown()
            phttpd.server_close()
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()
            try:
                httpd.RequestHandlerClass.controller.stop_all()
            except Exception:  # noqa: BLE001
                pass
        shutil.rmtree(d, ignore_errors=True)
    dh, ph, en = _read("isilon_usage/dashboard.html"), _read("isilon_usage/portal.html"), _read("isilon_usage/i18n_en.js")
    _same_size_text(dh, ph)
    for s in ('id="setFindOlderDays"', "find_older_days:", 'id="findRelKind"', 'id="findRelDays"', 'id="findSizeMin"', 'id="findSizeMaxU"', 'id="findOwners"',
              "function findSize()", "function findOwners()", "function findRel()", "function findOtherText("):
        assert s in dh, s
    assert "function _foSize(" in ph and "function _foOwner(" in ph and "rel.older_days" in ph
    for k in ("크기로", "소유자로", "N일보다 오래된", "최근 N일 안에", "또는 스캔할 때마다 그때부터 세기"):
        assert '"%s":' % k in en, k
    v = tuple(int(x) for x in __version__.split(".")[:3])
    assert v >= (2, 23, 0), __version__
    ch = _read("CHANGELOG.md")
    assert "## [2.23.0]" in ch and "소유자" in ch.split("## [2.23.0]")[1].split("## [")[0]
    ug = _read("docs/USER_GUIDE.md")
    assert "older_days" in ug and "N일보다 오래된" in ug
    print("[C] OK  서버 거절 사유 · 반복 스캔이 다시 셈 · 찾은 파일 요약 · 포탈 경로별 줄 · 화면 칸 · 영어 · 버전 · 문서")


SIZE_CASES = [0, 1, 1023, 1024, 1280, 1536, 1587, 10 * MB, 1048575, MB + 52428, 1024 * MB - 1, int(1.25 * 1024 * MB),
              5 * 1024 ** 4, 1024 ** 5, 3 * 1024 ** 6 + 7]


def _same_size_text(dh, ph):
    """크기 글이 서버 · 엣지 화면 · 포탈 화면에서 같은가 — 화면의 condBytes 를 node 로 돌려 서버의 human_size 와 견준다."""
    import re
    import subprocess
    node = shutil.which("node")
    for html in (dh, ph):
        m = re.search(r"function condBytes\(n\) \{.*?\n\}\n", html, re.S)
        assert m, "condBytes 없음"
        if not node:
            print("  (node 가 없어 화면 크기 글 비교는 건너뜀)")
            continue
        js = m.group(0) + "console.log(JSON.stringify(%s.map(condBytes)));" % json.dumps(SIZE_CASES)
        out = json.loads(subprocess.run([node, "-e", js], stdout=subprocess.PIPE, check=True).stdout.decode())
        want = [FF.human_size(x) for x in SIZE_CASES]
        assert out == want, list(zip(SIZE_CASES, out, want))
    assert FF.human_size(1280) == "1.3 KB" and FF.human_size(1024 * MB - 1) == "1024 MB" and FF.human_size(10 * MB) == "10 MB"


SECTIONS = [check_a_spec, check_b_scan, check_c_server_portal_ui]

if __name__ == "__main__":
    if os.geteuid() != 0:
        print("알림: root 가 아니라 파일 소유자를 바꾸지 못합니다 — 소유자 조건은 내 uid 로만 확인합니다")
    for f in SECTIONS:
        f()
    print("모든 테스트 통과 ✅")
