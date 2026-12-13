"""명령행 인터페이스.

서브커맨드(전체는 `python -m isilon_usage --help`):
  run    <경로>   스캔을 시작하고 대시보드를 계속 띄운다(스캔이 끝나도 서버는 남음).
  scan   <경로>   스캔만 수행(대시보드 없이, 끝나면 종료 — 배치·cron 용).
  serve           대시보드 웹서버 실행(데이터 폴더의 스캔을 보여 주고, 화면에서 스캔 시작·중지).
  status          현재 진행 상태를 콘솔에 출력.
  resume · partial · stats · prune · analyze · pscan · autotune · tunecheck · reset-password · portal

예)
  python -m isilon_usage run /ifs/data --data-dir /data/isilon_usage --port 8765
  python -m isilon_usage scan /ifs/data --backend du --data-dir /data/isilon_usage
  python -m isilon_usage serve --data-dir /data/isilon_usage --port 8765
"""

from typing import List, Optional

import argparse
import json
import os
import shlex
import signal
import socket
import sys
import threading
import time

from . import __version__, SCHEMA_VERSION
from . import db as dbmod
from . import monitor as monmod
from . import manager as mgrmod
from . import settings as setmod
from . import excludes as exclmod
from . import contentcheck as checkmod
from . import rmlist as rmlistmod
from .scanner import run_scan, partial_aggregate
from .server import serve, build_status


DEFAULT_DATA_DIR = mgrmod.DEFAULT_DATA_DIR


def _add_scan_opts(p: argparse.ArgumentParser) -> None:
    p.add_argument("--data-dir", default=DEFAULT_DATA_DIR,
                   help="관리 DB(manager.db)와 per-run DB(scans/)를 둘 상위 폴더 "
                        "(기본: %(default)s). 실행마다 scans/ 아래에 새 DB 가 생긴다.")
    p.add_argument("--db", default=None,
                   help="이 실행의 per-run DB 경로를 직접 지정(기본: data-dir/scans 아래 자동 생성)")
    p.add_argument("--backend", choices=["native", "du"], default="native",
                   help="용량 측정 방식. native=내장(빠름·저메모리, 기본), "
                        "du=디렉터리마다 시스템 du 실행(du 프로세스 메모리 표시)")
    p.add_argument("--size-mode", choices=["disk", "apparent"], default="disk",
                   help="disk=실제 디스크 점유(du 기본), apparent=논리 파일 크기")
    p.add_argument("--one-file-system", "-x", action="store_true",
                   help="다른 파일시스템으로 넘어가지 않음(du -x 와 동일)")
    p.add_argument("--exclude", action="append", default=None, metavar="DIR",
                   help="스캔에서 뺄 디렉터리(여러 번 지정). '/' 로 시작하면 그 경로와 하위 전체, 이름만 쓰면 "
                        "어디에 있든 그 이름의 폴더, '*'·'?' 패턴 가능. 뺀 폴더는 용량·파일 수에 없다")
    p.add_argument("--exclude-contains", action="append", default=None, metavar="WORD",
                   help="이름에 이 단어가 든 폴더를 뺀다(여러 번 지정). 예: --exclude-contains airflow → "
                        "airflow, airflow_logs, my_airflow")
    p.add_argument("--batch-size", type=int, default=500,
                   help="DB 커밋 배치 크기 (기본: %(default)s)")
    p.add_argument("--workers", type=int, default=4,
                   help="동시 스캔 스레드 수(디렉터리 병렬, NFS 가속, 기본: %(default)s)")
    p.add_argument("--max-depth", type=int, default=0,
                   help="탐색 최대 깊이(0=무제한, 빠른 컷). 그 아래 용량은 합계에서 빠짐")
    p.add_argument("--fold-depth", type=int, default=4,
                   help="깊이 접기(기본 4, 0=끔). 깊이 N까지만 행 저장, 그 아래는 용량만 N에 "
                        "합산 → DB 크기 묶임 + 합계 정확(N 아래 디렉터리별 상세는 없음). 전체 상세는 --fold-depth 0")
    p.add_argument("--db-max-gb", type=int, default=0,
                   help="per-run DB(.db+-wal)가 이 GB 초과하면 자동 일시정지(0=끔)")
    p.add_argument("--min-free-gb", type=int, default=0,
                   help="데이터 디스크 여유가 이 GB 미만이면 자동 일시정지(0=끔). "
                        "DB/WAL 이 디스크를 채워 서버가 죽기 전에 안전하게 멈춘다")
    p.add_argument("--no-hardlink-dedup", action="store_true",
                   help="하드링크 중복 제거를 끔(메모리 절약·수십억 파일 대비, 용량은 중복 셈)")
    p.add_argument("--sample-interval", type=float, default=2.0,
                   help="자원 샘플링 주기(초) (기본: %(default)s)")


def _human(n) -> str:
    n = float(n or 0)
    for u in ["B", "KB", "MB", "GB", "TB", "PB"]:
        if n < 1024 or u == "PB":
            return f"{n:.1f} {u}" if u != "B" else f"{int(n)} B"
        n /= 1024
    return f"{n:.1f} PB"


def _dashboard_url(host: str, port: int) -> str:
    shown = "localhost" if host in ("0.0.0.0", "", "::") else host
    return f"http://{shown}:{port}/"


def _prepare_run(args, path: str):
    """data-dir 준비 → per-run DB 경로 결정 → 관리 DB 에 등록.

    반환: (data_dir, per_run_db_path, manager_db_path, manager_scan_id)
    """
    data_dir = os.path.abspath(args.data_dir)
    mgrmod.migrate_legacy_config(data_dir)
    mgrmod.init_manager(data_dir)
    db_path = os.path.abspath(args.db) if args.db else mgrmod.make_run_db_path(data_dir, path)
    manager_db = mgrmod.manager_db_path(data_dir)
    scan_id = mgrmod.register_scan(
        data_dir, root_path=path, db_path=db_path,
        backend=args.backend, size_mode=args.size_mode,
    )
    return data_dir, db_path, manager_db, scan_id


def _initial_settings(args, mount_bases) -> dict:
    """serve/run 의 CLI 플래그 → 초기 설정(settings.json 이 없을 때만 적용; 이후엔 웹 편집값 우선)."""
    initial_settings = {
        "default_backend": args.backend,
        "default_size_mode": args.size_mode,
        "default_one_file_system": args.one_file_system,
        "batch_size": args.batch_size,
        "sample_interval": args.sample_interval,
        "mount_bases": mount_bases,
        "api_token": getattr(args, "api_token", "") or "",
    }
    # 이 하위 명령에 없는 옵션은 넣지 않는다 — 예전엔 serve 에 --fold-depth 가 없는데 0 을 넣어
    # 첫 설치 기본값(fold_depth=4)을 '접기 끔'으로 덮었다(2026-11 리뷰). 없으면 settings 기본값.
    for key, attr in (("scan_workers", "workers"), ("scan_max_depth", "max_depth"),
                      ("fold_depth", "fold_depth"), ("db_max_gb", "db_max_gb"),
                      ("min_free_gb", "min_free_gb")):
        if getattr(args, attr, None) is not None:
            initial_settings[key] = getattr(args, attr)
    if hasattr(args, "no_hardlink_dedup"):
        initial_settings["hardlink_dedup"] = not args.no_hardlink_dedup
    return initial_settings


def _bind_fail(e, host, port) -> int:
    """포트를 열지 못했을 때 사람이 읽을 안내 — 예전엔 파이썬 오류(traceback)만 나왔다(26회차 점검)."""
    import errno as _errno
    if isinstance(e, OverflowError) or not (isinstance(port, int) and 1 <= port <= 65535):
        print("✗ --port 는 1~65535 숫자여야 합니다(받은 값: %s)." % port, file=sys.stderr)
    elif getattr(e, "errno", None) == _errno.EADDRINUSE:
        print("✗ 포트 %s 를 이미 다른 프로그램(또는 이미 떠 있는 이 서버)이 쓰고 있습니다 — "
              "다른 --port 를 쓰거나 그 프로그램을 멈추세요." % port, file=sys.stderr)
    elif getattr(e, "errno", None) in (_errno.EACCES, _errno.EPERM):
        print("✗ 포트 %s 를 열 권한이 없습니다(1024 미만 포트는 root 필요) — 다른 --port 를 쓰세요." % port,
              file=sys.stderr)
    else:
        print("✗ 서버를 %s:%s 에서 열지 못했습니다: %s" % (host, port, e), file=sys.stderr)
    return 2


def _run_server(args, *, initial_path: Optional[str]) -> int:
    """serve/run 공통: 웹 스캔 가능한 대시보드 서버를 띄운다.

    initial_path 가 주어지면(=run) 그 경로 스캔을 즉시 시작한다. 어느 경우든
    웹페이지에서 디렉터리를 지정해 추가 스캔을 시작/중지할 수 있다.
    """
    data_dir = os.path.abspath(args.data_dir)
    # 영속화 가드: 재부팅 시 data-dir(영속 디스크)이 아직 마운트 안 됐는데 떠서 '빈 폴더'에
    # 새 토큰·빈 노드로 초기화하는 사고를 막는다. 이전에 초기화된 폴더가 비어 있으면 시작을
    # 중단(systemd 재시도)해 마운트를 기다린다. (노드/토큰/설정이 재부팅에 사라지던 문제 대응.)
    _code_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _ok, _why = setmod.check_persistence(data_dir, _code_dir, ("settings.json", "manager.db"))
    if not _ok:
        print("✗ " + _why, file=sys.stderr)
        return 3
    mgrmod.migrate_legacy_config(data_dir)
    mount_bases = [os.path.abspath(b) for b in (getattr(args, "mount_base", None) or [])]

    # CLI 플래그 → 초기 설정(settings.json 이 없을 때만 적용; 이후엔 웹 편집값 우선)
    initial_settings = _initial_settings(args, mount_bases)
    if getattr(args, "reset_settings", False):
        mgrmod.init_manager(data_dir)
        setmod.save(data_dir, initial_settings)   # 기존 settings.json 을 CLI 값으로 덮어씀

    try:
        httpd = serve(
            data_dir, host=args.host, port=args.port,
            initial_settings=initial_settings, enable_scan=True,
            lock_settings=getattr(args, "lock_settings", False),
            auto_op_password=True,     # 관리 비밀번호가 없으면 임시 비밀번호를 실행 디렉터리 info.MD 에
        )
    except (OSError, OverflowError) as e:
        return _bind_fail(e, args.host, args.port)
    cur = httpd.controller.settings
    # 데이터가 실제로 있는(=마운트 정상) 시작에서만 '초기화됨' 표식을 코드 폴더에 갱신한다.
    setmod.mark_initialized(data_dir, _code_dir, ("settings.json", "manager.db"),
                            {"role": "edge", "had_token": bool(cur.get("api_token"))})
    url = _dashboard_url(args.host, args.port)

    print("=" * 64)
    print(f"  Isilon 사용량 대시보드 (웹에서 디렉터리 지정 스캔 + 설정 편집)")
    print(f"  대시보드:  {url}")
    print(f"  데이터:    {data_dir}  (manager.db + scans/ + settings.json)")
    if cur.get("mount_bases"):
        print(f"  허용 경로: {', '.join(cur['mount_bases'])}")
    else:
        print(f"  허용 경로: (제한 없음 — 설정에서 mount_bases 지정 권장)")
    print(f"  설정 편집: {'잠김(--lock-settings)' if getattr(args,'lock_settings',False) else '웹에서 가능'}")
    print(f"  psutil:    {'있음' if monmod.have_psutil() else '없음(/proc 폴백)'}")
    # 관리 비밀번호가 없으면 임시 비밀번호를 만들어 실행 디렉터리 info.MD 에 기록(비밀번호는 로그에 안 찍는다)
    _tmp = httpd.op_temp_made
    _ti = httpd.controller.op_temp_info()
    if _tmp:
        print(f"  관리 비밀번호: 임시 비밀번호를 만들었습니다 → {_tmp['info_path']}")
    elif _ti["op_temp"]:
        print(f"  관리 비밀번호: 임시 비밀번호 사용 중 → {_ti['op_info_path']} (설정에서 바꾸세요)")
    elif not httpd.controller.op_required():
        print("  관리 비밀번호: 없음(info.MD 쓰기 실패) — 설정 첫 진입 때 만들게 됩니다", file=sys.stderr)

    if initial_path:
        _merge_contains(args)
        res = httpd.controller.start_scan(
            initial_path, backend=args.backend, size_mode=args.size_mode,
            one_file_system=args.one_file_system,
            exclude=getattr(args, "exclude", None),   # 없으면 설정 scan_exclude
        )
        if res.get("ok"):
            print(f"  초기 스캔: {initial_path}  (scan #{res['scan_id']})")
        else:
            print(f"  초기 스캔 실패: {res.get('reason')}", file=sys.stderr)
    print("  중지하려면 Ctrl+C")
    print("=" * 64)

    def handle_sigint(signum, frame):
        print("\n중지 신호 수신 — 정리 중…", file=sys.stderr)
        if httpd.controller:
            # 재시작(systemctl restart)·재부팅·설치 스크립트 업그레이드로 SIGTERM 종료될 때,
            # 돌던 스캔을 '재개 대상'으로 표시해 둔다 → 새 프로세스가 시작하며 자동으로 이어서
            # 스캔한다(작업 유실 방지). 앱 내부 업그레이드는 os.execv 라 이 경로를 안 타지만,
            # 외부 종료(설치 스크립트/재부팅)는 이 경로로만 마커가 남는다.
            try:
                httpd.controller._mark_running_scans_for_resume()
            except Exception:   # noqa: BLE001 — 표시 실패해도 종료는 진행
                pass
            httpd.controller.stop_all()
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, handle_sigint)
    signal.signal(signal.SIGTERM, handle_sigint)

    try:
        httpd.serve_forever()
    finally:
        if httpd.controller:
            httpd.controller.stop_all()
        httpd.server_close()
    print("종료되었습니다.")
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    path = os.path.abspath(args.path)
    if not os.path.isdir(path):
        print(f"오류: 디렉터리가 아닙니다: {path}", file=sys.stderr)
        return 2
    return _run_server(args, initial_path=path)


def _merge_contains(args) -> None:
    """--exclude-contains 단어들을 '*단어*' 규칙으로 --exclude 에 합친다(설정 기본값보다 앞서 지정한 것으로 본다)."""
    words = [w for w in (getattr(args, "exclude_contains", None) or []) if str(w).strip()]
    if words:
        args.exclude = list(args.exclude or []) + [exclmod.contains_rule(w) for w in words]


def cmd_scan(args: argparse.Namespace) -> int:
    path = os.path.abspath(args.path)
    if not os.path.isdir(path):
        print(f"오류: 디렉터리가 아닙니다: {path}", file=sys.stderr)
        return 2

    # 같은 루트를 서버·다른 CLI 가 스캔 중이면 거부 — 서버 시작과 같은 규칙(40회차 점검: NAS 부하 두 배)
    if _refuse_duplicate(os.path.abspath(args.data_dir), path):
        return 2

    stop = threading.Event()

    def handle_sigint(signum, frame):
        print("\n중지 신호 수신 — 정리 중…", file=sys.stderr)
        stop.set()

    signal.signal(signal.SIGINT, handle_sigint)
    signal.signal(signal.SIGTERM, handle_sigint)

    _merge_contains(args)
    if args.exclude is None:        # 지정하지 않으면 설정의 기본 제외 규칙 — 서버·예약·포탈 스캔과 같은 규칙(50회차 점검)
        try:
            args.exclude = setmod.load(os.path.abspath(args.data_dir)).get("scan_exclude") or []
        except Exception:  # noqa: BLE001
            args.exclude = []
    _xbad = exclmod.validate(args.exclude or [])
    if _xbad:
        print("오류: " + _xbad, file=sys.stderr)
        return 2
    excl = exclmod.for_root(args.exclude or [], path)
    data_dir, db_path, manager_db, scan_id = _prepare_run(args, path)
    # 재개(서버 화면·resume 명령)가 같은 옵션으로 이어 가도록 스캔 행에 기록(서버 시작과 같은 규칙).
    _mc = dbmod.connect(manager_db)
    try:
        mgrmod.update_scan(_mc, scan_id, opt_one_fs=1 if args.one_file_system else 0,
                           opt_fold_depth=int(args.fold_depth or 0),
                           opt_max_depth=int(args.max_depth or 0),
                           opt_exclude=json.dumps(excl, ensure_ascii=False))
        _mc.commit()
    finally:
        _mc.close()
    print(f"스캔 시작: {path} (scan #{scan_id}, backend={args.backend})")
    print(f"  이번 DB: {db_path}")
    if excl:
        print("  제외: " + ", ".join(excl))
    t0 = time.time()
    run_scan(
        db_path, path,
        backend=args.backend, size_mode=args.size_mode,
        one_file_system=args.one_file_system,
        batch_size=args.batch_size, workers=args.workers,
        max_depth=args.max_depth,
        fold_depth=args.fold_depth,
        db_max_bytes=int(args.db_max_gb or 0) * (1024 ** 3),
        hardlink_dedup=not args.no_hardlink_dedup,
        min_free_bytes=int(args.min_free_gb or 0) * (1024 ** 3),
        sample_interval=args.sample_interval,
        stop_event=stop, with_monitor=True,
        manager_db=manager_db, manager_scan_id=scan_id,
        exclude=excl,
    )
    rc = _report_end(manager_db, scan_id, time.time() - t0)
    if rc == 0:
        print(f"대시보드로 보려면: python -m isilon_usage serve --data-dir {data_dir}")
    return rc


def _report_end(manager_db: str, scan_id: int, secs: float) -> int:
    """스캔 종료 상태를 출력하고 종료 코드를 돌려준다: 완료 0 · 일시정지/중지 3 · 오류 1.

    예전엔 디스크 가드·마운트 소실로 멈추거나 오류가 나도 '완료'를 찍고 0 을 돌려줘, cron/스크립트가
    실패를 알 수 없었다(2026-11 리뷰)."""
    st, reason = "unknown", ""
    try:
        mc = dbmod.connect(manager_db)
        try:
            row = mgrmod.get_scan(mc, scan_id)
        finally:
            mc.close()
        if row is not None:
            d = dict(row)
            st = d.get("status") or "unknown"
            reason = d.get("error") or d.get("note") or ""
    except Exception:  # noqa: BLE001
        pass
    if st == "done":
        print(f"완료(scan #{scan_id}). 소요 {secs:.1f}s.")
        return 0
    if st == "paused":
        print(f"일시정지(scan #{scan_id}) — 완료되지 않았습니다. 소요 {secs:.1f}s. {reason}".rstrip()
              + f"\n  이어서 하려면: python -m isilon_usage resume {scan_id} --data-dir "
              + shlex.quote(os.path.dirname(os.path.abspath(manager_db))),   # 데이터 폴더도·공백은 따옴표(26·27회차)
              file=sys.stderr)
        return 3
    print(f"오류로 끝남(scan #{scan_id}, 상태 {st}). 소요 {secs:.1f}s. {reason}".rstrip(), file=sys.stderr)
    return 1


def cmd_reset_password(args: argparse.Namespace) -> int:
    """관리(작업) 비밀번호 초기화 — 새 임시 비밀번호를 만들어 info.MD 에 기록한다(서버에서 실행).

    실행 중인 서버도 다음 요청부터 새 비밀번호를 쓰고(settings.json 변경 감지), 기존 로그인은 모두 만료된다.
    info.MD 는 서버가 마지막으로 기록한 폴더(없으면 --info-dir, 그것도 없으면 현재 폴더)에 쓴다.
    """
    import json as _json

    from .server import reset_op_password_file
    data_dir = os.path.abspath(args.data_dir)
    if not os.path.isdir(data_dir):
        print(f"데이터 폴더가 없습니다: {data_dir}", file=sys.stderr)
        return 2
    portal = bool(getattr(args, "portal", False))
    if portal:
        from .portal import portal_settings_path
        sfile = portal_settings_path(data_dir)
    else:
        sfile = setmod.settings_path(data_dir)
    info_dir = args.info_dir
    if not info_dir:
        try:
            with open(sfile, encoding="utf-8") as fh:
                prev = str((_json.load(fh) or {}).get("op_info_path") or "")
        except (OSError, ValueError, AttributeError):
            prev = ""
        info_dir = os.path.dirname(prev) if prev and os.path.isdir(os.path.dirname(prev)) else os.getcwd()
    res = reset_op_password_file(sfile, data_dir, os.path.abspath(info_dir), portal=portal)
    if res is None:
        print(f"✗ info.MD 를 쓸 수 없습니다({info_dir}, {data_dir}) — 권한을 확인하세요. 비밀번호는 바꾸지 않았습니다.",
              file=sys.stderr)
        return 1
    print(f"✓ {'포탈' if portal else '엣지'} 관리 비밀번호를 새 임시 비밀번호로 초기화했습니다 → {res['info_path']}")
    if sys.stdout.isatty():            # 대화형 터미널에서만 화면에 보여 준다(로그·파이프에는 남기지 않음)
        print(f"  임시 비밀번호: {res['password']}")
    print("  실행 중인 서버는 다음 요청부터 새 비밀번호를 씁니다(기존 로그인은 만료).")
    print("  로그인 후 '%s'에서 새 비밀번호로 바꾸세요."
          % ("노드·설정 → 계정 · 보안 → 접속 보안" if portal else "설정 → 보안·연동 → 작업 보호"))
    return 0


def cmd_prune(args: argparse.Namespace) -> int:
    data_dir = os.path.abspath(args.data_dir)
    if not os.path.exists(mgrmod.manager_db_path(data_dir)):
        print(f"관리 DB 가 없습니다: {data_dir}", file=sys.stderr)
        return 2
    if not args.keep_per_root and not args.older_than_days:
        print("--keep-per-root 또는 --older-than-days 중 하나는 지정하세요.", file=sys.stderr)
        return 2
    res = mgrmod.prune_scans(data_dir, keep_per_root=args.keep_per_root,
                             older_than_days=args.older_than_days)
    print(f"삭제된 스캔 {res['count']}개: {res['deleted']}")
    return 0


def cmd_partial(args: argparse.Namespace) -> int:
    """멈춘 자료 집계(부분 집계) — 일시정지/오류 스캔의 현재 행으로 재귀 합계(하한값)를 계산한다."""
    data_dir = os.path.abspath(args.data_dir)
    if not os.path.exists(mgrmod.manager_db_path(data_dir)):   # 없는 폴더면 traceback 대신 안내(status 와 같게)
        print(f"관리 DB 가 없습니다: {mgrmod.manager_db_path(data_dir)} — --data-dir 를 확인하세요.", file=sys.stderr)
        return 2
    mconn = dbmod.connect(mgrmod.manager_db_path(data_dir))
    try:
        row = mgrmod.get_scan(mconn, args.scan)
    finally:
        mconn.close()
    if row is None:
        print(f"scan #{args.scan} 없음", file=sys.stderr)
        return 2
    if not os.path.exists(row["db_path"]):
        print("per-run DB 가 없습니다.", file=sys.stderr)
        return 2
    if row["status"] == "done":   # 완료 스캔은 이미 정확한 값 — 부분 집계는 멈춘/오류 스캔용(26회차 점검)
        print("scan #%d 은 이미 완료된 스캔입니다 — 부분 집계는 일시정지/오류 스캔에만 씁니다." % args.scan,
              file=sys.stderr)
        return 2
    busy = _scan_writer_alive(row["db_path"])
    if busy:
        print("scan #%d 은 실행 중입니다(pid %d) — 먼저 중지하세요." % (args.scan, busy), file=sys.stderr)
        return 2
    if _scan_maybe_remote_live(row["db_path"]):
        print("scan #%d 은 다른 호스트(또는 컨테이너)에서 최근까지 진행된 스캔입니다 — 그쪽에서 중지하거나, "
              "15분 넘게 소식이 없을 때 다시 하세요." % args.scan, file=sys.stderr)
        return 2
    # 스캐너가 kill -9 등으로 죽어 '진행 중'으로 남은 스캔은 멈춘 것과 같다 — 재개(resume)와 같은 기준으로
    # '일시정지'로 바로잡고 집계한다(예전엔 '실행 중인 스캔입니다'로 거절, 18회차 점검).
    try:
        pc = dbmod.connect(row["db_path"])
        try:
            pc.execute("UPDATE scan_runs SET status='paused' WHERE id=(SELECT MAX(id) FROM scan_runs) "
                       "AND status IN ('discovering','sizing')")
            pc.commit()
        finally:
            pc.close()
        if row["status"] in ("discovering", "sizing"):
            mc = dbmod.connect(mgrmod.manager_db_path(data_dir))
            try:
                mgrmod.update_scan(mc, args.scan, status="paused")
                mc.commit()
            finally:
                mc.close()
    except Exception:  # noqa: BLE001
        pass
    print(f"부분 집계(멈춘 자료): scan #{args.scan}  {row['root_path']}  (상태 {row['status']})")
    last = [0.0]

    def _prog(p):
        if time.time() - last[0] >= 2.0:
            last[0] = time.time()
            print("  depth %s · %s/%s행 · %.0f초" % (p.get("depth"), f"{p['rows']:,}", f"{p['total_rows']:,}", p["elapsed"]))
    res = partial_aggregate(row["db_path"], on_progress=_prog,
                            manager_db=mgrmod.manager_db_path(data_dir), manager_scan_id=args.scan)
    if not res.get("ok"):
        print("실패: %s" % res.get("reason"), file=sys.stderr)
        return 1
    print("완료: %s행 %.1f초 (%s행/초) — 하한값. 대시보드에서 이 스캔을 고르면 '부분 집계 값'으로 표시됩니다."
          % (f"{res['rows']:,}", res["elapsed"], f"{int(res['rows_per_sec']):,}"))
    return 0


def _scan_maybe_remote_live(db_path: str, stale_secs: float = 900.0) -> bool:
    """진행 중으로 기록된 스캔이 다른 호스트(컨테이너 등 PID 를 볼 수 없는 곳)에서 돌고 있을 수 있으면 True.

    pid 확인(_scan_writer_alive)은 같은 호스트에서만 믿을 수 있다 — 다른 호스트면 하트비트(updated_at)가
    서버의 중복 판단과 같은 기준(15분) 안이면 살아 있는 것으로 본다(19회차 점검: 살아 있는 스캔을 '일시정지'로)."""
    try:
        c = dbmod.connect(db_path)
        try:
            r = c.execute("SELECT status, hostname, updated_at FROM scan_runs ORDER BY id DESC LIMIT 1").fetchone()
        finally:
            c.close()
    except Exception:  # noqa: BLE001
        return False
    if r is None or r["status"] not in ("discovering", "sizing"):
        return False
    try:
        me = socket.gethostname()
    except Exception:  # noqa: BLE001
        me = None
    if not r["hostname"] or r["hostname"] == me:
        return False
    return (time.time() - float(r["updated_at"] or 0)) < stale_secs


def _scan_writer_alive(db_path: str) -> int:
    """per-run DB 의 최근 run 이 진행 중이고 그 스캐너 프로세스가 살아 있으면 pid, 아니면 0."""
    try:
        c = dbmod.connect(db_path)
        try:
            r = c.execute("SELECT status, scanner_pid FROM scan_runs ORDER BY id DESC LIMIT 1").fetchone()
        finally:
            c.close()
    except Exception:  # noqa: BLE001
        return 0
    if r is None or r["status"] not in ("discovering", "sizing") or not r["scanner_pid"]:
        return 0
    pid = int(r["scanner_pid"])
    if pid == os.getpid():
        return 0
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return 0
    except OSError:   # 권한 없음 = 다른 사용자의 살아 있는 프로세스
        return pid
    return pid


def _writer_known_dead(db_path: str) -> bool:
    """per-run DB 에 기록된 스캐너가 '이 호스트에서 이미 죽었음'이 확실하면 True(kill -9·정전 뒤 남은 진행 상태).
    pid·호스트가 없거나 다른 호스트면 False(살아 있을 수 있다고 본다 — 보수적으로)."""
    try:
        c = dbmod.connect(db_path)
        try:
            r = c.execute("SELECT status, scanner_pid, hostname FROM scan_runs ORDER BY id DESC LIMIT 1").fetchone()
        finally:
            c.close()
    except Exception:  # noqa: BLE001
        return False
    if r is None or r["status"] not in ("discovering", "sizing") or not r["scanner_pid"]:
        return False
    try:
        me = socket.gethostname()
    except Exception:  # noqa: BLE001
        return False
    if r["hostname"] and r["hostname"] != me:
        return False
    return not _scan_writer_alive(db_path)


def _refuse_duplicate(data_dir: str, path: str, exclude=()) -> bool:
    """같은 루트를 지금 스캔 중인 스캔이 있으면 안내를 찍고 True — CLI scan·resume 공통(서버와 같은 규칙, 41회차).
    그 스캔의 프로세스가 이 호스트에서 이미 죽었으면(kill -9 직후) 막지 않는다 — 15분 동안 다시 못 돌렸다."""
    sid = mgrmod.active_scan_on(data_dir, path, exclude=set(exclude))
    if sid is None:
        return False
    try:
        mc = dbmod.connect(mgrmod.manager_db_path(data_dir))
        try:
            row = mgrmod.get_scan(mc, sid)
        finally:
            mc.close()
    except Exception:  # noqa: BLE001
        row = None
    if row is not None and _writer_known_dead(row["db_path"]):
        return False
    print(f"오류: 같은 경로를 스캔 #{sid} 가 진행 중입니다(중복 스캔 방지) — 끝난 뒤 다시 하세요. "
          f"멈춘 스캔은 'python -m isilon_usage resume <번호> --data-dir {data_dir}' 로 이어 갈 수 있습니다.",
          file=sys.stderr)
    return True


def cmd_resume(args: argparse.Namespace) -> int:
    data_dir = os.path.abspath(args.data_dir)
    if not os.path.exists(mgrmod.manager_db_path(data_dir)):   # 없는 폴더면 traceback 대신 안내(status 와 같게)
        print(f"관리 DB 가 없습니다: {mgrmod.manager_db_path(data_dir)} — --data-dir 를 확인하세요.", file=sys.stderr)
        return 2
    # 업그레이드 직후 서버를 한 번도 띄우지 않은 옛 관리 DB 면 새 칸(active_elapsed 등)이 없어, 재개한 스캔의
    # 진행·완료가 관리 DB 에 기록되지 않았다 — 먼저 스키마를 맞춘다(멱등).
    mgrmod.init_manager(data_dir)
    mconn = dbmod.connect(mgrmod.manager_db_path(data_dir))
    try:
        row = mgrmod.get_scan(mconn, args.scan)
    finally:
        mconn.close()
    if row is None:
        print(f"scan #{args.scan} 없음", file=sys.stderr)
        return 2
    if not os.path.exists(row["db_path"]):
        print("per-run DB 가 없어 재개할 수 없습니다.", file=sys.stderr)
        return 2
    if row["backend"] == "pscan":
        # pscan 재개(작업 단위별 저장분으로 이어서)는 서버가 맡는다 — 결과 기록·알림·처리량이 서버 경로에 있다(50회차 점검:
        # 예전 문구 '재개할 수 없습니다'는 저장분이 생긴 뒤로 틀렸다)
        print("pscan 스캔은 서버 화면(또는 서버의 /api/scan/resume)에서 재개하세요 — 끝난 작업 단위는 건너뛰고 "
              "남은 단위만 이어서 훑습니다.", file=sys.stderr)
        return 2
    if row["status"] == "done":     # 완료 스캔을 '재개'하면 결과를 다시 쓰며 망가뜨린다(서버와 같은 규칙)
        print(f"scan #{args.scan} 은 이미 완료됐습니다 — 새로 스캔하세요.", file=sys.stderr)
        return 2
    busy = _scan_writer_alive(row["db_path"])
    if busy:   # 서버(또는 다른 CLI)가 같은 per-run DB 에 쓰는 중 — 두 번째 writer 금지
        print("scan #%d 은 이미 실행 중입니다(pid %d). 서버 화면에서 재개/중지하세요."
              % (args.scan, busy), file=sys.stderr)
        return 2
    if _scan_maybe_remote_live(row["db_path"]):   # 다른 호스트·컨테이너에서 도는 중일 수 있음 — partial 과 같은 규칙(20회차 점검)
        print("scan #%d 은 다른 호스트(또는 컨테이너)에서 최근까지 진행된 스캔입니다 — 그쪽에서 중지하거나, "
              "15분 넘게 소식이 없을 때 다시 하세요." % args.scan, file=sys.stderr)
        return 2
    # 같은 루트를 다른 스캔이 돌리는 중이면 재개하지 않는다 — 서버 재개와 같은 규칙(41회차 점검)
    if _refuse_duplicate(data_dir, dbmod.fs_text(row["root_path"]), exclude={args.scan}):
        return 2
    s = setmod.load(data_dir)
    stop = threading.Event()
    signal.signal(signal.SIGINT, lambda *a: stop.set())
    signal.signal(signal.SIGTERM, lambda *a: stop.set())
    print(f"재개: scan #{args.scan}  {row['root_path']}")
    t0 = time.time()
    rd = dict(row)

    def _opt(key, dflt):            # 시작 때 기록한 옵션 우선(없으면 현재 설정) — 서버 재개와 같은 규칙
        v = rd.get(key)
        return int(v) if v is not None else dflt
    try:                            # 시작 때 제외 규칙으로 이어 간다
        r_excl = json.loads(rd.get("opt_exclude") or "[]")
    except (TypeError, ValueError):
        r_excl = []
    run_scan(
        row["db_path"], dbmod.fs_text(row["root_path"]),
        backend=row["backend"], size_mode=row["size_mode"],
        one_file_system=bool(_opt("opt_one_fs", 0)),
        batch_size=s["batch_size"], workers=s["scan_workers"],
        max_depth=_opt("opt_max_depth", int(s.get("scan_max_depth", 0) or 0)),
        fold_depth=_opt("opt_fold_depth", int(s.get("fold_depth", 0) or 0)),
        db_max_bytes=int(s.get("db_max_gb", 0) or 0) * (1024 ** 3),
        hardlink_dedup=bool(s.get("hardlink_dedup", True)),
        min_free_bytes=int(s.get("min_free_gb", 0) or 0) * (1024 ** 3),
        sample_interval=s["sample_interval"], resume=True,
        stop_event=stop, with_monitor=True,
        manager_db=mgrmod.manager_db_path(data_dir), manager_scan_id=args.scan,
        exclude=r_excl,
    )
    return _report_end(mgrmod.manager_db_path(data_dir), args.scan, time.time() - t0)


def cmd_serve(args: argparse.Namespace) -> int:
    # serve 는 초기 스캔 없이 대시보드만 띄우되, 웹에서 디렉터리를 지정해 스캔할 수 있다.
    return _run_server(args, initial_path=None)


def cmd_portal(args: argparse.Namespace) -> int:
    """글로벌 통합 포탈(HQ) 실행 — 여러 데이터센터 엣지를 모아 조망."""
    from .portal import serve_portal

    data_dir = os.path.abspath(args.data_dir)
    # 영속화 가드(엣지와 동일): 마운트 누락 시 빈 폴더에 노드 0·새 토큰으로 초기화되는 사고 방지.
    _code_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _proxies = ("portal_nodes.json", "portal_settings.json")
    _ok, _why = setmod.check_persistence(data_dir, _code_dir, _proxies)
    if not _ok:
        print("✗ " + _why, file=sys.stderr)
        return 3
    try:
        httpd = serve_portal(data_dir, host=args.host, port=args.port,
                             auto_op_password=True)   # 관리 비밀번호가 없으면 임시 비밀번호(portal_info.MD)
    except (OSError, OverflowError) as e:
        return _bind_fail(e, args.host, args.port)
    setmod.mark_initialized(data_dir, _code_dir, _proxies, {"role": "portal"})
    url = _dashboard_url(args.host, args.port)
    print("=" * 64)
    print("  글로벌 통합 포탈 (HQ) — 여러 데이터센터를 한 화면에서 조망")
    print(f"  포탈:    {url}")
    print(f"  데이터:  {data_dir}  (portal_nodes.json + replicas/)")
    print(f"  노드 추가/관리: 포탈의 '노드 설정' 화면에서")
    _ti = httpd.controller.op_temp_info()
    if httpd.op_temp_made:
        print(f"  관리 비밀번호: 임시 비밀번호를 만들었습니다 → {httpd.op_temp_made['info_path']}")
    elif _ti["op_temp"]:
        print(f"  관리 비밀번호: 임시 비밀번호 사용 중 → {_ti['op_info_path']} (설정에서 바꾸세요)")
    elif not httpd.controller.auth_required():
        print("  관리 비밀번호: 없음(portal_info.MD 쓰기 실패) — 설정 첫 진입 때 만들게 됩니다", file=sys.stderr)
    print("  중지하려면 Ctrl+C")
    print("=" * 64)

    def handle_sigint(signum, frame):
        print("\n중지 신호 수신 — 정리 중…", file=sys.stderr)
        if httpd.controller:
            httpd.controller.stop()
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, handle_sigint)
    signal.signal(signal.SIGTERM, handle_sigint)
    try:
        httpd.serve_forever()
    finally:
        if httpd.controller:
            httpd.controller.stop()
        httpd.server_close()
    print("종료되었습니다.")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    data_dir = os.path.abspath(args.data_dir)
    manager_db = mgrmod.manager_db_path(data_dir)
    if not os.path.exists(manager_db):
        print(f"관리 DB 가 없습니다: {manager_db}", file=sys.stderr)
        return 2
    mconn = dbmod.connect(manager_db)
    try:
        overall = mgrmod.overall_capacity(mconn)
        # ── 전체 용량 관리 개요 ──────────────────────────────────────
        print("=" * 70)
        print("전체 용량 관리 개요")
        print(f"  등록된 스캔 : {overall['scan_count']}개  "
              f"(루트 {overall['root_count']}개, 진행중 {overall['active_scans']}개)")
        # 화면·질의응답·포탈과 같은 값 — 루트별 마지막 완료 스캔, 다른 루트 안에 든 루트는 빼고(29회차 점검: CLI 만
        # 최신(멈춘 것 포함) 스캔 합계에 중첩 루트까지 더해 다른 값이었다)
        from . import ask as _askmod
        _tot = overall.get("total_capacity_bytes")
        print(f"  총 조사 용량: {_human(_tot if _tot is not None else overall['total_scanned_bytes'])} "
              f"(루트별 마지막 완료 스캔 합계 · 중첩 루트 제외)"
              + _askmod.capacity_caveats(overall["roots"]))
        if overall["roots"]:
            print("  루트별(용량 = 마지막 완료 스캔):")
            for r in overall["roots"]:
                cap = r.get("capacity_bytes") if r.get("capacity_bytes") is not None else r["scanned_bytes"]
                pct = (cap / r["fs_used_bytes"] * 100.0) if r["fs_used_bytes"] else 0
                notes = []
                if r.get("capacity_scan_id") is not None and r.get("capacity_scan_id") != r.get("scan_id"):
                    notes.append(f"최신 #{r['scan_id']} {r['status']}: {_human(r['scanned_bytes'])}")
                if r.get("capacity_partial"):
                    notes.append("부분 값")
                if r.get("capacity_depth_limit"):
                    notes.append(f"깊이 {r['capacity_depth_limit']}까지만")
                if r.get("capacity_error_dirs"):
                    notes.append(f"읽기 오류 {r['capacity_error_dirs']}건 — 그 항목 용량 미포함")
                if r.get("nested_in"):
                    notes.append(f"⊂ {r['nested_in']} 에 포함 · 합계 제외")
                if r.get("excluded_from"):
                    notes.append(f"{r['excluded_from']} 스캔이 제외한 폴더를 따로 스캔 · 합계에 포함")
                st = "done" if (not r.get("capacity_partial") and r.get("capacity_scan_id") is not None) else r["status"]
                print(f"    - {_human(cap):>10}  ({pct:4.1f}% of used)  [{st}]  {r['root_path']}"
                      + (f"  ({'; '.join(notes)})" if notes else ""))
        print("=" * 70)

        # ── 특정/최신 스캔 상세 ─────────────────────────────────────
        scan_id = getattr(args, "scan", None) or mgrmod.pick_default_scan(mconn)
        if scan_id is None:
            return 0
        row = mgrmod.get_scan(mconn, scan_id)
        if row is None:
            print(f"scan #{scan_id} 없음", file=sys.stderr)
            return 1
        db_path = row["db_path"]
    finally:
        mconn.close()

    print(f"\n[scan #{scan_id}] 상세")
    if not os.path.exists(db_path):
        print("  (초기화 중 — per-run DB 아직 없음)")
        return 0
    conn = dbmod.connect(db_path)
    try:
        st = build_status(conn, None, samples=1, top=10)
    finally:
        conn.close()
    if not st.get("ok"):
        print(f"  상태 없음: {st.get('reason') or st.get('error')}")
        return 1
    r, p = st["run"], st["progress"]
    print(f"  경로        : {r['root_path']}")
    print(f"  상태/단계   : {r['status']} / {r['phase']}  (backend={r['backend']})")
    print(f"  디렉터리    : 탐색 {r['discovered_dirs']:,}  집계 {r['processed_dirs']:,}"
          f" / 총 {r['total_dirs']:,}")
    print(f"  파일 수     : {r['total_files']:,}   오류 디렉터리: {r['error_dirs']:,}")
    print(f"  확인 사용량 : {_human(r['scanned_bytes'])} "
          f"(사용량의 {p['disk_verified_pct_of_used']:.1f}%, "
          f"전체의 {p['disk_verified_pct_of_total']:.1f}%)")
    print(f"  디스크      : 사용 {_human(r['fs_used_bytes'])} / 전체 {_human(r['fs_total_bytes'])}")
    print(f"  경과        : {r['elapsed']:.1f}s   현재: {r['current_dir'] or '-'}")
    L = st["resources"].get("latest")
    if L:
        print(f"  메모리      : {L['mem_percent']:.1f}%  "
              f"스캐너RSS {_human(L['scanner_rss'])}  du RSS {_human(L['du_rss'])}")
    if st["top_dirs"]:
        print("  상위 디렉터리:")
        for i, t in enumerate(st["top_dirs"][:10], 1):
            sz = t["total_bytes"] or t["own_bytes"]
            print(f"    {i:2}. {_human(sz):>10}  {t['path']}")
    return 0


def cmd_analyze(args: argparse.Namespace) -> int:
    """대상 분석 — 풀스캔 전에 디렉터리 깊이 구조만 빠르게 측정(파일 stat·DB 없이)."""
    from . import analyzer as anamod
    path = os.path.abspath(args.path)
    print("대상 분석 — 디렉터리 깊이 구조 측정(파일 stat 없이)")
    print(f"  대상: {path}")
    budget = []
    if args.max_depth:
        budget.append(f"최대깊이 {args.max_depth}")
    if args.limit:
        budget.append(f"디렉터리 {args.limit:,}개")
    if args.timeout:
        budget.append(f"{args.timeout:g}초")
    print(f"  예산: {', '.join(budget) if budget else '무제한(끝까지)'}  ·  워커 {args.workers}")
    print("-" * 64)
    res = anamod.analyze_depth(path, max_depth=args.max_depth, dir_limit=args.limit,
                               time_budget=args.timeout, workers=args.workers)
    if not res.get("ok"):
        print(f"  실패: {res.get('error')}", file=sys.stderr)
        return 2
    if getattr(args, "json", False):
        import json
        _emit_json(res)
        return 0
    print("  깊이 | 디렉터리 수 | 누적(fold 시 보존) | 예시 경로")
    print("  " + "-" * 62)
    for L in res["levels"]:
        print("  %4d | %11s | %18s | %s" % (
            L["depth"], f"{L['dirs']:,}", f"{L['cumulative']:,}", L["sample"]))
    print("  " + "-" * 62)
    print(f"  최대 깊이      : {res['max_depth']}")
    print(f"  총 디렉터리    : {res['total_dirs']:,}   총 파일(개수): {res['total_files']:,}"
          f"   오류: {res['error_dirs']:,}")
    print(f"  소요 시간      : {res['elapsed']:.2f}s")
    if res["truncated"]:
        print("  ⚠ 예산 초과로 중단됨 — 결과는 '하한 추정치'입니다(실제는 더 큼).")
    if res["capped"]:
        print(f"  ⚠ 최대깊이({args.max_depth})에서 멈춤 — 더 깊은 단계가 있을 수 있습니다.")
    fold = res["suggested_fold_depth"]
    if fold:
        kept = next((L["cumulative"] for L in res["levels"] if L["depth"] == fold), None)
        print("=" * 64)
        print(f"  ▶ 추천 fold-depth : {fold}"
              + (f"  (보존 행 ≈ {kept:,}개)" if kept is not None else ""))
        print(f"  적용 예) python -m isilon_usage scan {path} \\")
        print(f"            --fold-depth {fold} --min-free-gb 5 --db-max-gb 30")
    print("=" * 64)
    return 0


def cmd_tunecheck(args: argparse.Namespace) -> int:
    """튜닝 점검 — OS 커널/마운트 설정을 보고 스캔 가속 튜닝 포인트를 체크."""
    from . import systune as sysmod
    _p = getattr(args, "path", None)
    if _p and not os.path.isdir(_p):   # 없는 경로는 다른 명령처럼 오류(26회차 점검: 종료 코드 0)
        print("✗ 경로가 없거나 폴더가 아닙니다: %s" % _p, file=sys.stderr)
        return 2
    rep = sysmod.check(scan_root=getattr(args, "path", None),
                       data_dir=os.path.abspath(args.data_dir))
    if getattr(args, "json", False):
        import json
        _emit_json(rep)
        return 0
    print("튜닝 점검 — OS 커널/마운트 설정 분석")
    if rep.get("nfs_mounts"):
        print("  NFS 마운트: " + ", ".join(m["mount"] for m in rep["nfs_mounts"]))
    c = rep["summary"]
    print(f"  요약: ok {c['ok']} · 주의 {c['warn']} · 권장 {c['tip']} · 측정불가 {c['na']}")
    glyph = {"ok": "🟢", "warn": "🟠", "tip": "🟡", "na": "⚪"}
    for s in rep["sections"]:
        print("\n[" + s["name"] + "]")
        for it in s["items"]:
            print("  %s %-30s 현재: %s" % (glyph.get(it["level"], "·"), it["key"], it["current"]))
            print("     권장: %s — %s" % (it["recommended"], it["note"]))
            if it.get("fix") and it["level"] in ("warn", "tip"):
                print("     적용: %s" % it["fix"])
    if getattr(args, "apply_sysctls", False):
        dry = not getattr(args, "apply", False)
        res = sysmod.apply_sysctls(dry_run=dry)
        print("\n[런타임 sysctl — %s]" % ("적용" if not dry else "미리보기(--apply 로 실제 적용)"))
        for a in res["applied"]:
            mark = "·" if a["ok"] is None else ("🟢" if a["ok"] else "🔴")
            line = "  %s %s" % (mark, a["cmd"])
            if a.get("skipped"):
                line = "  ✓ %s   (건너뜀: %s)" % (a["key"], a["skipped"])
            if a.get("error"):
                line += "   (%s)" % a["error"]
            print(line)
        print("  ↳ %s" % res["note"])
    return 0


def cmd_pscan(args: argparse.Namespace) -> int:
    """pscan(PoC) — 멀티프로세스 병렬 스캔(GIL/단일 락 직렬화 회피)."""
    from . import pscan as psmod
    root = os.path.abspath(args.path)
    node_mounts = args.node_mount or None

    if getattr(args, "compare", False):
        print("멀티프로세스 확장성 비교(처리량) — %s" % root)
        print("-" * 56)
        print("  프로세스 | 소요(s) | 디렉터리/초 | 파일/초 | 1→N 속도향상")
        base = None
        for p in (1, 2, 4, 8):
            r = psmod.parallel_scan(root, processes=p, size_mode=args.size_mode,
                                    threads_per_proc=args.threads)
            if not r.get("ok"):
                print("  실패: %s" % r.get("error"), file=sys.stderr)
                return 2
            base = base or r["elapsed"]
            print("  %8d | %7.2f | %11.0f | %8.0f | %.2f배" % (
                p, r["elapsed"], r["dirs_per_sec"], r["files_per_sec"],
                base / r["elapsed"] if r["elapsed"] else 0))
        print("-" * 56)
        print("  (NAS 에서는 프로세스 수만큼 메타데이터 처리량이 늘어야 정상)")
        return 0

    # 분산 마운트: 마운트 지점(/mnt/n1)이든 같은 폴더(/mnt/n1/하위)든 받아, 이 루트와 같은 폴더로 확인된 것만 쓴다
    m_label = {}
    if node_mounts:
        from . import mounts as mountsmod
        node_mounts = [os.path.abspath(m) for m in node_mounts]     # 상대 경로도 받는다(예전 동작 유지)
        _mv = mountsmod.validate(node_mounts)
        if _mv:
            print("오류: " + _mv, file=sys.stderr)
            return 2
        _eq = mountsmod.equivalents(root, node_mounts)
        for _d in _eq["dropped"]:
            print("  ⚠ 분산 마운트 %s 는 쓰지 않습니다 — %s" % (_d["mount"], _d["reason"]), file=sys.stderr)
        m_label = {e["path"]: e["mount"] for e in _eq["use"]}
        node_mounts = [e["path"] for e in _eq["use"]] or None
        if node_mounts and _eq["distinct"] < len(node_mounts):
            print("  ⚠ 분산 마운트 %d개 중 서로 다른 연결은 %d개입니다(같은 서버·같은 내보내기는 연결을 함께 씁니다)."
                  % (len(node_mounts), _eq["distinct"]), file=sys.stderr)
    print("pscan — 멀티프로세스 병렬 스캔")
    print("  대상: %s  ·  프로세스: %d × 스레드: %d (동시 %d)  ·  size-mode: %s%s" % (
        root, args.processes, args.threads, args.processes * args.threads,
        args.size_mode,
        ("  ·  분산 마운트 %d개" % len(node_mounts)) if node_mounts else ""))

    def _prog(p):
        sys.stdout.write("\r  진행: %d/%d 단위  (%.1fs)" % (p["done"], p["units"], p["elapsed"]))
        sys.stdout.flush()
    _merge_contains(args)
    _xbad = exclmod.validate(getattr(args, "exclude", None) or [])
    if _xbad:
        print("오류: " + _xbad, file=sys.stderr)
        return 2
    res = psmod.parallel_scan(root, processes=args.processes, size_mode=args.size_mode,
                              node_mounts=node_mounts, threads_per_proc=args.threads,
                              on_progress=_prog,
                              one_file_system=bool(getattr(args, "one_file_system", False)),
                              hardlink_dedup=not getattr(args, "no_hardlink_dedup", False),
                              exclude=exclmod.for_root(getattr(args, "exclude", None) or [], root))
    print()
    if not res.get("ok"):
        print("  실패: %s" % res.get("error"), file=sys.stderr)
        return 2
    if getattr(args, "json", False):
        import json
        _emit_json(res)
        return 0 if res.get("complete", True) else 1
    print("-" * 56)
    print("  총 용량      : %s" % _human(res["total_bytes"]))
    print("  총 파일/디렉터리: %d / %d   오류: %d" % (
        res["total_files"], res["total_dirs"], res["error_count"]))
    print("  소요/처리량  : %.2fs  ·  %.0f 디렉터리/초  ·  %.0f 파일/초" % (
        res["elapsed"], res["dirs_per_sec"], res["files_per_sec"]))
    if res["per_top"]:
        print("  상위 디렉터리(용량순):")
        for t in res["per_top"][:10]:
            print("    %10s  %s  (파일 %d)" % (_human(t["bytes"]), t["path"], t["files"]))
    if res.get("mounts"):
        # 마운트별 처리 — 파일/초는 그 마운트로 훑은 단위들의 '작업 시간' 기준(여러 프로세스가 동시에 훑으면 합이 경과보다 크다)
        print("  분산 마운트별 처리(작업 시간 기준):")
        for m in res["mounts"]:
            print("    %-28s 단위 %5d · 파일 %10d · %8.0f 파일/초%s" % (
                m_label.get(m["path"], m["path"]), m["units"], m["files"], m.get("files_per_sec") or 0,
                ("  ⚠ " + m["dead"]) if m.get("dead") else ""))
        if (res.get("primary") or {}).get("units"):
            print("    %-28s 단위 %5d · 파일 %10d" % ("(기본 경로)", res["primary"]["units"], res["primary"]["files"]))
        if res.get("mount_failovers"):
            print("    ⚠ 마운트가 읽지 못해 기본 경로로 다시 훑은 단위: %d개" % res["mount_failovers"])
    print("-" * 56)
    # 일부 단위(하위 트리)가 실패하면(OOM·프로세스 풀 깨짐 등) 합계가 모자란다 — 성공처럼 보이지 않게 알리고 종료코드 1
    failed = res.get("failed_units") or []
    if failed or res.get("complete") is False:
        print("  ⚠ 일부 하위 트리 집계 실패 — 위 합계는 불완전(하한값)입니다: %s"
              % ", ".join(str(f.get("path") if isinstance(f, dict) else f) for f in failed[:10]), file=sys.stderr)
        return 1
    return 0


def cmd_autotune(args: argparse.Namespace) -> int:
    """오토튜닝 — 실제 엔진(pscan)을 짧게 측정해 최적 프로세스×스레드를 고른다."""
    from . import autotune as atmod
    root = os.path.abspath(args.path)
    print("오토튜닝 측정 — %s  (후보별 %.0f초, 읽기 전용)" % (root, args.secs))
    print("-" * 60)

    def _prog(p):
        if p.get("phase") == "measuring":
            sys.stdout.write("\r  [%d/%d] %s 측정 중…            "
                             % (p["index"] + 1, p["total"], p["label"]))
            sys.stdout.flush()

    r = atmod.autotune(root, secs=args.secs, size_mode=args.size_mode,
                       max_procs=args.procs, max_threads=args.threads, on_progress=_prog)
    sys.stdout.write("\r" + " " * 60 + "\r")
    if not r.get("ok"):
        print("  실패: %s" % r.get("error"), file=sys.stderr)
        return 2
    print("  %-22s %14s  %8s" % ("방법", "files/s", "배속"))
    for x in r["results"]:
        mark = "  ◀ 최적" if x is r["best"] else ""
        print("  %-22s %14s  %6.2f배%s"
              % (x["label"], "{:,}".format(int(x["files_per_sec"])), x["speedup"], mark))
    print("-" * 60)
    b = r["best"]
    print("실측 권장: %s  (%s files/s)"
          % (b["label"], "{:,}".format(int(b["files_per_sec"]))))
    print("  적용 예) python3 -m isilon_usage pscan %s -P %d -T %d"
          % (root, b["procs"], b["threads"]))
    print("  참고: %s" % r.get("note", ""))
    if getattr(args, "json", False):
        import json
        _emit_json(r)
    return 0


def cmd_version(args: argparse.Namespace) -> int:
    import platform
    print(f"isilon_usage {__version__}")
    print(f"  스키마 버전 : {SCHEMA_VERSION}")
    print(f"  Python      : {platform.python_version()} ({sys.executable})")
    print(f"  플랫폼      : {platform.system()} {platform.release()}")
    print(f"  자원 수집   : {'psutil' if monmod.have_psutil() else '/proc 폴백'}")
    return 0


def cmd_tune(args: argparse.Namespace) -> int:
    specs = monmod.system_specs()
    rec = monmod.recommend_workers(specs, backend=args.backend)
    print("서버 사양 기반 권장 동시 스캔 스레드 수")
    print("=" * 56)
    print(f"  논리 CPU    : {specs['cpu_count']} 개")
    print(f"  메모리      : 총 {_human(specs['mem_total_bytes'])} / "
          f"가용 {_human(specs['mem_avail_bytes'])}")
    print(f"  자원 수집   : {'psutil' if specs.get('have_psutil') else '/proc 폴백'}")
    print(f"  백엔드      : {rec['backend']}")
    print("-" * 56)
    print(f"  ▶ 권장 스레드 : {rec['recommended']}  (범위 {rec['min']}–{rec['max']})")
    print(f"  근거        : {rec['rationale']}")
    for n in rec["notes"]:
        print(f"   · {n}")
    print("=" * 56)
    print(f"  적용 예) python -m isilon_usage serve --workers {rec['recommended']}")
    print(f"          또는 설정 화면의 '동시 스캔 스레드'를 {rec['recommended']} 로 저장")

    # --benchmark: 실제 경로에서 후보 스레드 수로 짧게 시범 탐색해 처리량 비교.
    # 스레드를 메모리 2배 한도까지 단계적으로 올리며, 각 단계 결과를 즉시 출력한다.
    if getattr(args, "benchmark", None):
        from . import tuning as tunmod
        cands = None
        if args.candidates:
            cands = [c for c in args.candidates.split(",") if c.strip()]
        print("\n실측 보정(시범 탐색) — 단계별로 출력합니다(메모리 %.0f배 한도까지)…"
              % args.mem_factor)
        print(f"  대상   : {os.path.abspath(args.benchmark)}")
        print("-" * 64)
        print("  스레드 | 탐색 디렉터리 | 소요(s) | 초당 디렉터리 |  peak RSS  | mem×")
        print("-" * 64)

        def _on_result(r):
            print("  %6d | %12d | %7.2f | %12.1f | %7.1f MB | ×%.2f%s" % (
                r["workers"], r["discovered"], r["elapsed"], r["dirs_per_sec"],
                r["peak_rss_bytes"] / 1048576.0, r["mem_ratio"],
                "  ← 메모리 한도" if r.get("mem_stop") else ""))

        bench = tunmod.benchmark_workers(
            args.benchmark, candidates=cands, budget_sec=args.budget,
            mem_factor=args.mem_factor, on_result=_on_result)
        if not bench.get("ok"):
            print(f"  실패: {bench.get('error')}", file=sys.stderr)
            return 2
        print("-" * 64)
        print(f"  ▶ 실측 권장 스레드 : {bench['recommended']}")
        print(f"  {bench['note']}")
    return 0


def _parse_size(s) -> int:
    """'0', '4K', '1M', '10M', '2G' 등을 바이트로."""
    s = str(s).strip().upper().rstrip("B")
    mult = 1
    for suf, m in (("K", 1024), ("M", 1024 ** 2), ("G", 1024 ** 3), ("T", 1024 ** 4)):
        if s.endswith(suf):
            mult = m
            s = s[:-1]
            break
    try:
        return int(float(s) * mult)
    except (ValueError, OverflowError):   # 'abc'·nan → ValueError, inf·1e999 → OverflowError(예전엔 traceback)
        return None


def cmd_gentest(args: argparse.Namespace) -> int:
    from . import gentest as genmod
    size = _parse_size(args.size)
    if size is None:   # 예전엔 잘못된 크기를 조용히 0 바이트로 바꿔 만들었다(또는 inf 면 traceback)
        print(f"  거부: 파일 크기를 이해할 수 없습니다: {args.size!r} (예: 0, 4K, 1M, 2G)", file=sys.stderr)
        return 2
    ok, why, plan = genmod.validate(args.path, args.dirs, args.subdirs, args.files, size)
    print("테스트 데이터 생성")
    print(f"  대상: {plan['base']}")
    print(f"  계획: 디렉터리 {plan['total_dirs']:,}개 · 파일 {plan['total_files']:,}개 "
          f"· 용량 {_human(plan['total_bytes'])} (파일당 {_human(plan['file_size'])})")
    if not ok:
        print(f"  거부: {why}", file=sys.stderr)
        return 2
    if not args.yes:
        try:
            ans = input("  생성할까요? [y/N] ").strip().lower()
        except EOFError:
            ans = "n"
        if ans not in ("y", "yes"):
            print("  취소했습니다.")
            return 1
    t0 = time.time()
    res = genmod.generate(plan["base"], plan["n_dirs"], plan["n_subdirs"],
                          plan["n_files"], plan["file_size"])
    if not res.get("ok"):
        print(f"  실패: {res.get('error')}", file=sys.stderr)
        return 2
    print(f"  완료: 디렉터리 {res['created_dirs']:,} · 파일 {res['created_files']:,} "
          f"· {_human(res['written_bytes'])} ({time.time() - t0:.1f}s)")
    return 0


def cmd_stats(args: argparse.Namespace) -> int:
    data_dir = os.path.abspath(args.data_dir)
    if not os.path.exists(mgrmod.manager_db_path(data_dir)):   # 없는 폴더면 traceback 대신 안내(status 와 같게)
        print(f"관리 DB 가 없습니다: {mgrmod.manager_db_path(data_dir)} — --data-dir 를 확인하세요.", file=sys.stderr)
        return 2
    mconn = dbmod.connect(mgrmod.manager_db_path(data_dir))
    try:
        if args.scan:
            row = mgrmod.get_scan(mconn, args.scan)
        else:
            scans = mgrmod.list_scans(mconn)
            row = mgrmod.get_scan(mconn, scans[0]["id"]) if scans else None
    finally:
        mconn.close()
    if not row:   # 다른 명령(status·resume)과 같은 안내(26회차 점검)
        print("scan #%s 없음" % args.scan if args.scan else "아직 스캔이 없습니다.", file=sys.stderr)
        return 2
    if not os.path.exists(row["db_path"]):
        print("scan #%s 의 per-run DB 파일이 없습니다: %s" % (row["id"], row["db_path"]), file=sys.stderr)
        return 2
    conn = dbmod.connect(row["db_path"])
    try:
        rid = dbmod.latest_run_id(conn)
        print(f"분석 리포트 — scan #{row['id']}  {row['root_path']}")

        def _show(title, kind, limit, label=lambda k: k):
            print("\n  " + title)
            rows = dbmod.get_scan_stats(conn, rid, kind, limit=limit)
            if not rows:
                print("    (데이터 없음)")
            for r in rows:
                print("    %-30s %12s  %s개"
                      % (str(label(r["key"]))[:30], _human(r["bytes"]), format(r["files"], ",")))

        def _owner(uid):
            try:
                import pwd
                return "%s (uid %s)" % (pwd.getpwuid(int(uid)).pw_name, uid)
            except Exception:  # noqa: BLE001
                return "uid %s" % uid

        _show("🕒 파일 나이(수정 mtime 기준)", "age", 0)
        _show("🧊 마지막 접근 나이(atime 기준)", "atime_age", 0)
        try:
            from . import systune as sysmod
            ap = sysmod.atime_policy(dbmod.fs_text(row["root_path"]))
            if ap.get("reliable") is False:
                print("    ⚠ 대상 마운트가 noatime(%s) — atime 미갱신 → 위 atime 분포는 "
                      "신뢰 불가(mtime 참고)." % (ap.get("mount") or ""))
            elif ap.get("opt") == "relatime":
                print("    · 마운트 relatime — atime은 하루 단위로 거칠게 갱신(콜드 판별엔 사용 가능).")
        except Exception:  # noqa: BLE001
            pass
        _show("👤 소유자별 사용량 Top", "owner", 20, _owner)
        _show("🗂 확장자별 사용량 Top", "ext", 20)
        _show("📏 파일 크기별 분포", "size", 20)

        print("\n  🐘 최대 파일 Top")
        tops = dbmod.get_top_files(conn, rid, limit=args.top)
        if not tops:
            print("    (데이터 없음)")
        for f in tops:
            when = time.strftime("%Y-%m-%d", time.localtime(f["mtime"])) if f["mtime"] else "—"
            acc = time.strftime("%Y-%m-%d", time.localtime(f["atime"])) if f.get("atime") else "—"
            print("    %12s  %s  (수정 %s, 접근 %s, uid %s)"
                  % (_human(f["bytes"]), f["path"], when, acc, f["uid"]))
    finally:
        conn.close()
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="isilon_usage",
        description="아이실론 등 초대용량 NAS 의 디렉터리별 사용량을 메모리 최소로 "
                    "조사하고 웹 대시보드로 진행 상황을 보여주는 도구.",
    )
    p.add_argument("--version", action="version",
                   version=f"isilon_usage {__version__} (schema {SCHEMA_VERSION})")
    sub = p.add_subparsers(dest="cmd")
    sub.required = True   # add_subparsers(required=) 는 3.7+ 이라 속성으로 설정(3.6 호환)

    pr = sub.add_parser("run", help="초기 스캔 + 대시보드 실행(웹에서 추가 스캔도 가능)")
    pr.add_argument("path", help="조사할 루트 디렉터리")
    _add_scan_opts(pr)
    pr.add_argument("--mount-base", action="append", default=[],
                    help="웹에서 스캔을 허용할 경로(여러 번 지정 가능). 예: 마운트 지점")
    pr.add_argument("--lock-settings", action="store_true",
                    help="웹에서 설정 편집을 막음(읽기 전용)")
    pr.add_argument("--reset-settings", action="store_true",
                    help="기존 settings.json 을 현재 CLI 옵션 값으로 덮어씀")
    pr.add_argument("--api-token", default="",
                    help="포탈 복제(/api/dbexport) 인증 토큰을 초기 설정으로 시드(신규 설치 시)")
    pr.add_argument("--host", default="0.0.0.0")
    pr.add_argument("--port", type=int, default=8765)
    pr.set_defaults(func=cmd_run)

    ps = sub.add_parser("scan", help="스캔만 수행(대시보드 없이)")
    ps.add_argument("path", help="조사할 루트 디렉터리")
    _add_scan_opts(ps)
    ps.set_defaults(func=cmd_scan)

    pv = sub.add_parser("serve", help="대시보드 실행 + 웹에서 디렉터리 지정 스캔(권장)")
    pv.add_argument("--data-dir", default=DEFAULT_DATA_DIR,
                    help="manager.db + scans/ 상위 폴더 (기본: %(default)s)")
    pv.add_argument("--mount-base", action="append", default=[],
                    help="웹에서 스캔을 허용할 경로(여러 번 지정 가능). 예: /mnt/isilon")
    pv.add_argument("--backend", choices=["native", "du"], default="native",
                    help="웹 스캔 기본 백엔드")
    pv.add_argument("--size-mode", choices=["disk", "apparent"], default="disk")
    pv.add_argument("--one-file-system", "-x", action="store_true")
    pv.add_argument("--batch-size", type=int, default=500)
    pv.add_argument("--workers", type=int, default=4,
                    help="동시 스캔 스레드 수(디렉터리 병렬, 웹 스캔 기본값, NFS 가속)")
    pv.add_argument("--sample-interval", type=float, default=2.0)
    pv.add_argument("--lock-settings", action="store_true",
                    help="웹에서 설정 편집을 막음(읽기 전용)")
    pv.add_argument("--reset-settings", action="store_true",
                    help="기존 settings.json 을 현재 CLI 옵션 값으로 덮어씀")
    pv.add_argument("--api-token", default="",
                    help="포탈 복제(/api/dbexport) 인증 토큰을 초기 설정으로 시드(신규 설치 시)")
    pv.add_argument("--host", default="0.0.0.0")
    pv.add_argument("--port", type=int, default=8765)
    pv.set_defaults(func=cmd_serve)

    pst = sub.add_parser("status", help="전체 관리 개요 + 스캔 상태를 콘솔에 출력")
    pst.add_argument("--data-dir", default=DEFAULT_DATA_DIR,
                     help="manager.db + scans/ 상위 폴더 (기본: %(default)s)")
    pst.add_argument("--scan", type=int, default=None,
                     help="상세를 볼 scan id(기본: 진행중/최신 스캔)")
    pst.set_defaults(func=cmd_status)

    prp = sub.add_parser("reset-password", help="관리 비밀번호 초기화 — 새 임시 비밀번호를 info.MD 에 기록")
    prp.add_argument("--data-dir", default=DEFAULT_DATA_DIR)
    prp.add_argument("--info-dir", default=None,
                     help="info.MD 를 쓸 폴더(기본: 서버가 마지막으로 기록한 폴더, 없으면 현재 폴더)")
    prp.add_argument("--portal", action="store_true",
                     help="중앙 포탈의 비밀번호를 초기화(portal_settings.json · portal_info.MD)")
    prp.set_defaults(func=cmd_reset_password)

    ppr = sub.add_parser("prune", help="오래된 스캔 정리(per-run DB 삭제)")
    ppr.add_argument("--data-dir", default=DEFAULT_DATA_DIR)
    ppr.add_argument("--keep-per-root", type=int, default=None,
                     help="루트별로 최신 N개만 보관")
    ppr.add_argument("--older-than-days", type=float, default=None,
                     help="N일보다 오래된 완료/오류 스캔 삭제")
    ppr.set_defaults(func=cmd_prune)

    ppa = sub.add_parser("partial", help="멈춘(일시정지/오류) 스캔의 지금까지 자료로 재귀 합계(하한값) 계산"
                                          "(행 status 는 바꾸지 않아 재개하면 완전 집계가 다시 계산)")
    ppa.add_argument("scan", type=int, help="부분 집계할 scan id(일시정지/오류 상태)")
    ppa.add_argument("--data-dir", default=DEFAULT_DATA_DIR)
    ppa.set_defaults(func=cmd_partial)

    prs = sub.add_parser("resume", help="중단된 스캔 이어하기")
    prs.add_argument("scan", type=int, help="재개할 scan id")
    prs.add_argument("--data-dir", default=DEFAULT_DATA_DIR)
    prs.set_defaults(func=cmd_resume)

    pan = sub.add_parser("analyze", help="대상 분석 — 디렉터리 깊이 구조만 빠르게 측정"
                                         "(풀스캔 전 fold-depth 결정용)")
    pan.add_argument("path", help="분석할 대상 경로")
    pan.add_argument("--max-depth", type=int, default=0,
                     help="이 깊이까지만 측정(0=무제한). 거대 트리 빠른 컷")
    pan.add_argument("--limit", type=int, default=0,
                     help="디렉터리 이만큼 방문하면 중단(0=무제한)")
    pan.add_argument("--timeout", type=float, default=0.0,
                     help="이 초만큼 지나면 중단(0=무제한). 빠른 추정에 유용")
    pan.add_argument("--workers", type=int, default=4, help="동시 디렉터리 워커 수")
    pan.add_argument("--json", action="store_true", help="결과를 JSON 으로 출력")
    pan.set_defaults(func=cmd_analyze)

    ptc = sub.add_parser("tunecheck", help="튜닝 점검 — OS 커널/마운트 설정 분석"
                                           "(NFS nconnect·RPC 슬롯·캐시 등)")
    ptc.add_argument("path", nargs="?", default=None, help="대상 경로(NFS 마운트 식별용, 선택)")
    ptc.add_argument("--data-dir", default=DEFAULT_DATA_DIR)
    ptc.add_argument("--json", action="store_true", help="결과를 JSON 으로 출력")
    ptc.add_argument("--apply-sysctls", action="store_true",
                     help="런타임 sysctl 권장값 처리(기본 미리보기; 실제 적용은 --apply 와 root)")
    ptc.add_argument("--apply", action="store_true",
                     help="--apply-sysctls 와 함께: 실제로 sysctl 적용(root 필요)")
    ptc.set_defaults(func=cmd_tunecheck)

    pps = sub.add_parser("pscan", help="[PoC] 멀티프로세스 병렬 스캔"
                                       "(GIL/단일 락 회피 — 프로세스 수만큼 확장)")
    pps.add_argument("path", help="스캔할 루트 경로")
    pps.add_argument("--processes", "-P", type=int, default=4, help="동시 프로세스 수")
    pps.add_argument("--threads", "-T", type=int, default=1,
                     help="프로세스당 스레드 수(>1=2단 병렬, 고지연 NAS 왕복 은닉). "
                          "bench_walk 로 고른 값 사용(예: 8)")
    pps.add_argument("--size-mode", choices=["disk", "apparent"], default="disk")
    pps.add_argument("--node-mount", action="append", default=None,
                     help="분산 마운트: 같은 저장소를 다른 노드로 마운트한 경로(여러 번 지정). 마운트 지점(/mnt/n1)을 "
                          "주면 스캔 경로와 같은 폴더를 그 안에서 찾고, 확인된 것만 써서 한가한 마운트에 나눠 훑는다")
    pps.add_argument("--one-file-system", "-x", action="store_true",
                     help="다른 파일시스템(하위 마운트)으로 넘어가지 않음(native 의 -x 와 같음)")
    pps.add_argument("--no-hardlink-dedup", action="store_true",
                     help="하드링크를 링크마다 용량에 셈(기본은 inode 당 한 번 — native 와 같음)")
    pps.add_argument("--exclude", action="append", default=None, metavar="DIR",
                     help="스캔에서 뺄 디렉터리(여러 번 지정, scan 과 같은 규칙)")
    pps.add_argument("--exclude-contains", action="append", default=None, metavar="WORD",
                     help="이름에 이 단어가 든 폴더를 뺀다(여러 번 지정)")
    pps.add_argument("--compare", action="store_true",
                     help="프로세스 1·2·4·8 로 확장성(처리량) 비교")
    pps.add_argument("--json", action="store_true", help="결과를 JSON 으로 출력")
    pps.set_defaults(func=cmd_pscan)

    aps = sub.add_parser("autotune", help="새 경로의 최적 프로세스×스레드를 실측으로 측정"
                                          "(읽기 전용 — 본 스캔 전 자동 선택용)")
    aps.add_argument("path", help="측정할 루트 경로")
    aps.add_argument("--secs", type=float, default=8.0, help="후보별 측정 시간(초, 기본 8)")
    aps.add_argument("--procs", "-P", type=int, default=8, help="시험할 최대 프로세스 수")
    aps.add_argument("--threads", "-T", type=int, default=8, help="시험할 프로세스당 스레드 수")
    aps.add_argument("--size-mode", choices=["disk", "apparent"], default="disk")
    aps.add_argument("--json", action="store_true", help="결과를 JSON 으로 출력")
    aps.set_defaults(func=cmd_autotune)

    prm = sub.add_parser("rmlist", help="내보낸 목록(경로 목록·표, .gz/.zip)으로 파일 지우기 — 검증(dry run) · 아스키 모니터 · 긴급 중단",
                         description="찾은 목록을 내보낸 파일을 읽어 그 파일들을 지운다. 터미널에서 그냥 실행하면 메뉴가 열린다. "
                                     "먼저 --dry-run 으로 검증하고, --delete 로 지운다(작업은 SSH 가 끊겨도 계속 돈다).")
    rmlistmod.add_arguments(prm)
    prm.set_defaults(func=rmlistmod.cli_main)

    pck = sub.add_parser("check", help="내용 점검 — 폴더의 파일이 확장자가 말하는 형식과 같은지(글인지 · 압축이 온전한지 · 암호가 걸렸는지)",
                         description="정한 폴더 아래 파일의 내용을 읽어 확장자가 말하는 형식과 같은지 보고, 확장자마다 몇 개가 "
                                     "의심스러운지 찍는다. 파일을 고치거나 지우지 않는다. 끝 코드: 0 의심 없음 · 1 의심 있음 · 2 오류.")
    checkmod.add_arguments(pck)
    pck.set_defaults(func=checkmod.cli_main)

    pvr = sub.add_parser("version", help="버전/환경 정보 출력")
    pvr.set_defaults(func=cmd_version)

    ptu = sub.add_parser("tune", help="서버 사양을 보고 권장 동시 스캔 스레드 수 계산")
    ptu.add_argument("--backend", choices=["native", "du"], default="native",
                     help="대상 백엔드(기본: native)")
    ptu.add_argument("--benchmark", metavar="PATH", default=None,
                     help="이 경로에서 후보 스레드 수로 짧게 시범 탐색해 실측 처리량 비교")
    ptu.add_argument("--candidates", default=None,
                     help="시범할 스레드 후보(쉼표, 기본 8,16,32)")
    ptu.add_argument("--budget", type=float, default=5.0,
                     help="후보당 측정 시간(초, 기본 5)")
    ptu.add_argument("--mem-factor", type=float, default=2.0,
                     help="스레드를 올릴 때 시작 대비 RSS 이 배수에 도달하면 중단(기본 2배)")
    ptu.set_defaults(func=cmd_tune)

    pg = sub.add_parser("gentest", help="테스트용 샘플 디렉터리/파일 생성")
    pg.add_argument("path", help="생성할 대상 디렉터리")
    pg.add_argument("--dirs", type=int, default=10, help="대상에 만들 디렉터리 수(기본 10)")
    pg.add_argument("--subdirs", type=int, default=5,
                    help="각 디렉터리의 하위 디렉터리 수(기본 5)")
    pg.add_argument("--files", type=int, default=10, help="각 폴더의 파일 수(기본 10)")
    pg.add_argument("--size", default="1K", help="파일 크기(예: 0, 4K, 1M, 10M; 기본 1K)")
    pg.add_argument("-y", "--yes", action="store_true", help="확인 없이 바로 생성")
    pg.set_defaults(func=cmd_gentest)

    pst2 = sub.add_parser("stats", help="분석 리포트(파일 나이/소유자/확장자/최대 파일) 콘솔 출력")
    pst2.add_argument("--data-dir", default=DEFAULT_DATA_DIR)
    pst2.add_argument("--scan", type=int, default=None, help="스캔 id(생략 시 최신)")
    pst2.add_argument("--top", type=int, default=10, help="최대 파일 표시 개수(기본 10)")
    pst2.set_defaults(func=cmd_stats)

    ppo = sub.add_parser("portal", help="글로벌 통합 포탈(HQ) — 여러 DC 를 한 화면에서 조망")
    ppo.add_argument("--data-dir", default=DEFAULT_DATA_DIR,
                     help="portal_nodes.json + replicas/ 상위 폴더 (기본: %(default)s)")
    ppo.add_argument("--host", default="0.0.0.0")
    ppo.add_argument("--port", type=int, default=8800)
    ppo.set_defaults(func=cmd_portal)

    return p


_JSON_STDOUT = None   # --json 일 때 진짜 표준출력(나머지 안내·진행 표시는 표준에러로)


def _emit_json(obj) -> None:
    import json
    out = _JSON_STDOUT or sys.stdout
    # 표준 출력이 UTF-8 이 아니면 \uXXXX 로(유효한 JSON) — backslashreplace 의 \xe9 는 JSON 이스케이프가 아니라 깨졌다(34회차 점검)
    enc = str(getattr(out, "encoding", "") or "").lower().replace("-", "").replace("_", "")
    out.write(json.dumps(obj, ensure_ascii=(enc != "utf8"), indent=2) + "\n")
    out.flush()


def main(argv: Optional[List[str]] = None) -> int:
    # 비 UTF-8 경로를 출력하다 UnicodeEncodeError 로 죽어, 이미 등록된 스캔이 '탐색 중'으로 남았다(33회차 점검) —
    # 표준 출력·오류가 인코딩 못 하는 글자는 \x.. 로 적고 계속한다(3.7+; 3.6 은 그대로)
    for _st in (sys.stdout, sys.stderr):
        try:
            _st.reconfigure(errors="backslashreplace")
        except (AttributeError, ValueError, OSError):
            pass
    parser = build_parser()
    args = parser.parse_args(argv)
    # 숫자 인자 범위 — 예전엔 --workers 99999999999 로 메모리 부족 종료(스캔이 '진행 중'으로 남음), -3·0 이 조용히
    # 받아들여졌다(26회차 점검). 이상한 값은 시작 전에 막는다.
    for _k, _lo, _hi in (("workers", 1, 1024), ("processes", 1, 1024), ("threads", 1, 256), ("procs", 1, 1024)):
        _v = getattr(args, _k, None)
        if isinstance(_v, int) and not (_lo <= _v <= _hi):
            parser.error("--%s 는 %d~%d 사이여야 합니다(받은 값: %d)" % (_k, _lo, _hi, _v))
    _v = getattr(args, "secs", None)
    if isinstance(_v, float) and not (1.0 <= _v <= 3600.0):
        parser.error("--secs 는 1~3600 초여야 합니다(받은 값: %g)" % _v)
    for _k in ("max_depth", "fold_depth"):     # 음수 깊이는 아무것도 세지 않고 '깊이 -1 에서 멈춤'으로 끝났다(30회차 점검)
        _v = getattr(args, _k, None)
        if isinstance(_v, int) and _v < 0:
            parser.error("--%s 는 0 이상이어야 합니다(받은 값: %d)" % (_k.replace("_", "-"), _v))
    _v = getattr(args, "keep_per_root", None)
    if isinstance(_v, int) and _v < 1:
        parser.error("--keep-per-root 는 1 이상이어야 합니다(받은 값: %d)" % _v)
    if not getattr(args, "json", False):
        return args.func(args)
    # --json: 표준출력에는 JSON 만 — 머리말·'\r' 진행 표시가 섞여 json.load 가 실패했다(18회차 점검)
    global _JSON_STDOUT
    _JSON_STDOUT, saved = sys.stdout, sys.stdout
    sys.stdout = sys.stderr
    try:
        return args.func(args)
    finally:
        sys.stdout = saved
        _JSON_STDOUT = None
