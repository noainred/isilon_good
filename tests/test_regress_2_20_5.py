#!/usr/bin/env python3
"""2.20.5 회귀 — ‘내용 점검’에서 지난 점검을 맨 위에서 고르기(볼 점검 선택 줄).

사용자 요청: "‘내용 점검’ 메뉴에서 이전 점검의 결과를 보는 메뉴가 없어" → 시안 확인 후 "시안대로 구현".
측정한 사실: ‘점검 기록’ 표와 ‘보기’는 이미 있었지만 1280×900 에서 5,245px 중 4,516px(약 5화면 아래)에 있어 찾지 못했다.

  A  화면 구조: 선택 줄이 새 점검 칸 위 · 새 점검 칸은 처음에 접힘(기록 없으면 폄) · 기록 목록은 한 번만 받음(표와 같은 목록)
     · 고르기는 하나의 길(checkShow) · ‘기록 표로’는 # 주소를 쓰지 않음(화면 이동 주소와 겹침)
  B  화면 함수(node 로 실제 코드 실행): 줄 문구(최신 · 지난 점검 · 도는 중은 수 없이 · 그만둠은 수와 상태)
     · 이전/다음 막힘 · 지난 점검 안내(다른 폴더로 갔다 돌아와도 다시 보임 — 구현 중 잡은 버그) · 목록을 같은 내용이면 다시 그리지 않음
  C  서버: /api/check/runs 가 선택 줄이 쓰는 값(id · root · started · state · suspect · checked)을 최신순으로 준다
  D  영어 · 버전 · 문서
"""
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, REPO)

from isilon_usage import __version__                    # noqa: E402
from isilon_usage import server as SV                   # noqa: E402


def _read(name) -> str:
    with open(os.path.join(REPO, name), encoding="utf-8") as fh:
        return fh.read()


HTML = _read("isilon_usage/dashboard.html")


def check_a_structure() -> None:
    i_run, i_pick, i_form = HTML.index('id="ckRunCard"'), HTML.index('id="ckPickCard"'), HTML.index('id="ckFormCard"')
    assert i_run < i_pick < i_form < HTML.index('id="ckResult"') < HTML.index('id="ckRunsCard"'), "선택 줄은 새 점검 칸 위, 기록 표는 그대로 아래"
    form_tag = HTML[i_form - 40:HTML.index(">", i_form) + 1]
    assert " open" not in form_tag, "새 점검 칸은 처음에 접힘(기록이 없을 때만 화면이 편다): " + form_tag
    assert "#ckFormCard[open] .ck-closed-hint{ display:none; }" in HTML, "펼쳤을 때 ‘누르면 펼칩니다’ 숨김"
    # 단일 소스 — 기록 목록은 한 곳에서 한 번 받아 표와 선택 줄이 같이 쓴다
    assert HTML.count('_ckGet("/api/check/runs') == 1 and HTML.count("fetch(\"/api/check/runs") == 0, "기록 목록 요청은 하나(표와 선택 줄이 같은 목록)"
    body = HTML[HTML.index("async function _ckRunsLoad()"):HTML.index("// 볼 점검(2.20.5)")]
    assert "_ck.runs = j.runs;" in body and "_ckPickRender();" in body
    assert "if (!j.runs.length) $(\"ckFormCard\").open = true;" in body and "else if (!_ck.formAuto) $(\"ckFormCard\").open = false;" in body
    # 고르는 길은 하나(표의 ‘보기’ · 드롭다운 · 이전/다음 · ‘최신 점검 보기’)
    assert "else if (ds.ckshow) await checkShow(ds.ckshow, !ds.ckstay);" in HTML
    assert 'e.target.id === "ckPick") checkShow(e.target.value, false);' in HTML
    assert HTML.count("_ck.picked = true") == 1, "고른 점검을 고정하는 곳은 checkShow 하나"
    # ‘기록 표로’ — # 주소는 화면 이동에 쓰이므로 막고 스크롤만
    assert 'href="#ckRunsCard"' not in HTML
    assert 'else if (t.id === "ckPickToRuns") { e.preventDefault(); $("ckRunsCard").scrollIntoView' in HTML
    # ‘최신 점검 보기’를 누르면 그 단추가 사라진다 — 포커스는 선택 줄로(아래 표의 같은 ‘보기’로 튀지 않게)
    assert 'if (a.dataset.ckstay) return ["#", "ckPick"];' in HTML
    print("[A] OK  선택 줄 위치 · 처음엔 접힌 새 점검 칸 · 기록 목록 한 번 · 고르는 길 하나 · # 주소 안 씀 · 포커스")


_FAKE_DOM = r"""
const els = {};
function el(id) {
  const e = {id: id, style: {display: ""}, dataset: {}, disabled: false, textContent: "", value: "", _html: "", sets: 0};
  Object.defineProperty(e, "innerHTML", {get() { return this._html; }, set(v) { this._html = v; this.sets++; }});
  return e;
}
["ckPickCard", "ckPick", "ckPickOlder", "ckPickNewer", "ckPickCount", "ckOld"].forEach(id => els[id] = el(id));
const $ = id => els[id];
const _LOC = "ko-KR";
function fmtNum(n) { return (Number(n) || 0).toLocaleString("en-US"); }
function escHtml(s) { return String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;"); }
const _ck = {runs: null, rid: null, res: null, pickHtml: ""};
"""


def _run_js(script: str) -> dict:
    a = HTML.index("const CK_STATE = {")
    state = HTML[a:HTML.index("\n", a)]
    w0 = HTML.index("function _ckWhen(ts) {")
    when = HTML[w0:HTML.index("\n}\n", w0) + 3]
    p0 = HTML.index("// 볼 점검(2.20.5)")
    pick = HTML[p0:HTML.index("// 기록 하나를 골라 결과로 보여 준다")]
    js = _FAKE_DOM + state + "\n" + when + "\n" + pick + "\n" + script
    r = subprocess.run(["node", "-e", js], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr[-800:]
    return json.loads(r.stdout)


def check_b_render() -> None:
    t0 = 1766000000
    got = _run_js("""
    const R = (id, root, d, st, sus, chk) => ({id: id, root: root, started: %d + d * 86400, state: st, suspect: sus, checked: chk});
    const out = {};
    // 최신순 — 0: 도는 중(proj_a) · 1: 그만둠(proj_b) · 2: finance · 3: 옛 proj_a
    _ck.runs = [R("r4", "/mnt/a", 14, "running", 5, 50), R("r3", "/mnt/b", 11, "canceled", 2, 40),
                R("r2", "/mnt/f", 7, "done", 36, 111), R("r1", "/mnt/a", 0, "done", 24, 144)];
    const lat = _ckLatestOf(_ck.runs);
    out.labels = _ck.runs.map((r, i) => _ckPickLabel(r, i, lat));
    // 처음 — 도는 점검을 본다
    _ck.rid = "r4"; _ck.res = {id: "r4", root: "/mnt/a"}; _ckPickRender();
    out.first = {card: $("ckPickCard").style.display, val: $("ckPick").value, older: $("ckPickOlder").disabled,
                 newer: $("ckPickNewer").disabled, count: $("ckPickCount").textContent, old: $("ckOld").style.display, sets: $("ckPick").sets};
    // 같은 내용으로 다시 그리면(2초 갱신) — 목록을 다시 넣지 않는다
    _ckPickRender(); _ckPickRender();
    out.resets = $("ckPick").sets;
    // 옛 proj_a — 같은 폴더의 최신(도는 중)이 있으니 안내
    _ck.rid = "r1"; _ck.res = {id: "r1", root: "/mnt/a"}; _ckPickRender();
    out.old1 = {disp: $("ckOld").style.display, html: $("ckOld").innerHTML, older: $("ckPickOlder").disabled, newer: $("ckPickNewer").disabled};
    // 다른 폴더로 갔다가(안내 없음) 다시 옛 proj_a — 안내가 빈 칸이 아니어야(구현 중 잡은 버그)
    _ck.rid = "r2"; _ck.res = {id: "r2", root: "/mnt/f"}; _ckPickRender();
    out.f = {disp: $("ckOld").style.display, html: $("ckOld").innerHTML};
    _ck.rid = "r1"; _ck.res = {id: "r1", root: "/mnt/a"}; _ckPickRender();
    out.old2 = {disp: $("ckOld").style.display, html: $("ckOld").innerHTML};
    // 최신이 끝난 점검이면 의심 수를 보인다
    _ck.runs[0] = R("r4", "/mnt/a", 14, "done", 7, 70); _ckPickRender();
    out.old3 = $("ckOld").innerHTML;
    // 기록 40개(목록 한도) — ‘최근 기록’
    _ck.runs = Array.from({length: 40}, (_, i) => R("x" + i, "/mnt/z" + i, -i, "done", 0, 1)); _ck.rid = "x39"; _ck.res = null; _ckPickRender();
    out.many = {count: $("ckPickCount").textContent, older: $("ckPickOlder").disabled, newer: $("ckPickNewer").disabled};
    // 목록 밖의 기록을 보는 중 — 그 줄을 덧붙여 선택이 비지 않게
    _ck.rid = "zz"; _ck.res = {id: "zz", root: "/mnt/old", started: %d}; _ckPickRender();
    out.extra = $("ckPick").innerHTML.indexOf('value="zz"') >= 0;
    // 기록이 없으면 선택 줄을 숨긴다
    _ck.runs = []; _ck.rid = null; _ck.res = null; _ckPickRender();
    out.none = $("ckPickCard").style.display;
    console.log(JSON.stringify(out));""" % (t0, t0))
    lab = got["labels"]
    assert lab[0].endswith("· 점검 중 · /mnt/a (최신)") and "의심" not in lab[0], lab[0]       # 도는 중: 수 없이(목록이 2초마다 바뀌지 않게)
    assert "· 의심 2 / 40 · 그만둠 · /mnt/b" in lab[1] and not lab[1].endswith("지난 점검"), lab[1]
    assert "· 의심 36 / 111 · /mnt/f" in lab[2] and lab[2].endswith("/mnt/f"), lab[2]
    assert "· 의심 24 / 144 · /mnt/a · 지난 점검" in lab[3], lab[3]
    f = got["first"]
    assert f["card"] == "" and f["val"] == "r4" and f["older"] is False and f["newer"] is True and f["count"] == "기록 4개", f
    assert f["old"] == "none" and f["sets"] == 1, f
    assert got["resets"] == 1, "같은 내용이면 목록을 다시 넣지 않는다(펼친 드롭다운이 닫히지 않게)"
    o1 = got["old1"]
    assert o1["disp"] == "flex" and "지난 점검을 보는 중입니다" in o1["html"] and "점검 중" in o1["html"] and 'data-ckshow="r4"' in o1["html"], o1
    assert o1["older"] is True and o1["newer"] is False, o1
    assert got["f"] == {"disp": "none", "html": ""}, got["f"]
    assert got["old2"]["disp"] == "flex" and "지난 점검을 보는 중입니다" in got["old2"]["html"], "다른 폴더를 거쳐 돌아와도 안내가 보여야 함"
    assert "<span>의심</span> <b>7</b>" in got["old3"], got["old3"]
    assert got["many"] == {"count": "최근 기록 40개", "older": True, "newer": False}, got["many"]
    assert got["extra"] is True and got["none"] == "none"
    print("[B] OK  줄 문구(최신·지난 점검·도는 중·그만둠) · 이전/다음 끝 막힘 · 지난 점검 안내(돌아와도 다시) · 같은 목록 다시 안 그림 · 40개 · 목록 밖 · 없음")


def check_c_server() -> None:
    d = tempfile.mkdtemp(prefix="iu2205c_")
    base = d + "/mnt/hadoop"
    for sub in ("pa", "pb"):
        os.makedirs(base + "/" + sub)
        with open(base + "/" + sub + "/a.txt", "w") as fh:
            fh.write("hello\n")
        with open(base + "/" + sub + "/b.csv", "w") as fh:
            fh.write("a,b\n1,2\n")
    httpd = SV.serve(d + "/data", host="127.0.0.1", port=0, enable_scan=True, initial_settings={"mount_bases": [base]})
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    url = "http://127.0.0.1:%d" % httpd.server_address[1]
    ctl = httpd.RequestHandlerClass.controller
    ids = []
    try:
        for sub in ("pa", "pb", "pa"):
            r = ctl.check_start({"path": base + "/" + sub, "depth": "quick"}, "127.0.0.1")
            assert r.get("ok"), r
            ids.append(r["id"])
            t = time.time()
            while ctl.contentcheck.status().get("active"):
                assert time.time() - t < 60, "점검이 끝나지 않음"
                time.sleep(0.05)
            time.sleep(1.1)                                         # 기록 번호(초 단위)가 겹치지 않게
        with urllib.request.urlopen(url + "/api/check/runs?limit=40", timeout=30) as resp:
            j = json.loads(resp.read().decode())
        runs = j["runs"]
        assert j["ok"] and [r["id"] for r in runs] == list(reversed(ids)), ([r["id"] for r in runs], ids)   # 최신순
        for r in runs:
            for k in ("id", "root", "started", "state", "suspect", "checked"):
                assert k in r, (k, r)
            assert r["state"] == "done" and r["checked"] == 2, r
        assert runs[0]["root"] == runs[2]["root"] == base + "/pa" and runs[1]["root"] == base + "/pb"
        assert runs[0]["started"] >= runs[1]["started"] >= runs[2]["started"]
    finally:
        httpd.shutdown()
    print("[C] OK  /api/check/runs — 선택 줄이 쓰는 값을 최신순으로(같은 폴더의 두 점검 · 다른 폴더)")


def check_d_i18n_docs() -> None:
    en = _read("isilon_usage/i18n_en.js")
    for ko in ("볼 점검", "‹ 이전", "다음 ›", "＋ 새 점검", "한 번 앞의 점검(더 오래된 것)", "한 번 뒤의 점검(더 최근 것)",
               "지난 점검을 골라 결과를 다시 봅니다(최신순)", "기록 표로 ↓", "— 지난번 대비 변화 · 엑셀 · 지우기",
               "— 누르면 펼칩니다", "지난 점검을 보는 중입니다", "— 이 폴더의 최신 점검은", "최신 점검 보기", "의심", "새 점검 시작"):
        assert en.count('"%s":' % ko) == 1, ko
        assert ko in HTML, ko
    vt = tuple(int(x) for x in __version__.split(".")[:3])
    assert vt >= (2, 20, 5), __version__
    ch = _read("CHANGELOG.md")
    assert "## [2.20.5]" in ch and "볼 점검" in ch
    assert "볼 점검" in _read("docs/USER_GUIDE.md")
    print("[D] OK  영어 %s · 버전 %s · CHANGELOG · 사용자 안내서" % ("15개", __version__))


SECTIONS = [check_a_structure, check_b_render, check_c_server, check_d_i18n_docs]


def main() -> int:
    for fn in SECTIONS:
        fn()
    print("모든 테스트 통과 ✅")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
