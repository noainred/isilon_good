#!/usr/bin/env python3
"""2.15.0 회귀 — 내용 점검의 엑셀 보고서(.xlsx).

  A  xlsx 쓰기: 글 다듬기(XML 에 올 수 없는 글자 · 엑셀이 글자 번호로 읽는 꼴 · 긴 글) · 칸 이름 · 날짜 값 · 파일의 짜임
  B  보고서: 시트 11장 · 요약의 수 = 점검 결과 · 확장자별 합계와 줄 · 의심 파일 목록(이름이 깨지지 않음 · 수식으로 읽히지 않음) ·
     폴더별·상위 폴더별·까닭별 묶음 = 목록에서 직접 센 값 · 수정 시각 · 점검 기록 · 그림이 가리키는 칸
  C  경우들: 의심이 없을 때 · 표본 점검 · 그만둔 점검 · 목록 상한 · 아직 도는 점검 · 줄이 많을 때
  D  서버 내려받기 · 명령(--xlsx)
  E  화면 · 문서
"""
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, REPO)
sys.path.insert(0, HERE)

import test_regress_2_14_0 as T14  # noqa: E402 — 판정을 아는 시험 폴더(_tree)를 함께 쓴다
from isilon_usage import __version__  # noqa: E402
from isilon_usage import checkxlsx as CX  # noqa: E402
from isilon_usage import contentcheck as CC  # noqa: E402
from isilon_usage import findfiles as FF  # noqa: E402
from isilon_usage import server as SV  # noqa: E402

NS = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
      "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
      "c": "http://schemas.openxmlformats.org/drawingml/2006/chart",
      "p": "http://schemas.openxmlformats.org/package/2006/relationships",
      "t": "http://schemas.openxmlformats.org/package/2006/content-types"}
SHEETS = ["요약", "확장자별", "종류별", "의심 파일", "그 밖의 목록", "폴더별", "상위 폴더별", "까닭별", "수정 시각", "점검 기록", "판정 규칙"]


class Xlsx:
    """만든 파일을 표준 라이브러리로 읽는다 — 엑셀이 읽을 때 따르는 짜임을 그대로 따라가며 확인한다."""

    def __init__(self, data) -> None:
        self.z = zipfile.ZipFile(io.BytesIO(data))
        assert self.z.testzip() is None
        self.names = self.z.namelist()
        self.parts = {}
        for n in self.names:                                   # 모든 부분이 올바른 XML 이다
            self.parts[n] = ET.fromstring(self.z.read(n))
        wb = self.parts["xl/workbook.xml"]
        rel = dict((x.get("Id"), x.get("Target")) for x in self.parts["xl/_rels/workbook.xml.rels"])
        self.sheets = [(s.get("name"), "xl/" + rel[s.get("{%s}id" % NS["r"])]) for s in wb.find("m:sheets", NS)]
        self._cells = {}

    def check_package(self) -> None:
        """부분마다 종류가 적혀 있고, 가리키는 부분이 모두 있다."""
        ct = self.parts["[Content_Types].xml"]
        over = set(o.get("PartName") for o in ct.findall("t:Override", NS))
        assert len(over) == len(ct.findall("t:Override", NS)), "겹치는 종류 선언"
        for n in self.names:
            if n == "[Content_Types].xml" or n.endswith(".rels"):
                continue
            assert "/" + n in over, n
        for o in over:
            assert o[1:] in self.names, o
        for n in self.names:
            if not n.endswith(".rels"):
                continue
            base = os.path.dirname(os.path.dirname(n))
            ids = set()
            for r in self.parts[n]:
                assert r.get("Id") not in ids, (n, r.get("Id"))
                ids.add(r.get("Id"))
                target = os.path.normpath(os.path.join(base, r.get("Target")))
                assert target in self.names, (n, r.get("Target"))
        assert [nm for nm, _ in self.sheets] == SHEETS, [nm for nm, _ in self.sheets]
        wb = self.parts["xl/workbook.xml"]
        ids = [s.get("sheetId") for s in wb.find("m:sheets", NS)]
        assert len(set(ids)) == len(ids)
        # 이름 붙은 범위(거르기·찍을 때 되풀이할 줄)가 가리키는 시트 번호는 탭의 순서(0부터)
        for dn in wb.find("m:definedNames", NS):
            i = int(dn.get("localSheetId"))
            assert dn.text.startswith("'%s'!" % self.sheets[i][0]), (dn.text, i)
            if dn.get("name") == "_xlnm._FilterDatabase":
                af = self.parts[self.sheets[i][1]].find("m:autoFilter", NS)
                assert af is not None and dn.text.split("!")[1].replace("$", "") == af.get("ref"), (dn.text, af)
        st = self.parts["xl/styles.xml"]
        for tag in ("fonts", "fills", "borders", "cellXfs", "numFmts"):
            el = st.find("m:" + tag, NS)
            assert int(el.get("count")) == len(list(el)), tag
        nxf = len(list(st.find("m:cellXfs", NS)))
        nf, nfi, nb = (len(list(st.find("m:" + t, NS))) for t in ("fonts", "fills", "borders"))
        for xf in st.find("m:cellXfs", NS):
            assert int(xf.get("fontId")) < nf and int(xf.get("fillId")) < nfi and int(xf.get("borderId")) < nb
        for nm, part in self.sheets:
            ws = self.parts[part]
            order = [el.tag.split("}")[1] for el in ws]
            want = ["sheetPr", "sheetViews", "sheetFormatPr", "cols", "sheetData", "autoFilter", "mergeCells", "conditionalFormatting",
                    "pageMargins", "pageSetup", "headerFooter", "ignoredErrors", "drawing"]
            pos = [want.index(t) for t in order]
            assert pos == sorted(pos), (nm, order)                # 엑셀은 차례가 틀리면 파일을 고치겠다고 묻는다
            last_r = 0
            for row in ws.find("m:sheetData", NS):
                r = int(row.get("r"))
                assert r > last_r, (nm, r)
                last_r = r
                last_c = 0
                for c in row:
                    m = re.match(r"([A-Z]+)(\d+)$", c.get("r"))
                    col = 0
                    for ch in m.group(1):
                        col = col * 26 + ord(ch) - 64
                    assert int(m.group(2)) == r and col > last_c, (nm, c.get("r"))
                    last_c = col
                    assert int(c.get("s")) < nxf, (nm, c.get("r"))
                    assert c.find("m:f", NS) is None, (nm, c.get("r"))       # 수식은 하나도 없다
            mc = ws.find("m:mergeCells", NS)
            if mc is not None:
                assert int(mc.get("count")) == len(list(mc))
            assert len(nm) <= 31 and not re.search(r"[\[\]:*?/\\]", nm)

    def cells(self, name) -> dict:
        """시트 → {"A1": 값} (글은 글로, 수는 수로)."""
        if name not in self._cells:
            out = {}
            ws = self.parts[dict(self.sheets)[name]]
            for row in ws.find("m:sheetData", NS):
                for c in row:
                    if c.get("t") == "inlineStr":            # 엑셀처럼 읽는다: _xHHHH_ 는 그 번호의 글자
                        out[c.get("r")] = re.sub(r"_x([0-9A-Fa-f]{4})_", lambda m: chr(int(m.group(1), 16)),
                                                 "".join(t.text or "" for t in c.iter("{%s}t" % NS["m"])))
                    else:
                        v = c.find("m:v", NS)
                        if v is not None:
                            out[c.get("r")] = float(v.text) if ("." in v.text or "e" in v.text) else int(v.text)
            self._cells[name] = out
        return self._cells[name]

    def rows(self, name, first, cols) -> list:
        """first 줄부터의 줄들 → [[칸…]…] (cols: "ABC…")."""
        c = self.cells(name)
        last = max([int(re.sub("[A-Z]", "", k)) for k in c] or [0])
        return [[c.get("%s%d" % (col, r)) for col in cols] for r in range(first, last + 1)]

    def find(self, name, text):
        """그 글이 든 칸의 이름(없으면 None)."""
        for k, v in self.cells(name).items():
            if v == text:
                return k
        return None

    def charts(self) -> list:
        return sorted(n for n in self.names if n.startswith("xl/charts/"))


def _build(runner, rid) -> Xlsx:
    b = io.BytesIO()
    CX.build(runner, rid, b, host="edge-test")
    x = Xlsx(b.getvalue())
    x.check_package()
    return x


def _run(runner, **kw):
    res = runner.start(tools={}, **kw)
    assert res.get("ok"), res
    assert runner.active().join(60)
    time.sleep(1.1)                                            # 기록 번호는 초 단위 — 다음 것이 뒤에 오게
    return res["id"]


# ───────────────────────────── A ─────────────────────────────

def check_a_writer() -> None:
    t = CX.xml_text
    assert t("a&b<c>d") == "a&amp;b&lt;c&gt;d" and t("탭\t줄\n바꿈") == "탭\t줄\n바꿈"
    assert t("a\x01b\x0bc\x1fd") == "a�b�c�d" and t("깨진\udce9이름") == "깨진�이름"
    assert t("x\uffffy\ufffez") == "x�y�z" and t("a\rb") == "a_x000D_b"
    assert t("a_x0041_b") == "a_x005F_x0041_b" and t("_x00e9_") == "_x005F_x00e9_" and t("_xyz_") == "_xyz_"
    long = t("가" * 40000)
    assert len(long) == CX.MAX_CELL and long.endswith("…")
    assert t(123) == "123" and t(None) == "None"
    assert CX.xml_attr('a"b\nc') == "a&quot;b&#10;c"
    for s in ("a\x00b", "\ud800", "a&<>\"'b", "한글 \t x", "=1+1", "_x0041_"):       # 무엇이든 올바른 XML 이 된다
        el = ET.fromstring("<t>%s</t>" % t(s))
        assert el.text is not None
    assert [CX.col_name(i) for i in (0, 25, 26, 27, 51, 52, 701, 702)] == ["A", "Z", "AA", "AB", "AZ", "BA", "ZZ", "AAA"]
    # 날짜 값: 이 서버의 시각으로, 엑셀의 1900 날짜 체계
    lt = time.localtime(1796947200)
    want = (__import__("datetime").datetime(*lt[:6]) - __import__("datetime").datetime(1899, 12, 30))
    assert abs(CX.excel_time(1796947200) - (want.days + want.seconds / 86400.0)) < 1e-9
    assert 46000 < CX.excel_time(1796947200) < 47000 and CX.excel_time(None) is None and CX.excel_time(1e18) is None
    assert CX.excel_time(-1e12) is None and CX.excel_time("x") is None
    assert CX.human(0) == "0 B" and CX.human(1536) == "1.5 KB" and CX.human(5 << 30) == "5.0 GB" and CX.human(-1) == "" and CX.human(None) == ""
    assert CX.dur_text(5) == "5초" and CX.dur_text(125) == "2분 5초" and CX.dur_text(6720) == "1시간 52분" and CX.dur_text(90000) == "1일 1시간"
    assert CX.reason_key("글이 아님 — 암호문처럼 보임(엔트로피 7.95)") == CX.reason_key("글이 아님 — 암호문처럼 보임(엔트로피 7.61)")
    assert CX.reason_key("암호가 걸린 항목 3 / 1,204") == "암호가 걸린 항목 # / #"
    # 작은 파일을 직접 만들어 짜임을 본다 — 시트를 쓰는 순서와 탭의 순서는 따로다
    b = io.BytesIO()
    book = CX.Book(b, title="시험 <제목> & 것")
    s1 = book.styles.get(bold=True, fill="F5F4ED", border="tB", fmt="#,##0")
    assert book.styles.get(bold=True, fill="F5F4ED", border="tB", fmt="#,##0") == s1 != 0     # 같은 서식은 한 번만
    sh = book.sheet("둘째 시트", 2, [10, 20], freeze=(1, 1))
    sh.row([("머리", s1), ("값", s1)])
    sh.row(["글", 5])
    sh.row([None, 1.5, True, "", (None, s1), float("nan")])
    sh.autofilter(1, 0, sh.r, 1)
    sh.databar(2, 1, 3)
    sh.print_titles(1, 1)
    ref = sh.ref(2, 1, 3)
    sh.close()
    sh = book.sheet("첫째", 1, [15], grid=False, tab="AE5335")
    r = sh.row([("합친 칸", s1), ("", s1)])
    sh.merge(r, 0, r, 1)
    sh.chart(CX.Chart("col", "그림 & 제목", (ref, ["가", "나"]), [("수", ref, [5, 1], "D97757")]), 3, 0, 9, 12)
    sh.close()
    book.close()
    z = zipfile.ZipFile(io.BytesIO(b.getvalue()))
    for n in z.namelist():
        ET.fromstring(z.read(n))
    wb = ET.fromstring(z.read("xl/workbook.xml"))
    assert [s.get("name") for s in wb.find("m:sheets", NS)] == ["첫째", "둘째 시트"]
    assert ref == "'둘째 시트'!$B$2:$B$3"
    dn = dict((d.get("name"), (d.get("localSheetId"), d.text)) for d in wb.find("m:definedNames", NS))
    assert dn["_xlnm._FilterDatabase"] == ("1", "'둘째 시트'!$A$1:$B$3") and dn["_xlnm.Print_Titles"] == ("1", "'둘째 시트'!$1:$1")
    s2 = z.read("xl/worksheets/sheet2.xml").decode("utf-8")
    assert '<c r="A2" s="0" t="inlineStr"><is><t xml:space="preserve">글</t></is></c><c r="B2" s="0"><v>5</v></c>' in s2
    assert '<c r="B3" s="0"><v>1.5</v></c><c r="C3" s="0" t="b"><v>1</v></c><c r="E3" s="%d"/>' % s1 in s2 and "nan" not in s2
    assert 'state="frozen"' in s2 and '<autoFilter ref="A1:B3"/>' in s2 and 'type="dataBar"' in s2
    ch = z.read("xl/charts/chart1.xml").decode("utf-8")
    assert "그림 &amp; 제목" in ch and "<c:f>'둘째 시트'!$B$2:$B$3</c:f>" in ch and '<c:barDir val="col"/>' in ch
    assert "시험 &lt;제목&gt; &amp; 것" in z.read("docProps/core.xml").decode("utf-8")
    print("A xlsx 쓰기: 글 다듬기 · 칸 이름 · 날짜 값 · 서식 한 번만 · 시트 순서 · 거르기·고정·막대 · 그림")


# ───────────────────────────── B ─────────────────────────────

def check_b_report() -> None:
    d = tempfile.mkdtemp(prefix="iu215b_")
    try:
        root = d + "/mnt/nas01/설계 자료"
        exp = T14._tree(root)
        odd = [(os.fsencode(root) + b"/a/enc__\xe9\x01 bad.txt", T14.RND[:5000]),          # UTF-8 이 아닌 이름 + 제어 글자
               (os.fsencode(root) + b"/a/enc___x0041_&<q>'\".csv", T14.RND[:5000])]
        for p, data in odd:
            with open(p, "wb") as fh:
                fh.write(data)
        mt = 1796947200 - 3 * 86400
        os.utime(root + "/a/enc__3.txt", (mt, mt))
        r = CC.Runner(d + "/runs")
        rid0 = _run(r, root=root, depth=CC.DEEP)
        with open(root + "/b/new.txt", "wb") as fh:
            fh.write(T14.RND[:7000])
        rid = _run(r, root=root, depth=CC.DEEP)
        res = r.result(rid)
        n = res["n"]
        assert res["suspect"] == 14 and n["checked"] == 29 and res["diff"]["delta"] == 1, (res["suspect"], n)
        x = _build(r, rid)

        # 요약 — 화면과 같은 수
        s = x.cells("요약")
        assert s["A1"] == "내용 점검 보고서" and s["A2"] == root and "압축은 끝까지 · 전부 · 끝남" in s["A3"]
        assert s["A4"] == "의심 파일 14개 — 점검한 29개의 48.28% · 지난번보다 +1", s["A4"]
        k = x.find("요약", "점검함")
        row = int(k[1:])
        labels = [s["%s%d" % (c, row)] for c in "ABCDEFGH"]
        assert labels == ["점검함", "의심", "암호화 의심", "내용 불일치", "손상", "암호 걸림", "못 읽음", "암호문처럼 보임"], labels
        assert [s["%s%d" % (c, row + 1)] for c in "ABCDEFGH"] == [29, 14, n["enc"], n["mis"], n["dmg"], n["lock"], n["unread"], n["scr"]]
        vr = int(x.find("요약", "판정")[1:])
        got = dict((s["A%d" % i], (s["B%d" % i], s.get("D%d" % i))) for i in range(vr + 1, vr + 9))
        assert got["암호화 의심"] == (n["enc"], n["enc"]) and got["손상"] == (n["dmg"], n["dmg"]) and got["정상"][0] == n["ok"], got
        assert got["암호 걸림"] == (2, 2) and got["빈 파일"] == (1, None), got
        assert s[x.find("요약", "의심 수").replace("A", "B")] == "13 → 14 (+1)"
        assert s[x.find("요약", "많이 늘어난 확장자").replace("A", "B")] == ".txt +1"
        assert "edge-test · isilon_usage %s · 기록 번호 %s" % (__version__, rid) == s[x.find("요약", "서버 · 프로그램").replace("A", "B")]
        assert s[x.find("요약", "깊이").replace("A", "B")] == "압축은 끝까지" and x.find("요약", "알아 둘 것")

        # 확장자별 — 합계 줄(머리줄 위)과 줄마다의 수
        e = x.cells("확장자별")
        assert e["A3"] == "합계" and [e["%s3" % c] for c in "DEFGHIKLMNOP"] == [
            n["seen"], n["checked"], n["enc"], n["mis"], n["dmg"], 14, n["lock"], n["unread"], n["scr"], n["empty"], n["ok"], n["part"]]
        assert abs(e["J3"] - 14 / 29.0) < 1e-9 and e["A4"] == "확장자" and e["P4"] == "끝까지 못 봄" and "Q4" not in e
        rows = x.rows("확장자별", 5, "ABCDEFGHIJKLMNOP")
        assert len(rows) == len(res["rows"]) and rows[0][0] == ".txt" and rows[0][8] == 5 and abs(rows[0][9] - 5 / 8.0) < 1e-9
        for got_, want in zip(rows, res["rows"]):
            assert got_[3:9] == [want["seen"], want["checked"], want["enc"], want["mis"], want["dmg"], want["suspect"]], (got_, want)
            assert got_[10:16] == [want["lock"], want["unread"], want["scr"], want["empty"], want["ok"], want["part"]]
        assert sum(q[3] for q in rows) == n["seen"] and [q[2] for q in rows if q[0] == ".lck3"] == ["규칙 없음"]
        ws = x.parts[dict(x.sheets)["확장자별"]]
        assert ws.find("m:autoFilter", NS).get("ref") == "A4:P%d" % (4 + len(rows))
        assert ws.find("m:sheetViews/m:sheetView/m:pane", NS).get("ySplit") == "4"
        assert ws.find("m:conditionalFormatting", NS).get("sqref") == "J5:J%d" % (4 + len(rows))
        kd = x.rows("종류별", 4, "ABCDEFGHI")
        assert sum(q[2] for q in kd) == n["seen"] and sum(q[7] for q in kd) == 14 and sum(q[1] for q in kd) == len(rows)

        # 의심 파일 — 목록의 줄 그대로(이름이 깨지지 않고, 수식으로 읽히지 않는다)
        f = x.rows("의심 파일", 4, "ABCDEFGHIJK")
        listed = list(r._iter_list(rid))
        want = [q for q in listed if q["v"] in CC.SUSPECT]
        assert len(f) == len(want) == 14 and [q[0] for q in f] == list(range(1, 15))
        shown = lambda p_: re.sub("[\x00-\x08\x0b\x0c\x0e-\x1f]", "\ufffd", FF.safe_text(p_))   # noqa: E731 — XML 에 올 수 없는 글자는 바꾼 글자로
        assert [q[10] for q in f] == [shown(q["p"]) for q in want] and [q[5] for q in f] == [q["s"] for q in want]
        assert set(q[1] for q in f) == {"암호화 의심", "내용 불일치", "손상"}
        by = dict((q[9], q) for q in f)
        assert by["enc__탭\t줄\n바꿈.csv"][8] == "한글 폴더" and by["dmg__=수식.log"][1] == "손상" and by["dmg__=수식.log"][2] == ".log"
        assert by["enc__�� bad.txt"][10] == root + "/a/enc__�� bad.txt"               # 깨진 이름은 바꾼 글자로
        assert "enc___x0041_&<q>'\".csv" in by                                                          # 엑셀이 글자 번호로 읽지 않게
        raw = x.z.read(dict(x.sheets)["의심 파일"]).decode("utf-8")
        assert "enc___x005F_x0041_&amp;&lt;q&gt;'\"" in raw and "<f>" not in raw
        assert abs(by["enc__3.txt"][7] - CX.excel_time(mt)) < 1e-9 and by["enc__3.txt"][6] == "4.9 KB"
        assert by["enc__report.docx.lck3"][4].startswith("알려진 확장자 뒤에 모르는 확장자(.docx.lck3)")
        o = x.rows("그 밖의 목록", 4, "ABCDEFGHIJK")
        assert sorted(q[1] for q in o) == ["암호 걸림", "암호 걸림", "암호문처럼 보임"]

        # 폴더별 · 상위 폴더별 · 까닭별 — 목록에서 직접 센 값과 같다
        mine = {}
        for q in listed:
            dd = os.path.dirname(q["p"])
            a = mine.setdefault(dd, {"sus": 0, "enc": 0, "lock": 0, "b": 0})
            a["sus"] += q["v"] in CC.SUSPECT
            a["enc"] += q["v"] == "enc"
            a["lock"] += q["v"] == "lock"
        fo = x.rows("폴더별", 4, "ABCDEFGHIJKLMN")
        assert len(fo) == len(mine) == 4 and fo[0][0] == "a" and fo[0][13] == root + "/a"
        for q in fo:
            assert (q[1], q[2], q[5]) == (mine[q[13]]["sus"], mine[q[13]]["enc"], mine[q[13]]["lock"]), q
        assert [(q[0], q[1], q[11]) for q in fo if q[0] == "a"] == [("a", 7, 11)] and abs(fo[0][12] - 7 / 11.0) < 1e-9
        tp = dict((q[0], q[1]) for q in x.rows("상위 폴더별", 4, "AB"))
        assert tp == {"a": 7, "b": 5, "한글 폴더": 2}, tp
        rs = x.rows("까닭별", 4, "ABCDE")
        assert sum(q[2] for q in rs) == len(listed) == 17 and rs[0][2] >= rs[-1][2]
        top = [q for q in rs if q[0] == "암호화 의심" and "엔트로피 #" in q[1]]
        assert top and "7.9" not in top[0][1] and top[0][4].startswith(root)
        # 수정 시각 · 점검 기록
        hs = x.rows("수정 시각", 4, "ABDE")
        assert sum(q[1] for q in hs if q[1]) == 14 and sum(q[3] for q in hs if q[3]) == 14
        days = [q[2] for q in hs if q[2]]
        assert days == sorted(days) and len(days) == 2 and re.match(r"^\d{4}-\d\d-\d\d$", days[0]), days
        # 셋째 표(그림의 값): 의심이 가장 많은 날의 앞뒤 — 달력의 날을 빠짐없이, 빈 날은 0
        import datetime
        win = [q for q in x.rows("수정 시각", 4, "GH") if q[0]]
        dates = [datetime.date(*map(int, q[0].split("-"))) for q in win]
        assert 1 <= len(win) <= CX.CHART_DAYS and all((b_ - a_).days == 1 for a_, b_ in zip(dates, dates[1:])), win
        table = dict((q[2], q[3]) for q in hs if q[2])
        assert all(q[1] == table.get(q[0], 0) for q in win) and max(q[1] for q in win) == max(table.values())
        hist = x.rows("점검 기록", 4, "ABCDEFGHIJKLMN")
        assert [q[13] for q in hist] == [rid, rid0] and hist[0][7] == 14 and hist[0][8] == "+1" and hist[1][8] == "처음"
        assert hist[0][3] == "끝남" and hist[0][4] == "압축은 끝까지 · 전부"
        rl = x.cells("판정 규칙")
        assert "gz tgz" in rl.values() and "실물 확인" in rl.values() and "형식 문서" in rl.values()

        # 그림 — 가리키는 칸의 값이 그림에 적어 둔 값과 같다
        ch = x.charts()
        assert len(ch) == 3, ch
        c1 = x.parts["xl/charts/chart1.xml"]
        assert c1.find(".//c:barDir", NS).get("val") == "bar" and c1.find(".//c:grouping", NS).get("val") == "stacked"
        for ser, col in zip(c1.findall(".//c:ser", NS), "FGH"):
            ref = ser.find("c:val/c:numRef/c:f", NS).text
            m = re.match(r"^'확장자별'!\$%s\$(\d+):\$%s\$(\d+)$" % (col, col), ref)
            assert m, ref
            cached = [int(p.find("c:v", NS).text) for p in ser.findall("c:val/c:numRef/c:numCache/c:pt", NS)]
            assert cached == [e["%s%d" % (col, i)] for i in range(int(m.group(1)), int(m.group(2)) + 1)], (col, cached)
            cats = [p.find("c:v", NS).text for p in ser.findall("c:cat/c:strRef/c:strCache/c:pt", NS)]
            a, b_ = re.findall(r"\$(\d+)", ser.find("c:cat/c:strRef/c:f", NS).text)
            assert cats == [e["A%d" % i] for i in range(int(a), int(b_) + 1)]
        assert int(m.group(1)) == 5 and all(e["I%d" % i] > 0 for i in range(5, int(m.group(2)) + 1))    # 의심이 있는 확장자만
        c2 = x.parts["xl/charts/chart2.xml"]
        assert c2.find(".//c:barDir", NS).get("val") == "col" and "'수정 시각'!$H$" in c2.find(".//c:val/c:numRef/c:f", NS).text
        assert [int(p_.find("c:v", NS).text) for p_ in c2.findall(".//c:val/c:numRef/c:numCache/c:pt", NS)] == [q[1] for q in win]
        st = x.parts["xl/styles.xml"]
        for al in st.iter("{%s}alignment" % NS["m"]):               # 들여쓰기는 왼쪽 맞춤과 함께(엑셀은 ‘일반’ 맞춤이면 쓰지 않는다)
            assert not al.get("indent") or al.get("horizontal") == "left", al.attrib
        assert "<Application>isilon_usage</Application>" in x.z.read("docProps/app.xml").decode("utf-8")
        for cn in ch:                                              # 축 번호가 짝이 맞는다
            c = x.parts[cn]
            ids = [a.get("val") for a in c.findall(".//c:barChart/c:axId", NS)]
            assert ids == [c.find(".//c:catAx/c:axId", NS).get("val"), c.find(".//c:valAx/c:axId", NS).get("val")]
            assert c.find(".//c:catAx/c:crossAx", NS).get("val") == ids[1] and c.find(".//c:valAx/c:crossAx", NS).get("val") == ids[0]
        # 만들 때마다 같은 내용(시각만 다르다) · 기록을 건드리지 않는다
        before = sorted(os.listdir(d + "/runs/" + rid))
        y = _build(r, rid)
        assert y.cells("의심 파일") == x.cells("의심 파일") and y.cells("확장자별") == e
        assert sorted(os.listdir(d + "/runs/" + rid)) == before and sorted(os.listdir(d + "/runs")) == sorted([rid, rid0])
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("B 보고서: 시트 11장 · 요약·확장자별의 수 = 점검 결과 · 의심 파일(깨진 이름 · 수식 꼴 · 글자 번호 꼴) · 폴더·상위 폴더·까닭별 = "
          "목록에서 센 값 · 수정 시각 · 기록 · 그림이 가리키는 칸")


# ───────────────────────────── C ─────────────────────────────

def check_c_cases() -> None:
    d = tempfile.mkdtemp(prefix="iu215c_")
    caps0 = dict(CC.LIST_CAPS)
    try:
        clean = d + "/clean"
        os.makedirs(clean + "/sub")
        for i in range(6):
            with open("%s/sub/f%d.txt" % (clean, i), "w") as fh:
                fh.write("hello\n")
        r = CC.Runner(d + "/runs")
        # 의심이 없을 때 — 그림 없이도 올바른 파일
        rid = _run(r, root=clean)
        x = _build(r, rid)
        assert x.charts() == [] and x.cells("요약")["A4"].startswith("의심 파일이 없습니다 — 점검한 6개")
        assert x.rows("의심 파일", 4, "A") == [["(없음)"]] and x.rows("폴더별", 4, "A") == [["(없음)"]]
        assert x.rows("수정 시각", 4, "A") == [["(의심 파일이 없습니다)"]] and x.rows("까닭별", 4, "A") == [["(없음)"]]
        assert "이 폴더의 첫 점검" in x.cells("요약")[x.find("요약", "지난 점검").replace("A", "B")]
        # 파일이 하나도 없을 때
        os.makedirs(d + "/empty")
        x = _build(r, _run(r, root=d + "/empty"))
        assert x.cells("요약")["A4"] == "점검한 파일이 없습니다." and x.rows("확장자별", 5, "A") == [["(점검한 파일이 없습니다)"]]
        # 표본 점검 — 전체로 어림한 값의 칸이 생긴다
        tree = d + "/tree"
        T14._tree(tree)
        rid = _run(r, root=tree, depth=CC.QUICK, sample=3, seed=5)
        x = _build(r, rid)
        e = x.cells("확장자별")
        assert e["Q4"] == "전체로 어림한 의심" and isinstance(e["Q3"], int) and "표본 점검" in x.cells("확장자별")["A2"]
        assert "확장자마다 3개" in x.cells("요약")["A3"] and any("표본 점검입니다" in str(v) for v in x.cells("요약").values())
        res = r.result(rid)
        for row, want in zip(x.rows("확장자별", 5, "ADEIJQ"), res["rows"]):
            assert row[5] == int(round(want["rate"] * want["seen"])), (row, want)
        # 목록의 상한에 걸리면 그렇게 적는다(수는 표가 정확)
        CC.LIST_CAPS["enc"] = 1
        rid = _run(r, root=tree, depth=CC.DEEP)
        x = _build(r, rid)
        assert "암호화 의심 이(가) 그 수를 넘었습니다" in x.cells("의심 파일")["A2"] and x.cells("확장자별")["F3"] == 4
        assert len([q for q in x.rows("의심 파일", 4, "B") if q[0] == "암호화 의심"]) == 1
        CC.LIST_CAPS.update(caps0)
        # 그만둔 점검도 내보낸다(그때까지의 값임을 적는다) · 아직 도는 점검은 내보내지 않는다
        many = d + "/many"
        os.makedirs(many)
        for i in range(400):
            with open("%s/f%03d.txt" % (many, i), "w") as fh:
                fh.write("x\n")
        res = r.start(root=many, rate=100, tools={})
        j = r.active()
        assert T14._wait(j, lambda: j.n[CC.C_CHK] > 5)
        for bad in (lambda: CX.build(r, res["id"], io.BytesIO()), lambda: CX.open_report(r, res["id"])):
            try:
                bad()
                raise AssertionError("도는 점검을 내보냈다")
            except ValueError as e:
                assert "끝난 뒤" in str(e)
        r.op("cancel")
        assert j.join(20)
        x = _build(r, res["id"])
        assert "그만둠" in x.cells("요약")["A3"] and any("끝까지 돌지 않은 점검입니다(그만둠)" in str(v) for v in x.cells("요약").values())
        for bad_id in ("20200101-000000-abcd", "../x", None):
            try:
                CX.build(r, bad_id, io.BytesIO())
                raise AssertionError("없는 기록을 내보냈다")
            except KeyError:
                pass
        # 임시 파일: 다 보내면(또는 받다가 그만두면) 사라진다 · 만들다 실패해도 남지 않는다
        tmp = d + "/tmp"
        os.makedirs(tmp)
        fh = CX.open_report(r, rid, tmp_dir=tmp)
        got = b"".join(CX.chunks(fh, 4096))
        assert fh.closed and Xlsx(got).sheets and os.listdir(tmp) == []
        fh = CX.open_report(r, rid, tmp_dir=tmp)
        g = CX.chunks(fh, 16)
        next(g)
        g.close()
        assert fh.closed and os.listdir(tmp) == []
        try:
            CX.open_report(r, "20200101-000000-abcd", tmp_dir=tmp)
        except KeyError:
            pass
        assert os.listdir(tmp) == []
        # 깨진 값이 보고서 전체를 막지 않는다 — 터무니없는 수정 시각 · UTF-8 이 아닌 이름의 점검 폴더 · 괄호로 시작하는 폴더
        odd = "20290101-000000-0dd0"
        os.makedirs(d + "/runs/" + odd)
        oroot = "/mnt/\udcff\udcfe 자료"
        now_h = int(time.time()) // 3600
        CC._write_json(d + "/runs/%s/result.json" % odd, {
            "v": 1, "id": odd, "root": oroot, "depth": "quick", "sample": 0, "state": "done", "started": 1796947200, "ended": 1796947260,
            "secs": 60, "n": dict(zip(CC.COLS, [4, 4, 1, 3, 0, 0, 0, 0, 0, 0, 0])), "ext": {"txt": [4, 4, 1, 3, 0, 0, 0, 0, 0, 0, 0]},
            "hours": [[now_h, 2], [2 ** 45, 1], [now_h - 24 * 5, 1]], "folders": [], "walk": {}, "listed": {}, "list_cut": []})
        with open(d + "/runs/%s/list.jsonl" % odd, "w") as fh:
            for rel, mt in (("(초안)/a.txt", now_h * 3600), ("(초안)/b.txt", now_h * 3600), ("c.txt", 2 ** 45 * 3600), ("x/y/d.txt", -5)):
                fh.write(json.dumps({"v": "enc", "e": "txt", "s": 10, "m": mt, "p": oroot + "/" + rel, "w": "암호문처럼 보임"}) + "\n")
        x = _build(r, odd)
        shown = FF.safe_text(oroot)
        assert x.cells("요약")["A2"] == shown and len(x.rows("의심 파일", 4, "A")) == 4
        assert dict((q[0], q[1]) for q in x.rows("상위 폴더별", 4, "AB")) == {"(초안)": 2, "(바로 아래 파일)": 1, "x": 1}
        assert sorted((q[0], q[13]) for q in x.rows("상위 폴더별", 4, "ABCDEFGHIJKLMN")) == [
            ("(바로 아래 파일)", shown), ("(초안)", shown + "/(초안)"), ("x", shown + "/x")]
        assert sorted(q[0] for q in x.rows("폴더별", 4, "A")) == ["(초안)", ".", "x/y"]
        assert "나타낼 수 없는 수정 시각의 파일 1개는 뺐습니다" in x.cells("수정 시각")["A2"]
        assert sum(q[1] for q in x.rows("수정 시각", 4, "AB") if q[1]) == 3
        win = [q for q in x.rows("수정 시각", 4, "GH") if q[0]]
        assert len(win) == 6 and [q[1] for q in win] == [1, 0, 0, 0, 0, 2], win                   # 빈 날도 0 으로 적는다
        files = dict((q[9], q[7]) for q in x.rows("의심 파일", 4, "ABCDEFGHIJ"))
        assert files["c.txt"] is None and files["d.txt"] is None and files["a.txt"] > 40000        # 나타낼 수 없는 시각은 빈 칸
        # 목록 파일이 없으면 그렇게 적는다(수는 그대로)
        os.remove(d + "/runs/%s/list.jsonl" % odd)
        x = _build(r, odd)
        assert any("파일 목록이 남아 있지 않아" in str(v) for v in x.cells("요약").values()) and x.cells("확장자별")["F3"] == 3
        # 한 번에 하나만 만든다 — 앞의 것이 끝나지 않으면 기다리다 그만둔다(겹쳐 돌지 않는다)
        wait0 = CX.BUILD_WAIT
        assert CX._building.acquire(timeout=1)
        try:
            CX.BUILD_WAIT = 0.2
            t0 = time.time()
            try:
                CX.open_report(r, rid, tmp_dir=tmp)
                raise AssertionError("겹쳐 만들었다")
            except CX.Busy:
                assert 0.15 < time.time() - t0 < 5 and os.listdir(tmp) == []
        finally:
            CX.BUILD_WAIT = wait0
            CX._building.release()
        # 만들다 실패해도 잠금이 풀리고(다음 보고서를 만들 수 있다) 임시 파일이 남지 않는다
        it0 = r._iter_list

        def boom(*a, **k):
            raise RuntimeError("목록을 읽다가 실패")
            yield
        r._iter_list = boom
        try:
            CX.open_report(r, rid, tmp_dir=tmp)
            raise AssertionError("실패하지 않았다")
        except RuntimeError:
            pass
        finally:
            r._iter_list = it0
        assert os.listdir(tmp) == [] and Xlsx(b"".join(CX.chunks(CX.open_report(r, rid, tmp_dir=tmp)))).sheets
        # 줄이 많을 때 — 기록을 직접 만들어(의심 3만 줄) 줄 수와 시간을 본다
        big = "20300101-000000-beef"
        os.makedirs(d + "/runs/" + big)
        cols = dict(zip(CC.COLS, [30000, 30000, 0, 20000, 5000, 5000, 0, 0, 0, 0, 0]))
        CC._write_json(d + "/runs/%s/result.json" % big, {
            "v": 1, "id": big, "root": "/mnt/nas01/big", "depth": "quick", "sample": 0, "state": "done", "started": 1796947200,
            "ended": 1796950800, "secs": 3600, "n": cols, "ext": {"txt": [30000, 30000, 0, 20000, 5000, 5000, 0, 0, 0, 0, 0]},
            "hours": [[499152 + i, 100] for i in range(300)], "folders": [], "walk": {"dirs": 300}, "listed": {}, "list_cut": []})
        with open(d + "/runs/%s/list.jsonl" % big, "w") as fh:
            for i in range(30000):
                fh.write(json.dumps({"v": ("enc", "enc", "mis", "dmg")[i % 4], "e": "txt", "s": 1000 + i, "m": 1796947200 + i * 60,
                                     "p": "/mnt/nas01/big/d%03d/sub%d/file_%05d.txt" % (i % 300, i % 7, i),
                                     "w": "글이 아님 — 암호문처럼 보임(엔트로피 7.%02d)" % (i % 100)}) + "\n")
        t0 = time.time()
        x = _build(r, big)
        took = time.time() - t0
        f = x.rows("의심 파일", 4, "ABK")
        assert len(f) == 30000 and f[-1][0] == 30000 and f[-1][2].endswith("file_29999.txt") and took < 60, took
        assert len(x.rows("폴더별", 4, "A")) == 2100 and len(x.rows("상위 폴더별", 4, "A")) == 300
        assert len(x.rows("까닭별", 4, "A")) == 3 and len(x.charts()) == 3
        c2 = x.parts["xl/charts/chart2.xml"]
        assert 1 <= len(c2.findall(".//c:cat/c:strRef/c:strCache/c:pt", NS)) <= CX.CHART_DAYS
    finally:
        CC.LIST_CAPS.clear()
        CC.LIST_CAPS.update(caps0)
        shutil.rmtree(d, ignore_errors=True)
    print("C 경우들: 의심 없음 · 파일 없음 · 표본 · 목록 상한 · 그만둔 점검 · 도는 점검·없는 기록은 거절 · 임시 파일 · 깨진 값(시각·이름) · "
          "한 번에 하나 · 실패 뒤 정리 · 3만 줄(%.1f초)" % took)


# ───────────────────────────── D ─────────────────────────────

def check_d_server_cli() -> None:
    d = tempfile.mkdtemp(prefix="iu215d_")
    httpd = None
    try:
        root = d + "/mnt/nas01/design"
        T14._tree(root)
        httpd = SV.serve(os.path.join(d, "data"), host="127.0.0.1", port=0, enable_scan=True)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        base = "http://127.0.0.1:%d" % httpd.server_address[1]
        ctl = httpd.RequestHandlerClass.controller
        ctl.setup_op_password("test1234")
        tok = ctl.unlock("test1234")["token"]

        def get(path):
            try:
                with urllib.request.urlopen(base + path, timeout=60) as r:
                    return r.status, r.read(), r.headers
            except urllib.error.HTTPError as e:
                return e.code, e.read(), e.headers

        def start(body):
            req = urllib.request.Request(base + "/api/check/start", data=json.dumps(body).encode(),
                                         headers={"Content-Type": "application/json", "X-Requested-With": "isilon-usage",
                                                  "X-Op-Token": tok})
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read().decode())["id"]
        rid = start({"path": root, "depth": "deep"})
        assert ctl.contentcheck.active() is None or ctl.contentcheck.active().join(30)
        st, body, hd = get("/api/check/export?id=%s&fmt=xlsx" % rid)
        assert st == 200 and hd["Content-Type"] == CX.MIME, (st, hd["Content-Type"])
        assert hd["Content-Disposition"] == 'attachment; filename="content_check_%s.xlsx"' % rid and hd["Cache-Control"] == "no-store"
        assert int(hd["Content-Length"]) == len(body) > 10000                # 다 만든 뒤 보내므로 크기를 알린다
        x = Xlsx(body)
        x.check_package()
        assert x.cells("요약")["A2"] == root and x.cells("확장자별")["I3"] == 11 and len(x.rows("의심 파일", 4, "A")) == 11
        # 거르기 값은 쓰지 않는다(보고서는 통째로) · CSV 는 그대로
        st, body2, _ = get("/api/check/export?id=%s&fmt=xlsx&v=lock&ext=zip" % rid)
        assert st == 200 and len(Xlsx(body2).rows("의심 파일", 4, "A")) == 11
        for q in ("", "&fmt=csv"):
            st, csv, hd = get("/api/check/export?id=%s&v=suspect%s" % (rid, q))
            assert st == 200 and csv.decode("utf-8").startswith("﻿판정,") and hd["Content-Type"].startswith("text/csv")
        assert get("/api/check/export?id=%s&fmt=pdf" % rid)[0] == 400
        assert get("/api/check/export?id=20200101-000000-abcd&fmt=xlsx")[0] == 404 and get("/api/check/export?fmt=xlsx")[0] == 400
        time.sleep(1.1)
        rid2 = start({"path": root, "rate": 5})                         # 도는 동안은 409(끝난 뒤에 내보낸다)
        st, body, _ = get("/api/check/export?id=%s&fmt=xlsx" % rid2)
        assert st == 409 and "끝난 뒤" in json.loads(body.decode())["reason"], (st, body[:200])
        ctl.contentcheck.stop_all(10)
        assert get("/api/check/export?id=%s&fmt=xlsx" % rid2)[0] == 200  # 그만둔 점검은 내보낸다
        wait0 = CX.BUILD_WAIT
        assert CX._building.acquire(timeout=1)
        try:
            CX.BUILD_WAIT = 0.2
            st, body, _ = get("/api/check/export?id=%s&fmt=xlsx" % rid)
            assert st == 503 and "만드는 중" in json.loads(body.decode())["reason"], (st, body[:200])
        finally:
            CX.BUILD_WAIT = wait0
            CX._building.release()
        stray = [f for f in os.listdir(ctl.contentcheck.base) if not CC.ID_RE.match(f)]
        assert stray == [], stray                                        # 임시 파일이 남지 않는다
    finally:
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()
        shutil.rmtree(d, ignore_errors=True)
    d = tempfile.mkdtemp(prefix="iu215d2_")
    try:
        root = d + "/tree"
        T14._tree(root)

        def run(*args):
            p = subprocess.run([sys.executable, "-m", "isilon_usage", "check"] + list(args), cwd=REPO, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, timeout=120)
            return p.returncode, p.stdout.decode("utf-8"), p.stderr.decode("utf-8")
        rc, out, err = run(root, "--depth", "deep", "-q", "--xlsx", d + "/r.xlsx")
        assert rc == 1 and ("엑셀 보고서: %s/r.xlsx" % d) in out and err == "", (rc, out, err)
        with open(d + "/r.xlsx", "rb") as fh:
            x = Xlsx(fh.read())
        x.check_package()
        assert x.cells("요약")["A2"] == root and x.cells("확장자별")["I3"] == 11
        assert sorted(os.listdir(d)) == ["r.xlsx", "tree"]                   # 쓰던 임시 이름(.part)이 남지 않는다
        rc, out, err = run(root, "-q", "--xlsx", d + "/없는 폴더/r.xlsx")
        assert rc == 2 and "Traceback" not in err and "쓸 수 없습니다" in err and out == "", (rc, out, err)   # 점검을 돌리기 전에 안다
        rc, out, err = run(root, "-q", "--xlsx", d + "/new.xlsx", "--list", d + "/없는 폴더/s.csv")
        assert rc == 2 and sorted(os.listdir(d)) == ["r.xlsx", "tree"], (rc, os.listdir(d))    # 미리 열어 빈 파일을 남기지 않는다
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("D 서버 내려받기(형식·이름·통째로 · CSV 그대로 · 400/404/409 · 임시 파일) · 명령 --xlsx")


# ───────────────────────────── E ─────────────────────────────

def _read(name, base=None) -> str:
    with open(os.path.join(base or os.path.join(REPO, "isilon_usage"), name), encoding="utf-8") as fh:
        return fh.read()


def check_e_docs() -> None:
    assert tuple(int(v) for v in __version__.split(".")[:2]) >= (2, 15), __version__
    dash = _read("dashboard.html")
    for s in ('id="ckXlsx"', "&fmt=xlsx", "엑셀 보고서 내려받기(.xlsx)", "점검이 끝나면 엑셀 보고서로 내려받을 수 있습니다."):
        assert s in dash, s
    assert dash.count("/api/check/export?id=${encodeURIComponent(r.id)}&fmt=xlsx") == 2      # 결과 머리 · 점검 기록의 줄
    assert dash.count('data-ckxlsx="1"') == 2 and "async function checkXlsx(a)" in dash and "보고서를 만드는 중…" in dash
    assert "if (ds.ckxlsx) { e.preventDefault(); await checkXlsx(t); }" in dash
    sv = _read("server.py")
    assert '_s("fmt") == "xlsx"' in sv and "xlsxmod.open_report(cc, rid, tmp_dir=cc.base)" in sv and "엑셀 보고서 내려받기" in sv
    src = _read("checkxlsx.py")
    for bad in ("import openpyxl", "import xlsxwriter", "import pandas"):                    # 표준 라이브러리만
        assert bad not in src, bad
    assert '"--xlsx"' in _read("contentcheck.py")
    en = _read("i18n_en.js")
    assert '"엑셀 보고서 내려받기(.xlsx)":' in en and '"엑셀":' in en
    docs = os.path.join(REPO, "docs")
    guide = _read("USER_GUIDE.md", docs)
    for s in ("엑셀 보고서", "--xlsx", "fmt=xlsx", "판정 규칙", "까닭별"):
        assert s in guide, s
    log = _read("CHANGELOG.md", REPO)
    assert "## [2.15.0]" in log and "엑셀 보고서" in log
    assert "엑셀" in _read("PROMPT_HISTORY.md", docs) and "엑셀 보고서" in _read("README.md", REPO)
    assert "check_checkxlsx" in _read("py36_smoke.py", os.path.join(REPO, "tools"))
    print("E 화면·문서: 내려받기 단추(결과·기록) · 서버 연결 · 표준 라이브러리만 · 영어 사전 · 문서")


def main() -> int:
    check_a_writer()
    check_b_report()
    check_c_cases()
    check_d_server_cli()
    check_e_docs()
    print("\n2.15.0 회귀: 전부 통과")
    return 0


if __name__ == "__main__":
    sys.exit(main())
