"""NOTEBOOK parser: validate .ipynb files without executing or rewriting.

Memory follows the number of JSON values, not the file size: a 10MB
notebook of tiny objects decodes to over 1GB of Python objects. So the
file is never decoded whole. It is read as a stream of values, and only
what pr-batch uses is kept (each cell's type, id, source and execution
count; the notebook's version and kernel/language info). Cell outputs,
attachments and metadata, and other notebook metadata, are checked as
JSON and dropped, so they are left out of the schema check. The original
bytes are stored unchanged.
"""

import hashlib
import json
import re
import warnings
from collections.abc import Iterator
from typing import Any

import nbformat
from jsonschema import ValidationError
from nbformat.validator import normalize

from app.core.config import Settings
from app.core.exceptions import ServiceError, detail
from app.domain.scripts import CodeCell, ParsedScript, ScriptType


def reject_constant(value: str) -> None:
    raise ValueError(f"Non-JSON constant: {value}")


def drop(_: Any) -> None:
    return None


# Uploads arrive as the multipart field "file".
FILE: list[str | int] = ["body", "file"]
# Decodes the values that are kept.
KEEP = json.JSONDecoder(parse_constant=reject_constant)
# Checks a dropped value as JSON while building as little as possible:
# objects and numbers become None as soon as they are read.
SKIP = json.JSONDecoder(
    object_pairs_hook=drop,
    parse_float=drop,
    parse_int=drop,
    parse_constant=reject_constant,
)
WHITESPACE = re.compile(r"[ \t\n\r]*")
# Notebook metadata the schema check and the language check need.
NOTEBOOK_METADATA = ("kernelspec", "language_info", "orig_nbformat")


class Reader:
    """Walks a JSON text one value at a time."""

    def __init__(self, text: str) -> None:
        self.text = text
        self.at = 0

    def peek(self) -> str:
        match = WHITESPACE.match(self.text, self.at)
        self.at = match.end() if match else self.at
        return self.text[self.at : self.at + 1]

    def take(self, char: str) -> None:
        if self.peek() != char:
            raise ValueError(f"Expected {char!r} at {self.at}.")
        self.at += 1

    def decode(self, decoder: json.JSONDecoder) -> Any:
        self.peek()
        value, self.at = decoder.raw_decode(self.text, self.at)
        return value

    def skip(self) -> None:
        self.decode(SKIP)

    def small(self) -> Any:
        """A scalar as is; an object or array checked and emptied.

        An emptied container keeps its JSON type, so the schema check
        still rejects one where it does not belong.
        """
        opening = self.peek()
        if opening in ("{", "["):
            self.skip()
            return {} if opening == "{" else []
        return self.decode(KEEP)

    def members(self) -> Iterator[str]:
        """Each key of an object; the caller reads its value."""
        self.take("{")
        if self.peek() == "}":
            self.at += 1
            return
        while True:
            if self.peek() != '"':
                raise ValueError(f"Expected a key at {self.at}.")
            key = self.decode(KEEP)
            self.take(":")
            yield key
            closing = self.peek()
            self.at += 1
            if closing == "}":
                return
            if closing != ",":
                raise ValueError(f"Expected ',' or '}}' at {self.at - 1}.")

    def elements(self) -> Iterator[None]:
        """Once per array element; the caller reads it."""
        self.take("[")
        if self.peek() == "]":
            self.at += 1
            return
        while True:
            yield None
            closing = self.peek()
            self.at += 1
            if closing == "]":
                return
            if closing != ",":
                raise ValueError(f"Expected ',' or ']' at {self.at - 1}.")

    def end(self) -> None:
        if self.peek():
            raise ValueError(f"Extra data at {self.at}.")


def read_cell(reader: Reader) -> dict[str, Any]:
    cell: dict[str, Any] = {}
    for key in reader.members():
        if key == "source" and reader.peek() == "[":
            lines = reader.decode(KEEP)
            # The schema allows a string or a list of strings; {} keeps
            # anything else invalid.
            cell[key] = (
                "".join(lines)
                if all(isinstance(line, str) for line in lines)
                else {}
            )
        else:
            # outputs, attachments and metadata end up empty here.
            cell[key] = reader.small()
    if cell.get("cell_type") in ("markdown", "raw") and isinstance(
        cell.get("source"), str
    ):
        cell["source"] = ""  # preserved in the original only
    return cell


def read_metadata(reader: Reader) -> dict[str, Any]:
    metadata: dict[str, Any] = {}
    for key in reader.members():
        if key not in NOTEBOOK_METADATA:
            reader.skip()
        elif reader.peek() == "{":
            # One level deep: names and versions are strings.
            metadata[key] = {name: reader.small() for name in reader.members()}
        else:
            metadata[key] = reader.small()
    return metadata


def read_skeleton(text: str, max_cells: int) -> tuple[dict[str, Any], int]:
    """The notebook without what pr-batch never reads, and its cell count.

    Cells past max_cells are checked as JSON and counted, not kept.
    """
    reader = Reader(text)
    if reader.peek() != "{":
        raise ValueError("A notebook is a JSON object.")
    notebook: dict[str, Any] = {}
    count = 0
    for key in reader.members():
        if key == "cells" and reader.peek() == "[":
            cells: list[Any] = []
            count = 0
            for _ in reader.elements():
                count += 1
                if count > max_cells:
                    reader.skip()
                elif reader.peek() == "{":
                    cells.append(read_cell(reader))
                else:
                    cells.append(reader.small())
            notebook[key] = cells
        elif key == "metadata" and reader.peek() == "{":
            notebook[key] = read_metadata(reader)
        else:
            notebook[key] = reader.small()
    reader.end()
    return notebook, count


def decode_text(raw: bytes) -> str:
    """The upload as text: UTF-8 (BOM allowed), -16 or -32 as JSON allows.

    Strict, so bytes that encode a lone surrogate are rejected.
    """
    return raw.decode(json.detect_encoding(raw))


def parse_notebook(
    raw: bytes, filename: str, settings: Settings
) -> ParsedScript:
    if not filename.lower().endswith(".ipynb"):
        raise ServiceError(422, "INVALID_NOTEBOOK", "Upload an .ipynb file.")
    if len(raw) > settings.upload_max_bytes:
        raise ServiceError(
            413,
            "UPLOAD_TOO_LARGE",
            "Notebook is too large.",
            [
                detail(
                    FILE,
                    "upload_too_large",
                    limit=settings.upload_max_bytes,
                    size=len(raw),
                )
            ],
        )
    try:
        document, count = read_skeleton(
            decode_text(raw), settings.max_notebook_cells
        )
        if document.get("nbformat") != 4:
            raise ValueError("Only notebook format 4 is supported.")
        if count > settings.max_notebook_cells:
            raise ServiceError(
                422,
                "TOO_MANY_CELLS",
                "Notebook cell limit exceeded.",
                [
                    detail(
                        [*FILE, "cells"],
                        "notebook_cell_limit_exceeded",
                        limit=settings.max_notebook_cells,
                        requested=count,
                    )
                ],
            )
        # Validate a normalized copy (e.g. missing cell ids) so ordinary
        # notebooks are accepted; the stored original bytes stay untouched.
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            _, normalized = normalize(document)
            nbformat.validate(normalized)
        # Lone surrogates parse as JSON but cannot be stored as UTF-8.
        json.dumps(normalized, ensure_ascii=False).encode("utf-8")
        node = nbformat.from_dict(normalized)
    except (
        ValueError,
        TypeError,
        KeyError,
        ValidationError,
        AttributeError,
        RecursionError,
    ) as exc:
        raise ServiceError(
            422, "INVALID_NOTEBOOK", "Invalid nbformat v4 notebook."
        ) from exc
    cells: list[CodeCell] = []
    cell_list: list[dict[str, Any]] = []
    for index, cell in enumerate(node.cells):
        entry: dict[str, Any] = {
            "index": index,
            "type": cell.cell_type,
            "executed": False,
        }
        cell_list.append(entry)
        # Markdown and raw cells are preserved in the original only.
        if cell.cell_type != "code":
            continue
        source = cell.source
        if isinstance(source, list):
            source = "".join(source)
        if len(source.encode("utf-8")) > settings.cell_max_bytes:
            raise ServiceError(
                422,
                "CELL_TOO_LARGE",
                "Cell is too large.",
                [
                    detail(
                        [*FILE, "cells", index],
                        "cell_too_large",
                        limit=settings.cell_max_bytes,
                        size=len(source.encode("utf-8")),
                    )
                ],
            )
        if source.strip():
            entry["executed"] = True
            entry["sequence"] = len(cells)
            cells.append(CodeCell(index, source))
    if len(cells) > settings.max_code_cells:
        raise ServiceError(
            422,
            "TOO_MANY_CELLS",
            "Cell limit exceeded.",
            [
                detail(
                    [*FILE, "cells"],
                    "code_cell_limit_exceeded",
                    limit=settings.max_code_cells,
                    requested=len(cells),
                )
            ],
        )
    if not cells:
        raise ServiceError(422, "EMPTY_NOTEBOOK", "No executable code cells.")
    language = node.metadata.get("language_info", {}).get("name")
    kernel_language = node.metadata.get("kernelspec", {}).get("language")
    if any(
        value and str(value).lower() != "python"
        for value in (language, kernel_language)
    ):
        raise ServiceError(422, "UNSUPPORTED_LANGUAGE", "Python is required.")
    code = json.dumps(
        [cell.source for cell in cells], ensure_ascii=False
    ).encode()
    return ParsedScript(
        ScriptType.NOTEBOOK,
        raw,
        display_filename(filename),
        hashlib.sha256(raw).hexdigest(),
        hashlib.sha256(code).hexdigest(),
        tuple(cells),
        tuple(cell_list),
    )


def display_filename(filename: str) -> str:
    """Base name for display only; never used to build storage paths."""
    name = filename.replace("\\", "/").rsplit("/", 1)[-1]
    name = "".join(ch for ch in name if ch.isprintable()).strip()
    return name[:255] or "notebook.ipynb"
