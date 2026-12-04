# Obsidian 작업 로그 · 문서 위생 규약 (`v3.11+` Portable Edition)

> 에이전트가 작업할 때마다 날짜별 낱개 파일(`2026-12-04_어쩌구.md`)이 수십 개씩 증식하거나, 문서가 100KB 넘어 비대화되고, 오래된 설정이 살아남아 다음 에이전트를 혼란시키는 문제를 막기 위한 **최신순 이어받기 + 자동 아카이브 이관(`Auto-Rotate`) 시스템**입니다.

---

## 1. 핵심 5대 원칙

1. **보고 전 선제 저장 (Save Before Report)**: 코드/설정/문서 작업이 끝나면 사용자에게 보고하기 **직전에** 먼저 Obsidian 작업 로그에 기록합니다.
2. **메인 단일 기록자 (Single Writer)**: 서브에이전트/워커(`AGY_DISPATCH_LEASE_ID`)는 볼트에 직접 쓰지 않고, 결과를 취합하는 메인 에이전트만 1회 기록합니다.
3. **1 프로젝트 = 1 마스터 + 최상단 최신순 (`LOG_TOP`)**:
   - 모든 로그는 `작업-로그/프로젝트/<프로젝트>.md` 마스터 최상단(`<!-- LOG_TOP -->` 바로 아래)에 최신순(`Top-Down`)으로 쌓입니다.
   - 날짜별 1회용 낱개 파일(`YYYY-MM-DD_*.md`) 생성은 `obsidian-guard.py` 훅으로 차단됩니다.
4. **단건 압축 & 3요소 (`변경 / 원인·함정(Gotcha) / 검증`)**:
   - 단건 상한: **URL·위키링크 제외 순수 1,200자 / 18줄** (권장 `4~8줄`).
   - 다음 세션이 한눈에 파악할 수 있도록 ① 변경 내용 ② 원인·함정(Gotcha, 재발 방지 1줄) ③ 검증 결과를 남깁니다.
5. **무손실 자동 회전 (`Auto-Rotate`) & 현행 순수성**:
   - `obsidian-log-append`는 활성 마스터가 **`LOG_TOP` 아래 8건** 또는 **`18KB`**를 넘기면, 가장 오래된 맨 아래 회차부터 자동으로 `작업-로그/아카이브/<프로젝트>_이전기록.md` 최상단으로 무손실 이관합니다.
   - 정면 상충·오류 회차는 `--demote "키워드"`로 즉시 아카이브로 밀어냅니다.
   - 상단 `## 📌 현재 유효 상태` 블록은 `--state-add '...'`로 해당 항목 1줄만 부분 교체(타 항목 보존)합니다.

---

## 2. Windows + WSL2 연결 방법

Windows 쪽 Obsidian 앱에서 쓰는 볼트 폴더(예: `C:\Users\사용자명\Documents\ObsidianVault`)를 WSL2에서 그대로 경로 지정해 연결할 수 있습니다.

```bash
# WSL2에서 Windows 볼트 연결 + 킷 설치
./obsidian-kit/scripts/install-obsidian-kit.sh "/mnt/c/Users/<Windows계정>/Documents/ObsidianVault"

# ~/.bashrc (또는 ~/.zshrc)에 영구 등록
export PATH="$HOME/.local/bin:$PATH"
export OBSIDIAN_VAULT_DIR="/mnt/c/Users/<Windows계정>/Documents/ObsidianVault"
```

---

## 3. 에이전트 전역 규칙 프롬프트 (복붙용)

아래 블록을 `AGENTS.md`, `CLAUDE.md`, `GEMINI.md` 또는 전역 규칙 파일에 그대로 붙여 넣으세요.

```markdown
## Obsidian 작업 로그 & 문서 위생 규칙 (v3.11+)

- **작업 완료 보고 전 선제 저장**: 실제 코드·설정·인프라·문서 작업을 수행했다면 최종 보고 직전에 Obsidian 볼트(`$OBSIDIAN_VAULT_DIR`)에 먼저 기록한다. (하위 서브에이전트/워커는 볼트에 직접 쓰지 않고 메인 에이전트만 취합해 1회 기록)
- **이어받기 & 최상단 삽입**: 먼저 `작업-로그/00_작업로그_종합_인덱스.md`에서 `-m <키워드>`를 확인하고 해당 프로젝트 마스터의 `## 📌 현재 유효 상태`를 이어받는다.
- **표준 기록 CLI 사용**: 직접 파일을 편집하지 않고 `obsidian-log-append`로 `LOG_TOP` 바로 아래에 `변경 / 원인·함정(Gotcha) / 검증` 3요소(권장 4~8줄, URL 제외 순수 1,200자/18줄 상한)를 삽입한다.
  - 상태 1개 항목만 바꿀 때는 반드시 `--state-add '- **항목**: 값'`(작은따옴표 권장)을 사용해 다른 항목을 보존한다. (`--state`는 블록 전체 치환)
  - 8건 또는 18KB 초과 시 오래된 회차는 자동으로 `작업-로그/아카이브/<프로젝트>_이전기록.md`로 이관되며, 상충 회차는 `--demote "<고유제목키워드>"`로 즉시 이관한다.
- **고아 노드 & 날짜 낱개 파일 금지**: `YYYY-MM-DD_*.md` 낱개 파일을 생성하지 말고, 신규 노트는 반드시 인덱스/상위 노트에 `[[위키링크]]`로 연결한다. 완료 전 `vault-auditor`로 `100% HEALTHY`를 확인한다.
```

---

## 4. 자주 쓰는 명령어 치트시트

```bash
# 1) 일반 작업 로그 추가 + 유효 상태 1줄만 안전 갱신
obsidian-log-append -m 샘플 -t "API 타임아웃 수정" --host "$(hostname -s)" --account "claude" \
  --state-add '- **API 서버**: `port 8795` 정상 · 타임아웃 30s 적용' \
  -b $'- 변경: 백엔드 timeout 상수 10s -> 30s 상향\n- 원인·함정(Gotcha): WSL2 첫 요청 시 DNS 해석 지연으로 10s 초과 발생\n- 검증: pytest 전체 통과 + 실서버 200 OK 확인'

# 2) 잘못되거나 폐기된 이전 회차를 즉시 _이전기록.md로 밀어내기
obsidian-log-append -m 샘플 -t "v2 구조 전환 완료" --host "$(hostname -s)" --account "agy" \
  --demote "v1 임시" \
  -b $'- 변경: v2 구조 확정 및 v1 임시 로그 아카이브 이관\n- 원인·함정(Gotcha): 이전 회차와 상충되는 상태 혼선 방지\n- 검증: vault-auditor 100% HEALTHY'

# 3) 볼트 전체 위생 감사 (읽기 전용)
vault-auditor --vault "$OBSIDIAN_VAULT_DIR"
```
