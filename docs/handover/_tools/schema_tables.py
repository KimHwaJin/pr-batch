"""02-DB-설계서.md 부록(테이블별 물리 정의)을 ORM 모델에서 만든다.

저장소 루트에서 실행하고, 출력으로 부록을 통째로 바꾼다.
    uv run python docs/handover/_tools/schema_tables.py > /tmp/schema.md
설명(DESC, COMMON)은 손으로 관리한다. 설명이 없는 컬럼이나 모델에서 사라진
컬럼의 설명이 있으면 실패하므로, 모델을 바꾸면 여기도 함께 고친다.
"""

import sys

from sqlalchemy import (
    CheckConstraint,
    ForeignKeyConstraint,
    UniqueConstraint,
)
from sqlalchemy.dialects import postgresql

from app.models import Base

COMMON = {
    "created_at": "생성 시각",
    "created_by": "만든 사용자(`X-User-Id`). 백그라운드 작업이면 NULL",
    "created_by_client": "만든 호출자 이름(`AUTH_CLIENTS`의 `name`). "
    "백그라운드 작업이면 NULL",
    "updated_at": "마지막 수정 시각",
    "updated_by": "마지막으로 고친 사용자. 백그라운드 작업과 "
    "일괄 비활성이면 NULL",
    "updated_by_client": "마지막으로 고친 호출자 이름. "
    "백그라운드 작업이면 NULL",
    "deleted_at": "삭제(soft delete) 시각. NULL이면 살아 있음",
    "deleted_by": "삭제한 사용자",
    "deleted_by_client": "삭제한 호출자 이름",
}

DESC = {
    "scripts": {
        "id": "스크립트 ID",
        "tenant_id": "소유 tenant. 생성 때 고정",
        "owner_id": "소유 사용자(소문자로 바꾼 `X-User-Id`). 생성 때 고정",
        "name": "표시 이름. 올릴 때 생략하면 파일 이름에서 확장자를 뺀 값",
        "type": "스크립트 종류. 현재 `NOTEBOOK`만. 생성 때 고정",
        "revision": "낙관적 잠금 번호(`If-Match`, `ETag`). 이름 변경, "
        "새 버전 추가, 삭제 때 +1",
        "latest_version_number": "가장 최근 버전 번호",
    },
    "script_versions": {
        "id": "버전 ID. 저장 경로에도 쓰인다",
        "script_id": "소속 스크립트",
        "version_number": "스크립트 안의 버전 번호(1부터)",
        "filename": "올린 파일의 이름(표시용). 저장 경로에는 쓰지 않는다",
        "original_path": "원본 파일 경로(`STORAGE_ROOT` 기준 상대경로)",
        "sha256": "원본 파일의 sha256",
        "code_hash": "실행할 코드 셀 source 목록(JSON)의 sha256",
        "size_bytes": "원본 파일 크기(바이트)",
        "cell_map": "Executor에 보낼 코드 셀 목록. "
        "`original_index`, `sequence`, `path`, `sha256`",
        "cell_list": "원본의 모든 셀 목록. `index`, `type`, `executed`, "
        "실행 셀이면 `sequence`",
    },
    "batches": {
        "id": "배치 ID",
        "tenant_id": "소유 tenant이자 실행을 제출할 Executor tenant. "
        "등록 때 고정",
        "owner_id": "소유 사용자(소문자로 바꾼 `X-User-Id`). 등록 때 고정",
        "name": "배치 이름",
        "enabled": "예약 활성 여부. 등록 직후에는 항상 false",
        "next_run_at": "다음 예약 시각. 꺼져 있거나 남은 회차가 없으면 NULL",
        "revision": "낙관적 잠금 번호(`If-Match`, `ETag`). "
        "사용자·관리자 변경 때 +1. 스케줄러는 올리지 않는다",
        "schedule_failures": "현재 `next_run_at` 회차의 예약 접수 실패 횟수",
        "schedule_retry_at": "예약 접수를 다시 시도할 시각. "
        "그때까지 스케줄러가 건너뛴다",
        "config_number": "현재 쓰는 `batch_configs.number`",
        "project_id": "등록 때의 `X-Project-Id`. 없으면 NULL. 등록 때 고정",
        "client": "배치를 등록한 호출자 이름",
        "disabled_reason": "꺼진 이유. `OWNER`, `USER_DEACTIVATED`, "
        "`TENANT_REVOKED`. 켜져 있거나, 켠 적이 없거나, 켜진 채 "
        "삭제됐으면 NULL(tenant 폐기는 켠 적 없는 배치에도 남는다)",
        "disabled_at": "꺼진 시각",
        "disabled_by": "끈 호출자 이름(사용자가 아님)",
    },
    "batch_configs": {
        "batch_id": "소속 배치",
        "number": "배치 안의 설정 번호(1부터)",
        "script_id": "실행할 스크립트",
        "script_version_id": "실행할 스크립트 버전(고정)",
        "runtime": 'Executor runtime 객체. `{"type", "profile"}`',
        "schedule": "일정(`definition`, `timezone`, `start_at`, `end_at`). "
        "없으면 NULL",
        "policy": "겹침(`overlap`)과 놓친 회차(`misfire`) 정책",
    },
    "batch_runs": {
        "id": "Run ID. Executor 멱등 키에도 쓰인다",
        "batch_id": "소속 배치",
        "owner_id": "배치 소유자. Executor에 `X-User-Id`로 보낸다",
        "script_id": "접수 당시 스크립트",
        "script_version_id": "접수 당시 스크립트 버전",
        "config_number": "접수 당시 배치 설정 번호",
        "runtime": "접수 당시 runtime",
        "snapshot": "접수 당시 값 고정본. `script_id`, `script_version_id`, "
        "`sha256`, `code_hash`, `schedule`, `policy`, `tenant_id`, "
        "`project_id`",
        "trigger": "`SCHEDULED`(예약) 또는 `MANUAL`(수동)",
        "scheduled_for": "예약 회차 시각. 수동 실행이면 NULL",
        "status": "Run 상태(2.3절)",
        "skip_reason": "`SKIPPED` 사유",
        "cancel_requested": "QUEUED·RUNNING일 때 취소 요청을 받았는지",
        "cancel_source": "처음 취소를 요청한 쪽. `USER`(소유자), "
        "`POLICY`(REPLACE 정책)",
        "cancel_reason": "Executor에 보내는 취소 사유 문장",
        "execution_id": "Executor execution ID. 제출 성공 전에는 NULL",
        "operation_id": "Executor operation ID",
        "execution_status": "마지막으로 관찰한 Executor 상태 원문",
        "observed_version": "마지막으로 관찰한 Executor 상태 버전",
        "failure_type": "실패 사유. `SUBMIT_REJECTED`, `ABANDONED` 또는 "
        "Executor가 준 사유 코드",
        "notebook_status": "Executor의 결과 노트북 반영 상태 원문",
        "artifacts": "Executor 결과의 Artifact 목록",
        "attempts": "Executor 결과의 실행 시도 목록",
        "retry_info": "Executor의 재시도 정보 원문(기록만 한다)",
        "last_error": "마지막 통신·계약 오류 코드(64자에서 자름). "
        "호출이 성공하면 NULL",
        "submitted_at": "Executor 접수를 확인해 기록한 시각",
        "started_at": "Executor가 보고한 실행 시작 시각",
        "finished_at": "Executor가 보고한 실행 종료 시각",
        "observed_at": "마지막으로 Executor 상태를 반영한 시각",
        "completed_at": "pr-batch에서 Run이 끝난 시각",
    },
    "run_step_bindings": {
        "run_id": "소속 Run",
        "sequence": "실행 순서(0부터)",
        "original_index": "원본 노트북에서의 셀 위치(0부터)",
        "source_sha256": "셀 코드의 sha256",
        "step_id": "Executor Step ID. 제출 성공 전에는 NULL",
        "status": "Executor가 준 Step 결과 상태. 결과 수집 전에는 NULL",
        "result_ref": "결과 파일 참조(경로, 체크섬 등). 없으면 NULL",
    },
    "skipped_windows": {
        "id": "기록 ID",
        "batch_id": "소속 배치",
        "config_number": "기록 당시 배치 설정 번호",
        "from_at": "생략 구간 시작(포함)",
        "until_at": "생략 구간 끝(미포함)",
        "occurrences": "구간 안에서 생략한 회차 수",
        "reason": "생략 사유(2.4절)",
    },
    "tasks": {
        "id": "Task ID",
        "kind": "`SUBMIT_EXECUTION`, `SYNC_EXECUTION`, `COLLECT_RESULT`, "
        "`CANCEL_EXECUTION`",
        "run_id": "대상 Run. 현재 코드는 항상 채운다",
        "payload": "처리 상태. `interval`(다음 조회 간격), "
        "`uncertain`(제출 결과 불확실), `abandoned`(포기 후 취소)",
        "status": "`PENDING` 또는 `DONE`",
        "run_at": "처리 예정 시각",
        "attempts": "claim 횟수. 조회가 성공해 다시 예약되면 0으로 돌아간다",
        "lease_token": "현재 임대의 토큰. claim마다 새로 만들고 반납하면 NULL",
        "lease_until": "임대 만료 시각. 지나면 다른 루프가 가져간다",
        "last_error": "마지막 실패 코드(64자에서 자름)",
        "failing_since": "마지막 성공 뒤 처음 실패한 시각. 포기 판단의 기준",
        "created_at": "Task 생성 시각. 정리(retention)의 기준",
    },
    "idempotency_records": {
        "tenant_id": "요청한 tenant",
        "owner_id": "요청한 사용자",
        "operation": "작업 종류와 대상. 예: `batch:create`, `run:<batch_id>`",
        "key": "`Idempotency-Key` 헤더 값",
        "request_hash": "요청 내용 지문(sha256)",
        "response": "처음 처리한 응답 본문. 재전송에 그대로 돌려준다",
        "status_code": "처음 처리한 HTTP 상태 코드",
        "created_at": "기록 시각. 정리(retention)의 기준",
    },
}

ORDER = (
    "scripts",
    "script_versions",
    "batches",
    "batch_configs",
    "batch_runs",
    "run_step_bindings",
    "skipped_windows",
    "tasks",
    "idempotency_records",
)

dialect = postgresql.dialect()


def app_default(column):
    """모델이 INSERT 때 채우는 값. DB에는 기본값이 없다."""
    if column.default is None:
        return ""
    arg = column.default.arg
    if not callable(arg):
        return f"`{arg}`"
    return {
        "uuid4": "새 UUID",
        "utcnow": "현재 시각",
        "dict": "`{}`",
        "list": "`[]`",
    }[arg.__name__]


def names(columns):
    return ", ".join(column.name for column in columns)


def constraint_name(table, constraint, suffix):
    """이름을 주지 않은 제약에는 PostgreSQL이 붙이는 이름."""
    joined = "_".join(column.name for column in constraint.columns)
    return constraint.name or f"{table.name}_{joined}_{suffix}"


def constraints(table):
    lines = []
    for item in table.constraints:
        if isinstance(item, UniqueConstraint):
            name = constraint_name(table, item, "key")
            lines.append(f"- UNIQUE `{name}` ({names(item.columns)})")
        elif isinstance(item, ForeignKeyConstraint):
            name = constraint_name(table, item, "fkey")
            target = item.referred_table.name
            remote = ", ".join(e.column.name for e in item.elements)
            lines.append(
                f"- FK `{name}` ({names(item.columns)}) → "
                f"`{target}` ({remote}), ON DELETE "
                f"{item.ondelete or 'NO ACTION'}"
            )
        elif isinstance(item, CheckConstraint):
            lines.append(f"- CHECK `{item.name}`: `{item.sqltext}`")
    for index in table.indexes:
        where = index.dialect_options["postgresql"].get("where")
        lines.append(
            f"- INDEX `{index.name}` ({names(index.columns)})"
            + (f" WHERE `{where}`" if where is not None else "")
        )
    return sorted(lines)


def check_descriptions():
    tables = {table.name: table for table in Base.metadata.tables.values()}
    problems = []
    if set(tables) != set(DESC) or set(tables) != set(ORDER):
        problems.append("테이블 목록이 모델과 다르다.")
    for name, table in tables.items():
        known = DESC.get(name, {})
        columns = {column.name for column in table.columns}
        missing = columns - set(known) - set(COMMON)
        stale = set(known) - columns
        problems += [f"설명 없음: {name}.{c}" for c in sorted(missing)]
        problems += [f"모델에 없음: {name}.{c}" for c in sorted(stale)]
    if problems:
        sys.exit("\n".join(problems))
    return tables


def main():
    tables = check_descriptions()
    for name in ORDER:
        table = tables[name]
        print(f"### {name}\n")
        print("| 컬럼 | 타입 | NULL | DB 기본값 | 앱 기본값 | 설명 |")
        print("|---|---|---|---|---|---|")
        for column in table.columns:
            keys = []
            if column.primary_key:
                keys.append("PK")
            if column.foreign_keys:
                keys.append("FK")
            label = f"`{column.name}`" + (f" {', '.join(keys)}" * bool(keys))
            kind = column.type.compile(dialect).replace(
                "TIMESTAMP WITH TIME ZONE", "TIMESTAMPTZ"
            )
            server = column.server_default
            stored = f"`{server.arg}`" if server is not None else ""
            text = DESC[name].get(column.name) or COMMON[column.name]
            print(
                f"| {label} | {kind} | {'Y' if column.nullable else 'N'} "
                f"| {stored} | {app_default(column)} | {text} |"
            )
        lines = constraints(table)
        if lines:
            print("\n" + "\n".join(lines))
        print()


if __name__ == "__main__":
    main()
