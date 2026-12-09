# Agent Command Center (Portable Core + Obsidian v3.11 Kit)

여러 터미널 에이전트(`Herdr` 기반 `agy`, `claude`, `codex`, `OmO`, 쉘)를 하나의 모바일·데스크톱 웹 UI(PWA)에서 통합 관제하고, **Obsidian `v3.11+` 최신순 자동 회전(Auto-Rotate) 작업 로그 규약**까지 한 번에 세팅할 수 있는 이식형 패키지입니다.

## 주요 기능

- **지휘실 (Multi-Agent Hub)**
  - `Herdr` 터미널 팬 실시간 동기화, 1 / 2 / 3 / 4열 멀티 분할 + PC 실시간 관제 카드 월
  - 채널(페인)별 독립 `↑` / `↓` 이전 입력 히스토리 (멀티라인·IME 조합 안전, 드래프트 보존)
  - 슬래시 명령(`/usage`, `/model`, `/efforts`, `/compact`, `/new`), 파일 첨부·미리보기, 선택 질문/터미널 승인 카드, 계정 전환
  - PWA 설치 지원 (Windows Chrome/Edge, macOS, 모바일)
- **현황판 (Cockpit View)**
  - 로컬 `~/.antigravity_cockpit` 데이터가 있는 경우 계정별 5h/주간 쿼터 및 모델 잔여량을 깔끔하게 표시 (미설치 환경에서도 빈 상태로 안전 동작)
- **Obsidian `v3.11+` 작업-로그 킷 (`obsidian-kit/`)**
  - 보고 전 선제 저장, 메인 단일 기록자, `LOG_TOP` 최신순 삽입
  - `obsidian-log-append` (`flock` 동시성 안전 · 순수 `1,200자/18줄` 가드 · `8건/18KB` 초과 시 자동 아카이브 이관 · `--state-add` 부분 상태 갱신 · `--demote` 즉시 치우기)
  - `obsidian-guard.py` (`PreToolUse` 훅), `vault_auditor.py` (읽기 전용 위생 감사)

## 빠른 시작 (Linux / macOS / Windows WSL2)

```bash
git clone https://github.com/<OWNER>/agent-command-center.git
cd agent-command-center

# 1) 가상환경 + 의존성 + 기본 설정 설치 (Obsidian 킷 포함 시 --with-obsidian)
./install-wsl.sh

# 2) 백그라운드 실행 (또는 포그라운드: ./start.sh)
./start.sh daemon

# 3) 브라우저에서 접속
# http://localhost:8795
```

> **Windows 10/11 사용자**는 [INSTALL_WINDOWS.md](./INSTALL_WINDOWS.md)의 WSL2 단계별 가이드를 참고하세요.

## 환경 변수 (`.env`)

| 변수 | 기본값 | 설명 |
| :--- | :--- | :--- |
| `HUB_PORT` | `8795` | 웹 허브 수신 포트 |
| `ACC_WORKSPACE_DIR` | `~` | 기본 작업 디렉토리 및 파일 브라우저 `workspace` 루트 |
| `OBSIDIAN_VAULT_DIR` | `~/Obsidian/my-vault` | 파일 브라우저 `obsidian` 루트 및 `obsidian-kit` 기본 볼트 경로 |
| `HERDR_BIN` | `PATH`에서 `herdr` 자동 탐색 | `herdr` 바이너리 경로 수동 지정 |
| `HERDR_SOCKET_PATH` | `~/.config/herdr/herdr.sock` | `herdr` 소켓 경로 수동 지정 |

## 디렉토리 구조

```text
├── backend/              # FastAPI + WebSocket 서버, Herdr 브릿지, 파일 서비스
├── frontend/             # PWA 웹 UI (HTML/CSS/JS, 외부 빌드 없음)
├── config/
│   └── agents.example.json
├── obsidian-kit/         # Obsidian v3.11+ 규약, CLI, Hook, 감사기, 스타터 템플릿
├── tests/                # pytest 단위·통합 테스트
├── install-wsl.sh        # WSL2 / Linux / macOS 원클릭 설치 스크립트
├── start.sh              # 실행 / 데몬 / 중지 스크립트
├── README.md
└── INSTALL_WINDOWS.md    # Windows WSL2 설치 가이드
```

## 보안 안내

- 서버는 `backend/server.py`의 `ALLOWED_NETWORKS`에 정의된 **로컬 루프백(`127.0.0.1`), 사설망(`192.168/16`, `10/8`, `172.16/12`), Tailscale(`100.64/10`) 대역** 요청만 허용합니다.
- 공용 인터넷에 직접 포트를 개방하지 말고, 원격 접속 시 Tailscale 등 신뢰할 수 있는 사설망을 사용하세요.
- `data/`, `.env`, `config/agents.json`은 `.gitignore`에 포함되어 커밋되지 않습니다.

## 테스트 실행

```bash
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/pytest -q
```


## 최근 추가된 주요 기능

- **Meta Muse 실시간 WS (`muse_ws`)**: Chrome 프로필 쿠키 추출(`POST /api/agents/{id}/muse-auth-export`) + Noise-XX WebSocket 직결 (`muse-cli` 선택 설치 시 활성).
- **Pickle 실시간 SSE + 패스키 QR (`pickle_sse`)**: `aigit-passkey` FIDO2/caBLE v2 QR 페어링(`0600` 세션 격리) + SSE 실시간 대화/히스토리 동기화.
- **멀티 봇 단톡방 (`room:*`)**: 지목형(`mention`) 및 자동 티키타카 토론 모드(`debate`), 한국어 조사 허용 `@멘션`, 1:1 답변 원클릭 공유(`POST /api/rooms/{id}/post`), `/new` 대화 초기화(`POST /api/rooms/{id}/clear`), PC 멀티 분할 화면 지원, `scripts/acc_room.py` CLI.
- **인라인 추론 강도(Effort) UI**: 컴포저 하단 `<Model> · <effort> ^` 팝오버 및 터미널 실사 검증(`POST /api/herdr/panes/{pane_id}/effort`).
