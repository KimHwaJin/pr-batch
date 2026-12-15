# 05. SDD: pr-batch 소프트웨어 설계서

| 항목 | 값 |
|---|---|
| 대상 | pr-batch 서비스 (`KimHwaJin/pr-batch`) |
| 기준 | `main` `f531b2f` (2026-12-15), 스키마 `0005_audit_client` |
| 관련 문서 | [01 소스코드 설명서](01-소스코드-설명서.md), [02 DB 설계서](02-DB-설계서.md), [03 운영자 가이드](03-운영자-가이드.md), [04 유지보수 가이드](04-유지보수-가이드.md), [06 ADR](06-ADR-아키텍처-결정-기록.md) |

파일 경로는 모두 저장소 루트 기준 전체 경로다(이름만 있는 `config.yml` 등은 루트 파일).

이 문서는 "무엇을, 왜 이런 구조로 만들었나"를 한곳에 모은 설계서다. 파일 단위 설명은 01, 테이블 단위는 02, 결정의 근거와 대안은 06에 있고 여기서는 겹치지 않게 연결만 한다.

목차

- [1. 개요](#1-개요)
- [2. 시스템 맥락](#2-시스템-맥락)
- [3. 요구사항과 제약](#3-요구사항과-제약)
- [4. 아키텍처 뷰](#4-아키텍처-뷰)
- [5. 동적 설계](#5-동적-설계)
- [6. 인터페이스 설계](#6-인터페이스-설계)
- [7. 품질 속성](#7-품질-속성)
- [8. 가정과 한계](#8-가정과-한계)
- [9. 추적표](#9-추적표)

## 1. 개요

### 1.1 목적

pr-batch는 사용자가 올린 Jupyter 노트북을 정해진 일정이나 수동 요청에 따라 Executor에서 실행하고, 무엇을 언제 어떤 설정으로 돌렸는지를 남기는 서비스다. 노트북을 직접 실행하지 않는다. 예약 회차를 빠짐없이 한 번씩 판단하고, 실행을 Executor에 맡기고, 끝까지 따라가 결과 참조를 기록하는 것이 책임이다.

### 1.2 범위

| 포함 | 제외 |
|---|---|
| 노트북 업로드, 검증, 버전 관리 | 노트북 실행, 커널 관리(Executor 책임) |
| 배치 등록과 설정 이력, 활성화 | 사용자 로그인(호출 서비스가 넘긴 `X-User-Id`를 신뢰) |
| 예약(한 번, 간격, 달력, CRON), 놓친 회차와 겹침 처리 | 공휴일 달력, 외부 이벤트 트리거, 배치 사이의 의존 관계 |
| 실행 접수, 취소, 상태 추적, 이력 | 실패한 노트북의 자동 재실행 |
| 결과 참조(Step 결과, Artifact 목록) 보관 | 결과 파일 전달(호출자가 Executor에서 받는다), 결과 리포트(pr-agentic-service) |
| 사용자·tenant 단위 일괄 비활성 | 알림, 전용 화면, 메트릭 |

### 1.3 용어

| 용어 | 뜻 |
|---|---|
| 스크립트(Script) | 사용자가 올린 노트북 하나. 버전을 여러 개 가진다 |
| 버전(ScriptVersion) | 올린 원본 하나. 바뀌지 않는다 |
| 배치(Batch) | "이 버전을 이 커널, 일정, 정책으로 돌린다"는 등록 |
| 설정(BatchConfig) | 배치 설정의 불변 이력 한 벌 |
| Run | 실행 한 건. Executor의 Execution 하나에 대응한다 |
| Step | 코드 셀 하나의 실행 |
| 회차(occurrence) | 일정이 가리키는 시각 하나 |
| 겹침(overlap) | 앞선 실행이 끝나기 전에 다음 실행이 도래한 것 |
| 놓친 회차(misfire) | 유예 시간보다 늦게 발견한 회차 |
| Task | Executor를 부르는 작업 한 건. 내부 전용 |
| 임대(lease) | Task 소유권. 토큰과 만료 시각 |

## 2. 시스템 맥락

```mermaid
flowchart LR
  U["분석 시스템 prj_re 사용자"] --> A[pr-agentic-service]
  A -- "REST: API 키 + X-User-Id" --> B["pr-batch Pod 1~2개"]
  B -- "상태, 조율" --> DB[(PostgreSQL 스키마 batch)]
  B -- "노트북 원본, 셀 파일 쓰기" --> PV[(공유 PV STORAGE_ROOT)]
  B -- "REST: 제출, 조회, 결과, 취소" --> E[Executor]
  E -- "셀 파일 읽기" --> PV
  E -- "실행 이벤트" --> A
```

| 외부 요소 | 관계 | 계약 |
|---|---|---|
| pr-agentic-service | 주 호출자. 사용자를 대신해 등록, 조회, 실행을 요청한다. relay와 admin 권한 | `docs/api/`, `docs/client-auth.md` |
| Executor | 실행을 맡긴다. pr-batch가 호출하고 상태를 조회한다 | Executor 저장소의 `dev_docs/executor-api.md`. pr-batch가 읽는 필드는 `src/app/integrations/executor/contracts.py` |
| PostgreSQL | 유일한 상태 원본이자 Pod 간 조율 수단 | 02 문서 |
| 공유 PV | pr-batch가 쓴 셀 파일을 Executor가 같은 상대경로로 읽는다 | 02 문서 [6장](02-DB-설계서.md#6-공유-스토리지-구조) |

Executor 저장소의 문서와 설정에서는 pr-agentic-service를 `gaia-api-service`, pr-batch를 `batch`라고 부른다. 같은 서비스다. 이 저장소의 설정(`AUTH_CLIENTS`)은 아직 `pr-agentic-service`를 쓴다.

## 3. 요구사항과 제약

요구사항의 원본은 `docs/requirements.md`(2026-10-12 인터뷰)다.

### 3.1 기능 요구사항

| ID | 요구 | 설계 요소 |
|---|---|---|
| F-1 | `.ipynb`를 올려 등록하고, 원본을 버전별로 보존한다 | `src/app/services/script_service.py`, `src/app/storage/script_storage.py` |
| F-2 | 배치 하나는 노트북 하나를 지정한 커널로 돌린다 | `src/app/services/batch_service.py`, `src/app/services/runtime_catalog.py` |
| F-3 | 한 번, 간격, 일·주·월 반복, CRON 일정과 시작·종료 기간 | `src/app/schemas/schedule.py`, `src/app/domain/schedule_clock.py` |
| F-4 | 등록은 꺼진 상태로, 사용자가 켜야 예약이 돈다. 수동 실행은 꺼진 상태에서도 된다 | `set_enabled`, `RunService.create` |
| F-5 | 겹침을 건너뛰기, 대기, 병렬, 교체 중에서 고른다. 코드 실행이 끝나면 겹침이 아니다 | `admit_run`, `promote_waiting` |
| F-6 | 놓친 회차를 생략, 최근 1회, 제한된 보충 중에서 고른다 | `Scheduler.admit_due` |
| F-7 | 실행마다 ID를 발급하고 접수 당시 버전과 설정을 남긴다 | `batch_runs.snapshot`, `batch_configs` |
| F-8 | 실행을 취소할 수 있다 | `RunService.cancel`, `CancelExecution` |
| F-9 | 실행하지 않은 회차와 그 이유를 볼 수 있다 | `skipped_windows`, `batch_runs.skip_reason` |
| F-10 | 사용자나 tenant가 비활성되면 배치를 모두 멈춘다 | `disable_by_owner`, `disable_by_tenant` |
| F-11 | 원본, 버전, 이력을 자동으로 지우지 않는다 | soft delete, `src/app/runtime/retention.py`의 대상 제한 |
| F-12 | 같은 요청을 다시 보내도 한 번만 처리한다 | `src/app/services/idempotency.py` |

F-8, F-9, F-10, F-12는 인터뷰 문서에 없고 구현하면서 더한 것이다. 인터뷰의 리포트 관련 요구는 pr-agentic-service로 옮겼다([ADR-014](06-ADR-아키텍처-결정-기록.md#adr-014)).

### 3.2 비기능 요구사항과 제약

| ID | 요구·제약 | 설계 대응 |
|---|---|---|
| N-1 | **저장소 하나에 Deployment 하나, Pod에 컨테이너 하나.** 사이드카, init container 불가 | 한 프로세스에 API와 백그라운드 런타임([ADR-001](06-ADR-아키텍처-결정-기록.md#adr-001)), 기동 시 마이그레이션([ADR-006](06-ADR-아키텍처-결정-기록.md#adr-006)) |
| N-2 | **CPU 기반 HPA 강제.** Pod 수가 예고 없이 바뀐다 | 모든 Pod가 같은 일을 하고 DB로만 조율한다([ADR-002](06-ADR-아키텍처-결정-기록.md#adr-002)) |
| N-3 | ConfigMap과 Secret이 없다 | 설정을 이미지에 넣고 호출자 키는 해시만 둔다([ADR-010](06-ADR-아키텍처-결정-기록.md#adr-010)) |
| N-4 | Pod가 죽어도 회차나 실행이 빠지거나 중복되면 안 된다 | 행 잠금, 유니크 제약, outbox, 임대, 멱등 키([ADR-003](06-ADR-아키텍처-결정-기록.md#adr-003)) |
| N-5 | DB 연결이 넉넉하지 않다 | Pod당 최대 7, 원격 호출 중 연결 미보유([ADR-012](06-ADR-아키텍처-결정-기록.md#adr-012)) |
| N-6 | Executor가 멈춰도 pr-batch의 등록과 조회는 돼야 한다 | 접수는 DB에만 쓰고 호출은 백그라운드로, readiness에서 Executor 제외 |
| N-7 | 초기 사용자 100~200명. 배치 수와 실행량은 정해지지 않음 | Pod 1개 기본, 최대 2개 |
| N-8 | 공유 환경에서 API 문서 화면을 열지 않는다 | `DOCS_ENABLED` 기본 false |
| N-9 | 사내 로거(HCP)는 메시지만 출력한다 | 값을 메시지 안에 `key=value`로 남긴다 |

## 4. 아키텍처 뷰

### 4.1 논리 뷰

계층별 책임과 규칙은 [01 문서 2장](01-소스코드-설명서.md#2-계층-구조와-의존-규칙)에 있다.

| 구성요소 | 책임 | 위치 |
|---|---|---|
| API | 인증, 입력 검증, 서비스 호출 | `src/app/api/`, `src/app/core/security.py` |
| 자원 서비스 | 스크립트와 배치의 규칙과 트랜잭션 | `src/app/services/script_service.py`, `src/app/services/batch_service.py` |
| 실행 접수 | 겹침 판단, Run 생성, 대기 승격, 취소 | `src/app/services/run_service.py` |
| 스케줄러 | 도래한 회차를 접수로 바꾼다 | `src/app/runtime/scheduler.py` |
| Task 처리기 | Executor 호출과 결과 반영, 재시도와 포기 | `src/app/runtime/dispatcher.py`, `src/app/tasks/` |
| Executor 클라이언트 | HTTP 호출, 응답 계약 확인, 거절 분류 | `src/app/integrations/executor/` |
| 파일 저장소 | 공유 PV의 원본과 셀 파일 | `src/app/storage/script_storage.py` |

### 4.2 프로세스(동시성) 뷰

Pod 하나 = 컨테이너 하나 = 프로세스 하나다.

| 실행 주체 | 개수 | 하는 일 |
|---|---|---|
| 이벤트 루프 | 1 | HTTP 입출력, `/healthz`, `/readyz` |
| 요청 스레드 | FastAPI 스레드 풀 | 동기 라우트와 DB 작업 |
| `/readyz` 전용 스레드 | 1 | DB 확인. 요청 스레드나 풀이 가득 차도 답한다 |
| `scheduler` 스레드 | 1 | 예약 접수 |
| `tasks-N` 스레드 | `TASK_CONCURRENCY`(2) | Executor 호출 |
| `retention` 스레드 | 1 | 만료 행 정리 |

Pod 사이에는 통신이 없다.

| 조율 대상 | 수단 |
|---|---|
| 같은 회차를 두 번 접수하지 않기 | 배치 행 `SKIP LOCKED` + `uq_run_occurrence` |
| 같은 Task를 둘이 처리하지 않기 | Task 행 `SKIP LOCKED` + 임대 |
| 늦게 온 결과 막기 | 임대 토큰과 만료 시각 확인 |
| 동시 실행 한도 지키기 | 배치 행 잠금 안에서 세고 만든다 |
| Executor 실행 중복 막기 | Run마다 고정된 멱등 키 |
| 마이그레이션 한 번만 | PostgreSQL advisory lock |

### 4.3 배포 뷰

```mermaid
flowchart TB
  subgraph k8s["사내 SaaS k8s"]
    S["Service pr-batch :8000"]
    subgraph D["Deployment pr-batch, HPA 1~2 (CPU 70%)"]
      P1["Pod: 컨테이너 1개<br/>requests 500m, 256Mi<br/>limits 1500m, 512Mi"]
      P2["Pod (부하 때)"]
    end
    EX["Service executor :8000"]
  end
  S --> P1
  S --> P2
  P1 --> PG[(PostgreSQL)]
  P2 --> PG
  P1 --> PVC[("공유 PVC RWX, /mnt/data")]
  P2 --> PVC
  P1 --> EX
  P2 --> EX
```

- UID·GID 1000, 읽기 전용 루트 파일시스템, capability 모두 제거. `/tmp`만 emptyDir.
- 롤링 배포 `maxSurge` 1, `maxUnavailable` 0. `terminationGracePeriodSeconds` 60 = `preStop` 5초 + 루프 종료 최대 40초 + 여유.
- startup probe `/readyz` 5초 × 60회, readiness `/readyz` 10초 × 3회, liveness `/healthz` 20초 × 3회. 제한 시간은 모두 3초.
- 매니페스트는 `deploy/k8s/`에 있다. 플랫폼에 맞게 바꾸는 값은 04 문서 [4.2절](04-유지보수-가이드.md#42-배포-전-확인).

### 4.4 데이터 뷰

| 저장소 | 담는 것 | 쓰는 쪽 | 원칙 |
|---|---|---|---|
| PostgreSQL 스키마 `batch` | 스크립트, 배치, 설정 이력, Run, Task, 멱등성 기록 | pr-batch만 | 유일한 상태 원본. 이력은 지우지 않는다 |
| 공유 PV `batch/inputs/` | 노트북 원본, 코드 셀 파일 | pr-batch 쓰기, Executor 읽기 | 버전마다 새 폴더. 쓴 뒤 바꾸지 않는다 |
| 공유 PV의 Executor 영역, Jupyter 저장소 | Step 출력, 결과 노트북, Artifact | Executor와 Jupyter | pr-batch는 참조만 DB에 둔다 |

ERD와 테이블 정의는 [02 문서](02-DB-설계서.md).

## 5. 동적 설계

### 5.1 Run 상태 기계

다이어그램은 [02 문서 2.3](02-DB-설계서.md#23-상태와-전이)에 있다.

| 현재 | 다음 | 계기 |
|---|---|---|
| (생성) | `QUEUED` / `WAITING` / `SKIPPED` | 자리 있음 / 한도 참 / 겹침 정책 `SKIP`, 대기열 가득 참 |
| `WAITING` | `QUEUED` / `CANCELLED` / `SKIPPED` | 앞선 실행이 자리를 비움 / 취소, 교체 / 일괄 비활성 |
| `QUEUED` | `RUNNING` / `CANCELLED` / `FAILED` | Executor 접수 / 제출 전 취소 / 거절, 포기 |
| `RUNNING` | `COLLECTING` / `FAILED` | Executor 종료 확인 / 포기 |
| `COLLECTING` | `COMPLETED` / `FAILED` / `CANCELLED` | Executor 종료 상태에 따름. 포기도 `FAILED` |

### 5.2 주요 시나리오

| 시나리오 | 흐름 | 상세 |
|---|---|---|
| 업로드 | 슬롯 → 검증 → 파일 쓰기 → DB 커밋. 커밋이 안 되면 파일 삭제 | 01 문서 4.1 |
| 예약 접수 | 도래한 배치 잠금 → misfire → 겹침 → Run과 Task 생성 → 다음 회차 | 01 문서 4.2 |
| 실행 | 제출 → 조회 반복 → 자리 반납 → 결과 수집 | 01 문서 4.3 |
| 취소 | 상태에 따라 즉시 또는 Executor 종료 확인 뒤 | 01 문서 4.4 |
| Pod 강제 종료 | 임대 90초 만료 → 다른 루프가 같은 멱등 키로 이어서 처리 | 01 문서 5.2 |
| Executor 장애 | backoff 재시도 → 24시간 넘으면 포기하고 자리 반납 | 01 문서 5.3 |
| 서비스 중단 뒤 복구 | 유예 안이면 정상 접수, 넘었으면 misfire 정책 | 03 문서 3장 |
| 롤링 배포 | 새 Pod가 마이그레이션 → ready → 옛 Pod 종료 | 04 문서 4.3 |

## 6. 인터페이스 설계

### 6.1 제공 API

REST `/api/v1`, 24개. 목록과 헤더 규칙은 [01 문서 6장](01-소스코드-설명서.md#6-http-api), 필드 명세는 `docs/api/`.

| 설계 규칙 | 내용 |
|---|---|
| 신원 | 호출 서비스는 `X-Api-Key`, 사용자는 `X-User-Id`. 자원은 tenant + 사용자 소유 |
| 멱등 | 쓰기는 `Idempotency-Key` 필수(일괄 비활성 제외). 첫 응답을 7일 동안 재생한다 |
| 동시 수정 | 수정, 삭제, 활성화, 비활성화는 `If-Match`로 `revision` 확인 |
| 비동기 | 실행 접수와 취소는 202. 결과는 조회로 확인한다 |
| 오류 | `{"error": {"code", "message", "details"}}`. 호출자는 `code`로 분기한다 |
| 목록 | 커서 방식, 최신순 |

### 6.2 사용하는 API (Executor)

| 호출 | 쓰임 | 멱등 키(본문) |
|---|---|---|
| `POST /api/v1/executions` | 제출. `operation_mode` `SINGLE`, trigger `BATCH`, 셀마다 PATH 소스와 sha256 | `batch-run:<run_id>:submit` |
| `GET /api/v1/executions/{execution_id}` | 상태 조회 | |
| `GET /api/v1/executions/{execution_id}/result` | 결과 참조 수집 | |
| `POST /api/v1/executions/{execution_id}/cancel` | 취소 | `batch-run:<run_id>:cancel`, 포기 뒤 `batch-run:<run_id>:abandon-cancel` |

모든 호출에 `X-Api-Key`(pr-batch의 키)와 Run에 고정된 `X-User-Id`, `X-Tenant-Id`, 있으면 `X-Project-Id`를 보낸다.

## 7. 품질 속성

| 속성 | 목표 | 수단 |
|---|---|---|
| 정확성 | 회차마다 접수는 한 번, Run마다 Executor 실행은 최대 하나 | 행 잠금, 유니크 제약, 고정 멱등 키 |
| 복구성 | Pod가 죽어도 사람 손 없이 이어진다 | DB에 저장된 Task와 임대 |
| 격리 | 배치 하나의 오류가 다른 배치를 막지 않는다 | 접수 실패 시 그 배치만 뒤로 미룸, Task별 backoff와 포기 |
| 재현성 | 과거 실행의 코드와 설정을 알 수 있다 | 불변 버전과 설정, Run의 `snapshot` |
| 자원 상한 | 메모리와 DB 연결이 부하에 따라 끝없이 늘지 않는다 | 업로드 크기와 동시 수 제한, 값 단위 노트북 해석, 풀 상한, DB 타임아웃 |
| 보안 | 키 원문을 저장하거나 로그에 남기지 않는다 | SHA-256 해시, 로그 가리기, 본문을 남기지 않는 감사 로그. 단, pr-batch가 쓰는 Executor 키와 DB 비밀번호는 설정 파일에 원문으로 들어간다 |
| 배포 안전성 | 롤링 배포와 이미지 롤백이 된다 | 하위 호환 마이그레이션, 모르는 리비전 허용 |

확인한 것:

- 자동 테스트 301개(기준 커밋에서 모두 통과, PostgreSQL 16과 17). 모델과 마이그레이션 일치(`alembic check`).
- 2026-10-13 로컬에서 인스턴스 3개로 확인: 같은 시각 예약 30건이 배치마다 한 번씩만 실행됨, 강제 종료한 인스턴스의 Task를 다른 인스턴스가 이어받음, 동시 기동 시 하나만 마이그레이션. 상세는 `docs/architecture.md` 12장. 그 뒤 바뀐 코드로 다시 돌린 기록은 없다.

## 8. 가정과 한계

가정:

- 호출 서비스가 사용자를 확인하고 정확한 `X-User-Id`와 `X-Tenant-Id`를 보낸다.
- pr-batch와 Executor가 같은 볼륨을 같은 루트로 본다.
- Executor는 같은 멱등 키의 제출에 같은 실행을 돌려준다.

한계:

- 실행 종료를 최대 60초와 처리 대기 시간만큼 늦게 안다. 이벤트 구독을 쓰지 않기 때문이다([ADR-005](06-ADR-아키텍처-결정-기록.md#adr-005)).
- 시간대는 `Asia/Seoul`만 지원한다.
- 노트북에 매개변수를 넘길 수 없고, 코드 셀은 100개까지다.
- 실패해도 자동으로 다시 돌리지 않는다.
- Executor와 24시간 넘게 통신하지 못해 포기한 Run은 Executor 쪽 실행이 남아 있을 수 있다.
- 그 밖에 열린 항목은 04 문서 [8장](04-유지보수-가이드.md#8-남은-일과-기술-부채).

## 9. 추적표

| 요구 | 설계 | 결정 | 확인하는 테스트 |
|---|---|---|---|
| F-1 | 01 문서 4.1, 02 문서 6장 | ADR-007, ADR-013 | `tests/test_registration.py`, `tests/test_validation.py`, `tests/test_upload_memory.py` |
| F-2 | 01 문서 8.6 | ADR-011 | `tests/test_registration.py` |
| F-3 | 01 문서 8.8 | | `tests/test_schedule_clock.py`, `tests/test_validation.py` |
| F-4, F-5 | 01 문서 4.2 | ADR-008 | `tests/test_runs.py`, `tests/test_scheduler.py` |
| F-6, F-9 | 01 문서 4.2, 02 문서 2.4 | ADR-008 | `tests/test_scheduler.py` |
| F-7 | 02 문서 2.5 | ADR-007 | `tests/test_runs.py` |
| F-8 | 01 문서 4.4 | ADR-004 | `tests/test_runs.py` |
| F-10 | 03 문서 6.1 | ADR-009 | `tests/test_runs.py` |
| F-11 | 02 문서 5장 | ADR-015 | `tests/test_deletion.py`, `tests/test_runs.py` |
| F-12 | 02 문서 2.6 | | `tests/test_registration.py`, `tests/test_runs.py` |
| N-1, N-2 | 4.2절, 4.3절 | ADR-001, ADR-002 | 로컬 다중 인스턴스 확인(7장) |
| N-3 | 04 문서 6장 | ADR-010 | `tests/test_config.py` |
| N-4 | 01 문서 5.2, 5.3 | ADR-003, ADR-004 | `tests/test_runs.py`, `tests/test_scheduler.py` |
| N-5 | 02 문서 3.5 | ADR-012 | |
| N-8 | | ADR-010 | `tests/test_validation.py` |
| N-9 | 01 문서 7장 | | `tests/test_logging_setup.py` |
