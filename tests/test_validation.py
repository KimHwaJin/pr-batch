"""Input, auth, and storage checks do not require a database."""

import json
from pathlib import Path
from uuid import uuid4

import pytest
import yaml
from conftest import (
    API,
    CALLER_KEY,
    PLAIN_KEY,
    SCRIPTS,
    notebook_bytes,
    token,
)
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.core.config import Settings
from app.core.exceptions import ServiceError
from app.core.security import Principal
from app.domain.notebook_parser import parse_notebook
from app.domain.scripts import ScriptType
from app.main import create_app
from app.schemas.batch import RuntimeSpec
from app.schemas.schedule import ParallelOverlap, Policy, Schedule
from app.services.runtime_catalog import RuntimeCatalog, check_runtime
from app.storage.script_storage import ScriptStorage

RUNTIMES = "/api/v1/runtimes"


@pytest.mark.parametrize("raw", [b"no-json", b"[]", b"{}", b"\xff"])
def test_invalid_notebook(raw, settings):
    with pytest.raises(ServiceError) as exc:
        parse_notebook(raw, "x.ipynb", settings)
    assert exc.value.status == 422


def test_code_only_blank_cells_and_source_lines(settings):
    doc = json.loads(notebook_bytes())
    doc["cells"][0]["source"] = ["x=1\n", "x"]
    doc["cells"].insert(
        0,
        {
            "id": "empty",
            "cell_type": "code",
            "metadata": {},
            "source": "  ",
            "outputs": [],
            "execution_count": None,
        },
    )
    notebook = parse_notebook(json.dumps(doc).encode(), "x.ipynb", settings)
    assert notebook.cells[0].original_index == 1
    assert notebook.cells[0].source == "x=1\nx"
    doc["cells"][0] = {
        "id": "markdown",
        "cell_type": "markdown",
        "metadata": {},
        "source": "skipped",
    }
    notebook = parse_notebook(json.dumps(doc).encode(), "x.ipynb", settings)
    assert [c.original_index for c in notebook.cells] == [1]
    assert notebook.cell_list[0] == {
        "index": 0,
        "type": "markdown",
        "executed": False,
    }


def test_code_cell_limit_ignores_skipped_cells(settings):
    doc = json.loads(notebook_bytes())
    markdown = {"cell_type": "markdown", "metadata": {}, "source": "m"}
    doc["cells"] += [{**markdown, "id": f"m{n}"} for n in range(5)]
    limited = settings.model_copy(update={"max_code_cells": 1})
    raw = json.dumps(doc).encode()
    assert len(parse_notebook(raw, "x.ipynb", limited).cells) == 1
    doc["cells"].append({**doc["cells"][0], "id": "second"})
    with pytest.raises(ServiceError, match="Cell limit"):
        parse_notebook(json.dumps(doc).encode(), "x.ipynb", limited)


def test_total_cell_limit_counts_every_cell(settings):
    doc = json.loads(notebook_bytes())
    markdown = {"cell_type": "markdown", "metadata": {}, "source": "m"}
    doc["cells"] += [{**markdown, "id": f"m{n}"} for n in range(4)]
    limited = settings.model_copy(
        update={"max_code_cells": 1, "max_notebook_cells": 5}
    )
    assert parse_notebook(json.dumps(doc).encode(), "x.ipynb", limited)
    doc["cells"].append({**markdown, "id": "one-more"})
    with pytest.raises(ServiceError, match="Notebook cell limit") as exc:
        parse_notebook(json.dumps(doc).encode(), "x.ipynb", limited)
    assert (exc.value.status, exc.value.code) == (422, "TOO_MANY_CELLS")


def test_display_filename_is_sanitized(settings):
    raw = notebook_bytes()
    assert parse_notebook(raw, "../a/b\\c.ipynb", settings).filename == (
        "c.ipynb"
    )


def test_limits_empty_and_invalid_unicode(settings):
    for raw, filename in [
        (notebook_bytes(" "), "x.ipynb"),
        (notebook_bytes(), "x.py"),
    ]:
        with pytest.raises(ServiceError):
            parse_notebook(raw, filename, settings)
    tiny = settings.model_copy(update={"upload_max_bytes": 10})
    with pytest.raises(ServiceError) as exc:
        parse_notebook(notebook_bytes(), "x.ipynb", tiny)
    assert exc.value.status == 413
    raw = notebook_bytes().replace(b"print('hello')", b"\\ud800")
    with pytest.raises(ServiceError):
        parse_notebook(raw, "x.ipynb", settings)


@pytest.mark.parametrize(
    "definition",
    [
        {"kind": "ONCE", "at": "2026-10-12T08:00:00+09:00"},
        {"kind": "INTERVAL", "anchor": "2026-10-12T08:00:00Z", "seconds": 60},
        {
            "kind": "CALENDAR",
            "frequency": "WEEKLY",
            "at": "08:00",
            "weekdays": ["MON", "TUE", "WED", "THU", "FRI"],
        },
        {
            "kind": "CALENDAR",
            "frequency": "MONTHLY",
            "at": "08:00",
            "last_day": True,
        },
        {"kind": "CRON", "expression": "*/10 8-17 * * 1-5"},
    ],
)
def test_supported_schedules(definition):
    config = Schedule(definition=definition)
    assert config.timezone == "Asia/Seoul"


@pytest.mark.parametrize(
    "definition",
    [
        {"kind": "ONCE", "at": "2026-10-12T08:00:00"},
        {"kind": "INTERVAL", "anchor": "2026-10-12T08:00:00Z", "seconds": 0},
        {"kind": "CALENDAR", "frequency": "WEEKLY", "at": "08:00"},
        {
            "kind": "CALENDAR",
            "frequency": "DAILY",
            "at": "08:00",
            "weekdays": ["TUE"],
        },
        {"kind": "CRON", "expression": "* * * * * *"},
        {"kind": "CRON", "expression": "0 0 L * *"},
        {"kind": "CRON", "expression": "0 0 31 2 *"},
        {"kind": "CRON", "expression": "90 * * * *"},
    ],
)
def test_invalid_schedules(definition):
    with pytest.raises(ValidationError):
        Schedule(definition=definition)


def test_policy_defaults_and_parallel_rule():
    assert Policy().overlap.mode == "SKIP"
    assert Policy().misfire.mode == "SKIP"
    parallel = Policy.model_validate(
        {"overlap": {"mode": "PARALLEL", "max_concurrent": 3}}
    )
    assert isinstance(parallel.overlap, ParallelOverlap)
    assert parallel.overlap.max_concurrent == 3
    with pytest.raises(ValidationError):
        Policy.model_validate(
            {"overlap": {"mode": "QUEUE", "max_concurrent": 2}}
        )


@pytest.mark.parametrize(
    ("headers", "status", "code"),
    [
        ({}, 401, "UNAUTHENTICATED"),
        ({"X-User-Id": "alice"}, 401, "UNAUTHENTICATED"),
        ({"X-Api-Key": "bat_unknown_key", "X-User-Id": "a"}, 401, None),
        ({"X-Api-Key": "", "X-User-Id": "a"}, 401, None),
        ({"X-Api-Key": CALLER_KEY, "X-User-Id": ".abc"}, 400, None),
        ({"X-Api-Key": CALLER_KEY, "X-User-Id": "a" * 65}, 400, None),
        ({"X-Api-Key": CALLER_KEY, "X-User-Id": "a/b"}, 400, None),
        (token(project="unscoped"), 400, "INVALID_IDENTITY"),
        (token(project="a b"), 400, "INVALID_IDENTITY"),
        (token(project=".p"), 400, "INVALID_IDENTITY"),
        (token(project="-p"), 400, "INVALID_IDENTITY"),
        (token(tenant="Not_A_Tenant"), 400, "INVALID_IDENTITY"),
        # Relay key, tenant outside allowed_tenants.
        (token(tenant="someone-else"), 403, "FORBIDDEN"),
        # Non-relay key may not choose a tenant at all.
        (token(key=PLAIN_KEY, tenant="plain-service"), 403, "FORBIDDEN"),
    ],
)
def test_caller_and_identity_checks(settings, headers, status, code):
    """All refused before any database access."""
    with TestClient(create_app(settings)) as client:
        response = client.get(API, headers=headers)
    assert response.status_code == status
    if code:
        assert response.json()["error"]["code"] == code


def test_writes_need_a_user(settings):
    """Reads may omit X-User-Id (the whole tenant); writes may not."""
    with TestClient(create_app(settings)) as client:
        response = client.post(
            SCRIPTS,
            headers={"X-Api-Key": CALLER_KEY, "Idempotency-Key": "k"},
            files={"file": ("a.ipynb", b"{}")},
            data={"type": "NOTEBOOK"},
        )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "INVALID_IDENTITY"


def test_read_user_filter_must_match_the_header(settings):
    """Refused before any database access."""
    with TestClient(create_app(settings)) as client:
        response = client.get(
            API, params={"user_id": "bob"}, headers=token("alice")
        )
        assert response.status_code == 403
        assert response.json()["error"]["code"] == "FORBIDDEN"
        response = client.get(
            API, params={"user_id": ".bad"}, headers={"X-Api-Key": CALLER_KEY}
        )
        assert response.status_code == 422
        assert response.json()["error"]["code"] == "VALIDATION_ERROR"


def test_runtimes_need_a_key_but_no_user(settings):
    configured = settings.model_copy(
        update={
            "batch_runtimes": [RuntimeSpec(type="JUPYTER", profile="python3")]
        }
    )
    with TestClient(create_app(configured)) as client:
        assert client.get(RUNTIMES).status_code == 401
        response = client.get(RUNTIMES, headers={"X-Api-Key": PLAIN_KEY})
        assert response.status_code == 200
        assert response.json()["items"] == [
            {"type": "JUPYTER", "profile": "python3"}
        ]
    empty = settings.model_copy(update={"batch_runtimes": []})
    with TestClient(create_app(empty)) as client:
        response = client.get(RUNTIMES, headers={"X-Api-Key": CALLER_KEY})
        assert response.status_code == 503
        assert response.json()["error"]["code"] == "RUNTIMES_NOT_CONFIGURED"


def test_disable_by_owner_needs_an_admin_key(settings):
    body = {"owner_id": "alice", "reason": "USER_DEACTIVATED"}
    with TestClient(create_app(settings)) as client:
        url = f"{API}:disable-by-owner"
        assert client.post(url, json=body).status_code == 401
        response = client.post(
            url, json=body, headers={"X-Api-Key": PLAIN_KEY}
        )
        assert response.status_code == 403


def test_every_call_needs_a_known_key(settings):
    with TestClient(create_app(settings)) as client:
        assert client.get(RUNTIMES).status_code == 401
        assert (
            client.get(RUNTIMES, headers={"X-Api-Key": "bat_x"}).status_code
            == 401
        )
        user = {"X-User-Id": "alice"}
        assert client.get(API, headers=user).status_code == 401


def test_user_ids_are_lower_cased():
    from app.core.security import normalize_user_id

    assert normalize_user_id("ABC-1.x_y") == "abc-1.x_y"
    assert normalize_user_id(str(uuid4()).upper()).islower()


def test_api_keys_are_redacted_from_logs():
    import logging

    from app.core.logging_setup import RedactApiKeys

    record = logging.LogRecord(
        "x", logging.INFO, "", 0, "key=%s ok", ("bat_live_abcdefgh123",), None
    )
    assert RedactApiKeys().filter(record)
    assert record.getMessage() == "key=[REDACTED] ok"


def test_upload_size_limit(settings):
    with TestClient(create_app(settings)) as client:
        assert (
            client.post(
                SCRIPTS,
                headers=token(),
                content=b"x" * (settings.upload_max_bytes + 65537),
            ).status_code
            == 413
        )


def test_storage_escape_and_symlink(settings, tmp_path):
    storage = ScriptStorage(settings.storage_root)
    with pytest.raises(ServiceError):
        storage.safe_path("../escape")
    outside = tmp_path / "outside"
    outside.mkdir()
    (settings.storage_root / "link").symlink_to(outside)
    with pytest.raises(ServiceError):
        storage.safe_path("link/file")
    notebook = parse_notebook(notebook_bytes(), "x.ipynb", settings)
    for tenant, user in (
        ("dev", "../../alice"),
        ("dev", ".alice"),
        ("dev", "Alice"),
        ("../dev", "alice"),
        ("Dev", "alice"),
    ):
        with pytest.raises(ServiceError):
            storage.save(Principal(tenant, user), uuid4(), uuid4(), notebook)
    owner = Principal("agent3", "e12345")
    directory, path, _ = storage.save(owner, uuid4(), uuid4(), notebook)
    assert path.startswith(f"{directory}/")
    assert path.startswith("batch/inputs/tenants/agent3/users/e12345/scripts/")
    assert (
        storage.read(path, notebook.sha256, len(notebook.raw)) == notebook.raw
    )


def test_missing_storage_root_is_not_created(settings, tmp_path):
    root = tmp_path / "unmounted"
    storage = ScriptStorage(root)
    notebook = parse_notebook(notebook_bytes(), "x.ipynb", settings)
    with pytest.raises(ServiceError, match="Mount storage"):
        storage.save(
            Principal("dev", str(uuid4())), uuid4(), uuid4(), notebook
        )
    assert not root.exists()


def test_chunked_request_size_limit(settings):
    with TestClient(create_app(settings)) as client:
        response = client.post(
            SCRIPTS,
            headers=token(),
            content=iter([b"x" * 65536] * 162),
        )
    assert response.status_code == 413


def test_runtime_catalog_is_the_configured_list():
    catalog = RuntimeCatalog([RuntimeSpec(type="JUPYTER", profile="python3")])
    assert [r.profile for r in catalog.available()] == ["python3"]
    with pytest.raises(ServiceError) as exc:
        check_runtime(
            RuntimeSpec(type="JUPYTER", profile="missing"),
            ScriptType.NOTEBOOK,
            catalog.available(),
        )
    assert exc.value.code == "UNKNOWN_RUNTIME"
    with pytest.raises(ServiceError) as exc:
        RuntimeCatalog([]).available()
    assert exc.value.status == 503


@pytest.mark.parametrize(
    "expression,numeric",
    [
        ("@daily", "0 0 * * *"),
        ("@hourly", "0 * * * *"),
        ("0 8 * * mon-fri", "0 8 * * 1-5"),
        ("0 0 1 JAN,JUL *", "0 0 1 1,7 *"),
    ],
)
def test_cron_macros_and_names(expression, numeric):
    from app.schemas.schedule import numeric_cron

    assert numeric_cron(expression) == numeric
    assert Schedule(definition={"kind": "CRON", "expression": expression})


def test_monthly_nth_weekday_and_interval_anchor_default():
    from datetime import datetime

    from app.domain.schedule_clock import SEOUL, ScheduleClock

    first_monday = Schedule(
        definition={
            "kind": "CALENDAR",
            "frequency": "MONTHLY",
            "at": "09:00",
            "nth_weekdays": [
                {"weekday": "MON", "nth": 1},
                {"weekday": "FRI", "nth": -1},
            ],
        }
    )
    start = datetime(2026, 11, 1, tzinfo=SEOUL)
    days = [
        d.astimezone(SEOUL).day
        for d in ScheduleClock(first_monday).preview(start, 4)
    ]
    # Nov 2026: first Monday 2nd, last Friday 27th; Dec: 7th, 25th.
    assert days == [2, 27, 7, 25]
    interval = Schedule(
        definition={"kind": "INTERVAL", "seconds": 3600},
        start_at=start,
    )
    following = ScheduleClock(interval).find(start)
    assert following is not None
    assert following.astimezone(SEOUL).hour == 1


def test_docs_are_off_by_default_and_can_be_turned_on(settings):
    """A missing environment file must not open Swagger."""
    assert Settings.model_fields["docs_enabled"].default is False
    root = Path(__file__).resolve().parents[1]
    assert (
        yaml.safe_load((root / "config.yml").read_text())["DOCS_ENABLED"]
        is False
    )
    schema = settings.openapi_url
    assert schema
    with TestClient(create_app(settings)) as client:
        for path in ("/docs", "/redoc", schema):
            assert client.get(path).status_code == 404, path
    settings = settings.model_copy(update={"docs_enabled": True})
    with TestClient(create_app(settings)) as client:
        assert client.get("/docs").status_code == 200
        assert client.get(schema).status_code == 200


def test_schema_path_comes_from_settings(settings):
    settings = settings.model_copy(update={"docs_enabled": True})
    custom = settings.model_copy(update={"openapi_url": "/spec/v1"})
    with TestClient(create_app(custom)) as client:
        assert client.get("/spec/v1").status_code == 200
        assert client.get(settings.openapi_url).status_code == 404
    unset = settings.model_copy(update={"openapi_url": None})
    with TestClient(create_app(unset)) as client:
        for path in ("/docs", "/redoc", settings.openapi_url):
            assert client.get(path).status_code == 404, path


@pytest.mark.parametrize("env", ["dev", "stg", "prd"])
def test_docs_are_off_in_shared_environments(env):
    """Internal network rules: no Swagger in dev, stg or prd."""
    path = Path(__file__).resolve().parents[1] / f"config.{env}.yml"
    assert yaml.safe_load(path.read_text())["DOCS_ENABLED"] is False


def test_openapi_declares_auth_headers(settings):
    settings = settings.model_copy(update={"docs_enabled": True})
    with TestClient(create_app(settings)) as client:
        spec = client.get(settings.openapi_url).json()
    scheme = spec["components"]["securitySchemes"]["APIKeyHeader"]
    assert scheme == {**scheme, "type": "apiKey", "in": "header"}
    assert scheme["name"] == "X-Api-Key"
    create = spec["paths"][API]["post"]
    headers = {p["name"] for p in create["parameters"] if p["in"] == "header"}
    assert {"X-User-Id", "X-Project-Id", "X-Tenant-Id"} <= headers
    assert {"APIKeyHeader": []} in create["security"]
    assert not spec["paths"][RUNTIMES]["get"].get("parameters")
    admin = spec["paths"][f"{API}:disable-by-owner"]["post"]
    assert [p["name"] for p in admin["parameters"]] == ["X-Tenant-Id"]


def test_healthz_fails_when_a_background_loop_stalls(settings):
    import threading
    import time

    from app.runtime.runtime import BackgroundRuntime

    runtime = BackgroundRuntime.__new__(BackgroundRuntime)
    stop = threading.Event()
    thread = threading.Thread(target=stop.wait, name="tasks-0", daemon=True)
    thread.start()
    runtime.threads = [thread]
    runtime.heartbeats = {"tasks-0": time.monotonic()}
    try:
        app = create_app(settings)
        app.state.runtime = runtime
        client = TestClient(app)
        assert client.get("/healthz").json() == {"status": "ok"}
        runtime.heartbeats["tasks-0"] -= 121  # no beat for over 2 minutes
        stalled = client.get("/healthz")
        assert (stalled.status_code, stalled.json()) == (
            503,
            {"status": "stalled"},
        )
    finally:
        stop.set()
        thread.join()
    runtime.heartbeats["tasks-0"] = time.monotonic()
    assert not runtime.healthy()  # a dead loop thread is unhealthy too


class FakeDriverError(Exception):
    def __init__(self, sqlstate: str | None) -> None:
        super().__init__(sqlstate)
        self.sqlstate = sqlstate


@pytest.mark.parametrize(
    ("sqlstate", "outage"),
    [
        (None, True),  # connection refused, no server answer
        ("08006", True),  # connection failure
        ("57P01", True),  # admin shutdown
        ("57014", False),  # statement_timeout
        ("55P03", False),  # lock_timeout
    ],
)
def test_operational_errors_split_into_outage_and_statement(sqlstate, outage):
    from sqlalchemy.exc import DataError, OperationalError

    from app.core.exceptions import database_unavailable

    error = OperationalError("SELECT 1", None, FakeDriverError(sqlstate))
    assert database_unavailable(error) is outage
    data = DataError("SELECT 1", None, FakeDriverError("22012"))
    assert database_unavailable(data) is False


def test_probes_do_not_need_the_request_threadpool(settings):
    import asyncio

    app = create_app(settings)
    from fastapi.routing import APIRoute

    endpoints = [
        route.endpoint
        for route in app.routes
        if isinstance(route, APIRoute)
        and route.path in ("/healthz", "/readyz")
    ]
    assert len(endpoints) == 2
    assert all(map(asyncio.iscoroutinefunction, endpoints))
