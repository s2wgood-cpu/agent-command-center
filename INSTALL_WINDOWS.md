# Windows PC 설치 가이드 (WSL2 Ubuntu + Chrome PWA + Obsidian)

Agent Command Center(`지휘소`)와 Obsidian `v3.11+` 작업-로그 킷은 **WSL2 Ubuntu** 위에서 동작하도록 설계되어 있습니다.  
Windows 10 / 11 PC에 처음 세팅할 때 아래 순서대로 따라 하면 5~10분 안에 완료됩니다.

---

## 1. WSL2 Ubuntu 설치 (처음 1회)

Windows **PowerShell(관리자 권한)** 에서 실행하세요:

```powershell
wsl --install -d Ubuntu
```

설치 후 안내가 나오면 PC를 재부팅하고, Ubuntu 터미널이 열리면 리눅스 사용자 이름과 비밀번호를 만듭니다.

---

## 2. 필수 패키지 & GitHub 로그인 (WSL2 Ubuntu 터미널)

```bash
sudo apt update
sudo apt install -y git python3 python3-venv python3-pip gh lsof

# 초대받은 본인 GitHub 계정으로 로그인
gh auth login
```

---

## 3. 저장소 클론 & 지휘소 설치

초대받은 Private 저장소 주소를 넣어 클론한 뒤 설치 스크립트를 실행합니다.

```bash
mkdir -p ~/projects && cd ~/projects
git clone https://github.com/<OWNER>/agent-command-center.git
cd agent-command-center

# 지휘소 + Python 가상환경 설치 (Obsidian 킷까지 같이 설치하려면 --with-obsidian 추가)
./install-wsl.sh --with-obsidian
```

> Windows 쪽에 이미 Obsidian 볼트 폴더가 있다면 경로를 바로 지정할 수도 있습니다:
> ```bash
> ./install-wsl.sh --vault="/mnt/c/Users/<Windows사용자명>/Documents/ObsidianVault"
> ```

---

## 4. Herdr 및 코딩 에이전트 연결 (선택/권장)

지휘소의 실시간 터미널 분할 화면과 슬래시 명령은 `herdr`가 실행 중인 터미널 팬을 읽어 동작합니다.

1. 사용할 CLI 에이전트(`agy`, `claude`, `codex` 등)를 WSL2 Ubuntu 환경에 설치하고 로그인합니다.
2. `herdr`를 설치해 백그라운드에서 실행합니다. (설치 위치가 `~/.cargo/bin/herdr` 등에 있으면 `~/.bashrc`의 `PATH` 또는 `.env`의 `HERDR_BIN`에 경로를 지정하세요.)
3. WSL2 터미널에서 평소처럼 `herdr` 세션 안에 에이전트를 띄워두면 지휘소 왼쪽 사이드바의 **Herdr 터미널**에 자동 표시됩니다.

---

## 5. 지휘소 실행 & Windows Chrome/Edge PWA 앱 설치

```bash
cd ~/projects/agent-command-center
./start.sh daemon
```

1. Windows에서 Chrome 또는 Edge를 열고 **`http://localhost:8795`** 로 접속합니다. (WSL2는 기본적으로 `localhost:8795` 포트를 Windows로 자동 포워딩합니다.)
2. 주소창 오른쪽의 **앱 설치(모니터+화살표 아이콘)** 또는 우측 상단 **앱 설치** 버튼을 누르면 일반 Windows 데스크톱 앱처럼 창으로 띄워 쓸 수 있습니다.

서버를 끄거나 로그를 보려면:

```bash
./start.sh stop         # 서버 중지
tail -f data/hub.log    # 로그 확인
```

---

## 6. Windows Obsidian 볼트와 `v3.11+` 규칙 연결 팁

1. Windows Obsidian 앱에서 보관함(Vault) 위치가 `C:\Users\<이름>\Documents\MyVault` 라면, WSL2에서는 `/mnt/c/Users/<이름>/Documents/MyVault` 경로로 접근합니다.
2. `~/.bashrc` 맨 아래에 아래 두 줄을 추가하고 `source ~/.bashrc`를 실행하면 어느 프로젝트에서 작업하든 `obsidian-log-append`가 작동합니다:
   ```bash
   export PATH="$HOME/.local/bin:$PATH"
   export OBSIDIAN_VAULT_DIR="/mnt/c/Users/<이름>/Documents/MyVault"
   ```
3. `obsidian-kit/OBSIDIAN_RULES_V311.md`에 들어 있는 에이전트 규칙 프롬프트를 사용 중인 에이전트 전역 규칙(`AGENTS.md`, `CLAUDE.md`, `GEMINI.md`)에 붙여 넣으세요.
4. `install-obsidian-kit.sh` 실행 시 마지막에 출력되는 `PreToolUse` JSON을 에이전트 hook 설정에 추가하면, 1회용 날짜 낱개 파일 생성 및 50KB 비대화를 자동으로 막아줍니다.

---

## 7. 스마트폰 원격 접속 (선택 — Tailscale)

집 밖이나 모바일에서도 접속하고 싶다면 **Windows 또는 WSL2와 스마트폰 양쪽에 Tailscale**을 설치해 같은 Tailscale 계정에 로그인하세요.  
WSL2에서 Tailscale이 동작 중이면 `./start.sh daemon` 실행 시 `http://<Tailscale-IP>:8795` 주소를 자동으로 출력합니다.
