# Docker 로 실행하기

The Davinci NAS Management 는 **순수 Python 표준 라이브러리**라 `pip install` 이 필요 없습니다 →
Dockerfile 이 아주 단순하고, **인터넷 없이(폐쇄망)** 도 빌드/배포됩니다. 자원 모니터는 psutil 없이
`/proc` 폴백으로 동작합니다(리눅스 컨테이너면 충분).

## 가장 간단 — docker compose
`docker-compose.yml` 의 `volumes:` 에서 **콜론 앞의 호스트 경로**(`/mnt/isilon:/mnt/isilon:ro` 의 첫 번째)만 실제
NAS 마운트 경로로 바꾼 뒤(콜론 뒤의 컨테이너 안 경로와 `--mount-base` 는 그대로 둡니다):
```bash
docker compose up -d        # 시작
docker compose logs -f      # 로그
# 접속: http://<호스트-IP>:8765
docker compose down         # 중지
```
> `docker-compose.yml` 은 저장소(git)에 있고 **릴리스 압축본에는 들어 있지 않습니다**(압축본에는 `Dockerfile` 만).
> 압축본만 있으면 아래 ‘폐쇄망 배포’의 `docker build` · `docker run` 을 쓰거나 이 파일을 따로 가져오세요.

## docker 명령으로 직접
```bash
docker build -t isilon-usage:latest .
# -v /mnt/isilon…:ro = 스캔 대상 NAS(읽기전용) · -v isilon_data:/data = 설정·DB 영속 볼륨
docker run -d --name isilon-usage -p 8765:8765 \
    -v /mnt/isilon:/mnt/isilon:ro \
    -v isilon_data:/data \
    isilon-usage:latest \
    serve --data-dir /data --host 0.0.0.0 --port 8765 --mount-base /mnt/isilon
```
- **임시 관리 비밀번호**: 처음 띄우면 실행 폴더(컨테이너의 `/app`)에 `info.MD` 로 남습니다 — 컨테이너 안이라
  컨테이너를 다시 만들면 사라집니다(설정의 '임시 비밀번호' 표시는 볼륨에 남음). 처음 띄운 뒤 `docker exec isilon-usage cat /app/info.MD`
  로 확인해 화면에서 비밀번호를 바꾸거나, 잃었으면 `docker exec isilon-usage python3 -m isilon_usage reset-password --data-dir /data` 로 새로 만드세요.
- **스캔 대상**은 `-v 호스트경로:컨테이너경로:ro` 로 넣고, `--mount-base` 로 그 경로를 웹 화면의 기본 경로로 둡니다(컨테이너 안에서 보이는 것은 `-v` 로 넣은 것뿐).
  여러 개면 `-v` 를 여러 번(또는 상위 마운트 하나). 웹 UI 에서 컨테이너 안 경로(예: `/mnt/isilon/...`)를 지정해 스캔합니다.
- **데이터 영속**: `/data` 를 볼륨으로 두면 설정·스캔 DB 가 컨테이너 교체/업그레이드에도 보존됩니다.
- **NFS 를 직접** 붙이려면 호스트에서 마운트 후 그 경로를 `-v ...:ro` 로 넣는 게 가장 간단합니다.

## 폐쇄망(에어갭) 배포
인터넷 되는 곳에서 이미지를 만들어 파일로 옮깁니다:
```bash
# (버전은 예시입니다 — `python3 -m isilon_usage --version` 의 값에 맞추세요)
docker build -t isilon-usage:2.17.0 .
docker save isilon-usage:2.17.0 | gzip > isilon-usage-docker-2.17.0.tar.gz
# → USB 등으로 옮긴 뒤, 대상 호스트에서:
docker load < isilon-usage-docker-2.17.0.tar.gz
```
사내 레지스트리의 파이썬 베이스만 쓸 수 있다면 빌드 시 지정:
```bash
docker build --build-arg BASE=<사내레지스트리>/python:3.12-slim -t isilon-usage:latest .
```
(베이스는 Python 3.6+ 면 무엇이든 됩니다 — 표준 라이브러리만 쓰므로.)

## 업그레이드
새 코드로 이미지를 다시 빌드(또는 새 이미지 load)한 뒤 컨테이너만 교체하면 됩니다. `/data` 볼륨은 그대로 두므로
설정·이력이 보존됩니다:
```bash
docker compose build && docker compose up -d      # compose
# 또는
docker rm -f isilon-usage && docker run -d ... isilon-usage:<새버전> ...
```

## 참고
- **포트**: 기본 8765. 바꾸려면 `-p 9000:8765` (호스트 9000 → 컨테이너 8765) 또는 `--port` 도 함께 바꿔 맞추세요.
- **비루트 실행**을 원하면 `docker run --user 1000:1000 ...` — 단 마운트한 NAS 경로를 그 UID 가 읽을 수 있어야 합니다.
- **자원 모니터 정밀도**를 높이려면(선택) 이미지에 psutil 을 추가할 수 있습니다:
  `RUN pip install --no-cache-dir psutil` (인터넷 필요). 없어도 `/proc` 폴백으로 정상 동작합니다.
- **방화벽**: 호스트에서 8765/TCP 를 허용하세요.
- **‘찾은 파일 지우기’를 쓸 때**: 위 예시는 NAS 를 읽기 전용(`:ro`)으로 붙입니다 — 지우기(기본 꺼짐)를 쓰려면
  읽기 전용을 빼야 합니다. 용량 조사와 내용 점검만 한다면 `:ro` 를 그대로 두세요.
