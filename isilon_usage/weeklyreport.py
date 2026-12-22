"""주간 사용량 보고 메일(2.24.0) — 엣지가 정한 요일 · 시각에 경로별 사용량을 메일로 보낸다.

무엇을 담는가(모두 이 엣지에 이미 있는 값 — 새로 세지 않는다, 단일 소스):
  * 경로별: 마지막 완료 스캔의 조사 용량 · 파일 수 · 파일시스템 사용률(= 홈 · 포탈과 같은 overall_live)
  * 지난주와 견준 변화: 그 스캔보다 6.5일 이상 앞선 완료 스캔(같은 크기 기준 · 깊이)과 diff_scans —
    ‘가장 많이 커진 폴더’는 ‘분석 리포트’의 /api/growers 와 같은 함수(split_changes)의 같은 줄
  * 용량 예측: ‘분석 리포트’ · 포탈과 같은 forecast_capacity
  * 소유자별 · 확장자별 상위: 스캔이 기록한 scan_stats(일반 스캔만 기록 — 빠른 병렬 스캔 pscan 은 기록하지 않는다)

언제 보내는가: 예약 스캔과 같은 판정(settings.schedule_due, unit=week) — 정한 요일의 정한 시각이 지났고 그 슬롯을 아직
보내지 않았으면. 서버가 꺼져 있어 놓친 슬롯은 같은 날 안에만 늦게 보낸다(다른 날로 넘기지 않는다 — 예약 스캔과 같음).
보낸 기록은 <데이터 폴더>/weekly_report.json(설정 파일과 따로 — 화면의 설정 저장이 기록을 덮지 않게).

메일은 글(text/plain)이다(notify.send_email 이 글만 보낸다). 엑셀(같은 내용의 표)을 붙일 수 있다.
"""
import datetime as _dt
import io
import json
import os
import re
import socket
import time
from typing import Optional

from . import notify as _notify
from . import settings as _setmod

DEFAULTS = {
    "on": False,         # 켜기(기본 꺼짐 — 자동 설치로 13대가 올라가도 아무도 메일을 받지 않는다)
    "weekday": 1,        # 0=일 1=월 … 6=토(예약 스캔과 같은 번호)
    "at": "09:00",       # 이 엣지 서버의 시각
    "top_n": 10,         # 표마다 보이는 줄 수(많이 커진 폴더 · 소유자 · 확장자)
    "to": "",            # 받는 사람 — 비우면 알림 메일의 받는 사람(notify_email)
    "xlsx": True,        # 같은 내용을 엑셀로 붙이기
}
BOOL_KEYS = ("on", "xlsx")
TOP_MIN, TOP_MAX = 3, 50
MAX_TO = 50                      # 받는 사람 상한
STATE_FILE = "weekly_report.json"
BASE_MIN_AGE = 6.5 * 86400       # '지난주' 스캔: 이번 스캔보다 이만큼 앞선 완료 스캔(매주 스캔이 반나절 밀려도 같은 주로)
STATS_LOOKBACK = 5               # 소유자별 · 확장자별 합계를 찾아볼 최근 완료 스캔 수
XLSX_MAX = 8 << 20               # 붙이는 엑셀의 상한(넘으면 붙이지 않고 본문에 적는다)
WEEKDAYS = ("일", "월", "화", "수", "목", "금", "토")
_AT_RX = re.compile(r"^(\d{1,2}):(\d{2})$")


# ───────────────────────────── 설정 ─────────────────────────────

def _at_ok(v) -> bool:
    m = _AT_RX.match(v) if isinstance(v, str) else None
    return bool(m) and int(m.group(1)) < 24 and int(m.group(2)) < 60


def normalize_settings(raw) -> dict:
    """저장된 값 → 쓸 수 있는 값(잘못된 칸은 기본값 — 저장할 때는 validate_settings 가 사유를 알린다)."""
    r = raw if isinstance(raw, dict) else {}
    out = dict(DEFAULTS)
    for k in BOOL_KEYS:
        if isinstance(r.get(k), bool):
            out[k] = r[k]
    wd = r.get("weekday")
    if isinstance(wd, int) and not isinstance(wd, bool) and 0 <= wd <= 6:
        out["weekday"] = wd
    if _at_ok(r.get("at")):
        hh, mm = r["at"].split(":")
        out["at"] = "%02d:%02d" % (int(hh), int(mm))
    tn = r.get("top_n")
    if isinstance(tn, int) and not isinstance(tn, bool):
        out["top_n"] = max(TOP_MIN, min(TOP_MAX, tn))
    if isinstance(r.get("to"), str):
        out["to"] = r["to"].strip()[:4000]
    return out


def validate_settings(raw) -> Optional[str]:
    """화면에서 저장할 값 검사 → 사유(한글) 또는 None. 일부 칸만 와도 된다(나머지는 지금 값)."""
    if not isinstance(raw, dict):
        return "주간 보고 설정이 올바르지 않습니다"
    for k in raw:
        if k not in DEFAULTS:
            return "주간 보고 설정에 모르는 칸이 있습니다: %s" % k
    for k in BOOL_KEYS:
        if k in raw and not isinstance(raw[k], bool):
            return "주간 보고의 %s 는 참/거짓이어야 합니다" % k
    if "weekday" in raw:
        wd = raw["weekday"]
        if isinstance(wd, bool) or not isinstance(wd, int) or not 0 <= wd <= 6:
            return "주간 보고의 요일이 올바르지 않습니다(0=일 … 6=토)"
    if "at" in raw and not _at_ok(raw["at"]):
        return "주간 보고의 시각은 00:00~23:59 로 적어 주세요"
    if "top_n" in raw:
        tn = raw["top_n"]
        if isinstance(tn, bool) or not isinstance(tn, int) or not TOP_MIN <= tn <= TOP_MAX:
            return "주간 보고의 줄 수는 %d~%d 사이의 정수로 적어 주세요" % (TOP_MIN, TOP_MAX)
    if "to" in raw:
        if not isinstance(raw["to"], str) or len(raw["to"]) > 4000:
            return "주간 보고의 받는 사람이 올바르지 않습니다"
        for part in re.split(r"[,;\n]+", raw["to"]):     # 조각마다 주소가 하나는 있어야 한다(알림 메일과 같은 해석)
            if part.strip() and not _notify.parse_recipients(part):
                return "메일 주소가 아닙니다: %s" % part.strip()[:80]
        if len(_notify.parse_recipients(raw["to"])) > MAX_TO:
            return "주간 보고의 받는 사람은 %d명까지입니다" % MAX_TO
    return None


def recipients(settings: dict, cfg: dict) -> list:
    return _notify.parse_recipients(cfg.get("to") or "") or _notify.parse_recipients(settings.get("notify_email") or "")


def cannot_send(settings: dict, cfg: dict) -> Optional[str]:
    """지금 보낼 수 없는 까닭(화면 · 기록에 그대로) — 보낼 수 있으면 None."""
    if not (settings.get("smtp_host") or "").strip():
        return "메일 서버(SMTP)가 설정되지 않았습니다 — 설정 → 알림의 ‘메일’에 적어 주세요."
    if not recipients(settings, cfg):
        return "받는 사람이 없습니다 — 보고의 받는 사람이나 알림 메일의 받는 사람을 적어 주세요."
    return None


# ───────────────────────────── 언제 ─────────────────────────────

def last_run_of(state) -> float:
    """기록의 마지막 예약 시각 — 읽지 못하는 값(글 · 무한대 · NaN)은 0(보낸 적 없음). 예전에는 float() 이 죽어
    예약 루프가 이 기능을 영영 건너뛰었다(2.24.0 리뷰)."""
    try:
        v = float((state or {}).get("last_run") or 0)
    except (TypeError, ValueError, AttributeError):
        return 0.0
    return v if (v == v and abs(v) < 1e12) else 0.0


def _sched(cfg: dict, state: dict) -> dict:
    # 매주(every=1) — anchor 는 오래전 아무 날(주 묶음 계산이 '만든 날' 앞으로 가지 않게)
    return {"unit": "week", "every": 1, "at": cfg["at"], "weekdays": [cfg["weekday"]],
            "last_run": last_run_of(state), "anchor": 7 * 86400}


def due(cfg: dict, state: dict, now: float) -> bool:
    return bool(cfg.get("on")) and _setmod.schedule_due(_sched(cfg, state), now)


def next_run(cfg: dict, state: dict, now: float) -> Optional[float]:
    """다음에 보낼 시각(이 서버의 시각) — 꺼져 있으면 None. 지금 차례면 지금."""
    if not cfg.get("on"):
        return None
    if due(cfg, state, now):
        return now
    hh, mm = (int(x) for x in cfg["at"].split(":"))
    d0 = _dt.datetime.fromtimestamp(now).date()
    for i in range(0, 15):               # 지금 차례가 아니면, 지난 슬롯은 보냈거나(오늘) 놓친 것(다른 날) — 다음 슬롯
        d = d0 + _dt.timedelta(days=i)
        if (d.weekday() + 1) % 7 != cfg["weekday"]:
            continue
        ts = time.mktime(_dt.datetime(d.year, d.month, d.day, hh, mm).timetuple())
        if ts > now:
            return ts
    return None


# ───────────────────────────── 기록 ─────────────────────────────

def load_state(data_dir: str) -> dict:
    try:
        with open(os.path.join(data_dir, STATE_FILE), encoding="utf-8") as fh:
            st = json.load(fh)
        return st if isinstance(st, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(data_dir: str, st: dict) -> bool:
    """기록을 쓴다 → 썼는가. 못 쓰면(디스크 가득 등) False — 부르는 쪽이 메모리에도 남겨 20초마다 다시 보내지 않게 한다."""
    path = os.path.join(data_dir, STATE_FILE)
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(st, fh, ensure_ascii=False)
        os.replace(tmp, path)
        return True
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return False


# ───────────────────────────── 모으기 ─────────────────────────────

def _stats_of(mconn, row, top_n: int):
    """소유자별 · 확장자별 상위 — 이 스캔부터 최근 완료 스캔 몇 개 중 합계를 기록한 첫 스캔. 없으면 (None, 까닭)."""
    from . import db as _db
    from . import manager as _mgr
    from . import server as _sv
    cand = [row]
    for r in mconn.execute("""SELECT * FROM scans WHERE root_path=? AND id<? AND status='done' ORDER BY id DESC""",
                           (row["root_path"], row["id"])):
        if len(cand) >= STATS_LOOKBACK:
            break
        if not _mgr.find_only(r):          # 찾기만 한 스캔은 합계가 없다 — 세지 않는다
            cand.append(dict(r))
    for sc in cand:
        if not sc.get("db_path") or not os.path.exists(sc["db_path"]):
            continue
        try:
            pc = _db.connect(sc["db_path"])
        except Exception:  # noqa: BLE001 — 열 수 없는 스캔 DB 는 건너뛴다
            continue
        try:
            rid = _db.latest_run_id(pc)
            if rid is None:
                continue
            own = _db.get_scan_stats(pc, rid, "owner")
            if not own:
                continue
            ext = _db.get_scan_stats(pc, rid, "ext")
        except Exception:  # noqa: BLE001
            continue
        finally:
            try:
                pc.close()
            except Exception:  # noqa: BLE001
                pass
        owners = []
        for o in own[:top_n]:
            nm = _sv._uid_name(o["key"])
            owners.append({"uid": o["key"], "name": nm, "bytes": int(o["bytes"] or 0), "files": int(o["files"] or 0)})
        exts = [{"ext": e["key"] or "", "bytes": int(e["bytes"] or 0), "files": int(e["files"] or 0)} for e in ext[:top_n]]
        return {"scan_id": int(sc["id"]), "finished_at": sc.get("finished_at"),
                "owner_total": sum(int(o["bytes"] or 0) for o in own), "owners": owners, "exts": exts}, None
    return None, ("최근 완료 스캔 %d개에 소유자별 · 확장자별 합계가 없습니다 — 빠른 병렬 스캔(pscan)은 이 합계를 기록하지 않고, "
                  "일반 스캔만 기록합니다." % len(cand))


def base_scan(mconn, row) -> Optional[dict]:
    """'지난주' 비교 기준: 같은 경로 · 크기 기준 · 깊이의 완료 스캔 중 이번 스캔보다 BASE_MIN_AGE 이상 앞선 가장 새 것.
    없으면 그보다 앞선 가장 오래된 완료 스캔(기간이 짧다 — 보고에 날수를 적는다). 그것도 없으면 None."""
    from . import manager as _mgr
    q = """SELECT * FROM scans WHERE root_path=? AND id<? AND status='done'
           AND COALESCE(size_mode,'')=COALESCE(?,'') AND COALESCE(opt_max_depth,0)=COALESCE(?,0)"""
    args = (row["root_path"], row["id"], row.get("size_mode"), row.get("opt_max_depth"))
    fin = float(row.get("finished_at") or 0)
    # 찾기만 한 스캔(용량을 세지 않음)은 기준이 될 수 없다 — diff_scans 가 거절해 그 경로의 변화가 통째로 빠졌다(2.24.0 리뷰)
    for sql, a in ((q + " AND COALESCE(finished_at,0)<=? ORDER BY finished_at DESC, id DESC", args + (fin - BASE_MIN_AGE,)),
                   (q + " ORDER BY id ASC", args)):
        for r in mconn.execute(sql, a):
            if not _mgr.find_only(r):
                return dict(r)
    return None


def collect(data_dir: str, mconn, settings: dict, now: Optional[float] = None, top_n: Optional[int] = None) -> dict:
    """보고에 담을 값 — 이 엣지의 기존 함수들의 결과를 모은다(세는 일은 하지 않는다)."""
    from . import __version__
    from . import server as _sv
    now = time.time() if now is None else now
    cfg = normalize_settings(settings.get("weekly_report"))
    top_n = top_n or cfg["top_n"]
    ov = _sv.overall_live(mconn, data_dir)
    roots, skipped = [], []
    for r in ov.get("roots") or []:
        rp = r.get("root_path") or ""
        try:
            item = _root_item(data_dir, mconn, r, top_n)
        except Exception as e:  # noqa: BLE001 — 경로 하나(깨진 스캔 DB 등)가 보고 전체를 죽이지 않게(2.24.0 리뷰)
            item = {"skip": "이 경로를 읽지 못했습니다: %s" % str(e)[:200]}
        if item.get("skip"):
            skipped.append({"root_path": rp, "why": item["skip"]})
        else:
            roots.append(item)
    live = [x for x in roots if not x.get("nested_in")]       # 안쪽 경로(다른 경로 아래)는 합계에서 뺀다 — 홈 · 포탈과 같게
    # 파일시스템 수(90% 넘음 등)는 같은 파일시스템을 한 번만 — 포탈 칩 · 홈 합계와 같은 판별(manager.fs_count). 숫자는 예측이
    # 쓴 사용량(가장 새로 잰 값 — 다시 스캔하는 중에도)으로: 경로의 '지금 스캔' 값은 진행 중이면 0 이라 같은 FS 를 두 번 셌다(리뷰)
    from . import manager as _mgr

    def _fsn(pred):
        return _mgr.fs_count([dict(x["fsid"], x=x) for x in roots], lambda d: pred(d["x"]))

    def _o90(x):
        return bool(x["forecast"].get("over90_now"))

    def fd(x, k):
        return x["forecast"].get(k)
    spans = [x["span_days"] for x in live if x["delta"] is not None and x["span_days"] is not None]
    cap = ov.get("total_capacity_bytes")
    totals = {
        # 조사 용량 = 홈 · 포탈의 '조사 용량'(안쪽 경로 빼고, 완료 스캔의 용량) — 예전에는 total_scanned_bytes(경로마다 가장
        # 새 스캔 — 진행 중인 스캔의 '지금까지'와 안쪽 경로까지)를 써서 예약 스캔과 겹치면 크게 작게 나왔다(2.24.0 리뷰)
        "roots": len(roots), "bytes": int(cap if cap is not None else (ov.get("total_scanned_bytes") or 0)),
        "delta": sum(x["delta"] for x in live if x["delta"] is not None),
        "compared": sum(1 for x in live if x["delta"] is not None),
        # 견준 기간이 모두 대략 한 주(6~8일)면 '지난주보다', 아니면 '비교 스캔보다'(제목 · 요약)
        "weekly": bool(spans) and all(6.0 <= d <= 8.0 for d in spans),
        "over90": _fsn(_o90),
        "soon30": _fsn(lambda x: not _o90(x) and fd(x, "days_to_90pct") is not None
                       and fd(x, "days_to_90pct") <= 30),   # 포탈 '용량 소진 예측'의 칩과 같은 기준
        "full90": _fsn(lambda x: fd(x, "days_to_full") is not None and fd(x, "days_to_full") <= 90),
    }
    return {"host": socket.gethostname(), "version": __version__, "generated_at": now, "top_n": top_n,
            "roots": roots, "skipped": skipped, "totals": totals}


def _root_item(data_dir: str, mconn, r: dict, top_n: int) -> dict:
    """경로 하나의 보고 줄 — 넣지 못하면 {"skip": 까닭}."""
    from . import server as _sv
    rp = r.get("root_path") or ""
    if r.get("capacity_none") or not r.get("capacity_scan_id"):
        return {"skip": "용량을 센 완료 스캔이 없습니다(찾기만 했거나 아직 끝난 스캔이 없음)"}
    row = mconn.execute("SELECT * FROM scans WHERE id=?", (int(r["capacity_scan_id"]),)).fetchone()
    if row is None:
        return {"skip": "스캔 기록이 없습니다"}
    row = dict(row)
    fs_t, fs_u = int(r.get("fs_total_bytes") or 0), int(r.get("fs_used_bytes") or 0)
    item = {"root_path": rp, "scan_id": int(row["id"]), "finished_at": row.get("finished_at"),
            "bytes": int(r.get("capacity_bytes") or 0), "files": int(r.get("capacity_files") or 0),
            "partial": bool(r.get("capacity_partial")), "nested_in": r.get("nested_in"),
            "fs_total": fs_t, "fs_used": fs_u, "used_pct": (fs_u * 100.0 / fs_t) if fs_t > 0 else None,
            "base": None, "delta": None, "span_days": None, "growers": [], "change_why": None}
    b = base_scan(mconn, row)
    if b is None:
        item["change_why"] = "견줄 이전 완료 스캔이 없습니다(같은 크기 기준 · 깊이)"
    else:
        try:
            d = _sv.diff_scans(data_dir, int(b["id"]), int(row["id"]), limit=400)
        except Exception as e:  # noqa: BLE001 — 기준 스캔의 DB 가 깨져도 이 경로의 나머지(용량 · 예측)는 보낸다
            d = {"ok": False, "reason": "기준 스캔 #%d 와 견주지 못했습니다: %s" % (int(b["id"]), str(e)[:160])}
        if d.get("ok"):
            item["base"] = {"scan_id": int(b["id"]), "finished_at": b.get("finished_at")}
            item["delta"] = int(d.get("total_delta") or 0)
            item["span_days"] = (float(row.get("finished_at") or 0) - float(b.get("finished_at") or 0)) / 86400.0
            item["growers"] = _sv.split_changes(d.get("rows") or [], top_n)["growers"]
        else:
            item["change_why"] = d.get("reason") or "견주지 못했습니다"
    fc = _sv.forecast_capacity(mconn, {"root_path": rp})
    item["forecast"] = dict((k, fc.get(k)) for k in ("enough", "growth_per_day", "days_to_90pct", "days_to_full", "reason", "points",
                                                     "over90_now", "full_now"))
    # 같은 파일시스템 판별용(파일시스템 수를 셀 때만): 예측이 쓴 사용량 · 잰 시각 · 마운트 출처
    item["fsid"] = {"fs_total_bytes": fc.get("fs_total_bytes") or 0, "fs_used_bytes": fc.get("fs_used_bytes") or 0,
                    "updated_at": fc.get("fs_at") or 0, "fs_source": r.get("fs_source")}
    st, why = _stats_of(mconn, row, top_n)
    item["stats"], item["stats_why"] = st, why
    return item


# ───────────────────────────── 글 ─────────────────────────────

def human(n) -> str:
    """바이트 → '1.5 TB' — 서버의 _human_bytes(화면 fmtBytes · CLI 와 같은 소수 한 자리)를 그대로, 음수는 '-' 를 붙여."""
    from . import server as _sv
    v = float(n or 0)
    s = _sv._human_bytes(abs(v))
    return ("-" + s) if v < 0 else s


def signed(n) -> str:
    return ("+" if (n or 0) > 0 else "") + human(n) if n else "0 B"


def when(ts, sec=False) -> str:
    if not ts:
        return "—"
    return time.strftime("%Y-%m-%d %H:%M:%S" if sec else "%Y-%m-%d %H:%M", time.localtime(float(ts)))


def day(ts) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(float(ts))) if ts else "—"


DAYS_MAX = 36500                 # 100년 — 넘으면 날짜를 적지 않는다(포탈의 FC_DAYS_MAX 와 같은 선)


def _days_text(days, base_ts, measured=False) -> str:
    if days is None:
        return "—"
    if days <= 0:      # 잰 값으로 넘었으면 '이미', 아니면 추세로 센 날이 지났다(다시 스캔하면 확인 — 화면과 같게, 2.24.0 리뷰)
        return "이미" if measured else "예상일 지남"
    if days > DAYS_MAX:
        return "100년 넘게"
    return "%d일 뒤(%s)" % (int(round(days)), day(base_ts + days * 86400))


def ext_label(e: str) -> str:
    """확장자 칸 — 스캔이 적은 값(점 포함 · 소문자)을 그대로, 없으면 '(확장자 없음)'(스캐너는 '(없음)'으로 적는다)."""
    if not e or e == "(없음)":
        return "(확장자 없음)"
    return e if e.startswith(".") else "." + e


def rel_label(path: str, root: str) -> str:
    """경로 아래 폴더를 경로 기준으로(메일에서 긴 앞부분을 줄마다 되풀이하지 않게) — 경로 자체는 '(경로 전체)'."""
    r = root.rstrip("/")
    if path.rstrip("/") == r:
        return "(경로 전체)"
    return path[len(r) + 1:] if path.startswith(r + "/") else path


def subject(rep: dict) -> str:
    t = rep["totals"]
    return "[isilon_usage] 주간 사용량 보고 — %s · %s (%s)" % (
        rep["host"], human(t["bytes"]), ("%s %s" % (_vs(t), signed(t["delta"]))) if t["compared"] else "비교 없음")


def _vs(t: dict) -> str:
    """견준 기간이 모두 대략 한 주면 '지난주보다', 아니면 '비교 스캔보다'(경로마다 견준 날수는 본문에 적는다)."""
    return "지난주보다" if t.get("weekly") else "비교 스캔보다"


def text(rep: dict) -> str:
    """메일 본문(글). 숫자는 이 엣지의 기존 화면과 같은 값이다."""
    t, now = rep["totals"], rep["generated_at"]
    L = []
    L.append("주간 사용량 보고 — %s (isilon_usage %s)" % (rep["host"], rep["version"]))
    L.append("만든 때: %s (이 서버의 시각)" % when(now))
    L.append("")
    L.append("■ 요약")
    L.append("  경로 %d곳 · 조사 용량 합계 %s%s" % (
        t["roots"], human(t["bytes"]),
        (" · %s %s(견준 경로 %d곳)" % (_vs(t), signed(t["delta"]), t["compared"])) if t["compared"] else " · 견줄 지난 스캔 없음"))
    L.append("  파일시스템 90%% 넘음 %d곳 · 30일 안에 90%% %d곳 · 90일 안에 가득 참 %d곳" % (t["over90"], t["soon30"], t["full90"]))
    for i, x in enumerate(rep["roots"], 1):
        L.append("")
        L.append("■ %d) %s%s" % (i, x["root_path"], ("  (%s 안쪽 — 합계에서 뺌)" % x["nested_in"]) if x.get("nested_in") else ""))
        L.append("  용량 %s · 파일 %s개%s — 스캔 #%d, %s 완료" % (
            human(x["bytes"]), format(x["files"], ","), " · 일부만 셈" if x["partial"] else "", x["scan_id"], when(x["finished_at"])))
        if x["used_pct"] is not None:
            L.append("  파일시스템 %.1f%% 사용(%s / %s)" % (x["used_pct"], human(x["fs_used"]), human(x["fs_total"])))
        if x["delta"] is not None:
            L.append("  지난 %.1f일 %s (스캔 #%d, %s 대비)" % (
                x["span_days"] or 0, signed(x["delta"]), x["base"]["scan_id"], when(x["base"]["finished_at"])))
        else:
            L.append("  변화: %s" % (x.get("change_why") or "—"))
        f = x.get("forecast") or {}
        if f.get("enough") and f.get("growth_per_day") is not None:
            g = f["growth_per_day"]
            if g > 0:
                L.append("  예측: 하루 %s · 90%%까지 %s · 가득 참 %s (완료 스캔 %s개)" % (
                    signed(g), _days_text(f.get("days_to_90pct"), now, f.get("over90_now")),
                    _days_text(f.get("days_to_full"), now, f.get("full_now")), f.get("points")))
            else:
                L.append("  예측: 늘지 않음(하루 %s, 완료 스캔 %s개)" % (signed(g), f.get("points")))
        else:
            L.append("  예측: 아직 못 함 — %s" % (f.get("reason") or "완료 스캔이 더 필요합니다"))
        if x["growers"]:
            L.append("  가장 많이 커진 폴더")
            for g in x["growers"]:
                L.append("    %12s  %s  (지금 %s)" % (signed(g["delta"]), rel_label(g["path"], x["root_path"]), human(g["target_bytes"])))
        st = x.get("stats")
        if st:
            lab = "" if st["scan_id"] == x["scan_id"] else " — 스캔 #%d(%s) 기준" % (st["scan_id"], when(st["finished_at"]))
            L.append("  소유자별 상위%s" % lab)
            for o in st["owners"]:
                nm = ("%s(%s)" % (o["name"], o["uid"])) if o["name"] else ("uid %s" % o["uid"])
                share = (" · %.1f%%" % (o["bytes"] * 100.0 / st["owner_total"])) if st["owner_total"] else ""
                L.append("    %12s  %s%s · 파일 %s개" % (human(o["bytes"]), nm, share, format(o["files"], ",")))
            if st["exts"]:
                L.append("  확장자별 상위%s" % lab)
                for e in st["exts"]:
                    L.append("    %12s  %s · 파일 %s개" % (human(e["bytes"]), ext_label(e["ext"]), format(e["files"], ",")))
        else:
            L.append("  소유자별 · 확장자별: %s" % x.get("stats_why"))
    if rep["skipped"]:
        L.append("")
        L.append("■ 보고에서 뺀 경로")
        for s in rep["skipped"]:
            L.append("  %s — %s" % (s["root_path"], s["why"]))
    if not rep["roots"] and not rep["skipped"]:
        L.append("")
        L.append("  아직 스캔한 경로가 없습니다.")
    L.append("")
    L.append("— 이 메일은 이 엣지의 설정 → 알림 → ‘주간 사용량 보고’에서 켜고 끕니다. 숫자는 엣지 화면(홈 · 분석 리포트)과 같은 값입니다.")
    return "\n".join(L) + "\n"


# ───────────────────────────── 엑셀 ─────────────────────────────

def xlsx_bytes(rep: dict) -> bytes:
    """같은 내용의 엑셀(요약 · 많이 커진 폴더 · 소유자별 · 확장자별) — checkxlsx 의 쓰기 도구를 그대로 쓴다."""
    from . import checkxlsx as _xl
    buf = io.BytesIO()
    bk = _xl.Book(buf, title="주간 사용량 보고 — %s" % rep["host"], subject="isilon_usage")
    lk = _xl._Look(bk.styles)
    try:
        sh = bk.sheet("요약", 1, [46, 14, 14, 11, 14, 12, 14, 14, 18], freeze=(4, 1))
        sh.row([("주간 사용량 보고 — %s" % rep["host"], lk.title)], height=30)
        sh.row([("만든 때 %s · isilon_usage %s" % (when(rep["generated_at"]), rep["version"]), lk.sub)])
        sh.skip()
        sh.row([(h, lk.head if i == 0 else lk.head_r) for i, h in enumerate(
            ("경로", "조사 용량(B)", "파일 수", "사용률", "지난주 변화(B)", "견준 날수", "하루 증가(B)", "90%까지(일)", "완료 시각"))])
        r1 = sh.r + 1
        for x in rep["roots"]:
            f = x.get("forecast") or {}
            sh.row([(x["root_path"], lk.bold), lk.n(x["bytes"]), lk.n(x["files"]),
                    ((x["used_pct"] / 100.0) if x["used_pct"] is not None else None, lk.pct),
                    (x["delta"], lk.num), (round(x["span_days"], 1) if x["span_days"] is not None else None, lk.num),
                    (int(f["growth_per_day"]) if f.get("enough") and f.get("growth_per_day") is not None else None, lk.num),
                    (round(f["days_to_90pct"], 1) if f.get("days_to_90pct") is not None and f["days_to_90pct"] <= DAYS_MAX else None,
                     lk.num),
                    (when(x["finished_at"]), lk.cell)])
        sh.autofilter(r1 - 1, 1, sh.r, 9)        # 거르기(경로가 없어도 머리줄에)
        sh.close()
        sh = bk.sheet("많이 커진 폴더", 2, [46, 60, 16, 16])
        sh.row([(h, lk.head if i < 2 else lk.head_r) for i, h in enumerate(("경로", "폴더", "커진 양(B)", "지금(B)"))])
        for x in rep["roots"]:
            for g in x["growers"]:
                sh.row([(x["root_path"], lk.muted), (g["path"], lk.cell), lk.n(g["delta"]), lk.n(g["target_bytes"])])
        sh.autofilter(1, 1, sh.r, 4)
        sh.close()
        sh = bk.sheet("소유자별", 3, [46, 22, 12, 16, 14, 14])
        sh.row([(h, lk.head if i < 2 else lk.head_r) for i, h in enumerate(("경로", "소유자", "uid", "용량(B)", "파일 수", "스캔"))])
        for x in rep["roots"]:
            st = x.get("stats")
            for o in (st or {}).get("owners") or []:
                sh.row([(x["root_path"], lk.muted), (o["name"] or "", lk.cell), (o["uid"], lk.num), lk.n(o["bytes"]), lk.n(o["files"]),
                        ("#%d" % st["scan_id"], lk.muted_r)])
        sh.autofilter(1, 1, sh.r, 6)
        sh.close()
        sh = bk.sheet("확장자별", 4, [46, 18, 16, 14, 14])
        sh.row([(h, lk.head if i < 2 else lk.head_r) for i, h in enumerate(("경로", "확장자", "용량(B)", "파일 수", "스캔"))])
        for x in rep["roots"]:
            st = x.get("stats")
            for e in (st or {}).get("exts") or []:
                sh.row([(x["root_path"], lk.muted), (ext_label(e["ext"]), lk.cell), lk.n(e["bytes"]),
                        lk.n(e["files"]), ("#%d" % st["scan_id"], lk.muted_r)])
        sh.autofilter(1, 1, sh.r, 5)
        sh.close()
        bk.close()
    except Exception:
        bk.abort()
        raise
    return buf.getvalue()


def file_name(rep: dict) -> str:
    return "weekly_report_%s_%s.xlsx" % (re.sub(r"[^A-Za-z0-9_.-]", "_", rep["host"])[:40],
                                         time.strftime("%Y%m%d", time.localtime(rep["generated_at"])))


# ───────────────────────────── 보내기 ─────────────────────────────

def send(settings: dict, rep: dict) -> dict:
    """보고를 보낸다 → {"ok", "to"(받는 사람 수), "why"(실패 · 엑셀을 못 붙인 까닭), "attached"}."""
    cfg = normalize_settings(settings.get("weekly_report"))
    why = cannot_send(settings, cfg)
    if why:
        return {"ok": False, "to": 0, "why": why, "attached": False}
    to = recipients(settings, cfg)
    st = dict(settings, notify_email=", ".join(to))      # 받는 사람만 바꾼 설정(메일 서버 · 보내는 사람은 그대로)
    body, att, note = text(rep), None, ""
    if cfg["xlsx"]:
        try:
            data = xlsx_bytes(rep)
            if len(data) <= XLSX_MAX:
                att = [(file_name(rep), data, "application", "vnd.openxmlformats-officedocument.spreadsheetml.sheet")]
            else:
                note = "엑셀이 %s 를 넘어 붙이지 않았습니다" % human(XLSX_MAX)
        except Exception as e:  # noqa: BLE001 — 엑셀을 못 만들어도 글은 보낸다
            note = "엑셀을 만들지 못했습니다: %s" % str(e)[:120]
    if note:
        body += "\n(%s)\n" % note
    ok = _notify.send_email(st, subject(rep), body, attachments=att)
    if not ok and att:                   # 붙인 파일 때문에 거절됐을 수 있다 — 글만 다시
        ok = _notify.send_email(st, subject(rep), body + "\n(엑셀을 붙인 메일이 거절돼 글만 보냅니다)\n")
        att, note = None, "붙인 메일이 거절돼 글만 보냈습니다"
    return {"ok": bool(ok), "to": len(to), "why": None if ok else "메일을 보내지 못했습니다(서버 기록의 SMTP 오류를 보세요)",
            "attached": bool(att), "note": note}
