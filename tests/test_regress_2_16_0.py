#!/usr/bin/env python3
"""2.16.0 회귀 — 내용 점검이 다 끝나면 엑셀 보고서를 서버에 저절로 저장하고, 끝남 메일에 붙인다.

  A  설정: 기본값(둘 다 켬 · 10MB) · 예전 설정 파일(값이 없음) · 값 보정(1~25) · 저장했다 다시 읽기
  B  보고서 저장(save_report): 자리와 이름 · 쓰다 만 파일이 남지 않음 · 빈 곳 하한 · 오래된 것 정리(우리 이름의 보통 파일만 ·
     방금 쓴 것은 지우지 않음) · 심볼릭 링크를 따라가 다른 파일을 덮어쓰지 않음 · 없는 기록·도는 점검
  C  메일 보내기(send_email): 붙임 파일이 선로를 지난 뒤에도 그대로(이름 · 형식 · 내용) · 붙임이 없으면 예전과 같음
  D  서버의 흐름: 끝나면 저장 → 결과 API · 웹훅 · 메일(붙임 = 저장한 파일) · 설정을 끄면 · 상한을 넘으면 · 저장하지 못하면 ·
     그만둔 점검·오류로 끝난 점검 · 메일을 쓰지 않는 곳 · 기록을 지워도 저장한 보고서는 남는다
  E  화면 · 문서
"""
import email
import email.policy
import errno
import json
import os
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

import test_regress_2_14_0 as T14  # noqa: E402 — 판정을 아는 시험 폴더(_tree)
import test_regress_2_15_0 as T15  # noqa: E402 — 만든 xlsx 를 읽는 도구(Xlsx) · 점검 돌리기(_run)
from isilon_usage import __version__  # noqa: E402
from isilon_usage import audit as AU  # noqa: E402
from isilon_usage import checkxlsx as CX  # noqa: E402
from isilon_usage import contentcheck as CC  # noqa: E402
from isilon_usage import findfiles as FF  # noqa: E402
from isilon_usage import notify as NT  # noqa: E402
from isilon_usage import server as SV  # noqa: E402
from isilon_usage import settings as ST  # noqa: E402

SUBTYPE = "vnd.openxmlformats-officedocument.spreadsheetml.sheet"


class _Smtp(socketserver.StreamRequestHandler):
    """메일을 받기만 하는 작은 서버 — 받은 글을 그대로 모아 둔다(smtplib 이 실제로 보내는 바이트를 본다)."""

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
                self.server.box.append(b"".join(buf))
                w(b"250 ok\r\n")
            elif cmd.startswith(b"QUIT"):
                w(b"221 bye\r\n")
                return
            else:
                w(b"250 ok\r\n")


class _SmtpServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


def _smtp():
    srv = _SmtpServer(("127.0.0.1", 0), _Smtp)
    srv.box = []
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def _mail(raw):
    """받은 글 → (제목, 본문, [(이름, 형식, 내용)…])."""
    m = email.message_from_bytes(raw, policy=email.policy.default)
    body = m.get_body(preferencelist=("plain",))
    att = [(a.get_filename(), a.get_content_type(), a.get_payload(decode=True)) for a in m.iter_attachments()]
    return str(m["Subject"]), body.get_content().replace("\r\n", "\n"), att


def _until(pred, secs=30.0) -> bool:
    return T14._wait(None, pred, secs)


# ───────────────────────────── A ─────────────────────────────

def check_a_settings() -> None:
    assert ST.DEFAULTS["check_report_save"] is True and ST.DEFAULTS["check_report_mail"] is True
    assert ST.DEFAULTS["check_report_mail_mb"] == 10
    s = ST.sanitize({})                                         # 예전 설정 파일에는 이 값들이 없다 → 켠 것으로
    assert s["check_report_save"] is True and s["check_report_mail"] is True and s["check_report_mail_mb"] == 10
    s = ST.sanitize({"check_report_save": False, "check_report_mail": False, "check_report_mail_mb": 3})
    assert s["check_report_save"] is False and s["check_report_mail"] is False and s["check_report_mail_mb"] == 3
    assert ST.sanitize({"check_report_save": 0})["check_report_save"] is False        # 알림의 다른 스위치와 같은 방식(bool)
    for v, want in ((0, 1), (-5, 1), (99, 25), ("7", 7), ("abc", 10), (None, 10), (25, 25), (1, 1)):
        assert ST.sanitize({"check_report_mail_mb": v})["check_report_mail_mb"] == want, (v, want)
    d = tempfile.mkdtemp(prefix="iu216a_")
    try:
        with open(os.path.join(d, "settings.json"), "w", encoding="utf-8") as fh:
            json.dump({"notify_email": "a@example.com"}, fh)    # 2.15 까지의 파일
        s = ST.load(d)
        assert s["check_report_save"] is True and s["check_report_mail"] is True and s["check_report_mail_mb"] == 10
        ST.save(d, dict(s, check_report_save=False, check_report_mail_mb=4))
        s = ST.load(d)
        assert s["check_report_save"] is False and s["check_report_mail"] is True and s["check_report_mail_mb"] == 4
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("A 설정: 기본값(저장·붙임 켬 · 10MB) · 예전 파일 · 보정(1~25) · 저장했다 다시 읽기")


# ───────────────────────────── B ─────────────────────────────

def check_b_save() -> None:
    d = tempfile.mkdtemp(prefix="iu216b_")
    free0 = CX.findsave.free_bytes
    try:
        root = d + "/tree"
        T14._tree(root)
        runner = CC.Runner(d + "/checks")
        rid = T15._run(runner, root=root, depth="deep")
        base = d + "/export"
        info = CX.save_report(runner, rid, base, host="edge-test")
        folder = os.path.join(base, "content_check")
        path = os.path.join(folder, "content_check_%s.xlsx" % rid)
        assert CX.SAVE_SUB == "content_check" and CX.SAVE_KEEP == 60
        assert info == {"path": path, "bytes": os.path.getsize(path)} and info["bytes"] > 10000, info
        assert os.listdir(folder) == [os.path.basename(path)]               # 쓰다 만 이름(.part)이 남지 않는다
        with open(path, "rb") as fh:
            x = T15.Xlsx(fh.read())
        x.check_package()
        assert x.cells("요약")["A2"] == root and x.cells("확장자별")["I3"] == 11 and len(x.rows("의심 파일", 4, "A")) == 11
        assert CX.save_report(runner, rid, base)["path"] == path and os.listdir(folder) == [os.path.basename(path)]   # 다시 해도 하나
        # 빈 곳이 하한 아래면 쓰지 않는다(쓰기 전에 안다)
        os.remove(path)
        CX.findsave.free_bytes = lambda p: 100 << 20
        try:
            CX.save_report(runner, rid, base, min_free=FF.MIN_FREE_BYTES)
            raise AssertionError("빈 곳이 없는데 썼다")
        except OSError as e:
            assert e.errno == errno.ENOSPC and "빈 곳" in e.strerror and "저장하지 않습니다" in e.strerror, e
        assert os.listdir(folder) == []
        CX.findsave.free_bytes = lambda p: None                             # 빈 곳을 알 수 없으면 막지 않는다
        assert CX.save_report(runner, rid, base, min_free=FF.MIN_FREE_BYTES)["path"] == path
        CX.findsave.free_bytes = free0
        # 정리: 우리 이름의 보통 파일만, 새것부터 keep 개 — 다른 것은 그대로
        fake = ["content_check_20200101-0000%02d-abcd.xlsx" % i for i in range(70)]
        for f in fake:
            with open(os.path.join(folder, f), "wb") as fh:
                fh.write(b"x")
        other = ["notes.txt", "content_check_x.xlsx", "content_check_20200101-000000-abcd.xlsx.bak",
                 "Content_Check_20200101-000000-abcd.xlsx", "content_check_20200101-000000-ABCD.xlsx",
                 "content_check_20200101-000000-abcd.xlsx\n"]
        for f in other:
            with open(os.path.join(folder, f), "wb") as fh:
                fh.write(b"keep")
        os.mkdir(os.path.join(folder, "content_check_20190101-000000-abcd.xlsx"))          # 폴더(우리 이름 꼴)
        with open(d + "/victim.txt", "wb") as fh:
            fh.write(b"victim")
        os.symlink(d + "/victim.txt", os.path.join(folder, "content_check_20190102-000000-abcd.xlsx"))   # 링크(우리 이름 꼴)
        fresh = os.path.join(folder, "content_check_20200102-000000-abcd.xlsx.part")       # 방금 쓰던 것(다른 점검)
        stale = os.path.join(folder, "content_check_20200103-000000-abcd.xlsx.part")       # 하루 넘게 묵은 것
        for p in (fresh, stale):
            with open(p, "wb") as fh:
                fh.write(b"p")
        os.utime(stale, (time.time() - 2 * 86400,) * 2)
        CX.save_report(runner, rid, base)
        left = set(os.listdir(folder))
        ours = sorted(f for f in left if CX._SAVED_RE.match(f) and os.path.isfile(os.path.join(folder, f))
                      and not os.path.islink(os.path.join(folder, f)))
        assert len(ours) == 60 and os.path.basename(path) in ours and ours[:59] == fake[11:], (len(ours), ours[:3])
        assert set(other) <= left and "content_check_20190101-000000-abcd.xlsx" in left
        assert os.path.islink(os.path.join(folder, "content_check_20190102-000000-abcd.xlsx"))
        with open(d + "/victim.txt", "rb") as fh:
            assert fh.read() == b"victim"
        assert os.path.exists(fresh) and not os.path.exists(stale)
        CX.save_report(runner, rid, base, keep=3)
        assert sorted(f for f in os.listdir(folder) if CX._SAVED_RE.match(f) and os.path.isfile(os.path.join(folder, f))
                      and not os.path.islink(os.path.join(folder, f))) == fake[-2:] + [os.path.basename(path)]
        # 이름이 더 ‘새것’인 파일이 keep 개를 넘어도(시계가 뒤로 갔다 · 다른 서버의 파일) 방금 쓴 것은 남는다
        late = ["content_check_29990101-00000%d-0000.xlsx" % i for i in range(3)]
        for f in late:
            with open(os.path.join(folder, f), "wb") as fh:
                fh.write(b"x")
        info = CX.save_report(runner, rid, base, keep=2)
        assert os.path.exists(path) and info["bytes"] == os.path.getsize(path)
        assert sorted(f for f in os.listdir(folder) if f.startswith("content_check_2999")) == late[-1:]
        # 임시 이름 자리에 누가 링크를 놓아도 따라가 덮어쓰지 않는다(링크만 치우고 새로 쓴다)
        os.symlink(d + "/victim.txt", path + ".part")
        assert CX.save_report(runner, rid, base)["bytes"] > 10000 and not os.path.lexists(path + ".part")
        with open(d + "/victim.txt", "rb") as fh:
            assert fh.read() == b"victim"
        os.symlink(d + "/victim.txt", path + ".part")                       # 확인한 뒤 · 열기 전에 링크가 놓인 경우를 흉내 낸다
        lex0 = os.path.lexists
        os.path.lexists = lambda p: False
        try:
            CX.save_report(runner, rid, base)
            raise AssertionError("링크를 따라가 썼다")
        except OSError:
            pass
        finally:
            os.path.lexists = lex0
        with open(d + "/victim.txt", "rb") as fh:
            assert fh.read() == b"victim"
        os.remove(path + ".part")
        # 만들지 못하는 경우 — 오류를 그대로 올리고 쓰다 만 파일을 남기지 않는다
        before = sorted(os.listdir(folder))
        for bad, exc in (("20200101-000000-abcd", KeyError), ("../../x", KeyError)):
            try:
                CX.save_report(runner, bad, base)
                raise AssertionError(bad)
            except exc:
                pass
        assert sorted(os.listdir(folder)) == before and not os.path.exists(d + "/x.xlsx")
        time.sleep(1.1)
        res = runner.start(root=root, rate=5, tools={})
        try:
            CX.save_report(runner, res["id"], d + "/export2")
            raise AssertionError("도는 점검을 저장했다")
        except ValueError:
            pass
        finally:
            runner.stop_all(10)
        assert sorted(os.listdir(folder)) == before and not os.path.exists(d + "/export2")    # 폴더도 만들지 않는다
        try:
            CX.save_report(runner, "20200101-000000-abcd", d + "/export2")
            raise AssertionError("없는 기록을 저장했다")
        except KeyError:
            pass
        assert not os.path.exists(d + "/export2")
        with open(d + "/afile", "wb") as fh:
            fh.write(b"x")
        try:
            CX.save_report(runner, rid, d + "/afile/sub")                   # 폴더를 만들 수 없는 자리
            raise AssertionError("없는 자리에 썼다")
        except OSError:
            pass
        # 곁 기록(report.json): 점검 기록 폴더에 따로 — 결과에 실린다 · 틀린 번호는 쓰지 않는다
        assert runner.report_of(rid) is None and runner.result(rid)["report"] is None
        runner.note_report(rid, {"path": path, "bytes": 5, "at": 1.0})
        assert runner.report_of(rid) == {"path": path, "bytes": 5, "at": 1.0} and runner.result(rid)["report"]["bytes"] == 5
        assert "report" not in runner.raw(rid)                              # 끝난 기록 자체는 고치지 않는다
        runner.note_report("../x", {"path": "p"})
        runner.note_report("20200101-000000-abcd", {"path": "p"})          # 없는 기록
        assert not os.path.exists(d + "/x/report.json") and not os.path.exists(d + "/checks/20200101-000000-abcd")
        assert runner.report_of("../x") is None and runner.report_of(None) is None
        assert runner.delete(rid)["ok"] and runner.report_of(rid) is None and os.path.exists(path)   # 기록을 지워도 보고서는 남는다
    finally:
        CX.findsave.free_bytes = free0
        shutil.rmtree(d, ignore_errors=True)
    print("B 보고서 저장: 자리·이름 · .part 없음 · 빈 곳 하한 · 정리(우리 이름의 보통 파일만 60개 · 방금 쓴 것 보호 · 묵은 .part) · "
          "링크를 따라가지 않음 · 없는 기록·도는 점검·쓸 수 없는 자리 · 곁 기록")


# ───────────────────────────── C ─────────────────────────────

def check_c_mail() -> None:
    srv = _smtp()
    try:
        st = {"notify_email": "kim@example.com, lee@example.com", "smtp_host": "127.0.0.1", "smtp_port": srv.server_address[1],
              "smtp_tls": False}
        data = bytes(range(256)) * 300 + b"\r\n.\r\n." + os.urandom(5000)       # 모든 바이트 값 · 점으로 시작하는 줄
        assert NT.send_email(st, "[isilon_usage] 내용 점검 완료: /mnt/한글 — 의심 3개", "본문 첫 줄\n.점으로 시작하는 줄\n끝",
                             attachments=[("content_check_20260101-000000-abcd.xlsx", data, "application", SUBTYPE)]) is True
        assert len(srv.box) == 1
        subj, body, att = _mail(srv.box[0])
        assert subj == "[isilon_usage] 내용 점검 완료: /mnt/한글 — 의심 3개" and body.strip() == "본문 첫 줄\n.점으로 시작하는 줄\n끝"
        assert att == [("content_check_20260101-000000-abcd.xlsx", CX.MIME, data)]
        assert "application/" + SUBTYPE == CX.MIME
        m = email.message_from_bytes(srv.box[0], policy=email.policy.default)
        assert m["To"] == "kim@example.com, lee@example.com" and m.is_multipart()
        # 붙임이 없으면 예전과 같은 한 덩어리 글
        del srv.box[:]
        assert NT.send_email(st, "제목", "본문") is True and NT.send_email(st, "제목", "본문", attachments=[]) is True
        for raw in srv.box:
            m = email.message_from_bytes(raw, policy=email.policy.default)
            assert not m.is_multipart() and m.get_content().strip() == "본문" and list(m.iter_attachments()) == []
        # 붙임이 있으면 보내는 시간을 넉넉히(큰 파일) — 받는 곳이 없으면 보내지 않는다(예전과 같다)
        seen = []
        smtp0 = NT.smtplib.SMTP

        class Spy(smtp0):
            def __init__(self, host, port, timeout=None, **kw):
                seen.append(timeout)
                smtp0.__init__(self, host, port, timeout=timeout, **kw)
        NT.smtplib.SMTP = Spy
        try:
            NT.send_email(st, "제목", "본문")
            NT.send_email(st, "제목", "본문", attachments=[("a.xlsx", b"x", "application", SUBTYPE)])
        finally:
            NT.smtplib.SMTP = smtp0
        assert seen == [20.0, 90.0], seen
        n = len(srv.box)
        assert NT.send_email(dict(st, notify_email=""), "제목", "본문", attachments=[("a.xlsx", b"x", "application", SUBTYPE)]) is False
        assert NT.send_email(dict(st, smtp_host=""), "제목", "본문", attachments=[("a.xlsx", b"x", "application", SUBTYPE)]) is False
        assert len(srv.box) == n
        # 붙임을 만들다 틀리면(잘못된 값) 예외 없이 False
        assert NT.send_email(st, "제목", "본문", attachments=[("a.xlsx", "글자는 아니다", "application", SUBTYPE)]) is False
        assert NT.send_email(st, "제목", "본문", attachments=[("only-two", b"x")]) is False
    finally:
        srv.shutdown()
        srv.server_close()
    print("C 메일: 붙임 파일이 선로를 지나도 그대로(이름 · 형식 · 모든 바이트) · 붙임이 없으면 예전과 같음 · 시간 한도 · 틀린 값은 False")


# ───────────────────────────── D ─────────────────────────────

def check_d_server() -> None:
    d = tempfile.mkdtemp(prefix="iu216d_")
    httpd = None
    srv = _smtp()
    hooks = []
    send0 = NT.send
    NT.send = lambda url, payload, **kw: hooks.append(payload)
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
        ctl.settings.update(notify_webhook="http://127.0.0.1:9/x", notify_email="ops@example.com", smtp_host="127.0.0.1",
                            smtp_port=srv.server_address[1], smtp_tls=False, notify_on_done=True, notify_on_error=True)
        folder = os.path.join(data_dir, "export", "content_check")

        def get(path):
            try:
                with urllib.request.urlopen(base + path, timeout=60) as r:
                    return r.status, json.loads(r.read().decode())
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read().decode() or "{}")

        def post(path, body):
            req = urllib.request.Request(base + path, data=json.dumps(body).encode(),
                                         headers={"Content-Type": "application/json", "X-Requested-With": "isilon-usage",
                                                  "X-Op-Token": tok})
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read().decode())

        def run(**body):
            """점검을 하나 돌리고 끝난 뒤의 일(저장 · 알림)까지 기다린다 → (번호, 웹훅, 메일)."""
            time.sleep(1.1)                                                  # 기록 번호는 초 단위
            del hooks[:], srv.box[:]
            rid = post("/api/check/start", dict({"path": root, "depth": "deep"}, **body))["id"]
            assert _until(lambda: len(srv.box) == 1 and len(hooks) == 1), (len(srv.box), len(hooks))
            assert _until(lambda: not any(t.name == "check-finish" and t.is_alive() for t in threading.enumerate()))
            return rid, hooks[0], _mail(srv.box[0])

        # 시작 양식에 알려 주는 값
        st, s = get("/api/check/status")
        assert s["options"]["report"] == {"save": True, "dir": folder, "mail": True, "mail_mb": 10, "keep": 60}, s["options"]["report"]
        assert ctl.check_report_dir() == folder and not os.path.exists(folder)       # 끝난 점검이 없으면 폴더도 만들지 않는다

        # ① 기본(저장 · 붙임 모두 켬)
        rid, hook, (subj, body, att) = run()
        path = os.path.join(folder, "content_check_%s.xlsx" % rid)
        assert os.listdir(folder) == [os.path.basename(path)]
        with open(path, "rb") as fh:
            saved = fh.read()
        x = T15.Xlsx(saved)
        x.check_package()
        assert x.cells("요약")["A2"] == root and len(x.rows("의심 파일", 4, "A")) == 11
        st, res = get("/api/check/result?id=" + rid)
        rp = res["report"]
        assert st == 200 and rp["path"] == path and rp["bytes"] == len(saved) and abs(rp["at"] - time.time()) < 60, rp
        assert res["report_pending"] is False and "err" not in rp
        assert sorted(os.listdir(os.path.join(ctl.contentcheck.base, rid))) == ["list.jsonl", "report.json", "result.json"]
        assert hook["report_path"] == path and hook["report_bytes"] == len(saved) and hook["suspect"] == 11
        assert "의심 11개" in subj and ("엑셀 보고서(서버에 저장): %s\n" % path) in body
        assert ("엑셀 보고서를 붙였습니다(content_check_%s.xlsx · " % rid) in body and "붙이지" not in body
        assert att == [("content_check_%s.xlsx" % rid, CX.MIME, saved)]              # 붙인 것 = 저장한 파일
        assert [f for f in os.listdir(ctl.contentcheck.base) if not CC.ID_RE.match(f)] == []
        rows = [e for e in AU.tail(data_dir, 50) if e.get("action") == "content_check_report"]
        assert len(rows) == 1 and rows[0]["ok"] is True and rows[0]["detail"] == path, rows     # 감사 기록에 남긴다

        # ② 저장을 끄면: 파일을 남기지 않는다 · 메일에는 그때 만들어 붙인다
        ctl.settings["check_report_save"] = False
        assert get("/api/check/status")[1]["options"]["report"]["save"] is False
        rid2, hook, (subj, body, att) = run()
        assert os.listdir(folder) == [os.path.basename(path)]
        st, res = get("/api/check/result?id=" + rid2)
        assert res["report"] is None and res["report_pending"] is False
        assert hook["report_path"] is None and hook["report_bytes"] is None
        assert "서버에 저장" not in body and "엑셀 보고서를 붙였습니다" in body
        assert len(att) == 1 and att[0][0] == "content_check_%s.xlsx" % rid2 and att[0][1] == CX.MIME
        x = T15.Xlsx(att[0][2])
        x.check_package()
        assert x.cells("요약")["A2"] == root
        assert [f for f in os.listdir(ctl.contentcheck.base) if not CC.ID_RE.match(f)] == []     # 만들던 임시 파일이 남지 않는다
        assert sorted(os.listdir(os.path.join(ctl.contentcheck.base, rid2))) == ["list.jsonl", "result.json"]

        # ③ 붙임을 끄면: 저장한 자리만 적는다
        ctl.settings.update(check_report_save=True, check_report_mail=False)
        rid3, hook, (subj, body, att) = run()
        path3 = os.path.join(folder, "content_check_%s.xlsx" % rid3)
        assert att == [] and ("엑셀 보고서(서버에 저장): %s\n" % path3) in body and "붙였습니다" not in body and "붙이지" not in body
        assert hook["report_path"] == path3 and sorted(os.listdir(folder)) == sorted([os.path.basename(path), os.path.basename(path3)])
        ctl.settings["check_report_mail"] = True

        # ④ 상한: 설정한 MB 를 넘으면 붙이지 않고 까닭을 적는다
        report3 = ctl.contentcheck.report_of(rid3)
        res3 = dict(ctl.contentcheck.result(rid3))
        assert ctl._check_report_attach(rid3, report3, 100) == (None, report3["bytes"])
        data, size = ctl._check_report_attach(rid3, report3, 10 << 20)
        with open(path3, "rb") as fh:
            assert data == fh.read() and size == len(data)
        caps = []
        attach0 = ctl._check_report_attach
        ctl._check_report_attach = lambda r, rep, cap: (caps.append(cap), (None, 30 << 20))[1]
        try:
            ctl.settings["check_report_mail_mb"] = 3
            del srv.box[:]
            ctl._check_notify(res3, report3)
            subj, body, att = _mail(srv.box[0])
            assert caps == [3 << 20] and att == []
            assert "엑셀 보고서가 30.0 MB 라 붙이지 않았습니다(상한 3 MB) — 위 경로의 파일이나 화면의" in body, body
            del srv.box[:]
            ctl._check_notify(res3, None)                                    # 저장하지 않은 곳: ‘위 경로’라고 하지 않는다
            assert "붙이지 않았습니다(상한 3 MB) — 화면의" in _mail(srv.box[0])[1]
            ctl._check_report_attach = lambda r, rep, cap: (None, None)      # 만들지 못했다
            del srv.box[:]
            ctl._check_notify(res3, None)
            subj, body, att = _mail(srv.box[0])
            assert att == [] and "엑셀 보고서를 붙이지 못했습니다 — 화면의 ‘엑셀 보고서 내려받기’로 받으세요." in body
        finally:
            ctl._check_report_attach = attach0
            ctl.settings["check_report_mail_mb"] = 10
        # 데이터 폴더의 빈 곳이 하한 아래면 메일용으로도 만들지 않는다(저장할 때와 같은 하한)
        free0 = SV.findsavemod.free_bytes
        SV.findsavemod.free_bytes = lambda p: 100 << 20
        try:
            assert ctl._check_report_attach(rid3, None, 10 << 20) == (None, None)
            assert ctl._check_report_attach(rid3, {"err": "x"}, 10 << 20) == (None, None)
            assert ctl._check_report_attach(rid3, report3, 10 << 20)[1] == report3["bytes"]      # 저장해 둔 것은 읽기만 한다
        finally:
            SV.findsavemod.free_bytes = free0
        opened = []
        open0 = SV.xlsxmod.open_report

        def spy(*a, **kw):
            opened.append(open0(*a, **kw))
            return opened[-1]
        SV.xlsxmod.open_report = spy
        try:
            data, size = ctl._check_report_attach(rid3, None, 10 << 20)       # 저장한 것이 없으면 그때 만든다
            assert data[:2] == b"PK" and size == len(data) > 10000
            assert ctl._check_report_attach(rid3, {"err": "쓸 수 없는 폴더"}, 100) == (None, size)   # 만들어 보니 상한을 넘는다
        finally:
            SV.xlsxmod.open_report = open0
        assert len(opened) == 2 and all(f.closed for f in opened)             # 임시 파일은 닫는다(닫으면 사라진다)
        assert ctl._check_report_attach("20200101-000000-abcd", None, 10 << 20) == (None, None)  # 없는 기록
        assert ctl._check_report_attach(rid3, {"path": path3 + ".없음"}, 10 << 20) == (None, None)

        # ⑤ 저장하지 못하면(쓸 수 없는 폴더): 까닭을 기록하고 점검·알림은 그대로 — 메일에는 그때 만들어 붙인다
        with open(d + "/afile", "wb") as fh:
            fh.write(b"x")
        ctl.settings["find_export_dir"] = d + "/afile/sub"
        rid5, hook, (subj, body, att) = run()
        st, res = get("/api/check/result?id=" + rid5)
        assert res["state"] == "done" and res["report"].get("err") and "path" not in res["report"] and res["report_pending"] is False
        assert hook["report_path"] is None and hook["report_bytes"] is None
        assert ("엑셀 보고서를 서버에 저장하지 못했습니다 — %s\n" % res["report"]["err"]) in body
        assert len(att) == 1 and "엑셀 보고서를 붙였습니다" in body
        ctl.settings["find_export_dir"] = ""
        # 빈 곳이 하한 아래: 저장도 붙임도 하지 않고 까닭을 적는다
        SV.findsavemod.free_bytes = lambda p: 100 << 20
        try:
            rid6, hook, (subj, body, att) = run()
        finally:
            SV.findsavemod.free_bytes = free0
        st, res = get("/api/check/result?id=" + rid6)
        assert "빈 곳" in res["report"]["err"] and att == [] and hook["report_path"] is None
        assert "저장하지 못했습니다 — " in body and "빈 곳" in body and "붙였습니다" not in body
        assert not os.path.exists(os.path.join(folder, "content_check_%s.xlsx" % rid6))
        assert [f for f in os.listdir(ctl.contentcheck.base) if not CC.ID_RE.match(f)] == []

        # ⑥ 끝난 직후 ‘저장하는 중’: 다 끝났고 · 아직 곁 기록이 없고 · 설정이 켜져 있고 · 뒷일이 도는 중(또는 막 끝난 틈)일 때만
        os.remove(os.path.join(ctl.contentcheck.base, rid3, "report.json"))
        rj = os.path.join(ctl.contentcheck.base, rid3, "result.json")

        def ended(ago):
            with open(rj, encoding="utf-8") as fh:
                r = json.load(fh)
            r["ended"] = time.time() - ago
            with open(rj, "w", encoding="utf-8") as fh:
                json.dump(r, fh)
            return get("/api/check/result?id=" + rid3)[1]
        res = ended(0)                                                       # 막 끝났다(뒷일이 시작되기 전의 틈)
        assert res["report"] is None and res["report_pending"] is True
        ctl.settings["check_report_save"] = False
        assert get("/api/check/result?id=" + rid3)[1]["report_pending"] is False
        ctl.settings["check_report_save"] = True
        assert ended(60)["report_pending"] is False                          # 뒷일도 없고 끝난 지도 오래 — 기다리게 하지 않는다
        ctl._check_finishing = 1                                             # 뒷일이 도는 중(큰 보고서)
        try:
            assert ended(60)["report_pending"] is True
        finally:
            ctl._check_finishing = 0

        # ⑦ 그만둔 점검 · 오류로 끝난 점검: 저장하지 않는다(오류는 알리기만)
        time.sleep(1.1)
        del hooks[:], srv.box[:]
        before = sorted(os.listdir(folder))
        rid7 = post("/api/check/start", {"path": root, "rate": 5})["id"]
        post("/api/check/cancel", {})
        assert ctl.contentcheck.active() is None or ctl.contentcheck.active().join(30)
        time.sleep(0.5)
        assert hooks == [] and srv.box == [] and sorted(os.listdir(folder)) == before
        st, res = get("/api/check/result?id=" + rid7)
        assert res["state"] == "canceled" and res["report"] is None and res["report_pending"] is False
        saves = []
        save0 = ctl._check_report_save
        ctl._check_report_save = lambda r: saves.append(r)
        try:
            ctl._check_finish(dict(res3, state="error", err="기록을 적지 못함"))
            assert saves == [] and len(srv.box) == 1
            subj, body, att = _mail(srv.box[0])
            assert "내용 점검 오류" in subj and att == [] and "엑셀 보고서" not in body.split("감염의 확정이 아닙니다")[0]
            assert hooks[-1]["report_path"] is None and hooks[-1]["event"] == "content_check_finished"
            # 저장하다 예외가 나도 알림은 간다
            ctl._check_report_save = lambda r: 1 / 0
            del srv.box[:]
            ctl._check_finish(res3)
            assert len(srv.box) == 1 and len(_mail(srv.box[0])[2]) == 1
        finally:
            ctl._check_report_save = save0

        # ⑧ 메일을 쓰지 않는 곳: 메일용 보고서를 만들지 않는다 · ‘완료시’를 끄고 의심이 늘지 않았으면 메일 없음
        calls = []
        ctl._check_report_attach = lambda r, rep, cap: (calls.append(r), (None, None))[1]
        try:
            del hooks[:], srv.box[:]
            ctl.settings["notify_email"] = ""
            ctl._check_notify(res3, report3)
            assert calls == [] and srv.box == [] and hooks[-1]["report_path"] == path3
            ctl.settings.update(notify_email="ops@example.com", notify_on_done=False)
            ctl._check_notify(dict(res3, diff={"first": False, "delta": 0, "same": True, "up": []}), report3)
            assert calls == [] and srv.box == []
            ctl.settings["notify_on_done"] = True
        finally:
            ctl._check_report_attach = attach0

        # ⑨ 보고서를 저장하는 동안에는 자동 업그레이드를 미룬다(쓰다 만 파일을 남기지 않게) · 끝나면(실패해도) 풀린다
        assert ctl._upgrade_busy() == (False, None) and ctl._check_finishing == 0
        gate, inside = threading.Event(), threading.Event()
        ctl._check_report_save = lambda r: (inside.set(), gate.wait(20), None)[2]
        try:
            ctl._check_ended(res3)
            assert inside.wait(10)
            busy = ctl._upgrade_busy()
            assert busy[0] is True and "보고서를 저장하는 중" in busy[1], busy
            ctl._check_ended(dict(res3, state="canceled"))                   # 그만둔 점검은 뒷일이 없다
            assert ctl._check_finishing == 1
            gate.set()
            assert _until(lambda: ctl._check_finishing == 0) and ctl._upgrade_busy() == (False, None)
            ctl._check_report_save = save0
            notify0 = ctl._check_notify
            ctl._check_notify = lambda res, report=None: 1 / 0               # 뒷일이 예외로 끝나도 센 것은 되돌린다
            try:
                ctl._check_ended(res3)
                assert _until(lambda: ctl._check_finishing == 0) and ctl._upgrade_busy() == (False, None)
            finally:
                ctl._check_notify = notify0
        finally:
            gate.set()
            ctl._check_report_save = save0

        # ⑩ 기록을 지워도 저장한 보고서는 남는다(내보낸 사본이다)
        assert post("/api/check/delete", {"id": rid})["ok"] and os.path.exists(path)
        assert get("/api/check/result?id=" + rid)[0] == 404
    finally:
        NT.send = send0
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()
        srv.shutdown()
        srv.server_close()
        shutil.rmtree(d, ignore_errors=True)
    print("D 서버: 끝나면 저장 → 결과 API · 웹훅 · 메일(붙임 = 저장한 파일) · 저장 끔 · 붙임 끔 · 상한 · 쓸 수 없는 폴더 · 빈 곳 하한 · "
          "저장하는 중 · 그만둠·오류 · 메일 없는 곳 · 저장 중 자동 업그레이드 보류 · 기록 삭제")


# ───────────────────────────── E ─────────────────────────────

def check_e_docs() -> None:
    assert tuple(int(v) for v in __version__.split(".")[:2]) >= (2, 16), __version__
    rd = T15._read
    dash = rd("dashboard.html")
    for s in ('id="setCheckReportSave"', 'id="setCheckReportMail"', 'id="setCheckReportMailMb" min="1" max="25"', 'id="ckReportNote"',
              "check_report_save: $(\"setCheckReportSave\").checked", "check_report_mail: $(\"setCheckReportMail\").checked",
              "check_report_mail_mb: parseInt($(\"setCheckReportMailMb\").value) || 10",
              '$("setCheckReportSave").checked = s.check_report_save !== false', "function _ckReportHtml(r)", "function _ckReportWait(rid)",
              'data-ckcopy="${escHtml(rp.path)}"', "${escHtml(rp.err)}", "서버에 저장됨:", "user-select:all; color:var(--text);",
              "메일에 붙이는 보고서에는 의심 파일의 경로와 이름이 들어 있습니다."):
        assert s in dash, s
    assert dash.count("${_ckReportHtml(r)}") == 1 and "if (r.report_pending) _ckReportWait(r.id);" in dash
    sv = rd("server.py")
    for s in ('name="check-finish"', "def _check_finish(self, res", "def _check_report_save(self, rid)", "def _check_report_attach(",
              '"report_path": saved', "report_pending=bool(", "min_free=findmod.MIN_FREE_BYTES"):
        assert s in sv, s
    src = rd("checkxlsx.py")
    assert "def save_report(" in src and "O_EXCL" in src and "O_NOFOLLOW" in src and "os.replace(part, path)" in src
    en = rd("i18n_en.js")
    for s in ('"엑셀 보고서를 서버에 저장":', '"끝남 메일에 붙임 — 크기":', '"서버에 저장됨:":', '"엑셀 보고서를 서버에 저장하는 중입니다…":',
              '"경로 복사":'):
        assert s in en, s
    docs = os.path.join(REPO, "docs")
    guide = rd("USER_GUIDE.md", docs)
    for s in ("check_report_save", "check_report_mail", "check_report_mail_mb", "content_check/", "report_path", "최근 60개"):
        assert s in guide, s
    log = rd("CHANGELOG.md", REPO)
    assert "## [2.16.0]" in log and "서버에 저장" in log and "메일" in log.split("## [2.16.0]")[1].split("## [2.15.0]")[0]
    assert "2.16.0" in rd("PROMPT_HISTORY.md", docs) and "저절로 저장" in rd("README.md", REPO)
    assert "check_report_save" in rd("py36_smoke.py", os.path.join(REPO, "tools"))
    print("E 화면·문서: 설정 칸(읽기·저장) · 결과 머리의 저장 자리 · 서버 연결 · 영어 사전 · 문서")


def main() -> int:
    check_a_settings()
    check_b_save()
    check_c_mail()
    check_d_server()
    check_e_docs()
    print("\n2.16.0 회귀: 전부 통과")
    return 0


if __name__ == "__main__":
    sys.exit(main())
