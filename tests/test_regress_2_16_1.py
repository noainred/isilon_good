#!/usr/bin/env python3
"""2.16.1 회귀 — 디버깅·소스 리뷰에서 고친 것. 모두 ‘작업이 끝나는 순간’에 걸친 틈이다.

  A  확장자별 합(예전 목록을 뒤에서 세는 중): 세는 작업이 끝나는 순간에 걸친 요청이 ‘세는 중도 아니고 수도 없는’ 답을 받지 않는다
  B  내용 점검의 끝 처리: 끝 상태는 마지막 기록을 쓰기 직전에 · 뒷일을 부른 뒤에 ‘끝남’ — 그 사이 내내 ‘손이 가 있다’ ·
     마지막 기록을 쓰지 못해도(디스크가 참) 끝난 것으로 답하고 알린다
  C  서버: 자동 업그레이드를 미루는 구간에 틈이 없다 · ‘저장하는 중’은 그 점검만 · 붙임이 든 메일이 거절되면 붙임 없이 한 번 더 ·
     설정 값 검사
  D  찾은 파일 지우기: 끝 처리(마지막 기록)를 하는 동안은 ‘손이 가 있다’ · 내릴 때 그것까지 기다린다
  E  자동 업그레이드: 버전을 확인한 뒤 · 내려받은 뒤에 바쁜지 다시 본다
  F  콘솔(rmlist) 모니터: 화면이 [M] 메뉴를 보인 순간(작업 프로세스는 아직 마무리 중)에 누른 글쇠를 버리지 않는다
  G  화면 · 문서
"""
import errno
import json
import os
import random
import shutil
import socketserver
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

import test_regress_2_12_0 as T12  # noqa: E402 — 확장자를 아는 시험 폴더(_tree) · 예전 목록으로 바꾸기(_strip_y)
import test_regress_2_14_0 as T14  # noqa: E402 — 판정을 아는 시험 폴더(_tree)
import test_regress_2_16_0 as T16  # noqa: E402 — 받은 메일 읽기(_mail)
from isilon_usage import __version__  # noqa: E402
from isilon_usage import checkxlsx as CX  # noqa: E402
from isilon_usage import contentcheck as CC  # noqa: E402
from isilon_usage import finddelete as FD  # noqa: E402
from isilon_usage import findext as FX  # noqa: E402
from isilon_usage import findfiles as FF  # noqa: E402
from isilon_usage import notify as NT  # noqa: E402
from isilon_usage import pscan  # noqa: E402
from isilon_usage import rmlist as RM  # noqa: E402
from isilon_usage import rmlistui as RU  # noqa: E402
from isilon_usage import server as SV  # noqa: E402
from isilon_usage import upgrade as UP  # noqa: E402


def _until(pred, secs=20.0) -> bool:
    end = time.time() + secs
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.01)
    return False


# ───────────────────────────── A ─────────────────────────────

def check_a_ext_race() -> None:
    """불변: ‘세는 중’이 아니라고(building None) 답했으면 — 세는 작업이 오류 없이 끝난 한 — 수가 다 들어 있어야 한다.
    (2.12.0~2.16.0: 요청이 곁 파일을 훑은 직후에 세는 작업이 끝나면 building None · rows 빈 답이 한 번 나갔다 — CI 에서 드러남.)"""
    d = tempfile.mkdtemp(prefix="iu2161a_")
    o_cp, o_wait, o_scan = FX.count_part, FX.WAIT_SECS, FX._side_scan
    gate = threading.Event()
    try:
        root = d + "/tree"
        files = T12._tree(root)
        want, tot = T12._brute(files, root)
        fdir = d + "/found"
        T12._scan(root, fdir, {"period": T12.PERIOD})
        T12._strip_y(fdir)                                       # 2.12.0 이전의 목록 — 확장자별 합이 적혀 있지 않다

        def reset():
            FX.stop_dir(fdir)
            try:
                os.remove(FX._side_path(fdir))
            except OSError:
                pass
            FX._CACHE.clear()
            gate.clear()

        def held(path, tick=None, stop=None):                    # 세는 작업은 문이 열릴 때까지 기다린다
            gate.wait(20)
            return o_cp(path, tick, stop)

        seen = [0]
        fire = [0]

        def scan(found_dir, wanted, fn=None):
            r = o_scan(found_dir, wanted, fn)
            if fn is not None and found_dir == fdir:             # 요청 쪽의 훑기만 센다(세는 작업도 같은 함수를 쓴다)
                seen[0] += 1
                if seen[0] == fire[0]:                           # 이 훑기가 끝난 바로 뒤에 세는 작업을 끝낸다
                    gate.set()
                    b = FX.build_of(found_dir)
                    if b is not None and b.thread is not None:
                        b.thread.join(20)
            return r

        def ok(r) -> bool:
            return r["building"] is not None or (T12._rows(r) == want and r["counted"] == tot)

        FX.count_part, FX._side_scan, FX.WAIT_SECS = held, scan, 0.05
        # ① 기다린 뒤의 훑기 직후에 끝난다(CI 에서 난 경우)
        reset()
        seen[0], fire[0] = 0, 2
        r = FX.rollup(fdir, root)
        b = FX.build_of(fdir)
        assert b is not None and b.done and not b.err, (b and b.err)
        assert ok(r), r
        r = FX.rollup(fdir, root)
        assert r["building"] is None and T12._rows(r) == want and r["old"] is True and r["error"] is None, r
        # ② 다른 요청이 띄운 세는 작업이, 이 요청의 첫 훑기 직후에 끝난다
        reset()
        seen[0], fire[0] = 0, 0
        r = FX.rollup(fdir, root)
        assert r["building"] is not None and r["rows"] == [], r  # 문이 닫혀 있다 — ‘세는 중’
        fire[0] = seen[0] + 1
        r = FX.rollup(fdir, root)
        assert FX.build_of(fdir).done and ok(r), r
        assert _until(lambda: FX.rollup(fdir, root)["building"] is None)
        assert T12._rows(FX.rollup(fdir, root)) == want
        # ③ 끝나는 때를 무작위로(기다리는 시간의 앞뒤) — 어느 때에 끝나도 불변이 지켜진다
        FX._side_scan = o_scan
        FX.WAIT_SECS = 0.02
        rnd = random.Random(2161)
        for i in range(40):
            reset()
            t = threading.Timer(rnd.uniform(0.0, 0.05), gate.set)
            t.start()
            try:
                r = FX.rollup(fdir, root)
                assert ok(r), (i, r)
            finally:
                t.join()
            assert _until(lambda: FX.rollup(fdir, root)["building"] is None), i
            r = FX.rollup(fdir, root)
            assert T12._rows(r) == want and r["counted"] == tot and r["error"] is None, (i, r)
        # 세지 않게 하면(build=False) 있는 값만 — 예전과 같다
        reset()
        r = FX.rollup(fdir, root, build=False)
        assert r["building"] is None and r["rows"] == [] and r["old"] is True and FX.build_of(fdir) is None
    finally:
        gate.set()
        FX.count_part, FX.WAIT_SECS, FX._side_scan = o_cp, o_wait, o_scan
        FX.stop_all(5.0)
        shutil.rmtree(d, ignore_errors=True)
    print("A 확장자별 합: 세는 작업이 끝나는 순간에 걸친 요청 — 훑은 직후에 끝남 · 다른 요청이 띄운 작업이 끝남 · 무작위 40번")


# ───────────────────────────── B ─────────────────────────────

def check_b_check_finish() -> None:
    d = tempfile.mkdtemp(prefix="iu2161b_")
    o_top, o_write = CC.Job._top_folders, CC._write_json
    gate, inside = threading.Event(), threading.Event()
    try:
        root = d + "/tree"
        T14._tree(root)
        # ① 끝 처리(폴더 세기 — 느린 NAS 를 흉내 낸다)를 하는 동안: 아직 ‘도는 중’으로 보이고 손이 가 있다
        seen = []

        def held(self, count_files):
            inside.set()
            gate.wait(20)
            return o_top(self, count_files)

        def on_end(res):                                        # 뒷일은 ‘끝남’을 알리기 전에 불린다
            seen.append((res["state"], runner.active() is not None, runner.working(), bool(res.get("folders"))))
        CC.Job._top_folders = held
        runner = CC.Runner(d + "/checks", on_end=on_end)
        rid = runner.start(root=root, depth="deep", tools={})["id"]
        job = runner.active()
        assert inside.wait(20)
        assert job.alive() and runner.working() is True and job.state == "running", job.state
        st = runner.status()
        assert st["active"] is True and st["job"]["state"] == "running", st["job"]["state"]
        assert job.pause() is False and job.resume() is False and runner.op("pause")["ok"] is False
        try:
            CX.build(runner, rid, open(os.devnull, "wb"))        # 끝났다고 보이지 않으니 보고서도 아직이다
            raise AssertionError("끝나기 전에 보고서를 만들었다")
        except ValueError:
            pass
        with open(os.path.join(d, "checks", rid, "result.json"), encoding="utf-8") as fh:
            assert json.load(fh)["state"] == "running"
        assert seen == []
        gate.set()
        assert job.join(20) and job.state == "done" and job.saved is True
        assert seen == [("done", True, True, True)], seen       # 뒷일이 불릴 때: 끝 상태 · 아직 도는 작업 · 손이 가 있음 · 폴더 수 있음
        assert runner.working() is False and runner.active() is None
        with open(os.path.join(d, "checks", rid, "result.json"), encoding="utf-8") as fh:
            assert json.load(fh)["state"] == "done"
        CC.Job._top_folders = o_top
        # 멈춰 둔 것을 그만둘 때: 끝 처리 중에도 손이 가 있다(예전에는 멈춤 상태라 아니었다) · 끝 상태는 ‘그만둠’
        time.sleep(1.1)
        inside.clear()
        gate.clear()
        CC.Job._top_folders = held
        runner.start(root=root, rate=5, tools={})
        job = runner.active()
        assert T14._wait(None, lambda: job.pause(), 10) and runner.working() is False       # 멈춰 둔 동안은 미루지 않는다
        job.cancel()
        assert inside.wait(20) and runner.working() is True and job.state == "paused"
        gate.set()
        assert job.join(20) and job.state == "canceled"
        CC.Job._top_folders = o_top

        # ② 마지막 기록을 쓰지 못한다(디스크가 찼다): 끝난 것으로 답하고(메모리의 값) 뒷일도 불린다
        time.sleep(1.1)
        del seen[:]
        fails = [0]

        def full(path, obj):
            if path.endswith("result.json") and obj.get("state") in ("done", "canceled", "error"):
                fails[0] += 1
                raise OSError(errno.ENOSPC, "No space left on device")
            return o_write(path, obj)
        CC._write_json = full
        rid2 = runner.start(root=root, depth="deep", tools={})["id"]
        job = runner.active()
        assert job.join(20) and fails[0] == 2                    # 끝에서 한 번 · 오래된 기록을 정리한 뒤 한 번 더
        assert job.saved is False and job.err.startswith("기록을 적지 못함") and "No space" in job.err, job.err
        assert seen == [("done", True, True, True)], seen
        with open(os.path.join(d, "checks", rid2, "result.json"), encoding="utf-8") as fh:
            assert json.load(fh)["state"] == "running"           # 디스크의 기록은 도는 중에 멈춰 있다
        st = runner.status()
        assert st["active"] is False and st["job"]["id"] == rid2 and st["job"]["state"] == "done", st["job"]
        assert st["job"]["err"].startswith("기록을 적지 못함") and st["job"]["suspect"] == 11
        rr = runner.runs()
        assert rr[0]["id"] == rid2 and rr[0]["state"] == "done" and rr[0]["suspect"] == 11, rr[0]
        assert runner.result(rid2)["state"] == "done" and runner.summary()["suspect"] == 11
        assert runner.files(rid2, verdict="suspect")["total"] == 11              # 목록 파일은 그대로 있다
        CC._write_json = o_write
        time.sleep(1.1)
        rid3 = runner.start(root=root, tools={})["id"]           # 다음 점검이 돈 뒤에도 앞의 것은 끝난 것으로 보인다
        assert runner.active().join(20)
        assert [x["state"] for x in runner.runs()[:2]] == ["done", "done"] and runner.result(rid2)["state"] == "done"
        assert runner.delete(rid2)["ok"] and runner.raw(rid2) is None and rid2 not in runner._unsaved
        # 정리한 뒤 다시 쓰니 된다(자리가 났다): 사유를 남기지 않는다
        time.sleep(1.1)
        once = [0]

        def full_once(path, obj):
            if path.endswith("result.json") and obj.get("state") == "done" and not once[0]:
                once[0] = 1
                raise OSError(errno.ENOSPC, "No space left on device")
            return o_write(path, obj)
        CC._write_json = full_once
        rid4 = runner.start(root=root, tools={})["id"]
        job = runner.active()
        assert job.join(20) and once[0] == 1 and job.saved is True and job.err is None and runner._unsaved == {}
        with open(os.path.join(d, "checks", rid4, "result.json"), encoding="utf-8") as fh:
            r = json.load(fh)
        assert r["state"] == "done" and r["err"] is None and rid3 != rid4
    finally:
        gate.set()
        CC.Job._top_folders, CC._write_json = o_top, o_write
        shutil.rmtree(d, ignore_errors=True)
    print("B 내용 점검의 끝 처리: 끝 상태는 마지막에 · 뒷일은 ‘끝남’ 전에 · 그동안 손이 가 있음(멈춤·보고서 거절) · 마지막 기록을 못 써도 끝난 것으로")


# ───────────────────────────── C ─────────────────────────────

class _SmtpLimit(socketserver.StreamRequestHandler):
    """크기 상한이 있는 받는 서버 — 넘는 글은 DATA 뒤에 552 로 거절한다(회사 메일 서버가 흔히 이렇게 한다)."""

    def handle(self) -> None:
        w = self.wfile.write
        w(b"220 test ESMTP\r\n")
        while True:
            line = self.rfile.readline()
            if not line:
                return
            cmd = line.strip().upper()
            if cmd.startswith((b"EHLO", b"HELO")):
                w(b"250-test\r\n250 8BITMIME\r\n")
            elif cmd.startswith(b"DATA"):
                w(b"354 go\r\n")
                buf = []
                while True:
                    ln = self.rfile.readline()
                    if not ln or ln == b".\r\n":
                        break
                    buf.append(ln[1:] if ln.startswith(b"..") else ln)
                raw = b"".join(buf)
                self.server.tries.append(len(raw))
                if len(raw) > self.server.limit:
                    w(b"552 5.3.4 message size exceeds fixed limit\r\n")
                else:
                    self.server.box.append(raw)
                    w(b"250 ok\r\n")
            elif cmd.startswith(b"QUIT"):
                w(b"221 bye\r\n")
                return
            else:
                w(b"250 ok\r\n")


def check_c_server() -> None:
    d = tempfile.mkdtemp(prefix="iu2161c_")
    httpd = None
    srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), _SmtpLimit)
    srv.daemon_threads = True
    srv.box, srv.tries, srv.limit = [], [], 1 << 30
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    send0 = NT.send
    NT.send = lambda url, payload, **kw: True
    o_top, o_prune = CC.Job._top_folders, CC.Runner._prune
    try:
        root = d + "/mnt/nas01/design"
        T14._tree(root)
        data_dir = os.path.join(d, "data")
        httpd = SV.serve(data_dir, host="127.0.0.1", port=0, enable_scan=True)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        base = "http://127.0.0.1:%d" % httpd.server_address[1]
        ctl = httpd.RequestHandlerClass.controller
        ctl.setup_op_password("test1234")
        tok = ctl.unlock("test1234")["token"]
        ctl.settings.update(notify_email="ops@example.com", smtp_host="127.0.0.1", smtp_port=srv.server_address[1],
                            smtp_tls=False, notify_on_done=True, notify_on_error=True)

        def post(path, body):
            req = urllib.request.Request(base + path, data=json.dumps(body).encode(),
                                         headers={"Content-Type": "application/json", "X-Requested-With": "isilon-usage",
                                                  "X-Op-Token": tok})
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read().decode())

        def idle() -> bool:
            return ctl.contentcheck.active() is None and ctl._check_finishing == 0

        # ① 자동 업그레이드를 미루는 구간에 틈이 없다 — 끝 처리의 세 군데를 느리게 해 놓고 내내 ‘바쁜가’를 본다
        #    (2.16.0 까지: 폴더를 세는 동안 · 오래된 기록을 정리하는 동안에 ‘바쁘지 않음’이 끼어 있었다)
        def slow_top(self, count_files):
            time.sleep(0.4)
            return o_top(self, count_files)

        def slow_prune(self):
            time.sleep(0.4)
            return o_prune(self)
        save0 = ctl._check_report_save
        ctl._check_report_save = lambda r: (time.sleep(0.4), save0(r))[1]
        CC.Job._top_folders, CC.Runner._prune = slow_top, slow_prune
        samples = []
        stop = threading.Event()

        def watch():
            while not stop.is_set():
                samples.append((ctl._upgrade_busy()[0], ctl.contentcheck.working(), ctl._check_finishing, time.monotonic()))
                time.sleep(0.005)
        assert ctl._upgrade_busy() == (False, None)
        rid = post("/api/check/start", {"path": root, "depth": "deep"})["id"]
        th = threading.Thread(target=watch, daemon=True)
        th.start()
        assert T14._wait(None, lambda: len(srv.box) == 1, 30) and T14._wait(None, idle, 30)
        time.sleep(0.1)
        stop.set()
        th.join(5)
        CC.Job._top_folders, CC.Runner._prune = o_top, o_prune
        ctl._check_report_save = save0
        busy = [x[0] for x in samples]
        first, last = busy.index(True), len(busy) - 1 - busy[::-1].index(True)
        # 세 군데의 0.4초씩을 다 봤다(본 횟수가 아니라 시간으로 — 프로세서가 꽉 찬 서버에서는 보는 쪽도 느리다)
        assert samples[last][3] - samples[first][3] >= 1.0 and last - first >= 10, (first, last, samples[last][3] - samples[first][3])
        gaps = [i for i in range(first, last + 1) if not busy[i]]
        assert gaps == [], (len(gaps), samples[max(0, gaps[0] - 2):gaps[0] + 3])
        assert any(w and not f for _, w, f, _ in samples) and any(f and not w for _, w, f, _ in samples)   # 점검 → 뒷일로 이어졌다
        assert ctl._upgrade_busy() == (False, None)
        res = dict(ctl.contentcheck.result(rid))
        report = ctl.contentcheck.report_of(rid)
        assert report and os.path.isfile(report["path"]) and report["bytes"] > 20000
        # 붙잡힌 뒷일(응답 없는 저장소·메일 서버) 하나가 업그레이드를 끝없이 막지 않는다
        ftok = object()
        ctl._check_fin[ftok] = (rid, time.monotonic())
        try:
            assert ctl._upgrade_busy()[0] is True and "보고서를 저장하는 중" in ctl._upgrade_busy()[1]
            ctl._check_fin[ftok] = (rid, time.monotonic() - SV.CHECK_FIN_MAX - 1)
            assert ctl._upgrade_busy() == (False, None) and ctl._check_finishing == 1 and ctl._check_fin_has(rid)
            assert not ctl._check_fin_has("20200101-000000-abcd")
        finally:
            ctl._check_fin.pop(ftok, None)
        assert SV.CHECK_FIN_MAX == 1800.0

        # ② 붙임이 든 메일을 서버가 크기로 거절하면: 붙임 없이 한 번 더 보낸다(알림 자체를 잃지 않는다)
        del srv.box[:], srv.tries[:]
        ctl._check_notify(res, report)
        subj, body, att = T16._mail(srv.box[0])
        assert len(srv.tries) == 1 and len(att) == 1 and "엑셀 보고서를 붙였습니다" in body      # 상한이 넉넉하면 한 번에 간다
        del srv.box[:], srv.tries[:]
        srv.limit = 20000
        ctl._check_notify(res, report)
        assert len(srv.tries) == 2 and srv.tries[0] > 20000 > srv.tries[1] and len(srv.box) == 1, srv.tries
        subj, body, att = T16._mail(srv.box[0])
        assert att == [] and "의심 11개" in subj and "붙였습니다" not in body
        assert "를 붙인 메일을 보내지 못해 붙이지 않고 다시 보냅니다" in body and "설정의 상한을 낮추세요" in body
        assert ("엑셀 보고서(서버에 저장): %s\n" % report["path"]) in body and "위 경로의 파일이나 화면의" in body
        del srv.box[:], srv.tries[:]
        ctl._check_notify(res, None)                             # 저장하지 않은 곳: ‘위 경로’라고 하지 않는다
        body = T16._mail(srv.box[0])[1]
        assert len(srv.tries) == 2 and "다시 보냅니다" in body and "위 경로" not in body
        del srv.box[:], srv.tries[:]
        srv.limit = 10                                           # 아무 글도 받지 않는 서버: 두 번 해 보고 그친다(예외 없이)
        ctl._check_notify(res, report)
        assert len(srv.tries) == 2 and srv.box == []
        del srv.tries[:]
        ctl.settings["check_report_mail"] = False                # 붙임이 없던 메일은 다시 보내지 않는다
        ctl._check_notify(res, report)
        assert len(srv.tries) == 1
        ctl.settings["check_report_mail"] = True
        srv.limit = 1 << 30

        # ③ 설정: 참/거짓이 아닌 값은 받지 않는다(찾기 설정과 같은 방식) — "false" 같은 글이 ‘켬’으로 저장되지 않게
        for bad in ({"check_report_save": "false"}, {"check_report_mail": 0}, {"check_report_save": None},
                    {"check_report_mail": "off"}):
            r = ctl.update_settings(dict(bad))
            assert r.get("ok") is False and r.get("_status") == 400 and "참/거짓" in r["reason"], (bad, r)
        assert ctl.settings["check_report_save"] is True and ctl.settings["check_report_mail"] is True
        assert ctl.update_settings({"check_report_save": False, "check_report_mail_mb": 7}).get("ok") is not False
        assert ctl.settings["check_report_save"] is False and ctl.settings["check_report_mail_mb"] == 7
        assert ctl.update_settings({"check_report_save": True}).get("ok") is not False and ctl.settings["check_report_mail_mb"] == 7
    finally:
        NT.send = send0
        CC.Job._top_folders, CC.Runner._prune = o_top, o_prune
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()
        srv.shutdown()
        srv.server_close()
        shutil.rmtree(d, ignore_errors=True)
    print("C 서버: 업그레이드를 미루는 구간에 틈 없음(끝 처리 → 뒷일) · 붙잡힌 뒷일의 한도 · 거절된 붙임 메일은 붙임 없이 다시 · 설정 값 검사")


# ───────────────────────────── D ─────────────────────────────

def check_d_delete_tail() -> None:
    d = tempfile.mkdtemp(prefix="iu2161d_")
    o_save = FD.Job.save
    gate, inside = threading.Event(), threading.Event()
    try:
        root, fdir = d + "/mnt/s", d + "/found"
        os.makedirs(root + "/a")
        os.makedirs(fdir)
        for k in range(30):
            with open("%s/a/n%03d.tmp" % (root, k), "wb") as fh:
                fh.write(b"xx")
        sp, err = FF.normalize_spec({"patterns": ["*.tmp"]})
        r = pscan.parallel_scan(root, processes=2, find={"spec": sp, "dir": fdir})
        assert r["find"]["ok"] and r["find"]["total"] == 30, r["find"]
        ended = []
        m = FD.Manager(ended=lambda job, state, hold: ended.append(state))
        assert m.prepare(scan_id=1, root=root, found_dir=fdir, path=root)["ok"]
        assert T14._wait(None, lambda: m.current().state == "ready", 20)
        j = m.current()

        def held(self):                                         # 끝 상태의 마지막 기록이 느리다(느린 디스크 · fsync)
            if self.state == "done":
                inside.set()
                gate.wait(20)
            return o_save(self)
        FD.Job.save = held
        assert m.start(j.id, j.count)["ok"]
        assert inside.wait(20) and j.state == "done"
        # 상태는 이미 ‘끝’ — 그래도 손이 가 있다(자동 업그레이드를 미룬다). 예전에는 None 이었다
        assert m.working() is j and j._ending == 1
        assert FD.load_job(fdir, raw=True)["state"] == "running" and ended == []    # 디스크의 기록은 아직 ‘지우는 중’
        out = []
        th = threading.Thread(target=lambda: (m.shutdown(timeout=15), out.append(time.time())), daemon=True)
        t0 = time.time()
        th.start()
        th.join(0.5)
        assert th.is_alive() and out == []                      # 내릴 때 끝 처리를 기다린다(예전에는 바로 돌아와 다시 시작했다)
        gate.set()
        th.join(15)
        assert out and out[0] - t0 >= 0.4 and j._ending == 0 and m.working() is None
        raw = FD.load_job(fdir, raw=True)
        assert raw["state"] == "done" and raw["deleted"] == 30 and ended == ["done"], (raw["state"], ended)
        assert not any(n.endswith(".tmp") for n in os.listdir(root + "/a"))
        # 끝 처리가 붙잡혀 있어도 내리기는 한도까지만 기다린다
        m.reopen()
        j._ending = 1
        t0 = time.time()
        m.shutdown(timeout=0.3)
        assert 0.25 <= time.time() - t0 < 3.0
        j._ending = 0
    finally:
        gate.set()
        FD.Job.save = o_save
        shutil.rmtree(d, ignore_errors=True)
    print("D 찾은 파일 지우기: 끝 처리(마지막 기록) 중에는 손이 가 있음 · 내릴 때 그것까지 기다림(한도 안에서)")


# ───────────────────────────── E ─────────────────────────────

class _Stop:
    """감시 루프를 한 바퀴만 돌린다."""

    def __init__(self) -> None:
        self.n = 0

    def is_set(self) -> bool:
        self.n += 1
        return self.n > 1

    def wait(self, secs=None) -> bool:
        return True


def check_e_upgrade() -> None:
    names = ("check_remote", "download_archive", "upgrade_from_archive", "upgrade_from_remote", "net_fail_record")
    saved = dict((n, getattr(UP, n)) for n in names)
    d = tempfile.mkdtemp(prefix="iu2161e_")
    try:
        # ① upgrade_from_remote: 내려받은 뒤 · 설치 직전에 묻는다 — 아니라고 하면 설치하지 않는다
        calls = []
        UP.check_remote = lambda url, cur, token=None, timeout=15: {"ok": True, "available": True, "latest": "9.9.9",
                                                                   "download_url": "http://x/b.tar.gz", "sha256": None}
        UP.download_archive = lambda url, dest, token=None, timeout=120, expected_sha256=None: (
            calls.append("download"), {"ok": True, "path": dest + "/b.tar.gz", "size": 3})[1]
        UP.upgrade_from_archive = lambda path, code_dir, cur: (calls.append("install"), {"ok": True, "version": "9.9.9", "from": cur})[1]
        asked = []
        r = saved["upgrade_from_remote"]("http://x", d, "2.16.1", d, before_install=lambda: (asked.append(list(calls)), False)[1])
        assert r["ok"] is False and r["deferred"] is True and "미룹니다" in r["reason"], r
        assert calls == ["download"] and asked == [["download"]]                # 내려받은 뒤에 물었고 · 설치하지 않았다
        del calls[:]
        r = saved["upgrade_from_remote"]("http://x", d, "2.16.1", d, before_install=lambda: True)
        assert r["ok"] is True and calls == ["download", "install"] and not r.get("deferred")
        del calls[:]
        assert saved["upgrade_from_remote"]("http://x", d, "2.16.1", d)["ok"] is True and calls == ["download", "install"]   # 손으로 설치
        UP.download_archive = lambda *a, **k: {"ok": False, "reason": "끊김"}
        r = saved["upgrade_from_remote"]("http://x", d, "2.16.1", d, before_install=lambda: 1 / 0)
        assert r["ok"] is False and r["reason"] == "끊김" and not r.get("deferred")      # 내려받지 못했으면 묻지도 않는다

        # ② 감시 루프: 버전을 확인하는 사이 · 내려받는 사이에 작업이 시작되면 설치하지 않는다
        class Fake:
            def __init__(self, flip_at):
                self.settings = {"upgrade_source": "github", "upgrade_auto": True, "upgrade_url": "http://x", "upgrade_check_secs": 60}
                self.data_dir = d
                self._rate_stop = _Stop()
                self.busy = False
                self.flip_at = flip_at
                self.log, self.restarts, self.installs, self.fails = [], 0, 0, 0

            def _upgrade_busy(self):
                return self.busy, None

            def _upg_set_check(self, info):
                pass

            def _upg_log(self, msg):
                self.log.append(msg)

            def _restart_for_upgrade(self):
                self.restarts += 1

        def run(flip_at):
            f = Fake(flip_at)

            def check(url, cur, token=None, timeout=15):
                if f.flip_at == "check":
                    f.busy = True                                # 버전을 확인하는 사이에 지우기·점검·스캔이 시작됐다
                return {"ok": True, "available": True, "latest": "9.9.9", "download_url": "http://x/b.tar.gz"}

            def remote(url, code_dir, cur, dest, token=None, timeout=120.0, before_install=None):
                f.installs += 1
                if f.flip_at == "download":
                    f.busy = True                                # 내려받는 사이에 시작됐다
                if before_install is not None and not before_install():
                    return {"ok": False, "deferred": True, "reason": "미룸"}
                return {"ok": True, "version": "9.9.9", "from": cur}
            UP.check_remote, UP.upgrade_from_remote = check, remote
            UP.net_fail_record = lambda nb, nk: (setattr(f, "fails", f.fails + 1), 600.0)[1]
            SV.ScanController._upgrade_watch_loop(f)
            return f
        f = run(None)
        assert (f.installs, f.restarts, f.fails) == (1, 1, 0), (f.installs, f.restarts, f.log)
        f = run("check")
        assert (f.installs, f.restarts, f.fails) == (0, 0, 0), (f.installs, f.restarts, f.log)   # 예전에는 설치하고 다시 시작했다
        f = run("download")
        assert (f.installs, f.restarts, f.fails) == (1, 0, 0) and any("설치를 미룹니다" in x for x in f.log), f.log
        f = Fake(None)
        f.busy = True                                            # 처음부터 바쁘면 예전처럼 미룬다
        UP.check_remote = lambda url, cur, token=None, timeout=15: {"ok": True, "available": True, "latest": "9.9.9"}
        UP.upgrade_from_remote = lambda *a, **k: 1 / 0
        SV.ScanController._upgrade_watch_loop(f)
        assert f.restarts == 0
    finally:
        for n, v in saved.items():
            setattr(UP, n, v)
        shutil.rmtree(d, ignore_errors=True)
    print("E 자동 업그레이드: 설치 직전에 다시 묻기(upgrade_from_remote) · 감시 루프 — 확인하는 사이·내려받는 사이에 시작된 작업을 끊지 않음")


# ───────────────────────────── F ─────────────────────────────

class _Term:
    """글쇠를 차례로 내주는 가짜 터미널 — 모니터가 끝없이 머물면 멈춘다."""

    def __init__(self, keys) -> None:
        self.keys = dict(keys)                                  # 몇 번째 읽기에 → 어떤 글쇠
        self.n = 0
        self.screens = []

    def size(self) -> tuple:
        return 120, 40

    def draw(self, lines) -> None:
        self.screens.append("\n".join(lines))

    def key(self, timeout=0.25):
        self.n += 1
        if self.n > 60:
            raise RuntimeError("모니터에서 나오지 못했다")
        return self.keys.get(self.n)


class _Ctx:
    sdir = "/nonexistent-rmlist-state"
    color = False

    def reap(self) -> None:
        pass


def check_f_rmlist_menu_key() -> None:
    o_view = RM.build_view
    try:
        def views(seq):
            it = iter(seq)
            last = [None]

            def bv(ctx):
                try:
                    last[0] = next(it)
                except StopIteration:
                    pass
                run, st = last[0]
                return {"running": run, "version": "t", "by": "", "count": None, "dry": None, "del": None,
                        "live": {"status": st, "mode": "dry", "done": 3, "total": 3, "secs": 1.0, "id": "x"}}
            return bv
        # 화면은 상태 기록이 ‘끝’이면 [M] 메뉴를 보인다 — 작업 프로세스가 아직 살아 있어도(마무리 중)
        assert RU.status_of({"running": True, "live": {"status": "done"}})[3] is False
        assert RU.status_of({"running": True, "live": {"status": "running"}})[3] is True
        # ① 그 순간에 누른 M: 프로세스가 끝나는 대로 메뉴로 간다(예전에는 글쇠가 버려져 모니터에 머물렀다 — 부하 시험에서 드러남)
        RM.build_view = views([(True, "done")] * 6 + [(False, "done")])
        t = _Term({1: "m"})
        assert RM._monitor(t, _Ctx()) == "menu" and 6 <= t.n <= 8, t.n
        for k in ("enter", "esc"):
            RM.build_view = views([(True, "stopped")] * 3 + [(False, "stopped")])
            assert RM._monitor(_Term({1: k}), _Ctx()) == "menu"
        # ② 끝난 뒤에 누른 M 은 바로
        RM.build_view = views([(False, "done")])
        t = _Term({2: "m"})
        assert RM._monitor(t, _Ctx()) == "menu" and t.n == 2
        # ③ 도는 중(화면에 [M] 이 없다)에 누른 M 은 예전처럼 아무 일도 하지 않는다 — 끝난 뒤에도 저절로 메뉴로 가지 않는다
        RM.build_view = views([(True, "running")] * 4 + [(False, "done")])
        t = _Term({1: "m", 30: "q"})
        assert RM._monitor(t, _Ctx()) == "quit" and t.n == 30
        # ④ 마무리 중에 M 을 누른 뒤 Q: 화면만 닫는다(작업 프로세스가 아직 있다)
        RM.build_view = views([(True, "done")] * 50)
        assert RM._monitor(_Term({1: "m", 3: "q"}), _Ctx()) == "detach"
    finally:
        RM.build_view = o_view
    print("F 콘솔 모니터: [M] 메뉴가 보인 순간(프로세스 마무리 중)에 누른 글쇠 · 끝난 뒤 · 도는 중 · 누른 뒤 Q")


# ───────────────────────────── G ─────────────────────────────

def _read(name, base=None) -> str:
    with open(os.path.join(base or os.path.join(REPO, "isilon_usage"), name), encoding="utf-8") as fh:
        return fh.read()


def check_g_docs() -> None:
    assert tuple(int(v) for v in __version__.split(".")[:3]) >= (2, 16, 1), __version__
    dash = _read("dashboard.html")
    assert '"setSmtpPort", "setCheckReportMailMb"];' in dash       # 비운 채 저장하면 조용히 10 이 되던 칸 — 이제 저장을 막는다
    log = _read("CHANGELOG.md", REPO)
    sec = log.split("## [2.16.1]")[1].split("## [2.16.0]")[0]
    for s in ("확장자별", "자동 업그레이드", "마지막 기록", "붙임 없이", "지우기", "rmlist"):
        assert s in sec, s
    docs = os.path.join(REPO, "docs")
    assert "2.16.1" in _read("PROMPT_HISTORY.md", docs)
    guide = _read("USER_GUIDE.md", docs)
    assert "붙임 없이 한 번 더" in guide and "1/3" in guide
    print("G 화면·문서: 설정 숫자 칸 · 변경 이력 · 안내서")


def main() -> int:
    check_a_ext_race()
    check_b_check_finish()
    check_c_server()
    check_d_delete_tail()
    check_e_upgrade()
    check_f_rmlist_menu_key()
    check_g_docs()
    print("\n2.16.1 회귀: 전부 통과")
    return 0


if __name__ == "__main__":
    sys.exit(main())
