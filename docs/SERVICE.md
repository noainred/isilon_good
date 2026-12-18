# 서비스로 실행하기 (systemd)

대시보드(`serve`)를 **systemd 서비스**로 돌리면: 부팅 시 자동 시작, 비정상 종료 시
자동 재시작, SSH 세션이 끊겨도 계속 실행, `journalctl` 로 로그 확인이 됩니다.
(Rocky/RHEL/CentOS 등 systemd 환경 기준.)

> 유닛 템플릿: [`packaging/isilon-edge.service`](../packaging/isilon-edge.service)

---

> 참고: `tools/install_edge.sh` / `tools/install_portal.sh` 로 설치했다면 유닛을 스크립트가 직접 만들고
> 갱신합니다 — 이 문서의 손 설치를 따로 할 필요가 없습니다. 그때의 기본 위치는 이 문서와 다릅니다
> (엣지 데이터 `/data/isilon_edge_data`, 포탈 `/opt/isilon_portal` · `/data/isilon_portal_data`).
> 두 방식을 섞지 말고 한쪽을 고르세요.

## 1. 코드 배치

폐쇄망이면 압축본을 풀어 **패키지 디렉터리만** 고정 위치에 둡니다.

```bash
sudo mkdir -p /opt/isilon_edge
unzip isilon_usage-latest.zip                      # isilon_usage-<버전>/ 생성
sudo cp -r isilon_usage-*/isilon_usage /opt/isilon_edge/
# 결과: /opt/isilon_edge/isilon_usage/  (패키지)  → python3 -m isilon_usage 가능
python3 -m isilon_usage --version                  # 동작 확인(해당 폴더에서)
```

> (대안) `pip install .` 로 설치했다면 콘솔 명령 `isilon-usage` 가 생기므로
> `ExecStart=/usr/bin/isilon-usage serve …` 로 쓰고 `WorkingDirectory` 는 임의 폴더면 됩니다.

## 2. (선택) 전용 계정

루트로 돌려도 되지만, 보안상 **읽기 권한만 가진 전용 계정**을 권장합니다.
단, 그 계정이 **대상 NFS 마운트를 읽을 수 있어야** 합니다(NFS 권한/uid 매핑 확인).
데이터 폴더에는 **쓰기** 권한이 있어야 합니다:
`sudo mkdir -p /data/isilon_usage && sudo chown isilon:isilon /data/isilon_usage`.
(‘찾은 파일 지우기’를 쓸 엣지라면 그 계정이 대상 파일을 지울 수 있어야 합니다 — 기본은 꺼져 있습니다.)

```bash
sudo useradd --system --no-create-home --shell /usr/sbin/nologin isilon
# 유닛에서 User=isilon / Group=isilon 주석 해제
```

## 3. 유닛 설치 + 수정

```bash
sudo cp packaging/isilon-edge.service /etc/systemd/system/isilon-edge.service
sudo vi /etc/systemd/system/isilon-edge.service
#  - WorkingDirectory = /opt/isilon_edge
#  - --data-dir /data/isilon_usage      (기본값; 절대경로라 코드 업그레이드에도 설정 보존)
#  - --mount-base /mnt/hadoop           (웹 화면의 기본 경로)
#  - --host / --port                    (LAN 접근이면 0.0.0.0)
```

## 4. 시작 + 자동시작 등록

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now isilon-edge      # 지금 시작 + 부팅 시 자동 시작
sudo systemctl status isilon-edge            # 상태 확인
journalctl -u isilon-edge -f                 # 실시간 로그
```

브라우저로 `http://<서버IP>:8765/` 접속 → 대시보드. 스캔은 왼쪽 메뉴 **스캔 → 새 스캔·진행**에서 경로를
고르고 **▶ 이 디렉터리 스캔 시작**을 눌러 시작합니다.

---

## 관리 명령

| 동작 | 명령 |
|---|---|
| 상태 | `systemctl status isilon-edge` |
| 시작/중지/재시작 | `systemctl {start,stop,restart} isilon-edge` |
| 로그(실시간/최근) | `journalctl -u isilon-edge -f` / `journalctl -u isilon-edge -n 200` |
| 자동시작 끄기 | `systemctl disable isilon-edge` |

## 코드 업데이트

```bash
# 새 버전 패키지로 교체 후 재시작. 돌던 스캔은 종료 신호(SIGTERM) 때 '재개 대상'으로 표시되어,
# 새 프로세스가 뜨면 자동으로 이어서 스캔한다(pscan 은 끝난 작업 단위 이후만 다시 훑는다).
sudo cp -r isilon_usage-<새버전>/isilon_usage /opt/isilon_edge/
sudo systemctl restart isilon-edge
```

> **같은 버전 안에서** 화면만 고친 경우에 한해 `isilon_usage/dashboard.html` 만 덮어쓰고 브라우저
> 하드 리프레시(Ctrl+Shift+R)로 적용할 수 있습니다. 버전이 다르면 `isilon_usage/` 폴더 전체를
> 교체하세요(화면은 같은 버전의 서버 API 와 `theme.css` · `i18n_en.js` 에 맞물려 있습니다).

## 안전장치 설정 (min-free-gb / db-max-gb / fold-depth)

`serve` 명령줄이 아니라 **대시보드 '설정'(→ `<data-dir>/settings.json`)** 에서 적용됩니다.
서비스 기동 후 설정 화면에서 한 번 지정하면 이후 웹 스캔에 반영됩니다.

## 부팅 시 특정 경로를 자동 스캔하고 싶다면

대시보드 없이 스캔만 자동 시작하려면 `serve` 대신 `scan` 을 쓰는 별도 유닛을 둡니다(`run` 은 스캔 뒤에도 대시보드를 계속 띄우므로 맞지 않습니다).

```ini
ExecStart=/usr/bin/python3 -m isilon_usage scan /mnt/hadoop \
    --data-dir /var/lib/isilon_usage --fold-depth 5 --min-free-gb 5 --db-max-gb 30
Restart=no
```
(`scan` 은 끝나면 종료되므로 `Restart=no`. 종료 코드: 완료 0 · 일시정지 3 · 오류 1.)

## HQ에서 포탈과 스캐너 분리 운영 (업그레이드 격리)

HQ 서버가 **로컬 디스크 스캔(`serve`)** 과 **글로벌 집계 포탈(`portal`)** 을 둘 다
돌릴 때, **포탈을 업그레이드/재시작해도 스캔이 중단되지 않게** 하려면 둘을 완전히
분리합니다. 둘은 원래 별도 프로세스이지만, **코드 디렉터리·data-dir·포트·서비스**를
나눠 두면 한쪽을 건드려도 다른 쪽에 절대 영향이 없습니다.

```
HQ 서버
├── /opt/isilon_edge/isilon_usage/     ← 스캐너 코드(serve)        :8765
│   └─ 서비스 isilon-edge         data-dir /data/isilon_usage
└── /opt/isilon_portal/isilon_usage/   ← 포탈 코드(portal)         :8800
    └─ 서비스 isilon-portal  data-dir /data/isilon_usage (스캐너와 공유 안전)
```

**설치 (두 디렉터리에 각각 패키지 배치)**
```bash
sudo mkdir -p /opt/isilon_edge /opt/isilon_portal
sudo cp -r isilon_usage-*/isilon_usage /opt/isilon_edge/      # 스캐너용
sudo cp -r isilon_usage-*/isilon_usage /opt/isilon_portal/    # 포탈용(별도 사본)

# 스캐너 유닛: WorkingDirectory=/opt/isilon_edge
sudo cp isilon_usage-*/packaging/isilon-edge.service        /etc/systemd/system/
# 포탈 유닛: WorkingDirectory=/opt/isilon_portal, 포트 8800
sudo cp isilon_usage-*/packaging/isilon-portal.service /etc/systemd/system/
sudo vi /etc/systemd/system/isilon-edge.service        # WorkingDirectory=/opt/isilon_edge
sudo vi /etc/systemd/system/isilon-portal.service # WorkingDirectory=/opt/isilon_portal (기본 /opt/isilon_edge 에서 변경)
sudo systemctl daemon-reload
sudo systemctl enable --now isilon-edge isilon-portal
```

**포탈만 업그레이드 (스캔 무중단)**
```bash
sudo cp -r isilon_usage-<새버전>/isilon_usage /opt/isilon_portal/   # 포탈 코드만 교체
sudo systemctl restart isilon-portal                          # 포탈만 재시작
# → /opt/isilon_edge 와 isilon_usage(스캐너)는 손대지 않음 = HQ 디스크 스캔 계속 진행
```

> 참고: 같은 디렉터리를 공유해도, **실행 중 프로세스는 시작 시점의 코드를 메모리에**
> 들고 돌기 때문에 파일을 바꿔도 그 프로세스는 영향받지 않습니다(재시작 전까지).
> 그래도 위처럼 **코드 사본·서비스를 분리**해 두면 실수로라도 스캐너를 건드릴 일이
> 없어 가장 안전합니다.

## 보안 (외부 노출 시 필수)

`--host 0.0.0.0` 은 모든 NIC에 노출됩니다. 신뢰망(사내 LAN)이 아니면:
- `--host 127.0.0.1` + nginx/Caddy 리버스 프록시(HTTPS + 인증), 또는 SSH 터널
- 대시보드 **작업 보호 비밀번호**(설정), `--lock-settings`(설정 편집 잠금)
- 처음 기동하면 임시 관리 비밀번호가 유닛의 `WorkingDirectory`(예: `/opt/isilon_edge`)의 `info.MD` 에
  만들어집니다(그 폴더에 쓸 수 없으면 데이터 폴더에). 확인한 뒤 설정 화면에서 바꾸세요. 잃어버렸으면
  `python3 -m isilon_usage reset-password --data-dir /data/isilon_usage`(포탈은 `--portal` 을 붙입니다).

자세한 내용: [SECURITY.md](../SECURITY.md)

## systemd 가 없는 환경

> 컨테이너/어플라이언스라면 **Docker([docs/DOCKER.md](DOCKER.md))** 또는 **Synology .spk([docs/SYNOLOGY.md](SYNOLOGY.md))**
> 로 상시 운영하는 편이 더 간단합니다. 아래는 systemd 도 컨테이너도 없을 때의 방법입니다.

```bash
# nohup (가장 간단) — 세션 끊겨도 유지
cd /opt/isilon_edge
nohup python3 -m isilon_usage serve --data-dir /data/isilon_usage \
      --mount-base /mnt/hadoop --host 0.0.0.0 --port 8765 \
      > /var/log/isilon_usage.log 2>&1 &
# 또는 tmux/screen 세션 안에서 실행
```
