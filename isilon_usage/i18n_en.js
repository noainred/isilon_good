/* i18n_en.js — The Davinci NAS Management: 한국어 원본 → 영어 토글(드롭인, 단일 소스).
 * 엣지 서버·포탈이 /i18n.js 로 서빙하고, portal.html·dashboard.html 이 <script src="/i18n.js"> 로 공유한다.
 * 마크업/렌더 로직을 수정하지 않고, DOM 텍스트노드·title/placeholder 를 '완결 라벨'만 정확 매칭해 치환한다
 * (사전에 없으면 한글 그대로 폴백 — 어순 깨짐 없음). 언어는 localStorage(iuLang)에 저장, 토글 버튼은 헤더에 주입.
 * 동적 문장(숫자 끼임)은 v1 범위 밖(폴백). 데이터·동작·색상 임계는 무변경. */
(function () {
  "use strict";
  var DICT = {
    // --- 공통/짧은 라벨 ---
    "노드": "Node", "지역": "Region", "상태": "Status", "설정": "Settings", "경로": "Path",
    "파일": "Files", "사용": "Used", "사용량": "Usage", "용량": "Capacity", "스토리지": "Storage",
    "디렉터리": "Directory", "결과": "Result", "요약": "Summary", "시작": "Start", "중지": "Stop",
    "저장": "Save", "닫기": "Close", "✕ 닫기": "✕ Close", "추가": "Add", "조회": "Query", "질문": "Ask",
    "검증": "Verify", "오류": "Error", "손실": "Loss", "동작": "Action", "작업": "Task", "예약": "Schedule",
    "엔진": "Engine", "백엔드": "Backend", "기준": "Basis", "깊이": "Depth", "단계": "Level", "유형": "Type",
    "이름": "Name", "주소": "Address", "계정": "Account", "지연": "Latency", "측정": "Measure", "탐색": "Discovery",
    "판정": "Verdict", "비교": "Compare", "경로 비교": "Path Compare", "분포": "Distribution", "비고": "Note",
    "비중": "Share", "자원": "Resources", "추이": "Trend", "회차": "Run", "루트": "Root", "(루트)": "(root)",
    "현재": "Current", "보기": "View", "하위": "Sub", "전체 노드": "All Nodes", "전체 용량": "Total Capacity",
    "조사 용량": "Scanned", "직접 용량": "Own Size", "재귀 용량": "Recursive Size", "논리 크기": "Logical Size",
    "사용 용량": "Used Capacity", "용량 기준": "Size Basis", "파일 수": "File Count", "총 파일 수": "Total Files",
    "디렉터리 수": "Directory Count", "하위디렉터리": "Subdirectories", "상위 폴더": "Parent Folder",
    "최대 깊이": "Max Depth", "최소/최대": "Min/Max", "최대 대비": "vs Max", "크기 변화": "Size Change",
    "파일수 변화": "File Count Change", "파일(재귀)": "Files (recursive)", "파일 수(재귀)": "File Count (recursive)",
    "소요 시간": "Elapsed", "완료 예상시각": "ETA", "예상 잔여(ETA)": "Remaining (ETA)", "평균 지연": "Avg Latency",
    "무응답 노드": "Unresponsive", "도달 가능 노드": "Reachable Nodes", "노드 온라인": "Nodes Online",
    "진행 중 스캔": "Active Scans", "관리 중 루트 수": "Managed Roots", "루트 (최신 스캔)": "Root (latest scan)",
    "탐색된 디렉터리": "Discovered Dirs", "집계 완료 디렉터리": "Aggregated Dirs", "현재 진행 상황": "Progress",
    "표시 이름(선택)": "Display Name (optional)", "표시할 워커 수": "Workers to show", "표시할 워커 수:": "Workers to show:",
    "표시 구간:": "Window:", "버킷:": "Bucket:", "화면 표시": "Display", "이번 재시작 후": "Since restart",
    "전 노드 합계": "All nodes total", "최근 동기화 기준": "As of last sync", "마지막 스캔": "Last Scan",
    "마지막 동기화": "Last Sync", "스캐너 PID": "Scanner PID", "앱 버전": "App Version",
    "커밋 배치 크기": "Commit batch size", "DB 크기(생존 지표)": "DB size (liveness)",
    "DB 디스크 여유": "DB disk free", "로그 디스크 여유": "Log disk free", "서버 메모리": "Server RAM",
    "스왑 사용": "Swap used", "파일시스템 사용": "Filesystem used", "파일시스템 여유": "Filesystem free",
    "파일시스템 전체": "Filesystem total", "디스크 사용": "Disk used", "마운트 상태": "Mount status",
    "확인된 사용량 / 전체 디스크 사용량": "Scanned usage / total disk usage",
    "조사 용량 합계": "Total scanned", "총 사용 용량 (전 DC)": "Total Used (all DCs)",
    "스토리지(루트)": "Storage (roots)", "시간당 처리용량": "Throughput/hr", "시간당 처리량": "Throughput/hr",
    "상위 디렉터리 표시 개수": "Top directories to show", "오류(접근불가) 디렉터리": "Error (inaccessible) dirs",
    "관리 중 루트": "Managed roots", "누적(fold 시 보존)": "Cumulative (kept when folded)",
    "누적(fold 시 보존)": "Cumulative (kept when folded)", "경과 시간(누적 작업)": "Elapsed (cumulative)",
    "예상 잔여(ETA)": "Remaining (ETA)",
    // --- 시간/단위 ---
    "초": "sec", "분": "min", "1분": "1 min", "5분": "5 min", "10분": "10 min", "30초": "30 sec",
    "5초": "5 sec", "1시간": "1 h", "1일": "1 day", "7일": "7 days", "30일": "30 days", "90일": "90 days",
    "365일": "365 days", "24시간": "24 h", "분마다": "per min", "분 마다": "per min", "시간 마다": "per hour",
    "일 마다": "per day", "주 마다": "per week", "개월 마다": "per month", "반복주기": "Interval", "복제 주기": "Replication interval",
    "반복 단위": "Repeat unit", "복제 단위": "Replication unit", "반복 간격(Y)": "Interval (every N)",
    "자원 샘플링 주기(초)": "Resource sampling interval (s)", "대시보드 새로고침(ms)": "Dashboard refresh (ms)",
    "응답 대기(초)": "Response timeout (s)", "실행 시각": "Run time", "시작 월": "Start month", "시작 일": "Start day",
    "🔄 5초 자동": "🔄 auto 5s", "자동(1.5s)": "auto (1.5s)", "🔄 지금 확인": "🔄 Check now",
    // --- 버튼/액션 ---
    "새로고침": "Refresh", "↻ 새로고침": "↻ Refresh", "🔄 새로고침": "🔄 Refresh", "설정 저장": "Save settings",
    "일정 저장": "Save schedule", "제목 저장": "Save title", "토큰 저장": "Save token", "감시 폴더 저장": "Save watch folder",
    "릴리스 폴더 저장": "Save release folder", "저장(추가/수정)": "Save (add/edit)", "설정/변경": "Set / change",
    "분석 시작": "Start analysis", "생성 시작": "Start generation", "점검 실행": "Run check", "지금 진단": "Diagnose now",
    "이력 보기": "View history", "이력 비우기": "Clear history", "연결 테스트": "Test connection", "예시 채우기": "Fill example",
    "중복 찾기": "Find duplicates", "계획·스크립트 만들기": "Build plan / script", "1개 적용": "Apply one",
    "전체 일괄 적용": "Apply to all", "로그인/로그아웃": "Log in / out", "🔑 로그인": "🔑 Log in",
    "🔓 비밀번호 해제": "🔓 Remove password", "🔓 해제": "🔓 Remove", "예약 추가": "Add schedule",
    "＋ 경로": "+ Path", "＋ 경로 추가": "+ Add path", "🏠 루트": "🏠 Root", "🏠 루트로": "🏠 Root", "🏠 루트로": "🏠 To root",
    "🔍 검색 루트로": "🔍 Search root", "검색 루트로": "To search root", "📁 폴더": "📁 Folder", "📁 찾아보기": "📁 Browse",
    "📁 지금 저장": "📁 Save now", "📋 복사": "📋 Copy", "클릭하면 복사": "Click to copy", "⬆ 위로": "⬆ Up",
    "⬆ 가져오기": "⬆ Import", "⬆ 지금 업그레이드": "⬆ Upgrade now", "⬆ 자동 업그레이드": "⬆ Auto upgrade",
    "⬇ 백업 다운로드": "⬇ Download backup", "⬇ 샘플 CSV 받기": "⬇ Sample CSV", "⬇ 현재 구성 내보내기": "⬇ Export config",
    "CSV 내보내기": "Export CSV", "JSON 내보내기": "Export JSON", "되돌리기(다시 불러오기)": "Reset (reload)",
    "예시 경로": "Example path", "예약 시차 배치": "Stagger schedules", "예약 시차 배치": "Stagger schedules",
    "전체 노드": "All nodes", "이 디렉터리 선택 ↓": "Select this directory ↓", "▶ 이 디렉터리 스캔 시작": "▶ Scan this directory",
    "▶ 전체 노드 스캔 시작": "▶ Start scan on all nodes", "전 노드 지금 업그레이드": "Upgrade all nodes now",
    "전 노드 SSH 업그레이드": "SSH-upgrade all nodes", "📡 Ping 체크": "📡 Ping check", "폴더 탐색으로 선택": "Pick via folder browser",
    "이 디렉터리 선택": "Select this directory", "🔬 오토튜닝": "🔬 Auto-tune",
    // --- 상태값/옵션 ---
    "사용 안 함": "Disabled", "사용함": "Enabled", "켜짐": "Enabled", "끔(수동)": "Off (manual)", "검증 안 함": "No verify", "검증": "Verify",
    "복제만": "Replicate only", "폴링만": "Poll only", "복제 + 폴링(권장)": "Replicate + poll (recommended)",
    "systemd(권장)": "systemd (recommended)", "nohup(간단)": "nohup (simple)", "설치 방식": "Install method",
    "오토튜닝(최적 자동)": "Auto-tune (best)", "threads (상세 트리)": "threads (detailed tree)",
    "native (빠름·저메모리)": "native (fast, low-memory)", "du (du 프로세스 메모리 표시)": "du (shows du process memory)",
    "pscan (멀티프로세스·빠른 용량)": "pscan (multiprocess, fast size)", "기본 백엔드": "Default backend",
    "기본 용량 기준": "Default size basis", "디스크 점유(du 기본)": "Disk usage (du, default)", "논리 크기": "Logical size",
    "기본 한 파일시스템(-x)": "Default one filesystem (-x)", "마운트 읽기전용(ro) 확인": "Check mount read-only (ro)",
    "사용(시작 시 검사·표시)": "On (check at start)", "mtime(수정시각·권장)": "mtime (modified, recommended)",
    "atime(접근시각)": "atime (accessed)", "— 노드 선택 —": "— select node —", "진행 중 노드:": "Running nodes:",
    "대상 노드(전체 또는 개별)": "Target nodes (all or individual)", "대상 노드(개별 선택 → 1개 적용)": "Target node (pick one)",
    "드롭다운에서 고른 노드 1개에 적용": "Apply to one selected node", "인증서 검증(자체 서명이면 끔)": "Verify certificate (off if self-signed)",
    "비밀번호 보호 사용(체크 해제 후 저장하면 보호 끔)": "Enable password protection (uncheck + save to disable)",
    "하드링크 중복 제거(끄면 메모리 절약·수십억 파일 대비)": "Hardlink dedup (off saves memory for billions of files)",
    // --- 헤더/탭/섹션(내비) ---
    "글로벌 대시보드": "Global Dashboard", "네트워크 모니터링": "Network Monitoring", "지역별 스토리지 현황": "Storage by Region",
    "전체 스토리지 용량 (전 DC)": "Total Storage Capacity (all DCs)",
    "📈 처리량 추이": "📈 Throughput", "📊 분석 리포트": "📊 Analysis Report", "📁 디렉터리 분석": "📁 Directory Analysis",
    "🧭 대상 분석": "🧭 Target Analysis", "🧩 추가 기능": "🧩 Extras", "🔬 스캔·성능": "🔬 Scan · Performance",
    "🔔 알림·예약": "🔔 Alerts · Schedule", "🔒 보안·연동": "🔒 Security · Integration", "🔧 트러블슈팅": "🔧 Troubleshoot",
    "📖 버전 기록": "📖 Version History", "📋 스캔 이력": "📋 Scan History", "📋 노드 관리": "📋 Node Management",
    "📉 추세·비교": "📉 Trend · Compare", "🗄 스토리지": "🗄 Storage", "ℹ️ 소개": "ℹ️ About", "⚙ 설정": "⚙ Settings",
    "⚙ 일반": "⚙ General", "🔑 계정 · 보안": "🔑 Account · Security", "🩺 트러블슈팅 — 어느 구간이 느린가": "🩺 Troubleshoot — where is it slow",
    "📈 모니터링 · 백업": "📈 Monitoring · Backup", "🔌 외부 사용량 API (집계 데이터 제공)": "🔌 External Usage API (aggregated data)",
    "🔐 노드 작업 비밀번호 (포탈에서 설정)": "🔐 Node op password (set from portal)",
    "🔑 엣지 자기등록 토큰 (enroll token)": "🔑 Edge enroll token", "🏷 포탈 제목 (브랜딩)": "🏷 Portal title (branding)",
    // --- 카드 제목(주요) ---
    "🧬 중복 파일 찾기 (내용 해시 — 회수 가능 용량)": "🧬 Find Duplicate Files (content hash — reclaimable)",
    "❄ 콜드데이터 이동 계획 (오래 안 쓴 파일 → 별도 저장소)": "❄ Cold-data Move Plan (old files → separate store)",
    "🧩 추가 기능 — 폴더 마지막 접근시각(atime)": "🧩 Extras — folder last access time (atime)",
    "🕒 파일 나이(수정 mtime)": "🕒 File Age (modified mtime)", "🧊 마지막 접근 나이(atime)": "🧊 Last-access Age (atime)",
    "👤 소유자별 사용량 Top": "👤 Top Usage by Owner", "🗂 확장자별 사용량 Top": "🗂 Top Usage by Extension",
    "🐘 최대 파일 Top": "🐘 Largest Files", "📏 파일 크기별 분포": "📏 File Size Distribution",
    "📈 용량 소진 예측": "📈 Capacity Forecast", "🔀 변화 Top (직전 스캔 대비)": "🔀 Top Changes (vs previous scan)",
    "디스크 사용량 파이 — 디렉터리를 클릭해 더 깊이 들여다보기": "Disk usage pie — click a directory to drill down",
    "디스크 사용량 트리맵 — 면적이 곧 용량(클릭해 더 깊이)": "Disk usage treemap — area = size (click to drill down)",
    "용량 상위 디렉터리 (실시간)": "Top Directories by Size (live)", "스토리지 어레이 상태 (Isilon / PowerStore)": "Storage Array Status (Isilon / PowerStore)",
    "💬 물어보기": "💬 Ask", "💬 질의응답(자연어) — 로컬 LLM": "💬 Q&A (natural language) — local LLM",
    "📊 법인별 시간당 처리량": "📊 Throughput per Entity (per hour)",
    "🔧 노드 토큰 강제 맞추기 (포탈 저장값 교정)": "🔧 Force-match Node Token (fix portal value)",
    "🔧 튜닝 점검 — OS·마운트 설정으로 스캔 가속": "🔧 Tuning Check — speed up scans via OS/mount",
    "🚀 원격 자동 구성 — IP만 넣으면 엣지 설치 명령 생성 + 노드 자동 등록": "🚀 Remote Provisioning — enter IP to generate install + auto-register",
    "🔄 원격 버전 업그레이드 — 엣지를 HQ 최신 코드로": "🔄 Remote Version Upgrade — edges to HQ latest",
    "🌐 인터넷(URL) 자동 업그레이드 — 포탈 + 전 엣지": "🌐 Internet (URL) Auto-upgrade — portal + all edges",
    "⬆ 자동 업그레이드 — 인터넷(GitHub) 모니터링": "⬆ Auto-upgrade — internet (GitHub) monitoring",
    "🔁 자동 업그레이드 (감시 폴더 + 전 노드)": "🔁 Auto-upgrade (watch folder + all nodes)",
    "📦 엣지 오프라인 업그레이드 (포탈 릴리스 폴더 → 엣지가 당겨감)": "📦 Edge Offline Upgrade (portal release folder → edges pull)",
    "📜 업그레이드 기록 (History)": "📜 Upgrade History", "🧪 테스트 데이터 생성": "🧪 Generate Test Data",
    "🧪 테스트 데이터": "🧪 Test Data", "💾 백업 (포탈 설정 + 노드 목록)": "💾 Backup (portal settings + node list)",
    "🔒 접속 보안 (로그인 비밀번호)": "🔒 Access Security (login password)",
    "🩺 인프라 체크 (서버 Ping)": "🩺 Infra Check (server ping)", "NAS별 현황 — 한 서버에서 여러 NAS 점검": "Per-NAS Status — check many NAS from one server",
    "통합 디렉터리 매트릭스 — 행=디렉터리, 열=노드 · 클릭하면 더 깊이": "Unified Directory Matrix — rows=dir, cols=node · click to drill down",
    "🔒 접속 보안 (로그인 비밀번호)": "🔒 Access Security (login password)",
    // --- 소개/브랜딩 ---
    "저작자 · AUTHOR": "Author", "저작권 · COPYRIGHT": "Copyright", "주요 기능 · KEY FEATURES": "Key Features",
    "Python · 표준 라이브러리": "Python · standard library", "© 2026 박준호": "© 2026 Park Junho",
    "The Davinci Platform · 전세계 분산 아이실론 사용량 통합 관제": "The Davinci Platform · unified Isilon usage control across sites",
    "Isilon 디렉터리 사용량 스캐너": "Isilon Directory Usage Scanner", "글로벌 통합 포탈(HQ) — DB 복제 인증": "Global Portal (HQ) — DB replication auth",
    // --- 폼/입력/속성(placeholder·title) ---
    "비밀번호": "Password", "새 비밀번호": "New password", "새 비밀번호(변경 시에만)": "New password (only if changing)",
    "인증토큰": "Auth token", "토큰(선택)": "Token (optional)", "API 토큰(비우면 공개)": "API token (public if empty)",
    "(미설정)": "(unset)", "(자동 생성)": "(auto-generated)", "(변경 시에만)": "(only if changing)", "(변경 안 함)": "(unchanged)",
    "(공용 비번)": "(shared password)", "(노드 id)": "(node id)", "(IP 기반)": "(IP-based)", "(키 인증 시 비움)": "(empty if key auth)",
    "작업 보호": "Op protection", "표시할 워커 수": "Workers to show", "모델: qwen2.5:7b": "Model: qwen2.5:7b",
    "예: qwen2.5:7b": "e.g. qwen2.5:7b", "엔드포인트: http://127.0.0.1:11434/v1": "Endpoint: http://127.0.0.1:11434/v1",
    "GitHub PAT 등 — 공개면 비움": "GitHub PAT etc — empty if public", "enroll 공유 토큰": "enroll shared token",
    "엣지 api_token": "edge api_token", "경로 검색 후 Enter": "Type a path, press Enter", "경로 입력 또는 📁 로 탐색": "Enter a path or browse 📁",
    "스캔했던 루트 중에서 선택": "Pick from previously scanned roots", "스캔 이력에서 선택…": "Pick from scan history…",
    "부제 (예: 한국 HQ) — 선택": "Subtitle (e.g. Korea HQ) — optional", "표시 이름(선택)": "Display name (optional)",
    "/mnt/hadoop/예시/폴더": "/mnt/hadoop/example/folder", "/mnt/hadoop 처럼 분석할 경로": "path to analyze, e.g. /mnt/hadoop",
    "예: /mnt/isilon/ifs/project": "e.g. /mnt/isilon/ifs/project", "원본 루트  /mnt/hadoop/예시/폴더": "source root  /mnt/hadoop/example/folder",
    "이동 대상(콜드 저장소)  /mnt/cold/…": "target (cold store)  /mnt/cold/…", "/data/iutest 처럼 쓰기 가능한 경로": "a writable path, e.g. /data/iutest",
    "예: /opt/isilon_releases": "e.g. /opt/isilon_releases", "서버에 저장할 폴더 (예: /opt/isilon_backups)": "folder on server (e.g. /opt/isilon_backups)",
    "https://raw… 또는 사내 미러/사설 레포 폴더 주소": "https://raw… or internal mirror/private repo folder",
    "제목 (예: 다빈치 글로벌 아이실론 관제센터)": "Title (e.g. Davinci Global Isilon Control Center)",
    "대상 노드(전체 또는 개별)": "Target nodes (all or individual)", "대상 경로 로딩 중…": "Loading target path…",
    "로딩 중…": "Loading…", "불러오는 중…": "Loading…", "상태 불러오는 중…": "Loading status…", "시작하는 중…": "Starting…",
    "로그인": "Log in", "로그아웃": "Log out",
    // --- 안내/설명(완결문) ---
    "누가 공간을 쓰는지(차지백/쇼백).": "Who uses the space (chargeback/showback).",
    "무엇이 공간을 쓰는지(로그·이미지·백업 등).": "What uses the space (logs, images, backups, etc.).",
    "가장 큰 파일(경로·크기·수정시각·소유자) — 정리 1순위 후보.": "Largest files (path, size, mtime, owner) — top cleanup candidates.",
    "가장 많이 커진/줄어든/신규/삭제 디렉터리.": "Most grown/shrunk/new/deleted directories.",
    "상단에 경로를 입력하고 “탐색”을 누르세요.": "Enter a path above and press “Explore”.",
    "폴더 경로를 입력하고 ‘중복 찾기’를 누르세요. 회수 가능 용량이 큰 순으로 표시됩니다.": "Enter a folder path and press ‘Find duplicates’. Sorted by reclaimable space.",
    "닫아도 전파는 백그라운드로 계속됩니다.": "Closing this keeps propagation running in the background.",
    "닫아도 업그레이드는 백그라운드로 계속됩니다.": "Closing this keeps the upgrade running in the background.",
    "설정이 잠겨 있습니다(--lock-settings). 읽기 전용입니다.": "Settings are locked (--lock-settings). Read-only.",
    "The Davinci Platform · 초대용량 NAS·아이실론 디렉터리 사용량 조사 · 분석": "The Davinci Platform · very-large NAS/Isilon directory usage survey · analysis",
    "지역별 요약, 노드 온라인 상태, 용량 큰 루트/노드 순위": "Per-region summary, node online status, top roots/nodes by size",
    "전세계 분산 노드의 루트·용량·파일시스템·스캔을 단일 화면에서 집계": "Aggregate roots, capacity, filesystems and scans of globally distributed nodes on one screen",
    // --- 추가 커버리지(눈에 잘 띄는 것) ---
    "— 전사 집계를 문장으로 물어보면 답합니다": "— ask about org-wide totals in a sentence",
    "— 전사 집계를 문장으로 물어보면 답합니다 LLM": "— ask about org-wide totals in a sentence LLM",
    "데이터센터별 사용량 — 행 클릭=스토리지 펼침 · 지역 카드=필터 · 머리글=정렬": "Usage by Data Center — click row = expand storage · region card = filter · header = sort",
    "한 파일시스템(-x)": "One filesystem (-x)", "기본 한 파일시스템(-x)": "Default one filesystem (-x)",
    "안 하는 노드만": "Idle nodes only", "멈추고 다시 시작": "Stop and restart",
    "예: 전체 용량 얼마야? · 어느 노드가 제일 커? · 지금 스캔 진행 중이야?": "e.g. What's the total capacity? · Which node is largest? · Any scan running now?",
    "노드": "Node", "지역": "Region", "스토리지": "Storage", "조사 용량": "Scanned", "전체 용량": "Total Capacity",
    "마지막 스캔": "Last Scan", "상태": "Status", "온라인": "Online", "오프라인": "Offline", "스캔 중": "Scanning",
    "사용 안 함": "Disabled", "열기 ↗": "Open ↗", "▶ 스캔 시작": "▶ Start scan", "🔒 스캔 시작": "🔒 Start scan",
    "집계 진행률": "Aggregation", "구버전": "Outdated", "반복 동작 중": "repeating",
    "엔진": "Engine", "Engine": "Engine", "새 스캔 시작 — 조사할 디렉터리 지정": "New Scan — pick a directory to survey",
    "마지막 갱신: 방금": "Last updated: just now",
    // --- 2026-11 재디자인: 메뉴·홈·새 스캔·포탈 ---
    "홈": "Home", "스캔": "Scans", "리포트": "Reports", "도구": "Tools",
    "새 스캔·진행": "New & Running", "지난 스캔": "Past Scans", "처리량": "Throughput",
    "디렉터리 분석": "Directory Analysis", "분석 리포트": "Analysis Report", "추세·비교": "Trends & Compare",
    // --- 파일 찾기(2.1.0) ---
    "찾은 파일": "Found Files", "파일 이름 찾기": "Find files by name", "파일 찾기": "File find",
    "대소문자 구분": "Case sensitive", "맞는 기준": "Match when", "이름 전체가 같을 때": "Whole name matches",
    "이름에 들어 있을 때": "Name contains", "찾지 않음": "Off", "목록 내려받기(CSV)": "Download list (CSV)",
    "쓸 수 있는지 확인": "Check writable", "예약·포털·반복 스캔에서도 찾기": "Also in scheduled, portal and repeating scans",
    "찾을 이름 — 한 줄에 하나(비우면 찾지 않습니다)": "Names to find — one per line (leave empty to skip)",
    "기본으로 찾을 이름 — 한 줄에 하나": "Default names to find — one per line",
    "기본 경로(mount_bases) — 폴더 탐색기가 처음 여는 곳, 한 줄에 하나(스캔은 그 밖도 됩니다)":
      "Default paths (mount_bases) — where the folder browser opens, one per line (scans may go outside them)",
    "스캔하면서 이름으로 찾은 파일의 목록입니다. 찾을 이름은 ‘새 스캔·진행’에서 스캔을 시작할 때 적습니다.":
      "Files found by name during a scan. Enter the names when starting a scan in ‘New scan’.",
    // --- 파일 찾기: 기간 조건(2.5.0) ---
    "이름으로": "By name", "기간으로": "By period", "수정된 시각": "Modified time", "생성된 시각": "Created time",
    "수정 또는 생성": "Modified or created", "변경된 시각": "Changed time", "시작(날짜와 시각)": "Start (date and time)",
    "끝(날짜와 시각)": "End (date and time)", "최근 24시간": "Last 24 hours", "최근 7일": "Last 7 days",
    "최근 30일": "Last 30 days", "이번 달": "This month", "기간 지우기": "Clear period", "이렇게 찾습니다": "This will find",
    "기간만": "Period only", "모든 이름": "Any name", "알 수 없음": "Unknown",
    "찾을 이름 — 한 줄에 하나(비우면 이름은 따지지 않습니다)": "Names to find — one per line (leave empty to ignore names)",
    "이 브라우저의 시각 기준 · 분 단위 · 시작과 끝 시각도 기간에 넣습니다. 한쪽을 비우면 그쪽은 제한하지 않습니다.":
      "In this browser's time zone, to the minute; start and end are inclusive. Leave either side empty for no limit.",
    "찾은 파일 보기": "View found files", "스캔 완료": "Scan complete", "스캔 진행 중": "Scan running", "일부만": "Partial",
    "전체": "All", "이전": "Previous", "다음": "Next", "폴더": "Folder", "크기 합계": "Total size", "크기": "Size",
    "수정한 날": "Modified", "소유자(uid)": "Owner (uid)", "찾은 이름": "Matched name", "경로(이 폴더 기준)": "Path (from this folder)",
    "링크": "Link", "기타": "Other",
    // --- 찾은 파일 지우기(2.2.0) ---
    "찾은 파일 지우기 허용": "Allow deleting found files", "이 폴더 아래 지우기…": "Delete under this folder…",
    "지울 파일 세기": "Count files to delete", "지우기 시작": "Start deleting", "그만두기": "Cancel job",
    "일시정지": "Pause", "이어서 지우기": "Resume deleting", "지운 기록 내려받기(CSV)": "Download deletion record (CSV)",
    "지울 파일 수를 숫자로 입력": "Type the number of files to delete", "동시 작업 수": "Parallel workers",
    "지우는 중": "Deleting", "멈춤": "Paused", "지울 범위": "Scope to delete", "지움": "Deleted", "이미 없음": "Already gone",
    "달라져서 건너뜀": "Changed — skipped", "지우지 못함": "Could not delete", "경로가 바뀌어 건너뜀": "Path changed — skipped",
    "응답이 느린 NAS 에서는 늘리면 빨라지지만 그만큼 NAS 에 부담을 줍니다. 로컬 디스크는 1이 가장 빠릅니다.": "On a slow-responding NAS more workers are faster but load the NAS more. On a local disk 1 is fastest.",
    "세기만으로는 아무것도 지우지 않습니다. 센 뒤 정확한 수를 보여 주고, 그 수를 입력해야 지우기를 시작합니다.":
      "Counting deletes nothing. The exact number is shown afterwards, and deleting starts only when you type that number.",
    "지운 파일은 이 프로그램으로 되살릴 수 없습니다": "Deleted files cannot be restored by this program",
    "숫자": "Number", "지울 파일을 세는 중…": "Counting files to delete…", "멈추는 중…": "Pausing…",
    "확인 못 함": "Unknown (may be deleted)",
    // --- 목록 없이 수·용량만 · 끝나면 메일(2.7.0) ---
    "찾은 결과": "Found results", "목록으로 저장": "Save as a list", "목록 없이 수·용량만": "Counts and sizes only (no list)",
    "그때는 목록 없이 수·용량만": "Then counts and sizes only (no list)",
    "— 찾은 파일을 하나씩 적어 둡니다(목록 보기·내려받기·지우기를 할 수 있습니다)":
      "— every found file is written down (you can view, download and delete from the list)",
    "— 찾은 수와 용량(이름별·폴더별 합계)만 남깁니다. 더 빠르고 저장 공간을 거의 쓰지 않지만 목록 보기·내려받기·지우기는 할 수 없습니다":
      "— only the number and size found are kept (totals per name and per folder). Faster and uses almost no storage, but you cannot view, download or delete from a list",
    "파일 목록은 없습니다 — 목록 없이 수·용량만 센 스캔입니다.": "There is no file list — this scan kept counts and sizes only.",
    "목록 없이 수·용량만 센 스캔입니다 — 파일마다의 목록이 없어 목록 보기·내려받기·지우기를 할 수 없습니다. 목록이 필요하면 ‘목록으로 저장’으로 다시 스캔하세요. 이름별·폴더별 수와 용량은 아래에서 볼 수 있습니다.":
      "This scan kept counts and sizes only — there is no per-file list, so viewing, downloading and deleting are not available. Scan again with ‘Save as a list’ if you need the list. Counts and sizes per name and per folder are shown below.",
    "예약·포털·반복 스캔이 이 기본 이름으로 찾을 때 파일마다의 목록을 쓰지 않고 수·용량만 셉니다(목록 보기·내려받기·지우기는 할 수 없습니다)":
      "When scheduled, portal or repeating scans search with these default names, no per-file list is written — only counts and sizes (viewing, downloading and deleting are not available)",
    // --- 지우기 모의 실행(2.6.0) ---
    "모의 실행(지우지 않음)…": "Dry run (deletes nothing)…", "모의 실행 시작": "Start dry run",
    "모의 실행 범위": "Dry run scope", "확인할 파일 수": "Files to check",
    "모의 실행 중 — 지우지 않습니다": "Dry run in progress — nothing is deleted",
    "모의 실행 결과 — 지우지 않았습니다": "Dry run result — nothing was deleted",
    "전부 지우는 데 걸리는 시간(추정)": "Time to delete everything (estimate)",
    "지우기가 꺼져 있어도 모의 실행은 할 수 있습니다.": "A dry run works even when deleting is turned off.",
    "실제로 지울 때 쓸 수와 같게 고르세요 — 그 수로 잰 속도입니다.": "Pick the number you will use for the real delete — the speed is measured with it.",
    "표본은 목록 전체에서 고르게 골라 확인하고 그 속도를 전체로 늘려 계산합니다. ‘전부’는 줄마다 확인해 정확한 수를 줍니다.":
      "A sample is picked evenly across the list and its speed is scaled to the whole. ‘All’ checks every line and gives exact counts.",
    "지우지 않습니다. 지우기와 같은 방법으로 파일을 다시 확인만 해서(폴더를 열고 파일 정보를 읽음), 지금 지우면 몇 개가 지워지는지와 전부 지우는 데 걸릴 시간을 추정합니다.":
      "Nothing is deleted. Files are only re-checked the same way deleting does (open the folder, read the file info) to estimate how many would be deleted now and how long deleting everything would take.",
    "스캔 대상을 읽기만 합니다(쓰지 않습니다). 확인하는 동안 NAS 에 읽기 부하가 생깁니다.": "The scan target is only read (never written). Checking puts read load on the NAS.",
    "추정입니다 — NAS 의 부하·파일 크기·폴더 모양에 따라 달라집니다. 모의 실행은 스캔 대상과 목록에 아무것도 쓰지 않습니다.":
      "This is an estimate — it varies with NAS load, file sizes and folder layout. A dry run writes nothing to the scan target or the list.",
    "중간에 그만뒀습니다 — 그때까지 확인한 값입니다.": "Stopped part-way — these are the values checked up to then.",
    "확인한 파일이 없어 시간을 추정하지 못했습니다.": "No file was checked, so no time could be estimated.",
    "전부(오래 걸릴 수 있음)": "All (may take long)",
    // --- 목록 내려받기(2.2.0) ---
    "목록 내려받기…": "Download list…", "목록 내려받기": "Download list", "표(CSV)": "Table (CSV)",
    "경로만 — 한 줄에 하나": "Paths only — one per line", "경로만 — NUL 구분": "Paths only — NUL-separated",
    "지우기 스크립트(rm)": "Delete script (rm)", "명령": "Command", "rm -f (파일만)": "rm -f (files only)",
    "일반 파일일 때만 지우는 검사 넣기": "Add a check: delete regular files only", "이미 끝난 줄 빼기": "Skip lines already handled",
    "링크·특수 파일 빼기": "Skip links and special files", "경로 앞부분 바꾸기": "Replace path prefix",
    "비우면 그대로": "Empty = unchanged", "내려받기": "Download",
    "파일을 만들면서 바로 내려받습니다(목록이 커도 메모리에 다 올리지 않습니다).":
      "The file streams as it is built (large lists are not held in memory).",
    // --- 압축해서 내려받기(2.8.0) ---
    "압축": "Compression", "압축 안 함": "None", "압축해서 내려받기": "Download compressed", "압축(ZIP)": "Compressed (ZIP)",
    "지운 기록(CSV)을 ZIP 으로 압축해서 내려받기": "Download the deletion record (CSV) compressed as ZIP",
    "윈도우·맥에서 흔히 쓰는 형식입니다. 안의 파일이 1GiB(압축 전)를 넘으면 _2, _3 … 으로 나눠 담습니다.":
      "The common format on Windows and macOS. If the file inside exceeds 1 GiB (uncompressed), it continues in _2, _3 …",
    "리눅스에서 gunzip·zcat 으로 풉니다. 크기와 상관없이 파일 하나입니다.":
      "Unpack with gunzip / zcat on Linux. Always a single file, whatever the size.",
    // --- 서버에 저장(2.9.0) — 찾은 목록을 내려받지 않고 이 서버의 폴더에 파일로 쓴다 ---
    "서버에 저장": "Save on server", "저장 위치": "Saved to", "빈 곳": "free", "경로 복사": "Copy path",
    "찾은 목록": "Found list", "지운 기록": "Deletion record",
    "같은 내용을 내려받지 않고 이 서버의 폴더에 파일로 씁니다(로그인 필요).":
      "Writes the same content to a file in a folder on this server instead of downloading it (login required).",
    "폴더는 설정 → 스캔의 ‘파일 찾기’에서 바꿉니다.": "Change the folder under Settings → Scan → ‘File find’.",
    "서버에 저장하는 중": "Saving on server", "서버에 저장했습니다": "Saved on server",
    "저장을 그만뒀습니다": "Save cancelled", "— 쓰던 파일은 지웠습니다.": "— the partial file was removed.",
    "서버에 저장하지 못했습니다": "Could not save on server",
    "서버에 저장을 시작하지 못했습니다": "Could not start saving on server",
    // --- 콘솔 삭제 전용 목록(2.13.0) — 내보낸 파일을 서버에서 rmlist 명령으로 지운다 ---
    "콘솔 삭제 전용": "Console delete (rmlist)",
    "— 이 서버에 SSH 로 들어가 명령으로 지울 때. 크기·수정 시각·소유자가 함께 들어 있어 지우기 직전에 파일마다 다시 확인합니다":
      "— for deleting with a command over SSH on this server. Carries size, mtime and owner, so each file is re-checked right before it is deleted",
    "콘솔에서 지우는 순서": "Deleting from the console — steps",
    "아래 ‘서버에 저장’을 누릅니다.": "Press ‘Save on server’ below.",
    "목록이 크면 압축을 고르세요 — 압축하지 않으면 1억 개에 10GB 를 넘습니다. gzip 은 크기와 상관없이 파일 하나, ‘나눠 담기’는 ZIP 하나로 저장됩니다(어느 쪽이든 풀지 않고 그대로 씁니다).":
      "Choose a compression for big lists — uncompressed, 100 million files exceed 10 GB. gzip is always one file whatever the size, ‘Split’ makes one ZIP (use either as is, without unpacking).",
    "이 서버에 SSH 로 들어가 아래 명령을 실행합니다.": "Log in to this server over SSH and run the command below.",
    "저장이 끝나면 파일 경로까지 들어간 명령이 아래에 나옵니다. root 가 아니면 python3 앞에 sudo 를 붙입니다.":
      "When the save finishes, the command with the file path appears below. If you are not root, put sudo before python3.",
    "메뉴가 열리면 1 검증(지우지 않고 확인) → 3 먼저 100개만 지우기 → 4 전부 지우기 순서로 합니다.":
      "In the menu: 1 dry run (check, delete nothing) → 3 delete the first 100 → 4 delete everything.",
    "지우기는 화면에 나온 줄 수를 직접 입력해야 시작합니다. 지우는 동안 S 또는 Ctrl-C 가 긴급 중단, P 가 일시정지입니다. 화면을 닫거나 SSH 가 끊겨도 작업은 계속 돌고, 같은 명령으로 다시 볼 수 있습니다.":
      "Deleting starts only after you type the number of lines shown. While deleting, S or Ctrl-C is the emergency stop and P pauses. The job keeps running if you close the screen or the SSH session drops; run the same command to watch it again.",
    "지우기 직전에 파일마다 일반 파일인지, 크기·수정 시각·소유자가 이 목록과 같은지 다시 확인합니다 — 이 화면의 ‘지우기’와 같은 확인입니다. 폴더는 지우지 않습니다. 이 화면의 목록에는 지운 결과가 반영되지 않습니다(다음 스캔에서 반영).":
      "Right before deleting, each file is re-checked: a regular file whose size, mtime and owner match this list — the same check as ‘Delete’ on this screen. Folders are not deleted. The list on this screen does not show what was deleted (the next scan does).",
    "콘솔에서 지우기": "Delete from the console",
    "— 이 서버에 SSH 로 들어가 아래 명령을 실행합니다. root 가 아니면 python3 앞에 sudo 를 붙입니다.":
      "— log in to this server over SSH and run the command below. If you are not root, put sudo before python3.",
    "메뉴가 열리면 1 검증(지우지 않고 확인) → 3 먼저 100개만 지우기 → 4 전부 지우기 순서로 합니다. S 또는 Ctrl-C 가 긴급 중단입니다.":
      "In the menu: 1 dry run (check, delete nothing) → 3 delete the first 100 → 4 delete everything. S or Ctrl-C is the emergency stop.",
    "명령 복사": "Copy command",
    "‘경로 앞부분 바꾸기’를 적으면 목록의 경로와 지울 수 있는 범위가 그 값으로 바뀝니다 — 그 경로로 마운트한 서버에서 실행할 때만 적으세요. 이 서버에서 지울 것이면 비워 두세요.":
      "With ‘Replace path prefix’ filled in, the paths in the list and the deletable root change to that value — use it only when you will run the command on a server that mounts that path. Leave it empty to delete on this server.",
    "<프로그램 폴더>": "<program folder>", "<저장한 파일>": "<saved file>",
    "복사하지 못했습니다 — 위 명령을 눌러 골라 복사하세요.": "Could not copy — click the command above to select it, then copy.",
    "이 파일은 지금 그 자리에 없습니다 — 저장한 뒤 옮겼거나 지웠습니다.":
      "This file is no longer there — it was moved or deleted after saving.",
    "다른 스캔의 목록을 서버에 저장하는 중입니다": "Another scan's list is being saved on the server",
    "끝난 뒤에 이 목록을 저장할 수 있습니다.": "This list can be saved when that finishes.",
    "서버에 저장하는 중입니다 — 끝난 뒤 다시 할 수 있습니다.": "Saving on the server — available again when it finishes.",
    "다른 스캔의 목록을 저장하는 중입니다 — 끝난 뒤 다시 할 수 있습니다.":
      "Another scan's list is being saved — available again when it finishes.",
    "지운 기록(CSV)을 내려받지 않고 이 서버의 내보내기 폴더에 저장(압축은 목록 내려받기에서 고른 방식)":
      "Save the deletion record (CSV) to this server's export folder instead of downloading (compression as chosen in the list download)",
    "복사했습니다.": "Copied.",
    "복사하지 못했습니다 — 위 경로를 눌러 골라 복사하세요.": "Could not copy — click the path above to select it, then copy.",
    "내보내기 폴더(찾은 목록을 서버에 저장) — 비우면": "Export folder (found lists saved on the server) — if empty,",
    "찾은 목록을 저장할 폴더 — 비우면": "Folder for found lists — if empty,",
    "목록이 크면 압축해서 받으세요 — 경로가 비슷해 크기가 많이 줄어듭니다.":
      "Compress large lists — paths are similar, so the size shrinks a lot.",
    // --- 줄 수로 나눠 담기(2.10.0) — 항목 N개마다 번호 붙인 파일로 나눠 ZIP 하나에 ---
    "나눠 담기": "Split", "나누지 않음": "No split", "줄마다": "lines per file",
    "항목(표의 행 · 경로 · 명령)을 이 수만큼씩 번호 붙인 파일(_0001, _0002 …)로 나눠, 전부를 ZIP 하나에 담습니다. 머리줄·주석은 세지 않습니다.":
      "Splits the items (table rows · paths · commands) into numbered files (_0001, _0002 …) of this many each, all packed into one ZIP. Header and comment lines are not counted.",
    "줄 수로 나누면 ZIP 으로 묶습니다 — 나눈 파일 여럿을 하나에 담는 형식입니다.":
      "Splitting by lines packs as ZIP — the format that holds several files in one.",
    "나눌 줄 수는 1 이상의 정수여야 합니다.": "Lines per file must be a whole number, 1 or more.",
    "이 줄 수로는 나눌 수 없습니다.": "Cannot split with this number of lines.",
    "나눌 수 있는지 서버에 확인하지 못했습니다 — 잠시 뒤 다시 확인합니다.": "Could not check with the server — retrying shortly.",
    "나눌 수 있는지 확인하는 중…": "Checking…",
    "이 범위의 항목 수": "Items in this scope", "나눌 파일 수": "Files after split",
    "전부를 ZIP 하나에 담습니다.": "all packed into one ZIP.",
    "빼는 줄이 있으면 더 적습니다.": "Fewer if lines are skipped.",
    "항목 수는 넉넉히 잡은 값입니다.": "The item count is an upper estimate.",
    "끝난 줄을 뺀 항목 수": "Items left after finished lines",
    "파일마다 줄 수": "Lines per file", "나눈 파일 수": "Files",
    // --- 제외할 이름 · 확장자별 보기(2.12.0) — 고정 라벨(숫자가 섞인 줄은 한글 그대로 둔다) ---
    "제외할 이름": "Names to exclude",
    "위 조건에 맞아도 찾지 않을 파일 이름 — 한 줄에 하나(비우면 제외하지 않습니다)":
      "File names to leave out even if they match — one per line (empty = exclude nothing)",
    "제외할 이름만 적혀 있습니다 — 찾을 이름이나 기간을 함께 적어야 찾습니다.":
      "Only names to exclude are given — add names to find or a period.",
    "(조건에 맞아도 이 이름이면 찾지 않았습니다 · 대소문자 구분 없이)": "(not found even if they matched · case-insensitive)",
    "확장자": "Extension", "종류": "Kind", "비율(수)": "Share (count)", "비율(크기)": "Share (size)",
    "정렬": "Sort", "수가 많은 순": "Most files first", "크기가 큰 순": "Largest first",
    "‘제외할 이름’에 넣기": "Add to ‘Names to exclude’", "‘찾을 이름’에 넣기": "Add to ‘Names to find’",
    "새 스캔·진행으로": "Go to New scan",
    "문서": "Documents", "로그·텍스트": "Logs & text", "이미지": "Images", "동영상": "Video", "소리": "Audio",
    "압축·묶음": "Archives", "데이터·DB": "Data & DB", "소스·설정": "Source & config", "실행·라이브러리": "Executables & libs",
    "임시·백업·덤프": "Temp, backup & dumps", "가상 디스크·이미지": "Disk images", "메일": "Mail", "설계·CAD": "CAD",
    "확장자 없음": "No extension", "숫자뿐인 꼬리": "Digits only", "그 밖": "Other",
    "(확장자 없음)": "(no extension)", "(그 밖의 확장자)": "(other extensions)",
    "(숫자뿐인 꼬리 — .1 · .001 · .20261201)": "(digits only — .1 · .001 · .20261201)",
    "스캔이 도는 중입니다 — 끝난 작업까지만 셉니다.": "The scan is still running — only finished work is counted.",
    "불러오는 중…": "Loading…",
    // --- 회차로 나눠 지우기(2.11.0) — 고정 라벨(숫자·시각이 섞인 줄은 한글 그대로 둔다) ---
    "나눠 지우기": "Delete in rounds", "허용 시간대": "Allowed hours", "한 회차에": "Per round up to",
    "개까지": "files", "시간까지": "hours", "1초에": "Per second up to", "제한 없음": "no limit",
    "서버가 다시 시작해도(자동 업그레이드 포함) 스스로 이어 하기": "Continue by itself after a server restart (including auto-upgrade)",
    "계획 바꾸기": "Change plan", "계획 저장": "Save plan", "지금 이어서 지우기": "Continue now",
    "기다리는 중": "Waiting", "시작(서버 시각)": "Started (server time)", "걸린 시간": "Took", "처리": "Handled",
    "끝난 까닭": "Why it ended", "회차 한도": "Round limit", "시간대 끝": "Hours ended", "사람이 멈춤": "Paused by a person",
    "설정에서 끔": "Turned off in settings", "스스로 멈춤": "Stopped itself", "서버를 내림": "Server shut down",
    "서버가 다시 시작됨": "Server restarted", "그만둠": "Cancelled",
    "— 많은 파일은 시간대·회차로 나눠 지울 수 있습니다(선택). 승인은 지금 한 번만 합니다":
      "— large lists can be deleted in rounds within allowed hours (optional). You approve only once, now",
    "— 도는 중에도 바꿀 수 있습니다. 저장하면 곧바로 따릅니다": "— can be changed while running; applies as soon as saved",
    "— 이어 할 때의 계획입니다(바꿔도 되고 그대로 둬도 됩니다)": "— the plan used when continuing (change it or leave it)",
    "이번 회차의 한도를 채웠습니다 — 다음 허용 시간대에 이어 합니다.": "This round reached its limit — continues in the next allowed hours.",
    "허용 시간대가 끝났습니다 — 다음 시간대에 이어 합니다.": "The allowed hours ended — continues in the next ones.",
    "승인했습니다. 지금은 허용 시간대 밖이라 아직 아무것도 지우지 않았습니다 — 시간대가 되면 스스로 시작합니다.":
      "Approved. It is outside the allowed hours, so nothing has been deleted yet — it starts by itself when they begin.",
    "이번 회차의 한도를 채워 멈췄습니다 — ‘이어서 지우기’를 누르면 다음 회차를 시작합니다.":
      "Paused at this round's limit — press ‘Resume deleting’ to start the next round.",
    "설정에서 찾은 파일 지우기를 꺼서 멈췄습니다.": "Paused because deleting found files was turned off in settings.",
    "서버를 내릴 때 멈췄습니다.": "Paused when the server was shut down.",
    "비워 둔 조건은 없는 것입니다. 허용 시간대는": "Conditions left empty do not apply. Allowed hours follow",
    "이 서버의 시각": "this server's clock",
    "으로 봅니다 — 22:00~06:00 처럼 자정을 넘겨도 됩니다. 시간대가 끝나면 스스로 서고 다음 시간대에 이어 합니다. 한 회차의 한도를 채우면 다음 시간대까지 기다립니다(시간대가 없으면 멈추고, ‘이어서 지우기’를 눌러 다음 회차를 시작합니다). 사람이 멈춘 작업과 스스로 멈춘 작업(지우지 못한 파일이 많음)은 스스로 이어 하지 않습니다. ‘다시 시작해도 이어 하기’를 켜지 않으면 서버가 다시 시작된 뒤 ‘이어서 지우기’를 눌러야 합니다.":
      " — a range such as 22:00~06:00 may cross midnight. When the hours end it stops by itself and continues in the next ones. When a round reaches its limit it waits for the next allowed hours (with no hours set it pauses, and ‘Resume deleting’ starts the next round). Jobs paused by a person, and jobs that stopped themselves (too many files could not be deleted), never continue by themselves. Unless ‘continue after a restart’ is on, press ‘Resume deleting’ after the server restarts.",
    "허용 시간대 안에서만 지금 이어 할 수 있습니다": "Can continue now only inside the allowed hours",
    "스스로 이어 하지 않게 멈춥니다(이어 하려면 ‘이어서 지우기’)": "Pause so it will not continue by itself (use ‘Resume deleting’ to continue)",
    "지우기 기다림(다음 시간대)": "Deletion waiting (next allowed hours)", "회차 한도를 채움": "Round limit reached",
    "스스로 멈춤 — 확인 필요": "Stopped itself — needs a look", "오류로 멈춤 — 확인 필요": "Stopped on error — needs a look",
    "서버를 내릴 때 멈춤": "Paused at server shutdown",
    // --- 포탈 파일 찾기 종합(2.3.0) ---
    "파일 찾기 종합": "File Find Overview", "법인": "Entity", "훑은 파일 합계": "Files scanned (total)",
    "찾은 파일 합계": "Files found (total)", "지운 파일 합계": "Files deleted (total)", "법인별 상태": "Status by entity",
    "찾는 이름별 합계": "Totals by name", "찾는 이름": "Name", "찾은 수": "Found", "나온 법인": "Entities",
    "가장 많은 법인": "Top entity", "훑은 파일": "Scanned", "지운 파일": "Deleted", "초당 처리": "Per second",
    "마지막 갱신": "Last update", "법인별 합계 내려받기(CSV)": "Download totals by entity (CSV)",
    "— 전체 법인": "— all entities", "— 행을 누르면 경로별로 펼칩니다": "— click a row to expand by path",
    "찾기를 한 경로의 마지막 스캔 기준": "Latest scan of each path with find", "지금 지우는 곳 없음": "No deletion running",
    "찾는 중": "Finding", "지우기": "Deleting", "끝남": "Done", "멈춤·오류": "Paused/Error", "찾기 안 함": "No find",
    "연결 끊김": "Disconnected", "꺼짐": "Disabled", "응답 없음": "No response", "마지막으로 받은 값": "Last received values",
    "지울 파일 세는 중": "Counting files to delete", "지우기 확인 기다림": "Waiting for delete confirmation",
    "지우기 멈춤": "Deletion paused", "모름": "Unknown",
    // --- 하위 폴더별 작업 분배(2.4.0) ---
    "하위 폴더별 작업 분배": "Work distribution by subfolder", "하위 폴더": "Subfolder", "붙은 워커": "Workers",
    "아직 열지 않은 폴더": "Unopened folders", "읽는 중": "Reading", "기다림": "Waiting", "일하는 워커": "Busy workers",
    "넘겨받은 횟수": "Hand-offs", "방금 넘겨받은 일": "Recent hand-offs", "작업 분배 꺼짐": "Distribution off",
    "쉬는 워커 없음": "No idle workers", "지금까지 발견한 것 기준": "Based on folders found so far",
    "프로세스 수(설정의 워커 수)": "Processes (worker setting)",
    "대상 분석": "Target Analysis", "트러블슈팅": "Troubleshooting", "튜닝 점검": "Tuning Check",
    "추가 기능": "Extras", "테스트 데이터": "Test Data", "엣지": "Edge", "글로벌 포탈": "Global Portal",
    "지금 얼마나 찼는지, 무엇이 돌고 있는지, 무엇을 봐야 하는지 순서대로 보여 줍니다.": "How full it is, what is running, and what needs a look — in that order.",
    "조사된 용량": "Scanned capacity", "파일시스템 사용률": "Filesystem usage",
    "진행 중인 스캔": "Running scans", "스캔 화면으로": "Go to Scans", "확인이 필요한 항목": "Needs attention",
    // 1.99.52 시안 적용 — 진행 카드·오래 걸린 폴더·포탈 확인 카드의 고정 라벨
    "지금까지": "So far", "최근 1시간": "Last hour", "작업 단위": "Work units", "폴더": "Folder",
    "폴더 찾는 중": "Finding folders", "진행 중": "Running", "이 폴더를 제외 규칙에 추가": "Exclude this folder",
    "제외 규칙에 추가": "Add to exclusion rules", "오래 걸린 폴더": "Slow folders", "확인이 필요한 엣지": "Edges needing attention",
    "노드·설정에서 보기": "View in Nodes & Settings", "엣지 화면 열기 ↗": "Open edge ↗",
    // 2.0.0 분산 마운트 — 고정 라벨
    "분산 마운트별 처리": "Per-mount work", "분산 마운트(이번 스캔)": "Distributed mounts (this scan)",
    "같은 저장소인지 확인": "Verify same storage", "확인할 스캔 경로": "Scan path to verify",
    "마운트": "Mount", "맡은 단위": "Assigned", "끝난 단위": "Done units", "작업 시간": "Work time", "파일/초": "Files/s",
    // 2.0.1 스캔 중 건너뛰기 — 고정 라벨
    "이 폴더 건너뛰기": "Skip this folder", "응답 없음 — 강제로 건너뛰기": "No response — force skip",
    "건너뛰는 중…": "Skipping…", "스캔 중 건너뜀": "Skipped during scan",
    "한 폴더에서 이 시간(분)을 넘기면 자동으로 건너뛰기 (0=끔)": "Auto-skip a folder after this many minutes (0 = off)",
    "모두 정상입니다": "All clear", "여유 공간 부족·멈춘 스캔·오류가 없습니다.": "No low space, stopped scans or errors.",
    "저장소별 현황": "Storage overview", "— 용량은 각 저장소의 마지막 완료 스캔 값입니다": "— capacity is each root's last completed scan",
    "새 스캔": "New scan", "어디를 조사할까요?": "What should be scanned?", "어떤 방식으로 할까요?": "How should it scan?",
    "자동 추천": "Auto", "권장": "recommended",
    "잠깐 시험해 보고 이 경로에서 가장 빠른 방식을 골라 시작합니다.": "Runs a short trial and starts with the fastest method for this path.",
    "여러 프로세스로 동시에 셉니다(pscan). 아주 큰 저장소용 — 결과는 루트와 바로 아래 폴더까지이고, 멈추면 처음부터 다시 합니다.": "Counts with several processes at once (pscan). For very large storage — results cover the root and its direct subfolders; if stopped it restarts from scratch.",
    "폴더별 상세 기록을 남기고(threads), 멈춘 곳부터 이어서 할 수 있습니다.": "Keeps per-folder detail (threads) and can resume where it stopped.",
    "새로 시작하고, 돌고 있는 스캔을 지켜봅니다. 지난 결과는 ‘지난 스캔’, 속도 기록은 ‘처리량’, 서버 자원은 ‘홈’에 있습니다.": "Start new scans and watch running ones. Past results are under ‘Past Scans’, speed history under ‘Throughput’, server resources on ‘Home’.", "빠르게": "Fast", "꼼꼼하게": "Detailed",
    "세부 옵션": "Advanced options", "찾아보기": "Browse",
    "서버 자원": "Server resources", "이어서 하기": "Resume", "멈춘 이유": "Why it stopped",
    "지금 진행 중인 스캔이 없습니다.": "No scan is running now.", "새 스캔 시작": "Start a new scan",
    "큰 폴더부터 보기": "Show largest folders", "지난 스캔 보기": "Show past scans", "다시 스캔": "Rescan", "스캔하기": "Scan",
    "현황": "Overview", "네트워크": "Network", "노드·설정": "Nodes & Settings",
    "⬆ 상위 폴더로": "⬆ Up one folder", "에 포함 · 합계 제외": "contains this · excluded from total", "에 포함(합계 제외)": "contains this (excluded from total)", "남은 시간": "Time left", "완료 예상": "Expected finish", "완료 예상 시간": "Expected finish time", "계산 전": "not yet", "(포탈 추정)": "(portal estimate)",
    "모든 데이터센터의 저장소를 한 화면에서 봅니다.": "All data-center storage on one screen.",
    "포탈이 이 노드 상태를 마지막으로 받은 시각 — 오래되면 표시 값이 실제와 다를 수 있습니다":
      "When the portal last received this node's status — if old, the values shown may differ from the node",
    // --- 내용 점검(2.14.0) ---
    "내용 점검": "Content Check",
    "새 점검 시작": "Start a new check",
    "점검할 폴더": "Folder to check",
    "얼마나 깊이 볼까": "How deep to look",
    "얼마나 많이 볼까": "How many to look at",
    "앞·가운데·끝": "Head · middle · tail",
    "압축은 끝까지": "Archives to the end",
    "전부": "All",
    "확장자마다 일부만": "A sample per extension",
    "확장자마다 볼 수": "Files per extension",
    "자세한 설정": "Advanced settings",
    "끝까지 풀 압축의 크기 상한": "Size cap for full archive tests",
    "1초에 몇 개까지(0 = 제한 없음)": "Files per second (0 = no limit)",
    "볼 종류": "Kinds to check",
    "규칙이 없는 확장자도 내용 보기": "Also read extensions that have no rule",
    "— 암호문처럼 보이는지만 봅니다": "— only whether the content looks like ciphertext",
    "점검 시작": "Start check",
    "로그인한 사람만 시작할 수 있습니다. 도는 동안 멈춤·이어 하기가 됩니다.": "Only a logged-in user can start. You can pause and resume while it runs.",
    "하위 폴더를 모두 봅니다. 스캔의 제외 규칙을 그대로 따르고, 심볼릭 링크는 따라가지 않습니다.": "All subfolders are checked. The scan exclude rules apply, and symbolic links are not followed.",
    "정한 폴더의 파일을 열어, 확장자가 말하는 형식과 실제 내용이 같은지 봅니다. 결과는 확장자마다 전체 가운데 몇 개가 의심스러운지로 남습니다.": "Opens the files in the chosen folder and checks whether the content matches what the extension says. Results are kept per extension: how many of the total look suspicious.",
    "파일마다 앞 4KB만 읽습니다. 형식 표지와, 글이어야 할 파일이 글인지를 봅니다.": "Reads only the first 4 KB of each file: the format signature, and whether files that should be text are text.",
    "세 군데를 읽고, 압축·문서의 목차와 끝 표지도 봅니다. 잘린 파일과 암호 걸린 파일을 더 잡지만 읽는 횟수가 늘어납니다.": "Reads three places plus the directory and end marker of archives and documents. Catches more truncated and password-protected files, with more reads.",
    "위에 더해 gz·bz2·xz·zip 을 끝까지 풀어 봅니다(gzip -t 와 같은 확인). 큰 파일은 오래 걸립니다.": "In addition, decompresses gz, bz2, xz and zip to the end (the same check as gzip -t). Large files take long.",
    "모든 파일을 봅니다.": "Checks every file.",
    "먼저 이름만 훑어 확장자마다 수를 세고, 무작위로 골라 비율을 빨리 봅니다. 수천만 개인 폴더에 맞습니다.": "First counts files per extension by name only, then checks a random sample to get the ratio quickly. Suited to folders with tens of millions of files.",
    "확장자별": "By extension",
    "— 줄을 누르면 아래 목록이 그 확장자로 좁혀집니다": "— click a row to narrow the list below to that extension",
    "의심·암호 걸림이 있는 확장자만": "Only extensions with suspects or password-protected files",
    "점검함": "Checked",
    "정상": "OK",
    "암호화 의심": "Looks encrypted",
    "내용 불일치": "Content mismatch",
    "손상": "Damaged",
    "암호 걸림": "Password-protected",
    "못 읽음": "Unreadable",
    "암호문처럼 보임": "Looks like ciphertext",
    "의심 비율": "Suspect ratio",
    "의심": "Suspect",
    "의심 파일이 몰린 폴더": "Folders with the most suspects",
    "폴더의 파일": "Files in folder",
    "비율": "Ratio",
    "의심 파일이 마지막으로 바뀐 때": "When the suspect files were last modified",
    "의심 파일 목록": "Suspect files",
    "의심 전체": "All suspects",
    "왜": "Why",
    "수정한 때": "Modified",
    "점검 기록": "Check history",
    // 볼 점검(2.20.5) — 맨 위 선택 줄 · 지난 점검 안내
    "볼 점검": "Check to view",
    "‹ 이전": "‹ Older",
    "다음 ›": "Newer ›",
    "＋ 새 점검": "＋ New check",
    "한 번 앞의 점검(더 오래된 것)": "One check back (older)",
    "한 번 뒤의 점검(더 최근 것)": "One check forward (newer)",
    "지난 점검을 골라 결과를 다시 봅니다(최신순)": "Pick a past check to see its results again (newest first)",
    "기록 표로 ↓": "To the history table ↓",
    "— 지난번 대비 변화 · 엑셀 · 지우기": "— change since last, Excel, delete",
    "— 누르면 펼칩니다": "— click to expand",
    "지난 점검을 보는 중입니다": "You are viewing a past check",
    "— 이 폴더의 최신 점검은": "— the latest check of this folder is",
    "최신 점검 보기": "View the latest check",
    "— 점검할 때마다 한 줄씩 남습니다": "— one row per check",
    "점검한 때": "Checked at",
    "방식": "Method",
    "지난번보다": "Since last",
    "많이 늘어난 확장자": "Extensions that grew most",
    "판정 규칙과 한계": "Rules and limits",
    "맞는 내용": "Expected content",
    "근거": "Evidence",
    "실물 확인": "Verified with real files",
    "형식 문서": "From format docs",
    "이어 하기": "Resume",
    "점검 중": "Checking",
    "파일 세는 중": "Counting files",
    "규칙 없음": "No rule",
    "처음": "First",
    "마지막 점검": "Last check",
    "의심 파일이 없습니다.": "No suspect files.",
    "이 조건에 맞는 파일이 없습니다.": "No files match this filter.",
    "아직 점검한 기록이 없습니다. 위에서 폴더를 골라 시작하세요.": "No checks yet. Pick a folder above and start.",
    "사람이 암호를 건 압축·문서 — 의심에 넣지 않음": "Archives and documents someone protected with a password — not counted as suspect",
    "권한이 없거나 읽다가 오류": "No permission or a read error",
    "규칙이 없는 확장자 — 의심에 넣지 않음": "Extensions with no rule — not counted as suspect",
    "의심이 지난번보다 늘면 스캔 완료 알림과 같은 설정(웹훅·메일)으로 알립니다. 포탈에는 법인마다 마지막 점검의 수만 모읍니다.": "If suspects grow since the last check, a notification is sent using the same settings as scan completion (webhook, mail). The portal only collects the counts of each entity's last check.",
    "짧은 시간에 한꺼번에 바뀌었으면 사람이 한 일이 아닐 가능성이 큽니다. 이 그림은 의심 파일의 수정 시각만 모은 것입니다(이 브라우저의 시각).": "If many changed within a short time, it is unlikely to be a person's work. This chart only covers the modification times of suspect files (this browser's time).",
    "— 법인마다 마지막으로 끝난 점검의 수(확장자가 말하는 형식과 실제 내용이 같은지)": "— counts from each entity's last finished check (does the content match the extension)",
    "의심 = 암호화 의심 + 내용 불일치 + 손상. 파일 목록과 경로는 엣지의 ‘내용 점검’ 화면에서 봅니다(포탈에는 수만 모읍니다).": "Suspect = looks encrypted + content mismatch + damaged. File lists and paths are on the edge's Content Check screen (the portal only collects counts).",
    "모두": "All",
    "펼치면 불러옵니다.": "Loads when opened.",
    "이 점검은 파일 내용을 읽습니다.": "This check reads file contents.",
    "이름과 크기만 보는 스캔보다 느리고, NAS 설정에 따라 파일의 접근 시각이 바뀔 수 있습니다. 파일을 고치거나 지우지는 않습니다.": "It is slower than a scan, which only looks at names and sizes, and depending on NAS settings file access times may change. It never modifies or deletes files.",
    "= 암호화 의심 + 내용 불일치 + 손상.": "= looks encrypted + content mismatch + damaged.",
    "은 사람이 암호를 건 압축·문서일 수 있어 의심에 넣지 않고 따로 셉니다. 규칙이 없는 확장자는 ‘정상’ 칸이 “암호문처럼 보이지 않음”이라는 뜻입니다.": "may be archives or documents a person protected with a password, so they are counted separately, not as suspect. For extensions with no rule, OK means the content does not look like ciphertext.",
    "규칙이 없는 확장자 가운데 내용이 암호문처럼 보이는 것 — 의심에 넣지 않습니다": "Extensions with no rule whose content looks like ciphertext — not counted as suspect",
    "널리 알려진 형식은 파일 맨 앞에 정해진 바이트(표지)가 있습니다. 글 파일은 표지가 없어서 내용이 글로 읽히는지를 봅니다. 압축은 끝까지 풀어 봐야 온전한지 알 수 있습니다.": "Well-known formats start with fixed bytes (a signature). Text files have none, so the check is whether the content reads as text. An archive must be decompressed to the end to know it is intact.",
    "‘의심’은 확장자가 말하는 형식과 내용이 다르다는 뜻이며, 감염의 확정이 아닙니다. 사람이 이름만 바꾼 파일도 내용 불일치로 나옵니다.": "Suspect means the content differs from what the extension says; it does not confirm an infection. A file that someone merely renamed also shows as a content mismatch.",
    "글로 바꾼 암호문(base64 등)과, 표지는 그대로 두고 뒤쪽만 바꾼 이진 파일은 잡지 못합니다. ‘앞·가운데·끝’은 글 파일의 가운데·끝이 바뀐 것까지 봅니다.": "Ciphertext encoded as text (base64 etc.) and binary files changed only after an intact signature are not caught. Head · middle · tail also catches text files changed in the middle or at the end.",
    "이름은 .log 이지만 원래 이진인 파일(오라클 리두 로그, 카프카 세그먼트 등)은 손상으로 나옵니다. 그런 폴더는 스캔 제외 규칙에 넣으세요.": "Files named .log that are binary by design (Oracle redo logs, Kafka segments, etc.) show as damaged. Add such folders to the scan exclude rules.",
    "rar 는 표지만 봅니다. zstd·lz4·7z 를 끝까지 풀어 보려면 그 명령이 이 서버에 있어야 합니다(없으면 표지와 구조만 봅니다).": "For rar only the signature is checked. Fully testing zstd, lz4 and 7z needs that command on this server (otherwise only the signature and structure are checked).",
    "옛 오피스(doc·xls)·한글(hwp) 문서 자체의 암호는 알아내지 못합니다. 새 오피스(docx·xlsx·pptx)·PDF·zip·7z 의 암호는 알아냅니다.": "Passwords on old Office (doc, xls) and HWP documents are not detected. Passwords on new Office (docx, xlsx, pptx), PDF, zip and 7z are.",
    "판단하지 않음(원래 암호문·압축)": "Not judged (ciphertext or compressed by design)",
    "엑셀 보고서 내려받기(.xlsx)": "Download Excel report (.xlsx)",
    "엑셀": "Excel",
    "점검이 끝나면 엑셀 보고서로 내려받을 수 있습니다.": "When the check finishes you can download it as an Excel report.",
    "요약 · 확장자별 · 의심 파일 · 폴더별 · 까닭별 · 수정 시각 · 점검 기록을 시트로 나눠 담습니다.": "Summary, by extension, suspect files, by folder, by reason, modification times and check history, one sheet each.",
    "보고서를 만드는 중…": "Building the report…",
    "내용 점검이 다 끝나면 — 엑셀 보고서(2.16)": "When a content check finishes — Excel report (2.16)",
    "엑셀 보고서를 서버에 저장": "Save the Excel report on the server",
    "끝남 메일에 붙임 — 크기": "Attach it to the completion mail — up to",
    "MB 까지": "MB",
    "저장하는 곳은 내보내기 폴더 아래의 content_check 폴더입니다(최근 60개만 남깁니다). 메일에 붙이는 보고서에는 의심 파일의 경로와 이름이 들어 있습니다.": "Reports are saved in the content_check folder under the export folder (only the latest 60 are kept). The attached report contains the paths and names of suspect files.",
    "서버에 저장됨:": "Saved on the server:",
    "엑셀 보고서를 서버에 저장하는 중입니다…": "Saving the Excel report on the server…",
    // 스캔 여러 개 동시에(2.18.0)
    // 2.20.0 찾으면 바로 지우기
    "찾으면 바로 지우기": "Delete as soon as found", "— 되돌릴 수 없습니다": "— cannot be undone",
    "찾기가 끝나면 찾은 파일을 모두 곧바로 지웁니다(스캔 도중에는 지우지 않습니다 — 무엇을 지웠는지 목록에 남도록).": "When the find finishes, every found file is deleted right away (nothing is deleted during the scan, so the list records what was deleted).",
    "‘찾은 파일 지우기’와 같은 검사를 거칩니다: 지우기 직전에 크기·수정 시각·소유자를 다시 보고, 링크·특수 파일·폴더는 지우지 않고, 줄마다 결과를 남깁니다.": "It goes through the same checks as ‘Delete found files’: size, modification time and owner are re-checked just before deleting; links, special files and folders are never deleted; every line records its result.",
    "로그인과 설정의 ‘찾은 파일 지우기’ 켜기가 필요하고, 시작할 때 스캔 경로를 그대로 적어 승인합니다. 지울 수의 상한을 꼭 적습니다. 반복 스캔·기간만으로 찾기·목록 없이와는 함께 쓸 수 없습니다.": "Requires login and ‘Delete found files’ turned on in Settings; you approve at start by typing the scan path. A maximum to delete is required. Cannot be combined with repeat scans, period-only finds or counts-only.",
    "지울 수의 상한(꼭 적기)": "Maximum to delete (required)", "예: 10000": "e.g. 10000",
    "— 찾은 수가 이보다 많으면 지우지 않고 멈춥니다(직접 확인한 뒤 지웁니다).": "— if more files are found, nothing is deleted and it stops (check, then delete yourself).",
    "▶ 찾고 바로 지우기 시작": "▶ Start find & delete", "🗑 찾으면 바로 지우기": "🗑 Delete as soon as found",
    // 2.19.0 찾기만
    "찾기만 — 용량·폴더 집계 없이 파일만 빨리 찾기": "Find only — just find files fast, without usage or folder totals",
    "디렉터리 사용량·파일 크기 합계 같은 다른 집계를 모두 빼고, 이름(또는 기간)이 맞은 파일만 확인합니다.": "Skips everything else (directory usage, file size totals) and checks only the files whose name (or period) matches.",
    "찾은 목록 보기·내려받기·지우기는 그대로 됩니다. 이 스캔으로는 용량·디렉터리 분석을 볼 수 없습니다.": "Viewing, downloading and deleting the found list work as usual. This scan has no usage or directory analysis.",
    "개발 서버(로컬 디스크)에서 같은 찾기가 약 3배 빨랐습니다 — NAS 에서는 재지 못했습니다.": "On the dev server (local disk) the same find was about 3x faster — not measured on a NAS.",
    "▶ 파일만 찾기 시작": "▶ Start find only", "찾기 끝남": "Find done", "세지 않음(찾기만)": "Not counted (find only)",
    "찾기만 — 용량은 세지 않습니다(찾은 파일 수는 아래 ‘찾은 파일’)": "Find only — usage is not counted (see ‘Found files’ below for the count)",
    "찾기만 한 스캔": "Find-only scan",
    "지금 도는 스캔:": "Scans running now:",
    "다른 경로는 함께 시작할 수 있습니다(같은 경로는 그 스캔이 끝나거나 멈춘 뒤에).": "You can start another path alongside them (the same path only after that scan finishes or stops).",
    "같은 서버에서 함께 돌리면 서버의 CPU 를 나눠 써서 스캔마다 느려지고, 모두 끝나는 시간도 차례로 돌릴 때보다 빠르지 않을 수 있습니다.": "Scans running together on the same server share its CPU, so each one is slower, and finishing them all may take no less time than running them one after another.",
    "‘자동 추천’의 측정도 도는 스캔과 섞여 정확하지 않습니다 — ‘빠르게’나 ‘꼼꼼하게’를 직접 고르길 권합니다.": "‘Auto’ also measures while other scans are running, so its result is not reliable — pick ‘Fast’ or ‘Detailed’ yourself.",
    "진행 상황에 보일 스캔:": "Scan shown in progress:",
    "빠르게": "Fast", "꼼꼼하게": "Detailed",
    "새 스캔은": "Start a new scan from", "스캔 → 새 스캔·진행": "Scan → New scan & progress", "에서.": ".",
    "그 경로를 스캔 중인 노드:": "Nodes already scanning that path:",
    "건너뜀": "Skip",
    // 개수로 나눠 담기 · 노드별 지우기 스크립트(2.17.0)
    "또는": "or",
    "개로": "parts",
    "‘개로’는 항목을 그 개수의 조각으로 고르게 나눕니다(노드 수만큼 — 지우기 스크립트면 조각마다 혼자 실행됩니다). 둘 중 하나만 적습니다.": "‘parts’ splits the items evenly into that many pieces (one per node — delete scripts become stand-alone scripts). Fill in only one of the two.",
    "나눌 개수는 1 이상의 정수여야 합니다.": "The number of parts must be an integer of 1 or more.",
    "줄 수와 개수 가운데 하나만 적으세요.": "Fill in either lines or parts, not both.",
    "이렇게는 나눌 수 없습니다.": "Cannot split this way.",
    "개수로 나누면 ZIP 으로 묶습니다 — 조각 여럿을 하나에 담는 형식입니다.": "Splitting by parts packs everything into one ZIP — the format that holds several pieces.",
    "조각 수": "parts",
    "조각마다 약": "about",
    "줄": " lines each",
    "낼 때 정확히 세어 고르게 나눕니다(목록을 한 번 더 읽습니다).": "Counted exactly when exporting, then split evenly (the list is read once more).",
    "마운트 정보로 본 서버 쪽 경로:": "Server-side path according to the mount table:",
    "이 값 넣기": "Use this",
    "제안입니다 — 서버가 내보내는 경로와 실제 경로가 다를 수 있으니 클러스터에서 확인하세요.": "A suggestion only — the exported path can differ from the real one, so check it on the cluster.",
    "아이실론 노드에서 지우는 순서": "Deleting on the Isilon nodes",
    "— 조각마다 혼자 실행되는 스크립트입니다(노드마다 하나씩)": "— each piece is a stand-alone script (one per node)",
    "‘경로 앞부분 바꾸기’에 클러스터에서 보는 경로를 적습니다.": "Put the path as the cluster sees it into ‘Replace path prefix’.",
    "스캔 경로를 그 경로로 바꿔 씁니다. 틀린 경로면 조각은 아무것도 하지 않고 끝납니다(그 폴더가 없을 때).": "The scan path is rewritten to it. With a wrong path a piece does nothing and exits (when that folder does not exist).",
    "‘압축해서 내려받기’나 ‘서버에 저장’으로 받은 ZIP 을 클러스터의 공유 폴더에 올려 풉니다.": "Get the ZIP with ‘Download compressed’ or ‘Save on server’, upload it to a shared folder on the cluster and unzip it.",
    "모든 노드에서 보이는 곳, 지울 폴더의 밖에 두세요.": "Somewhere every node can see, outside the folders being deleted.",
    "노드마다 자기 몫을 실행합니다.": "Run each node's share on that node.",
    "노드 이름 끝의 숫자를 조각 번호로 씁니다(cluster-3 이면 3번 조각). 번호를 직접 주려면 끝에 번호를 붙입니다.": "The number at the end of the node name picks the piece (cluster-3 runs piece 3). Append a number to choose one yourself.",
    "진행과 결과는 조각 옆의 기록(.log)에 남습니다. 멈추려면 그 폴더에 STOP 이라는 파일을 만듭니다.": "Progress and results go to a log next to each piece (.log). To stop, create a file named STOP in that folder.",
    "모든 노드의 조각이 곧 멈춥니다. STOP 을 지우고 같은 명령을 다시 실행하면 이어서 합니다 — 앞에서 지운 줄은 건드리지 않고 ‘이미 지움(already)’으로 세고 다음 줄로 넘어갑니다.": "Every node's piece stops shortly. Remove STOP and run the same command again to continue — lines deleted earlier are not touched, they are counted as ‘already’ and the piece moves on to the next line.",
    "지우지 않고 확인만 하려면 끝에 check 를 붙입니다.": "To check without deleting, add check at the end.",
    "nohup sh /ifs/<둔 곳>/run_node.sh > /dev/null 2>&1 &": "nohup sh /ifs/<folder>/run_node.sh > /dev/null 2>&1 &",
    "sh /ifs/<둔 곳>/run_node.sh check": "sh /ifs/<folder>/run_node.sh check",
    "지우기 전에는 지울 파일이 몇 개 있는지, 지운 뒤에는 남은 것이 있는지 셉니다. 결과는 .check.log 에 남습니다.": "Before deleting it counts how many files are there to delete; afterwards, whether anything is left. The result goes to .check.log.",
    "‘경로 앞부분 바꾸기’가 비어 있습니다 — 이 서버가 보는 경로 그대로 내보냅니다. 클러스터에서 실행할 것이면 클러스터의 경로를 적으세요.": "‘Replace path prefix’ is empty — paths are exported as this server sees them. To run on the cluster, enter the cluster's path.",
    "조각은 일반 파일일 때만 지웁니다(폴더·링크로 바뀐 이름은 건너뜁니다).": "A piece deletes regular files only (names that turned into folders or links are skipped).",
    "‘일반 파일일 때만’ 검사를 껐습니다 — 같은 이름이 폴더로 바뀌었으면 그 폴더를 통째로 지울 수 있습니다(rm -rf 일 때).": "The ‘regular files only’ check is off — if a name has turned into a folder, the whole folder can be deleted (with rm -rf).",
    "링크로 바뀐 폴더나 스캔 경로 밖을 가리키는 줄은 언제나 건너뜁니다. 끝에 지움 · 이미 지움 · 없음 · 건너뜀 · 지우지 못함을 한 줄로 남깁니다. 지우기 직전에 크기·수정 시각·소유자를 다시 확인하지는 않습니다. 순서는 ZIP 안의 README.txt 에 자세히 있습니다. 실제 아이실론 클러스터에서 확인하지 못했습니다 — 먼저 조각 하나를 확인만(check) 해 보세요.": "Lines whose folder has turned into a link or points outside the scan path are always skipped. A piece ends with one line: deleted, already, missing, skipped, failed. It does not re-check size, modification time or owner before deleting. README.txt in the ZIP has the full steps. Not verified on a real Isilon cluster — check one piece first (check)."
  };

  var LANG = "ko";
  try { LANG = localStorage.getItem("iuLang") || "ko"; } catch (e) {}
  var applying = false;

  function repl(node) {
    var p = node.parentNode;
    if (!p) return;
    var pn = p.nodeName;
    if (pn === "SCRIPT" || pn === "STYLE" || pn === "NOSCRIPT") return;
    // 데이터(폴더·노드 이름 등)는 번역하지 않는다 — 폴더 이름이 '분'·'스캔'·'파일' 이면 'min'·'Scans'·'Files' 로
    // 바뀌어 보였다(2026-11 리뷰). 화면이 데이터 요소에 표준 translate="no" 를 붙인다.
    if (p.closest && p.closest('[translate="no"]')) return;
    var raw = node.nodeValue, s = raw.trim();
    if (!s) return;
    var e = DICT[s];
    if (e != null && e !== s) node.nodeValue = raw.replace(s, e);
  }
  function walk(root) {
    if (LANG !== "en" || !root) return;
    applying = true;
    try {
      if (root.nodeType === 3) { repl(root); }
      else if (root.querySelectorAll) {
        var w = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, null, false);
        var list = [], n;
        while ((n = w.nextNode())) list.push(n);
        list.forEach(repl);
        var els = root.querySelectorAll("[title],[placeholder]");
        for (var i = 0; i < els.length; i++) {
          var el = els[i];
          ["title", "placeholder"].forEach(function (a) {
            var v = el.getAttribute(a); if (!v || el.closest('[translate="no"]')) return;
            var t = DICT[v.trim()]; if (t != null) el.setAttribute(a, t);
          });
        }
      }
    } finally { applying = false; }
  }
  function observe() {
    if (!window.MutationObserver) return;
    var obs = new MutationObserver(function (muts) {
      if (applying || LANG !== "en") return;
      for (var i = 0; i < muts.length; i++) {
        var an = muts[i].addedNodes;
        for (var j = 0; j < an.length; j++) walk(an[j]);
      }
    });
    obs.observe(document.body, { childList: true, subtree: true });
  }
  function mountToggle() {
    var h = document.querySelector("header");
    if (!h || document.getElementById("iuLangBtn")) return;
    var b = document.createElement("button");
    b.id = "iuLangBtn"; b.type = "button";
    b.textContent = (LANG === "en") ? "한국어" : "EN";
    b.title = "언어 전환 / Language";
    b.style.cssText = "margin-left:6px; flex:none;";
    b.onclick = function () {
      var nx = (LANG === "en") ? "ko" : "en";
      try { localStorage.setItem("iuLang", nx); } catch (e) {}
      location.reload();
    };
    h.appendChild(b);
  }
  function init() {
    mountToggle();
    if (LANG === "en") { walk(document.body); observe(); }
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init);
  else init();
})();
