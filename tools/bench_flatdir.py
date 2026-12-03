#!/usr/bin/env python3
"""거대 디렉터리(한 폴더에 파일 수백만 개)를 나눠 훑으면 얼마나 빨라지는지 재는 도구 — 읽기 전용.

한 폴더의 '목록 읽기'는 순서대로만 진행돼 나눌 수 없다. 하지만 파일마다 하는 stat(크기 조회)은 나눌 수 있다:
  ① 한 프로세스가 '이름만' 읽는다(stat 하지 않음)
  ② 이름을 묶음으로 나눠 여러 프로세스(와 여러 노드 마운트)가 stat 한다
이 도구는 실제 폴더에서 표본만 재서 — ①의 속도, 지금 방식(한 프로세스가 차례로 stat)의 속도, ②의 속도 —
엔진에 이 방식을 넣었을 때 얻을 수 있는 향상을 미리 알려 준다. 파일을 만들거나 바꾸지 않는다.

사용:
  python3 tools/bench_flatdir.py <디렉터리>
  python3 tools/bench_flatdir.py <디렉터리> --processes 16 --mount /mnt/n1/<같은 폴더> --mount /mnt/n2/<같은 폴더>
  python3 tools/bench_flatdir.py <디렉터리> --list-all        # 목록 전체를 읽어 파일 수와 전체 예상 시간까지

표본은 서로 겹치지 않는 이름으로 잰다(앞에서 stat 한 파일이 캐시 덕을 보지 않게). 그래도 목록을 읽을 때 속성이
함께 실려 오는 마운트(readdirplus)에서는 stat 이 이미 빠르다 — 그 경우 '나눠도 효과가 작다'는 것이 측정 결과다.
"""

import argparse
import os
import stat as _stat
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


def _stat_chunk(task):
    """(디렉터리, 이름들) → (파일 수, 용량, 하위 폴더 수, 오류 수). 워커 프로세스에서 돈다."""
    d, names = task
    n = b = nd = err = 0
    for nm in names:
        try:
            st = os.lstat(os.path.join(d, nm))
        except OSError:
            err += 1
            continue
        if _stat.S_ISDIR(st.st_mode):
            nd += 1
        else:
            n += 1
            b += st.st_blocks * 512
    return n, b, nd, err


def _fmt(n):
    return "{:,}".format(int(n))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="거대 디렉터리를 나눠 훑을 때의 효과를 표본으로 잰다(읽기 전용).")
    ap.add_argument("path", help="재 볼 디렉터리(파일이 아주 많은 한 폴더)")
    ap.add_argument("--processes", "-P", type=int, default=16, help="나눠 훑을 프로세스 수(기본 16)")
    ap.add_argument("--seq", type=int, default=20000, help="지금 방식(차례로 stat)으로 잴 표본 파일 수(기본 20,000)")
    ap.add_argument("--sample", type=int, default=200000, help="나눠 훑기로 잴 표본 파일 수(기본 200,000)")
    ap.add_argument("--chunk", type=int, default=2000, help="한 묶음의 이름 수(기본 2,000)")
    ap.add_argument("--mount", action="append", default=None,
                    help="같은 폴더를 가리키는 다른 노드 마운트 경로(여러 번 지정 — 묶음을 번갈아 맡긴다)")
    ap.add_argument("--list-all", action="store_true", help="목록을 끝까지 읽어 전체 이름 수·전체 예상 시간도 낸다")
    args = ap.parse_args(argv)

    d = os.path.abspath(args.path)
    if not os.path.isdir(d):
        print("오류: 디렉터리가 아니거나 접근할 수 없습니다: %s" % d, file=sys.stderr)
        return 2
    procs = max(1, int(args.processes))
    want = max(1, args.seq) + max(1, args.sample)

    # 같은 폴더로 확인된 마운트만 쓴다(다른 폴더를 주면 다른 파일을 재게 된다)
    dirs = [d]
    for m in (args.mount or []):
        m = os.path.abspath(m)
        try:
            from isilon_usage import mounts as mountsmod
            ok, why = mountsmod.same_dir(d, m)
        except Exception as exc:  # noqa: BLE001
            ok, why = False, str(exc)
        if ok and m not in dirs:
            dirs.append(m)
        elif not ok:
            print("  ⚠ %s 는 쓰지 않습니다 — %s" % (m, why), file=sys.stderr)

    print("거대 디렉터리 나눠 훑기 측정 — %s" % d)
    print("-" * 64)

    # ① 이름만 읽기(stat 하지 않는다 — is_dir()/stat() 를 부르지 않고 이름만 모은다)
    names = []
    total = 0
    t0 = time.time()
    with os.scandir(d) as it:
        for e in it:
            total += 1
            if len(names) < want:
                names.append(e.name)
            elif not args.list_all:
                break
    t_list = max(1e-9, time.time() - t0)
    list_rate = total / t_list
    print("① 이름만 읽기        : %s개 · %.1f초 · %s 개/초%s" % (
        _fmt(total), t_list, _fmt(list_rate), "" if args.list_all else "  (표본만큼만 읽음 — 전체는 --list-all)"))
    if len(names) < 100:
        print("   이름이 %d개뿐이라 잴 것이 없습니다(거대 디렉터리가 아닙니다)." % len(names))
        return 0

    seq_n = min(max(1, args.seq), len(names) // 4 or 1)
    seq_names, par_names = names[:seq_n], names[seq_n:]

    # ② 지금 방식: 한 프로세스가 차례로 stat
    t0 = time.time()
    n1, b1, nd1, e1 = _stat_chunk((d, seq_names))
    t_seq = max(1e-9, time.time() - t0)
    seq_rate = len(seq_names) / t_seq
    print("② 지금 방식(차례로)  : %s개 · %.1f초 · %s 개/초" % (_fmt(len(seq_names)), t_seq, _fmt(seq_rate)))

    # ③ 나눠 훑기: 묶음을 프로세스들(과 마운트들)에 나눠 stat
    chunk = max(100, int(args.chunk))
    tasks = [(dirs[i % len(dirs)], par_names[j:j + chunk]) for i, j in enumerate(range(0, len(par_names), chunk))]
    import multiprocessing
    try:
        ctx = multiprocessing.get_context("fork")
    except (ValueError, AttributeError):
        ctx = multiprocessing
    t0 = time.time()
    pool = ctx.Pool(processes=min(procs, max(1, len(tasks))))
    try:
        res = list(pool.imap_unordered(_stat_chunk, tasks))
    finally:
        pool.close()
        pool.join()
    t_par = max(1e-9, time.time() - t0)
    par_rate = len(par_names) / t_par
    print("③ 나눠 훑기          : %s개 · %.1f초 · %s 개/초  (프로세스 %d개%s)" % (
        _fmt(len(par_names)), t_par, _fmt(par_rate), min(procs, max(1, len(tasks))),
        " · 마운트 %d개" % len(dirs) if len(dirs) > 1 else ""))
    errs = e1 + sum(r[3] for r in res)
    subdirs = nd1 + sum(r[2] for r in res)
    print("   표본 안의 하위 폴더 %s개 · 읽기 오류 %s개" % (_fmt(subdirs), _fmt(errs)))
    print("-" * 64)

    # 해석 — 숫자가 말하는 것만
    gain = par_rate / seq_rate if seq_rate > 0 else 0.0
    print("결과: 나눠 훑기는 지금 방식의 %.1f배입니다." % gain)
    if gain >= 2.0:
        print("  → 이 폴더는 파일마다 하는 stat 이 시간을 쓰고 있습니다. 나눠 훑으면 효과가 있습니다.")
    elif gain >= 1.2:
        print("  → 효과가 조금 있습니다. 프로세스 수나 마운트 수를 바꿔 다시 재 보세요.")
    else:
        print("  → 나눠도 효과가 거의 없습니다. stat 이 이미 빠르거나(목록에 속성이 함께 실려 옴) 서버 CPU·NAS 가 한계입니다.")
    if list_rate < par_rate:
        print("  → 이름 읽기(%s 개/초)가 나눠 훑기보다 느립니다 — 이 방식으로 줄일 수 있는 한계는 이름 읽기 속도입니다."
              % _fmt(list_rate))
    if args.list_all and total > 0:
        now = total / seq_rate if seq_rate > 0 else 0
        new = t_list + (total / par_rate if par_rate > 0 else 0)
        print("전체 %s개 예상: 지금 방식 약 %s초 → 이름 읽기 + 나눠 훑기 약 %s초" % (_fmt(total), _fmt(now), _fmt(new)))
    print("(표본 측정입니다 — 다른 시간대·다른 폴더에서는 다를 수 있습니다. 읽기만 했습니다.)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
