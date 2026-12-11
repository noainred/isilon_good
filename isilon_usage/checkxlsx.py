"""내용 점검 보고서를 엑셀(.xlsx)로(2.15.0).

끝난 점검 하나를 시트 여러 장의 보고서로 쓴다 — 요약(수·판정별·지난번과 견주기·점검 방식·차트) · 확장자별 · 종류별 ·
의심 파일 · 그 밖의 목록(암호 걸림·못 읽음·암호문처럼 보임) · 폴더별 · 상위 폴더별 · 까닭별 · 수정 시각 · 점검 기록 · 판정 규칙.

표준 라이브러리만 쓴다(3.6+ — 엣지에 openpyxl 같은 것을 깔 수 없다). xlsx 는 XML 몇 개를 zip 으로 묶은 것이라
직접 쓴다: 시트는 줄마다 흘려 쓰고(의심 파일이 20만 줄이어도 메모리에 다 올리지 않는다), 글은 시트 안에 그대로
적는다(inlineStr — 수식으로 읽히지 않는다. CSV 처럼 = 로 시작하는 이름에 ' 를 붙일 필요가 없다).

값은 화면과 같은 곳에서 온다(contentcheck.Runner.result · 목록 파일) — 화면과 보고서의 수가 어긋나지 않는다.
시각은 이 서버의 시각으로 적는다(화면의 수정 시각 그림은 브라우저의 시각).
"""

import datetime
import errno
import os
import re
import socket
import tempfile
import threading
import time
import zipfile

from . import __version__
from . import contentcheck as cc
from . import findext
from . import findfiles as ff
from . import findsave

MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
FONT = "맑은 고딕"
MAX_CELL = 32767                    # 엑셀의 칸 하나에 들어가는 글자 수
MAX_ROWS = 1048576                  # 엑셀 시트의 줄 수
FOLDER_ROWS = 5000                  # 폴더별 시트에 적는 폴더 수(의심이 많은 순)
REASON_ROWS = 2000                  # 까닭별 시트의 줄 수
CHART_EXTS = 12                     # 요약의 ‘의심이 많은 확장자’ 그림에 넣는 확장자 수
CHART_DAYS = 31                     # ‘날짜별’ 그림에 넣는 날 수 — 의심이 가장 많은 날의 앞뒤로 달력의 날을 빠짐없이(빈 날은 0)
SAVE_SUB = "content_check"          # 내보내기 폴더 아래, 저절로 저장하는 보고서를 두는 폴더
SAVE_KEEP = 60                      # 그 폴더에 남겨 두는 보고서 수(오래된 것부터 지운다 — 이 프로그램이 만든 이름의 파일만)
_SAVED_RE = re.compile(r"\Acontent_check_[0-9]{8}-[0-9]{6}-[0-9a-f]{4}\.xlsx\Z")
BUILD_WAIT = 120.0                  # 보고서를 한 번에 하나만 만든다 — 앞의 것이 끝나기를 기다리는 시간(초)
_DIRECT, _OTHER = "\0direct", "\0other"     # 상위 폴더별 묶음의 열쇠(실제 폴더 이름과 겹치지 않게 — 이름에는 NUL 이 올 수 없다)
_TOP_NAMES = {_DIRECT: "(바로 아래 파일)", _OTHER: "(다른 곳)"}
_building = threading.BoundedSemaphore(1)


class Busy(Exception):
    """다른 보고서를 만드는 중이라 기다리다 그만뒀다."""
ENDED = ("done", "canceled", "error", "interrupted")

# 화면과 같은 색
TEXT, MUTED, ACCENT, CLAY = "141413", "5E5D59", "AE5335", "D97757"
LINE, LINE2, PANEL = "E8E6DC", "D1CFC5", "F5F4ED"
DANGER, WARN, OK = "A1302A", "8A5A0A", "3F6B2E"
# 판정 → (바탕, 글자)
VCOLOR = {"enc": ("F6E1DE", DANGER), "mis": ("F6EDDA", WARN), "dmg": ("FBE9DF", ACCENT), "lock": ("E6ECF2", "2F4F6B"),
          "unread": ("ECEBE6", MUTED), "scr": ("ECE8F3", "4A3B6B"), "ok": ("E6EEDF", OK), "empty": ("F5F4ED", MUTED)}
VERDICT_MEANING = {
    "ok": "확장자가 말하는 형식이 맞음(규칙이 없는 확장자는 ‘암호문처럼 보이지 않음’)",
    "enc": "표지가 없고 내용이 암호문처럼 고르게 섞여 있음 — 글이어야 할 파일이 그런 경우 포함",
    "mis": "다른 형식의 표지가 있음(png 인데 이름은 .jpg, 글인데 이름은 .gz …) — 사람이 이름만 바꾼 파일도 여기",
    "dmg": "글이어야 하는데 글이 아님 · 압축을 끝까지 풀지 못함 · 끝이 잘림 · 빈 바이트로 채워짐",
    "lock": "사람이 암호를 건 압축·문서(zip · 7z · 암호 건 오피스 문서 · PDF)",
    "empty": "0바이트",
    "unread": "권한이 없거나 읽다가 오류",
    "scr": "규칙이 없는 확장자의 내용이 암호문처럼 보임(압축·영상처럼 원래 그런 형식이 많다)",
}
STATE_NAMES = {"running": "점검 중", "paused": "멈춤", "done": "끝남", "canceled": "그만둠", "error": "오류",
               "interrupted": "중단됨(서버가 다시 시작됨)"}

_BAD_XML = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")
_ESC_LIKE = re.compile(r"_x([0-9A-Fa-f]{4})_")
_NUMS = re.compile(r"[0-9][0-9,.]*")


def xml_text(s) -> str:
    """칸에 넣을 글 → XML 에 그대로 쓸 수 있는 글. XML 에 올 수 없는 글자(제어 글자 · 깨진 이름의 대리 문자)는
    바꾼 글자(�)로, 엑셀이 글자 번호로 읽는 꼴(_x0041_)은 그대로 보이게, 너무 긴 글은 칸의 한도에서 자른다."""
    s = str(s)
    if len(s) > MAX_CELL:
        s = s[:MAX_CELL - 1] + "…"
    s = _BAD_XML.sub("\ufffd", s)
    if "_x" in s:
        s = _ESC_LIKE.sub(r"_x005F_x\1_", s)
    s = s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    if "\r" in s:
        s = s.replace("\r", "_x000D_")
    return s


def xml_attr(s) -> str:
    return xml_text(s).replace('"', "&quot;").replace("\n", "&#10;").replace("\t", "&#9;")


def col_name(i: int) -> str:
    """0 → A · 25 → Z · 26 → AA."""
    s = ""
    i += 1
    while i:
        i, r = divmod(i - 1, 26)
        s = chr(65 + r) + s
    return s


_COLS = [col_name(i) for i in range(64)]


def excel_time(ts):
    """시각(1970년부터의 초) → 엑셀의 날짜 값(이 서버의 시각). 나타낼 수 없으면 None."""
    if isinstance(ts, bool) or not isinstance(ts, (int, float)):      # (None 을 그대로 넘기면 ‘지금’이 된다)
        return None
    try:
        lt = time.localtime(ts)
        d = datetime.datetime(lt[0], lt[1], lt[2], lt[3], lt[4], lt[5]) - datetime.datetime(1899, 12, 30)
    except (OverflowError, ValueError, OSError, TypeError):
        return None
    v = d.days + d.seconds / 86400.0
    return v if 1 <= v < 2958466 else None      # 1900-01-01 ~ 9999-12-31


def human(n) -> str:
    try:
        n = float(n)
    except (TypeError, ValueError):
        return ""
    if n < 0:
        return ""
    if n < 1024:
        return "%d B" % n
    for u in ("KB", "MB", "GB", "TB", "PB"):
        n /= 1024.0
        if n < 1024 or u == "PB":
            return "%.1f %s" % (n, u)
    return ""


def dur_text(secs) -> str:
    try:
        s = int(round(float(secs or 0)))
    except (TypeError, ValueError):
        return ""
    if s < 60:
        return "%d초" % s
    m, s = divmod(s, 60)
    if m < 60:
        return "%d분 %d초" % (m, s)
    h, m = divmod(m, 60)
    if h < 24:
        return "%d시간 %d분" % (h, m)
    d, h = divmod(h, 24)
    return "%d일 %d시간" % (d, h)


def how_text(r) -> str:
    return "%s · %s" % (cc.DEPTH_NAMES.get(r.get("depth"), r.get("depth") or ""),
                        ("확장자마다 {:,}개".format(int(r["sample"])) if r.get("sample") else "전부"))


def ext_label(e) -> str:
    return findext.label(e if isinstance(e, str) else "")


def reason_key(why) -> str:
    """까닭에서 파일마다 다른 수(엔트로피 · 항목 번호 · 개수)를 # 로 묶는다 — 같은 종류의 까닭끼리 모으려고."""
    return _NUMS.sub("#", str(why or ""))[:200]


# ───────────────────────────── xlsx 쓰기 ─────────────────────────────

class _Styles:
    """서식 모음 — 같은 서식은 한 번만 적는다. get(...) 이 칸에 적을 번호를 준다."""

    def __init__(self) -> None:
        self.fonts, self.fills, self.borders, self.fmts, self.xfs = [], [None, None], [], [], []
        self._memo = {}
        self.get()

    @staticmethod
    def _add(lst, item) -> int:
        try:
            return lst.index(item)
        except ValueError:
            lst.append(item)
            return len(lst) - 1

    def get(self, sz=10, bold=False, color=TEXT, fill=None, border="", bcolor=LINE, fmt=None, h=None, v="center", wrap=False,
            indent=0, italic=False) -> int:
        if indent and not h:
            h = "left"
        key = (sz, bold, color, fill, border, bcolor, fmt, h, v, wrap, indent, italic)
        i = self._memo.get(key)
        if i is None:
            xf = (self._add(self.fonts, (sz, bold, color, italic)), self._add(self.fills, fill) if fill else 0,
                  self._add(self.borders, (border, bcolor) if border else ("", "")),
                  (164 + self._add(self.fmts, fmt)) if fmt else 0, (h, v, wrap, indent))
            i = self._memo[key] = self._add(self.xfs, xf)
        return i

    def xml(self) -> str:
        o = ['<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
             '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">']
        if self.fmts:
            o.append('<numFmts count="%d">' % len(self.fmts))
            o += ['<numFmt numFmtId="%d" formatCode="%s"/>' % (164 + i, xml_attr(f)) for i, f in enumerate(self.fmts)]
            o.append("</numFmts>")
        o.append('<fonts count="%d">' % len(self.fonts))
        for sz, bold, color, italic in self.fonts:
            o.append("<font>%s%s<sz val=\"%s\"/><color rgb=\"FF%s\"/><name val=\"%s\"/><family val=\"2\"/></font>"
                     % ("<b/>" if bold else "", "<i/>" if italic else "", sz, color, xml_attr(FONT)))
        o.append('</fonts><fills count="%d"><fill><patternFill patternType="none"/></fill>'
                 '<fill><patternFill patternType="gray125"/></fill>' % len(self.fills))
        for f in self.fills[2:]:
            o.append('<fill><patternFill patternType="solid"><fgColor rgb="FF%s"/><bgColor indexed="64"/></patternFill></fill>' % f)
        o.append('</fills><borders count="%d">' % len(self.borders))
        for sides, bcolor in self.borders:
            o.append("<border>")
            for tag, ch in (("left", "l"), ("right", "r"), ("top", "t"), ("bottom", "b")):
                if ch.upper() in sides:
                    o.append('<%s style="medium"><color rgb="FF%s"/></%s>' % (tag, bcolor, tag))
                elif ch in sides:
                    o.append('<%s style="thin"><color rgb="FF%s"/></%s>' % (tag, bcolor, tag))
                else:
                    o.append("<%s/>" % tag)
            o.append("<diagonal/></border>")
        o.append('</borders><cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
                 '<cellXfs count="%d">' % len(self.xfs))
        for font, fill, border, fmt, (h, v, wrap, indent) in self.xfs:
            al = "".join((' horizontal="%s"' % h if h else "", ' vertical="%s"' % v if v else "",
                          ' wrapText="1"' if wrap else "", ' indent="%d"' % indent if indent else ""))
            o.append('<xf numFmtId="%d" fontId="%d" fillId="%d" borderId="%d" xfId="0" applyFont="1"%s%s%s%s>%s</xf>' % (
                fmt, font, fill, border, ' applyNumberFormat="1"' if fmt else "", ' applyFill="1"' if fill else "",
                ' applyBorder="1"' if border else "", ' applyAlignment="1"' if al else "", "<alignment%s/>" % al if al else ""))
        o.append('</cellXfs><cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>'
                 '<dxfs count="0"/><tableStyles count="0" defaultTableStyle="TableStyleMedium9" '
                 'defaultPivotStyle="PivotStyleLight16"/></styleSheet>')
        return "".join(o)


class _Sheet:
    """시트 하나 — 줄을 차례로 흘려 쓴다. 한 번에 한 시트만 열 수 있다(zip 의 항목 하나)."""

    def __init__(self, book, name, order, widths, freeze=None, tab=None, grid=True, zoom=None) -> None:
        self.book, self.name, self.order = book, name, order
        self.r = 0                              # 지금까지 쓴 줄 수(= 마지막 줄 번호)
        self._buf = []
        self._merges, self._bars, self._charts = [], [], []
        self._filter = None
        self._titles = None
        self.ncols = len(widths)
        self._fh = book.zip.open("xl/worksheets/sheet%d.xml" % order, "w")
        o = ['<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
             '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
             'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheetPr>']
        if tab:
            o.append('<tabColor rgb="FF%s"/>' % tab)
        o.append('<pageSetUpPr fitToPage="1"/></sheetPr><sheetViews><sheetView%s%s%s workbookViewId="0">' % (
            "" if grid else ' showGridLines="0"', ' tabSelected="1"' if order == 1 else "",
            ' zoomScale="%d" zoomScaleNormal="%d"' % (zoom, zoom) if zoom else ""))
        if freeze:
            fr, fc = freeze
            cell = "%s%d" % (col_name(fc), fr + 1)
            if fr and fc:
                o.append('<pane xSplit="%d" ySplit="%d" topLeftCell="%s" activePane="bottomRight" state="frozen"/>'
                         '<selection pane="topRight"/><selection pane="bottomLeft"/><selection pane="bottomRight"/>' % (fc, fr, cell))
            elif fr:
                o.append('<pane ySplit="%d" topLeftCell="%s" activePane="bottomLeft" state="frozen"/><selection pane="bottomLeft"/>'
                         % (fr, cell))
        o.append('</sheetView></sheetViews><sheetFormatPr defaultRowHeight="16.5"/><cols>')
        o += ['<col min="%d" max="%d" width="%s" customWidth="1"/>' % (i + 1, i + 1, w) for i, w in enumerate(widths)]
        o.append("</cols><sheetData>")
        self._fh.write("".join(o).encode("utf-8"))

    def row(self, cells, height=None) -> int:
        """한 줄을 쓴다 → 그 줄 번호. cells: 칸마다 None(빈 칸) · 값 · (값, 서식 번호). 값이 글이면 글로, 수면 수로 적는다."""
        self.r += 1
        r = self.r
        o = ['<row r="%d"%s>' % (r, ' ht="%s" customHeight="1"' % height if height else "")]
        for i, c in enumerate(cells):
            if c is None:
                continue
            if type(c) is tuple:
                v, s = c
            else:
                v, s = c, 0
            ref = "%s%d" % (_COLS[i] if i < 64 else col_name(i), r)
            if v is None or v == "":
                if s:
                    o.append('<c r="%s" s="%d"/>' % (ref, s))
            elif isinstance(v, str):
                o.append('<c r="%s" s="%d" t="inlineStr"><is><t xml:space="preserve">%s</t></is></c>' % (ref, s, xml_text(v)))
            elif isinstance(v, bool):
                o.append('<c r="%s" s="%d" t="b"><v>%d</v></c>' % (ref, s, 1 if v else 0))
            elif isinstance(v, float):
                if v != v or v in (float("inf"), float("-inf")):
                    o.append('<c r="%s" s="%d"/>' % (ref, s))
                else:
                    o.append('<c r="%s" s="%d"><v>%r</v></c>' % (ref, s, v))
            else:
                o.append('<c r="%s" s="%d"><v>%d</v></c>' % (ref, s, v))
        o.append("</row>")
        self._buf.append("".join(o))
        if len(self._buf) >= 500:
            self._flush()
        return r

    def skip(self, n=1) -> None:
        self.r += n

    def _flush(self) -> None:
        if self._buf:
            self._fh.write("".join(self._buf).encode("utf-8"))
            self._buf = []

    def merge(self, r1, c1, r2, c2) -> None:
        self._merges.append("%s%d:%s%d" % (col_name(c1), r1, col_name(c2), r2))

    def autofilter(self, r1, c1, r2, c2) -> None:
        self._filter = "%s%d:%s%d" % (col_name(c1), r1, col_name(c2), max(r1, r2))

    def databar(self, r1, c, r2, color=CLAY) -> None:
        if r2 >= r1:
            self._bars.append(("%s%d:%s%d" % (col_name(c), r1, col_name(c), r2), color))

    def print_titles(self, r1, r2) -> None:
        self._titles = (r1, r2)

    def chart(self, chart, c1, r1, c2, r2) -> None:
        """그림을 (c1, r1)~(c2, r2) 칸 자리에 둔다(0부터 세는 줄·칸)."""
        self._charts.append((chart, c1, r1, c2, r2))

    def ref(self, r1, c1, r2=None, c2=None) -> str:
        """다른 곳(그림)이 가리킬 칸 범위의 이름 — '시트 이름'!$A$1:$B$2."""
        a = "$%s$%d" % (col_name(c1), r1)
        if r2 is not None:
            a += ":$%s$%d" % (col_name(c1 if c2 is None else c2), r2)
        return "'%s'!%s" % (self.name.replace("'", "''"), a)

    def close(self) -> None:
        self._flush()
        o = ["</sheetData>"]
        if self._filter:
            o.append('<autoFilter ref="%s"/>' % self._filter)
        if self._merges:
            o.append('<mergeCells count="%d">%s</mergeCells>' % (
                len(self._merges), "".join('<mergeCell ref="%s"/>' % m for m in self._merges)))
        for i, (ref, color) in enumerate(self._bars):
            o.append('<conditionalFormatting sqref="%s"><cfRule type="dataBar" priority="%d"><dataBar><cfvo type="min" val="0"/>'
                     '<cfvo type="max" val="0"/><color rgb="FF%s"/></dataBar></cfRule></conditionalFormatting>' % (ref, i + 1, color))
        o.append('<pageMargins left="0.5" right="0.5" top="0.6" bottom="0.6" header="0.3" footer="0.3"/>'
                 '<pageSetup paperSize="9" orientation="landscape" fitToHeight="0"/>'
                 '<headerFooter><oddFooter>&amp;L%s&amp;R&amp;P / &amp;N</oddFooter></headerFooter>' % xml_text(self.name))
        o.append('<ignoredErrors><ignoredError sqref="A1:%s%d" numberStoredAsText="1"/></ignoredErrors>'
                 % (col_name(max(0, self.ncols - 1)), max(1, self.r)))
        if self._charts:
            self.book._drawings.append((self.order, self._charts))
            o.append('<drawing r:id="rId1"/>')
        o.append("</worksheet>")
        self._fh.write("".join(o).encode("utf-8"))
        self._fh.close()
        self.book._sheets.append((self.order, self.name, self._filter, self._titles))
        self.book._open = None


class Chart:
    """막대 그림 하나. kind: "bar"(가로 막대) · "col"(세로 막대). cats: (칸 범위, [이름…]) · series: [(이름, 칸 범위, [값…], 색)…].
    값을 그림 안에도 적어 둔다(엑셀이 다시 읽어 오지만, 미리보기처럼 다시 읽지 않는 곳에서도 보이게)."""

    def __init__(self, kind, title, cats, series, stacked=False) -> None:
        self.kind, self.title, self.cats, self.series, self.stacked = kind, title, cats, series, stacked

    def xml(self) -> str:
        bar = self.kind == "bar"
        cref, cvals = self.cats
        o = ['<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
             '<c:chartSpace xmlns:c="http://schemas.openxmlformats.org/drawingml/2006/chart" '
             'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
             'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><c:lang val="ko-KR"/>'
             '<c:roundedCorners val="0"/><c:chart><c:title><c:tx><c:rich><a:bodyPr/><a:lstStyle/><a:p><a:pPr>'
             '<a:defRPr sz="1100" b="1"/></a:pPr><a:r><a:rPr lang="ko-KR" sz="1100" b="1"/><a:t>%s</a:t></a:r></a:p></c:rich></c:tx>'
             '<c:overlay val="0"/></c:title><c:autoTitleDeleted val="0"/><c:plotArea><c:layout/><c:barChart>'
             '<c:barDir val="%s"/><c:grouping val="%s"/><c:varyColors val="0"/>'
             % (xml_text(self.title), "bar" if bar else "col", "stacked" if self.stacked else "clustered")]
        cat = ['<c:cat><c:strRef><c:f>%s</c:f><c:strCache><c:ptCount val="%d"/>' % (xml_text(cref), len(cvals))]
        cat += ['<c:pt idx="%d"><c:v>%s</c:v></c:pt>' % (i, xml_text(v)) for i, v in enumerate(cvals)]
        cat.append("</c:strCache></c:strRef></c:cat>")
        cat = "".join(cat)
        for i, (name, ref, vals, color) in enumerate(self.series):
            o.append('<c:ser><c:idx val="%d"/><c:order val="%d"/><c:tx><c:v>%s</c:v></c:tx><c:spPr><a:solidFill>'
                     '<a:srgbClr val="%s"/></a:solidFill></c:spPr><c:invertIfNegative val="0"/>%s<c:val><c:numRef><c:f>%s</c:f>'
                     '<c:numCache><c:formatCode>General</c:formatCode><c:ptCount val="%d"/>'
                     % (i, i, xml_text(name), color, cat, xml_text(ref), len(vals)))
            o += ['<c:pt idx="%d"><c:v>%s</c:v></c:pt>' % (k, int(v)) for k, v in enumerate(vals)]
            o.append("</c:numCache></c:numRef></c:val></c:ser>")
        o.append('<c:gapWidth val="60"/>%s<c:axId val="50010001"/><c:axId val="50010002"/></c:barChart>'
                 % ('<c:overlap val="100"/>' if self.stacked else ""))
        grid = ('<c:majorGridlines><c:spPr><a:ln w="6350"><a:solidFill><a:srgbClr val="%s"/></a:solidFill></a:ln></c:spPr>'
                '</c:majorGridlines>' % LINE)
        axln = '<c:spPr><a:ln w="6350"><a:solidFill><a:srgbClr val="%s"/></a:solidFill></a:ln></c:spPr>' % LINE2
        o.append('<c:catAx><c:axId val="50010001"/><c:scaling><c:orientation val="%s"/></c:scaling><c:delete val="0"/>'
                 '<c:axPos val="%s"/><c:numFmt formatCode="General" sourceLinked="0"/><c:majorTickMark val="none"/>'
                 '<c:minorTickMark val="none"/><c:tickLblPos val="nextTo"/>%s<c:crossAx val="50010002"/><c:crosses val="autoZero"/>'
                 '<c:auto val="1"/><c:lblAlgn val="ctr"/><c:lblOffset val="100"/><c:noMultiLvlLbl val="0"/></c:catAx>'
                 % ("maxMin" if bar else "minMax", "l" if bar else "b", axln))
        o.append('<c:valAx><c:axId val="50010002"/><c:scaling><c:orientation val="minMax"/></c:scaling><c:delete val="0"/>'
                 '<c:axPos val="%s"/>%s<c:numFmt formatCode="#,##0" sourceLinked="0"/><c:majorTickMark val="none"/>'
                 '<c:minorTickMark val="none"/><c:tickLblPos val="nextTo"/>%s<c:crossAx val="50010001"/>'
                 '<c:crosses val="%s"/><c:crossBetween val="between"/></c:valAx></c:plotArea>'
                 % ("b" if bar else "l", grid, axln, "max" if bar else "autoZero"))
        if len(self.series) > 1:
            o.append('<c:legend><c:legendPos val="b"/><c:overlay val="0"/></c:legend>')
        o.append('<c:plotVisOnly val="1"/><c:dispBlanksAs val="gap"/></c:chart><c:spPr><a:solidFill><a:srgbClr val="FFFFFF"/>'
                 '</a:solidFill><a:ln w="6350"><a:solidFill><a:srgbClr val="%s"/></a:solidFill></a:ln></c:spPr>'
                 '<c:txPr><a:bodyPr/><a:lstStyle/><a:p><a:pPr><a:defRPr sz="900"/></a:pPr><a:endParaRPr lang="ko-KR"/></a:p></c:txPr>'
                 '</c:chartSpace>' % LINE2)
        return "".join(o)


class Book:
    """xlsx 파일 하나. sheet() 로 시트를 열어 줄을 쓰고 close() 한 뒤 다음 시트를 연다(파일 안의 순서와 탭의 순서는 따로다)."""

    def __init__(self, fileobj, title="", subject="") -> None:
        self.zip = zipfile.ZipFile(fileobj, "w", zipfile.ZIP_DEFLATED)
        self.styles = _Styles()
        self.title, self.subject = title, subject
        self._sheets, self._drawings = [], []
        self._open = None

    def sheet(self, name, order, widths, **kw) -> _Sheet:
        assert self._open is None, "앞의 시트를 닫지 않았다"
        self._open = _Sheet(self, name, order, widths, **kw)
        return self._open

    def _put(self, name, text) -> None:
        self.zip.writestr(name, text.encode("utf-8"))

    def abort(self) -> None:
        """만들다 그만둔다 — 열린 시트와 zip 을 조용히 닫는다(쓰던 파일은 부르는 쪽이 버린다)."""
        for closer in ((self._open._fh.close if self._open is not None else None), self.zip.close):
            try:
                if closer is not None:
                    closer()
            except Exception:  # noqa: BLE001 — 이미 실패한 뒤의 정리
                pass
        self._open = None

    def close(self) -> None:
        assert self._open is None
        sheets = sorted(self._sheets)
        head = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        rels = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
        pkg = "http://schemas.openxmlformats.org/package/2006/relationships"
        ct = [head, '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
              '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
              '<Default Extension="xml" ContentType="application/xml"/>'
              '<Override PartName="/docProps/app.xml" ContentType="application/vnd.openxmlformats-officedocument.extended-properties+xml"/>'
              '<Override PartName="/docProps/core.xml" ContentType="application/vnd.openxmlformats-package.core-properties+xml"/>'
              '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
              '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>']
        ct += ['<Override PartName="/xl/worksheets/sheet%d.xml" ContentType="application/vnd.openxmlformats-officedocument.'
               'spreadsheetml.worksheet+xml"/>' % o for o, _, _, _ in sheets]
        nchart = 0
        for di, (order, charts) in enumerate(sorted(self._drawings), 1):
            dr = [head, '<xdr:wsDr xmlns:xdr="http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing" '
                  'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">']
            drel = [head, '<Relationships xmlns="%s">' % pkg]
            for k, (chart, c1, r1, c2, r2) in enumerate(charts, 1):
                nchart += 1
                self._put("xl/charts/chart%d.xml" % nchart, chart.xml())
                ct.append('<Override PartName="/xl/charts/chart%d.xml" ContentType="application/vnd.openxmlformats-officedocument.'
                          'drawingml.chart+xml"/>' % nchart)
                drel.append('<Relationship Id="rId%d" Type="%s/chart" Target="../charts/chart%d.xml"/>' % (k, rels, nchart))
                dr.append('<xdr:twoCellAnchor><xdr:from><xdr:col>%d</xdr:col><xdr:colOff>0</xdr:colOff><xdr:row>%d</xdr:row>'
                          '<xdr:rowOff>0</xdr:rowOff></xdr:from><xdr:to><xdr:col>%d</xdr:col><xdr:colOff>0</xdr:colOff>'
                          '<xdr:row>%d</xdr:row><xdr:rowOff>0</xdr:rowOff></xdr:to><xdr:graphicFrame macro=""><xdr:nvGraphicFramePr>'
                          '<xdr:cNvPr id="%d" name="Chart %d"/><xdr:cNvGraphicFramePr/></xdr:nvGraphicFramePr><xdr:xfrm>'
                          '<a:off x="0" y="0"/><a:ext cx="0" cy="0"/></xdr:xfrm><a:graphic><a:graphicData '
                          'uri="http://schemas.openxmlformats.org/drawingml/2006/chart"><c:chart '
                          'xmlns:c="http://schemas.openxmlformats.org/drawingml/2006/chart" xmlns:r="%s" r:id="rId%d"/>'
                          '</a:graphicData></a:graphic></xdr:graphicFrame><xdr:clientData/></xdr:twoCellAnchor>'
                          % (c1, r1, c2, r2, k + 1, k, rels, k))
            dr.append("</xdr:wsDr>")
            drel.append("</Relationships>")
            self._put("xl/drawings/drawing%d.xml" % di, "".join(dr))
            self._put("xl/drawings/_rels/drawing%d.xml.rels" % di, "".join(drel))
            self._put("xl/worksheets/_rels/sheet%d.xml.rels" % order,
                      head + '<Relationships xmlns="%s"><Relationship Id="rId1" Type="%s/drawing" '
                             'Target="../drawings/drawing%d.xml"/></Relationships>' % (pkg, rels, di))
            ct.append('<Override PartName="/xl/drawings/drawing%d.xml" ContentType="application/vnd.openxmlformats-officedocument.'
                      'drawing+xml"/>' % di)
        ct.append("</Types>")
        self._put("[Content_Types].xml", "".join(ct))
        self._put("_rels/.rels", head + '<Relationships xmlns="%s"><Relationship Id="rId1" Type="%s/officeDocument" '
                  'Target="xl/workbook.xml"/><Relationship Id="rId2" Type="http://schemas.openxmlformats.org/package/2006/'
                  'relationships/metadata/core-properties" Target="docProps/core.xml"/><Relationship Id="rId3" '
                  'Type="%s/extended-properties" Target="docProps/app.xml"/></Relationships>' % (pkg, rels, rels))
        wb = [head, '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="%s">'
              '<fileVersion appName="xl" lastEdited="4" lowestEdited="4" rupBuild="4505"/><workbookPr/>'
              '<bookViews><workbookView xWindow="240" yWindow="15" windowWidth="24000" windowHeight="13000"/></bookViews><sheets>' % rels]
        wrel = [head, '<Relationships xmlns="%s">' % pkg]
        names = []
        for i, (order, name, flt, titles) in enumerate(sheets):
            wb.append('<sheet name="%s" sheetId="%d" r:id="rId%d"/>' % (xml_attr(name), order, i + 1))
            wrel.append('<Relationship Id="rId%d" Type="%s/worksheet" Target="worksheets/sheet%d.xml"/>' % (i + 1, rels, order))
            q = "'%s'" % name.replace("'", "''")
            if flt:
                a, b = flt.split(":")
                names.append('<definedName name="_xlnm._FilterDatabase" localSheetId="%d" hidden="1">%s!$%s$%s:$%s$%s</definedName>'
                             % ((i, xml_text(q)) + re.match(r"([A-Z]+)(\d+)", a).groups() + re.match(r"([A-Z]+)(\d+)", b).groups()))
            if titles:
                names.append('<definedName name="_xlnm.Print_Titles" localSheetId="%d">%s!$%d:$%d</definedName>'
                             % (i, xml_text(q), titles[0], titles[1]))
        wb.append("</sheets>")
        if names:
            wb.append("<definedNames>%s</definedNames>" % "".join(names))
        wb.append('<calcPr calcId="124519" fullCalcOnLoad="1"/></workbook>')
        wrel.append('<Relationship Id="rId%d" Type="%s/styles" Target="styles.xml"/></Relationships>' % (len(sheets) + 1, rels))
        self._put("xl/workbook.xml", "".join(wb))
        self._put("xl/_rels/workbook.xml.rels", "".join(wrel))
        self._put("xl/styles.xml", self.styles.xml())
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        self._put("docProps/core.xml", head + '<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/'
                  'core-properties" xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:dcterms="http://purl.org/dc/terms/" '
                  'xmlns:dcmitype="http://purl.org/dc/dcmitype/" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">'
                  '<dc:title>%s</dc:title><dc:subject>%s</dc:subject><dc:creator>isilon_usage %s</dc:creator>'
                  '<cp:lastModifiedBy>isilon_usage %s</cp:lastModifiedBy><dcterms:created xsi:type="dcterms:W3CDTF">%s</dcterms:created>'
                  '<dcterms:modified xsi:type="dcterms:W3CDTF">%s</dcterms:modified></cp:coreProperties>'
                  % (xml_text(self.title), xml_text(self.subject), __version__, __version__, now, now))
        self._put("docProps/app.xml", head + '<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/'
                  'extended-properties" xmlns:vt="http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes">'
                  '<Application>isilon_usage</Application><DocSecurity>0</DocSecurity><ScaleCrop>false</ScaleCrop>'
                  '<HeadingPairs><vt:vector size="2" baseType="variant"><vt:variant><vt:lpstr>Worksheets</vt:lpstr></vt:variant>'
                  '<vt:variant><vt:i4>%d</vt:i4></vt:variant></vt:vector></HeadingPairs><TitlesOfParts>'
                  '<vt:vector size="%d" baseType="lpstr">%s</vt:vector></TitlesOfParts><LinksUpToDate>false</LinksUpToDate>'
                  '<SharedDoc>false</SharedDoc><HyperlinksChanged>false</HyperlinksChanged><AppVersion>12.0000</AppVersion></Properties>'
                  % (len(sheets), len(sheets), "".join("<vt:lpstr>%s</vt:lpstr>" % xml_text(n) for _, n, _, _ in sheets)))
        self.zip.close()


# ───────────────────────────── 보고서 ─────────────────────────────

class _Look:
    """보고서가 쓰는 서식들(번호)."""

    def __init__(self, st) -> None:
        g = st.get
        self.title = g(sz=18, bold=True)
        self.path = g(sz=11, bold=True, color=ACCENT)
        self.sub = g(color=MUTED)
        self.h2 = g(sz=12, bold=True, border="b", bcolor=LINE2)
        self.note = g(color=MUTED, wrap=True, v="top", indent=1)
        self.head = g(bold=True, fill=PANEL, border="tB", bcolor=LINE2, wrap=True)
        self.head_r = g(bold=True, fill=PANEL, border="tB", bcolor=LINE2, wrap=True, h="right")
        self.cell = g(border="b")
        self.wrap = g(border="b", wrap=True, v="top")
        self.muted = g(border="b", color=MUTED)
        self.muted_r = g(border="b", color=MUTED, h="right")
        self.dim = g(border="b", color="B4B2A7")
        self.bold = g(border="b", bold=True)
        self.mono = g(border="b", bold=True, color=TEXT)
        self.num = g(border="b", fmt="#,##0", h="right")
        self.zero = g(border="b", fmt="#,##0", h="right", color="B4B2A7")
        self.red = g(border="b", fmt="#,##0", h="right", color=DANGER, bold=True)
        self.amber = g(border="b", fmt="#,##0", h="right", color=WARN, bold=True)
        self.clay = g(border="b", fmt="#,##0", h="right", color=ACCENT, bold=True)
        self.pct = g(border="b", fmt="0.0%", h="right")
        self.when = g(border="b", fmt="yyyy-mm-dd hh:mm:ss", h="left")
        self.hour = g(border="b", fmt="yyyy-mm-dd hh:mm", h="left")
        self.tot = g(bold=True, fill=PANEL, border="tb", bcolor=LINE2)
        self.tot_n = g(bold=True, fill=PANEL, border="tb", bcolor=LINE2, fmt="#,##0", h="right")
        self.tot_p = g(bold=True, fill=PANEL, border="tb", bcolor=LINE2, fmt="0.0%", h="right")
        self.key = g(color=MUTED, border="b", v="top")
        self.val = g(border="b", wrap=True, v="top")
        self.kl = g(sz=9, color=MUTED, fill=PANEL, border="tlr", bcolor=LINE2, indent=1)
        self.kv = g(sz=20, bold=True, fill=PANEL, border="lr", bcolor=LINE2, fmt="#,##0", h="left", indent=1)
        self.kv_red = g(sz=20, bold=True, color=DANGER, fill=PANEL, border="lr", bcolor=LINE2, fmt="#,##0", h="left", indent=1)
        self.ks = g(sz=9, color=MUTED, fill=PANEL, border="lrb", bcolor=LINE2, wrap=True, v="top", indent=1)
        self.v = dict((k, g(bold=True, color=fg, fill=bg, border="b", h="center")) for k, (bg, fg) in VCOLOR.items())
        self.here = g(border="b", bold=True, fill="FBF3EC")
        self.here_n = g(border="b", bold=True, fill="FBF3EC", fmt="#,##0", h="right")
        self.here_t = g(border="b", bold=True, fill="FBF3EC", fmt="yyyy-mm-dd hh:mm:ss", h="left")

    def n(self, v, style=None) -> tuple:
        """수 칸 — 0 은 흐리게, 0 이 아니면 주어진 서식(없으면 보통)."""
        return (v, (style or self.num) if v else self.zero)


def _title(sh, lk, title, desc, ncols) -> None:
    sh.row([(title, lk.title)], height=30)
    sh.row([(desc, lk.sub)], height=18)


def _rel(root, path) -> str:
    """루트 아래의 경로를 루트 기준으로."""
    if path.startswith(root.rstrip("/") + "/"):
        return path[len(root.rstrip("/")) + 1:]
    return path


def build(runner, rid, fileobj, host=None) -> dict:
    """끝난 점검 rid 의 보고서를 fileobj(쓰기)에 xlsx 로 쓴다 → {"sheets", "files"(목록에 적은 파일 수)}.
    기록이 없으면 KeyError, 아직 도는 점검이면 ValueError, 다른 보고서를 만드는 중이라 기다리다 그만두면 Busy.
    한 번에 하나만 만든다(의심 20만 줄이면 10초쯤 프로세서를 쓴다 — 단추를 여러 번 눌러도 겹쳐 돌지 않게)."""
    res = runner.result(rid)
    if res is None:
        raise KeyError(rid)
    if res.get("state") not in ENDED:
        raise ValueError("점검이 끝난 뒤에 내보낼 수 있습니다.")
    if not _building.acquire(timeout=BUILD_WAIT):
        raise Busy("다른 보고서를 만드는 중입니다 — 잠시 뒤에 다시 해 보세요.")
    book = None
    try:
        book = Book(fileobj, title="내용 점검 보고서 — %s" % ff.safe_text(res.get("root") or ""),
                    subject="확장자가 말하는 형식과 실제 내용이 같은지")
        return _report(book, runner, rid, res, host)
    except BaseException:
        if book is not None:
            book.abort()
        raise
    finally:
        _building.release()


def _report(book, runner, rid, res, host) -> dict:
    root_raw = res.get("root") or ""
    root = ff.safe_text(root_raw)               # 목록의 경로와 같은 꼴로(UTF-8 이 아닌 이름이면 바꾼 글자)
    n = dict((k, int((res.get("n") or {}).get(k) or 0)) for k in cc.COLS)
    sus = int(res.get("suspect") or 0)
    rows = res.get("rows") or []
    sample = int(res.get("sample") or 0)
    lk = _Look(book.styles)

    def vname(v):
        return cc.VERDICT_NAMES.get(v, v) if v != "scr" else "암호문처럼 보임"

    # ── 의심 파일(목록을 한 번 읽으며 폴더·까닭별로도 모은다) ──
    folders, tops, reasons = {}, {}, {}
    vbytes = dict((v, 0) for v in cc.LIST_CAPS)
    listed = dict((v, 0) for v in cc.LIST_CAPS)
    FH = ["번호", "판정", "확장자", "종류", "까닭", "크기(바이트)", "크기", "수정한 때", "폴더(점검한 폴더 기준)", "파일 이름", "전체 경로"]
    FW = [8, 14, 12, 14, 52, 14, 11, 20, 44, 36, 100]

    def file_sheet(name, order, want, desc, collect):
        sh = book.sheet(name, order, FW, freeze=(3, 2), tab=DANGER if collect else MUTED)
        _title(sh, lk, name, desc, len(FH))
        sh.row([(h, lk.head_r if h in ("번호", "크기(바이트)", "크기") else lk.head) for h in FH], height=22)
        k = 0
        for r in runner._iter_list(rid):
            v = r.get("v")
            path = ff.safe_text(str(r.get("p", "")))
            size = r.get("s") if isinstance(r.get("s"), int) and r.get("s") >= 0 else None
            mt = r.get("m") if isinstance(r.get("m"), int) and r.get("m") > 0 else None
            d, _, nm = path.rpartition("/")
            if collect and v in listed:                               # 모으기는 첫 바퀴에서만(모든 판정)
                listed[v] += 1
                vbytes[v] += size or 0
                rel = _rel(root, path)
                top = _OTHER if rel.startswith("/") else (rel.split("/", 1)[0] if "/" in rel else _DIRECT)
                for key, agg in ((d or "/", folders), (top, tops)):
                    a = agg.get(key)
                    if a is None:
                        a = agg[key] = {"enc": 0, "mis": 0, "dmg": 0, "lock": 0, "unread": 0, "scr": 0, "b": 0, "lo": None, "hi": None}
                    a[v] += 1
                    if v in cc.SUSPECT:
                        a["b"] += size or 0
                        if mt:
                            a["lo"] = mt if a["lo"] is None else min(a["lo"], mt)
                            a["hi"] = mt if a["hi"] is None else max(a["hi"], mt)
                rk = (v, reason_key(r.get("w")))
                a = reasons.get(rk)
                if a is None:
                    if len(reasons) < 50000:
                        reasons[rk] = [1, size or 0, path]
                else:
                    a[0] += 1
                    a[1] += size or 0
            if v not in want or sh.r >= MAX_ROWS - 1:
                continue
            k += 1
            e = r.get("e") if isinstance(r.get("e"), str) else ""
            sh.row([(k, lk.num), (vname(v), lk.v.get(v, lk.cell)), (ext_label(e), lk.mono),
                    (findext.KIND_NAMES.get(findext.kind_of(e), ""), lk.muted), (str(r.get("w") or ""), lk.cell),
                    (size, lk.num), (human(size) if size is not None else "", lk.muted_r),
                    (excel_time(mt) if mt else None, lk.when), (_rel(root, d) if d != root.rstrip("/") else ".", lk.cell),
                    (nm, lk.bold), (path, lk.muted)])
        if not k:
            sh.row([("(없음)", lk.muted)])
        sh.autofilter(3, 0, sh.r, len(FH) - 1)
        sh.print_titles(1, 3)
        sh.close()
        return k

    cut = res.get("list_cut") or []
    cut_note = (" 목록에는 판정마다 정해진 수까지만 남습니다 — 이 점검은 %s 이(가) 그 수를 넘었습니다(수는 ‘확장자별’ 시트가 정확합니다)."
                % " · ".join(vname(v) for v in cut)) if cut else ""
    nsus = file_sheet("의심 파일", 4, cc.SUSPECT, "암호화 의심 · 내용 불일치 · 손상으로 판정한 파일. 시각은 이 서버의 시각입니다." + cut_note, True)
    noth = file_sheet("그 밖의 목록", 5, ("lock", "unread", "scr"),
                      "의심에 넣지 않고 따로 세는 것 — 암호 걸림 · 못 읽음 · 암호문처럼 보임(규칙이 없는 확장자)." + cut_note, False)

    # ── 확장자별 ──
    EH = ["확장자", "종류", "맞는 내용", "전체", "점검함", "암호화 의심", "내용 불일치", "손상", "의심 합계", "의심 비율",
          "암호 걸림", "못 읽음", "암호문처럼 보임", "빈 파일", "정상", "끝까지 못 봄"] + (["전체로 어림한 의심"] if sample else [])
    sh = book.sheet("확장자별", 2, [22, 16, 30] + [12] * (len(EH) - 3), freeze=(4, 1), tab=ACCENT)   # 합계 줄 + 머리줄까지 고정
    _title(sh, lk, "확장자별", "의심 = 암호화 의심 + 내용 불일치 + 손상. 의심 비율 = 의심 ÷ 점검함. 의심이 많은 확장자부터."
           + (" 표본 점검이라 ‘전체로 어림한 의심’은 의심 비율 × 전체입니다." if sample else ""), len(EH))
    tot = [("합계", lk.tot), ("확장자 {:,}종".format(len(rows)), lk.tot), ("", lk.tot), (n["seen"], lk.tot_n), (n["checked"], lk.tot_n),
           (n["enc"], lk.tot_n), (n["mis"], lk.tot_n), (n["dmg"], lk.tot_n), (sus, lk.tot_n),
           ((float(sus) / n["checked"]) if n["checked"] else 0.0, lk.tot_p), (n["lock"], lk.tot_n), (n["unread"], lk.tot_n),
           (n["scr"], lk.tot_n), (n["empty"], lk.tot_n), (n["ok"], lk.tot_n), (n["part"], lk.tot_n)]
    if sample:
        tot.append((sum(int(round(x["rate"] * x["seen"])) for x in rows), lk.tot_n))
    sh.row(tot, height=20)                              # 합계는 머리줄 위에 — 거르기·정렬에 섞이지 않는다
    sh.row([(h, lk.head if i < 3 else lk.head_r) for i, h in enumerate(EH)], height=34)
    ext_first = sh.r + 1
    for x in rows:
        line = [(ext_label(x["ext"]), lk.mono), (findext.KIND_NAMES.get(x.get("kind"), ""), lk.muted),
                (" · ".join(x["rule"]) if x.get("rule") else "규칙 없음", lk.muted if x.get("rule") else lk.dim),
                lk.n(x["seen"]), lk.n(x["checked"]), lk.n(x["enc"], lk.red), lk.n(x["mis"], lk.amber), lk.n(x["dmg"], lk.clay),
                lk.n(x["suspect"], lk.red), (float(x["rate"]) if x["checked"] else None, lk.pct), lk.n(x["lock"]), lk.n(x["unread"]),
                lk.n(x["scr"]), lk.n(x["empty"]), lk.n(x["ok"]), lk.n(x["part"])]
        if sample:
            line.append(lk.n(int(round(x["rate"] * x["seen"])), lk.red))
        sh.row(line)
    ext_last = sh.r
    if not rows:
        sh.row([("(점검한 파일이 없습니다)", lk.muted)])
    sh.autofilter(4, 0, max(sh.r, 5), len(EH) - 1)
    sh.databar(ext_first, 9, ext_last)
    sh.print_titles(1, 4)
    top_ext = [x for x in rows if x["suspect"]][:CHART_EXTS]
    ext_refs = None
    if top_ext:
        a, b = ext_first, ext_first + len(top_ext) - 1
        ext_refs = ((sh.ref(a, 0, b), [ext_label(x["ext"]) for x in top_ext]),
                    [("암호화 의심", sh.ref(a, 5, b), [x["enc"] for x in top_ext], DANGER),
                     ("내용 불일치", sh.ref(a, 6, b), [x["mis"] for x in top_ext], "C99A3A"),
                     ("손상", sh.ref(a, 7, b), [x["dmg"] for x in top_ext], CLAY)])
    sh.close()

    # ── 종류별 ──
    kinds = {}
    for x in rows:
        k = kinds.setdefault(x.get("kind"), {"exts": 0, "seen": 0, "checked": 0, "enc": 0, "mis": 0, "dmg": 0, "lock": 0,
                                             "unread": 0, "scr": 0, "empty": 0, "ok": 0})
        k["exts"] += 1
        for c in ("seen", "checked", "enc", "mis", "dmg", "lock", "unread", "scr", "empty", "ok"):
            k[c] += x[c]
    KH = ["종류", "확장자 종류", "전체", "점검함", "암호화 의심", "내용 불일치", "손상", "의심 합계", "의심 비율", "암호 걸림", "못 읽음",
          "암호문처럼 보임", "빈 파일", "정상"]
    sh = book.sheet("종류별", 3, [22] + [12] * (len(KH) - 1), freeze=(3, 1), tab=ACCENT)
    _title(sh, lk, "종류별", "확장자를 종류로 묶은 합(‘찾은 파일’의 확장자별 보기와 같은 종류 표).", len(KH))
    sh.row([(h, lk.head if i < 1 else lk.head_r) for i, h in enumerate(KH)], height=34)
    first = sh.r + 1
    for key in sorted(kinds, key=lambda q: (-(kinds[q]["enc"] + kinds[q]["mis"] + kinds[q]["dmg"]), -kinds[q]["checked"], str(q))):
        k = kinds[key]
        s = k["enc"] + k["mis"] + k["dmg"]
        sh.row([(findext.KIND_NAMES.get(key, str(key)), lk.bold), lk.n(k["exts"]), lk.n(k["seen"]), lk.n(k["checked"]),
                lk.n(k["enc"], lk.red), lk.n(k["mis"], lk.amber), lk.n(k["dmg"], lk.clay), lk.n(s, lk.red),
                ((float(s) / k["checked"]) if k["checked"] else None, lk.pct), lk.n(k["lock"]), lk.n(k["unread"]), lk.n(k["scr"]),
                lk.n(k["empty"]), lk.n(k["ok"])])
    sh.autofilter(3, 0, max(sh.r, 4), len(KH) - 1)
    sh.databar(first, 8, sh.r)
    sh.close()

    # ── 폴더별 · 상위 폴더별 ──
    known = dict((p, f) for p, _c, f in (res.get("folders") or []) if f is not None)
    DH = ["폴더(점검한 폴더 기준)", "의심", "암호화 의심", "내용 불일치", "손상", "암호 걸림", "못 읽음", "암호문처럼 보임",
          "의심 파일 크기 합", "가장 이른 수정", "가장 늦은 수정", "폴더의 파일", "의심 비율", "전체 경로"]

    def folder_sheet(name, order, agg, desc, with_files):
        sh = book.sheet(name, order, [48, 10, 12, 12, 10, 11, 10, 14, 16, 20, 20, 12, 10, 90], freeze=(3, 1), tab=CLAY)
        _title(sh, lk, name, desc, len(DH))
        sh.row([(h, lk.head if h in (DH[0], DH[-1]) else lk.head_r) for h in DH], height=34)
        first = sh.r + 1
        order_ = sorted(agg, key=lambda p: (-(agg[p]["enc"] + agg[p]["mis"] + agg[p]["dmg"]), -(agg[p]["lock"] + agg[p]["unread"]
                                                                                              + agg[p]["scr"]), _TOP_NAMES.get(p, p)))
        for p in order_[:FOLDER_ROWS]:
            a = agg[p]
            s = a["enc"] + a["mis"] + a["dmg"]
            files = known.get(p) if with_files else None
            full = p if with_files else (root if p in _TOP_NAMES else os.path.join(root, p))
            short = (_rel(root, p) if p != root.rstrip("/") else ".") if with_files else _TOP_NAMES.get(p, p)
            sh.row([(short, lk.bold), lk.n(s, lk.red), lk.n(a["enc"], lk.red), lk.n(a["mis"], lk.amber), lk.n(a["dmg"], lk.clay),
                    lk.n(a["lock"]), lk.n(a["unread"]), lk.n(a["scr"]), (human(a["b"]) if s else "", lk.muted_r),
                    (excel_time(a["lo"]) if a["lo"] else None, lk.when), (excel_time(a["hi"]) if a["hi"] else None, lk.when),
                    (files, lk.num), ((float(s) / files) if (files and not sample) else None, lk.pct), (full, lk.muted)])
        if not agg:
            sh.row([("(없음)", lk.muted)])
        sh.autofilter(3, 0, max(sh.r, 4), len(DH) - 1)
        sh.databar(first, 1, sh.r)
        sh.print_titles(1, 3)
        sh.close()

    folder_sheet("폴더별", 6, folders, "목록에 남은 파일을 폴더로 묶은 것(의심이 많은 순, {:,}곳까지). ‘폴더의 파일’은 의심이 가장 많은 "
                 "{:,}곳만 셉니다.".format(FOLDER_ROWS, cc.TOP_FOLDERS) + cut_note, True)
    folder_sheet("상위 폴더별", 7, tops, "점검한 폴더 바로 아래의 폴더로 묶은 것 — 어느 쪽에 몰려 있는지 봅니다." + cut_note, False)

    # ── 까닭별 ──
    sh = book.sheet("까닭별", 8, [16, 70, 10, 16, 90], freeze=(3, 0), tab=CLAY)
    _title(sh, lk, "까닭별", "같은 까닭끼리 묶은 수 — 파일마다 다른 수(엔트로피 · 항목 번호)는 # 로 묶었습니다." + cut_note, 5)
    sh.row([("판정", lk.head), ("까닭", lk.head), ("수", lk.head_r), ("크기 합", lk.head_r), ("예(처음 나온 파일)", lk.head)], height=22)
    first = sh.r + 1
    for (v, why), (cnt, size, path) in sorted(reasons.items(), key=lambda kv: (-kv[1][0], kv[0]))[:REASON_ROWS]:
        sh.row([(vname(v), lk.v.get(v, lk.cell)), (why, lk.cell), (cnt, lk.num), (human(size), lk.muted_r), (path, lk.muted)])
    if not reasons:
        sh.row([("(없음)", lk.muted)])
    sh.autofilter(3, 0, max(sh.r, 4), 4)
    sh.databar(first, 2, sh.r)
    sh.close()

    # ── 수정 시각 ──
    hours, days, odd_hours = [], {}, 0
    for h, c in (res.get("hours") or []):
        try:
            lt = time.localtime(h * 3600)
            datetime.date(lt[0], lt[1], lt[2])
        except (OverflowError, ValueError, OSError, TypeError):       # 터무니없는 수정 시각(아주 먼 앞날 등) — 따로 센다
            odd_hours += int(c) if isinstance(c, int) else 0
            continue
        hours.append((h, int(c)))
        days[(lt[0], lt[1], lt[2])] = days.get((lt[0], lt[1], lt[2]), 0) + int(c)
    dkeys = sorted(days)
    win = []                                    # 그림에 넣을 날들 — 의심이 가장 많은 날의 앞뒤, 달력의 날을 빠짐없이
    if dkeys:
        peak = datetime.date(*max(dkeys, key=lambda k: (days[k], k)))
        lo, hi = datetime.date(*dkeys[0]), datetime.date(*dkeys[-1])
        start = max(lo, min(peak - datetime.timedelta(days=CHART_DAYS // 2), hi - datetime.timedelta(days=CHART_DAYS - 1)))
        for i in range(CHART_DAYS):
            day = start + datetime.timedelta(days=i)
            if day > hi:
                break
            win.append(day)
    sh = book.sheet("수정 시각", 9, [22, 12, 4, 16, 12, 4, 16, 12, 4, 12, 12, 12, 12, 12, 12, 12], freeze=(3, 0), tab=CLAY)
    _title(sh, lk, "의심 파일이 마지막으로 바뀐 때", "의심 파일의 수정 시각을 시간·날짜로 모은 수(이 서버의 시각). 짧은 시간에 한꺼번에 "
           "바뀌었으면 사람이 한 일이 아닐 가능성이 큽니다. 셋째 표는 의심이 가장 많은 날의 앞뒤를 빈 날까지 적은 것(그림의 값)."
           + (" 나타낼 수 없는 수정 시각의 파일 {:,}개는 뺐습니다.".format(odd_hours) if odd_hours else ""), 8)
    sh.row([("시간(그 시각부터 한 시간)", lk.head), ("의심 파일", lk.head_r), None, ("날짜(의심이 있는 날)", lk.head),
            ("의심 파일", lk.head_r), None, ("가장 많은 날의 앞뒤", lk.head), ("의심 파일", lk.head_r)], height=34)
    first = sh.r + 1
    for i in range(max(len(hours), len(dkeys), len(win), 1)):
        line = [None] * 8
        if i < len(hours):
            line[0], line[1] = (excel_time(hours[i][0] * 3600), lk.hour), (hours[i][1], lk.num)
        if i < len(dkeys):
            line[3] = ("%04d-%02d-%02d" % dkeys[i], lk.cell)
            line[4] = (days[dkeys[i]], lk.num)
        if i < len(win):
            k = (win[i].year, win[i].month, win[i].day)
            line[6] = (win[i].isoformat(), lk.cell)
            line[7] = lk.n(days.get(k, 0))
        if not hours and not dkeys:
            line[0] = ("(의심 파일이 없습니다)", lk.muted)
        sh.row(line)
    sh.databar(first, 1, first + len(hours) - 1)
    sh.databar(first, 4, first + len(dkeys) - 1)
    day_refs = None
    if win:
        vals = [days.get((x.year, x.month, x.day), 0) for x in win]
        day_refs = ((sh.ref(first, 6, first + len(win) - 1), [x.isoformat() for x in win]),
                    [("의심 파일", sh.ref(first, 7, first + len(win) - 1), vals, CLAY)])
        sh.chart(Chart("col", "의심이 가장 많은 날의 앞뒤(수정한 날)", day_refs[0], day_refs[1]), 9, 3, 16, 22)
    sh.close()

    # ── 점검 기록 ──
    runs = [r for r in runner.runs(root=root_raw, limit=cc.KEEP_RUNS)]
    RH = ["점검한 때", "끝난 때", "걸린 시간", "상태", "방식", "본 파일", "점검함", "의심", "지난번보다", "암호 걸림", "못 읽음",
          "암호문처럼 보임", "많이 늘어난 확장자", "기록 번호"]
    sh = book.sheet("점검 기록", 10, [20, 20, 14, 12, 26, 12, 12, 10, 12, 10, 10, 14, 46, 24], freeze=(3, 1), tab=MUTED)
    _title(sh, lk, "점검 기록", "이 폴더를 점검한 기록(최신순). ‘지난번보다’는 그 앞의 다 끝난 점검과 견준 의심 수의 차입니다 — 방식이 "
           "다르면 * 를 붙였습니다. 굵은 줄이 이 보고서의 점검입니다.", len(RH))
    sh.row([(h, lk.head_r if h in ("본 파일", "점검함", "의심", "지난번보다", "암호 걸림", "못 읽음", "암호문처럼 보임") else lk.head)
            for h in RH], height=34)
    for r in runs:
        d = r.get("diff") or {}
        me = r.get("id") == rid
        c, cn, ct = (lk.here, lk.here_n, lk.here_t) if me else (lk.cell, lk.num, lk.when)
        delta = "" if not d else ("처음" if d.get("first") else "%+d%s" % (d.get("delta") or 0, "" if d.get("same") else " *"))
        up = " · ".join("%s +%s" % (ext_label(e), "{:,}".format(k)) for e, k in (d.get("up") or []))
        sh.row([(excel_time(r.get("started")), ct), (excel_time(r.get("ended")) if r.get("ended") else None, ct),
                (dur_text(r.get("secs")), c), (STATE_NAMES.get(r.get("state"), r.get("state") or ""), c), (how_text(r), c),
                (r.get("seen") or 0, cn), (r.get("checked") or 0, cn), (r.get("suspect") or 0, cn), (delta, c),
                (r.get("lock") or 0, cn), (r.get("unread") or 0, cn), (r.get("scr") or 0, cn), (up, c), (r.get("id"), c)])
    sh.autofilter(3, 0, max(sh.r, 4), len(RH) - 1)
    sh.close()

    # ── 판정 규칙 ──
    sh = book.sheet("판정 규칙", 11, [26, 16, 90], tab=MUTED)
    _title(sh, lk, "판정 규칙과 한계", "이 보고서의 판정이 무엇을 보고 내린 것인지.", 3)
    sh.row([("판정", lk.head), ("의심에 넣나", lk.head), ("뜻", lk.head)], height=22)
    for v in cc.VERDICTS:
        sh.row([(vname(v), lk.v.get(v, lk.cell)), ("예" if v in cc.SUSPECT else ("—" if v == "ok" else "아니오(따로 셈)"), lk.cell),
                (VERDICT_MEANING[v], lk.wrap)])
    sh.skip()
    sh.row([("깊이", lk.head), ("", lk.head), ("무엇을 읽는가", lk.head)], height=22)
    for d, txt in ((cc.QUICK, "파일마다 앞 4KB 한 번 — 형식 표지와 ‘글이어야 할 파일이 글인지’"),
                   (cc.SPREAD, "글 파일은 앞·가운데·끝 세 군데, 압축·문서는 목차와 끝 표지(zip 목차 · tar 머리 블록 · 7z 머리 · xz·png·pdf 끝 표지)"),
                   (cc.DEEP, "위에 더해 gz·bz2·xz·zip 을 끝까지 풀어 검사합 확인. zstd·lz4·7z 는 그 명령이 서버에 있을 때만")):
        sh.row([(cc.DEPTH_NAMES[d], lk.bold), ("이 점검" if res.get("depth") == d else "", lk.muted), (txt, lk.wrap)])
    sh.skip()
    sh.row([("맞는 내용(형식)", lk.head), ("근거", lk.head), ("확장자", lk.head)], height=22)
    for r in cc.rules_table():
        sh.row([(r["name"], lk.bold), ("실물 확인" if r["real"] else "형식 문서", lk.cell if r["real"] else lk.muted),
                (" ".join(r["exts"]), lk.wrap)])
    sh.row([("판단하지 않음", lk.bold), ("", lk.cell), ("원래 암호문·압축인 확장자: " + " ".join(sorted(cc.NOJUDGE)), lk.wrap)])
    sh.skip()
    sh.row([("한계", lk.head), ("", lk.head), ("", lk.head)], height=22)
    for t in ("‘의심’은 확장자가 말하는 형식과 내용이 다르다는 뜻이며 감염의 확정이 아닙니다. 사람이 이름만 바꾼 파일도 내용 불일치로 나옵니다.",
              "글로 바꾼 암호문(base64 등)과, 표지는 그대로 두고 뒤쪽만 바꾼 이진 파일은 잡지 못합니다.",
              "이름은 .log 이지만 원래 이진인 파일(오라클 리두 로그 · 카프카 세그먼트 등)은 손상으로 나옵니다.",
              "옛 오피스(doc·xls)·한글(hwp) 문서 자체의 암호는 알아내지 못합니다. rar 는 표지만 봅니다.",
              "표본 점검의 의심 수는 고른 파일 안에서 센 값입니다."):
        r = sh.row([("·", lk.muted), None, (t, lk.wrap)])
        sh.merge(r, 0, r, 1)
    sh.close()

    # ── 요약(맨 앞 탭 — 다른 시트의 칸을 가리키는 그림이 있어 마지막에 쓴다) ──
    W = 8
    sh = book.sheet("요약", 1, [19] * W + [3] + [11] * 9, tab=ACCENT, grid=False)
    r = sh.row([("내용 점검 보고서", lk.title)], height=34)
    sh.merge(r, 0, r, W - 1)
    r = sh.row([(root, lk.path)], height=20)
    sh.merge(r, 0, r, W - 1)
    d = res.get("diff") or {}
    r = sh.row([("%s 시작 · %s · %s · %s" % (ff.when_text(res.get("started")), dur_text(res.get("secs")), how_text(res),
                                           STATE_NAMES.get(res.get("state"), res.get("state"))), lk.sub)], height=18)
    sh.merge(r, 0, r, W - 1)
    g = book.styles.get
    if not n["checked"]:
        line, st = "점검한 파일이 없습니다.", g(sz=12, bold=True, color=MUTED)
    elif sus:
        line = "의심 파일 {:,}개 — 점검한 {:,}개의 {:.2f}%".format(sus, n["checked"], 100.0 * sus / n["checked"])
        if d and not d.get("first") and d.get("delta") is not None:
            line += " · 지난번보다 {:+,}".format(int(d["delta"]))
        st = g(sz=12, bold=True, color=DANGER)
    else:
        line, st = "의심 파일이 없습니다 — 점검한 {:,}개 모두 확장자와 내용이 맞습니다(암호 걸림·못 읽음은 아래에 따로).".format(n["checked"]), \
            g(sz=12, bold=True, color=OK)
    r = sh.row([(line, st)], height=24)
    sh.merge(r, 0, r, W - 1)
    kp = [("점검함", n["checked"], "본 파일 {:,}개 가운데".format(n["seen"]), False),
          ("의심", sus, "점검한 것의 %.2f%%" % (100.0 * sus / n["checked"]) if n["checked"] else "", True),
          ("암호화 의심", n["enc"], "표지가 없고 암호문처럼 보임", True), ("내용 불일치", n["mis"], "다른 형식의 표지", True),
          ("손상", n["dmg"], "글이 아님 · 못 풂 · 잘림", True), ("암호 걸림", n["lock"], "의심에 넣지 않음", False),
          ("못 읽음", n["unread"], "권한 · 읽기 오류", False), ("암호문처럼 보임", n["scr"], "규칙 없는 확장자 — 의심에 넣지 않음", False)]
    sh.row([(k[0], lk.kl) for k in kp], height=20)
    sh.row([(k[1], lk.kv_red if (k[3] and k[1]) else lk.kv) for k in kp], height=34)
    sh.row([(k[2], lk.ks) for k in kp], height=30)
    sh.skip()

    def h2(text):
        r = sh.row([(text, lk.h2)] + [("", lk.h2)] * (W - 1), height=24)
        sh.merge(r, 0, r, W - 1)

    def kv(key, val, style=None):
        r = sh.row([(key, lk.key), (val, style or lk.val)] + [("", lk.val)] * (W - 2))
        sh.merge(r, 1, r, W - 1)

    h2("판정별")
    sh.row([("판정", lk.head), ("수", lk.head_r), ("점검한 것 가운데", lk.head_r), ("목록에 있는 수", lk.head_r), ("크기 합(목록 기준)", lk.head_r),
            ("  뜻", lk.head), ("", lk.head), ("", lk.head)], height=22)
    for v in ("enc", "mis", "dmg", "lock", "unread", "scr", "empty", "ok"):
        r = sh.row([(vname(v), lk.v.get(v, lk.cell)), lk.n(n[v]), ((float(n[v]) / n["checked"]) if n["checked"] else None, lk.pct),
                    (listed.get(v), lk.num) if v in listed else ("", lk.cell),
                    (human(vbytes[v]) if v in vbytes and listed[v] else "", lk.muted_r), (VERDICT_MEANING[v], lk.note), ("", lk.cell),
                    ("", lk.cell)], height=30)
        sh.merge(r, 5, r, W - 1)
    sh.skip()
    h2("지난번과 견주기")
    if d.get("first"):
        kv("지난 점검", "이 폴더의 첫 점검입니다(다 끝난 앞 점검이 없음).")
    elif d:
        prev = runner.raw(d.get("prev")) if d.get("prev") else None
        kv("지난 점검", "%s · %s%s" % (ff.when_text((prev or {}).get("started")), how_text(prev or {}),
                                    "" if d.get("same") else " — 방식이 달라 그대로 견주기 어렵습니다"))
        kv("의심 수", "{:,} → {:,} ({:+,})".format(sus - int(d.get("delta") or 0), sus, int(d.get("delta") or 0)),
           book.styles.get(border="b", bold=True, color=DANGER if (d.get("delta") or 0) > 0 else TEXT))
        kv("많이 늘어난 확장자", " · ".join("%s +%s" % (ext_label(e), "{:,}".format(k)) for e, k in (d.get("up") or [])) or "없음")
    sh.skip()
    h2("점검 방식")
    kv("깊이", cc.DEPTH_NAMES.get(res.get("depth"), res.get("depth") or ""))
    kv("얼마나 많이", "확장자마다 {:,}개(먼저 이름만 훑어 센 파일 {:,}개)".format(sample, int(res.get("est") or 0)) if sample else "전부")
    kv("끝까지 풀 압축의 크기 상한", human(res.get("cap")) if res.get("cap") else "상한 없음")
    kv("동시 작업 수 · 속도 상한", "%s개 · %s" % (res.get("workers"), ("1초에 {:,}개까지".format(int(res["rate"])) if res.get("rate") else "제한 없음")))
    kv("볼 종류", " · ".join(findext.KIND_NAMES.get(k, k) for k in res["kinds"]) if res.get("kinds") is not None else "전부")
    kv("규칙이 없는 확장자", "내용을 봄(암호문처럼 보이는지만)" if res.get("unknown", True) else "내용을 보지 않음")
    kv("이 서버에 있는 검사 명령", " · ".join(res.get("tools") or []) or "없음(zstd·lz4·7z 는 표지와 구조만)")
    kv("건너뛴 폴더의 규칙", " · ".join(str(x) for x in (res.get("exclude") or [])) or "없음")
    kv("서버 · 프로그램", "%s · isilon_usage %s · 기록 번호 %s" % (host or socket.gethostname(), __version__, rid))
    kv("보고서를 만든 때", ff.when_text(time.time()) + " (이 서버의 시각)")
    sh.skip()
    h2("훑은 것")
    w = res.get("walk") or {}
    kv("본 파일 · 폴더", "파일 {:,}개 · 폴더 {:,}개".format(n["seen"], int(w.get("dirs") or 0)), lk.val)
    kv("건너뛴 폴더", "제외 규칙 {:,}개 · 다른 파일 시스템 {:,}개 · 열지 못함 {:,}개".format(
        int(w.get("excluded") or 0), int(w.get("other_fs") or 0), int(w.get("dir_err") or 0)))
    kv("빈 파일", "{:,}개".format(n["empty"]))
    kv("끝까지는 보지 못함", "{:,}개 — 크기 상한을 넘었거나 검사 명령이 없어 표지·구조만 본 것(정상에 들어 있음)".format(n["part"]))
    notes = []
    if res.get("state") != "done":
        notes.append("끝까지 돌지 않은 점검입니다(%s) — 수는 그때까지의 값입니다." % STATE_NAMES.get(res.get("state"), res.get("state")))
    if res.get("err"):
        notes.append("오류: %s" % res["err"])
    if sample:
        notes.append("표본 점검입니다 — 의심 수는 고른 파일 안에서 센 값이고, 전체로는 의심 비율에 전체 수를 곱해 어림합니다.")
    if cut:
        notes.append(cut_note.strip())
    if res.get("list_err"):
        notes.append("목록을 적다가 오류가 나서 일부만 남았습니다: %s" % res["list_err"])
    if res.get("bugs"):
        notes.append("점검 중 뜻밖의 오류 {:,}건(그 파일은 못 읽음으로 셈): {}".format(len(res["bugs"]), res["bugs"][0]))
    if odd_hours:
        notes.append("수정 시각을 나타낼 수 없는 의심 파일 {:,}개는 ‘수정 시각’ 시트에서 뺐습니다.".format(odd_hours))
    if (sus + n["lock"] + n["unread"] + n["scr"]) and not (nsus + noth):
        notes.append("이 점검의 파일 목록이 남아 있지 않아(적지 못했거나 지워짐) 목록·폴더별·까닭별 시트가 비어 있습니다 — 수는 정확합니다.")
    if res.get("folders_cut"):
        notes.append("의심 파일이 있는 폴더가 너무 많아 ‘폴더의 파일’은 일부만 셌습니다.")
    notes.append("‘의심’은 확장자가 말하는 형식과 내용이 다르다는 뜻이며 감염의 확정이 아닙니다. 판정의 뜻과 한계는 ‘판정 규칙’ 시트에 있습니다.")
    sh.skip()
    h2("알아 둘 것")
    for t in notes:
        r = sh.row([(t, lk.note)] + [("", lk.note)] * (W - 1), height=18 * (1 + len(t) // 95))
        sh.merge(r, 0, r, W - 1)
    sh.skip()
    h2("시트")
    for nm, what in (("확장자별", "확장자마다 전체 · 점검함 · 판정별 수와 의심 비율({:,}종)".format(len(rows))), ("종류별", "문서 · 압축 · 이미지 같은 종류로 묶은 합"),
                     ("의심 파일", "암호화 의심 · 내용 불일치 · 손상 파일 {:,}개 — 까닭 · 크기 · 수정한 때 · 경로".format(nsus)),
                     ("그 밖의 목록", "암호 걸림 · 못 읽음 · 암호문처럼 보임 {:,}개".format(noth)),
                     ("폴더별 · 상위 폴더별", "어느 폴더에 몰려 있는지({:,}곳)".format(len(folders))), ("까닭별", "같은 까닭끼리 묶은 수({:,}가지)".format(len(reasons))),
                     ("수정 시각", "의심 파일이 바뀐 시간·날짜"), ("점검 기록", "이 폴더의 지난 점검 {:,}번".format(len(runs))),
                     ("판정 규칙", "판정의 뜻 · 형식별 확장자 · 한계")):
        kv(nm, what)
    if ext_refs:
        sh.chart(Chart("bar", "의심이 많은 확장자", ext_refs[0], ext_refs[1], stacked=True), W + 1, 4, W + 10, 26)
    if day_refs:
        sh.chart(Chart("col", "의심이 가장 많은 날의 앞뒤(수정한 날)", day_refs[0], day_refs[1]), W + 1, 27, W + 10, 46)
    sh.close()
    book.close()
    return {"sheets": len(book._sheets), "files": nsus + noth}


def file_name(rid) -> str:
    return "content_check_%s.xlsx" % rid


def save_report(runner, rid, base, host=None, keep=SAVE_KEEP, min_free=0) -> dict:
    """끝난 점검의 보고서를 서버의 폴더에 저장한다(2.16.0) → {"path", "bytes"}. base: 내보내기 폴더 — 그 아래 content_check/ 에 둔다.
    ‘찾은 목록을 서버에 저장’과 같은 방식: 임시 이름(.part)으로 쓰고 디스크에 내린 뒤 제 이름으로 바꾼다(제 이름의 파일은 늘
    끝까지 쓴 파일이다) · 빈 곳이 하한 아래면 쓰지 않는다. 오래된 보고서는 keep 개만 남긴다."""
    raw = runner.raw(rid)                       # 먼저 안다 — 틀린 번호·없는 기록·도는 점검이면 폴더도 임시 파일도 만들지 않는다
    if raw is None:
        raise KeyError(rid)
    if raw.get("state") not in ENDED:
        raise ValueError("점검이 끝난 뒤에 내보낼 수 있습니다.")
    folder = os.path.join(base, SAVE_SUB)
    os.makedirs(folder, exist_ok=True)
    why = findsave.low_space_why(findsave.free_bytes(folder), min_free)
    if why:
        raise OSError(errno.ENOSPC, why)
    path = os.path.join(folder, file_name(rid))
    part = path + findsave.PART_EXT
    if os.path.lexists(part):                   # 쓰다가 죽은 흔적(같은 점검의 것) — 치우고 새로 쓴다(링크면 링크만 지운다)
        os.remove(part)
    # 새 파일로만 연다(이미 있는 것 · 심볼릭 링크를 따라가 다른 파일을 덮어쓰지 않는다 — ‘서버에 저장’과 같다)
    fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0), 0o666)
    try:
        with os.fdopen(fd, "wb") as fh:
            build(runner, rid, fh, host=host)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(part, path)
    finally:
        try:
            os.remove(part)
        except OSError:
            pass
    size = os.path.getsize(path)
    _tidy_saved(folder, keep, os.path.basename(path))
    return {"path": path, "bytes": size}


def _tidy_saved(folder, keep, mine="") -> None:
    """저장 폴더 정리 — 이 프로그램이 만든 이름의 보고서만 새것부터 keep 개 남긴다(이름에 만든 때가 들어 있어 이름 순이 시간 순이다).
    방금 쓴 것(mine)은 지우지 않는다(시계가 뒤로 갔거나 다른 서버의 파일이 섞여 이름이 더 ‘새것’인 파일이 많아도).
    쓰다 만 임시 파일(.part)은 하루가 지난 것만 지운다. 보통 파일만 지운다 — 다른 이름의 파일 · 폴더 · 심볼릭 링크는 건드리지 않고,
    하나를 못 지워도 나머지는 계속한다."""
    try:
        names = os.listdir(folder)
    except OSError:
        return

    def plain(f):
        p = os.path.join(folder, f)
        return os.path.isfile(p) and not os.path.islink(p)
    old = sorted((f for f in names if _SAVED_RE.match(f) and f != mine and plain(f)), reverse=True)
    old = old[max(0, int(keep) - (1 if mine else 0)):]
    now = time.time()
    for f in names:
        if f.endswith(findsave.PART_EXT) and _SAVED_RE.match(f[:-len(findsave.PART_EXT)]) and plain(f):
            try:
                if now - os.lstat(os.path.join(folder, f)).st_mtime > 86400:
                    old.append(f)
            except OSError:
                pass
    for f in old:
        try:
            os.remove(os.path.join(folder, f))
        except OSError:
            pass


def open_report(runner, rid, tmp_dir=None, host=None):
    """보고서를 임시 파일에 다 만든 뒤 그 파일(처음부터 읽는 자리)을 준다 — 닫으면 사라진다.
    만들다 난 오류(KeyError: 기록 없음 · ValueError: 아직 도는 점검 · OSError: 쓸 곳 없음)는 여기서 난다."""
    fh = tempfile.TemporaryFile(dir=tmp_dir if (tmp_dir and os.path.isdir(tmp_dir)) else None)
    try:
        build(runner, rid, fh, host=host)
        fh.flush()
        fh.seek(0)
    except BaseException:
        fh.close()
        raise
    return fh


def size_of(fh) -> int:
    """open_report 가 준 파일의 크기(내려받기의 Content-Length)."""
    return os.fstat(fh.fileno()).st_size


def chunks(fh, size=262144):
    """open_report 가 준 파일을 조각으로 — 다 보내면(또는 받는 쪽이 끊으면) 닫는다."""
    try:
        while True:
            b = fh.read(size)
            if not b:
                return
            yield b
    finally:
        fh.close()
