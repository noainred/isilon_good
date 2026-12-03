"""패키지에 실려 다니는 파일의 목록과, 화면이 부르는 정적 파일(글꼴) — 단일 소스.

엣지(server.py)·포탈(portal.py)이 같은 목록으로 같은 파일을 내려주고, 포탈→엣지 번들·시놀로지 패키지도
이 목록으로 묶는다. 목록이 곳곳에 따로 있으면 한 곳만 고쳐져 '화면은 글꼴을 부르는데 묶음엔 없는' 일이 난다.

글꼴: Pretendard(SIL Open Font License 1.1) 원본 파일을 고치지 않고 그대로 싣는다. 라이선스 전문은
fonts/Pretendard-OFL.txt 로 함께 배포한다(라이선스 조건). 폐쇄망에서도 엣지·포탈이 직접 내려주므로
외부 사이트에 접속하지 않는다.
"""
import os
from typing import List, Optional, Tuple

HERE = os.path.dirname(os.path.abspath(__file__))

# 패키지 폴더 바로 아래에서 배포 묶음에 넣는 파일 종류(.js: 영어 토글, .css: 공통 테마)
CODE_EXTS = (".py", ".html", ".js", ".css")

# 화면이 부르는 주소 → (패키지 안 상대경로, Content-Type). 여기 없는 주소는 내려주지 않는다(임의 파일 노출 방지).
STATIC = {
    "/fonts/PretendardVariable.woff2": ("fonts/PretendardVariable.woff2", "font/woff2"),
    "/fonts/Pretendard-OFL.txt": ("fonts/Pretendard-OFL.txt", "text/plain; charset=utf-8"),
}

# 글꼴은 버전이 바뀌면 주소(?v=)를 바꾸므로 브라우저가 오래 보관해도 된다(2MB 를 화면 열 때마다 다시 받지 않게).
STATIC_CACHE = "public, max-age=604800"


def shipped_files(pkg_dir: str = HERE) -> List[str]:
    """배포 묶음에 넣을 파일의 패키지 안 상대경로(코드·화면 + 정적 파일). 없는 정적 파일은 뺀다."""
    out = [n for n in sorted(os.listdir(pkg_dir)) if n.endswith(CODE_EXTS)]
    for rel in sorted(rel for rel, _ctype in STATIC.values()):
        if os.path.isfile(os.path.join(pkg_dir, rel)):
            out.append(rel)
    return out


def static_file(url_path: str, pkg_dir: str = HERE) -> Optional[Tuple[bytes, str]]:
    """화면이 부른 정적 파일의 (내용, Content-Type). 목록에 없거나 파일이 없으면 None(→ 404)."""
    ent = STATIC.get(url_path)
    if not ent:
        return None
    try:
        with open(os.path.join(pkg_dir, ent[0]), "rb") as fh:
            return fh.read(), ent[1]
    except OSError:
        return None
