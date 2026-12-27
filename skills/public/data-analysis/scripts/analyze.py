"""
Data Analysis Script using DuckDB.

Analyzes Excel (.xlsx/.xls) and CSV files using DuckDB's in-process SQL engine.
Supports schema inspection, SQL queries, statistical summaries, and result export.
"""

import argparse
import codecs
import glob
import hashlib
import json
import logging
import math
import os
import re
import shutil
import sys
import tempfile
import uuid
from collections import Counter
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path

logging.basicConfig(level=logging.INFO, format="%(message)s")
logger = logging.getLogger(__name__)

try:
    import duckdb

    # Capture these before callers (and tests) can substitute the module name.
    _duckdb_extract_statements = getattr(duckdb, "extract_statements", None)
    _DuckDBStatementType = getattr(duckdb, "StatementType", None)
    # DuckDB 2.x con.sql() returns a relation for every statement (including
    # DDL/DML counts and RETURNING); 1.x returns None for statements without a
    # query result.
    _DUCKDB_COMMAND_RELATIONS = int(duckdb.__version__.split(".", 1)[0]) >= 2
except ImportError:
    raise SystemExit(
        "Missing duckdb. Prepare this Python environment with: python -m pip install duckdb openpyxl"
    ) from None

try:
    import openpyxl  # noqa: F401
except ImportError:
    raise SystemExit(
        "Missing openpyxl. Prepare this Python environment with: python -m pip install duckdb openpyxl"
    ) from None

# Cache directory for persistent DuckDB databases
CACHE_DIR = os.path.join(tempfile.gettempdir(), ".data-analysis-cache")


class ExportOverInputError(ValueError):
    """The export destination refers to one of the source files."""


def compute_files_hash(files: list[str]) -> str:
    """Hash the ordered names and contents that determine the loaded table map."""
    # Older generations could silently omit a requested input.
    hasher = hashlib.sha256(b"data-analysis-inputs-v3\0")
    for file_path in files:
        name = os.fsencode(os.path.basename(file_path))
        hasher.update(len(name).to_bytes(8, "big"))
        hasher.update(name)
        extension = os.path.splitext(file_path)[1].lower()
        if extension == ".csv":
            # Older imports could take rows from a glob match or values from Hive paths.
            hasher.update(b"literal-csv-path-v2\0")
        elif extension == ".xls":
            # Rebuild legacy caches that might have dropped a mixed-type sheet.
            hasher.update(b"legacy-xls-v2\0")
        file_hasher = hashlib.sha256()
        try:
            with open(file_path, "rb") as f:
                while chunk := f.read(8192):
                    file_hasher.update(chunk)
        except OSError:
            # Keep unreadable paths distinct, including POSIX surrogate escapes.
            hasher.update(b"missing\0")
            file_hasher = hashlib.sha256(os.fsencode(file_path))
        else:
            hasher.update(b"readable\0")
        # Fixed-width digests preserve file boundaries, even for empty files.
        hasher.update(file_hasher.digest())
    return hasher.hexdigest()


def _open_cached_generation(root: Path, files_hash: str):
    """Open one complete generation; invalid cache entries are ordinary misses."""
    con = None
    try:
        manifest = json.loads((root / f"{files_hash}.json").read_text(encoding="utf-8"))
        if (
            not isinstance(manifest, dict)
            or type(manifest.get("format")) is not int
            or manifest["format"] != 1
        ):
            return None
        generation = manifest.get("generation")
        table_map = manifest.get("table_map")
        if not isinstance(generation, str) or not re.fullmatch(
            rf"{files_hash}\.[0-9a-f]{{32}}", generation
        ):
            return None
        if (
            not isinstance(table_map, dict)
            or not table_map
            or not all(
                isinstance(k, str) and isinstance(v, str) and k and v
                for k, v in table_map.items()
            )
        ):
            return None
        aliases = {name.casefold() for name in table_map}
        targets = {name.casefold() for name in table_map.values()}
        if len(aliases) != len(table_map) or len(targets) != len(table_map):
            return None
        if any(
            alias.casefold() in targets and alias.casefold() != target.casefold()
            for alias, target in table_map.items()
        ):
            return None
        directory = root / generation
        database = directory / "data.duckdb"
        if directory.is_symlink() or database.is_symlink():
            return None
        con = duckdb.connect(str(database), read_only=True)
        physical_tables = {
            row[0].casefold()
            for row in con.execute(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = 'main' AND table_type = 'BASE TABLE' "
                "AND table_catalog = current_database()"
            ).fetchall()
        }
        if targets != physical_tables:
            raise ValueError("Cached table map does not match its database")
        for table in table_map.values():
            quoted = '"' + table.replace('"', '""') + '"'
            con.execute(f"SELECT * FROM main.{quoted} LIMIT 0")
        return con, table_map
    except (OSError, ValueError, duckdb.Error):
        if con is not None:
            con.close()
        logger.debug("Ignoring unreadable analysis cache", exc_info=True)
        return None
    except BaseException:
        if con is not None:
            con.close()
        raise


@contextmanager
def _prepare_cache_manifest(
    root: Path, generation: str, table_map: dict[str, str]
) -> Iterator[str]:
    """Write and flush a private manifest before its atomic publication."""
    fd, temporary = tempfile.mkstemp(prefix=".manifest-", suffix=".tmp", dir=root)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(
                {"format": 1, "generation": generation, "table_map": table_map},
                handle,
                ensure_ascii=False,
            )
            handle.flush()
            os.fsync(handle.fileno())
        yield temporary
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


@contextmanager
def open_analysis_cache(files: list[str]):
    """Own a read-only analysis connection backed by an immutable generation."""
    files_hash = compute_files_hash(files)
    root = Path(CACHE_DIR) / "generations-v1"
    root.mkdir(parents=True, exist_ok=True)
    cached = _open_cached_generation(root, files_hash)
    if cached is not None:
        con, table_map = cached
        logger.info("Cache hit! Using complete cached generation")
        try:
            yield con, table_map
        finally:
            con.close()
        return

    generation = f"{files_hash}.{uuid.uuid4().hex}"
    directory = root / generation
    directory.mkdir(mode=0o700)
    database = directory / "data.duckdb"
    con = None
    possibly_published = False
    try:
        logger.info("Loading files into a private cache generation...")
        con = duckdb.connect(str(database))
        table_map = load_files(con, files)
        if not table_map:
            logger.error("No tables were loaded. Check file paths and formats.")
            raise SystemExit(1)
        con.close()
        con = None
        # Never expose a database still owned by a writer, including the first
        # invocation's analysis action. Other processes may already be readers.
        con = duckdb.connect(str(database), read_only=True)
        destination = root / f"{files_hash}.json"
        with _prepare_cache_manifest(root, generation, table_map) as temporary:
            # Replacement may succeed before an interruption reaches Python.
            possibly_published = True
            try:
                os.replace(temporary, destination)
            except BaseException:
                # A successful replacement consumes this unique source even
                # if a concurrent builder has since replaced the destination.
                if os.path.exists(temporary):
                    possibly_published = False
                raise
        logger.info("Loaded %s table(s): %s", len(table_map), ", ".join(table_map))
        yield con, table_map
    finally:
        if con is not None:
            con.close()
        if not possibly_published:
            shutil.rmtree(directory)


def sanitize_table_name(name: str) -> str:
    """Sanitize a sheet/file name into a valid SQL table name."""
    sanitized = re.sub(r"[^\w]", "_", name)
    if sanitized and sanitized[0].isdigit():
        sanitized = f"t_{sanitized}"
    return sanitized


def _quote_identifier(name: str) -> str:
    """Quote a SQL identifier, including embedded double quotes."""
    return '"' + name.replace('"', '""') + '"'


def _allocate_table_names(name: str, table_map: dict[str, str]) -> tuple[str, str]:
    """Keep lookup aliases and SQL names unique, including case-only collisions."""
    reserved = {n.casefold() for n in (*table_map.keys(), *table_map.values())}
    base = sanitize_table_name(name)
    table_name = base
    counter = 1
    while table_name.casefold() in reserved:
        table_name = f"{base}_{counter}"
        counter += 1
    # An original name must never redirect an earlier canonical SQL name.
    alias = table_name if name.casefold() in reserved else name
    return alias, table_name


def load_files(con: duckdb.DuckDBPyConnection, files: list[str]) -> dict[str, str]:
    """
    Load Excel/CSV files into DuckDB tables.

    Returns unique lookup aliases mapped to their canonical SQL table names.
    """
    table_map: dict[str, str] = {}

    for file_path in files:
        if not os.path.exists(file_path):
            raise ValueError(f"File not found: {file_path}")

        ext = os.path.splitext(file_path)[1].lower()

        if ext in (".xlsx", ".xls"):
            _load_excel(con, file_path, table_map)
        elif ext == ".csv":
            _load_csv(con, file_path, table_map)
        else:
            raise ValueError(f"Unsupported file format: {ext} ({file_path})")

    return table_map


def _load_excel(
    con: duckdb.DuckDBPyConnection, file_path: str, table_map: dict[str, str]
) -> None:
    """Load all sheets from an Excel file into DuckDB tables."""
    if os.path.splitext(file_path)[1].lower() == ".xls":
        _load_legacy_excel(con, file_path, table_map)
        return

    con.execute("INSTALL spatial; LOAD spatial;")
    import openpyxl

    wb = openpyxl.load_workbook(file_path, read_only=True, data_only=True)
    sheet_names = wb.sheetnames
    wb.close()

    for sheet_name in sheet_names:
        alias, table_name = _allocate_table_names(sheet_name, table_map)

        try:
            con.execute(
                f"""
                CREATE TABLE {_quote_identifier(table_name)} AS
                SELECT * FROM st_read(
                    ?,
                    layer = ?,
                    open_options = ['HEADERS=FORCE', 'FIELD_TYPES=AUTO']
                )
            """,
                [file_path, sheet_name],
            )
            table_map[alias] = table_name
            row_count = con.execute(
                f"SELECT COUNT(*) FROM {_quote_identifier(table_name)}"
            ).fetchone()[0]
            logger.info(
                f"  Loaded sheet '{sheet_name}' -> table '{table_name}' ({row_count} rows)"
            )
        except Exception as e:
            logger.warning(f"  Failed to load sheet '{sheet_name}': {e}")


def _load_legacy_excel(
    con: duckdb.DuckDBPyConnection, file_path: str, table_map: dict[str, str]
) -> None:
    """Read BIFF workbooks with xlrd through pandas, preserving inferred types."""
    try:
        import pandas
        import xlrd  # noqa: F401 -- check the optional engine before opening a file
    except ImportError:
        raise SystemExit(
            "Legacy .xls analysis requires pandas and xlrd. Prepare this Python "
            "environment with: python -m pip install pandas xlrd"
        ) from None

    try:
        workbook = pandas.ExcelFile(file_path, engine="xlrd")
    except Exception as exc:
        logger.warning(f"  Failed to load workbook '{file_path}': {exc}")
        return

    with workbook:
        for sheet_name in workbook.sheet_names:
            alias, table_name = _allocate_table_names(sheet_name, table_map)
            try:
                # Preserve literal strings such as "NA" and "00123"; only
                # empty cells become nulls before DuckDB infers column types.
                frame = workbook.parse(
                    sheet_name, dtype=object, keep_default_na=False, na_values=[""]
                )
                if frame.columns.empty:
                    logger.warning(f"  Skipping empty sheet '{sheet_name}'")
                    continue
                for column_name, column in frame.items():
                    # Excel permits unrelated cell types in the same column.
                    # Normalize those columns before DuckDB chooses a SQL type.
                    kind = pandas.api.types.infer_dtype(column, skipna=True)
                    if kind in ("mixed", "mixed-integer"):
                        frame[column_name] = column.map(str, na_action="ignore")
                original_sample = con.execute(
                    "SELECT current_setting('pandas_analyze_sample')"
                ).fetchone()[0]
                try:
                    # Infer compatible types from all rows, including rare values.
                    con.execute(
                        "SET pandas_analyze_sample = ?",
                        [max(original_sample, len(frame))],
                    )
                    con.from_df(frame).create(table_name)
                finally:
                    con.execute("SET pandas_analyze_sample = ?", [original_sample])
                table_map[alias] = table_name
                logger.info(
                    f"  Loaded sheet '{sheet_name}' -> table '{table_name}' ({len(frame)} rows)"
                )
            except Exception as e:
                logger.warning(f"  Failed to load sheet '{sheet_name}': {e}")


@contextmanager
def _csv_source(file_path: str):
    """Give DuckDB one local file, even when its name looks like a glob."""
    path = str(Path(file_path).absolute())
    pattern = glob.escape(path)
    if pattern == path:
        yield path
    elif int(duckdb.__version__.split(".")[0]) >= 2:
        # DuckDB accepts a list of explicit file entries without expanding globs.
        yield [{"filename": path}]
    elif os.name == "nt" or "\\" not in path:
        yield pattern
    else:
        # Older glob readers split even POSIX filenames on literal backslashes.
        with tempfile.TemporaryDirectory() as directory:
            alias = Path(directory) / "input.csv"
            try:
                alias.symlink_to(path)
            except OSError:
                shutil.copyfile(path, alias)
            yield glob.escape(str(alias))


def _load_csv(
    con: duckdb.DuckDBPyConnection, file_path: str, table_map: dict[str, str]
) -> None:
    """Load a CSV file into a DuckDB table."""
    base_name = os.path.splitext(os.path.basename(file_path))[0]
    alias, table_name = _allocate_table_names(base_name, table_map)

    try:
        with _csv_source(file_path) as source:
            con.execute(
                f"CREATE TABLE {_quote_identifier(table_name)} AS SELECT * FROM read_csv_auto(?, hive_partitioning = false)",
                [source],
            )
        table_map[alias] = table_name
        row_count = con.execute(
            f"SELECT COUNT(*) FROM {_quote_identifier(table_name)}"
        ).fetchone()[0]
        logger.info(
            f"  Loaded CSV '{base_name}' -> table '{table_name}' ({row_count} rows)"
        )
    except (duckdb.Error, OSError) as e:
        reason = str(e).strip().split("\n", 1)[0]
        # DuckDB's wording differs between versions, so decode the bytes instead.
        if isinstance(e, duckdb.Error) and _is_readable_non_utf8(file_path):
            reason = (
                "the file is not valid UTF-8. Convert it to UTF-8 (for example, "
                'save it as "CSV UTF-8" in Excel) and run the analysis again.'
            )
        raise ValueError(f"Failed to load CSV '{file_path}': {reason}") from e


def _is_readable_non_utf8(file_path: str) -> bool:
    """Stream the file through a UTF-8 decoder after DuckDB rejected it."""
    decoder = codecs.getincrementaldecoder("utf-8")()
    try:
        with open(file_path, "rb") as handle:
            while chunk := handle.read(1 << 16):
                decoder.decode(chunk)
        decoder.decode(b"", final=True)
    except UnicodeDecodeError:
        return True
    except OSError:
        # Keep DuckDB's original diagnostic when the file cannot be reread.
        return False
    return False


_CONSOLE_ESCAPES = str.maketrans({"\r": r"\r", "\n": r"\n"})


def _console_text(text: str) -> str:
    return text.translate(_CONSOLE_ESCAPES)


def action_inspect(con: duckdb.DuckDBPyConnection, table_map: dict[str, str]) -> str:
    """Inspect the schema of all loaded tables."""
    output_parts = []

    for original_name, table_name in table_map.items():
        output_parts.append(f"\n{'=' * 60}")
        output_parts.append(
            f'Table: {_console_text(original_name)} (SQL name: "{_console_text(table_name)}")'
        )
        output_parts.append(f"{'=' * 60}")

        # Get row count
        row_count = con.execute(
            f"SELECT COUNT(*) FROM {_quote_identifier(table_name)}"
        ).fetchone()[0]
        output_parts.append(f"Rows: {row_count}")

        # Get column info
        columns = con.execute(f"DESCRIBE {_quote_identifier(table_name)}").fetchall()
        output_parts.append(f"\nColumns ({len(columns)}):")
        output_parts.append(f"{'Name':<30} {'Type':<15} {'Nullable'}")
        output_parts.append(f"{'-' * 30} {'-' * 15} {'-' * 8}")
        for col in columns:
            col_name, col_type, nullable = col[0], col[1], col[2]
            output_parts.append(f"{_console_text(col_name):<30} {col_type:<15} {nullable}")

        # Get non-null counts per column
        col_names = [col[0] for col in columns]
        non_null_parts = []
        for c in col_names:
            non_null_parts.append(f"COUNT({_quote_identifier(c)})")
        non_null_sql = (
            f"SELECT {', '.join(non_null_parts)} FROM {_quote_identifier(table_name)}"
        )
        try:
            non_null_counts = con.execute(non_null_sql).fetchone()
            output_parts.append("\nNon-null counts:")
            for i, c in enumerate(col_names):
                output_parts.append(f"  {_console_text(c)}: {non_null_counts[i]} / {row_count}")
        except Exception:
            pass

        # Sample data (first 5 rows)
        output_parts.append("\nSample data (first 5 rows):")
        try:
            sample = con.execute(
                f"SELECT * FROM {_quote_identifier(table_name)} LIMIT 5"
            ).fetchdf()
            output_parts.append(sample.to_string(index=False))
        except Exception:
            sample = con.execute(
                f"SELECT * FROM {_quote_identifier(table_name)} LIMIT 5"
            ).fetchall()
            header = [_console_text(col[0]) for col in columns]
            output_parts.append("  " + " | ".join(header))
            for row in sample:
                output_parts.append("  " + " | ".join(_console_text(str(v)) for v in row))

    result = "\n".join(output_parts)
    print(result)
    return result


def _raise_sql_query_error(error: Exception, con: duckdb.DuckDBPyConnection, table_map: dict[str, str]) -> None:
    error_msg = f"SQL Error: {error}\n\nAvailable tables:\n"
    for orig, tbl in table_map.items():
        cols = con.execute(f"DESCRIBE {_quote_identifier(tbl)}").fetchall()
        col_names = [c[0] for c in cols]
        error_msg += f'  "{tbl}" ({orig}): {", ".join(col_names)}\n'
    raise ValueError(error_msg.rstrip("\n")) from error


def action_query(
    con: duckdb.DuckDBPyConnection,
    sql: str,
    table_map: dict[str, str],
    output_file: str | None = None,
    *,
    input_files: Sequence[str] = (),
) -> str:
    """Execute a SQL query and return/export results."""
    relation = None
    result = None
    rows = None
    try:
        # A previous unfinished result would make con.sql fail while binding a
        # relation; clear it on this connection before running the query.
        con.execute("SELECT 1").fetchall()
        # Let DuckDB resolve identifiers without rewriting SQL literals, column
        # names, comments, or CTEs. Temporary views also work on read-only caches.
        for original_name, table_name in table_map.items():
            if original_name != table_name:
                con.execute(
                    f"CREATE OR REPLACE TEMP VIEW {_quote_identifier(original_name)} "
                    f"AS SELECT * FROM main.{_quote_identifier(table_name)}"
                )
        statements = (
            list(_duckdb_extract_statements(sql))
            if _duckdb_extract_statements is not None
            and _DuckDBStatementType is not None
            else None
        )
        query = sql
        use_relation = _DUCKDB_COMMAND_RELATIONS
        if statements is not None:
            if len(statements) > 1:
                # Run every leading statement once, then validate and fetch the
                # final statement through the relation path below. Let DuckDB
                # execute and discard prefix results internally; a trailing
                # trivial SELECT keeps Python from converting or allocating
                # their rows.
                prefix_sql = ";\n".join(statement.query for statement in statements[:-1])
                con.execute(f"{prefix_sql};\nSELECT 1 WHERE FALSE").fetchall()
            if statements:
                final_statement = statements[-1]
                query = final_statement.query
                use_relation = _DUCKDB_COMMAND_RELATIONS or (
                    final_statement.type == _DuckDBStatementType.SELECT
                )
        if use_relation:
            relation = con.sql(query)
            if relation is None:
                raise ValueError("SQL statement produced no result relation")
            columns = [desc[0] for desc in relation.description]
            column_types = [desc[1] for desc in relation.description]
        else:
            # DuckDB 1.x con.sql() returns None for commands and most non-SELECT
            # statements after executing them; use the cursor path so COPY/CREATE
            # keep their Count result and the statement runs once.
            result = con.execute(query)
            columns = [desc[0] for desc in result.description]
            column_types = [desc[1] for desc in result.description]
    except Exception as e:
        _raise_sql_query_error(e, con, table_map)

    try:
        if relation is not None:
            if (
                output_file
                and os.path.splitext(output_file)[1].lower() == ".json"
                and len(set(columns)) == len(columns)
            ):
                rows = _fetch_rows_with_infinite_map_check(
                    con, relation, columns, column_types
                )
            else:
                rows = relation.fetchall()
        else:
            if (
                output_file
                and os.path.splitext(output_file)[1].lower() == ".json"
                and len(set(columns)) == len(columns)
                and any(_infinite_map_key_type(t) for t in column_types)
            ):
                # DuckDB 1.x cannot probe a non-SELECT cursor result without
                # re-executing the statement; fail closed before fetching it.
                raise ValueError(
                    "JSON export cannot verify infinite MAP keys for this "
                    "statement result before fetching on DuckDB 1.x. "
                    "Use map_entries(<column>) or CAST the MAP keys to VARCHAR."
                )
            rows = result.fetchall()
    except ValueError:
        raise
    except Exception as e:
        _raise_sql_query_error(e, con, table_map)

    # Format output
    if output_file:
        return _export_results(
            columns,
            rows,
            output_file,
            input_files=input_files,
            column_types=column_types,
        )

    # Print as table
    return _format_table(columns, rows)


def _format_table(columns: list[str], rows: list[tuple]) -> str:
    """Format query results as a readable table."""
    if not rows:
        msg = "Query returned 0 rows."
        print(msg)
        return msg

    # Keep each console row on one line and measure the visible escapes.
    columns = [_console_text(str(c)) for c in columns]
    rows = [
        ["NULL" if v is None else _console_text(_text_cell(v)) for v in row]
        for row in rows
    ]

    # Calculate column widths
    col_widths = [len(str(c)) for c in columns]
    for row in rows:
        for i, val in enumerate(row):
            col_widths[i] = max(col_widths[i], len(val))

    # Cap column width
    max_width = 40
    col_widths = [min(w, max_width) for w in col_widths]

    # Build table
    parts = []
    header = " | ".join(str(c).ljust(col_widths[i]) for i, c in enumerate(columns))
    separator = "-+-".join("-" * col_widths[i] for i in range(len(columns)))
    parts.append(header)
    parts.append(separator)
    for row in rows:
        row_str = " | ".join(
            v[:max_width].ljust(col_widths[i]) for i, v in enumerate(row)
        )
        parts.append(row_str)

    parts.append(f"\n({len(rows)} rows)")
    result = "\n".join(parts)
    print(result)
    return result


# Nested text cells (CSV, Markdown, console) share _json_default for DECIMAL but
# not _json_value: that one is the lossless JSON export and raises on non-finite
# floats and colliding MAP keys, while a display cell must always render. It
# also uses isoformat() where a text cell shows the same str() as a top-level one.
def _text_value(value: object) -> object:
    """Convert a nested DuckDB value to JSON-ready data, with text for MAP keys."""
    if isinstance(value, dict):
        # Keys that print the same, possible only with UNION keys, keep the
        # last entry. This is display text; use the JSON export for exact keys.
        return {
            key
            if key is None or isinstance(key, (str, int, float, bool))
            else str(_text_value(key)): _text_value(item)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_text_value(item) for item in value]
    if isinstance(value, (bytes, bytearray)):
        return value.hex()
    if isinstance(value, Decimal):
        try:
            return _json_default(value)
        except ValueError:
            return str(value)
    if isinstance(value, float) and not math.isfinite(value):
        # Bare NaN/Infinity are not valid JSON, so nested cells carry them as strings.
        return "NaN" if math.isnan(value) else ("Infinity" if value > 0 else "-Infinity")
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    # DATE, TIME, TIMESTAMP, INTERVAL, UUID: the text a top-level cell gets.
    return str(value)


def _text_cell(value: object) -> str:
    """Render one result value for CSV, Markdown or the console without Python reprs."""
    if value is None:
        return ""
    if isinstance(value, (list, tuple, dict)):
        return json.dumps(_text_value(value), ensure_ascii=False)
    if isinstance(value, (bytes, bytearray)):
        return value.hex()
    return str(value)


# Keep table escapes and encode inline markup as text. Character references
# avoid producing backslash-bracket pairs that the preview treats as LaTeX.
_MARKDOWN_CELL_ESCAPES = str.maketrans(
    {
        **{char: f"&#{ord(char)};" for char in "*_[]`~$@"},
        "\\": r"\\",
        "|": r"\|",
        "&": "&amp;",
        "<": "&lt;",
        ">": "&gt;",
    }
)
_MARKDOWN_AUTOLINK_PREFIX = re.compile(r"https?:(?=//)|www\.", re.IGNORECASE)


def _markdown_cell(value: object) -> str:
    """Preserve cell text and render only source line breaks as ``<br>``."""
    escaped = _text_cell(value).translate(_MARKDOWN_CELL_ESCAPES)
    # GFM can consume entities verbatim inside a bare autolink. Defer link
    # detection until after entity decoding by escaping the prefix punctuation.
    escaped = _MARKDOWN_AUTOLINK_PREFIX.sub(
        lambda match: f"{match[0][:-1]}&#{ord(match[0][-1])};", escaped
    )
    return escaped.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "<br>")


def _json_default(value: object) -> object:
    """Write DECIMAL results as JSON numbers only when no digits are lost."""
    if isinstance(value, Decimal):
        number = float(value)
        # The shortest float text must still compare equal to the original.
        if Decimal(repr(number)) == value:
            return number
        # Large integers such as -2**63 are exact doubles whose repr is shortened.
        if value == value.to_integral_value() and Decimal(number) == value:
            return int(value)
        raise ValueError(
            f"DECIMAL value {value} cannot be exported as an exact JSON number. "
            "CAST it to DOUBLE to accept rounding, or to VARCHAR to keep every digit."
        )
    return str(value)


_NESTED_TYPE_IDS = ("map", "list", "array", "struct", "tuple", "union")


def _type_children(column_type: object) -> list[tuple[str, object]]:
    try:
        return list(column_type.children)
    except Exception:
        return []


def _lossy_map_key_type(column_type: object) -> str | None:
    """Return a MAP key type, at any depth, whose entries fetchall() can merge."""
    type_id = getattr(column_type, "id", None)
    if type_id not in _NESTED_TYPE_IDS:
        return None
    children = _type_children(column_type)
    # UNION keys that DuckDB keeps apart (1.50 and 1.5) become one equal Python
    # key, and so do TIMESTAMP_NS keys within a microsecond.
    # Python also compares TIMETZ keys like 12:00+01 and 11:00+00 as equal.
    if type_id == "map" and children[0][1].id in ("union", "timestamp_ns", "time with time zone"):
        return str(children[0][1])
    for _, child in children:
        found = _lossy_map_key_type(child)
        if found:
            return found
    return None


_INFINITE_MAP_KEY_TYPES = frozenset(
    {"date", "timestamp", "timestamp_s", "timestamp_ms", "timestamp with time zone"}
)


def _infinite_map_key_type(column_type: object) -> str | None:
    """Return a non-lossy MAP key type whose infinity collides with a boundary."""
    type_id = getattr(column_type, "id", None)
    if type_id not in _NESTED_TYPE_IDS:
        return None
    children = _type_children(column_type)
    if type_id == "map":
        key_type = children[0][1]
        if getattr(key_type, "id", None) in _INFINITE_MAP_KEY_TYPES:
            return str(key_type)
    for _, child in children:
        found = _infinite_map_key_type(child)
        if found:
            return found
    return None


def _quote_sql_string(value: object) -> str:
    return "'" + str(value).replace("'", "''") + "'"


class _InfiniteMapKeyProbeSQL:
    """Build a typed DuckDB predicate for infinite DATE/TIMESTAMP MAP keys."""

    def __init__(self) -> None:
        self._next_variable = 0

    def _variable(self, prefix: str) -> str:
        self._next_variable += 1
        return f"{prefix}_{self._next_variable}"

    def predicate(self, expression: str, column_type: object) -> str | None:
        type_id = getattr(column_type, "id", None)
        children = _type_children(column_type)
        if type_id == "map":
            key_type, value_type = children[0][1], children[1][1]
            parts: list[str] = []
            if getattr(key_type, "id", None) in _INFINITE_MAP_KEY_TYPES:
                key = self._variable("__key")
                parts.append(
                    f"coalesce(list_count(list_filter(map_keys({expression}), "
                    f"lambda {key}: coalesce(isinf({key}), false))), 0) > 0"
                )
            else:
                key = self._variable("__key")
                key_predicate = self.predicate(key, key_type)
                if key_predicate:
                    parts.append(
                        f"coalesce(list_count(list_filter(map_keys({expression}), "
                        f"lambda {key}: coalesce({key_predicate}, false))), 0) > 0"
                    )
            value = self._variable("__value")
            value_predicate = self.predicate(value, value_type)
            if value_predicate:
                parts.append(
                    f"coalesce(list_count(list_filter(map_values({expression}), "
                    f"lambda {value}: coalesce({value_predicate}, false))), 0) > 0"
                )
            if not parts:
                return None
            return parts[0] if len(parts) == 1 else "(" + " OR ".join(parts) + ")"
        if type_id in ("list", "array"):
            child_type = children[0][1]
            item = self._variable("__item")
            item_predicate = self.predicate(item, child_type)
            if not item_predicate:
                return None
            return (
                f"coalesce(list_count(list_filter({expression}, "
                f"lambda {item}: coalesce({item_predicate}, false))), 0) > 0"
            )
        if type_id in ("struct", "tuple"):
            parts = []
            for index, (name, field_type) in enumerate(children, start=1):
                if name:
                    field_expression = (
                        f"struct_extract({expression}, {_quote_sql_string(name)})"
                    )
                else:
                    field_expression = f"struct_extract({expression}, {index})"
                field_predicate = self.predicate(field_expression, field_type)
                if field_predicate:
                    parts.append(f"coalesce({field_predicate}, false)")
            if not parts:
                return None
            return parts[0] if len(parts) == 1 else "(" + " OR ".join(parts) + ")"
        if type_id == "union":
            parts = []
            for name, member_type in children:
                if not name:
                    continue
                member_expression = (
                    f"union_extract({expression}, {_quote_sql_string(name)})"
                )
                member_predicate = self.predicate(member_expression, member_type)
                if member_predicate:
                    parts.append(
                        f"(CASE WHEN union_tag({expression}) = {_quote_sql_string(name)} "
                        f"THEN coalesce({member_predicate}, false) ELSE false END)"
                    )
            if not parts:
                return None
            return parts[0] if len(parts) == 1 else "(" + " OR ".join(parts) + ")"
        return None


def _has_unnamed_fields(column_type: object) -> bool:
    """Whether a type contains a ROW/tuple whose fields have no names."""
    type_id = getattr(column_type, "id", None)
    children = _type_children(column_type)
    if type_id in ("struct", "tuple") and any(not name for name, _ in children):
        return True
    return any(_has_unnamed_fields(child) for _, child in children)


def _has_unnamed_structs(column_type: object) -> bool:
    """Whether a type contains an unnamed STRUCT (DuckDB 1.x ROW)."""
    type_id = getattr(column_type, "id", None)
    children = _type_children(column_type)
    if type_id == "struct" and any(not name for name, _ in children):
        return True
    return any(_has_unnamed_structs(child) for _, child in children)


def _unnamed_field_prefix(children: Sequence[tuple[str, object]]) -> str:
    """Pick synthetic STRUCT field names that do not shadow named siblings."""
    names = {name for name, _ in children if name}
    prefix = "f"
    while any(f"{prefix}{index}" in names for index in range(len(children))):
        prefix += "_"
    return prefix


def _materializable_type_sql(column_type: object) -> str:
    """Describe a type that DuckDB can store in a temporary table."""
    type_id = getattr(column_type, "id", None)
    children = _type_children(column_type)
    if type_id == "struct" and _has_unnamed_structs(column_type):
        prefix = _unnamed_field_prefix(children)
        fields = ", ".join(
            f"{_quote_identifier(name or f'{prefix}{index}')} "
            f"{_materializable_type_sql(child_type)}"
            for index, (name, child_type) in enumerate(children)
        )
        return f"STRUCT({fields})"
    if type_id in ("list", "array") and children and _has_unnamed_structs(column_type):
        return f"{_materializable_type_sql(children[0][1])}[]"
    if type_id == "map" and len(children) >= 2 and _has_unnamed_structs(column_type):
        return (
            f"MAP({_materializable_type_sql(children[0][1])}, "
            f"{_materializable_type_sql(children[1][1])})"
        )
    if type_id == "union" and _has_unnamed_structs(column_type):
        members = ", ".join(
            f"{_quote_identifier(name)} {_materializable_type_sql(child_type)}"
            for name, child_type in children
            if name
        )
        return f"UNION({members})"
    return str(column_type)


def _has_union_with_unnamed_structs(column_type: object) -> bool:
    """Whether a type contains a UNION member that needs tag preservation."""
    type_id = getattr(column_type, "id", None)
    if type_id == "union" and _has_unnamed_structs(column_type):
        return True
    return any(
        _has_union_with_unnamed_structs(child_type)
        for _, child_type in _type_children(column_type)
    )


def _encoded_type_sql(column_type: object) -> str:
    """Describe a temp-table type that preserves unnamed rows and UNION tags."""
    type_id = getattr(column_type, "id", None)
    children = _type_children(column_type)
    if type_id == "union" and _has_unnamed_structs(column_type):
        members = [(name, child_type) for name, child_type in children if name]
        fields = [f"{_quote_identifier('__union_tag')} VARCHAR"]
        fields.extend(
            f"{_quote_identifier(f'__member_{index}')} "
            f"{_encoded_type_sql(child_type)}"
            for index, (_, child_type) in enumerate(members)
        )
        return f"STRUCT({', '.join(fields)})"
    if type_id in ("struct", "tuple") and _has_unnamed_structs(column_type):
        prefix = _unnamed_field_prefix(children)
        fields = ", ".join(
            f"{_quote_identifier(name or f'{prefix}{index}')} "
            f"{_encoded_type_sql(child_type)}"
            for index, (name, child_type) in enumerate(children)
        )
        return f"STRUCT({fields})"
    if type_id in ("list", "array") and children and _has_unnamed_structs(column_type):
        return f"{_encoded_type_sql(children[0][1])}[]"
    if type_id == "map" and len(children) >= 2 and _has_unnamed_structs(column_type):
        return (
            f"MAP({_encoded_type_sql(children[0][1])}, "
            f"{_encoded_type_sql(children[1][1])})"
        )
    return _materializable_type_sql(column_type)


def _materialization_expression(
    expression: str,
    column_type: object,
    counter: list[int],
) -> str:
    """Build SQL that stores unnamed ROWs and the active UNION tag."""
    type_id = getattr(column_type, "id", None)
    children = _type_children(column_type)
    if not _has_union_with_unnamed_structs(column_type):
        return f"CAST({expression} AS {_encoded_type_sql(column_type)})"
    if type_id == "union" and _has_unnamed_structs(column_type):
        members = [(name, child_type) for name, child_type in children if name]
        tag_expression = f"union_tag({expression})"
        fields = [
            f"{_quote_identifier('__union_tag')} := "
            f"CAST({tag_expression} AS VARCHAR)"
        ]
        for index, (name, child_type) in enumerate(members):
            member_expression = (
                f"union_extract({expression}, {_quote_sql_string(name)})"
            )
            encoded = _materialization_expression(
                member_expression, child_type, counter
            )
            member_type = _encoded_type_sql(child_type)
            fields.append(
                f"{_quote_identifier(f'__member_{index}')} := "
                f"CASE WHEN {tag_expression} = {_quote_sql_string(name)} "
                f"THEN {encoded} ELSE CAST(NULL AS {member_type}) END"
            )
        return f"struct_pack({', '.join(fields)})"
    if type_id in ("struct", "tuple") and _has_unnamed_structs(column_type):
        prefix = _unnamed_field_prefix(children)
        fields = []
        for index, (name, child_type) in enumerate(children, start=1):
            if name:
                field_expression = (
                    f"struct_extract({expression}, {_quote_sql_string(name)})"
                )
                field_name = name
            else:
                field_expression = f"struct_extract({expression}, {index})"
                field_name = f"{prefix}{index - 1}"
            encoded = _materialization_expression(
                field_expression, child_type, counter
            )
            fields.append(f"{_quote_identifier(field_name)} := {encoded}")
        return f"struct_pack({', '.join(fields)})"
    if type_id in ("list", "array") and children:
        counter[0] += 1
        item = f"__item_{counter[0]}"
        encoded = _materialization_expression(item, children[0][1], counter)
        return f"list_transform({expression}, lambda {item}: {encoded})"
    if type_id == "map" and len(children) >= 2:
        counter[0] += 1
        entry = f"__entry_{counter[0]}"
        key_encoded = _materialization_expression(
            f"{entry}.key", children[0][1], counter
        )
        value_encoded = _materialization_expression(
            f"{entry}.value", children[1][1], counter
        )
        return (
            f"map_from_entries(list_transform(map_entries({expression}), "
            f"lambda {entry}: struct_pack(key := {key_encoded}, "
            f"value := {value_encoded})))"
        )
    return f"CAST({expression} AS {_encoded_type_sql(column_type)})"


_NON_SCALAR_MAP_KEY_TYPES = frozenset(
    {"struct", "tuple", "list", "array", "map", "union"}
)


def _restore_unnamed_structs(value: object, column_type: object) -> object:
    """Turn the synthetic named STRUCT values back into fetched ROW values."""
    if value is None:
        return None
    type_id = getattr(column_type, "id", None)
    children = _type_children(column_type)
    if type_id == "struct":
        if any(not name for name, _ in children):
            if not isinstance(value, dict):
                return value
            prefix = _unnamed_field_prefix(children)
            return tuple(
                _restore_unnamed_structs(
                    value.get(name or f"{prefix}{index}"), child_type
                )
                for index, (name, child_type) in enumerate(children)
            )
        if _has_unnamed_structs(column_type) and isinstance(value, dict):
            return {
                name: _restore_unnamed_structs(value.get(name), child_type)
                for name, child_type in children
            }
        return value
    if type_id in ("list", "array") and children and _has_unnamed_structs(column_type):
        if not isinstance(value, (list, tuple)):
            return value
        return [_restore_unnamed_structs(item, children[0][1]) for item in value]
    if type_id == "map" and len(children) >= 2 and _has_unnamed_structs(column_type):
        if not isinstance(value, dict):
            return value
        key_type, value_type = children[0][1], children[1][1]
        if (
            set(value) == {"key", "value"}
            and isinstance(value["key"], list)
            and isinstance(value["value"], list)
            and getattr(key_type, "id", None) in _NON_SCALAR_MAP_KEY_TYPES
        ):
            return {
                "key": [
                    _restore_unnamed_structs(item, key_type) for item in value["key"]
                ],
                "value": [
                    _restore_unnamed_structs(item, value_type)
                    for item in value["value"]
                ],
            }
        restored: dict[object, object] = {}
        for key, item in value.items():
            try:
                restored_key = _restore_unnamed_structs(key, key_type)
                restored[restored_key] = _restore_unnamed_structs(item, value_type)
            except TypeError:
                return value
        return restored
    if type_id == "union" and _has_unnamed_structs(column_type):
        members = [(name, child_type) for name, child_type in children if name]
        if isinstance(value, dict) and "__union_tag" in value:
            tag = value.get("__union_tag")
            for index, (name, child_type) in enumerate(members):
                if tag == name:
                    return _restore_unnamed_structs(
                        value.get(f"__member_{index}"), child_type
                    )
            return value
        if isinstance(value, dict):
            for name, child_type in members:
                if not _has_unnamed_structs(child_type):
                    continue
                if getattr(child_type, "id", None) != "struct":
                    continue
                child_children = _type_children(child_type)
                if any(not field for field, _ in child_children):
                    prefix = _unnamed_field_prefix(child_children)
                    keys = {
                        field or f"{prefix}{index}"
                        for index, (field, _) in enumerate(child_children)
                    }
                else:
                    keys = {field for field, _ in child_children}
                if set(value) == keys:
                    return _restore_unnamed_structs(value, child_type)
        if isinstance(value, (list, tuple)):
            for name, child_type in members:
                if (
                    _has_unnamed_structs(child_type)
                    and getattr(child_type, "id", None) in ("list", "array")
                ):
                    return _restore_unnamed_structs(value, child_type)
        return value
    return value


def _fetch_rows_with_infinite_map_check(
    con: duckdb.DuckDBPyConnection,
    relation: object,
    columns: list[str],
    column_types: Sequence[object],
) -> list[tuple]:
    """Fetch a query once, rejecting JSON exports with infinite MAP keys."""
    risky: list[tuple[int, str, object, str]] = []
    for position, (col, column_type) in enumerate(zip(columns, column_types), start=1):
        if _lossy_map_key_type(column_type) is not None:
            continue
        key_type = _infinite_map_key_type(column_type)
        if key_type:
            risky.append((position, col, column_type, key_type))
    if not risky:
        return relation.fetchall()

    if any(_has_unnamed_fields(column_type) for _, _, column_type, _ in risky):
        raise ValueError(
            "JSON export cannot verify MAP keys losslessly: an unnamed ROW "
            "field in a column being checked cannot be inspected by the typed "
            "probe. Use map_entries(<column>) in SQL to export key-value pairs "
            "as a list, or CAST the keys to VARCHAR."
        )

    probe = _InfiniteMapKeyProbeSQL()
    probe_predicates: list[str] = []
    for position, col, column_type, _key_type in risky:
        predicate = probe.predicate(f"#{position}", column_type)
        if predicate is None:
            raise ValueError(
                "JSON export cannot verify MAP keys losslessly: "
                f"column {col!r} has an unsupported nested MAP shape. "
                f"Use map_entries({_quote_identifier(col)}) in SQL to export "
                "key-value pairs as a list, or CAST the keys to VARCHAR."
            )
        probe_predicates.append(f"coalesce({predicate}, false)")

    table = _quote_identifier(f"__map_key_check_{uuid.uuid4().hex}")
    risky_positions = {position for position, *_ in risky}
    unnamed_positions = {
        position
        for position, column_type in enumerate(column_types, start=1)
        if _has_unnamed_structs(column_type)
    }
    encoded_positions = {
        position
        for position in unnamed_positions
        if _has_union_with_unnamed_structs(column_types[position - 1])
    }
    if unnamed_positions:
        # DuckDB 1.x cannot materialize an unnamed STRUCT in a temp table. Store
        # those columns as named STRUCTs and restore fetched cells; preserve the
        # active UNION tag alongside the value so nested unnamed rows restore
        # under the right member.
        projections = []
        extra_projections = []
        counter = [0]
        for position, column_type in enumerate(column_types, start=1):
            if position in encoded_positions and position not in risky_positions:
                projection = _materialization_expression(
                    f"#{position}", column_type, counter
                )
                projections.append(f"{projection} AS c{position}")
                continue
            if position in unnamed_positions:
                projection = (
                    f"CAST(#{position} AS {_materializable_type_sql(column_type)})"
                )
            else:
                projection = f"#{position}"
            projections.append(f"{projection} AS c{position}")
            if position in encoded_positions:
                projection = _materialization_expression(
                    f"#{position}", column_type, counter
                )
                extra_projections.append(f"{projection} AS e{position}")
        source_sql = (
            f"WITH __map_source AS MATERIALIZED ({relation.sql_query()}) "
            f"SELECT {', '.join(projections + extra_projections)} FROM __map_source"
        )
    else:
        source_sql = relation.sql_query()
    # Materialize the bound relation once so the typed probe and the exported
    # rows read the same result: a volatile query (nextval(), etc.) must not run
    # once for the probe and again for the export. DuckDB 2.x already backs
    # con.sql() with a materialized source; sql_query() points at that source.
    con.execute(f"CREATE TEMP TABLE {table} AS {source_sql}")
    try:
        flags_query = ", ".join(
            f"coalesce(bool_or({predicate}), false)" for predicate in probe_predicates
        )
        flags = con.execute(f"SELECT {flags_query} FROM {table}").fetchone()
        for (_position, col, _column_type, key_type), flagged in zip(risky, flags):
            if flagged:
                hint = f"map_entries({_quote_identifier(col)})"
                raise ValueError(
                    "JSON export cannot preserve infinite MAP keys: "
                    f"column {col!r} has {key_type} keys whose infinity values "
                    "collide with finite boundary keys during fetch. "
                    f"Use {hint} in SQL to export key-value pairs as a list, "
                    "or CAST the keys to VARCHAR."
                )
        if unnamed_positions:
            fetch_columns = [
                f"e{position}"
                if position in encoded_positions and position in risky_positions
                else f"c{position}"
                for position in range(1, len(column_types) + 1)
            ]
            rows = con.execute(
                f"SELECT {', '.join(fetch_columns)} FROM {table}"
            ).fetchall()
            rows = [
                tuple(
                    _restore_unnamed_structs(value, column_types[index])
                    if index + 1 in unnamed_positions
                    else value
                    for index, value in enumerate(row)
                )
                for row in rows
            ]
        else:
            rows = con.execute(f"SELECT * FROM {table}").fetchall()
        return rows
    finally:
        con.execute(f"DROP TABLE IF EXISTS {table}")


def _json_key(key: object, column: str) -> str:
    """Return the text a JSON object key is written as."""
    if isinstance(key, str):
        return key
    if key is None or isinstance(key, (bool, int, float)):
        # NaN and Infinity raise ValueError here, as they do for values.
        return json.dumps(key, allow_nan=False)
    return str(_json_value(key, column))


def _json_value(value: object, column: str) -> object:
    """Convert a DuckDB value to JSON form at any depth, including MAP keys."""
    if isinstance(value, dict):
        converted: dict[str, object] = {}
        for key, item in value.items():
            name = _json_key(key, column)
            if name in converted:
                raise ValueError(
                    "JSON export requires MAP keys that stay distinct as JSON text; "
                    f"column {column!r} has duplicate key {name!r}. "
                    "CAST the MAP keys to one type, such as VARCHAR, in SQL."
                )
            converted[name] = _json_value(item, column)
        return converted
    if isinstance(value, (list, tuple)):
        return [_json_value(item, column) for item in value]
    if hasattr(value, "isoformat"):
        return value.isoformat()
    if isinstance(value, (bytes, bytearray)):
        return value.hex()
    return value


def _validate_export_target(output_file: str, input_files: Sequence[str]) -> None:
    if not input_files or not os.path.exists(output_file):
        return
    for file_path in input_files:
        if os.path.exists(file_path) and os.path.samefile(output_file, file_path):
            raise ExportOverInputError(
                f"--output-file {output_file} refers to input file {file_path}"
            )


def _export_results(
    columns: list[str],
    rows: list[tuple],
    output_file: str,
    *,
    input_files: Sequence[str] = (),
    column_types: Sequence[object] = (),
) -> str:
    """Export query results to a file (CSV, JSON, or Markdown)."""
    os.makedirs(os.path.dirname(output_file) or ".", exist_ok=True)
    # Preparing the parent can make a previously unresolved target reachable.
    _validate_export_target(output_file, input_files)
    ext = os.path.splitext(output_file)[1].lower()

    if ext == ".csv":
        import csv

        with open(output_file, "w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerow(columns)
            writer.writerows([_text_cell(v) for v in row] for row in rows)

    elif ext == ".json":
        duplicates = [name for name, count in Counter(columns).items() if count > 1]
        if duplicates:
            raise ValueError(
                "JSON export requires unique column names; duplicates: "
                + ", ".join(repr(name) for name in duplicates)
                + ". Use SQL aliases (AS) to give each result column a distinct name."
            )
        for col, column_type in zip(columns, column_types):
            key_type = _lossy_map_key_type(column_type)
            if key_type:
                hint = f"map_entries({_quote_identifier(col)})"
                raise ValueError(
                    "JSON export requires MAP keys that Python keeps apart; "
                    f"column {col!r} has keys of type {key_type}, which can merge "
                    f"and lose entries during fetch. Use {hint} in SQL to export "
                    "key-value pairs as a list, or CAST the keys to one plain "
                    "type, such as VARCHAR."
                )
        records = [
            {col: _json_value(val, col) for col, val in zip(columns, row)}
            for row in rows
        ]
        # Reject non-JSON numbers, including nested values, before touching the
        # destination so a failed export cannot overwrite an existing result.
        serialized = json.dumps(
            records,
            indent=2,
            ensure_ascii=False,
            default=_json_default,
            allow_nan=False,
        )
        with open(output_file, "w", encoding="utf-8") as f:
            f.write(serialized)

    elif ext == ".md":
        with open(output_file, "w", encoding="utf-8") as f:
            # Header
            f.write("| " + " | ".join(_markdown_cell(c) for c in columns) + " |\n")
            f.write("| " + " | ".join("---" for _ in columns) + " |\n")
            # Rows
            for row in rows:
                f.write("| " + " | ".join(_markdown_cell(v) for v in row) + " |\n")
    else:
        msg = f"Unsupported output format: {ext}. Use .csv, .json, or .md"
        print(msg)
        return msg

    msg = f"Results exported to {output_file} ({len(rows)} rows)"
    print(msg)
    return msg


def action_summary(
    con: duckdb.DuckDBPyConnection,
    table_name: str,
    table_map: dict[str, str],
) -> str:
    """Generate statistical summary for a table."""
    # Resolve table name
    resolved = _quote_identifier(table_map.get(table_name, table_name))

    try:
        columns = con.execute(f"DESCRIBE {resolved}").fetchall()
    except Exception:
        available = ", ".join(f'"{t}" ({o})' for o, t in table_map.items())
        msg = f"Table '{table_name}' not found. Available tables: {available}"
        print(msg)
        return msg

    row_count = con.execute(f"SELECT COUNT(*) FROM {resolved}").fetchone()[0]

    output_parts = []
    output_parts.append(f"\nStatistical Summary: {_console_text(table_name)}")
    output_parts.append(f"Total rows: {row_count}")
    output_parts.append(f"{'=' * 70}")

    numeric_types = {
        "BIGINT",
        "INTEGER",
        "SMALLINT",
        "TINYINT",
        "DOUBLE",
        "FLOAT",
        "DECIMAL",
        "HUGEINT",
        "REAL",
        "NUMERIC",
    }

    for col in columns:
        col_name, col_type = col[0], col[1].upper()
        quoted_col = _quote_identifier(col_name)
        output_parts.append(f"\n--- {_console_text(col_name)} ({col[1]}) ---")

        # Check base type (strip parameterized parts)
        base_type = re.sub(r"\(.*\)", "", col_type).strip()

        if base_type in numeric_types:
            try:
                stats = con.execute(f"""
                    SELECT
                        COUNT({quoted_col}) as count,
                        AVG({quoted_col})::DOUBLE as mean,
                        STDDEV({quoted_col})::DOUBLE as std,
                        MIN({quoted_col}) as min,
                        QUANTILE_CONT({quoted_col}, 0.25) as q25,
                        MEDIAN({quoted_col}) as median,
                        QUANTILE_CONT({quoted_col}, 0.75) as q75,
                        MAX({quoted_col}) as max,
                        COUNT(*) - COUNT({quoted_col}) as null_count
                    FROM {resolved}
                """).fetchone()
                labels = [
                    "count",
                    "mean",
                    "std",
                    "min",
                    "25%",
                    "50%",
                    "75%",
                    "max",
                    "nulls",
                ]
                for label, val in zip(labels, stats):
                    if isinstance(val, float):
                        output_parts.append(f"  {label:<8}: {val:,.4f}")
                    else:
                        output_parts.append(f"  {label:<8}: {val}")
            except Exception as e:
                output_parts.append(f"  Error computing stats: {e}")
        else:
            try:
                stats = con.execute(f"""
                    SELECT
                        COUNT({quoted_col}) as count,
                        COUNT(DISTINCT {quoted_col}) as unique_count,
                        MODE({quoted_col}) as mode_val,
                        COUNT(*) - COUNT({quoted_col}) as null_count
                    FROM {resolved}
                """).fetchone()
                output_parts.append(f"  count   : {stats[0]}")
                output_parts.append(f"  unique  : {stats[1]}")
                output_parts.append(f"  top     : {_console_text(str(stats[2]))}")
                output_parts.append(f"  nulls   : {stats[3]}")

                # Show top 5 values
                top_vals = con.execute(f"""
                    SELECT {quoted_col}, COUNT(*) as freq
                    FROM {resolved}
                    WHERE {quoted_col} IS NOT NULL
                    GROUP BY {quoted_col}
                    ORDER BY freq DESC
                    LIMIT 5
                """).fetchall()
                if top_vals:
                    output_parts.append("  top values:")
                    for val, freq in top_vals:
                        pct = (freq / row_count * 100) if row_count > 0 else 0
                        output_parts.append(
                            f"    {_console_text(str(val))}: {freq} ({pct:.1f}%)"
                        )
            except Exception as e:
                output_parts.append(f"  Error computing stats: {e}")

    result = "\n".join(output_parts)
    print(result)
    return result


def main():
    parser = argparse.ArgumentParser(description="Analyze Excel/CSV files using DuckDB")
    parser.add_argument(
        "--files",
        nargs="+",
        required=True,
        help="Paths to Excel (.xlsx/.xls) or CSV files",
    )
    parser.add_argument(
        "--action",
        required=True,
        choices=["inspect", "query", "summary"],
        help="Action to perform: inspect, query, or summary",
    )
    parser.add_argument(
        "--sql",
        type=str,
        default=None,
        help="SQL query to execute (required for 'query' action)",
    )
    parser.add_argument(
        "--table",
        type=str,
        default=None,
        help="Table name for summary (required for 'summary' action)",
    )
    parser.add_argument(
        "--output-file",
        type=str,
        default=None,
        help="Path to export results (CSV/JSON/MD)",
    )
    args = parser.parse_args()

    # Validate arguments
    if args.action == "query" and not args.sql:
        parser.error("--sql is required for 'query' action")
    if args.action == "summary" and not args.table:
        parser.error("--table is required for 'summary' action")

    try:
        if args.action == "query" and args.output_file:
            _validate_export_target(args.output_file, args.files)

        with open_analysis_cache(args.files) as (con, table_map):
            if args.action == "inspect":
                action_inspect(con, table_map)
            elif args.action == "query":
                action_query(
                    con, args.sql, table_map, args.output_file, input_files=args.files
                )
            elif args.action == "summary":
                action_summary(con, args.table, table_map)
    except ExportOverInputError as exc:
        parser.error(str(exc))
    except ValueError as exc:
        logger.error("Error: %s", exc)
        sys.exit(1)


if __name__ == "__main__":
    # A Windows pipe may not support a cell value or the path of a completed export.
    reconfigure = getattr(sys.stdout, "reconfigure", None)
    if callable(reconfigure):
        reconfigure(errors="backslashreplace")
    main()
