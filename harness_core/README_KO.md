# HARNESS 중앙 관제 엔진 (H01) v0.7

하네스 운영 규칙을 코드로 지키게 하는 중앙 관제 엔진입니다. 업무(task)의 상태, 증거, 승인, 릴리스 조건을 한 곳에서 관리합니다.

- Python 3.10 이상, 표준 라이브러리만 사용 (설치할 것 없음)
- 네트워크 호출 없음, 외부 API·비용 없음
- 데이터는 SQLite 파일 하나 (기본 `local/harness.sqlite3`, 저장소에 올라가지 않음)

## 엔진이 막아 주는 것

| 규칙 | 엔진 동작 |
|---|---|
| 증거 없이 완료 보고 금지 | 상태는 정해진 순서로만 이동. 다음 단계에 필요한 증거가 없으면 거부 |
| 독립 검수 | `VERIFIED`는 실행한 사람과 **다른 사람**의 통과 검수가 있어야 가능 |
| 원본·이력 보존 | 증거와 승인은 추가만 가능. 정정은 새 기록이 옛 기록을 대체(`supersedes`) |
| 위조 탐지 | 모든 변경을 해시 사슬 기록에 남기고, `audit`가 기록을 재생해 표와 대조 |
| 정책 | 유료 호출·외부 발행·네이버 등은 기본 차단. 소유자 승인으로만 해제. 자격 증명 수집은 승인해도 불가 |
| 중복 금지 | 같은 작업 키, 같은 실행 ID 거부. 다른 작업과 결과물이 같으면 G5 실패 |
| 파일 보호 | 증거 파일은 해시만 기록하고 내용은 복사하지 않음 |
| 스냅샷 무결성 | manifest 해시가 하나라도 틀리면 아무것도 불러오지 않음 |

## 상태 단계

```
PREPARED ──합성 시험(exit 0)──▶ TESTED_SYNTHETIC ──▶ INSTALLED_REPORTED ──▶ EXECUTED ──독립 검수──▶ VERIFIED
                                         └──────────── 실제 실행 증거 ───────────▶┘
어느 단계에서든 ▶ BLOCKED / UNKNOWN (사유 필수)
```

| 이동 대상 | 필요한 증거 |
|---|---|
| `TESTED_SYNTHETIC` | `synthetic` 증거, exit 0 |
| `INSTALLED_REPORTED` | `report` 증거 |
| `EXECUTED` | `live` 증거 (실행 ID, 종료 코드) |
| `VERIFIED` | exit 0인 `live` 증거 + 그 실행 **이후**에 기록된, 실행자가 아닌 사람의 `review` 통과 |
| `PREPARED`·`BLOCKED`·`UNKNOWN` | 사유(`--reason`) |

## 릴리스 조건 7개 (`gates`)

| ID | 조건 | 엔진 판정 기준 |
|---|---|---|
| G1 | 같은 실행의 입력·실행·출력·종료 코드 | `live` 증거에 실행 ID, 입력 해시, 출력 해시, exit 0 |
| G2 | 독립 검수 | 마지막 실행 이후, 실행자와 다른 사람의 `review` 통과 |
| G3 | 실제 경로와 manifest 해시 | `live` 증거에 `--route`, `--manifest-sha256` |
| G4 | 승인 계정·추가 비용 0 | `--cost-usd 0` 그리고 `account` 승인 |
| G5 | 중복 없음 | 다른 작업에 같은 결과물 해시가 없음 |
| G6 | 백업·롤백 | `rollback` 증거 |
| G7 | 소유자 승인 | 역할 `owner`의 `release` 승인 |

`release_ready`는 상태가 `VERIFIED`이고 7개가 모두 통과할 때만 `true`입니다.

## 사용법 (PowerShell 예시)

저장소 폴더에서 실행합니다. `--actor`는 누가 한 일인지 기록합니다.

```powershell
# 1. 실제 스냅샷 불러오기 (manifest 검증 후, lane 22개는 UNKNOWN으로 등록)
python -m harness_core import-snapshot "HARNESS_MASTER_SNAPSHOT_20261216.zip" --with-lanes
python -m harness_core status

# (실제 데이터 없이 시험할 때)
python -m harness_core --db local\demo.sqlite3 import-registry examples\registry.example.json

# 2. 업무 등록과 진행 (--assignee: USER, MASTER, GPT, DOT, PICKLE 등. docs/HARNESS_ROLES_KO.md 참고)
python -m harness_core import-tasks local\tasks.json          # 여러 업무 한 번에 (이미 있는 키는 건너뜀)
python -m harness_core task list --assignee DOT
python -m harness_core task group-lanes                        # lane을 같은 이름끼리 묶음 (lane:central-* -> central)
python -m harness_core task list --group central
python -m harness_core task group 30 31 --to commerce          # 직접 묶기 (--clear 로 해제)
python -m harness_core task assign 1 2 3 --to GPT              # 여러 개 한 번에 배정 (하나라도 없는 번호면 아무것도 안 바뀜)
python -m harness_core task add --unit H01 --key example-1 --title "예시 업무 1" --assignee MASTER   # 출력된 task 번호를 아래에 사용
python -m harness_core --actor dot evidence --task 23 --kind synthetic --exit-code 0 --note "unittest 12/12"
python -m harness_core --actor dot move --task 23 --to TESTED_SYNTHETIC
python -m harness_core --actor dot evidence --task 23 --kind live --run-id RUN-20261217-01 --exit-code 0 `
    --input data\fixture.json --output out\result.json --route local-offline --manifest-sha256 <해시> --cost-usd 0
python -m harness_core --actor dot move --task 23 --to EXECUTED
python -m harness_core --actor reviewer evidence --task 23 --kind review --verdict pass
python -m harness_core --actor reviewer move --task 23 --to VERIFIED

# 3. 릴리스 판단
python -m harness_core gates --task 23
python -m harness_core --actor owner approve --task 23 --scope release --role owner

# 4. 정책 확인, 감사
python -m harness_core check-action --task 23 --tags paid,publish   # 막히면 종료 코드 1
python -m harness_core audit                                         # 읽기 전용으로 엽니다
python -m harness_core audit --expect-head 지난보고의head해시           # 최근 기록이 잘려 나갔는지까지 확인

# 5. 전체 관제판 (HTML 파일 하나, 브라우저로 열기)
python -m harness_core dashboard --out local\dashboard.html

# 6. 성장 지표 장부
python -m harness_core import-metrics examples\metrics.example.json           # 지표 정의 (이미 있는 사업:키는 건너뜀)
python -m harness_core observe --metric U01:followers --basis actual --date 2026-12-07 --value 130 `
    --source "인스타 인사이트" --evidence 증거\캡처.png                          # 결과는 출처와 증거 필요
python -m harness_core observe --metric U02:revenue_krw --basis reported --date 2026-12-31 --from 2026-12-01 `
    --unknown --note "정산 내역 확인 불가"                                       # 모르는 값은 null + 사유
python -m harness_core ledger --unit U01

# 7. AI 사이 자료 묶음 (DB를 건드리지 않음)
python -m harness_core make-manifest 묶음폴더 --note "무엇을 왜"    # 보내는 쪽: manifest.json 생성
python -m harness_core verify-packet 묶음폴더또는.zip               # 받는 쪽: 해시 대조 + 비밀 형태 검사
```

### 성장 지표 장부 (`import-metrics`, `observe`, `ledger`)

값마다 **근거 수준(basis)**을 붙이고, 성장은 결과로만 계산합니다.

| basis | 뜻 | 조건 |
|---|---|---|
| `estimate` 예상 | 예측·목표 | 성장 계산에 쓰지 않음 |
| `reported` 보고 | 기록은 있으나 증거 없음 | 성장 계산에 쓰지 않음. 모르는 값은 null + 사유 |
| `actual` 실측 | 실제로 잰 값 | 출처 + 증거 파일(해시) 또는 실행 ID 필수 |
| `settled` 정산 | 실제로 들어오거나 나간 돈 | 돈 지표만, 출처 + 증거 필수 |

- 지표 정의: 사업, 키, 이름, 단위(원·건·명), 종류(`count`·`money`·`ratio`), 좋은 방향(`up`·`down`), 집계(`snapshot` 시점 값·`flow` 기간 합계).
- 같은 지표·같은 기간·같은 basis 값은 한 번만 넣을 수 있습니다. 고칠 때는 `--supersedes 번호`로 새 기록을 넣습니다(옛 기록은 남음).
- `ledger`는 지표마다 최신 결과, 직전 결과 대비 변화(개선·악화), 최근 12개 추이, 따로 둔 보고·예상 값을 보여 줍니다.
- **추가 지출 0원 원칙**: 돈 지표 중 낮을수록 좋은 것(지출·환불)에 0원 넘는 실측·정산·보고 기록이 있으면 `spend_check`와 관제판이 경고합니다.
- 지표와 기록도 해시 사슬과 `audit` 재생 대상입니다.

### 자료 묶음 (`make-manifest`, `verify-packet`)

- 형식은 스냅샷과 같습니다: `manifest.json`의 `files`에 파일마다 `sha256`, `bytes`.
- `verify-packet`은 해시가 다르거나 목록에 없는 파일이 있으면 실패(종료 코드 1)합니다. 비밀번호·키·토큰처럼 보이는 문자열이 있어도 실패하며, 어느 파일의 어떤 형태인지만 알려 주고 값은 출력하지 않습니다.
- 받은 파일은 실행하지 않습니다. 묶음 안의 ZIP은 내용까지 검사하지 않고 목록으로 알려 줍니다.
- 폴더 안의 심볼릭 링크와 `__pycache__`는 검사할 수 없으므로 `skipped_not_checked`로 알려 주고 실패 처리합니다. `make-manifest`도 이것들이 있으면 거부합니다.

### 전체 관제판 (`dashboard`)

- DB를 **읽기 전용**으로 열어 HTML 파일 하나를 만듭니다. DB는 바이트 하나도 바뀌지 않습니다.
- 담는 것: 검증 완료 비율, 상태별·담당별 막대, lane 묶음, 사업별 상태표, 전체 할 일 목록(정렬), 정책·릴리스 조건, 감사 결과, 최근 기록 20건.
- 필터(사업·담당·묶음·상태·검색)가 아래 모든 숫자와 차트에 함께 적용됩니다. 차트마다 "표로 보기"가 있습니다.
- 인터넷에서 아무것도 불러오지 않습니다(Content-Security-Policy로 차단). 할 일 이름 등은 글자로만 넣어 HTML로 해석되지 않습니다.
- 밝은 화면·어두운 화면을 모두 지원합니다(오른쪽 위 버튼).
- **기록을 보여줄 뿐 실제 시스템을 점검하지 않습니다.** 실제 데이터가 들어가므로 만든 파일은 비공개 저장소에만 두세요.

DB 위치는 `--db` 또는 환경 변수 `HARNESS_DB`로 바꿀 수 있습니다. `init`·`import-registry`·`import-snapshot` 외의 명령은 DB 파일이 없으면 새로 만들지 않고 오류로 끝납니다(경로 오타 방지). 실제 운영 DB는 비공개 저장소 `Kim-data`의 `db/harness.sqlite3`입니다.

## 테스트

```powershell
python -m unittest discover -s tests -v
```

64개 테스트는 모두 가짜 데이터만 씁니다. 위조 탐지(기록·표·정책 변조), 스냅샷 변조 거부, ZIP·이중 폴더 불러오기, 묶음·일괄 배정, 관제판의 읽기 전용·HTML 깨짐 방지, 자료 묶음 검증, 성장 지표 장부 규칙, 동시 쓰기 잠금, 중간 실패 시 전부 되돌리기를 포함합니다.

## 안전 장치 요약 (v0.7)

- **정책은 닫힌 쪽으로 판정합니다.** 엔진이 모르는 태그(오타, 대소문자 다름)가 있으면 허용하지 않습니다. `credential`은 가져온 정책이 꺼 두어도 항상 거부합니다. `check-action`은 거부되면 종료 코드 1입니다.
- **쓰기는 한 번에 하나씩입니다.** 모든 변경은 시작할 때 DB 쓰기 잠금을 잡고, 확인부터 기록까지 같은 거래 안에서 합니다. 두 AI가 동시에 써도 해시 사슬이 갈라지지 않고, 도중에 실패하면 전부 되돌립니다.
- **잘못된 형식은 기록 전에 거절합니다.** 글자 자리에 숫자, 비용에 NaN·음수, 같은 번호 두 번 같은 입력은 감사가 영구히 깨지기 전에 막습니다.
- **검수는 마지막 실행 뒤여야 합니다.** 검수 뒤에 다시 실행했다면 새 검수가 있어야 `VERIFIED`·G2가 통과합니다.
- **기록 꼬리 삭제는 `--expect-head`로 잡습니다.** 최신 기록을 행과 함께 지우면 남은 사슬은 여전히 맞아 보입니다. 보고서나 비공개 저장소에 남긴 head 해시를 넣으면 그 기록이 아직 있는지 확인합니다.

## 한계

- **기록 도구입니다.** 이 엔진은 일을 직접 실행하지 않습니다. 실행 결과를 증거로 받아 규칙대로 상태를 관리합니다.
- **신원 확인이 없습니다.** `--actor`와 `--role`은 입력한 값을 그대로 믿습니다. 독립 검수와 소유자 승인의 진짜 여부는 운영 절차로 보장해야 합니다.
- **DB 파일 전체 삭제·교체는 막지 못합니다.** 감사 기능은 DB 안의 변조만 잡습니다. 백업 보관과 `--expect-head` 대조가 필요합니다. 해시에 비밀 키가 없으므로, DB 전체를 다시 계산해 바꾸는 경우는 외부에 남긴 head 해시로만 잡을 수 있습니다.
- **AI 연동, 자동화 일정, PC 노드 연결은 아직 없습니다.**
