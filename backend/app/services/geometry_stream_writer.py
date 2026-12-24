
"""Stage 5.0: disk-backed JSON writer.

Writes nested JSON structures incrementally.
Generator values are serialized one item at a time, allowing large
geometry arrays to be written without building another large JSON string.
"""

from __future__ import annotations

from pathlib import Path
from collections.abc import Iterator
from decimal import Decimal
from typing import Any
import json
import math
import os


def _write_decimal(stream, value: Decimal) -> None:
    """Write a finite Decimal as a JSON number without converting to float."""

    if not value.is_finite():
        raise ValueError("Non-finite Decimal values are not valid JSON numbers.")

    stream.write(str(value))


def _write_value(
    stream,
    value: Any,
    encoder: json.JSONEncoder,
) -> None:
    """Write a JSON value recursively without materializing generators."""

    if isinstance(value, Decimal):
        _write_decimal(stream, value)
        return

    if isinstance(value, (dict, list, tuple)):
        # Fast path: a plain value is encoded in one call by the json module's C encoder. Values holding a
        # generator (or a Decimal) raise TypeError before anything is written and take the slow path below.
        try:
            text = encoder.encode(value)
        except (TypeError, ValueError):
            text = None
        if text is not None:
            stream.write(text)
            return

    if isinstance(value, dict):
        stream.write("{")
        first = True

        for key, item in value.items():
            if not isinstance(key, str):
                raise TypeError("JSON object keys must be strings.")

            if not first:
                stream.write(",")

            stream.write(encoder.encode(key))
            stream.write(":")
            _write_value(stream, item, encoder)
            first = False

        stream.write("}")
        return

    if isinstance(value, (list, tuple)):
        stream.write("[")
        for index, item in enumerate(value):
            if index:
                stream.write(",")
            _write_value(stream, item, encoder)
        stream.write("]")
        return

    if isinstance(value, Iterator):
        stream.write("[")
        first = True

        for item in value:
            if not first:
                stream.write(",")

            _write_value(stream, item, encoder)
            first = False

        stream.write("]")
        return

    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("Non-finite float values are not valid JSON numbers.")

    for chunk in encoder.iterencode(value):
        stream.write(chunk)


class _ChunkedWriter:
    """Joins many small strings and writes them in large pieces (one write per value is very slow)."""

    def __init__(self, stream, limit: int = 1 << 20) -> None:
        self._stream = stream
        self._parts: list[str] = []
        self._size = 0
        self._limit = limit

    def write(self, text: str) -> None:
        self._parts.append(text)
        self._size += len(text)
        if self._size >= self._limit:
            self.flush()

    def flush(self) -> None:
        if self._parts:
            self._stream.write("".join(self._parts))
            self._parts = []
            self._size = 0


def write_json_atomic(
    target_path: str | Path,
    data: Any,
    *,
    ensure_ascii: bool = False,
) -> dict:
    """Stream JSON to a temporary file and publish it atomically.

    The original target is preserved if serialization fails.
    Generator values are consumed incrementally.
    """

    target = Path(target_path)
    target.parent.mkdir(parents=True, exist_ok=True)

    temporary = target.with_name(target.name + ".streaming.tmp")

    encoder = json.JSONEncoder(
        ensure_ascii=ensure_ascii,
        separators=(",", ":"),
        allow_nan=False,
    )

    try:
        with temporary.open(
            "w",
            encoding="utf-8",
            newline="\n",
        ) as stream:
            chunked = _ChunkedWriter(stream)
            _write_value(chunked, data, encoder)
            chunked.flush()

            stream.flush()
            os.fsync(stream.fileno())

        os.replace(temporary, target)

    except Exception:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        raise

    return {
        "output_file": str(target),
        "size_bytes": target.stat().st_size,
        "write_complete": True,
    }
