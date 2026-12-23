# 오프라인(폐쇄망) 다운로드 — 버전별 보관소

사내 미러가 불안정할 때를 대비해, **각 버전을 GitHub 에 그대로 보관**합니다(비공개 저장소 — 받으려면 로그인이나 토큰이 필요합니다).
git 없이 브라우저나 `curl` 로 원하는 버전을 받아 폐쇄망 서버로 옮겨 바로 실행하세요.
(`tar.gz` 또는 `zip` **한 개가 프로그램 전체**입니다.)

## 🚀 엣지 신규 설치 — 한 줄 (curl | bash)

새 엣지(스캐너) 서버에서 **한 줄**이면: 최신본 다운로드 → 검증 → `/opt/isilon_edge` 설치 →
systemd 서비스(`isilon-edge`) 등록·기동까지 끝납니다. 같은 줄을 다시 실행하면 업그레이드입니다.

> ⚠ **`<GitHub_PAT>`·`<HQ-IP>` 같은 꺾쇠 표기는 자리표시자입니다 — 꺾쇠 `< >` 는 빼고 실제 값만**
> 넣으세요. `< >` 를 그대로 두면 셸이 리다이렉션으로 해석해 `parse error near ';'` 가 납니다.
> 예: `TOKEN=ghp_AbC123...`. (root 로 실행 중이면 `sudo` 는 빼도 됩니다.)
>
> **`--base-url` 은 꼭 줘야 합니다.** 설치 스크립트는 어디서 받을지(다운로드 베이스)를 모르면
> “다운로드 베이스가 없습니다”로 끝납니다(환경변수 `IU_MIRROR_ROOT` 로 줘도 됩니다).

**① 사내(폐쇄망) 미러에서 받기** — 토큰이 필요 없습니다:
```bash
B=<미러 주소>/claude/upbeat-bell-cXX8f; curl -fsSL "$B/tools/install_edge.sh" | sudo bash -s -- --base-url "$B" --mount-base /mnt/isilon
```

**② 이 저장소(GitHub)에서 받기 — 비공개(private) 저장소라 GitHub 토큰(PAT)이 필요합니다:**
```bash
TOKEN=<GitHub_PAT>; S=$(curl -fsSL -H "Authorization: Bearer $TOKEN" -H "Accept: application/vnd.github.raw" "https://api.github.com/repos/noainred/isilon_good/contents/tools/install_edge.sh?ref=claude/upbeat-bell-cXX8f") && printf '%s\n' "$S" | sudo GITHUB_TOKEN="$TOKEN" bash -s -- --base-url https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f --mount-base /mnt/isilon
```
- `<GitHub_PAT>` = 이 repo **읽기** 권한이 있는 개인 액세스 토큰. 토큰을 한 번만 넣으면
  스크립트 내려받기와 패키지 다운로드 양쪽에 쓰입니다(스크립트는 베이스가 `github.com` 이고
  `GITHUB_TOKEN` 이 있으면 GitHub API 로 받습니다).
- `--mount-base /mnt/isilon` 뒤에 옵션을 더 붙일 수 있습니다:
  `--port 8765` · `--api-token <포탈연동토큰>` · `--data-dir DIR` · `--install-dir DIR` ·
  `--tmp-dir DIR` · `--branch <브랜치>`.
- **포탈에 자동 등록**: `--hq http://<HQ-IP>:8800` 을 추가하면 설치 직후 이 엣지가 포탈에
  스스로 등록됩니다(자기 IP·api_token 전송 → 포탈 폴링이 바로 인증, 401 없음). 포탈에 로그인
  비밀번호가 있으면 `--enroll <등록 토큰>` 도 함께 줍니다(포탈 **노드·설정 → 🔑 계정 · 보안 →
  엣지 자기등록 토큰**에서 정한 값). 예: 위 줄의 끝에 `--hq http://<HQ-IP>:8800 --enroll <등록 토큰>`.

`curl` 이 없으면 `wget`:
```bash
TOKEN=<GitHub_PAT>; S=$(wget -qO- --header="Authorization: Bearer $TOKEN" --header="Accept: application/vnd.github.raw" "https://api.github.com/repos/noainred/isilon_good/contents/tools/install_edge.sh?ref=claude/upbeat-bell-cXX8f") && printf '%s\n' "$S" | sudo GITHUB_TOKEN="$TOKEN" bash -s -- --base-url https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f --mount-base /mnt/isilon
```

**③ 저장소를 공개(public)로 둔 때에만** 토큰 없이:
```bash
B=https://raw.githubusercontent.com/noainred/isilon_good/claude/upbeat-bell-cXX8f; curl -fsSL "$B/tools/install_edge.sh" | sudo bash -s -- --base-url "$B" --mount-base /mnt/isilon
```

> 설치 후 접속: `http://<서버IP>:8765/` · 로그: `journalctl -u isilon-edge -f`
> 여러 노드를 포탈에 한꺼번에 붙이려면 HQ 포탈의 **노드·설정 → 📋 노드 관리 → 🚀 원격 자동 구성**
> (IP만 입력 — 그 카드의 **② SSH로 원격 자동 설치 + 등록**까지 쓰면 한 번에 됩니다)이 더 편합니다.

## 🏛 포탈(HQ) 신규 설치 — 한 줄 (curl | bash)

여러 DC 를 집계하는 **HQ 통합 포탈**을 한 줄로: `/opt/isilon_portal` 설치 ·
`/data/isilon_portal_data` 데이터 · 포트 8800 · systemd 서비스 `isilon-portal` 등록·기동.
다시 실행하면 업그레이드. (포탈은 스캔을 안 하므로 `--mount-base` 가 없습니다.)
엣지와 같이 **`--base-url` 이 꼭 필요합니다.**

**사내 미러:**
```bash
B=<미러 주소>/claude/upbeat-bell-cXX8f; curl -fsSL "$B/tools/install_portal.sh" | sudo bash -s -- --base-url "$B" --port 8800
```
**이 저장소(GitHub — 비공개라 토큰 필요):**
```bash
TOKEN=<GitHub_PAT>; S=$(curl -fsSL -H "Authorization: Bearer $TOKEN" -H "Accept: application/vnd.github.raw" "https://api.github.com/repos/noainred/isilon_good/contents/tools/install_portal.sh?ref=claude/upbeat-bell-cXX8f") && printf '%s\n' "$S" | sudo GITHUB_TOKEN="$TOKEN" bash -s -- --base-url https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f --port 8800
```
옵션: `--port 8800` · `--data-dir DIR` · `--install-dir DIR` · `--branch <브랜치>`.

**저장소를 공개(public)로 둔 때에만** 토큰 없이:
```bash
B=https://raw.githubusercontent.com/noainred/isilon_good/claude/upbeat-bell-cXX8f; curl -fsSL "$B/tools/install_portal.sh" | sudo bash -s -- --base-url "$B" --port 8800
```

> 설치 후 접속: `http://<HQ-IP>:8800/` · 로그: `journalctl -u isilon-portal -f`
> 엣지(스캐너)는 위 '엣지 신규 설치' 한 줄로 따로(보통 다른 서버) 설치하세요.

## ♻️ 엣지 오프라인 업그레이드 — 포탈 릴리스 폴더에서 한 줄 (인터넷·토큰 불필요)

포탈 서버의 **릴리스 폴더**(기본 `/opt/isilon_release`)에 `isilon_usage-*.tar.gz` 하나만 두면,
각 엣지가 **인터넷·GitHub·토큰 없이** 포탈에서 받아 업그레이드합니다. 포탈 **노드·설정 →
⬆ 자동 업그레이드** 탭에서 폴더를 지정·확인할 수 있고(거기 한 줄 명령도 자동 표시), **엣지 콘솔**에서:
```bash
curl -fsSL "http://<HQ-IP>:8800/api/portal/release" | sudo tar -xz -C /opt/isilon_edge --strip-components=1 && sudo find /opt/isilon_edge -name __pycache__ -type d -prune -exec rm -rf {} + 2>/dev/null; (cd /opt/isilon_edge && python3 -m isilon_usage --version) && sudo systemctl restart isilon-edge
```
- 포탈이 그 폴더의 **가장 최신 버전** tarball 을 내려줍니다(파일명 버전 기준).
- 푸시(포탈→엣지)와 달리 **엣지가 당겨가므로** 노드 등록·인바운드 접근이 필요 없습니다.
- root 로 실행 중이면 `sudo` 는 빼도 됩니다. (`<HQ-IP>` 는 꺾쇠 빼고 실제 포탈 주소)

---

## 📦 버전 목록 (버전별 다운로드)
표의 링크는 GitHub 에 로그인한 브라우저로 받습니다(명령줄은 아래 ‘받기’ 절). 기계 판독용 목록은 `versions.json`.

<!-- VERSIONS:START -->
| 버전 | 호환 | tar.gz | zip |
|------|------|--------|-----|
| **2.24.1** (latest) | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-2.24.1.tar.gz) (3429 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-2.24.1.zip) |
| **2.24.0** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-2.24.0.tar.gz) (3422 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-2.24.0.zip) |
| **2.23.0** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-2.23.0.tar.gz) (3395 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-2.23.0.zip) |
| **2.22.0** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-2.22.0.tar.gz) (3383 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-2.22.0.zip) |
| **2.21.1** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-2.21.1.tar.gz) (3377 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-2.21.1.zip) |
| **2.21.0** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-2.21.0.tar.gz) (3375 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-2.21.0.zip) |
| **2.20.5** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-2.20.5.tar.gz) (3332 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-2.20.5.zip) |
| **2.20.4** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-2.20.4.tar.gz) (3328 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-2.20.4.zip) |
| **2.20.3** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-2.20.3.tar.gz) (3327 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-2.20.3.zip) |
| **2.20.2** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-2.20.2.tar.gz) (3326 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-2.20.2.zip) |
| **2.20.1** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-2.20.1.tar.gz) (3325 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-2.20.1.zip) |
| **2.20.0** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-2.20.0.tar.gz) (3325 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-2.20.0.zip) |
| **2.19.0** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-2.19.0.tar.gz) (3316 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-2.19.0.zip) |
| **2.18.1** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-2.18.1.tar.gz) (3306 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-2.18.1.zip) |
| **2.18.0** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-2.18.0.tar.gz) (3303 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-2.18.0.zip) |
| **2.17.0** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-2.17.0.tar.gz) (3286 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-2.17.0.zip) |
| **2.16.1** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-2.16.1.tar.gz) (3257 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-2.16.1.zip) |
| **2.16.0** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-2.16.0.tar.gz) (3250 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-2.16.0.zip) |
| **2.15.0** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-2.15.0.tar.gz) (3241 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-2.15.0.zip) |
| **2.14.0** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-2.14.0.tar.gz) (3214 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-2.14.0.zip) |
| **2.13.0** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-2.13.0.tar.gz) (3153 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-2.13.0.zip) |
| **2.12.0** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-2.12.0.tar.gz) (3094 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-2.12.0.zip) |
| **2.11.0** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-2.11.0.tar.gz) (3067 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-2.11.0.zip) |
| **2.10.0** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-2.10.0.tar.gz) (3034 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-2.10.0.zip) |
| **2.9.0** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-2.9.0.tar.gz) (3020 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-2.9.0.zip) |
| **2.8.0** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-2.8.0.tar.gz) (3002 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-2.8.0.zip) |
| **2.7.0** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-2.7.0.tar.gz) (2992 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-2.7.0.zip) |
| **2.6.0** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-2.6.0.tar.gz) (2984 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-2.6.0.zip) |
| **2.5.0** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-2.5.0.tar.gz) (2966 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-2.5.0.zip) |
| **2.4.0** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-2.4.0.tar.gz) (2950 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-2.4.0.zip) |
| **2.3.0** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-2.3.0.tar.gz) (2934 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-2.3.0.zip) |
| **2.2.0** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-2.2.0.tar.gz) (2921 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-2.2.0.zip) |
| **2.1.0** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-2.1.0.tar.gz) (2882 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-2.1.0.zip) |
| **2.0.2** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-2.0.2.tar.gz) (2847 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-2.0.2.zip) |
| **2.0.1** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-2.0.1.tar.gz) (2846 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-2.0.1.zip) |
| **2.0.0** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-2.0.0.tar.gz) (826 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-2.0.0.zip) |
| **1.99.52** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.99.52.tar.gz) (802 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.99.52.zip) |
| **1.99.51** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.99.51.tar.gz) (794 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.99.51.zip) |
| **1.99.50** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.99.50.tar.gz) (783 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.99.50.zip) |
| **1.99.49** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.99.49.tar.gz) (767 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.99.49.zip) |
| **1.99.48** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.99.48.tar.gz) (745 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.99.48.zip) |
| **1.99.47** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.99.47.tar.gz) (656 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.99.47.zip) |
| **1.99.46** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.99.46.tar.gz) (654 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.99.46.zip) |
| **1.99.45** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.99.45.tar.gz) (652 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.99.45.zip) |
| **1.99.44** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.99.44.tar.gz) (650 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.99.44.zip) |
| **1.99.43** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.99.43.tar.gz) (633 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.99.43.zip) |
| **1.99.42** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.99.42.tar.gz) (630 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.99.42.zip) |
| **1.99.41** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.99.41.tar.gz) (628 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.99.41.zip) |
| **1.99.40** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.99.40.tar.gz) (604 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.99.40.zip) |
| **1.99.39** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.99.39.tar.gz) (599 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.99.39.zip) |
| **1.99.38** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.99.38.tar.gz) (594 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.99.38.zip) |
| **1.99.37** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.99.37.tar.gz) (588 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.99.37.zip) |
| **1.99.36** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.99.36.tar.gz) (584 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.99.36.zip) |
| **1.99.35** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.99.35.tar.gz) (580 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.99.35.zip) |
| **1.99.34** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.99.34.tar.gz) (574 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.99.34.zip) |
| **1.99.33** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.99.33.tar.gz) (569 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.99.33.zip) |
| **1.99.32** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.99.32.tar.gz) (554 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.99.32.zip) |
| **1.99.31** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.99.31.tar.gz) (550 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.99.31.zip) |
| **1.99.30** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.99.30.tar.gz) (548 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.99.30.zip) |
| **1.99.29** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.99.29.tar.gz) (544 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.99.29.zip) |
| **1.99.28** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.99.28.tar.gz) (547 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.99.28.zip) |
| **1.99.27** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.99.27.tar.gz) (545 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.99.27.zip) |
| **1.99.26** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.99.26.tar.gz) (538 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.99.26.zip) |
| **1.99.25** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.99.25.tar.gz) (534 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.99.25.zip) |
| **1.99.24** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.99.24.tar.gz) (525 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.99.24.zip) |
| **1.99.23** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.99.23.tar.gz) (512 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.99.23.zip) |
| **1.99.22** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.99.22.tar.gz) (512 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.99.22.zip) |
| **1.99.21** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.99.21.tar.gz) (511 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.99.21.zip) |
| **1.99.20** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.99.20.tar.gz) (509 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.99.20.zip) |
| **1.99.19** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.99.19.tar.gz) (498 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.99.19.zip) |
| **1.99.18** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.99.18.tar.gz) (496 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.99.18.zip) |
| **1.99.17** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.99.17.tar.gz) (493 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.99.17.zip) |
| **1.33.0** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.33.0.tar.gz) (230 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.33.0.zip) |
| **1.32.1** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.32.1.tar.gz) (226 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.32.1.zip) |
| **1.32.0** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.32.0.tar.gz) (225 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.32.0.zip) |
| **1.31.5** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.31.5.tar.gz) (224 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.31.5.zip) |
| **1.31.4** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.31.4.tar.gz) (222 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.31.4.zip) |
| **1.31.3** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.31.3.tar.gz) (220 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.31.3.zip) |
| **1.31.2** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.31.2.tar.gz) (220 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.31.2.zip) |
| **1.31.1** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.31.1.tar.gz) (220 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.31.1.zip) |
| **1.31.0** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.31.0.tar.gz) (218 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.31.0.zip) |
| **1.30.4** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.30.4.tar.gz) (215 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.30.4.zip) |
| **1.30.3** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.30.3.tar.gz) (215 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.30.3.zip) |
| **1.30.2** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.30.2.tar.gz) (214 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.30.2.zip) |
| **1.30.1** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.30.1.tar.gz) (213 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.30.1.zip) |
| **1.30.0** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.30.0.tar.gz) (213 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.30.0.zip) |
| **1.29.1** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.29.1.tar.gz) (210 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.29.1.zip) |
| **1.29.0** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.29.0.tar.gz) (209 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.29.0.zip) |
| **1.28.0** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.28.0.tar.gz) (203 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.28.0.zip) |
| **1.27.1** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.27.1.tar.gz) (201 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.27.1.zip) |
| **1.27.0** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.27.0.tar.gz) (200 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.27.0.zip) |
| **1.26.0** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.26.0.tar.gz) (197 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.26.0.zip) |
| **1.25.0** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.25.0.tar.gz) (191 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.25.0.zip) |
| **1.24.0** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.24.0.tar.gz) (182 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.24.0.zip) |
| **1.23.2** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.23.2.tar.gz) (176 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.23.2.zip) |
| **1.23.1** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.23.1.tar.gz) (173 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.23.1.zip) |
| **1.23.0** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.23.0.tar.gz) (173 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.23.0.zip) |
| **1.22.0** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.22.0.tar.gz) (166 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.22.0.zip) |
| **1.21.1** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.21.1.tar.gz) (162 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.21.1.zip) |
| **1.21.0** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.21.0.tar.gz) (161 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.21.0.zip) |
| **1.20.0** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.20.0.tar.gz) (157 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.20.0.zip) |
| **1.19.2** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.19.2.tar.gz) (152 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.19.2.zip) |
| **1.19.1** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.19.1.tar.gz) (152 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.19.1.zip) |
| **1.19.0** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.19.0.tar.gz) (151 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.19.0.zip) |
| **1.18.1** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.18.1.tar.gz) (149 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.18.1.zip) |
| **1.18.0** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.18.0.tar.gz) (148 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.18.0.zip) |
| **1.17.0** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.17.0.tar.gz) (143 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.17.0.zip) |
| **1.16.1** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.16.1.tar.gz) (139 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.16.1.zip) |
| **1.16.0** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.16.0.tar.gz) (137 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.16.0.zip) |
| **1.15.0** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.15.0.tar.gz) (133 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.15.0.zip) |
| **1.14.0** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.14.0.tar.gz) (131 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.14.0.zip) |
| **1.13.0** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.13.0.tar.gz) (124 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.13.0.zip) |
| **1.12.0** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.12.0.tar.gz) (123 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.12.0.zip) |
| **1.11.0** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.11.0.tar.gz) (119 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.11.0.zip) |
| **1.10.0** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.10.0.tar.gz) (116 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.10.0.zip) |
| **1.9.0** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.9.0.tar.gz) (112 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.9.0.zip) |
| **1.8.1** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.8.1.tar.gz) (111 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.8.1.zip) |
| **1.8.0** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.8.0.tar.gz) (111 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.8.0.zip) |
| **1.7.1** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.7.1.tar.gz) (108 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.7.1.zip) |
| **1.7.0** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.7.0.tar.gz) (108 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.7.0.zip) |
| **1.6.0** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.6.0.tar.gz) (105 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.6.0.zip) |
| **1.5.0** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.5.0.tar.gz) (103 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.5.0.zip) |
| **1.4.2** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.4.2.tar.gz) (102 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.4.2.zip) |
| **1.4.1** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.4.1.tar.gz) (102 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.4.1.zip) |
| **1.4.0** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.4.0.tar.gz) (101 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.4.0.zip) |
| **1.3.1** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.3.1.tar.gz) (99 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.3.1.zip) |
| **1.3.0** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.3.0.tar.gz) (96 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.3.0.zip) |
| **1.2.0** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.2.0.tar.gz) (85 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.2.0.zip) |
| **1.1.9** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.1.9.tar.gz) (76 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.1.9.zip) |
| **1.1.8** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.1.8.tar.gz) (75 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.1.8.zip) |
| **1.1.7** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.1.7.tar.gz) (73 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.1.7.zip) |
| **1.1.6** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.1.6.tar.gz) (69 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.1.6.zip) |
| **1.1.5** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.1.5.tar.gz) (68 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.1.5.zip) |
| **1.1.4** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.1.4.tar.gz) (64 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.1.4.zip) |
| **1.1.3** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.1.3.tar.gz) (63 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.1.3.zip) |
| **1.1.2** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.1.2.tar.gz) (63 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.1.2.zip) |
| **1.1.1** | Python 3.6+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.1.1.tar.gz) (62 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.1.1.zip) |
| **1.1.0** | Python 3.7+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.1.0.tar.gz) (60 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.1.0.zip) |
| **1.0.0** | Python 3.7+ | [tar.gz](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.0.0.tar.gz) (46 KB) | [zip](https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-1.0.0.zip) |
<!-- VERSIONS:END -->

> ⚠️ 1.0.0 / 1.1.0 은 **Python 3.7+** 전용입니다. RHEL/CentOS 7 의 기본 **Python 3.6**
> 에서는 **1.1.1 이상**을 받으세요.

## ⬇️ 받기 — 브라우저 · 토큰(`curl`)
**이 저장소는 비공개(private)입니다.** 위 표의 링크는 GitHub 에 로그인한 브라우저에서 눌러 받습니다.
명령줄에서는 주소만으로는 받아지지 않고(404), 토큰(PAT)으로 GitHub API 를 통해 받습니다
(`Accept: application/vnd.github.raw` 로 받으면 100MB 까지 됩니다):
```bash
# 최신본(이름 고정) — 항상 가장 최신 버전
curl -fL -H "Authorization: Bearer <GitHub_PAT>" -H "Accept: application/vnd.github.raw" \
     -o isilon_usage-latest.tar.gz \
  "https://api.github.com/repos/noainred/isilon_good/contents/download/isilon_usage-latest.tar.gz?ref=claude/upbeat-bell-cXX8f"

# 특정 버전 받기 (예: 2.17.0)
curl -fL -H "Authorization: Bearer <GitHub_PAT>" -H "Accept: application/vnd.github.raw" \
     -o isilon_usage-2.17.0.tar.gz \
  "https://api.github.com/repos/noainred/isilon_good/contents/download/isilon_usage-2.17.0.tar.gz?ref=claude/upbeat-bell-cXX8f"
```
받은 파일이 맞는지는 `versions.json` 의 `sha256`(zip 은 `sha256_zip`)과 견줍니다:
`sha256sum isilon_usage-2.17.0.tar.gz`.

> 저장소를 공개로 둔 때에는 토큰 없이 `wget https://github.com/noainred/isilon_good/raw/claude/upbeat-bell-cXX8f/download/isilon_usage-latest.tar.gz`
> 로 받습니다. GitHub 파일 페이지(`/blob/...`)가 아니라 **`/raw/`** 주소를 쓰세요(`/blob/` 은 HTML 이 받아집니다).

## 설치/실행 (압축 해제만으로 — 별도 설치 불필요, Python 3.6+)
```bash
tar xzf isilon_usage-latest.tar.gz         # 또는 unzip isilon_usage-latest.zip
cd isilon_usage-*/
python3 -m isilon_usage --version          # 예: isilon_usage 2.17.0 (schema 17)

python3 -m isilon_usage serve --data-dir /var/lib/isilon_usage \
        --mount-base /mnt/isilon --port 8765
```
표준 라이브러리만으로 동작합니다(psutil 은 선택). 자세한 사용법은 압축본 안의
`docs/USER_GUIDE.md` 참고.

## 압축본 재생성 / 새 버전 추가
```bash
python3 tools/make_release.py     # 현재 버전 + latest + 과거 버전 보관 + 인덱스 갱신
```
make_release.py 는 **기존 버전을 지우지 않고 누적**하며, `versions.json` 과 위
버전 표를 자동으로 갱신합니다.
