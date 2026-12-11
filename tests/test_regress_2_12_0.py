#!/usr/bin/env python3
"""2.12.0 회귀 — 찾을 때 특정 파일 제외 + 찾은 파일을 확장자 종류별로 보기
(사용자 요청: "시간을 지정해서 검색할때 특정 파일은 제외하고 검색하는 기능 추가 /
 시간별로 검색한 파일의 확장자를 종류별로 구분해서 보는 기능 추가").

A 조건 정리 — 제외할 이름은 적었을 때만 조건에 남는다(예전 조건과 같은 모양), 거절 사유, 한 줄 설명, 다시 정리해도 같다
B 이름 견주기 — 제외는 이름 전체 · 대소문자 구분 없이, 찾을 이름·기간과 함께, 제외가 없으면 예전과 같다
C 확장자 판정 — 마지막 점 뒤 · 소문자로 묶음 · 숫자뿐인 꼬리 · 확장자로 볼 수 없는 꼬리
D 끝에서 끝(pscan) — 제외가 목록·수·용량에 지켜지고, 머리줄·장부의 확장자별 합이 직접 센 값과 같다(목록 없이도),
   건너뛴 폴더는 확장자별 합에서도 빠지고, 종류 수 상한을 넘어도 머리줄의 합과 단위의 합이 같다, 재개는 처음 조건의 제외
E 확장자별 합 읽기(findext) — 경로 전체·단위·단위 안쪽·이름 하나, 정렬·상한·종류별 합, 장부를 기억해 둘 때 확장자별 합은
   빼 둔다, 예전 목록은 뒤에서 한 번 세어 곁 파일에 남기고 다시 세지 않는다(조각이 바뀌면 다시), 끊긴 줄·깨진 조각·
   목록 없이 센 예전 스캔 · 시간 상한
E2 독립 리뷰에서 나온 것 — 압축이 깨진 조각 하나가 세기 전체를 멈추지 않는다(그 조각만 '읽지 못함'), 잠깐의 읽기 오류는 0 으로
   적어 두지 않고 다시 센다, 없는 조각 때문에 요청마다 세는 작업을 다시 돌리지 않는다, 읽는 사이에 장부가 바뀌어도 낡은 답을
   새 장부의 것으로 기억하지 않는다, 목록을 지우기 전에 세던 작업을 멈춘다(빈 폴더가 남지 않는다), 빈 곳이 모자라면 쓰지 않는다,
   장부를 읽을 때 확장자별 합은 풀지 않는다, 손댄 합(엉뚱한 글·끝없는 줄)은 받지 않는다
F 서버 — 조건 받기(거절 사유 포함)·요약·확장자별 API·알림 문장·스크립트 머리말, 종료하면 세던 작업이 멈춘다
G 포탈 — 엣지가 보낸 제외할 이름은 글자 목록일 때만
H 화면·문서·버전
직접 실행: python3 tests/test_regress_2_12_0.py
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
import zlib

HERE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "isilon_usage")
REPO = os.path.dirname(HERE)
sys.path.insert(0, REPO)

from isilon_usage import pscan, server as SV, portal as P, manager as MG, db as DB  # noqa: E402
from isilon_usage import findfiles as FF, findext as FX  # noqa: E402
from isilon_usage import __version__  # noqa: E402

PERIOD = {"basis": "m", "start": 1}             # 1970년 이후 — 모든 파일이 기간 안


def _read(name, base=HERE):
    with open(os.path.join(base, name), encoding="utf-8") as f:
        return f.read()


EXTS = ["log", "LOG", "tmp", "TMP", "Bak", "dat", "tar.gz", "001", "2026-12-01", "", "jpg", "JPG",
        "verylongextension1", "c++", "한글", "b c"]


def _tree(root):
    """a~d 아래 세 깊이에 여러 확장자 — {경로: 크기}. 스캔 경로 바로 아래에도 파일을 둔다."""
    files = {}
    k = 0
    for top in ("a", "b", "c", "d"):
        for sub in ("x", "y/z", "y/w/q"):
            dd = "%s/%s/%s" % (root, top, sub)
            os.makedirs(dd)
            for i in range(48):
                e = EXTS[(i + k) % len(EXTS)]
                nm = "f%03d" % i + (("." + e) if e else "")
                size = 10 + (i * 7 + k) % 300
                with open(dd + "/" + nm, "w") as fh:
                    fh.write("x" * size)
                files[dd + "/" + nm] = size
            k += 5
    for nm in ("root1.log", "root2.dat", ".hidden", "noext", "Thumbs.db"):
        with open(root + "/" + nm, "w") as fh:
            fh.write("r" * 7)
        files[root + "/" + nm] = 7
    return files


def _brute(files, scope, drop=None, keep=None):
    """직접 센 확장자별 합 — {확장자: [수, 바이트]}, [수, 바이트]."""
    acc, n, b = {}, 0, 0
    base = scope.rstrip("/") + "/"
    for p, size in files.items():
        nm = os.path.basename(p)
        if not p.startswith(base) or (drop and drop(nm)) or (keep and not keep(nm)):
            continue
        a = acc.setdefault(FF.ext_of(nm), [0, 0])
        a[0] += 1
        a[1] += size
        n += 1
        b += size
    return acc, [n, b]


def _rows(r):
    return {x["ext"]: [x["n"], x["b"]] for x in r["rows"]}


def _scan(root, fdir, raw, **kw):
    sp, err = FF.normalize_spec(raw)
    assert sp and not err, err
    return sp, pscan.parallel_scan(root, processes=2, size_mode="apparent", find={"spec": sp, "dir": fdir}, **kw)


def _strip_y(fdir):
    """목록을 2.12.0 이전 모양으로 — 장부·머리줄의 확장자별 합을 지운다."""
    lines = [json.loads(x) for x in open(os.path.join(fdir, FF.MANIFEST), encoding="ascii")]
    with open(os.path.join(fdir, FF.MANIFEST), "w", encoding="ascii") as fh:
        for e in lines:
            e.pop("y", None)
            fh.write(json.dumps(e) + "\n")
    for nm in os.listdir(fdir):
        if nm.endswith(FF.PART_EXT):
            out = []
            with gzip.open(os.path.join(fdir, nm), "rb") as g:
                for raw in g.read().split(b"\n"):
                    if raw[:1] == b"{":
                        h = json.loads(raw.decode("ascii"))
                        h.pop("y", None)
                        raw = json.dumps(h).encode("ascii")
                    out.append(raw)
            with gzip.open(os.path.join(fdir, nm), "wb") as g:
                g.write(b"\n".join(out))


def _swap_blocks(fdir, unit):
    """단위 unit 의 조각에서 폴더 묶음(머리줄 + 그 항목 줄)의 순서를 뒤집는다 → 뒤집은 뒤의 폴더 순서.
    스캔이 폴더를 만나는 순서는 파일시스템이 내준 순서라 장비마다 다르다 — 순서에 기대는 답을 두 순서로 다 본다."""
    ent = [json.loads(x) for x in open(os.path.join(fdir, FF.MANIFEST), encoding="ascii")]
    part = os.path.join(fdir, [e["f"] for e in ent if e["p"] == unit][0])
    with gzip.open(part, "rb") as g:
        lines = [x for x in g.read().split(b"\n") if x]
    blocks = []
    for ln in lines:
        if ln[:1] == b"{":
            blocks.append([ln])
        else:
            blocks[-1].append(ln)
    assert len(blocks) == 2, len(blocks)
    blocks.reverse()
    with gzip.open(part, "wb") as g:
        g.write(b"\n".join(x for blk in blocks for x in blk) + b"\n")
    return [json.loads(blk[0].decode("ascii"))["d"] for blk in blocks]


# ---------------------------------------------------------------- A
def check_a_spec() -> None:
    sp, err = FF.normalize_spec({"patterns": ["*.dat"]})
    assert not err and "exclude" not in sp and FF.exclude_of(sp) == [], sp          # 적지 않으면 예전과 같은 모양
    for v in (None, "", [], "  \n \n"):
        sp, err = FF.normalize_spec({"patterns": ["*.dat"], "exclude": v})
        assert not err and "exclude" not in sp, (v, sp, err)
    sp, err = FF.normalize_spec({"period": PERIOD, "exclude": " *.log \n*.tmp\n\n*.log\nThumbs.db"})
    assert not err and sp["patterns"] == ["*"] and sp["exclude"] == ["*.log", "*.tmp", "Thumbs.db"], (sp, err)
    assert FF.normalize_spec(sp) == (sp, None)                                        # 정리한 것을 다시 정리해도 같다
    assert FF.period_only(sp) and FF.bulk_root_why(sp) == FF.BULK_ROOT_WHY            # 제외가 있어도 '기간만'이다(전체 지우기 막음)
    assert FF.spec_text(sp).endswith("이후에 수정된 · 제외할 이름 3개"), FF.spec_text(sp)
    sp2, _ = FF.normalize_spec({"patterns": ["a", "b"], "exclude": ["x"], "list": False})
    assert FF.spec_text(sp2) == "이름 2개 · 제외할 이름 1개 · 목록 없이 수·용량만", FF.spec_text(sp2)
    for raw, why in (({"patterns": ["*.dat"], "exclude": ["a/b"]}, "/ 를 쓸 수 없습니다"),
                     ({"patterns": ["*.dat"], "exclude": ["*"]}, "모든 파일을 제외"),
                     ({"patterns": ["*.dat"], "exclude": ["**"]}, "모든 파일을 제외"),
                     ({"patterns": ["*.dat"], "exclude": ["*?*"]}, "모든 파일을 제외"),
                     ({"patterns": ["*.dat"], "exclude": 5}, "올바르지 않습니다"),
                     ({"patterns": ["*.dat"], "exclude": ["a", 3]}, "올바르지 않습니다"),
                     ({"patterns": ["*.dat"], "exclude": ["x" * 256]}, "너무 깁니다"),
                     ({"patterns": ["*.dat"], "exclude": ["e%d" % i for i in range(FF.MAX_EXCLUDES + 1)]}, "64개까지"),
                     ({"patterns": [], "exclude": ["*.log"]}, "제외할 이름만으로는"),
                     ({"exclude": "*.log"}, "제외할 이름만으로는")):
        sp, err = FF.normalize_spec(raw)
        assert sp is None and err and why in err, (raw, err)
    sp, err = FF.normalize_spec({"patterns": ["*.dat"], "exclude": ["e%d" % i for i in range(FF.MAX_EXCLUDES)] + ["e0"]})
    assert not err and len(sp["exclude"]) == FF.MAX_EXCLUDES                          # 같은 줄은 하나로 — 꼭 64개는 된다
    sp, err = FF.normalize_spec({"patterns": ["*.dat"], "exclude": ["*.log", "*.LOG", "a.b", "*.Log", "A.B"]})
    assert not err and sp["exclude"] == ["*.log", "a.b"], sp                          # 대소문자만 다른 줄은 같은 줄(견줄 때 구분하지 않으므로)
    sp, err = FF.normalize_spec({"patterns": ["*.dat"], "exclude": ["???"]})          # ? 만으로 된 이름은 된다(세 글자 이름)
    assert not err and sp["exclude"] == ["???"]
    # 저장돼 있던 조건의 깨진 값은 '제외 없음'으로 읽는다
    for bad in (None, "x", 5, {"a": 1}):
        assert FF.exclude_of({"patterns": ["a"], "exclude": bad}) == [], bad
    assert FF.exclude_of({"exclude": ["a", 5, "", None, "b"]}) == ["a", "b"]
    assert FF.exclude_of("x") == [] and FF.exclude_of(None) == []
    print("A 조건 정리: 적었을 때만 조건에 남음 · 거절 사유 10가지 · 한 줄 설명 · 다시 정리해도 같음 · 깨진 값 OK")


# ---------------------------------------------------------------- B
def check_b_matcher() -> None:
    def m(raw):
        sp, err = FF.normalize_spec(raw)
        assert not err, err
        return FF.compile_matcher(sp)
    names = ["a.log", "a.LOG", "b.txt", "core", "core.1", "Thumbs.db", "THUMBS.DB", ".log", "x.tmp", "log", "a.logx"]
    for case in (True, False):                                                       # 대소문자 구분은 찾을 이름에만 쓴다
        f = m({"period": PERIOD, "case": case, "exclude": ["*.log", "core", "thumbs.db"]})
        assert [f(x) for x in names] == [-1, -1, 0, -1, 0, -1, -1, -1, 0, 0, 0], (case, [f(x) for x in names])
    f = m({"patterns": ["*.dat", "report*"], "exclude": ["report_old*", "*.bak.dat"]})
    assert [f(x) for x in ["a.dat", "a.bak.dat", "A.BAK.DAT", "report1", "report_OLD1", "zzz", "REPORT1"]] \
        == [0, -1, -1, 1, -1, -1, -1]                                                # 찾을 이름은 대소문자를 구분(기본)
    f = m({"patterns": ["rep"], "mode": "contains", "exclude": ["rep"]})              # 제외는 언제나 이름 전체
    assert [f(x) for x in ["rep", "REP", "report", "a_rep_b"]] == [-1, -1, 0, 0]
    f = m({"patterns": ["*.dat"], "exclude": ["f?le*", "*_a*b*.dat"]})                # 와일드카드 여러 모양
    assert [f(x) for x in ["file1.dat", "FiLe.dat", "fle.dat", "x_a1b2.dat", "x_b1a2.dat"]] == [-1, -1, 0, -1, 0]
    # 제외가 없으면 예전 함수 그대로(견주는 길이 달라지지 않는다) · 캐시는 제외가 다르면 따로
    sp0, _ = FF.normalize_spec({"patterns": ["*.dat"]})
    sp1, _ = FF.normalize_spec({"patterns": ["*.dat"], "exclude": ["a.dat"]})
    sp2, _ = FF.normalize_spec({"patterns": ["*.dat"], "exclude": ["b.dat"]})
    f0, f1, f2 = FF.cached_matcher(sp0), FF.cached_matcher(sp1), FF.cached_matcher(sp2)
    assert f0 is FF.cached_matcher(sp0) and f1 is not f0 and f2 is not f1
    assert [f0("a.dat"), f1("a.dat"), f2("a.dat"), f1("b.dat"), f2("b.dat")] == [0, -1, 0, 0, -1]
    p0, _ = FF.normalize_spec({"period": PERIOD})
    assert FF.compile_matcher(p0)("무엇이든") == 0
    print("B 이름 견주기: 이름 전체 · 대소문자 구분 없이 · 찾을 이름/기간과 함께 · 제외가 없으면 그대로 · 캐시 OK")


# ---------------------------------------------------------------- C
def check_c_ext() -> None:
    want = {"a.txt": "txt", "A.TXT": "txt", ".bashrc": "", "noext": "", "a.": "", "a.tar.gz": "gz", "x.001": "#",
            "x.2026-12-01": "#", "x.1": "#", "x.verylongextension": "", "x.abcdefghijkl": "abcdefghijkl",
            "x.abcdefghijklm": "", "x.b c": "", "x.c++": "c++", "x.한글": "한글", "x.7z": "7z", "x.gz~": "gz~",
            "x.(1)": "", "..": "", "a..b": "b", "x.*": "", "x.#": "", "x.mp3": "mp3", "x.\udc80a": "", "": "", ".": ""}
    for nm, e in want.items():
        assert FF.ext_of(nm) == e, (nm, FF.ext_of(nm), e)
    assert FF.ext_of("a.txt") == "txt"                                               # 기억해 둔 값으로도 같다
    # 스캔이 적는 확장자는 언제나 '적을 수 있는 모양'이다(읽는 쪽이 그 모양만 받는다) — 소문자로 바꾸면 글자 수가 달라지는 글자 포함
    for nm in list(want) + ["x.\u0130", "x.\u0130b", "x.\u00c0B", "x.\u01c5", "x.\u2167"]:
        assert FF.ext_ok(FF.ext_of(nm)), (nm, FF.ext_of(nm))
    assert FF.ext_of("x.\u0130") == "" and FF.ext_of("x.\u00c0B") == "\u00e0b"
    # 손댄 합 — 엉뚱한 글(태그·빈칸·대문자·긴 글) · 틀린 값 · 끝없는 줄은 받지 않는다
    bad = [[0, "<b>", 1, 1], [0, "a b", 1, 1], [0, "LOG", 1, 1], [0, "x" * 13, 1, 1], [0, "log", 0, 1], [0, "log", 1, -1],
           [-1, "log", 1, 1], [FF.MAX_PATTERNS, "log", 1, 1], [0, "log", True, 1], [0, 5, 1, 1], "x", [0, "log", 1]]
    assert FF.ext_rows(bad + [[0, "log", 2, 3], [1, "", 1, 0], [0, "#", 1, 1], [0, "*", 4, 4]]) \
        == [(0, "log", 2, 3), (1, "", 1, 0), (0, "#", 1, 1), (0, "*", 4, 4)]
    assert len(FF.ext_rows([[0, "log", 1, 1]] * 100000)) == FF.EXT_ROWS_MAX and FF.ext_rows("x") == [] and FF.ext_rows(None) == []
    assert FX.pattern_of("<b>") is None and FX.pattern_of("a b") is None and FX.pattern_of("LOG") is None
    assert FF.EXT_NONE == "" and FF.EXT_NUM == "#" and FF.EXT_REST == "*"             # 이름에서 나올 수 없는 값
    for i in range(9000):                                                            # 제각각인 꼬리가 쏟아져도 기억은 상한까지
        FF.ext_of("f.q%d" % i)
    assert len(FF._EXT_MEMO) <= 8192, len(FF._EXT_MEMO)
    # 종류 표 — 한 확장자는 한 종류에만, 모두 소문자, 여러 뜻으로 쓰이는 것은 넣지 않는다
    seen = {}
    for k, _nm, exts in FX.KINDS:
        for e in exts.split():
            assert e not in seen and e == e.lower() and FF.ext_of("f." + e) == e, (e, k, seen.get(e))
            seen[e] = k
    for amb in ("ts", "bin", "obj", "key", "raw", "out"):
        assert FX.kind_of(amb) == FX.K_ETC, amb
    assert [FX.kind_of(x) for x in ("pdf", "log", "jpg", "zip", "tmp", "", "#", "*", "zzz")] \
        == ["doc", "text", "image", "archive", "temp", FX.K_NONE, FX.K_NUM, FX.K_ETC, FX.K_ETC]
    assert set(FX.KIND_ORDER) == set(FX.KIND_NAMES) and len(FX.KIND_ORDER) == len(set(FX.KIND_ORDER))
    assert [FX.pattern_of(x) for x in ("log", "", "#", "*", "c++")] == ["*.log", None, None, None, "*.c++"]
    assert FX.label("log") == ".log" and "없음" in FX.label("") and "숫자" in FX.label("#") and "그 밖" in FX.label("*")
    # 고른 확장자를 '제외할 이름'·'찾을 이름'에 넣으면 그 확장자가 정말 맞는다
    for e in ("log", "c++", "한글", "gz~", "7z"):
        sp, err = FF.normalize_spec({"period": PERIOD, "exclude": [FX.pattern_of(e)]})
        assert not err and FF.compile_matcher(sp)("File." + e.upper()) == -1, e
    print("C 확장자 판정: %d가지 이름 · 기억 상한 · 종류 표(%d개 확장자, 겹침 없음) · 표의 줄 → 이름 패턴 OK" % (len(want), len(seen)))


# ---------------------------------------------------------------- D
def _heads(fdir, f):
    """조각의 머리줄들 → (확장자별 합 {(이름 번호, 확장자): [수, 바이트]}, 항목 줄 수)."""
    hs, items = {}, 0
    with gzip.open(os.path.join(fdir, f), "rb") as g:
        for raw in g:
            if raw[:1] == b"{":
                h = json.loads(raw.decode("ascii"))
                assert sum(r[2] for r in h["y"]) == sum(c[1] for c in h["c"]), h      # 묶음마다: 확장자별 합 = 이름별 합
                assert sum(r[3] for r in h["y"]) == sum(c[2] for c in h["c"]), h
                for pi, x, n, b in h["y"]:
                    a = hs.setdefault((pi, x), [0, 0])
                    a[0] += n
                    a[1] += b
            elif raw.strip():
                items += 1
    return hs, items


def check_d_end_to_end() -> None:
    d = tempfile.mkdtemp(prefix="iu2120d_")
    try:
        root = d + "/nas"
        files = _tree(root)

        def drop(nm):
            return nm.lower().endswith((".tmp", ".bak")) or nm.lower() in ("noext", "thumbs.db")
        ex = "*.tmp\n*.bak\nnoext\nTHUMBS.DB"
        for nolist in (False, True):
            fdir = d + ("/count" if nolist else "/list")
            raw = {"period": PERIOD, "exclude": ex}
            if nolist:
                raw["list"] = False
            sp, res = _scan(root, fdir, raw)
            f = res["find"]
            acc, tot = _brute(files, root, drop)
            assert f["total"] == tot[0] and f["bytes"] == tot[1] and f["exclude"] == sp["exclude"], (f["total"], tot)
            assert FF.read_spec(fdir)["exclude"] == sp["exclude"] and FF.read_summary(fdir)["exclude"] == sp["exclude"]
            man = [json.loads(x) for x in open(os.path.join(fdir, FF.MANIFEST), encoding="ascii")]
            allx, items = {}, 0
            for e in man:
                assert sum(e["n"]) == 0 or e.get("y"), e                             # 찾은 것이 있는 단위에는 합이 적혀 있다
                hs, k = _heads(fdir, e["f"])
                items += k
                assert sorted([a[0], a[1], b[0], b[1]] for a, b in hs.items()) == e["y"], e["u"]   # 머리줄의 합 = 장부의 합
                assert sum(r[2] for r in e["y"]) == sum(e["n"]) and sum(r[3] for r in e["y"]) == sum(e["b"])
                for pi, x, n, b in e["y"]:
                    a = allx.setdefault(x, [0, 0])
                    a[0] += n
                    a[1] += b
            assert allx == acc, (allx, acc)                                          # 장부의 합 = 직접 센 값
            assert items == (0 if nolist else tot[0]), (items, tot)
            if not nolist:
                names = [r[3] for r in FF.iter_found(fdir, root)]
                assert len(names) == tot[0] and not any(drop(x) for x in names)      # 목록에 제외한 이름이 없다
            for scope in (root, root + "/a", root + "/b/y", root + "/c/y/w", root + "/d/x"):
                acc, tot = _brute(files, scope, drop)
                r = FX.rollup(fdir, scope)
                assert _rows(r) == acc and r["total"] == tot and r["counted"] == tot, (nolist, scope, r)
                assert not r["partial"] and r["building"] is None and r["old"] is False and r["error"] is None
        # 제외가 없을 때와 견준다 — 뺀 만큼만 줄었다
        _sp, res = _scan(root, d + "/all", {"period": PERIOD})
        acc_all, tot_all = _brute(files, root)
        assert res["find"]["total"] == tot_all[0] == len(files) and res["find"]["exclude"] == []
        assert tot_all[0] - _brute(files, root, drop)[1][0] == sum(1 for p in files if drop(os.path.basename(p)))
        # 이름 + 제외: 이름에 맞은 것 가운데서만 뺀다
        _sp, res = _scan(root, d + "/names", {"patterns": ["*.log", "f00*"], "case": False, "exclude": ["f001.*", "*.JPG"]})
        want = [0, 0]
        for p in files:
            nm = os.path.basename(p).lower()
            if nm.startswith("f001.") or nm.endswith(".jpg"):
                continue
            if nm.endswith(".log"):
                want[0] += 1
            elif nm.startswith("f00"):
                want[1] += 1
        assert res["find"]["n"] == want and min(want) > 0, (res["find"]["n"], want)
        r0, r1 = FX.rollup(d + "/names", root, 0), FX.rollup(d + "/names", root, 1)
        assert _rows(r0) == {"log": [want[0], r0["total"][1]]} and r0["total"][0] == want[0], r0
        assert r1["total"][0] == want[1] and "jpg" not in _rows(r1) and "log" not in _rows(r1), r1

        # ---- 단위 쓰기: 건너뛴 폴더는 확장자별 합에서도 빠진다 · 종류 수 상한을 넘어도 머리줄의 합 = 단위의 합
        wdir = d + "/unit"
        os.makedirs(wdir)
        usp = {"patterns": ["*"], "case": True, "mode": "exact", "period": dict(PERIOD, end=None), "dir": wdir, "min_free": 0}

        def it(nm, size):
            return (nm, size, 1700000000, 0, 0, 0o100644, -1)
        w = FF.UnitWriter(usp, "u1", "/nas/u")
        w.add(None, "/nas/u/keep", [it("a.log", 10), it("b.log", 5), it("c.dat", 1)])
        blk = w.add(None, "/nas/u/skip", [it("d.log", 100), it("e.zip", 7)])
        blk = w.add(blk, "/nas/u/skip", [it("f.zip", 3)])
        assert w.x == {(0, "log"): [3, 115], (0, "dat"): [1, 1], (0, "zip"): [2, 10]}, w.x
        w.cancel(blk)
        w.cancel(blk)                                                               # 두 번 버려도 한 번만 뺀다
        assert w.x == {(0, "log"): [2, 15], (0, "dat"): [1, 1]} and w.n == [3], (w.x, w.n)
        r = w.close()
        assert r["y"] == [[0, "dat", 1, 1], [0, "log", 2, 15]] and r["n"] == [3], r
        os.replace(os.path.join(wdir, r["file"]), os.path.join(wdir, "u1" + FF.PART_EXT))
        hs, k = _heads(wdir, "u1" + FF.PART_EXT)
        assert k == 3 and sorted([a[0], a[1], b[0], b[1]] for a, b in hs.items()) == r["y"]   # 건너뛴 묶음은 걸러졌다
        o_dir, o_unit = FF.EXT_DIR_MAX, FF.EXT_UNIT_MAX
        FF.EXT_DIR_MAX, FF.EXT_UNIT_MAX = 5, 8
        try:
            w = FF.UnitWriter(usp, "u2", "/nas/u")
            for di in range(6):
                w.add(None, "/nas/u/d%d" % di, [it("f%d.e%d" % (i, (i * (di + 1)) % 23), 1 + i) for i in range(60)])
            r = w.close()
            keys = [x[1] for x in r["y"]]
            assert len(keys) <= FF.EXT_UNIT_MAX + 1 and FF.EXT_REST in keys, keys     # 종류 수는 상한 + '나머지' 하나
            assert sum(x[2] for x in r["y"]) == 360 == r["n"][0] and sum(x[3] for x in r["y"]) == r["b"][0]
            os.replace(os.path.join(wdir, r["file"]), os.path.join(wdir, "u2" + FF.PART_EXT))
            hs, k = _heads(wdir, "u2" + FF.PART_EXT)
            assert k == 360 and sorted([a[0], a[1], b[0], b[1]] for a, b in hs.items()) == r["y"]
            with gzip.open(os.path.join(wdir, "u2" + FF.PART_EXT), "rb") as g:
                assert all(len(json.loads(x)["y"]) <= FF.EXT_DIR_MAX + 1 for x in g if x[:1] == b"{")
        finally:
            FF.EXT_DIR_MAX, FF.EXT_UNIT_MAX = o_dir, o_unit

        # ---- 재개는 처음 조건의 제외를 쓴다(다른 조건으로 이어 가도)
        c = FF.Collector({"patterns": ["*"], "period": PERIOD, "exclude": ["*.new"]}, d + "/list")
        assert c.start(resumed_done=set())
        assert FF.exclude_of(c.spec) == ["*.tmp", "*.bak", "noext", "THUMBS.DB"] and c.worker_spec()["exclude"] == c.spec["exclude"]
        c.finish(False)
        # 장부를 기억해 둘 때 확장자별 합은 빼 둔다(줄 번호만)
        ents = FF.read_manifest(d + "/all")
        assert ents and all("y" not in e and isinstance(e["yi"], int) for e in ents), ents[:1]
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("D 끝에서 끝: 제외가 목록·수에 지켜짐 · 머리줄 합 = 장부 합 = 직접 센 값(목록 없이도) · 건너뛴 폴더 · 종류 수 상한 · 재개 OK")


# ---------------------------------------------------------------- E
def check_e_rollup() -> None:
    d = tempfile.mkdtemp(prefix="iu2120e_")
    try:
        root = d + "/nas"
        files = _tree(root)
        fdir = d + "/found"
        _sp, res = _scan(root, fdir, {"period": PERIOD})
        scopes = (root, root + "/a", root + "/b/y", root + "/c/y/w", root + "/d/x", root + "/a/x/")

        def same(tag, fd, **kw):
            for scope in scopes:
                acc, tot = _brute(files, scope.rstrip("/"))
                r = FX.rollup(fd, scope.rstrip("/"), **kw)
                assert _rows(r) == acc and r["total"] == tot == r["counted"], (tag, scope, _rows(r), acc)
                assert sum(k["n"] for k in r["kinds"]) == tot[0] and sum(k["b"] for k in r["kinds"]) == tot[1]
                assert sum(k["exts"] for k in r["kinds"]) == len(acc)
        same("새 목록", fdir)
        r = FX.rollup(fdir, root)
        assert [x["n"] for x in r["rows"]] == sorted((x["n"] for x in r["rows"]), reverse=True) and r["sort"] == "n"
        rb = FX.rollup(fdir, root, None, "b")
        assert [x["b"] for x in rb["rows"]] == sorted((x["b"] for x in rb["rows"]), reverse=True) and rb["sort"] == "b"
        assert _rows(rb) == _rows(r) and FX.rollup(fdir, root, None, "zzz")["sort"] == "n"
        row = {x["ext"]: x for x in r["rows"]}
        assert row["log"]["label"] == ".log" and row["log"]["kind"] == "text" and row["log"]["pattern"] == "*.log"
        assert row[""]["pattern"] is None and row["#"]["pattern"] is None and row["#"]["kind"] == FX.K_NUM
        assert [k["kind"] for k in r["kinds"]] == [k for k in FX.KIND_ORDER if k in {x["kind"] for x in r["rows"]}]
        assert FX.rollup(fdir, root + "/nowhere")["total"] == [0, 0] and FX.rollup(fdir, root, 7)["total"] == [0, 0]
        o_max = FX.ROWS_MAX                                                           # 화면에 싣는 종류 수 상한
        FX.ROWS_MAX = 3
        try:
            FX._CACHE.clear()
            r3 = FX.rollup(fdir, root)
            assert len(r3["rows"]) == 3 and r3["rest"][2] == len(row) - 3
            assert r3["rest"][0] == r["total"][0] - sum(x["n"] for x in r3["rows"])
            assert sum(k["n"] for k in r3["kinds"]) == r["total"][0]                  # 종류별 합은 전부를 센다
        finally:
            FX.ROWS_MAX = o_max
            FX._CACHE.clear()
        assert not os.path.exists(os.path.join(fdir, FX.SIDE))                        # 새 목록은 곁 파일을 만들지 않는다

        # ---- 예전 목록(확장자별 합이 적혀 있지 않다)
        old = d + "/old"
        shutil.copytree(fdir, old)
        _strip_y(old)
        r0 = FX.rollup(old, root, build=False)
        assert r0["counted"] == [0, 0] and r0["total"][0] == len(files) and r0["old"] and r0["rows"] == [], r0
        counted = []
        o_cp = FX.count_part

        def spy(path, *a, **k):
            counted.append(os.path.basename(path))
            return o_cp(path, *a, **k)
        FX.count_part = spy
        try:
            same("예전 목록", old)
            parts = sorted(x for x in os.listdir(old) if x.endswith(FF.PART_EXT))
            assert sorted(counted) == parts, (counted, parts)                         # 조각마다 한 번씩만 셌다
            side = [json.loads(x) for x in open(os.path.join(old, FX.SIDE), encoding="ascii")]
            assert sorted(x["f"] for x in side) == parts and FF.is_ours(FX.SIDE)
            del counted[:]
            FX._CACHE.clear()
            same("예전 목록(다시)", old)
            assert counted == [], counted                                             # 다시 세지 않는다
            r = FX.rollup(old, root)
            assert r["old"] is True and r["building"] is None and not r["partial"]
            # 조각이 바뀌면(재개로 다시 훑음) 그 조각만 다시 센다
            p0 = os.path.join(old, parts[0])
            data = gzip.open(p0, "rb").read()
            time.sleep(0.01)
            with gzip.open(p0, "wb") as g:
                g.write(data)
            os.utime(p0, (time.time() + 5, time.time() + 5))
            FX._CACHE.clear()
            same("조각이 바뀜", old)
            assert counted == [parts[0]], counted
            # 쓰다 끊긴 마지막 줄 — 다음 줄이 거기에 붙지 않는다
            with open(os.path.join(old, FX.SIDE), "ab") as fh:
                fh.write(b'{"f": "u9.jsonl.gz", "g": [1, 2], "y": [[0, "lo')
            FX._side_append(old, {"f": "zz" + FF.PART_EXT, "g": [0, 0], "y": []})
            tail = open(os.path.join(old, FX.SIDE), "rb").read().split(b"\n")
            assert json.loads(tail[-2].decode())["f"] == "zz" + FF.PART_EXT and tail[-1] == b""
            del counted[:]
            FX._CACHE.clear()
            same("끊긴 줄 뒤", old)
            assert counted == []
            # 단위 안쪽 폴더는 요청 안에서 센다(곁 파일은 단위 전체의 합뿐) — 시간 상한을 넘으면 '일부만'
            inner = root + "/b/y/w"                                                   # 단위(/b/y)의 안쪽 폴더
            FX._CACHE.clear()
            rp = FX.rollup(old, inner, budget=0.0)
            FX._CACHE.clear()
            rf = FX.rollup(old, inner)                                                # 시간이 넉넉하면 다 센다(항목 줄을 읽어)
            acc_i, tot_i = _brute(files, inner)
            assert _rows(rf) == acc_i and rf["total"] == tot_i and rf["old"] is True and not rf["partial"], rf
            # 상한에 걸린 답은 조각 안에서 **먼저 적힌 폴더**에 달렸다(스캔이 폴더를 만난 순서 = 파일시스템이 내준 순서 —
            # 장비마다 다르다: CI 에서 여기가 깨졌다). 두 순서를 다 만들어 본다: 안쪽 폴더의 묶음이 먼저면 머리줄의 수(48)까지,
            # 다른 폴더가 먼저면 0 — 어느 쪽이든 '일부만'이고, 항목 줄은 읽지 못했으니 센 것은 0 이다
            swp = d + "/old_swapped"
            shutil.copytree(old, swp)
            order = _swap_blocks(swp, root + "/b/y")
            assert sorted(order) == ["w/q", "z"], order
            FX._CACHE.clear()
            rq = FX.rollup(swp, inner, budget=0.0)
            for r in (rp, rq):
                assert r["partial"] is True and r["counted"] == [0, 0], r
            assert sorted((rp["total"][0], rq["total"][0])) == [0, tot_i[0]] and tot_i[0] == 48, (rp, rq)
            first = rq if order[0] == "w/q" else rp                                   # 안쪽 폴더의 묶음이 먼저인 쪽
            assert first["total"] == tot_i and first["old"] is True, first
            FX._CACHE.clear()
            rq2 = FX.rollup(swp, inner)                                               # 순서가 바뀌어도 다 세면 같은 값
            assert _rows(rq2) == acc_i and rq2["total"] == tot_i and not rq2["partial"], rq2
            FX._CACHE.clear()
            rn = FX.rollup(fdir, inner, budget=0.0)                                   # 새 목록도 상한을 지킨다
            assert rn["partial"] is True
            # 깨진 조각 — '세지 못함'으로 적어 두고 요청마다 다시 세려 들지 않는다. 나머지는 그대로 센다
            bad = d + "/bad"
            shutil.copytree(fdir, bad)
            _strip_y(bad)
            bparts = sorted(x for x in os.listdir(bad) if x.endswith(FF.PART_EXT))
            with open(os.path.join(bad, bparts[0]), "wb") as fh:
                fh.write(b"not a gzip file")
            del counted[:]
            rb1 = FX.rollup(bad, root)
            assert rb1["building"] is None and 0 < rb1["counted"][0] < rb1["total"][0] and sorted(counted) == bparts, rb1
            del counted[:]
            FX._CACHE.clear()
            rb2 = FX.rollup(bad, root)
            assert counted == [] and rb2["counted"] == rb1["counted"], (counted, rb2)
        finally:
            FX.count_part = o_cp
        # 세는 작업은 목록 하나에 하나 — 도는 동안 진행을 알리고, 멈추라고 하면 멈춘다(센 단위까지는 남는다)
        slow = d + "/slow"
        shutil.copytree(fdir, slow)
        _strip_y(slow)
        gate, entered = threading.Event(), threading.Event()

        def held(path, tick=None, stop=None):
            entered.set()
            gate.wait(20)
            return o_cp(path, tick, stop)
        FX.count_part = held
        try:
            o_wait = FX.WAIT_SECS
            FX.WAIT_SECS = 0.05
            rs = FX.rollup(slow, root)
            assert entered.wait(10) and rs["building"] and rs["building"]["units"][1] == len(parts), rs["building"]
            assert rs["building"]["items"][1] == len(files) and rs["counted"] == [0, 0]
            b1 = FX.build_of(slow)
            assert FX.build_start(slow) is b1 and not b1.done                         # 하나만 돈다
            FX.stop_all(0.01)                                                         # 서버를 내린다 — 멈추라고 알린다
            gate.set()
            b1.thread.join(20)
            assert b1.done and b1.units[0] <= 1, b1.units                             # 세던 단위까지만
            FX.WAIT_SECS = o_wait
        finally:
            FX.count_part = o_cp
            gate.set()
        FX._CACHE.clear()
        same("멈춘 뒤 이어 세기", slow)                                               # 다음 요청이 나머지를 센다
        # 목록 없이 센 예전 스캔 — 항목 줄이 없어 셀 수 없다(깨지지 않고 '센 것 0')
        cdir = d + "/count"
        _scan(root, cdir, {"period": PERIOD, "list": False})
        _strip_y(cdir)
        rc = FX.rollup(cdir, root)
        assert rc["total"][0] == len(files) and rc["counted"] == [0, 0] and rc["rows"] == [] and rc["building"] is None, rc
        # 스캔 기록을 지우면 곁 파일도 함께 지워진다
        assert os.path.isfile(os.path.join(old, FX.SIDE)) and FF.remove_run_dir(old) and not os.path.exists(old)
    finally:
        FX.stop_all(2.0)
        shutil.rmtree(d, ignore_errors=True)
    print("E 확장자별 합 읽기: 범위 6곳 × 새/예전 목록 = 직접 센 값 · 정렬·상한·종류별 합 · 한 번만 셈 · 바뀐 조각 · 끊긴 줄 · "
          "깨진 조각 · 시간 상한 · 멈춤 · 목록 없는 예전 스캔 OK")


# ---------------------------------------------------------------- E2
def _zbad(path):
    """조각을 'gzip 머리는 멀쩡한데 압축된 내용이 깨진' 파일로 바꾼다 — 읽으면 zlib.error(OSError 가 아니다)."""
    with open(path, "wb") as fh:
        fh.write(b"\x1f\x8b\x08\x00" + b"\x00" * 6 + b"\xff" * 64)
    try:
        with gzip.open(path, "rb") as g:
            g.read()
        raise AssertionError("깨진 조각이 읽힘")
    except zlib.error:
        pass


def check_e2_review() -> None:
    d = tempfile.mkdtemp(prefix="iu2120r_")
    o_cp, o_retry, o_free, o_wait = FX.count_part, FX.RETRY_SECS, FF.free_bytes, FX.WAIT_SECS
    try:
        root = d + "/nas"
        files = _tree(root)
        fdir = d + "/found"
        _scan(root, fdir, {"period": PERIOD})
        man = [json.loads(x) for x in open(os.path.join(fdir, FF.MANIFEST), encoding="ascii")]
        unit = [e for e in man if e["p"] == root + "/b/y"][0]                          # 안쪽 폴더가 있는 단위 하나
        n_unit = sum(unit["n"])

        # ---- 장부를 읽을 때 확장자별 합은 풀지 않는다(앞부분만) — 경로에 같은 글이 들어 있어도 헷갈리지 않는다
        raw = (json.dumps(dict(unit, p='/x/, "y": [[z')) + "\n").encode("ascii")
        e1 = FF._man_line(raw)
        assert e1["y"] is True and e1["p"] == '/x/, "y": [[z' and e1["n"] == unit["n"] and e1["f"] == unit["f"], e1
        assert FF._man_line(raw[:-7]) is None                                         # 끊긴 줄
        e2 = FF._man_line((json.dumps(dict([(k, v) for k, v in unit.items() if k != "y"])) + "\n").encode("ascii"))
        assert "y" not in e2 and e2["u"] == unit["u"]
        assert "y" not in FF._man_line((json.dumps(dict(unit, y="x")) + "\n").encode("ascii"))   # 목록이 아닌 값은 없는 것
        o_loads, big = json.loads, []

        def spy_loads(t, *a, **k):
            big.append(len(t))
            return o_loads(t, *a, **k)
        FF._MAN_CACHE.clear()
        json.loads = spy_loads
        try:
            ents = FF.read_manifest(fdir)
        finally:
            json.loads = o_loads
        longest = max(len(x) for x in open(os.path.join(fdir, FF.MANIFEST), encoding="ascii"))
        assert ents and all(isinstance(e["yi"], int) for e in ents) and max(big) < longest, (max(big), longest)

        # ---- 새 목록: 압축이 깨진 조각 — 단위 안쪽을 봐도 서버 오류가 아니라 '읽지 못한 조각 1개'
        new_bad = d + "/new_bad"
        shutil.copytree(fdir, new_bad)
        _zbad(os.path.join(new_bad, unit["f"]))
        r = FX.rollup(new_bad, root + "/b/y/w")
        assert r["unread"] == 1 and r["rows"] == [] and not r["partial"] and r["error"] is None, r
        acc, tot = _brute(files, root)
        r = FX.rollup(new_bad, root)                                                  # 단위 전체는 장부의 합 — 조각을 열지 않는다
        assert _rows(r) == acc and r["total"] == tot and r["unread"] == 0
        assert FF.rollup(new_bad, root + "/b/y")["total"][0] == 0                      # 폴더별 묶음도 깨지지 않는다(그 단위만 빠짐)
        assert list(FF.iter_found(new_bad, root + "/b/y")) == []

        # ---- 예전 목록: 깨진 조각 하나가 세기 전체를 멈추지 않는다 — 그 조각만 '읽지 못함'으로 적고 나머지는 센다
        old = d + "/old"
        shutil.copytree(fdir, old)
        _strip_y(old)
        _zbad(os.path.join(old, unit["f"]))
        r = FX.rollup(old, root)
        bd = FX.build_of(old)
        assert bd.done and bd.err is None and bd.units[0] == bd.units[1] == len([e for e in man if e.get("f")]), bd.public()
        assert r["building"] is None and r["error"] is None and r["unread"] == 1, r
        assert r["counted"][0] == tot[0] - n_unit and r["total"] == tot, (r["counted"], tot, n_unit)
        side = [json.loads(x) for x in open(os.path.join(old, FX.SIDE), encoding="ascii")]
        bad_lines = [x for x in side if x.get("e")]
        assert [x["f"] for x in bad_lines] == [unit["f"]] and bad_lines[0]["y"] == [] and len(side) == bd.units[1], side
        builds = []
        o_run = FX.Build.run

        def run_spy(self):
            builds.append(self.dir)
            return o_run(self)
        FX.Build.run = run_spy
        try:
            FX._CACHE.clear()
            r2 = FX.rollup(old, root)
            assert builds == [] and r2["counted"] == r["counted"] and r2["unread"] == 1  # 다시 세려 들지 않는다
            r3 = FX.rollup(old, root + "/b/y/w")                                       # 그 단위의 안쪽 — 깨지지 않고 '읽지 못함'
            assert r3["unread"] == 1 and r3["rows"] == []

            # ---- 없는 조각: 그렇게 적어 두고, 요청마다 세는 작업을 다시 돌리지 않는다
            miss = d + "/miss"
            shutil.copytree(fdir, miss)
            _strip_y(miss)
            os.remove(os.path.join(miss, unit["f"]))
            r = FX.rollup(miss, root)
            assert builds == [miss] and r["unread"] == 1 and r["counted"][0] == tot[0] - n_unit and r["building"] is None, r
            FX._CACHE.clear()
            FX.rollup(miss, root)
            FX.rollup(miss, root + "/a")
            assert builds == [miss], builds

            # ---- 잠깐의 읽기 오류(errno 가 있는 OSError): 0 으로 적어 두지 않는다 — 오류를 알리고, 얼마 뒤 다시 센다
            flaky = d + "/flaky"
            shutil.copytree(fdir, flaky)
            _strip_y(flaky)
            fail = [True]

            def cp(path, tick=None, stop=None):
                if fail[0] and os.path.basename(path) == unit["f"]:
                    raise OSError(5, "Input/output error")
                return o_cp(path, tick, stop)
            FX.count_part = cp
            del builds[:]
            r = FX.rollup(flaky, root)
            assert r["error"] and "다시 셉니다" in r["error"] and r["counted"][0] == tot[0] - n_unit and r["unread"] == 0, r
            assert unit["f"] not in [json.loads(x)["f"] for x in open(os.path.join(flaky, FX.SIDE), encoding="ascii")]
            FX.rollup(flaky, root)
            assert builds == [flaky]                                                   # 바로 다시 돌리지는 않는다
            fail[0] = False
            FX.RETRY_SECS = 0.0
            r = FX.rollup(flaky, root)
            assert builds == [flaky, flaky] and _rows(r) == acc and r["error"] is None and r["counted"] == tot, r
            FX.RETRY_SECS = o_retry
            FX.count_part = o_cp

            # ---- 빈 곳이 모자라면 곁 파일을 쓰지 않는다(사유를 알린다)
            full = d + "/full"
            shutil.copytree(fdir, full)
            _strip_y(full)
            FF.free_bytes = lambda path: 1024
            r = FX.rollup(full, root)
            assert r["error"] and "빈 곳" in r["error"] and r["counted"] == [0, 0], r
            assert not os.path.exists(os.path.join(full, FX.SIDE))
            FF.free_bytes = o_free
        finally:
            FX.Build.run = o_run

        # ---- 읽는 사이에 장부가 바뀌어도(스캔이 단위를 더 적음) 낡은 답을 새 장부의 것으로 기억하지 않는다
        race = d + "/race"
        shutil.copytree(fdir, race)
        mpath = os.path.join(race, FF.MANIFEST)
        lines = open(mpath, encoding="ascii").read().splitlines()
        drop = [x for x in lines if json.loads(x)["u"] == unit["u"]][0]
        with open(mpath, "w", encoding="ascii") as fh:                                 # 단위 하나가 아직 적히지 않은 장부
            fh.write("\n".join(x for x in lines if x != drop) + "\n")
        o_mr = FX._manifest_rows
        hit = []

        def mr(found_dir, want, fn, deadline):
            res = o_mr(found_dir, want, fn, deadline)
            if not hit:                                                                # 읽은 바로 뒤에 스캔이 그 단위를 적는다
                hit.append(1)
                time.sleep(0.02)
                with open(mpath, "a", encoding="ascii") as fh:
                    fh.write(drop + "\n")
            return res
        FX._manifest_rows = mr
        try:
            FX._CACHE.clear()
            r1 = FX.rollup(race, root)
            r2 = FX.rollup(race, root)
        finally:
            FX._manifest_rows = o_mr
        assert r1["total"][0] == tot[0] - n_unit and r2["total"] == tot and _rows(r2) == acc, (r1["total"], r2["total"], tot)

        # ---- 목록을 지우기 전에 세던 작업을 멈춘다 — 지우는 사이에 곁 파일이 새로 생겨 빈 폴더가 남지 않는다
        gone = d + "/gone"
        shutil.copytree(fdir, gone)
        _strip_y(gone)
        entered = threading.Event()

        def held(path, tick=None, stop=None):
            entered.set()
            end = time.time() + 20
            while time.time() < end and not stop.is_set():
                time.sleep(0.01)
            if stop.is_set():
                raise InterruptedError()
            return o_cp(path, tick, stop)
        FX.count_part = held
        FX.WAIT_SECS = 0.05
        r = FX.rollup(gone, root)
        assert entered.wait(10) and r["building"], r
        b1 = FX.build_of(gone)
        t0 = time.time()
        FX.stop_dir(gone)
        assert b1.done and FX.build_of(gone) is None and time.time() - t0 < 3.0
        assert FF.remove_run_dir(gone) and not os.path.exists(gone)
        assert "_fx.stop_dir(" in _read("manager.py")                                  # 스캔 기록을 지우는 길이 그렇게 한다
        # 다른 길로 목록이 사라졌을 때 — 세던 작업이 곁 파일을 남기지 않는다
        gone2 = d + "/gone2"
        shutil.copytree(fdir, gone2)
        _strip_y(gone2)
        gate = threading.Event()
        entered.clear()

        def held2(path, tick=None, stop=None):
            entered.set()
            gate.wait(20)
            return o_cp(path, tick, stop)
        FX.count_part = held2
        FX.rollup(gone2, root)
        assert entered.wait(10)
        b2 = FX.build_of(gone2)
        os.remove(os.path.join(gone2, FF.MANIFEST))
        gate.set()
        b2.thread.join(20)
        assert b2.done and not os.path.exists(os.path.join(gone2, FX.SIDE)) and os.path.isdir(gone2)
    finally:
        FX.count_part, FX.RETRY_SECS, FF.free_bytes, FX.WAIT_SECS = o_cp, o_retry, o_free, o_wait
        FX.stop_all(2.0)
        shutil.rmtree(d, ignore_errors=True)
    print("E2 리뷰에서 나온 것: 압축이 깨진 조각(새·예전 목록) · 없는 조각 · 잠깐의 오류는 다시 셈 · 빈 곳 모자람 · 읽는 사이에 바뀐 장부 · "
          "지우기 전에 멈춤 · 장부의 합은 풀지 않음 OK")


# ---------------------------------------------------------------- F
def check_f_server() -> None:
    d = tempfile.mkdtemp(prefix="iu2120f_")
    httpd = None
    try:
        root = d + "/mnt/nas01/projects"
        files = _tree(root)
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

        def get(path, raw=False):
            try:
                with urllib.request.urlopen(base + path, timeout=30) as r:
                    b = r.read()
                    return (r.status, b) if raw else json.loads(b.decode())
            except urllib.error.HTTPError as e:
                b = e.read()
                return (e.code, b) if raw else dict(json.loads(b.decode() or "{}"), _code=e.code)

        def scan(find):
            st, j = post("/api/scan/start", {"path": root, "engine": "pscan", "find": find})
            assert st == 200 and j["ok"], (st, j)
            end = time.time() + 60
            while time.time() < end:
                sc = get("/api/scans")
                if [s for s in sc["scans"] if s["id"] == j["scan_id"] and s["status"] == "done"] \
                        and j["scan_id"] not in sc["running"]:
                    return j["scan_id"], j
                time.sleep(0.05)
            raise AssertionError("스캔이 끝나지 않음")

        # 거절 — 사유가 그대로 온다(스캔을 만들지 않는다)
        for find, why in (({"patterns": [], "exclude": ["*.log"]}, "제외할 이름만으로는"),
                          ({"period": PERIOD, "exclude": ["a/b"]}, "/ 를 쓸 수 없습니다"),
                          ({"period": PERIOD, "exclude": ["*"]}, "모든 파일을 제외")):
            st, j = post("/api/scan/start", {"path": root, "engine": "pscan", "find": find})
            assert j.get("ok") is False and why in (j.get("reason") or j.get("error") or ""), (find, st, j)
            st, j = post("/api/autotune/start", {"path": root, "find": find, "then_scan": True})
            assert j.get("ok") is False and why in (j.get("reason") or j.get("error") or ""), (find, st, j)
        assert get("/api/scans")["scans"] == []

        def drop(nm):
            return nm.lower().endswith(".log") or nm.lower() == "thumbs.db"
        sid, j = scan({"period": PERIOD, "exclude": "*.LOG\nthumbs.db"})
        assert j["find"]["spec"]["exclude"] == ["*.LOG", "thumbs.db"], j["find"]
        acc, tot = _brute(files, root, drop)
        sm = get("/api/find/summary?scan=%d" % sid)
        f = sm["find"]
        assert f["exclude"] == ["*.LOG", "thumbs.db"] and f["total"] == tot[0] and f["period_only"] is True, f
        assert sm["root_why"] == FF.BULK_ROOT_WHY                                     # 제외를 적어도 '기간만'의 제한은 그대로
        assert [x for x in get("/api/find/scans")["scans"] if x["scan_id"] == sid][0]["exclude"] == f["exclude"]
        # 포탈 — 엣지를 읽어 가면 경로별 줄에 제외한 이름이 실린다(화면의 ‘제외한 이름 N개’가 읽는 값)
        phttpd = P.serve_portal(os.path.join(d, "pdata"), host="127.0.0.1", port=0)
        try:
            threading.Thread(target=phttpd.serve_forever, daemon=True).start()
            ppc = phttpd.controller
            assert ppc.upsert_node({"id": "법인A", "url": base, "region": "아시아"})["ok"] and ppc._poll_one("법인A") is True
            with urllib.request.urlopen("http://127.0.0.1:%d/api/portal/find" % phttpd.server_address[1], timeout=10) as rr:
                pj = json.loads(rr.read().decode())
            pr = pj["nodes"][0]["roots"]
            assert pj["ok"] and len(pr) == 1 and pr[0]["exclude"] == ["*.LOG", "thumbs.db"] and pr[0]["found"] == tot[0], pr
        finally:
            phttpd.shutdown()
            phttpd.server_close()
            phttpd.controller.stop()
        ex = get("/api/find/ext?scan=%d" % sid)
        assert ex["ok"] and ex["path"] == root and _rows(ex) == acc and ex["total"] == tot == ex["counted"], ex
        assert "log" not in _rows(ex) and ex["scan_id"] == sid and ex["kinds"] and ex["building"] is None
        sub = root + "/b/y"
        acc2, tot2 = _brute(files, sub, drop)
        ex2 = get("/api/find/ext?scan=%d&path=%s&sort=b" % (sid, urllib.request.quote(sub + "/./")))
        assert _rows(ex2) == acc2 and ex2["total"] == tot2 and ex2["sort"] == "b" and ex2["path"] == sub, ex2
        assert get("/api/find/ext?scan=%d&path=/etc" % sid)["_code"] == 400
        assert get("/api/find/ext?scan=999")["_code"] == 404
        # 트리(폴더별 묶음)의 수와 같은 범위의 확장자별 합이 같다 — 화면의 두 표가 어긋나지 않는다
        tr = get("/api/find/tree?scan=%d&path=%s" % (sid, urllib.request.quote(sub)))
        assert tr["total"] == ex2["total"], (tr["total"], ex2["total"])
        # 알림 문장 · 스크립트 머리말에도 제외가 적힌다
        mconn = DB.connect(MG.manager_db_path(ctl.data_dir))
        try:
            note = ctl._find_notice(MG.get_scan(mconn, sid))
        finally:
            mconn.close()
        assert "제외할 이름 2개" in note["condition"] and note["total"] == tot[0], note["condition"]
        code, body = get("/api/find/export?scan=%d&fmt=sh&path=%s" % (sid, urllib.request.quote(root + "/a")), raw=True)
        assert code == 200 and "제외할 이름 2개" in body.decode("utf-8", "replace")[:600], body[:300]
        # 이름으로 좁히기(pi) — 이름별 합과 같다
        sid2, _j = scan({"patterns": ["*.dat", "*.jpg"], "case": False, "exclude": ["f000.*"]})
        f2 = get("/api/find/summary?scan=%d" % sid2)["find"]
        for pi, e in ((0, "dat"), (1, "jpg")):
            x = get("/api/find/ext?scan=%d&pi=%d" % (sid2, pi))
            assert _rows(x) == {e: [f2["n"][pi], x["total"][1]]} and x["total"][0] == f2["n"][pi] > 0, (pi, x)
        # 찾기를 하지 않은 스캔
        st, j0 = post("/api/scan/start", {"path": root, "engine": "pscan", "find": False})
        assert st == 200 and j0["ok"]
        assert get("/api/find/ext?scan=%d" % j0["scan_id"])["find"] is None
        # 서버를 내리면 확장자를 세던 작업에도 멈추라고 알린다
        called = []
        o_stop = SV.findextmod.stop_all
        SV.findextmod.stop_all = lambda *a, **k: called.append(1)
        try:
            ctl.stop_all()
        finally:
            SV.findextmod.stop_all = o_stop
        assert called == [1]
        ctl.finddel.reopen()
    finally:
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()
        FX.stop_all(2.0)
        shutil.rmtree(d, ignore_errors=True)
    print("F 서버: 거절 사유 3가지(시작·오토튜닝) · 요약·스캔 목록·포탈의 제외 · 확장자별 API(범위·정렬·이름) = 직접 센 값 = 폴더 묶음 · "
          "알림·스크립트 머리말 · 종료 OK")


# ---------------------------------------------------------------- G
def check_g_portal() -> None:
    base = {"patterns": ["*"], "n": [5], "period": {"basis": "m", "start": 1, "end": None}}
    assert P._sanitize_find(dict(base))["exclude"] == []                              # 구버전 엣지 — 없음
    assert P._sanitize_find(dict(base, exclude=["*.log", "Thumbs.db"]))["exclude"] == ["*.log", "Thumbs.db"]
    for bad in ("*.log", 5, {"a": 1}, None):
        assert P._sanitize_find(dict(base, exclude=bad))["exclude"] == [], bad
    assert P._sanitize_find(dict(base, exclude=["a", 5, "", None, "b" * 999]))["exclude"] == ["a", "b" * P.FIND_PAT_LEN]
    assert len(P._sanitize_find(dict(base, exclude=["e%d" % i for i in range(500)]))["exclude"]) == P.FIND_EXCL_MAX
    assert P.FIND_EXCL_MAX == FF.MAX_EXCLUDES
    # 스캔 기록에서 읽는 요약(화면·포탈의 단일 소스) — 실제로 쓴 제외(통계)가 먼저, 없으면 시작할 때의 조건
    row = {"opt_find": json.dumps({"spec": {"patterns": ["*"], "period": base["period"], "exclude": ["*.a"]}, "dir": "/x"}),
           "find_stats": json.dumps({"n": [3], "patterns": ["*"]})}
    assert MG.find_info(row)["exclude"] == ["*.a"]
    row["find_stats"] = json.dumps({"n": [3], "patterns": ["*"], "exclude": ["*.first"]})
    assert MG.find_info(row)["exclude"] == ["*.first"]
    row["find_stats"] = json.dumps({"n": [3], "patterns": ["*"], "exclude": None})
    assert MG.find_info(row)["exclude"] == ["*.a"]
    row["opt_find"] = json.dumps({"spec": {"patterns": ["*.log"]}, "dir": "/x"})
    assert MG.find_info(row)["exclude"] == []
    print("G 포탈·요약: 제외할 이름은 글자 목록일 때만 · 수와 길이의 상한 · 실제로 쓴 제외가 먼저 OK")


# ---------------------------------------------------------------- H
def check_h_ui_docs() -> None:
    dash, portal, en = _read("dashboard.html"), _read("portal.html"), _read("i18n_en.js")
    for needle in ('id="findExclude"', 'id="findExcludeErr"', "function findExcludes()", "sp.exclude = ex",
                   "제외할 이름만으로는 찾을 수 없습니다", "대소문자는 구분하지 않습니다",
                   'id="foundExt"', "/api/find/ext?", 'data-fext="toggle"', 'data-fext="to-exclude"',
                   'data-fext="to-names"', "data-fextsel=", "iu_foundExt", "function foundExtRender()",
                   "f.exclude", "제외한 이름"):
        assert needle in dash, needle
    # 리뷰에서 나온 것: 같은 범위는 다시 묻지 않는다 · 종류를 바꾸면 보이지 않는 줄의 선택을 푼다 · ‘이름에 들어 있을 때’의 안내 ·
    # 읽지 못한 조각 수 · 확장자·제외한 이름은 번역하지 않는 글 · 양식의 제외 수는 서버와 같은 기준(대소문자만 다른 줄은 하나)
    for needle in ("x.gotSort === x.sort", "if (!vis.has(p)) x.sel.delete(p)", "뒤에 글이 더 붙은 이름도 찾습니다", "d.unread",
                   """${r.pattern ? ' translate="no"' : ""}""", 'class="mono" translate="no" style="color:var(--text);">${escHtml(x)}',
                   "seen.has(k)"):
        assert needle in dash, needle
    assert '"(숫자뿐인 꼬리 — .1 · .001 · .20261201)":' in en and FX.label("#") == "(숫자뿐인 꼬리 — .1 · .001 · .20261201)"
    assert dash.count('id="foundExt"') == 1 and dash.count('id="foundExtAct"') == 1 and dash.count('id="findExclude"') == 1
    # 범위는 폴더 묶음·목록과 같은 값을 쓴다(따로 만들지 않는다)
    i = dash.index("async function foundExtLoad()")
    assert "_foundQuery()" in dash[i:i + 900]
    assert "x.exclude" in portal and "제외한 이름" in portal
    for k in ("제외할 이름", "확장자", "종류", "수가 많은 순", "크기가 큰 순", "‘제외할 이름’에 넣기", "‘찾을 이름’에 넣기"):
        assert '"%s":' % k in en, k
    for _key, nm in list(FX.KIND_NAMES.items()):
        assert '"%s":' % nm in en, nm                                                 # 종류 이름은 영어 화면에서도 읽힌다
    assert tuple(int(x) for x in __version__.split(".")[:2]) >= (2, 12), __version__    # 그 뒤의 판에서도 돈다
    guide, log = _read("docs/USER_GUIDE.md", REPO), _read("CHANGELOG.md", REPO)
    assert "제외할 이름" in guide and "확장자별" in guide and "2.12.0" in guide
    assert "## 2.12.0" in log.replace("[", "").replace("]", "") and "제외할 이름" in log and "확장자별" in log
    assert 'path == "/api/find/ext"' in _read("server.py") and "제외할 이름 %d개" in _read("findexport.py")
    print("H 화면·문서·버전: 양식의 제외 칸 · 확장자별 표 · 포탈 · 영어 사전 · 안내서 · 변경 기록 · 2.12.0 OK")


def main() -> int:
    check_a_spec()
    check_b_matcher()
    check_c_ext()
    check_d_end_to_end()
    check_e_rollup()
    check_e2_review()
    check_f_server()
    check_g_portal()
    check_h_ui_docs()
    print("\n2.12.0 회귀: 전부 통과")
    return 0


if __name__ == "__main__":
    sys.exit(main())
