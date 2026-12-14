#!/usr/bin/env python3
"""2.18.1 회귀 — pscan 여러 개를 함께 돌릴 때 스캔이 '집계 중'에서 영영 멈추던 것.

2.18.0 을 푸시한 CI(파이썬 3.13)에서 서로 다른 경로의 pscan 셋을 함께 돌리는 테스트가 멈췄다. 로컬에서 되풀이해
재현(66번에 3번)하고 멈춘 워커의 스택을 찍어 보니: 워커가 일을 다 끝내고 나가는 길(threading._shutdown)에서
concurrent.futures.process._python_exit → _ThreadWakeup.wakeup 의 잠금을 영영 기다렸다. 파이썬 3.9+ 는 프로세스가 끝날 때
'알고 있는 프로세스 풀'을 모두 깨우는데, fork 된 워커는 그 목록과 잠금을 부모에게서 그대로 물려받는다 — 부모에 다른
스캔의 풀이 있고 그 스캔의 스레드가 잠금을 쥔 순간 fork 되면, 워커 안의 잠금은 영영 풀리지 않는다.

  A  매번 재현: 다른 풀(다른 스캔 흉내)의 깨우기 잠금을 이 테스트가 쥔 채로 pscan 을 돌린다 — 고치기 전 코드는 워커가
     반드시 멈추고(코디네이터가 워커를 기다리다 끝나지 않음), 고친 코드는 끝까지 맞게 센다
  B  고친 자리: fork 처리(register_at_fork)가 물려받은 목록을 비운다 · 이미 불러온 모듈일 때만
  C  문서
"""
import multiprocessing
import os
import re
import shutil
import signal
import sys
import tempfile
import threading
import time

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, REPO)

from isilon_usage import __version__                    # noqa: E402
from isilon_usage import pscan                          # noqa: E402


def _read(name, base=None) -> str:
    with open(os.path.join(base or os.path.join(REPO, "isilon_usage"), name), encoding="utf-8") as fh:
        return fh.read()


def _kids() -> list:
    """이 프로세스의 자식 프로세스 번호들(리눅스 /proc)."""
    me, out = os.getpid(), []
    for p in os.listdir("/proc"):
        if p.isdigit():
            try:
                with open("/proc/%s/stat" % p) as fh:
                    if int(fh.read().rsplit(")", 1)[1].split()[1]) == me:
                        out.append(int(p))
            except (OSError, ValueError, IndexError):
                pass
    return out


def check_a_deadlock() -> None:
    import concurrent.futures.process as cfp
    from concurrent.futures import ProcessPoolExecutor
    ctx = multiprocessing.get_context("fork")
    try:
        other = ProcessPoolExecutor(max_workers=1, mp_context=ctx)   # 함께 도는 다른 스캔의 풀
    except TypeError:           # 파이썬 3.6 — mp_context 가 없다(이 길도 없다: 자식에서 끝날 때 풀을 깨우지 않는다)
        print("A (건너뜀 — 이 파이썬 %s 에는 이 길이 없다: mp_context 없음)" % sys.version.split()[0])
        return
    assert other.submit(int, 7).result(timeout=60) == 7               # 관리 스레드와 깨우기 목록이 생긴다
    wk = getattr(other, "_executor_manager_thread_wakeup", None)
    lock = getattr(wk, "_lock", None)
    tw = getattr(cfp, "_threads_wakeups", None)
    if lock is None or tw is None:
        # 파이썬 3.6 · 3.8: 깨우기에 잠금이 없거나(3.8) 끝날 때 자식에서 이 정리를 돌지 않는다(3.6 — atexit) — 이 길이 없다
        other.shutdown()
        print("A (건너뜀 — 이 파이썬 %s 에는 이 길이 없다: 깨우기 잠금 없음)" % sys.version.split()[0])
        return
    assert any(v is wk for v in tw.values())
    d = tempfile.mkdtemp(prefix="iu2181a_")
    try:
        root = os.path.join(d, "t")
        for a in range(6):
            for b in range(5):
                dd = os.path.join(root, "d%d" % a, "s%d" % b)
                os.makedirs(dd)
                for k in range(20):
                    with open(os.path.join(dd, "f%d" % k), "wb") as fh:
                        fh.write(b"x" * k)
        res = {}

        def run():
            try:
                res["r"] = pscan.parallel_scan(root, processes=3, size_mode="apparent", spill_secs=0)
            except BaseException as e:  # noqa: BLE001
                res["e"] = e
        lock.acquire()          # 다른 스캔의 스레드가 깨우기 잠금을 쥔 순간 — 이때 fork 된 워커는 잠긴 잠금을 물려받는다
        try:
            t = threading.Thread(target=run, daemon=True)
            t0 = time.time()
            t.start()
            t.join(60)
            hung = t.is_alive()
        finally:
            lock.release()
        if hung:                # 고치기 전 코드: 워커 안의 잠금은 부모가 풀어도 풀리지 않는다 — 치우고 실패로 알린다
            for k in _kids():
                try:
                    os.kill(k, signal.SIGKILL)
                except OSError:
                    pass
            t.join(30)
            raise AssertionError("pscan 이 60초 안에 끝나지 않았다 — 워커가 다른 풀의 깨우기 잠금에서 멈춤")
        assert "e" not in res, res.get("e")
        r = res["r"]
        assert r["total_files"] == 6 * 5 * 20 and not r.get("failed_units"), (r["total_files"], r.get("failed_units"))
        took = time.time() - t0
    finally:
        other.shutdown()
        shutil.rmtree(d, ignore_errors=True)
    print("A 다른 풀의 깨우기 잠금을 쥔 채로 pscan: %.2f초에 끝남 · 600개 맞게 셈(고치기 전 코드는 워커가 멈춤)" % took)


def check_b_source() -> None:
    src = _read("pscan.py")
    assert "os.register_at_fork(after_in_child=_after_fork_child)" in src
    body = src.split("def _after_fork_child", 1)[1].split("\n\n", 1)[0]
    assert "_reset_slot_lock()" in body and "_forget_parent_pools()" in body
    fp = src.split("def _forget_parent_pools", 1)[1].split("\ndef ", 1)[0]
    assert 'sys.modules.get("concurrent.futures.process")' in fp and "import concurrent" not in fp   # fork 처리 안에서 import 안 함
    assert "_threads_wakeups" in fp and ".clear()" in fp
    # 이 프로세스에서 직접: 목록에 무언가 있을 때 비우는지(자식에서 하는 일을 여기서 불러 본다 — 부모 것은 되돌려 놓는다)
    import concurrent.futures.process as cfp
    tw = getattr(cfp, "_threads_wakeups", None)
    if tw is not None:
        saved = dict(tw)
        try:
            dummy = threading.Thread(target=lambda: None)
            tw[dummy] = object()
            pscan._forget_parent_pools()
            assert len(tw) == 0
        finally:
            for k, v in saved.items():
                tw[k] = v
    print("B 고친 자리: fork 처리가 물려받은 풀 목록을 비움 · fork 처리 안에서 import 하지 않음")


def check_c_docs() -> None:
    assert tuple(int(v) for v in __version__.split(".")[:3]) >= (2, 18, 1), __version__
    ch = _read("CHANGELOG.md", REPO)
    sec = ch.split("## [2.18.1]", 1)[1].split("\n## [", 1)[0]
    for w in ("_python_exit", "fork", "집계 중", "66", "180"):
        assert w in sec, w
    assert re.search(r"2\.18\.1", _read("docs/PROMPT_HISTORY.md", REPO))
    print("C 문서: CHANGELOG(원인 · 재현 빈도 · 고친 뒤 되풀이) · 요청 기록")


def main() -> int:
    check_b_source()
    check_a_deadlock()
    check_c_docs()
    print("\n2.18.1 회귀: 전부 통과")
    return 0


if __name__ == "__main__":
    sys.exit(main())
