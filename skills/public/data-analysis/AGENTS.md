# Data analysis skill (`skills/public/data-analysis/`)

```bash
python -m pytest tests/skills -q -k "data_analysis"
```

Tests use real DuckDB. Default tests never download the spatial extension. XLSX
integration tests run only with an installed copy named by
`DEERFLOW_TEST_SPATIAL_DIRECTORY`. Legacy XLS and CSV analysis do not need it;
the XLS CLI regression uses an empty local extension repository in a fresh process.
Legacy XLS keeps compatible columns typed and stores incompatible mixes as text,
preserving nulls. Change the XLS cache key when this materialization changes.

## Table names and SQL

- **Lookup aliases and SQL table names are allocated together**, for CSV files
  and Excel sheets. Neither may shadow an existing name, compared without case.
  Reserve a name only after its table was created.
- **Bind file paths and sheet names as SQL values**, and quote generated
  identifiers.
- **User SQL is never rewritten with regular expressions.** Original names
  resolve through connection-local temporary views over the canonical tables,
  also on a read-only cache hit. Normal CTE shadowing keeps working.

## Cache

- **Cache identity covers input order, file names and content digests.** Moving
  the directory does not change it. Bump the namespace version when the
  table-mapping semantics change.
- **Publish through `open_analysis_cache()`.** Build in a private directory,
  close the writer, reopen read-only, then atomically replace one manifest.
  Metadata is never published while a writer owns the database.
- **Validate the manifest and the physical tables before reuse.** An invalid
  entry is rebuilt.
- **Keep a generation when publication may have happened.** Another process may
  be reading it. Concurrent cold builders can repeat work, and they never share
  a writable database.
- **There is no automatic garbage collection and no power-loss guarantee.**

## Environment and exports

- **Missing DuckDB or openpyxl prints setup instructions.** The skill does not
  start an installer.
- **Export paths resolve against the caller's working directory**, also for a
  bare file name.
- **Markdown export escapes headers and values the same way**, and turns line
  breaks into `<br>`, so one result row stays one table row.
- **JSON export writes DECIMAL values as numbers only when nothing is lost.**
  The shortest float text must equal the original value, or the value must be
  an integer that a double holds exactly, which is written as a JSON integer;
  otherwise the export fails before it opens the output file. A string
  fallback would change the JSON type, and a plain float conversion would
  round silently.
- **JSON export converts nested values with the same rules as top-level ones.**
  `json.dumps` calls its `default` hook for values but never for object keys,
  so a MAP key such as a date must be converted before serializing, or the
  export fails with a `TypeError` traceback. Keys are compared as the JSON
  text that is written, and two keys of one MAP that give the same text fail
  the export, because the later entry would silently replace the earlier one.
- **JSON export rejects MAPs whose key type fetchall() can merge.** The Python
  client builds a `dict`, so UNION keys that DuckDB keeps apart (a DECIMAL
  `1.50` and a DOUBLE `1.5`), TIMESTAMP_NS keys within a microsecond and TIMETZ
  keys with the same UTC time can merge before row checks. The check reads
  the result column types and fails before the output file is opened; the error
  suggests `map_entries(<column>)` or a CAST of the keys.
- **JSON export preserves ordinary TIMESTAMP_NS leaves as ISO text.** DuckDB's
  Python datetime conversion truncates nanoseconds, so JSON export projects
  timestamp-nanosecond values (including nested list/struct/MAP-value leaves)
  with `CAST(... AS VARCHAR)` before `fetchall()`. MAP keys are intentionally
  not rewritten: the lossy-key guard must still fire and recommend
  `map_entries()`, whose result is a nested list of structs and therefore gets
  the value-leaf conversion. DuckDB 1.x non-SELECT DML `RETURNING` results have
  no relation projection and fail closed with a SQL cast/`epoch_ns` hint.
- **JSON export rejects infinite DATE and TIMESTAMP MAP keys.** DuckDB maps
  `infinity` and `-infinity` dates/timestamps to the same Python boundary values
  as finite `9999-12-31`/`0001-01-01` keys, so fetchall() can merge them. The
  caller query is materialized once and a type-aware SQL probe checks nested
  MAP keys and values, lists, named structs and unions before the exported rows
  are fetched. On DuckDB 2.x every result-producing statement (including
  RETURNING and multi-statement final statements) validates through con.sql();
  on 1.x non-SELECT results with DATE/TIMESTAMP MAP columns fail before
  fetching. Unnamed ROW fields inside a checked column are rejected; unrelated
  ROW columns keep exporting (1.x unnamed STRUCTs are restored after probing).
  Ordinary finite date/timestamp keys keep exporting. COPY and CREATE keep
  returning their Count result.
- **JSON export rejects duplicate column names** before it opens the output
  file, and tells the caller to add SQL aliases. CSV and Markdown keep
  duplicates.
- **A CSV that DuckDB rejects is rechecked by decoding its bytes as UTF-8.**
  DuckDB's message differs between versions, and reading GBK or other legacy
  encodings needs its `encodings` extension, which breaks offline CSV analysis.
- **At the CLI boundary a `ValueError` becomes a short stderr message and a
  non-zero exit.** The connection closes in `finally`.

Query exports must reject destinations that refer to an input file, including symbolic and hard links, while allowing separate result files to be overwritten.
