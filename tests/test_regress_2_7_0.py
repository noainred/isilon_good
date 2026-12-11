#!/usr/bin/env python3
"""2.7.0 회귀 — 목록 없이 수·용량만 찾기 + 스캔 끝 알림(메일·웹훅)에 찾은 결과
(사용자 요청: "목록없이 용량만, 완료되면 이메일 보내기").

A 조건 정리 — list=False 일 때만 조건에 남는다(예전 조건과 같은 모양), 한 줄 설명, 모든 이름(*)은 여전히 기간과 함께만
B 끝에서 끝(pscan) — 수·용량·폴더별 합계는 목록 저장과 같고, 조각에는 항목 줄이 없다(폴더 머리줄만). 재개는 처음 조건으로,
   건너뛴 폴더의 머리줄은 걸러 낸다
C 서버 — 요약·목록·폴더 묶음, 내려받기·지우기·모의 실행은 사유와 함께 거절(지우기를 켜도 같음),
   설정의 기본 찾기(find_count_only), 메일이 가는지 알려 주는 값(server.notify_done)
D 알림 — 메일 제목·본문과 웹훅에 찾은 수·용량·조건(목록 없이/목록 저장), 찾기를 하지 않은 스캔은 예전과 같다
E 포탈 — 엣지가 보낸 count_only 는 참일 때만 참
F 화면·문서·버전
G 지우기가 끝난 직후(작업 파일 저장이 끝나기 전)의 누적 결과 — 시작 전 값이 아니라 이번에 지운 것까지
직접 실행: python3 tests/test_regress_2_7_0.py
"""
import gzip
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

HERE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "isilon_usage")
REPO = os.path.dirname(HERE)
sys.path.insert(0, REPO)

from isilon_usage import pscan, server as SV, portal as P, notify as NT, settings as ST  # noqa: E402
from isilon_usage import findfiles as FF  # noqa: E402
from isilon_usage import SCHEMA_VERSION, __version__  # noqa: E402


def _read(name, base=HERE):
    with open(os.path.join(base, name), encoding="utf-8") as f:
        return f.read()


def _tree(root):
    """a·b·c 아래에 .log 와 .dat — (만든 파일 수, 이름별 [수, 바이트])."""
    want = {"*.log": [0, 0], "*.dat": [0, 0]}
    n = 0
    for top in ("a", "b", "c"):
        for sub in ("x", "y"):
            dd = "%s/%s/%s" % (root, top, sub)
            os.makedirs(dd)
            for k in range(40):
                ext = "log" if k % 4 else "dat"
                size = 10 + k
                with open("%s/f%02d.%s" % (dd, k, ext), "w") as fh:
                    fh.write("x" * size)
                want["*." + ext][0] += 1
                want["*." + ext][1] += size
                n += 1
            with open(dd + "/keep.txt", "w") as fh:        # 찾는 이름이 아닌 파일
                fh.write("k")
            n += 1
    return n, want


def _find(root, fdir, raw):
    sp, err = FF.normalize_spec(raw)
    assert sp and not err, err
    return sp, pscan.parallel_scan(root, processes=2, size_mode="apparent", find={"spec": sp, "dir": fdir})


# ---------------------------------------------------------------- A
def check_a_spec() -> None:
    sp, err = FF.normalize_spec({"patterns": ["*.log"]})
    assert not err and "list" not in sp and not FF.count_only(sp), sp                     # 기본: 목록 저장 — 예전과 같은 모양
    for v in (True, None, 0, "", "false", 1):                                             # 거짓(False) 그 자체일 때만
        sp, err = FF.normalize_spec({"patterns": ["*.log"], "list": v})
        assert not err and "list" not in sp, (v, sp)
    sp, err = FF.normalize_spec({"patterns": ["*.log", "*.dat"], "list": False})
    assert not err and sp["list"] is False and FF.count_only(sp), sp
    assert FF.spec_text(sp) == "이름 2개 · 목록 없이 수·용량만", FF.spec_text(sp)
    sp, err = FF.normalize_spec({"period": {"basis": "m", "start": 1, "end": None}, "list": False})
    assert not err and sp["patterns"] == ["*"] and sp["list"] is False and "목록 없이" in FF.spec_text(sp), sp
    sp, err = FF.normalize_spec({"patterns": ["*"], "list": False})                       # 모든 파일은 여전히 기간과 함께만
    assert sp is None and err, (sp, err)
    assert FF.normalize_spec({"list": False}) == (None, None)                             # 이름도 기간도 없으면 찾지 않는다
    assert not FF.count_only(None) and not FF.count_only({}) and not FF.count_only({"list": 0})
    c = FF.Collector({"patterns": ["a"], "list": False}, "/nonexistent/x")
    assert c.spec.get("list") is False and c.worker_spec().get("list") is False and c.summary()["list"] is False
    assert "list" not in FF.Collector({"patterns": ["a"]}, "/nonexistent/x").spec
    assert "목록" in FF.COUNT_ONLY_WHY and "지우기" in FF.COUNT_ONLY_WHY
    print("A 조건 정리: list=False 일 때만 남음 · 한 줄 설명 · 모든 이름은 기간과 함께만 OK")


# ---------------------------------------------------------------- B
def check_b_end_to_end() -> None:
    d = tempfile.mkdtemp(prefix="iu270b_")
    try:
        root = d + "/r"
        n, want = _tree(root)
        raw = {"patterns": ["*.log", "*.dat"]}
        _sp1, r1 = _find(root, d + "/f_list", raw)
        _sp2, r2 = _find(root, d + "/f_count", dict(raw, list=False))
        for r in (r1, r2):                                                                # 용량 스캔 값은 찾기와 상관없이 같다
            assert r["ok"] and r["total_files"] == n, (r["total_files"], n)
        assert r1["total_bytes"] == r2["total_bytes"]
        f1, f2 = r1["find"], r2["find"]
        assert f1["n"] == f2["n"] == [want["*.log"][0], want["*.dat"][0]], (f1["n"], f2["n"], want)
        assert f1["b"] == f2["b"] == [want["*.log"][1], want["*.dat"][1]], (f1["b"], f2["b"])
        assert f1["total"] == f2["total"] and f1["bytes"] == f2["bytes"]
        s1, s2 = FF.read_summary(d + "/f_list"), FF.read_summary(d + "/f_count")
        assert s1["list"] is True and s2["list"] is False and s2["complete"] is True, (s1.get("list"), s2.get("list"))
        assert FF.read_spec(d + "/f_count")["list"] is False and "list" not in FF.read_spec(d + "/f_list")
        # 폴더별 합계는 같다 — 목록은 없다
        for path in (root, root + "/a", root + "/b/x"):
            a, b = FF.rollup(d + "/f_list", path), FF.rollup(d + "/f_count", path)
            for key in ("total", "direct", "children"):
                assert a[key] == b[key], (path, key, a[key], b[key])
            a0, b0 = FF.rollup(d + "/f_list", path, 0), FF.rollup(d + "/f_count", path, 0)      # 이름 하나로 좁혀도
            assert a0["total"] == b0["total"] and a0["children"] == b0["children"], (path, a0["total"], b0["total"])
        assert len(FF.list_found(d + "/f_list", root, None, 0, 1000)) == f1["total"]
        assert FF.list_found(d + "/f_count", root, None, 0, 1000) == []
        assert list(FF.iter_found(d + "/f_count", root)) == []
        items = heads = 0
        for fn in os.listdir(d + "/f_count"):                                             # 조각에는 폴더 머리줄만
            if fn.endswith(".gz"):
                with gzip.open(os.path.join(d + "/f_count", fn), "rb") as fh:
                    for line in fh:
                        if line[:1] == b"{":
                            heads += 1
                        else:
                            items += 1
        assert items == 0 and heads >= 6, (items, heads)
        size = lambda p: sum(os.path.getsize(os.path.join(p, f)) for f in os.listdir(p) if f.endswith(".gz"))  # noqa: E731
        assert size(d + "/f_count") < size(d + "/f_list"), (size(d + "/f_count"), size(d + "/f_list"))
        # 재개는 처음 조건으로 — '목록 없이'로 시작한 스캔을 이어 갈 때 조건이 달라져 있어도 처음 것을 쓴다
        c = FF.Collector({"patterns": ["*.log", "*.dat"]}, d + "/f_count")
        assert c.start(resumed_done=set()) and c.spec.get("list") is False and c.worker_spec()["list"] is False
        c.finish(complete=False)
        c = FF.Collector({"patterns": ["*.log", "*.dat"], "list": False}, d + "/f_list")
        assert c.start(resumed_done=set()) and "list" not in c.spec
        c.finish(complete=False)
        # 건너뛴 폴더 — 목록 없이도 그 폴더의 머리줄을 걸러 낸다(센 수와 조각의 합계가 어긋나지 않게)
        c = FF.Collector({"patterns": ["*.log"], "list": False}, d + "/f_skip")
        assert c.start(resumed_done=set())
        w = FF.UnitWriter(c.worker_spec(), "u1", "/x")
        mode = 0o100644
        w.add(None, "/x/keep", [("a.log", 10, 1, 0, 0, mode), ("b.log", 5, 1, 0, 0, mode)])
        b2 = w.add(None, "/x/skip", [("c.log", 7, 1, 0, 0, mode)])
        w.cancel(b2)
        res = w.close()
        assert res["n"] == [2] and res["b"] == [15] and res["lost"] == 0 and res["err"] is None, res
        with gzip.open(os.path.join(d + "/f_skip", res["file"]), "rb") as fh:
            lines = fh.read().splitlines()
        assert len(lines) == 1 and json.loads(lines[0].decode())["d"] == "keep" \
            and json.loads(lines[0].decode())["c"] == [[0, 2, 15]], lines
        c.finish(complete=False)
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("B 끝에서 끝: 수·용량·폴더별 합계는 목록 저장과 같음 · 조각에 항목 줄 없음 · 재개는 처음 조건 · 건너뛴 폴더 OK")


# ---------------------------------------------------------------- C · D
def check_cd_server() -> None:
    d = tempfile.mkdtemp(prefix="iu270c_")
    httpd = None
    hooks, mails = [], []
    o_send, o_mail = NT.send, NT.send_email
    NT.send = lambda url, payload, *a, **k: hooks.append(payload) or True
    NT.send_email = lambda settings, subject, body, *a, **k: mails.append((subject, body)) or True
    try:
        root = d + "/mnt/nas01/projects"
        n, want = _tree(root)
        httpd = SV.serve(os.path.join(d, "data"), host="127.0.0.1", port=0, enable_scan=True)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        base = "http://127.0.0.1:%d" % httpd.server_address[1]
        ctl = httpd.RequestHandlerClass.controller
        hdr = {"Content-Type": "application/json", "X-Requested-With": "isilon-usage"}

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

        def get(path, raw=False):
            try:
                with urllib.request.urlopen(base + path, timeout=30) as r:
                    b = r.read()
                    return (r.status, b) if raw else json.loads(b.decode())
            except urllib.error.HTTPError as e:
                b = e.read()
                return (e.code, b) if raw else dict(json.loads(b.decode() or "{}"), _code=e.code)

        def wait_done(sid):
            end = time.time() + 60
            while time.time() < end:
                sc = get("/api/scans")
                if [s for s in sc["scans"] if s["id"] == sid and s["status"] == "done"] and sid not in sc["running"]:
                    return
                time.sleep(0.05)
            raise AssertionError("스캔이 끝나지 않음")

        def scan(find):
            st, j = post("/api/scan/start", {"path": root, "engine": "pscan", "find": find})
            assert st == 200 and j["ok"], (st, j)
            wait_done(j["scan_id"])
            return j["scan_id"]

        def wait_notice(k):
            end = time.time() + 20
            while (len(mails) < k or len(hooks) < k) and time.time() < end:
                time.sleep(0.03)
            assert len(mails) >= k and len(hooks) >= k, (len(mails), len(hooks), k)

        # 메일이 가는지 알려 주는 값 — 설정이 없으면 사유
        nd = get("/api/settings")["server"]["notify_done"]
        assert nd["on"] is False and "SMTP" in nd["why"] and nd["to"] == [], nd
        ctl.settings.update({"smtp_host": "127.0.0.1"})
        nd = get("/api/settings")["server"]["notify_done"]
        assert nd["on"] is False and "받는 메일" in nd["why"], nd
        ctl.settings.update({"notify_email": "a@x.com, 김철수 <b@x.com>", "notify_on_done": False})
        nd = get("/api/settings")["server"]["notify_done"]
        assert nd["on"] is False and "꺼져" in nd["why"] and nd["to"] == ["a@x.com", "b@x.com"], nd
        ctl.settings.update({"notify_on_done": True, "notify_webhook": "http://127.0.0.1:9/hook"})
        nd = get("/api/settings")["server"]["notify_done"]
        assert nd == {"on": True, "to": ["a@x.com", "b@x.com"], "why": None}, nd

        # ---- C: 목록 없이 센 스캔
        sid = scan({"patterns": ["*.log", "*.dat"], "list": False})
        wait_notice(1)
        sm = get("/api/find/summary?scan=%d" % sid)
        f = sm["find"]
        assert f["count_only"] is True and sm["list_why"] == FF.COUNT_ONLY_WHY and f["complete"] is True, (f, sm.get("list_why"))
        assert f["n"] == [want["*.log"][0], want["*.dat"][0]] and f["bytes"] == want["*.log"][1] + want["*.dat"][1], f
        tr = get("/api/find/tree?scan=%d" % sid)
        assert tr["ok"] and tr["total"][0] == f["total"] and sorted(c["name"] for c in tr["children"]) == ["a", "b", "c"], tr
        assert sum(c["n"] for c in tr["children"]) == f["total"] and sum(c["b"] for c in tr["children"]) == f["bytes"]
        o_lf = FF.list_found                                     # 항목 줄이 없다 — 조각(머리줄 전부)을 읽지 않고 답한다
        FF.list_found = lambda *a, **k: (_ for _ in ()).throw(AssertionError("목록 없이 센 스캔의 조각을 읽었다"))
        try:
            ls = get("/api/find/list?scan=%d" % sid)
        finally:
            FF.list_found = o_lf
        assert ls["ok"] and ls["rows"] == [] and ls["more"] is False and ls["list_why"] == FF.COUNT_ONLY_WHY, ls
        for fmt in ("csv", "paths", "paths0", "sh"):
            code, body = get("/api/find/export?scan=%d&fmt=%s" % (sid, fmt), raw=True)
            assert code == 409 and "목록 없이" in body.decode(), (fmt, code, body[:80])
        ctl.setup_op_password("test1234")
        tok = ctl.unlock("test1234")["token"]
        for on in (False, True):                                  # 지우기를 켜도 사유는 같다(켜라는 안내를 하지 않는다)
            ctl.settings["find_delete"] = on
            s = get("/api/find/delete/status?scan=%d" % sid)
            assert s["can"] is False and s["why"] == FF.COUNT_ONLY_WHY and s["dry_can"] is False \
                and s["dry_why"] == FF.COUNT_ONLY_WHY, (on, s.get("why"), s.get("dry_why"))
            st, j = post("/api/find/delete/prepare", {"scan_id": sid, "path": root + "/a"}, tok)
            assert st == 403 and j["reason"] == FF.COUNT_ONLY_WHY, (st, j)
            st, j = post("/api/find/delete/dry", {"scan_id": sid, "sample": "all"}, tok)
            assert st == 403 and j["reason"] == FF.COUNT_ONLY_WHY, (st, j)
        assert sum(len(fs) for _, _, fs in os.walk(root)) == n

        # ---- D: 알림(목록 없이)
        subj, body = mails[0]
        tot, tb = f["total"], f["bytes"]
        assert "스캔 완료" in subj and ("찾은 파일 %s개" % "{:,}".format(tot)) in subj, subj
        assert "파일 찾기" in body and "이름 2개 · 목록 없이 수·용량만" in body and "저장하지 않음" in body, body
        assert ("찾은 파일: %s개" % "{:,}".format(tot)) in body and "*.log : %d개" % want["*.log"][0] in body \
            and "*.dat : %d개" % want["*.dat"][0] in body, body
        assert "조사 용량" in body                                                        # 예전 내용은 그대로
        hk = hooks[0]
        assert hk["event"] == "scan_finished" and hk["scan_id"] == sid and hk["total_files"] == n, hk
        hf = hk["find"]
        assert hf["total"] == tot and hf["bytes"] == tb and hf["count_only"] is True and hf["complete"] is True \
            and hf["dir"] is None and hf["names_more"] == 0, hf
        assert [(x["name"], x["n"], x["bytes"]) for x in hf["names"]] == [
            ("*.log", want["*.log"][0], want["*.log"][1]), ("*.dat", want["*.dat"][0], want["*.dat"][1])], hf["names"]
        assert hf["text"].startswith("찾은 파일 %s개(" % "{:,}".format(tot)) and "일부만" not in hf["text"] \
            and hf["text"].endswith("이름 2개 · 목록 없이 수·용량만"), hf["text"]
        # 웹훅의 사람이 읽는 한 줄(text — Slack 은 이것만 보인다)에도 찾은 결과가 붙는다. 찾기가 없으면 예전과 같다
        sent = []

        class _Resp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        o_open = NT.netutil.urlopen
        NT.netutil.urlopen = lambda req, timeout=None: sent.append(json.loads(req.data.decode("utf-8"))) or _Resp()
        try:
            assert o_send("http://127.0.0.1:9/hook", hk) is True
            assert o_send("http://127.0.0.1:9/hook", dict(hk, find=None)) is True
            assert o_send("http://127.0.0.1:9/hook", dict(hk, text="내가 정한 글")) is True
        finally:
            NT.netutil.urlopen = o_open
        assert sent[0]["text"].endswith(" · " + hf["text"]) and sent[0]["text"].startswith("[isilon_usage] 스캔 done"), sent[0]["text"]
        assert "찾은 파일" not in sent[1]["text"] and sent[2]["text"] == "내가 정한 글", (sent[1]["text"], sent[2]["text"])
        # 끝까지 가지 않은 스캔의 수는 일부다 — 제목에 '일부만', 하나도 못 찾았으면 제목에는 적지 않는다(본문에는 있다)
        o_fn = ctl._find_notice
        try:
            for tot_, want_subj in ((5, "찾은 파일 5개(50 B, 일부만)"), (0, None)):
                ctl._find_notice = lambda row, t=tot_: dict(hf, total=t, bytes=t * 10, complete=False, names=[], names_more=0)
                k = len(mails)
                ctl._on_scan_finished(sid)
                wait_notice(k + 1)
                subj, body = mails[k]
                assert (want_subj in subj) if want_subj else ("찾은 파일" not in subj), subj
                assert "일부만 찾은 값" in body, body
        finally:
            ctl._find_notice = o_fn
        base_n = len(mails)                                       # 여기까지 온 알림 수(아래는 여기서부터 센다)

        # 목록으로 저장한 스캔 — 예전처럼 다 되고, 알림에는 목록 폴더가 적힌다
        sid2 = scan({"patterns": ["*.dat"]})
        wait_notice(base_n + 1)
        sm2 = get("/api/find/summary?scan=%d" % sid2)
        assert sm2["find"]["count_only"] is False and sm2["list_why"] is None, sm2["find"]
        ls2 = get("/api/find/list?scan=%d" % sid2)
        assert len(ls2["rows"]) == 60 and ls2["list_why"] is None, len(ls2["rows"])
        code, body2 = get("/api/find/export?scan=%d&fmt=csv" % sid2, raw=True)
        assert code == 200 and body2.count(b"\n") >= 60, code
        s = get("/api/find/delete/status?scan=%d" % sid2)
        assert s["can"] is True and s["dry_can"] is True, s.get("why")
        subj, body = mails[base_n]
        assert "찾은 파일 60개" in subj and "일부만" not in subj and "저장하지 않음" not in body \
            and sm2["find"]["dir"] in body, (subj, body)
        assert hooks[base_n]["find"]["count_only"] is False and hooks[base_n]["find"]["dir"] == sm2["find"]["dir"]

        # 찾기를 하지 않은 스캔 — 알림은 예전과 같다(찾기 줄 없음)
        st, j = post("/api/scan/start", {"path": root, "engine": "pscan", "find": False})
        assert st == 200 and j["ok"], (st, j)
        wait_done(j["scan_id"])
        wait_notice(base_n + 2)
        subj, body = mails[base_n + 1]
        assert "찾은 파일" not in subj and "파일 찾기" not in body and hooks[base_n + 1]["find"] is None, \
            (subj, hooks[base_n + 1].get("find"))
        assert ctl._find_notice_text(None) == ""

        # 설정의 기본 찾기(예약·포털·반복 스캔) — find_count_only
        st, j = post("/api/settings", {"find_count_only": "yes"}, tok)
        assert st == 400 and "find_count_only" in j.get("reason", ""), (st, j)
        st, j = post("/api/settings", {"find_patterns": ["*.log"], "find_auto": True, "find_count_only": True}, tok)
        assert st == 200 and j.get("ok"), (st, j)
        assert get("/api/settings")["settings"]["find_count_only"] is True
        r = ctl.start_scan(root, engine="pscan", confirm_outside=True)       # find=None → 설정의 기본 찾기
        assert r.get("ok"), r
        wait_done(r["scan_id"])
        fa = get("/api/find/summary?scan=%d" % r["scan_id"])["find"]
        assert fa["count_only"] is True and fa["patterns"] == ["*.log"] and fa["total"] == want["*.log"][0], fa
        st, j = post("/api/settings", {"find_count_only": False}, tok)
        r = ctl.start_scan(root, engine="pscan", confirm_outside=True)
        wait_done(r["scan_id"])
        assert get("/api/find/summary?scan=%d" % r["scan_id"])["find"]["count_only"] is False
        assert ST.sanitize({"find_count_only": 1})["find_count_only"] is False and ST.DEFAULTS["find_count_only"] is False
        assert ST.sanitize({"find_count_only": True})["find_count_only"] is True and ST.sanitize({})["find_count_only"] is False
    finally:
        NT.send, NT.send_email = o_send, o_mail
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()
        shutil.rmtree(d, ignore_errors=True)
    print("C 서버: 요약·폴더 묶음은 되고 목록·내려받기·지우기·모의 실행은 사유와 함께 거절 · 설정의 기본 찾기 OK")
    print("D 알림: 메일 제목·본문과 웹훅에 찾은 수·용량·조건 · 찾기 없는 스캔은 예전과 같음 OK")


# ---------------------------------------------------------------- E
def check_e_portal() -> None:
    fi = {"patterns": ["*.log"], "n": [3], "bytes": 30, "complete": True}
    assert P._sanitize_find(dict(fi))["count_only"] is False                             # 구버전 엣지(값 없음)
    assert P._sanitize_find(dict(fi, count_only=True))["count_only"] is True
    for v in (1, "true", "yes", [1], {"a": 1}, None, False):
        assert P._sanitize_find(dict(fi, count_only=v))["count_only"] is False, v
    assert "x.count_only" in _read("portal.html")
    print("E 포탈: count_only 는 참일 때만 참 · 화면 표시 OK")


# ---------------------------------------------------------------- F
def check_f_ui_docs() -> None:
    html = _read("dashboard.html")
    for s in ('name="findList"', 'value="count"', "findCountOnly()", "sp.list = false", "findMailNote", "notify_done",
              "setFindCountOnly", "find_count_only", "s.list_why", "l.list_why", "목록 없이 수·용량만"):
        assert s in html, s
    en = _read("i18n_en.js")
    for s in ("목록으로 저장", "목록 없이 수·용량만", "찾은 결과"):
        assert '"%s"' % s in en, s
    src = _read("server.py")
    assert "def _find_notice(" in src and "def notify_done_status(" in src and '"find": self._find_notice(row)' in src
    v = tuple(int(x) for x in __version__.split(".")[:2])
    assert v >= (2, 7) and SCHEMA_VERSION == 17, (__version__, SCHEMA_VERSION)                   # 스키마는 그대로
    ch = _read("CHANGELOG.md", REPO)
    assert "## [2.7.0]" in ch and "목록 없이" in ch and "find_count_only" in ch and "메일" in ch, "CHANGELOG"
    ug = _read(os.path.join("docs", "USER_GUIDE.md"), REPO)
    assert "목록 없이 수·용량만" in ug and "find_count_only" in ug, "USER_GUIDE"
    assert "목록 없이" in _read("README.md", REPO), "README"
    assert "2.7.0" in _read(os.path.join("docs", "PROMPT_HISTORY.md"), REPO)
    print("F 화면·문서·버전 OK (%s)" % __version__)


# ---------------------------------------------------------------- G
def check_g_totals_after_done() -> None:
    """상태는 먼저 '끝남'으로 바뀌고 누적 결과는 그 뒤(작업 파일 저장 다음)에 다시 센다. 화면은 '끝남'을 보면 더 묻지
    않으므로, 그 틈의 조회도 이번에 지운 것을 담아야 한다(저장을 붙잡아 그 틈을 만들어 확인한다)."""
    from isilon_usage import finddelete as FD
    d = tempfile.mkdtemp(prefix="iu270g_")
    gate, entered = threading.Event(), threading.Event()
    orig = FD.Job.save

    def save(self):
        if self.state == "done":
            entered.set()
            gate.wait(20)
        return orig(self)

    try:
        root, fdir = d + "/r", d + "/f"
        _tree(root)
        _find(root, fdir, {"patterns": ["*.dat"]})
        m = FD.Manager(audit=lambda *a: None)
        assert m.prepare(scan_id=1, root=root, found_dir=fdir, path=root, workers=2)["ok"]
        end = time.time() + 30
        while m.current().state != "ready" and time.time() < end:
            time.sleep(0.01)
        j = m.current()
        assert j.state == "ready" and j.count == 60, (j.state, j.count)
        assert m.totals(fdir)["deleted"] == 0                       # 화면이 시작 전에 읽어 둔 값(기억됨)
        FD.Job.save = save
        assert m.start(j.id, 60)["ok"]
        assert entered.wait(30), "끝 상태에 이르지 못함"
        assert j.state == "done" and j._thread.is_alive()           # 상태는 끝남 — 저장·다시 세기는 아직
        assert m.totals(fdir)["deleted"] == 60, m.totals(fdir)      # 고치기 전: 0(시작 전 값)
        st = m.status(fdir)
        assert st["job"]["state"] == "done" and st["totals"]["deleted"] == 60, st["totals"]
        gate.set()
        j._thread.join(20)
        assert not j._thread.is_alive() and not j._tally
        assert m.totals(fdir) == {"deleted": 60, "gone": 0, "changed": 0, "failed": 0, "unsafe": 0, "pending": 0}
        assert FD.count_status(fdir)["deleted"] == 60                # 다시 센 값(파일 기준)과 같다
    finally:
        FD.Job.save = orig
        gate.set()
        shutil.rmtree(d, ignore_errors=True)
    print("G 지우기 직후의 누적 결과: 저장이 끝나기 전의 조회도 이번에 지운 것까지 OK")


def main() -> int:
    check_a_spec()
    check_b_end_to_end()
    check_cd_server()
    check_e_portal()
    check_f_ui_docs()
    check_g_totals_after_done()
    print("\n2.7.0 회귀: 전부 통과")
    return 0


if __name__ == "__main__":
    sys.exit(main())
