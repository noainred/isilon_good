"""1.99.51 회귀 테스트 — 사용자 요청 두 가지.

  A. '이름에 포함' 제외: 단어(airflow)를 넣으면 이름에 그 단어가 든 폴더를 모두 뺀다(/mnt/airflow, airflow_logs, my_airflow).
  B. 제외해 둔 폴더를 그 폴더만 따로 스캔: 두 엔진이 뺀 폴더 경로를 기록, 목록 API, 루트 자신에 맞는 규칙은 그 스캔에서 빼기,
     따로 스캔한 값은 저장소 합계에 더하기(바깥 스캔 안의 루트라고 빼지 않는다).
직접 실행: python3 tests/test_regress_1_99_51.py
"""

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
HERE = os.path.join(REPO, "isilon_usage")

from isilon_usage import excludes as E, pscan, manager as M, db as DB  # noqa: E402


def _read(name):
    with open(os.path.join(HERE, name), encoding="utf-8") as fh:
        return fh.read()


def _tree(base):
    for p in ("airflow/dags/a", "data/airflow_logs/x", "data/keep/my_airflow/y", "data/keep/z",
              "deep/a/b/c/d/e/airflow_tmp/f", "other", "Airflow_upper"):
        os.makedirs(os.path.join(base, p))
        with open(os.path.join(base, p, "f"), "w") as fh:
            fh.write("x" * 10)
    return base


def check_a_contains() -> None:
    """A1 단어 → '*단어*' 규칙, 패턴 문자는 글자 그대로 A2 종류 분류 A3 경로 안의 단어(/mnt/airflow) 포함 매칭·대소문자 구분
    A4 화면(JS)과 서버가 같은 분류·같은 규칙."""
    assert E.contains_rule("airflow") == "*airflow*" and E.contains_rule(" /airflow/ ") == "*airflow*"      # A1
    assert E.contains_rule("a*b") == "*a[*]b*"
    m = E.Matcher([E.contains_rule("a*b")])
    assert m("/x/zza*bzz") and not m("/x/aXXb")
    kinds = {r: E.describe(r)["kind"] for r in ("/a/b", "/a/*/c", "name", "*airflow*", "*_tmp", "*a[*]b*", "*a*b*")}
    assert kinds == {"/a/b": "path", "/a/*/c": "path_glob", "name": "name", "*airflow*": "contains", "*_tmp": "name_glob",
                     "*a[*]b*": "contains", "*a*b*": "name_glob"}, kinds                                 # A2
    assert E.describe("*airflow*")["word"] == "airflow" and E.describe("*a[*]b*")["word"] == "a*b"
    m = E.Matcher(["*airflow*"])                                                                     # A3
    assert m("/mnt/airflow") and m("/mnt/x/airflow_logs") and m("/mnt/x/my_airflow") and not m("/mnt/air")
    assert not m("/mnt/Airflow_upper"), "대소문자는 구분한다(리눅스 파일 이름과 같게)"
    # A4: dashboard.html 의 JS 구현을 node 로 돌려 서버와 같은 결과인지
    html = _read("dashboard.html")
    a = html.index("// ---- 제외 규칙 편집 창(공유)")
    b = html.index("let _exclTarget = null")
    js = html[a:b] + """
    const out = {};
    for (const w of ["airflow", "a*b", " /airflow/ "]) out["c:" + w] = exclContainsRule(w);
    for (const r of ["/a/b", "/a/*/c", "name", "*airflow*", "*_tmp", "*a[*]b*", "*a*b*"]) out["d:" + r] = exclDescribe(r).kind;
    for (const r of ["/", "*", "**", "a/b", "/ok/x", "word"]) out["p:" + r] = exclProblem(exclNormalize(r), []) ? "bad" : "ok";
    console.log(JSON.stringify(out));"""
    r = subprocess.run(["node", "-e", js], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr[-500:]
    got = json.loads(r.stdout)
    km = {"path": "경로", "path_glob": "경로 패턴", "name": "이름", "contains": "이름에 포함", "name_glob": "이름 패턴"}
    for w in ("airflow", "a*b", " /airflow/ "):
        assert got["c:" + w] == E.contains_rule(w), (w, got["c:" + w])
    for rr, k in kinds.items():
        assert got["d:" + rr] == km[k], (rr, got["d:" + rr], k)
    for rr in ("/", "*", "**", "a/b", "/ok/x", "word"):
        assert (got["p:" + rr] == "bad") == bool(E.validate([rr])), (rr, got["p:" + rr], E.validate([rr]))
    print("[A1~A4] OK  이름에 포함 규칙·종류 분류·경로 속 단어·화면과 서버 같은 규칙")


def check_b_record() -> None:
    """B1 두 엔진이 같은 폴더를 빼고 경로·맞은 규칙을 기록(깊이 접기 안쪽 포함) B2 목록 API 함수 B3 루트 자신에 맞는 규칙은
    그 스캔에서 뺀다(split_for_root) B4 which_under — 바깥 규칙이 그 경로(또는 사이 폴더)를 뺐는지."""
    from isilon_usage.scanner import run_scan
    from isilon_usage import server as SV
    d = tempfile.mkdtemp(prefix="iu51b_")
    try:
        root = _tree(os.path.join(d, "mnt"))
        rules = [E.contains_rule("airflow")]
        want = ["/airflow", "/data/airflow_logs", "/data/keep/my_airflow", "/deep/a/b/c/d/e/airflow_tmp"]
        db = os.path.join(d, "n.db")
        run_scan(db, root, size_mode="apparent", workers=2, with_monitor=False, exclude=rules, fold_depth=3)
        c = sqlite3.connect(db)
        n = c.execute("SELECT total_files, excluded_dirs FROM scan_runs").fetchone()
        nat = sorted(r[0].replace(root, "") for r in c.execute("SELECT path FROM excluded_paths"))
        c.close()
        res = pscan.parallel_scan(root, processes=2, size_mode="apparent", exclude=rules)
        ps = sorted(x[0].replace(root, "") for x in res["excluded_paths"])
        assert nat == ps == want and n == (3, 4) and res["total_files"] == 3 and res["excluded_dirs"] == 4, (nat, ps, n)   # B1
        assert all(x[1] == "*airflow*" for x in res["excluded_paths"])
        c = DB.connect(db)
        try:
            lst = SV.list_excluded(c, DB.latest_run_id(c))
        finally:
            c.close()
        assert [x["path"].replace(root, "") for x in lst["paths"]] == want and lst["total"] == 4, lst   # B2
        assert lst["paths"][0]["rule"] == "*airflow*"
    finally:
        shutil.rmtree(d, ignore_errors=True)
    rs = ["*airflow*", ".snapshot", "/mnt/airflow", "/other/x", "airflow", "/mnt/airflow/logs"]
    keep, drop = E.split_for_root(rs, "/mnt/airflow", drop_self=True)
    assert keep == [".snapshot", "/mnt/airflow/logs"] and set(drop) == {"*airflow*", "/mnt/airflow", "/other/x", "airflow"}   # B3
    keep2, drop2 = E.split_for_root(rs, "/mnt/airflow")      # 평소 스캔: 루트 자신에 맞는 규칙도 하위에 그대로 적용
    assert keep2 == ["*airflow*", ".snapshot", "airflow", "/mnt/airflow/logs"] and set(drop2) == {"/mnt/airflow", "/other/x"}
    assert E.self_matching(rs, "/mnt/airflow") == ["*airflow*", "/mnt/airflow", "airflow"]
    m = E.Matcher(["*airflow*", "/r/a/b"])
    assert m.which_under("/r", "/r/x/airflow_logs/deep") == "*airflow*" and m.which_under("/r", "/r/a/b") == "/r/a/b"   # B4
    assert m.which_under("/r", "/r/a") is None and m.which_under("/r", "/other/airflow") is None
    print("[B1~B4] OK  두 엔진 같은 제외·경로 기록(접힌 폴더 포함)·목록 API·루트 자신 규칙 빼기·바깥 규칙 판정")


def check_c_server_flow() -> None:
    """C1 바깥 스캔(airflow 포함 제외) → 제외 폴더만 스캔: 루트 자신에 맞는 규칙은 빠지고, 그 안의 airflow 이름 폴더도 센다
    C2 따로 스캔한 값은 저장소 합계에 더한다(excluded_from), 안내 문구 C3 바깥 스캔이 제외하지 않은 안쪽 루트는 예전처럼 빼고 센다."""
    from isilon_usage import server as SV
    d = tempfile.mkdtemp(prefix="iu51c_")
    try:
        root = _tree(os.path.join(d, "mnt"))
        os.makedirs(os.path.join(root, "airflow", "airflow_inner"))
        with open(os.path.join(root, "airflow", "airflow_inner", "g"), "w") as fh:
            fh.write("y" * 5)
        data = os.path.join(d, "edge")
        ctl = SV.ScanController(data)

        def _wait():
            t = time.time()
            while ctl.running_ids() and time.time() - t < 60:
                time.sleep(0.1)
        a = ctl.start_scan(root, engine="threads", size_mode="apparent", exclude=["*airflow*"])
        assert a["ok"] and a["exclude"] == ["*airflow*"] and a["exclude_dropped"] == [], a
        _wait()
        sub = os.path.join(root, "airflow")
        b = ctl.start_scan(sub, engine="pscan", size_mode="apparent", exclude=["*airflow*", ".snapshot"], excluded_folder=True)
        assert b["ok"] and b["exclude"] == [".snapshot"] and b["exclude_dropped"] == ["*airflow*"], b     # C1
        _wait()
        mc = DB.connect(M.manager_db_path(data))
        try:
            ov = M.overall_capacity(mc)
            rows = {r["root_path"]: r for r in ov["roots"]}
            assert rows[sub]["capacity_files"] == 2, rows[sub]          # airflow/dags/a/f + airflow_inner/g
            assert rows[sub]["excluded_from"] == root and rows[sub]["nested_in"] is None, rows[sub]   # C2
            assert ov["total_capacity_files"] == rows[root]["capacity_files"] + 2, ov["total_capacity_files"]
            assert ov["total_capacity_bytes"] == rows[root]["capacity_bytes"] + rows[sub]["capacity_bytes"]
            assert "따로 스캔한 1곳은 합계에 포함" in ov["capacity_caveat"], ov["capacity_caveat"]
        finally:
            mc.close()
        other = os.path.join(root, "other")                                                          # C3
        c = ctl.start_scan(other, engine="threads", size_mode="apparent", exclude=[])
        assert c["ok"], c
        _wait()
        mc = DB.connect(M.manager_db_path(data))
        try:
            ov2 = M.overall_capacity(mc)
            r2 = {r["root_path"]: r for r in ov2["roots"]}
            assert r2[other]["nested_in"] == root and r2[other]["excluded_from"] is None, r2[other]
            assert ov2["total_capacity_files"] == ov["total_capacity_files"], (ov2["total_capacity_files"], ov["total_capacity_files"])
        finally:
            mc.close()
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("[C1~C3] OK  제외 폴더 단독 스캔(루트 자신 규칙 빼기)·합계에 더하기·안내·제외 안 된 안쪽 루트는 예전처럼")


def check_d_cli_ui() -> None:
    """D1 CLI --exclude-contains(scan·pscan) D2 화면: 공유 편집 창·제외한 폴더 카드(디렉터리 분석)·이 폴더만 스캔."""
    d = tempfile.mkdtemp(prefix="iu51d_")
    try:
        root = _tree(os.path.join(d, "mnt"))
        r = subprocess.run([sys.executable, "-m", "isilon_usage", "pscan", root, "--exclude-contains", "airflow", "--json"],
                           capture_output=True, text=True, cwd=REPO, timeout=120)
        j = json.loads(r.stdout)
        assert r.returncode == 0 and j["exclude"] == ["*airflow*"] and j["excluded_dirs"] == 4, (r.returncode, r.stderr[-300:])   # D1
        r = subprocess.run([sys.executable, "-m", "isilon_usage", "scan", root, "--data-dir", os.path.join(d, "dd"),
                            "--exclude-contains", "airflow"], capture_output=True, text=True, cwd=REPO, timeout=120)
        assert r.returncode == 0 and "제외: *airflow*" in r.stdout, (r.returncode, r.stdout[-300:], r.stderr[-300:])
    finally:
        shutil.rmtree(d, ignore_errors=True)
    h = _read("dashboard.html")
    assert 'id="exclModal"' in h and h.count('class="exclopen"') == 2                                        # D2
    assert '"secTree", "exclCard"]' in h and "async function scanExcludedFolder(path, btn, rules, outerScan)" in h
    assert '/api/excluded?scan=' in h
    print("[D1~D2] OK  CLI 단어 제외·화면 편집 창(공유)·제외한 폴더 카드·이 폴더만 스캔")


def check_e_review() -> None:
    """E1 평소 스캔은 이름이 규칙에 걸리는 루트(airflow_prod)라도 하위 제외를 그대로 E2 '이 폴더만 스캔'은 바깥 스캔 규칙을
    넘기고 excluded_folder 표시 E3 찾아보기 취소는 입력칸을 바꾸지 않음 E4 옛 스캔(표 없음)도 제외 수를 알려 카드에 안내
    E5 포탈·CLI 가 excluded_from 을 전달·표시 E6 제외 경로 목록 메모리 상한."""
    from isilon_usage import server as SV
    d = tempfile.mkdtemp(prefix="iu51e_")
    try:
        root = os.path.join(d, "airflow_prod")
        for p in ("keep", "airflow_logs", "x/airflow_tmp"):
            os.makedirs(os.path.join(root, p))
            with open(os.path.join(root, p, "f"), "w") as fh:
                fh.write("z")
        ctl = SV.ScanController(os.path.join(d, "edge"))
        a = ctl.start_scan(root, engine="threads", size_mode="apparent", exclude=["*airflow*"])
        assert a["ok"] and a["exclude"] == ["*airflow*"] and a["exclude_dropped"] == [], a                    # E1
        t = time.time()
        while ctl.running_ids() and time.time() - t < 60:
            time.sleep(0.1)
        mc = DB.connect(M.manager_db_path(os.path.join(d, "edge")))
        try:
            r = M.get_scan(mc, a["scan_id"])
            assert (r["total_files"], r["excluded_dirs"]) == (1, 2), dict(r)
        finally:
            mc.close()
        # E4: 표가 없는 옛 per-run DB — 수만 알린다
        db = r["db_path"]
        c = sqlite3.connect(db)
        c.execute("DROP TABLE excluded_paths")
        c.commit()
        c.close()
        c = DB.connect(db)
        try:
            lst = SV.list_excluded(c, DB.latest_run_id(c))
        finally:
            c.close()
        assert lst["recorded"] is False and lst["total"] == 2 and lst["paths"] == [], lst
    finally:
        shutil.rmtree(d, ignore_errors=True)
    h = _read("dashboard.html")
    assert "JSON.stringify({path: path, exclude: rules, excluded_folder: true})" in h          # E2(2.20.4 — 지정 경로 밖 확인 없음)
    assert "if (_pickChosen && $(\"exclPickTarget\").value)" in h and "  _pickChosen = true;" in h                 # E3
    assert '"excluded_from": r.get("excluded_from"),' in _read("portal.py") and "r.excluded_from?" in _read("portal.html")   # E5
    assert "excluded_from" in _read("cli.py") and "r.excluded_from ?" in h
    assert "if len(excl_here) < _excl.LOG_MAX:" in _read("scanner.py") and "if len(lxp) < XP_UNIT_MAX:" in _read("pscan.py")   # E6
    print("[E1~E6] OK  평소 스캔 하위 제외 유지·바깥 규칙 전달·찾아보기 취소·옛 스캔 안내·포탈/CLI 표시·메모리 상한")


SECTIONS = [check_a_contains, check_b_record, check_c_server_flow, check_d_cli_ui, check_e_review]


def main() -> int:
    for fn in SECTIONS:
        fn()
    print("모든 테스트 통과 ✅")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
