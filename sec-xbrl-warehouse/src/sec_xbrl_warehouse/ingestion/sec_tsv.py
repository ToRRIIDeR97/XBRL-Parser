from __future__ import annotations

import csv
import zipfile
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from pathlib import Path
from typing import Any

import pyarrow as pa

from sec_xbrl_warehouse.domain.enums import SEC_TABLE_LOAD_ORDER, SecTable
from sec_xbrl_warehouse.exceptions import ArtifactIntegrityError, SchemaDriftError
from sec_xbrl_warehouse.infrastructure.storage.arrow_schemas import sec_typed_schema

# CSV counts Unicode characters; the per-row UTF-8 byte budget is enforced separately.
SEC_CSV_FIELD_LIMIT = 32 * 1024**2

SEC_HEADERS: dict[SecTable, tuple[str, ...]] = {
    SecTable.SUB: (
        "adsh",
        "cik",
        "name",
        "sic",
        "countryba",
        "stprba",
        "cityba",
        "zipba",
        "bas1",
        "bas2",
        "baph",
        "countryma",
        "stprma",
        "cityma",
        "zipma",
        "mas1",
        "mas2",
        "countryinc",
        "stprinc",
        "ein",
        "former",
        "changed",
        "afs",
        "wksi",
        "fye",
        "form",
        "period",
        "fy",
        "fp",
        "filed",
        "accepted",
        "prevrpt",
        "detail",
        "instance",
        "nciks",
        "aciks",
        "pubfloatusd",
        "floatdate",
        "floataxis",
        "floatmems",
    ),
    SecTable.TAG: (
        "tag",
        "version",
        "custom",
        "abstract",
        "datatype",
        "iord",
        "crdr",
        "tlabel",
        "doc",
    ),
    SecTable.DIM: ("dimh", "segments", "segt"),
    SecTable.NUM: (
        "adsh",
        "tag",
        "version",
        "ddate",
        "qtrs",
        "uom",
        "dimh",
        "iprx",
        "value",
        "footnote",
        "footlen",
        "dimn",
        "coreg",
        "durp",
        "datp",
        "dcml",
    ),
    SecTable.TXT: (
        "adsh",
        "tag",
        "version",
        "ddate",
        "qtrs",
        "iprx",
        "lang",
        "dcml",
        "durp",
        "datp",
        "dimh",
        "dimn",
        "coreg",
        "escaped",
        "srclen",
        "txtlen",
        "footnote",
        "footlen",
        "context",
        "value",
    ),
    SecTable.REN: (
        "adsh",
        "report",
        "rfile",
        "menucat",
        "shortname",
        "longname",
        "roleuri",
        "parentroleuri",
        "parentreport",
        "ultparentrpt",
    ),
    SecTable.PRE: (
        "adsh",
        "report",
        "line",
        "stmt",
        "inpth",
        "tag",
        "version",
        "prole",
        "plabel",
        "negating",
    ),
    SecTable.CAL: ("adsh", "grp", "arc", "negative", "ptag", "pversion", "ctag", "cversion"),
}

SEC_HEADER_ALIASES: dict[SecTable, dict[str, str]] = {
    SecTable.DIM: {"dimhash": "dimh"},
}


@lru_cache(maxsize=8)
def _source_batch_schema(table: SecTable) -> pa.Schema:
    return pa.schema([pa.field(name, pa.string(), nullable=True) for name in SEC_HEADERS[table]])


@dataclass(frozen=True, slots=True)
class ZipManifest:
    members: dict[SecTable, str]
    ignored_members: tuple[str, ...]


class SecTsvBatchReader:
    """Bounded-memory reader for tab-delimited SEC bulk ZIP members."""

    def __init__(self, batch_rows: int = 50_000, batch_bytes: int = 32 * 1024**2) -> None:
        if batch_rows <= 0 or batch_bytes <= 0:
            raise ValueError("Batch budgets must be positive")
        self.batch_rows = batch_rows
        self.batch_bytes = batch_bytes

    def validate_manifest(self, archive: zipfile.ZipFile) -> ZipManifest:
        by_stem: dict[str, list[str]] = {}
        for name in archive.namelist():
            if name.endswith("/"):
                continue
            stem = Path(name).stem.lower()
            by_stem.setdefault(stem, []).append(name)

        members: dict[SecTable, str] = {}
        for table in SEC_TABLE_LOAD_ORDER:
            matches = by_stem.get(table.value, [])
            if len(matches) != 1:
                raise ArtifactIntegrityError(
                    f"Expected exactly one {table.value}.txt member, found {matches}"
                )
            members[table] = matches[0]
        ignored = tuple(
            name
            for names in by_stem.values()
            for name in names
            if Path(name).stem.lower() not in {t.value for t in SecTable}
        )
        return ZipManifest(members=members, ignored_members=ignored)

    def validate_header(self, table: SecTable, actual: list[str] | tuple[str, ...] | None) -> None:
        aliases = SEC_HEADER_ALIASES.get(table, {})
        normalized = [
            aliases.get(name, name)
            for column in (actual or [])
            if (name := column.removeprefix("\ufeff").strip().lower())
        ]
        expected = list(SEC_HEADERS[table])
        if normalized != expected:
            missing = [name for name in expected if name not in normalized]
            unknown = [name for name in normalized if name not in expected]
            raise SchemaDriftError(
                f"{table.value}.txt header changed; missing={missing}, unknown={unknown}, "
                f"expected_order={expected}, actual_order={normalized}"
            )

    def iter_batches(self, zip_path: Path, table: SecTable) -> Iterator[pa.RecordBatch]:
        """Yield raw UTF-8 string batches from one member.

        Each batch carries ``sec_table``/``source_start_line`` metadata. The
        loader passes these to `coerce_sec_batch` for strict typed conversion.
        """
        # Use one fixed process-wide ceiling so concurrent readers agree on the limit.
        csv.field_size_limit(SEC_CSV_FIELD_LIMIT)
        with zipfile.ZipFile(zip_path) as archive:
            manifest = self.validate_manifest(archive)
            member_name = manifest.members[table]
            with archive.open(member_name, "r") as binary:
                text = bounded_tsv_lines(
                    binary, self.batch_bytes, member_name, len(SEC_HEADERS[table])
                )
                reader = csv.reader(text, delimiter="\t", strict=True)
                try:
                    header = next(reader, None)
                    if header is None:
                        raise SchemaDriftError(f"Missing header in {member_name}")
                    self.validate_header(table, header)
                    aliases = SEC_HEADER_ALIASES.get(table, {})
                    keys = [aliases.get(name, name) for name in header]
                    width = len(header)
                    rows: list[dict[str, str | None]] = []
                    batch_size = 0
                    start_line = 0
                    previous_line = reader.line_num
                    for fields in reader:
                        if not fields:
                            continue
                        source_line = previous_line + 1
                        previous_line = reader.line_num
                        if len(fields) > width:
                            raise SchemaDriftError(
                                f"Extra fields in {member_name} at source line {source_line}"
                            )
                        row_values: Sequence[str | None] = fields
                        if len(fields) < width:
                            row_values = [*fields, *((None,) * (width - len(fields)))]
                        normalized: dict[str, str | None] = {}
                        row_size = 0
                        for key, value in zip(keys, row_values, strict=True):
                            if value == "" or value == "\\N":
                                value = None
                            elif value is not None:
                                row_size += (
                                    len(value) if value.isascii() else len(value.encode("utf-8"))
                                )
                            normalized[key] = value
                        if row_size > self.batch_bytes:
                            raise ArtifactIntegrityError(
                                f"Row exceeds byte budget in {member_name} at line {source_line}"
                            )
                        if rows and batch_size + row_size > self.batch_bytes:
                            yield self._raw_batch(table, member_name, rows, start_line)
                            rows, batch_size = [], 0
                        if not rows:
                            start_line = source_line
                        rows.append(normalized)
                        batch_size += row_size
                        if len(rows) >= self.batch_rows:
                            yield self._raw_batch(table, member_name, rows, start_line)
                            rows = []
                            batch_size = 0
                    if rows:
                        yield self._raw_batch(table, member_name, rows, start_line)
                except csv.Error as exc:
                    raise ArtifactIntegrityError(
                        f"Invalid TSV in {member_name} near source line "
                        f"{reader.line_num}: {exc} "
                        f"(field limit {SEC_CSV_FIELD_LIMIT} characters)"
                    ) from exc

    @staticmethod
    def _raw_batch(
        table: SecTable,
        member_name: str,
        rows: list[dict[str, str | None]],
        start_line: int,
    ) -> pa.RecordBatch:
        batch = pa.RecordBatch.from_pylist(rows, schema=_source_batch_schema(table))
        return batch.replace_schema_metadata(
            {
                "sec_table": table.value,
                "source_member": member_name,
                "source_start_line": str(start_line),
                "source_rows": str(len(rows)),
            }
        )


def coerce_sec_batch(
    table: SecTable,
    rows: list[dict[str, str | None]],
    *,
    start_line: int,
) -> pa.RecordBatch:
    """Convert source strings into a typed Arrow batch matching `sec_typed_schema`.

    - SEC dates parse as ``YYYYMMDD``; `accepted` as ``YYYYMMDDHHMMSS`` (UTC).
    - Flags parse only from 0/1; integers carry range checks.
    - NUM retains the lexical value as `value_raw` and a Decimal256-compatible
      `value_decimal`; parsing never passes through binary floating point.
    - A malformed cell raises `SchemaDriftError` naming table, source line,
      column, and lexical value.
    """
    converted = coerce_sec_rows(table, rows, start_line=start_line)
    batch = pa.RecordBatch.from_pylist(converted, schema=sec_typed_schema(table))
    return batch.replace_schema_metadata(
        {
            "sec_table": table.value,
            "source_start_line": str(start_line),
            "source_rows": str(len(rows)),
        }
    )


def coerce_sec_rows(
    table: SecTable,
    rows: list[dict[str, str | None]],
    *,
    start_line: int,
) -> list[dict[str, Any]]:
    converter = _CONVERTERS[table]
    return [converter(row, start_line + index) for index, row in enumerate(rows)]


@lru_cache(maxsize=8192)
def _date_from_text(text: str) -> date:
    if len(text) == 8 and text.isdigit():
        return date(int(text[:4]), int(text[4:6]), int(text[6:]))
    return date.fromisoformat(text[:10])


@lru_cache(maxsize=8192)
def _accepted_from_text(text: str) -> datetime:
    if len(text) == 14 and text.isdigit():
        return datetime(
            int(text[:4]),
            int(text[4:6]),
            int(text[6:8]),
            int(text[8:10]),
            int(text[10:12]),
            int(text[12:14]),
            tzinfo=UTC,
        )
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def _field_error(line: int, name: str, raw: str | None, exc: Exception) -> SchemaDriftError:
    return SchemaDriftError(f"Malformed row at source line {line}, column {name}={raw!r}: {exc}")


def _field_str(raw: str | None) -> str | None:
    if raw is None or raw == "" or raw == "\\N":
        return None
    return raw


def _field_int(
    raw: str | None,
    name: str,
    line: int,
    *,
    required: bool = True,
    low: int | None = None,
    high: int | None = None,
) -> int | None:
    if raw is None or raw == "" or raw == "\\N":
        if required:
            raise _field_error(line, name, raw, ValueError("required integer column is empty"))
        return None
    try:
        value = int(raw)
    except ValueError as exc:
        raise _field_error(line, name, raw, ValueError(f"integer value {raw!r}")) from exc
    if low is not None and value < low:
        raise _field_error(line, name, raw, ValueError(f"integer {value} below minimum {low}"))
    if high is not None and value > high:
        raise _field_error(line, name, raw, ValueError(f"integer {value} above maximum {high}"))
    return value


def _field_flag(raw: str | None, name: str, line: int) -> int | None:
    return _field_int(raw, name, line, low=0, high=1)


def _field_date(raw: str | None, name: str, line: int) -> date | None:
    if raw is None or raw == "" or raw == "\\N":
        return None
    try:
        return _date_from_text(raw)
    except (ValueError, OverflowError) as exc:
        raise _field_error(line, name, raw, ValueError(f"date value {raw!r}")) from exc


def _field_accepted(raw: str | None, name: str, line: int) -> datetime | None:
    if raw is None or raw == "" or raw == "\\N":
        return None
    try:
        return _accepted_from_text(raw)
    except ValueError as exc:
        raise _field_error(line, name, raw, ValueError(f"datetime value {raw!r}")) from exc


def _field_decimal(raw: str | None, name: str, line: int) -> Decimal | None:
    if raw is None or raw == "" or raw == "\\N":
        return None
    try:
        return Decimal(raw)
    except (InvalidOperation, ValueError) as exc:
        raise _field_error(line, name, raw, ValueError(f"decimal value {raw!r}")) from exc


def _field_float(raw: str | None, name: str, line: int) -> float | None:
    if raw is None or raw == "" or raw == "\\N":
        return None
    try:
        return float(raw)
    except ValueError as exc:
        raise _field_error(line, name, raw, ValueError(f"float value {raw!r}")) from exc


def _convert_sub(row: dict[str, str | None], line: int) -> dict[str, Any]:
    return {
        "adsh": _field_str(row.get("adsh")),
        "cik": _field_int(row.get("cik"), "cik", line),
        "name": _field_str(row.get("name")),
        "sic": _field_int(row.get("sic"), "sic", line, required=False),
        "countryba": _field_str(row.get("countryba")),
        "stprba": _field_str(row.get("stprba")),
        "cityba": _field_str(row.get("cityba")),
        "zipba": _field_str(row.get("zipba")),
        "bas1": _field_str(row.get("bas1")),
        "bas2": _field_str(row.get("bas2")),
        "baph": _field_str(row.get("baph")),
        "countryma": _field_str(row.get("countryma")),
        "stprma": _field_str(row.get("stprma")),
        "cityma": _field_str(row.get("cityma")),
        "zipma": _field_str(row.get("zipma")),
        "mas1": _field_str(row.get("mas1")),
        "mas2": _field_str(row.get("mas2")),
        "countryinc": _field_str(row.get("countryinc")),
        "stprinc": _field_str(row.get("stprinc")),
        "ein": _field_str(row.get("ein")),
        "former": _field_str(row.get("former")),
        "changed": _field_date(row.get("changed"), "changed", line),
        "afs": _field_str(row.get("afs")),
        "wksi": _field_flag(row.get("wksi"), "wksi", line),
        "fye": _field_str(row.get("fye")),
        "form": _field_str(row.get("form")),
        "period": _field_date(row.get("period"), "period", line),
        "fy": _field_int(row.get("fy"), "fy", line, required=False),
        "fp": _field_str(row.get("fp")),
        "filed": _field_date(row.get("filed"), "filed", line),
        "accepted": _field_accepted(row.get("accepted"), "accepted", line),
        "prevrpt": _field_flag(row.get("prevrpt"), "prevrpt", line),
        "detail": _field_flag(row.get("detail"), "detail", line),
        "instance": _field_str(row.get("instance")),
        "nciks": _field_int(row.get("nciks"), "nciks", line, required=False),
        "aciks": _field_str(row.get("aciks")),
        "pubfloatusd": _field_decimal(row.get("pubfloatusd"), "pubfloatusd", line),
        "floatdate": _field_date(row.get("floatdate"), "floatdate", line),
        "floataxis": _field_str(row.get("floataxis")),
        "floatmems": _field_int(row.get("floatmems"), "floatmems", line, required=False),
    }


def _convert_tag(row: dict[str, str | None], line: int) -> dict[str, Any]:
    return {
        "tag": _field_str(row.get("tag")),
        "version": _field_str(row.get("version")),
        "custom": _field_flag(row.get("custom"), "custom", line),
        "abstract": _field_flag(row.get("abstract"), "abstract", line),
        "datatype": _field_str(row.get("datatype")),
        "iord": _field_str(row.get("iord")),
        "crdr": _field_str(row.get("crdr")),
        "tlabel": _field_str(row.get("tlabel")),
        "doc": _field_str(row.get("doc")),
    }


def _convert_dim(row: dict[str, str | None], line: int) -> dict[str, Any]:
    return {
        "dimh": _field_str(row.get("dimh")) or "0" * 32,
        "segments": _field_str(row.get("segments")),
        "segt": _field_flag(row.get("segt"), "segt", line),
    }


def _convert_num(row: dict[str, str | None], line: int) -> dict[str, Any]:
    value = row.get("value")
    return {
        "adsh": _field_str(row.get("adsh")),
        "tag": _field_str(row.get("tag")),
        "version": _field_str(row.get("version")),
        "ddate": _field_date(row.get("ddate"), "ddate", line),
        "qtrs": _field_int(row.get("qtrs"), "qtrs", line),
        "uom": _field_str(row.get("uom")),
        "dimh": _field_str(row.get("dimh")) or "0" * 32,
        "iprx": _field_int(row.get("iprx"), "iprx", line),
        "value_raw": _field_str(value),
        "value_decimal": _field_decimal(value, "value", line),
        "footnote": _field_str(row.get("footnote")),
        "footlen": _field_int(row.get("footlen"), "footlen", line),
        "dimn": _field_int(row.get("dimn"), "dimn", line),
        "coreg": _field_str(row.get("coreg")),
        "durp": _field_float(row.get("durp"), "durp", line),
        "datp": _field_float(row.get("datp"), "datp", line),
        "dcml": _field_int(row.get("dcml"), "dcml", line),
    }


def _convert_txt(row: dict[str, str | None], line: int) -> dict[str, Any]:
    return {
        "adsh": _field_str(row.get("adsh")),
        "tag": _field_str(row.get("tag")),
        "version": _field_str(row.get("version")),
        "ddate": _field_date(row.get("ddate"), "ddate", line),
        "qtrs": _field_int(row.get("qtrs"), "qtrs", line),
        "iprx": _field_int(row.get("iprx"), "iprx", line),
        "lang": _field_str(row.get("lang")),
        "dcml": _field_int(row.get("dcml"), "dcml", line),
        "durp": _field_float(row.get("durp"), "durp", line),
        "datp": _field_float(row.get("datp"), "datp", line),
        "dimh": _field_str(row.get("dimh")),
        "dimn": _field_int(row.get("dimn"), "dimn", line, required=False),
        "coreg": _field_str(row.get("coreg")),
        "escaped": _field_int(row.get("escaped"), "escaped", line),
        "srclen": _field_int(row.get("srclen"), "srclen", line),
        "txtlen": _field_int(row.get("txtlen"), "txtlen", line, required=False),
        "footnote": _field_str(row.get("footnote")),
        "footlen": _field_int(row.get("footlen"), "footlen", line, required=False),
        "context": _field_str(row.get("context")),
        "value": _field_str(row.get("value")),
    }


def _convert_ren(row: dict[str, str | None], line: int) -> dict[str, Any]:
    return {
        "adsh": _field_str(row.get("adsh")),
        "report": _field_int(row.get("report"), "report", line),
        "rfile": _field_str(row.get("rfile")),
        "menucat": _field_str(row.get("menucat")),
        "shortname": _field_str(row.get("shortname")),
        "longname": _field_str(row.get("longname")),
        "roleuri": _field_str(row.get("roleuri")),
        "parentroleuri": _field_str(row.get("parentroleuri")),
        "parentreport": _field_int(row.get("parentreport"), "parentreport", line, required=False),
        "ultparentrpt": _field_int(row.get("ultparentrpt"), "ultparentrpt", line, required=False),
    }


def _convert_pre(row: dict[str, str | None], line: int) -> dict[str, Any]:
    return {
        "adsh": _field_str(row.get("adsh")),
        "report": _field_int(row.get("report"), "report", line),
        "line": _field_int(row.get("line"), "line", line),
        "stmt": _field_str(row.get("stmt")),
        "inpth": _field_flag(row.get("inpth"), "inpth", line),
        "tag": _field_str(row.get("tag")),
        "version": _field_str(row.get("version")),
        "prole": _field_str(row.get("prole")),
        "plabel": _field_str(row.get("plabel")),
        "negating": _field_flag(row.get("negating"), "negating", line),
    }


def _convert_cal(row: dict[str, str | None], line: int) -> dict[str, Any]:
    return {
        "adsh": _field_str(row.get("adsh")),
        "grp": _field_int(row.get("grp"), "grp", line),
        "arc": _field_int(row.get("arc"), "arc", line),
        "negative": _field_int(row.get("negative"), "negative", line, low=-1, high=1),
        "ptag": _field_str(row.get("ptag")),
        "pversion": _field_str(row.get("pversion")),
        "ctag": _field_str(row.get("ctag")),
        "cversion": _field_str(row.get("cversion")),
    }


_CONVERTERS: dict[SecTable, Callable[[dict[str, str | None], int], dict[str, Any]]] = {
    SecTable.SUB: _convert_sub,
    SecTable.TAG: _convert_tag,
    SecTable.DIM: _convert_dim,
    SecTable.NUM: _convert_num,
    SecTable.TXT: _convert_txt,
    SecTable.REN: _convert_ren,
    SecTable.PRE: _convert_pre,
    SecTable.CAL: _convert_cal,
}


def bounded_tsv_lines(binary: Any, budget: int, member: str, columns: int) -> Iterator[str]:
    # Bound logical records before csv allocates fields; quoted tabs are content.
    limit = budget + 3 * columns + 5  # separators, enclosing quotes, BOM and CRLF
    line_number = 0
    size, fields = 0, 1
    quoted, field_start = False, True
    while raw := binary.readline(limit + 1):
        line_number += 1
        size += len(raw)
        if size > limit:
            raise ArtifactIntegrityError(
                f"Row exceeds byte budget in {member} at line {line_number}"
            )
        if not quoted and b'"' not in raw:
            if fields + raw.count(b"\t") > columns:
                raise SchemaDriftError(f"Extra fields in {member} at source line {line_number}")
            yield raw.decode("utf-8-sig" if line_number == 1 else "utf-8")
            size, fields, field_start = 0, 1, True
            continue
        position = 3 if line_number == 1 and raw.startswith(b"\xef\xbb\xbf") else 0
        while position < len(raw):
            if field_start:
                field_start = False
                if raw[position : position + 1] == b'"':
                    quoted = True
                    position += 1
            if quoted:
                end = raw.find(b'"', position)
                if end < 0:
                    break
                position = end + 1
                if raw[position : position + 1] == b'"':
                    position += 1  # escaped quote; remain inside the field
                    continue
                quoted = False
            else:
                end = raw.find(b"\t", position)
                if end < 0:
                    break
                fields += 1
                if fields > columns:
                    raise SchemaDriftError(f"Extra fields in {member} at source line {line_number}")
                position, field_start = end + 1, True
        yield raw.decode("utf-8-sig" if line_number == 1 else "utf-8")
        if not quoted:
            size, fields, field_start = 0, 1, True
