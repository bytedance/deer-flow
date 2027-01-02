---
name: data-analysis
description: Use this skill when the user uploads Excel (.xlsx/.xls) or CSV files and wants to perform data analysis, generate statistics, create summaries, pivot tables, SQL queries, or any form of structured data exploration. Supports multi-sheet Excel workbooks, aggregation, filtering, joins, and exporting results to CSV/JSON/Markdown.
---

# Data Analysis Skill

## Overview

This skill analyzes user-uploaded Excel/CSV files using DuckDB — an in-process analytical SQL engine. It supports schema inspection, SQL-based querying, statistical summaries, and result export, all through a single Python script.

## Environment setup

Prepare the Python environment before running analyses. Install the required packages explicitly using the same interpreter that will run the script:

```bash
python -m pip install duckdb openpyxl
```

If either package is missing, the script exits with a setup instruction; it does not invoke an installer or modify the environment. DuckDB's spatial extension is initialized only for `.xlsx` input. CSV and legacy `.xls` analysis do not install or load it, so they can run offline with an empty extension cache.

Legacy Excel 97–2003 (`.xls`) workbooks additionally require:

```bash
python -m pip install pandas xlrd
```

These optional packages are loaded only for `.xls` input. A missing package produces
an explicit setup instruction. Legacy workbooks are read sheet by sheet with pandas'
xlrd engine, preserving cell values (including literal `NA` strings and leading
zeros in text identifiers) and treating empty cells as nulls. Columns with
incompatible cell types, such as a date and a number, are stored as text with
nulls preserved. Compatible numeric types still produce numeric columns.
Completely empty sheets are skipped. The `.xlsx` reader
continues to use openpyxl and DuckDB's spatial extension. A legacy workbook that
cannot be opened is reported and skipped so remaining inputs can still be
analyzed. The command fails if no input produces a table.

## Core Capabilities

- Inspect Excel/CSV file structure (sheets, columns, types, row counts)
- Execute arbitrary SQL queries against uploaded data
- Generate statistical summaries (mean, median, stddev, percentiles, nulls)
- Support multi-sheet Excel workbooks (each sheet becomes a table)
- Export query results to CSV, JSON, or Markdown
- Handle large files efficiently with DuckDB's columnar engine

## Workflow

### Step 1: Understand Requirements

When a user uploads data files and requests analysis, identify:

- **File location**: Path(s) to uploaded Excel/CSV files under `/mnt/user-data/uploads/`
- **Analysis goal**: What insights the user wants (summary, filtering, aggregation, comparison, etc.)
- **Output format**: How results should be presented (table, CSV export, JSON, etc.)
- **Data documentation**: A data dictionary or notes the user provided with the data, as a separate file or as a notes sheet in a workbook
- You don't need to check the folder under `/mnt/user-data`

### Step 2: Inspect File Structure

First, inspect the uploaded file to understand its schema:

```bash
python /mnt/skills/public/data-analysis/scripts/analyze.py \
  --files /mnt/user-data/uploads/data.xlsx \
  --action inspect
```

This returns:
- Sheet names (for Excel) or filename (for CSV)
- Column names, data types, and non-null counts
- Row count per sheet/file
- Sample data (first 5 rows)

CSV columns that look like integers in the initial sample are checked for
fractions in later rows. If fractions appear, the column stays as text when
large integers and fractions together need more than DuckDB's 38 decimal
digits or the chosen numeric type cannot read every value (for example,
`0xff` mixed with `1.25`). Check the reported type before aggregating the column.

### Step 3: Read the User's Data Documentation

If the user provided a data dictionary or notes with the data, read them before writing SQL. They define codes, units and business rules, such as what counts as a valid order, that `inspect` cannot show.

- **Separate file** (for example `data_dictionary.md`): read it with `read_file`.
- **Notes sheet in a workbook**: `inspect` shows only its first 5 rows. Query only the rows and columns the question needs, for example `--action query --sql "SELECT Field1, Field2 FROM Notes WHERE Field1 IN ('status', 'revenue')"`. Use the column names `inspect` printed: a sheet that holds only text may list them as `Field1`, `Field2`, with its header row as the first data row.

Query output on the console cuts each cell at 40 characters, so two notes that differ only after that point print the same. When a description fills that width, export the same query to JSON, which keeps the full text, and read the file with `read_file`:

```bash
python /mnt/skills/public/data-analysis/scripts/analyze.py \
  --files /mnt/user-data/uploads/data.xlsx \
  --action query \
  --sql "SELECT Field1, Field2 FROM Notes WHERE Field1 IN ('status', 'revenue')" \
  --output-file /mnt/user-data/outputs/notes.json
```

Then check the tables and columns the question needs against the names `inspect` printed, and apply the documented definitions in your SQL. A shared dictionary may describe tables the user did not upload: ignore those entries. If an entry your query depends on does not match the data, such as a column that is missing or a code that never appears, tell the user what differs and which interpretation you used.

### Step 4: Perform Analysis

Based on the schema, construct SQL queries to answer the user's questions.

#### Run SQL Query

```bash
python /mnt/skills/public/data-analysis/scripts/analyze.py \
  --files /mnt/user-data/uploads/data.xlsx \
  --action query \
  --sql "SELECT category, COUNT(*) as count, AVG(amount) as avg_amount FROM Sheet1 GROUP BY category ORDER BY count DESC"
```

The console cuts each cell at 40 characters. To read longer text values in full, export the query with `--output-file` (see Export Results).

#### Generate Statistical Summary

```bash
python /mnt/skills/public/data-analysis/scripts/analyze.py \
  --files /mnt/user-data/uploads/data.xlsx \
  --action summary \
  --table Sheet1
```

This returns for each numeric column: count, mean, std, min, 25%, 50%, 75%, max, null_count.
For string columns: count, unique, top value, frequency, null_count.

#### Export Results

```bash
python /mnt/skills/public/data-analysis/scripts/analyze.py \
  --files /mnt/user-data/uploads/data.xlsx \
  --action query \
  --sql "SELECT * FROM Sheet1 WHERE amount > 1000" \
  --output-file /mnt/user-data/outputs/filtered-results.csv
```

Supported output formats (auto-detected from extension):
- `.csv` — Comma-separated values
- `.json` — JSON array of records
- `.md` — Markdown table

Relative output paths are resolved from the current working directory. A bare
filename such as `report.csv` writes there directly. The exporter creates
missing parent directories after the query succeeds.
An existing result file at the target path is overwritten without warning.
The CLI checks whether the output refers to any input file, including through
symbolic and hard links, before loading data and again after preparing the
export directory. Choose a separate path to preserve sources.

JSON result column names must be unique. Use explicit SQL aliases for repeated
names, for example `SELECT a.id AS left_id, b.id AS right_id FROM ...`.
Duplicate names cause an error and leave any existing output file untouched.
The error lists the repeated names so you can alias them directly. The CLI prints
a short `Error: ...` message to stderr and exits nonzero for this rejection.

JSON exports also reject non-finite numbers (`NaN`, `Infinity`, and `-Infinity`),
including values inside lists or structs, before opening the output file. Filter
or replace them in SQL, for example `CASE WHEN isfinite(ratio) THEN ratio ELSE
NULL END AS ratio`. Finite numbers, nulls, and text such as `'NaN'` remain valid.

DECIMAL results, such as `qty * 1.1` or `CAST(price AS DECIMAL(10,2))`, are
written as JSON numbers when the shortest float text equals the value. Otherwise
an integer that a double holds exactly, such as `-9223372036854775808`, is
written as a JSON integer. A DECIMAL value that a double-precision number cannot
hold exactly (typically more than 15 significant digits) stops the export before
the output file is opened. CAST it to `DOUBLE` to accept rounding, or to
`VARCHAR` to keep every digit as text.

JSON exports write DATE, TIME and TIMESTAMP values as ISO 8601 text and BLOB
values as hex text, also inside lists, structs and maps. JSON object keys are
text, so a MAP key that is a date, timestamp, decimal, or blob is written as its
text form, for example `{"2024-01-02": 1}`.

Ordinary `TIMESTAMP_NS` values are converted to ISO text in DuckDB before the
Python client fetch, preserving digits beyond microseconds (for example
`1970-01-01T00:00:00.123456001`). The same conversion applies inside lists,
structs, and MAP values. A `MAP` key is still subject to the merge check below;
`map_entries(<column>)` returns a list of key/value structs, so a timestamp
entry key is then exported as a nested ISO string instead of a JSON object key.

JSON export stops before opening the output file if a MAP at any depth has
UNION, TIMESTAMP_NS or TIMETZ (TIME WITH TIME ZONE) keys. The DuckDB Python
client can silently merge distinct keys, such as a DECIMAL `1.50` and a DOUBLE
`1.5` in one UNION, timestamps a nanosecond apart, or times with different
offsets like `12:00+01` and `11:00+00`. Ordinary finite DATE and TIMESTAMP MAP
keys export normally; if a DATE or TIMESTAMP key is `infinity` or `-infinity`,
the export stops before opening the output file because DuckDB maps it to the
same Python boundary value as a finite date or timestamp. Use
`map_entries(<column>)` to export key-value pairs as a list, or CAST the keys to
one plain type, such as `VARCHAR`, to keep both entries. Two keys that would be
written as the same JSON text also stop the export. Every result-producing
statement is checked, including `INSERT`/`UPDATE`/`DELETE ... RETURNING` and the
final statement of multi-statement SQL; unrelated ROW columns without a checked
MAP keep exporting. On DuckDB 1.x, non-SELECT results with DATE/TIMESTAMP MAP
columns or `TIMESTAMP_NS` values are rejected before fetching because they cannot
be projected through a result relation; cast the values to `VARCHAR` or use
`epoch_ns` in SQL.

### Parameters

| Parameter | Required | Description |
|-----------|----------|-------------|
| `--files` | Yes | Space-separated paths to Excel/CSV files. Quote CSV paths such as `'orders[1].csv'` so the shell passes the literal name. |
| `--action` | Yes | One of: `inspect`, `query`, `summary` |
| `--sql` | For `query` | SQL query to execute |
| `--table` | For `summary` | Table/sheet name to summarize |
| `--output-file` | No | Path to export results (CSV/JSON/MD) |

> [!NOTE]
> Do NOT read the Python file, just call it with the parameters.

## Table Naming Rules

- **Excel files**: Each sheet becomes a table named after the sheet (e.g., `Sheet1`, `Sales`, `Revenue`)
- **CSV files**: Table name is the filename without extension (e.g., `data.csv` → `data`)
- **Multiple files**: All tables from all files are available in the same query context, enabling cross-file joins
- **Collisions**: Repeated names (including case-only differences) receive unique SQL names in input order, such as `report`, `report_1`, `report_2`. This also applies to repeated Excel sheet names. Use the SQL names shown by `inspect` for queries and summaries. An original-name alias never overrides an earlier SQL name.
- **Special characters**: Sheet/file names are sanitized into SQL names (for example, `sales-2026` → `sales_2026`). Use the SQL names printed by `inspect`, or double-quote a unique original name, e.g., `SELECT * FROM "sales-2026"`. Queries execute unchanged: string literals, column aliases, comments, and CTEs retain normal DuckDB semantics. Names containing a double quote escape it by doubling it, e.g., `"net""amount"`

## Analysis Patterns

### Basic Exploration
```sql
-- Row count
SELECT COUNT(*) FROM Sheet1

-- Distinct values in a column
SELECT DISTINCT category FROM Sheet1

-- Value distribution
SELECT category, COUNT(*) as cnt FROM Sheet1 GROUP BY category ORDER BY cnt DESC

-- Date range
SELECT MIN(date_col), MAX(date_col) FROM Sheet1
```

### Aggregation & Grouping
```sql
-- Revenue by category and month
SELECT category, DATE_TRUNC('month', order_date) as month,
       SUM(revenue) as total_revenue
FROM Sales
GROUP BY category, month
ORDER BY month, total_revenue DESC

-- Top 10 customers by spend
SELECT customer_name, SUM(amount) as total_spend
FROM Orders GROUP BY customer_name
ORDER BY total_spend DESC LIMIT 10
```

### Cross-file Joins
```sql
-- Join sales with customer info from different files
SELECT s.order_id, s.amount, c.customer_name, c.region
FROM sales s
JOIN customers c ON s.customer_id = c.id
WHERE s.amount > 500
```

### Window Functions
```sql
-- Running total and rank
SELECT order_date, amount,
       SUM(amount) OVER (ORDER BY order_date) as running_total,
       RANK() OVER (ORDER BY amount DESC) as amount_rank
FROM Sales
```

### Pivot-style Analysis
```sql
-- Pivot: monthly revenue by category
SELECT category,
       SUM(CASE WHEN MONTH(date) = 1 THEN revenue END) as Jan,
       SUM(CASE WHEN MONTH(date) = 2 THEN revenue END) as Feb,
       SUM(CASE WHEN MONTH(date) = 3 THEN revenue END) as Mar
FROM Sales
GROUP BY category
```

## Complete Example

User uploads `sales_2024.xlsx` (with sheets: `Orders`, `Products`, `Customers`) and asks: "Analyze my sales data — show top products by revenue and monthly trends."

### Step 1: Inspect the file

```bash
python /mnt/skills/public/data-analysis/scripts/analyze.py \
  --files /mnt/user-data/uploads/sales_2024.xlsx \
  --action inspect
```

### Step 2: Top products by revenue

```bash
python /mnt/skills/public/data-analysis/scripts/analyze.py \
  --files /mnt/user-data/uploads/sales_2024.xlsx \
  --action query \
  --sql "SELECT p.product_name, SUM(o.quantity * o.unit_price) as total_revenue, SUM(o.quantity) as total_units FROM Orders o JOIN Products p ON o.product_id = p.id GROUP BY p.product_name ORDER BY total_revenue DESC LIMIT 10"
```

### Step 3: Monthly revenue trends

```bash
python /mnt/skills/public/data-analysis/scripts/analyze.py \
  --files /mnt/user-data/uploads/sales_2024.xlsx \
  --action query \
  --sql "SELECT DATE_TRUNC('month', order_date) as month, SUM(quantity * unit_price) as revenue FROM Orders GROUP BY month ORDER BY month" \
  --output-file /mnt/user-data/outputs/monthly-trends.csv
```

### Step 4: Statistical summary

```bash
python /mnt/skills/public/data-analysis/scripts/analyze.py \
  --files /mnt/user-data/uploads/sales_2024.xlsx \
  --action summary \
  --table Orders
```

Present results to the user with clear explanations of findings, trends, and actionable insights.

## Multi-file Example

User uploads `orders.csv` and `customers.xlsx` and asks: "Which region has the highest average order value?"

```bash
python /mnt/skills/public/data-analysis/scripts/analyze.py \
  --files /mnt/user-data/uploads/orders.csv /mnt/user-data/uploads/customers.xlsx \
  --action query \
  --sql "SELECT c.region, AVG(o.amount) as avg_order_value, COUNT(*) as order_count FROM orders o JOIN Customers c ON o.customer_id = c.id GROUP BY c.region ORDER BY avg_order_value DESC"
```

## Output Handling

After analysis:

- Present query results directly in conversation as formatted tables
- For large results, export to file and share via `present_files` tool
- Always explain findings in plain language with key takeaways
- Suggest follow-up analyses when patterns are interesting
- Offer to export results if the user wants to keep them

## Caching

The script automatically caches loaded data to avoid re-parsing files on every call:

- On first load, files are parsed into a private DuckDB generation under the system temporary directory (.data-analysis-cache/generations-v1/). Its writer closes before a complete generation and table map become visible together through an atomic manifest replacement
- The cache key hashes the ordered input basenames and a separate SHA256 digest of each file. Renaming, reordering, or changing inputs creates a new cache; moving unchanged, identically named inputs to another directory preserves reuse. Older flat caches are ignored and rebuilt from source without deleting the old files
- Missing input paths, unsupported file formats, and CSV import errors stop the command before it exports results or publishes a cache. Caches that may omit an input or contain CSV values inferred from directory names such as `year=2025` are rebuilt on demand.
- If the reader skips an unreadable workbook or a failed sheet, `query` and `summary` can still use the readable tables. The partial import stays uncached so the next command retries it. Empty `.xls` sheets do not prevent caching.
- `inspect` stops on a partial import because SQL names can switch sources on retry. A failed query or missing summary table also withholds suggested names in this case. Run `inspect` again after fixing the input or with only the readable files. Use the same files in the same order for subsequent queries.
- Subsequent calls open a complete generation read-only. Overlapping readers can reuse it while another analysis is still running; invalid manifests or damaged databases rebuild from source
- Cache is transparent — no extra parameters needed

Concurrent cold calls may build separate complete generations. Failed private
builds are removed, while complete generations are retained so active readers
remain valid. Stop analyses before manually clearing `.data-analysis-cache/`;
automatic cache garbage collection is not implemented. These are rebuildable
local caches, not snapshots of changing input files or a power-loss guarantee.
Analysis connections are read-only; export query results with `--output-file`.

This is especially useful when running multiple queries against the same data files (inspect → query → summary).

## Notes

- DuckDB supports full SQL including window functions, CTEs, subqueries, and advanced aggregations
- Excel date columns are automatically parsed; use DuckDB date functions (`DATE_TRUNC`, `EXTRACT`, etc.)
- For very large files (100MB+), DuckDB handles them efficiently without loading everything into memory
- Column names with spaces are accessible using double quotes: `"Column Name"`
- CSV files must be UTF-8, with or without a BOM. If the script reports that a CSV is not valid UTF-8, ask the user to re-save it as "CSV UTF-8" or convert it to UTF-8; do not guess its encoding
