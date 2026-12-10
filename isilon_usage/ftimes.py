"""ftimes — 파일의 '생성된 시각'(birth time) 읽기(2.5.0, 파일 찾기의 기간 조건).

리눅스의 ``os.stat`` 은 생성 시각을 주지 않는다(``st_ctime`` 은 '변경된 시각' — 내용·이름·권한이 마지막으로 바뀐 때).
생성 시각은 ``statx`` 로만 읽을 수 있고, 그것도 파일 시스템이 알려 줄 때만이다(NFS v3 에는 그 항목 자체가 없다).
그래서 여기서는 ``statx`` 를 직접 부르고, 못 읽으면 None 을 돌려준다 — 부르는 쪽이 '알 수 없음'으로 다룬다.

부르는 길: glibc 의 ``statx`` (2.28+) → 없으면 x86_64·aarch64 에서만 시스템 호출 번호로(번호가 확실한 두 구조만 —
다른 구조에서 번호를 짐작해 부르지 않는다). 둘 다 안 되면 지원하지 않는 것으로 본다.
"""

import errno
import os
import platform
import struct
import threading

try:                             # ctypes 가 없는 파이썬(일부 축소 빌드)에서도 이 모듈은 읽혀야 한다 — 그때는 '지원하지 않음'
    import ctypes
except Exception:  # noqa: BLE001
    ctypes = None

AT_FDCWD = -100
AT_SYMLINK_NOFOLLOW = 0x100
STATX_BTIME = 0x800
_BUF = 256                       # struct statx 크기
_OFF_MASK = 0                    # __u32 stx_mask
_OFF_BTIME = 80                  # struct statx_timestamp stx_btime { __s64 tv_sec; __u32 tv_nsec; __s32 pad; }
_SYSCALL_NR = {"x86_64": 332, "amd64": 332, "aarch64": 291, "arm64": 291}

_lock = threading.Lock()
_call = [None, False]            # [부르는 함수 또는 None, 준비했는가]
_tls = threading.local()


def _prepare():
    """statx 를 부르는 함수(path bytes, buf) → 0 이면 성공. 쓸 수 없으면 None."""
    if ctypes is None:
        return None
    try:
        libc = ctypes.CDLL(None, use_errno=True)
    except (OSError, TypeError):
        return None
    fn = getattr(libc, "statx", None)
    if fn is not None:
        try:
            fn.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_uint, ctypes.c_char_p]
            fn.restype = ctypes.c_int
            return lambda p, buf: fn(AT_FDCWD, p, AT_SYMLINK_NOFOLLOW, STATX_BTIME, buf)
        except (AttributeError, TypeError):
            pass
    nr = _SYSCALL_NR.get(platform.machine().lower())
    sc = getattr(libc, "syscall", None)
    if nr is None or sc is None:
        return None
    try:
        sc.argtypes = [ctypes.c_long, ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_uint, ctypes.c_char_p]
        sc.restype = ctypes.c_long
    except (AttributeError, TypeError):
        return None
    return lambda p, buf: sc(nr, AT_FDCWD, p, AT_SYMLINK_NOFOLLOW, STATX_BTIME, buf)


def _fn():
    if not _call[1]:
        with _lock:
            if not _call[1]:
                try:
                    _call[0] = _prepare() if os.name == "posix" else None
                except Exception:  # noqa: BLE001 — 준비 실패는 '지원하지 않음'
                    _call[0] = None
                _call[1] = True
    return _call[0]


def btime_ns(path):
    """파일(링크는 따라가지 않는다)의 생성 시각(나노초, int) / 알 수 없으면 None. 예외를 내지 않는다.
    기간 비교는 이 값으로 한다 — 초를 소수(float)로 바꾸면 초의 맨 끝 약 100나노초가 다음 초로 올림된다(2.6.0)."""
    fn = _fn()
    if fn is None:
        return None
    buf = getattr(_tls, "buf", None)
    if buf is None:
        buf = _tls.buf = ctypes.create_string_buffer(_BUF)   # 스레드마다 하나(호출 중에는 GIL 이 풀린다)
    try:
        if fn(os.fsencode(path), buf) != 0:
            return None
        raw = buf.raw
        if not (struct.unpack_from("I", raw, _OFF_MASK)[0] & STATX_BTIME):
            return None
        sec, nsec = struct.unpack_from("qI", raw, _OFF_BTIME)
        return sec * 1000000000 + nsec
    except Exception:  # noqa: BLE001 — 어떤 실패든 '알 수 없음'
        return None


def btime(path):
    """파일의 생성 시각(초, float) / 알 수 없으면 None(btime_ns 를 초로 바꾼 값 — 표시·확인용)."""
    t = btime_ns(path)
    return None if t is None else t / 1e9


def probe(path) -> dict:
    """이 경로(스캔할 폴더)가 생성 시각을 알려 주는가 → {"btime": bool, "why": 사유 또는 None}."""
    if _fn() is None:
        return {"btime": False, "why": "이 서버(운영체제·커널·파이썬)에서는 생성 시각을 읽는 기능을 쓸 수 없습니다."}
    try:
        os.stat(path)
    except OSError as e:
        return {"btime": False, "why": "경로를 열 수 없습니다: %s" % (e.strerror or e)}
    if btime(path) is None:
        fn = _fn()
        try:   # 커널이 statx 자체를 모르는가(리눅스 4.11 이전) — 파일 시스템 탓과 구분해 알린다
            ctypes.set_errno(0)
            if fn(os.fsencode(path), ctypes.create_string_buffer(_BUF)) != 0 and ctypes.get_errno() == errno.ENOSYS:
                return {"btime": False,
                        "why": "이 서버의 커널은 생성 시각을 읽는 기능(statx)을 지원하지 않습니다(리눅스 4.11 이상 필요)."}
        except Exception:  # noqa: BLE001
            pass
        # glibc 가 옛 커널에서 statx 를 stat 으로 흉내 내면 호출은 성공하고 생성 시각만 빠진다 — 그래서 둘 다 적는다
        return {"btime": False, "why": "이 경로의 파일 시스템(마운트)이나 이 서버의 커널이 생성 시각을 알려 주지 않습니다."}
    return {"btime": True, "why": None}
