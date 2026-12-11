"""findext — 찾은 파일을 확장자 종류별로 본다(2.12.0).

찾은 파일을 확장자로 묶어 수·바이트를 보여 준다. 수를 얻는 길은 셋이고 싼 것부터 쓴다:
  * 단위 전체가 보는 폴더 아래 → 장부(manifest)의 그 단위 줄에 적힌 확장자별 합("y") — 조각 파일을 열지 않는다.
  * 보는 폴더가 단위 안쪽 → 그 단위 조각의 폴더 머리줄("y")만 읽는다 — 항목 줄은 풀지 않는다.
  * 2.12.0 보다 먼저 만든 목록(합이 적혀 있지 않다) → 항목 줄을 읽어 센다. 단위 전체는 뒤에서(스레드 하나) 세어
    곁 파일(ext.jsonl)에 단위마다 한 줄 남긴다 — 한 번 세면 서버가 다시 시작해도 다시 세지 않는다. 단위 안쪽 폴더는
    요청 안에서 시간 상한까지만 센다(넘으면 '일부만'으로 알린다).

확장자를 정하는 규칙은 스캔이 쓰는 것과 같은 함수 하나(findfiles.ext_of)다 — 어느 길로 세어도 같은 종류로 묶인다.
'종류'(문서·이미지·압축 …)는 널리 쓰이는 확장자를 묶어 보기 쉽게 한 것이다(아래 표) — 파일 내용을 보고 정한 것이 아니다.
"""

import gzip
import json
import os
import threading
import time
import zlib

from . import findfiles as ff

SIDE = ff.EXT_SIDE                  # 곁 파일 — 예전 목록의 단위별 확장자 합(뒤에서 센 결과)
ROWS_MAX = 300                      # 화면에 따로 보이는 확장자 종류 수(넘는 것은 '그 밖'으로 합친다)
WAIT_SECS = 1.0                     # 예전 목록을 세기 시작했을 때 요청이 기다려 주는 시간(작은 목록은 그 안에 끝난다)
SORTS = ("n", "b")                  # 수가 많은 순 · 크기가 큰 순
RETRY_SECS = 300.0                  # 오류로 끝난 세기를 다시 돌려 보기까지의 간격(요청마다 다시 돌리지 않는다)
# 조각의 내용이 깨져서 다시 읽어도 같은 오류(끝이 잘림 · 압축이 깨짐 · 줄이 깨짐) — '세지 못함'으로 적어 두고 넘어간다
_BAD_DATA = (EOFError, zlib.error, ValueError)

# 종류 — (키, 이름, 확장자들). 한 확장자는 한 종류에만 둔다. 여러 뜻으로 쓰이는 것(ts · bin · obj · key · raw · out 등)은
# 넣지 않는다(틀린 이름표를 붙이느니 '그 밖'에 둔다).
KINDS = (
    ("doc", "문서", "doc docx docm dot dotx xls xlsx xlsm xlsb xlt xltx ppt pptx pptm pps ppsx pdf hwp hwpx hwt odt ods odp "
                   "rtf vsd vsdx one pages numbers epub xps mpp"),
    ("text", "로그·텍스트", "log txt err trc trace md rst nfo lst"),
    ("image", "이미지", "jpg jpeg jpe png gif bmp tif tiff webp svg ico heic heif cr2 cr3 nef arw dng orf rw2 psd psb ai "
                       "eps tga jp2 dcm"),
    ("video", "동영상", "mp4 mkv avi mov wmv flv webm m4v mpg mpeg m2ts mts 3gp vob mxf asf rm rmvb h264 h265"),
    ("audio", "소리", "mp3 wav flac aac ogg m4a wma aiff aif opus amr mid midi"),
    ("archive", "압축·묶음", "zip gz tgz bz2 tbz2 xz txz 7z rar tar zst lz4 lzma lz z cab jar war ear rpm deb cpio arj egg alz"),
    ("data", "데이터·DB", "csv tsv json jsonl ndjson xml parquet orc avro db sqlite sqlite3 mdb accdb dbf sql h5 hdf5 hdf mat "
                         "npy npz pkl pickle feather rds sas7bdat dat idx frm ibd myd myi ldf mdf ndf fits"),
    ("code", "소스·설정", "py pyw ipynb js mjs jsx tsx java c h cpp hpp cc cxx cs go rs rb php pl pm sh bash zsh bat cmd ps1 "
                         "html htm css scss less vue kt swift scala lua groovy gradle conf cfg ini properties toml yaml yml "
                         "env cmake"),
    ("exe", "실행·라이브러리", "exe dll so dylib msi class o a lib pyc pyo sys ko apk ipa appimage"),
    ("temp", "임시·백업·덤프", "tmp temp bak backup old orig swp swo cache part partial crdownload download lock pid dmp mdmp "
                              "hprof core stackdump"),
    ("disk", "가상 디스크·이미지", "vmdk vhd vhdx qcow qcow2 vdi img iso ova ovf vmem vswp nvram dmg wim"),
    ("mail", "메일", "pst ost eml msg mbox nsf"),
    ("cad", "설계·CAD", "dwg dxf step stp iges igs stl catpart catproduct sldprt sldasm slddrw ipt iam 3ds fbx gds oas gbr"),
)
K_NONE, K_NUM, K_ETC = "none", "num", "etc"
KIND_NAMES = dict([(k, nm) for k, nm, _ in KINDS]
                  + [(K_NONE, "확장자 없음"), (K_NUM, "숫자뿐인 꼬리"), (K_ETC, "그 밖")])
KIND_ORDER = [k for k, _, _ in KINDS] + [K_ETC, K_NUM, K_NONE]
_KIND_OF = {}
for _k, _nm, _exts in KINDS:
    for _e in _exts.split():
        _KIND_OF.setdefault(_e, _k)


def kind_of(ext: str) -> str:
    """확장자 → 종류 키. 표에 없으면 '그 밖'."""
    if ext == ff.EXT_NONE:
        return K_NONE
    if ext == ff.EXT_NUM:
        return K_NUM
    return _KIND_OF.get(ext, K_ETC)


def label(ext: str) -> str:
    """확장자를 사람이 읽는 글로 — '.log' · '(확장자 없음)' · '(숫자뿐인 꼬리)' · '(그 밖의 확장자)'."""
    if ext == ff.EXT_NONE:
        return "(확장자 없음)"
    if ext == ff.EXT_NUM:
        return "(숫자뿐인 꼬리 — .1 · .001 · .20261201)"
    if ext == ff.EXT_REST:
        return "(그 밖의 확장자)"
    return "." + ff.safe_text(ext)


def pattern_of(ext: str):
    """이 확장자를 '제외할 이름'·'찾을 이름'에 적는 글(``*.log``) — 이름 패턴으로 적을 수 없는 묶음이면 None."""
    if ext in (ff.EXT_NONE, ff.EXT_NUM, ff.EXT_REST) or not ff.ext_ok(ext):
        return None
    return "*." + ext


# ---------------------------------------------------------------- 곁 파일(예전 목록의 단위별 합)

def _side_path(found_dir: str) -> str:
    return os.path.join(found_dir, SIDE)


def _side_key(found_dir: str):
    try:
        st = os.stat(_side_path(found_dir))
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def _part_sig(found_dir: str, f: str):
    """조각 파일의 (크기, 고친 시각) — 곁 파일의 줄이 지금의 조각을 센 것인지 가린다(재개로 조각이 바뀌면 다시 센다)."""
    try:
        st = os.stat(os.path.join(found_dir, f))
        return [st.st_size, st.st_mtime_ns]
    except OSError:
        return None


_SIDE_HEAD = b'{"f": "'               # 곁 파일의 줄은 조각 이름으로 시작한다(_side_append 가 그렇게 적는다)


def _side_scan(found_dir: str, want, fn=None) -> set:
    """곁 파일에서 want(조각 이름 모음)에 드는 줄을 찾아 fn(확장자별 합의 줄들, 세지 못한 까닭 또는 None)을 부른다
    → 찾은 조각 이름 모음. 지금의 조각과 (크기, 고친 시각)이 같은 줄만 쓴다. 같은 조각의 줄이 여럿이면 처음 것 하나만 쓴다.
    원하지 않는 조각의 줄은 풀지 않는다(줄 머리의 이름만 본다)."""
    got: set = set()
    if not want:
        return got
    try:
        fh = open(_side_path(found_dir), "rb")
    except OSError:
        return got
    n = len(_SIDE_HEAD)
    with fh:
        for raw in fh:
            if raw[:n] == _SIDE_HEAD:
                j = raw.find(b'"', n)
                try:
                    if j > 0 and raw[n:j].decode("ascii") not in want:
                        continue
                except ValueError:
                    continue
            try:
                rec = json.loads(raw.decode("ascii"))
            except ValueError:
                continue                          # 쓰다 끊긴 줄
            if not isinstance(rec, dict):
                continue
            f = rec.get("f")
            if not isinstance(f, str) or f not in want or f in got:
                continue
            if rec.get("g") != _part_sig(found_dir, f):
                continue
            got.add(f)
            if fn is not None:
                fn(ff.ext_rows(rec.get("y")), rec.get("e") if isinstance(rec.get("e"), str) else None)
    return got


def _side_append(found_dir: str, rec: dict) -> None:
    """곁 파일에 한 줄 붙인다. 마지막 줄이 쓰다 끊겨 있으면 줄부터 끝낸다(다음 줄이 거기에 붙어 둘 다 못 읽지 않게)."""
    path = _side_path(found_dir)
    data = (json.dumps(rec) + "\n").encode("ascii")
    try:
        with open(path, "rb") as fh:
            fh.seek(0, 2)
            if fh.tell() > 0:
                fh.seek(-1, 2)
                if fh.read(1) != b"\n":
                    data = b"\n" + data
    except OSError:
        pass
    with open(path, "ab") as fh:
        fh.write(data)


def count_part(path: str, tick=None, stop=None) -> list:
    """조각 파일의 항목 줄을 모두 읽어 확장자별 합을 센다 → [[이름 번호, 확장자, 수, 바이트]…](스캔이 적는 것과 같은 모양).
    종류 수는 스캔과 같은 상한(EXT_UNIT_MAX)까지 — 넘으면 새로 나온 종류를 '나머지'로 센다.
    tick(줄 수): 진행 알림(2만 줄마다). stop(Event)이 켜지면 그만둔다(InterruptedError)."""
    xs: dict = {}
    k = 0
    ext = ff.ext_of
    with gzip.open(path, "rb") as fh:
        for raw in fh:
            if raw[:1] == b"{":
                continue
            rec = ff._item(raw)
            if (rec is not None and isinstance(rec[0], str) and type(rec[1]) is int and type(rec[4]) is int
                    and rec[1] >= 0 and rec[4] >= 0):
                key = (rec[4], ext(rec[0]))
                a = xs.get(key)
                if a is None:
                    if len(xs) >= ff.EXT_UNIT_MAX:
                        key = (rec[4], ff.EXT_REST)
                        a = xs.get(key)
                    if a is None:
                        a = xs[key] = [0, 0]
                a[0] += 1
                a[1] += rec[1]
            k += 1
            if k % 20000 == 0:
                if tick is not None:
                    tick(20000)
                if stop is not None and stop.is_set():
                    raise InterruptedError()
    if tick is not None:
        tick(k % 20000)
    return [[key[0], key[1], a[0], a[1]] for key, a in sorted(xs.items())]


# ---------------------------------------------------------------- 예전 목록을 뒤에서 센다

class Build:
    """예전 목록(확장자별 합이 적혀 있지 않은 단위들)을 뒤에서 센다 — 단위 하나를 셀 때마다 곁 파일에 한 줄 남긴다."""

    def __init__(self, found_dir: str) -> None:
        self.dir = found_dir
        self.units = [0, 0]             # 센 단위 수, 세어야 할 단위 수
        self.items = [0, 0]             # 읽은 줄 수, 읽어야 할 줄 수(장부의 찾은 수)
        self.started = time.time()
        self.done = False
        self.err = None
        self.mkey = ff._man_key(found_dir)   # 시작할 때의 장부 — 오류로 끝났으면 장부가 바뀌거나 RETRY_SECS 가 지나야 다시 돌린다
        self.ended = None               # 끝난 때(time.monotonic)
        self._stop = threading.Event()
        self.thread = None

    def public(self) -> dict:
        return {"units": list(self.units), "items": list(self.items), "started_at": self.started,
                "done": self.done, "error": self.err}

    def stop(self) -> None:
        self._stop.set()

    def _tick(self, n: int) -> None:
        self.items[0] += n

    def _gone(self) -> bool:
        """세는 사이에 목록이 지워졌는가 — 그렇다면 곁 파일을 남기지 않고 그만둔다. (스캔 기록을 지우는 쪽은 먼저 stop_dir 로
        이 작업을 멈춘다 — 여기는 그 밖의 길로 목록이 사라졌을 때를 위한 것이다. 폴더는 건드리지 않는다.)"""
        if os.path.isfile(os.path.join(self.dir, ff.MANIFEST)):
            return False
        ff._rm(_side_path(self.dir))
        return True

    def run(self) -> None:
        skipped = None                  # 잠깐의 오류로 이번에 세지 못한 조각(적어 두지 않는다 — 다음에 다시 센다)
        try:
            ents = [e for e in ff.read_manifest(self.dir) if e.get("yi") is None and e.get("f") and sum(e["n"]) > 0]
            have = _side_scan(self.dir, {e["f"] for e in ents})
            todo = [e for e in ents if e["f"] not in have]
            self.units = [0, len(todo)]
            self.items = [0, sum(sum(e["n"]) for e in todo)]
            if todo:
                free = ff.free_bytes(self.dir)
                if free is not None and free < ff.MIN_FREE_BYTES:
                    raise OSError("목록 폴더의 빈 곳이 모자라 센 결과를 남길 수 없습니다(%d MB 남음)" % (free // (1024 * 1024)))
            for e in todo:
                if self._stop.is_set():
                    break
                f = e["f"]
                sig = _part_sig(self.dir, f)
                rec = {"f": f, "g": sig}
                if sig is None:                     # 조각이 없다 — 그렇게 적어 둔다(요청마다 다시 찾지 않게. 생기면 다시 센다)
                    rec["y"] = []
                    rec["e"] = "조각 파일이 없습니다"
                else:
                    try:
                        rec["y"] = count_part(os.path.join(self.dir, f), self._tick, self._stop)
                    except InterruptedError:
                        break
                    except OSError as ex:
                        if ex.errno is not None:    # 잠깐의 오류일 수 있다(입출력·열린 파일 수 …) — 0 으로 적어 두지 않는다
                            skipped = skipped or ("%s: %s" % (type(ex).__name__, ex))[:200]
                            self.units[0] += 1
                            continue
                        rec["y"] = []               # gzip 이 아닌 파일(errno 없는 OSError) — 다시 읽어도 같다
                        rec["e"] = ("%s: %s" % (type(ex).__name__, ex))[:200]
                    except _BAD_DATA as ex:
                        rec["y"] = []               # 읽지 못한 조각 — '세지 못함'으로 적어 다시 세려 들지 않게 한다
                        rec["e"] = ("%s: %s" % (type(ex).__name__, ex))[:200]
                if self._gone():
                    break                           # 세는 사이에 목록이 지워졌다 — 빈 폴더에 곁 파일을 만들지 않는다
                _side_append(self.dir, rec)
                self.units[0] += 1
            self._gone()
            if skipped:
                self.err = "읽지 못한 목록 조각이 있습니다 — 잠시 뒤 다시 셉니다(%s)" % skipped
        except Exception as ex:  # noqa: BLE001 — 세기 오류가 서버를 흔들지 않는다(화면에 사유만 보인다)
            self.err = ("%s: %s" % (type(ex).__name__, ex))[:300]
        finally:
            self.ended = time.monotonic()
            self.done = True


_BUILDS: dict = {}
_BLOCK = threading.Lock()


def build_start(found_dir: str) -> Build:
    """이 목록을 세는 작업을 돌린다(이미 돌고 있으면 그것) — 목록 하나에 하나만."""
    with _BLOCK:
        b = _BUILDS.get(found_dir)
        if b is not None and (not b.done or (b.err and b.mkey == ff._man_key(found_dir)
                                             and time.monotonic() - (b.ended or 0.0) < RETRY_SECS)):
            return b                    # 돌고 있다 · 오류로 끝난 지 얼마 안 됐다(장부도 그대로) — 요청마다 다시 돌리지 않는다
        if len(_BUILDS) > 32:
            for k in [k for k, v in _BUILDS.items() if v.done]:
                del _BUILDS[k]
        b = _BUILDS[found_dir] = Build(found_dir)
        b.thread = threading.Thread(target=b.run, name="find-ext-build", daemon=True)
        b.thread.start()
        return b


def build_of(found_dir: str):
    with _BLOCK:
        return _BUILDS.get(found_dir)


def stop_dir(found_dir: str, timeout: float = 3.0) -> None:
    """이 목록을 세던 작업을 멈추고 잊는다 — 목록 폴더를 지우기 전에 부른다(지우는 사이에 곁 파일이 새로 생기지 않게)."""
    with _BLOCK:
        b = _BUILDS.pop(found_dir, None)
    if b is not None:
        b.stop()
        if b.thread is not None:
            b.thread.join(max(0.0, timeout))
    with _CLOCK:
        for k in [k for k in _CACHE if k[0] == found_dir]:
            del _CACHE[k]


def stop_all(timeout: float = 5.0) -> None:
    """서버를 내릴 때 — 세던 작업을 멈춘다(센 단위까지는 곁 파일에 남아 있다)."""
    with _BLOCK:
        bs = list(_BUILDS.values())
    for b in bs:
        b.stop()
    end = time.monotonic() + max(0.0, timeout)
    for b in bs:
        if b.thread is not None:
            b.thread.join(max(0.0, end - time.monotonic()))


# ---------------------------------------------------------------- 범위의 확장자별 합

_CACHE: dict = {}
_CLOCK = threading.Lock()


def _inner(found_dir: str, e: dict, path: str, pidx, add, tot: list, deadline: float, seen: list) -> None:
    """단위 안쪽 폴더 path 아래의 합 — 폴더 머리줄의 합으로, 없으면(예전 목록) 그 묶음의 항목 줄을 읽어 센다.
    seen[0]: 합이 적혀 있지 않은 묶음을 만났는가(예전 목록)."""
    unit = e["p"]
    on = False
    k = 0
    ext = ff.ext_of
    with gzip.open(os.path.join(found_dir, e["f"]), "rb") as fh:
        for raw in fh:
            if raw[:1] == b"{":
                on = False
                h = ff._head(raw)
                if h is not None:
                    d = ff._join(unit, h[0])
                    if ff._under(d, path):
                        cn = cb = 0
                        for c in h[1]:
                            if pidx is None or c[0] == pidx:
                                cn += c[1]
                                cb += c[2]
                        if cn > 0:
                            tot[0] += cn
                            tot[1] += cb
                            if h[2] is not None:
                                for pi, x, n, b in ff.ext_rows(h[2]):
                                    if pidx is None or pi == pidx:
                                        add(x, n, b)
                            else:
                                on = True
                                seen[0] = True
                if time.monotonic() > deadline:
                    raise ff._Budget()
                continue
            if on:
                rec = ff._item(raw)
                if (rec is not None and (pidx is None or rec[4] == pidx) and isinstance(rec[0], str)
                        and type(rec[1]) is int and rec[1] >= 0):
                    add(ext(rec[0]), 1, rec[1])
                k += 1
                if (k & 8191) == 0 and time.monotonic() > deadline:
                    raise ff._Budget()


def _manifest_rows(found_dir: str, want: set, fn, deadline: float) -> bool:
    """장부에서 want(줄 번호 모음)에 드는 줄만 풀어 fn(확장자별 합의 줄들)을 부른다 → 시간 안에 다 읽었는가."""
    if not want:
        return True
    last = max(want)
    k = 0
    try:
        with open(os.path.join(found_dir, ff.MANIFEST), "rb") as fh:
            for ln, raw in enumerate(fh):
                if ln in want:
                    try:
                        rec = json.loads(raw.decode("ascii"))
                    except ValueError:
                        rec = None
                    if isinstance(rec, dict):
                        fn(ff.ext_rows(rec.get("y")))
                    k += 1
                    if (k & 255) == 0 and time.monotonic() > deadline:
                        return False
                if ln >= last:
                    break
    except OSError:
        return False
    return True


def rollup(found_dir: str, path: str, pidx=None, sort: str = "n", budget: float = ff.READ_BUDGET_SECS,
           build: bool = True) -> dict:
    """폴더 path 아래(하위 포함)에서 찾은 파일의 확장자별 합.

    → {"rows": [{"ext", "label", "kind", "pattern"(이름 패턴 또는 None), "n", "b"}…](sort 순 — 앞 ROWS_MAX 종류),
       "rest": [수, 바이트, 종류 수](rows 에 싣지 않은 종류의 합), "kinds": [{"kind", "name", "n", "b", "exts"}…](종류별 합),
       "total": [수, 바이트](이 범위에서 찾은 전부), "counted": [수, 바이트](그중 확장자별로 센 것),
       "partial": 시간 상한에 걸려 일부만 셌다, "building": 예전 목록을 뒤에서 세는 중이면 그 진행(아니면 None),
       "old": 예전 목록(합이 적혀 있지 않아 줄을 읽어 센 부분이 있다), "error": 세다가 난 오류(없으면 None),
       "unread": 읽지 못해 세지 못한 목록 조각 수(없음·깨짐)}
    build=False 면 예전 목록을 세는 작업을 새로 돌리지 않는다(있는 값만 — 시험용).
    """
    sort = sort if sort in SORTS else "n"
    # 기억해 둘 때 쓰는 열쇠는 읽기 **전의** 장부·곁 파일로 만든다 — 읽는 사이에 스캔이 단위를 더 적으면, 그 전의 답이 새 장부의
    # 열쇠로 기억돼 장부가 다시 바뀔 때까지(스캔이 끝났으면 내내) 낡은 수가 나간다(2.12.0 리뷰)
    ck = (found_dir, path, pidx, ff._man_key(found_dir), _side_key(found_dir))
    ents = ff.read_manifest(found_dir)
    b0 = build_of(found_dir)
    running = b0 is not None and not b0.done
    now = time.monotonic()
    if not running:
        with _CLOCK:
            hit = _CACHE.get(ck)
        if hit is not None and (not hit[0]["partial"] or now - hit[1] < 120):
            return _shape(hit[0], sort)
    deadline = now + max(0.0, float(budget))
    acc: dict = {}
    tot = [0, 0]
    partial = False
    old = False

    def add(x, n, b):
        a = acc.get(x)
        if a is None:
            a = acc[x] = [0, 0]
        a[0] += n
        a[1] += b

    def add_rows(rows):
        for pi, x, n, b in rows:
            if pidx is None or pi == pidx:
                add(x, n, b)

    want_m: set = set()
    want_s: set = set()
    inner: list = []
    for e in ents:
        u = e["p"]
        if pidx is None:
            n, b = sum(e["n"]), sum(e["b"])
        elif 0 <= pidx < len(e["n"]):
            n, b = e["n"][pidx], e["b"][pidx]
        else:
            n = b = 0
        if not n:
            continue
        if ff._under(u, path):                      # 단위 전체가 이 폴더 아래 — 장부(또는 곁 파일)의 합을 쓴다
            tot[0] += n
            tot[1] += b
            if e.get("yi") is not None:
                want_m.add(e["yi"])
            elif e.get("f"):
                want_s.add(e["f"])
        elif e["r"] and ff._under(path, u) and e.get("f"):
            inner.append(e)                         # 이 폴더가 단위 안쪽 — 그 단위의 조각을 읽는다
    if not _manifest_rows(found_dir, want_m, add_rows, deadline):
        partial = True
    building = None
    error = None
    waiting = False
    unread = 0
    if want_s:
        old = True

        def side_pass():
            """곁 파일을 한 번 훑어 → (찾은 조각, 확장자별 합, 읽지 못했다고 적힌 조각 수). 합은 따로 모아 둔다 —
            세는 작업을 기다린 뒤 다시 훑게 되면 앞의 것은 버린다(두 번 더하지 않는다)."""
            tmp: dict = {}
            bad = [0]

            def fn(rows, why):
                if why:
                    bad[0] += 1
                for pi, x, n, b in rows:
                    if pidx is None or pi == pidx:
                        a = tmp.get(x)
                        if a is None:
                            a = tmp[x] = [0, 0]
                        a[0] += n
                        a[1] += b
            return _side_scan(found_dir, want_s, fn), tmp, bad[0]

        got, tmp, unread = side_pass()
        bd = None
        if len(got) < len(want_s) and build:
            bd = build_start(found_dir)
            if bd.thread is not None and not bd.done:
                bd.thread.join(WAIT_SECS)           # 작은 목록은 이 안에 끝난다 — 첫 요청에 바로 답한다
        if bd is None:
            bd = build_of(found_dir)
        # ‘끝났는가’를 먼저 보고, 그 뒤에 곁 파일을 훑는다(2.16.1). 거꾸로 하면 — 훑은 직후에 세는 작업이 끝났을 때 —
        # ‘세는 중’도 아니고 수도 없는 답이 나갔다(끝났다고 본 뒤의 훑기는 다 센 것을 본다 · 아직이라고 봤으면 ‘세는 중’으로 답한다)
        fin = bd is None or bd.done
        if len(got) < len(want_s) and bd is not None:
            got, tmp, unread = side_pass()
        for x, a in tmp.items():
            add(x, a[0], a[1])
        waiting = len(got) < len(want_s)            # 아직 세지 못한 단위가 있다 — 이 답은 기억해 두지 않는다
        if not fin:
            building = bd.public()
        elif bd is not None and bd.err:
            error = bd.err
    seen = [False]
    for e in inner:
        if partial:
            break
        try:
            _inner(found_dir, e, path, pidx, add, tot, deadline, seen)
        except ff._Budget:
            partial = True
        except ff.READ_ERRORS + (ValueError, TypeError, IndexError):
            unread += 1                             # 읽지 못한 조각(없음·끊김·압축이 깨짐) — 그 단위는 빼고 답한다
    old = old or seen[0]
    res = {"acc": acc, "total": tot, "partial": partial, "building": building, "old": old, "error": error,
           "unread": unread}
    if building is None and not waiting:
        with _CLOCK:
            if len(_CACHE) > 64:
                _CACHE.clear()
            _CACHE[ck] = (res, now)                 # 읽기 전의 열쇠로(위 설명) — 그 사이에 바뀌었으면 다음 요청이 다시 센다
    return _shape(res, sort)


def _shape(res: dict, sort: str) -> dict:
    """모은 합 → 화면에 줄 모양(정렬·상한·종류별 합)."""
    acc = res["acc"]
    si = 1 if sort == "b" else 0
    order = sorted(acc.items(), key=lambda kv: (-kv[1][si], -kv[1][1 - si], kv[0]))
    kinds: dict = {}
    for x, a in order:
        k = kind_of(x)
        t = kinds.get(k)
        if t is None:
            t = kinds[k] = [0, 0, 0]
        t[0] += a[0]
        t[1] += a[1]
        t[2] += 1
    rows = [{"ext": ff.safe_text(x), "label": label(x), "kind": kind_of(x), "pattern": pattern_of(x),
             "n": a[0], "b": a[1]} for x, a in order[:ROWS_MAX]]
    more = order[ROWS_MAX:]
    cn = sum(a[0] for a in acc.values())
    cb = sum(a[1] for a in acc.values())
    return {"rows": rows, "rest": [sum(a[0] for _, a in more), sum(a[1] for _, a in more), len(more)],
            "kinds": [{"kind": k, "name": KIND_NAMES[k], "n": kinds[k][0], "b": kinds[k][1], "exts": kinds[k][2]}
                      for k in KIND_ORDER if k in kinds],
            "total": list(res["total"]), "counted": [cn, cb], "partial": bool(res["partial"]),
            "building": res["building"], "old": bool(res["old"]), "error": res.get("error"),
            "unread": int(res.get("unread") or 0), "sort": sort}
