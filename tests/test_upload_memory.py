"""Large notebooks: parsing memory stays bounded, uploads stay possible.

The three shapes come from the 2026-12-06 review (H1): before the
skeleton parser each drove a pod past its 512Mi limit or close to it
(98MB to 701MB RSS for the first).
"""

import json
import tracemalloc

import pytest
from conftest import SCRIPTS, notebook_bytes, token, upload_script
from fastapi.testclient import TestClient

from app.core.exceptions import ServiceError
from app.domain.notebook_parser import parse_notebook
from app.main import create_app

# Just under the default UPLOAD_MAX_BYTES (10MiB).
TARGET = 10 * 1024 * 1024 - 64 * 1024


def code_cell(index: int, outputs: list | None = None) -> dict:
    return {
        "id": f"code-{index}",
        "cell_type": "code",
        "metadata": {},
        "source": [f"x{index} = {index}\n", "print(x)\n"],
        "outputs": outputs or [],
        "execution_count": None,
    }


def notebook(cells: list) -> dict:
    return {
        "nbformat": 4,
        "nbformat_minor": 5,
        "metadata": {
            "kernelspec": {
                "name": "python3",
                "display_name": "Python 3",
                "language": "python",
            },
            "language_info": {"name": "python"},
        },
        "cells": cells,
    }


def compact(doc: dict) -> bytes:
    return json.dumps(doc, separators=(",", ":")).encode()


def sized(make) -> bytes:
    """make(n) for the largest n that fits in TARGET (size is linear in n)."""
    small, large = len(compact(make(100))), len(compact(make(200)))
    n = 100 + (TARGET - small) * 100 // (large - small)
    while len(raw := compact(make(n))) > TARGET:
        n -= 1
    return raw


def many_small_metadata(n: int) -> dict:
    # Repeated references keep building the test notebook itself cheap.
    tiny = [{"a": 1}] * n
    return notebook(
        [code_cell(0)]
        + [
            {
                "id": f"md-{i}",
                "cell_type": "markdown",
                "metadata": {"tags": tiny},
                "source": "# note",
            }
            for i in range(999)
        ]
    )


def split_stream_output(n: int) -> dict:
    lines = ["1\n"] * n
    output = {"output_type": "stream", "name": "stdout", "text": lines}
    return notebook([code_cell(i, [output]) for i in range(100)])


def plotly_output(n: int) -> dict:
    figure = {
        "data": [{"type": "scatter", "x": [12345] * n, "y": [0.5] * n}],
        "layout": {},
    }
    output = {
        "output_type": "display_data",
        "metadata": {},
        "data": {
            "application/vnd.plotly.v1+json": figure,
            "text/plain": ["<Figure>"],
        },
    }
    return notebook([code_cell(0, [output])])


CASES = {
    "many_small_metadata": many_small_metadata,
    "split_stream_output": split_stream_output,
    "plotly_output": plotly_output,
}


@pytest.fixture(scope="module", params=list(CASES))
def large(request) -> bytes:
    return sized(CASES[request.param])


def test_large_notebook_parses_in_bounded_memory(large, settings):
    assert TARGET - 64 * 1024 < len(large) <= settings.upload_max_bytes
    tracemalloc.start()
    try:
        parsed = parse_notebook(large, "big.ipynb", settings)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    # The raw bytes and their decoded text plus small change; the old
    # parser peaked at 15x to 90x the file size on these.
    assert peak < 4 * len(large), f"peak {peak / 2**20:.0f}MiB"
    assert parsed.raw == large
    assert parsed.cells[0].source == "x0 = 0\nprint(x)\n"


def test_large_notebook_uploads_and_is_stored_unchanged(client, large):
    response = upload_script(client, raw=large)
    assert response.status_code == 201, response.text
    script = response.json()
    content = client.get(
        f"{SCRIPTS}/{script['id']}/versions/"
        f"{script['latest_version']['id']}/content",
        headers=token(),
    )
    assert content.status_code == 200
    assert content.content == large


def parse(doc: dict | bytes, settings, **limits):
    raw = doc if isinstance(doc, bytes) else json.dumps(doc).encode()
    return parse_notebook(raw, "x.ipynb", settings.model_copy(update=limits))


def base() -> dict:
    return json.loads(notebook_bytes())


def test_dropped_parts_are_not_schema_checked(settings):
    doc = base()
    # pr-batch never reads outputs, attachments or cell metadata.
    doc["cells"][0]["outputs"] = [{"output_type": "made-up"}]
    doc["cells"][0]["metadata"] = {"collapsed": "not a bool"}
    doc["metadata"]["widgets"] = {"anything": [1, 2, 3]}
    assert parse(doc, settings).cells[0].source == "print('hello')"


@pytest.mark.parametrize(
    "change",
    [
        lambda d: d["cells"][0].update(outputs={}),
        lambda d: d["cells"][0].update(metadata=[]),
        lambda d: d["cells"][0].update(unknown={"big": [1] * 100}),
        lambda d: d.update(unknown=[1]),
        lambda d: d["cells"][0].update(source=["a", 1]),
        lambda d: d["cells"][0].update(cell_type="other"),
        lambda d: d["cells"].append([]),
        lambda d: d.pop("cells"),
        lambda d: d["metadata"].update(kernelspec=[]),
        lambda d: d.update(nbformat=[4]),
    ],
)
def test_structure_is_still_checked(change, settings):
    doc = base()
    change(doc)
    with pytest.raises(ServiceError) as exc:
        parse(doc, settings)
    assert exc.value.code == "INVALID_NOTEBOOK"


@pytest.mark.parametrize(
    "raw",
    [
        notebook_bytes() + b" {}",
        notebook_bytes().replace(b'"old"', b"NaN"),
        notebook_bytes()
        .replace(b'"old"', b'"\\ud800"')
        .replace(b"print('hello')", b"\\ud800"),
        notebook_bytes().replace(b"{}", b"{1: 2}", 1),
        notebook_bytes()[:-1],
        b"[" * 100000,
    ],
)
def test_malformed_json_is_rejected(raw, settings):
    with pytest.raises(ServiceError) as exc:
        parse(raw, settings)
    assert exc.value.code == "INVALID_NOTEBOOK"


def test_encodings_json_allows(settings):
    text = notebook_bytes().decode()
    for raw in (
        b"\xef\xbb\xbf" + text.encode(),
        text.encode("utf-16"),
        f"\n  {text}\n".encode(),
    ):
        assert parse(raw, settings).cells[0].source == "print('hello')"


def test_cells_past_the_limit_are_counted_not_kept(settings):
    doc = base()
    doc["cells"] += [{"cell_type": "raw", "metadata": {}, "source": "x"}] * 30
    with pytest.raises(ServiceError) as exc:
        parse(doc, settings, max_notebook_cells=10)
    assert exc.value.code == "TOO_MANY_CELLS"
    assert exc.value.details[0]["context"] == {"limit": 10, "requested": 31}


def test_upload_busy(settings):
    limited = settings.model_copy(update={"upload_concurrency": 1})
    app = create_app(limited)
    with TestClient(app) as client:
        assert app.state.upload_slots.acquire(blocking=False)
        try:
            response = client.post(
                SCRIPTS,
                headers={**token(), "Idempotency-Key": "busy"},
                data={"type": "NOTEBOOK"},
                files={"file": ("x.ipynb", notebook_bytes())},
            )
        finally:
            app.state.upload_slots.release()
    assert response.status_code == 503
    assert response.headers["Retry-After"] == "5"
    error = response.json()["error"]
    assert error["code"] == "UPLOAD_BUSY"
    assert error["details"][0]["context"] == {"limit": 1}
    # The slot was free again afterwards.
    assert app.state.upload_slots.acquire(blocking=False)
