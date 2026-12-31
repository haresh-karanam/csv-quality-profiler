# csv-quality-profiler

Profile a comma-delimited UTF-8 CSV and get a data-quality report before the data breaks your analysis. One command, offline, no API keys.

The tool reads a CSV, infers what each column really holds (number, date, boolean, categorical or free text), and reports the problems that quietly ruin downstream work:

- missing values hiding behind tokens like `n/a`, `-`, `?`
- mixed types in one column (a numeric `age` column containing `twenty-six`)
- fully duplicated rows and fully empty rows
- constant columns that carry no information
- high-cardinality, identifier-like text columns
- numeric outliers beyond 1.5x the interquartile range
- duplicate or blank header labels, with a unique label assigned to each column

It writes a Markdown report and the raw profile as JSON, and `--fail-on-issues` makes it exit 1 when anything is found, so it can gate a data pipeline in CI.

## Setup (Mac)

```bash
git clone https://github.com/haresh-karanam/csv-quality-profiler.git
cd csv-quality-profiler
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

## Use it

```bash
python profiler.py sample_data/customers.csv                      # print the report
python profiler.py sample_data/customers.csv --out report.md --json report.json
python profiler.py data.csv --fail-on-issues                      # exit 1 if any issue found
```

Tests:

```bash
pip install pytest
python -m pytest tests/ -q     # 35 offline tests, no data download needed
```

## Compare two extracts

A profile says how clean one file is. The question a pipeline asks every day is what changed since the last one. `drift.py` compares two profiles written by `--json` and reports only the differences that matter:

```bash
python profiler.py data/yesterday.csv --json yesterday.json
python profiler.py data/today.csv --json today.json
python drift.py yesterday.json today.json                 # print the report
python drift.py yesterday.json today.json --out drift.md --fail-on-drift
```

It reports columns added and removed, inferred type changes, missing shares that moved by at least `--missing-threshold` percentage points (default 5), and distinct-value counts that moved by at least `--cardinality-threshold` percent (default 20). Row counts are printed as a percentage change but do not count as drift on their own: an extract that simply grew is not a problem. `--fail-on-drift` exits 1 when anything is found, so a scheduled job can stop a load before bad data reaches a table; a malformed or non-profile JSON exits 2 with the reason.

Real run: the sample `customers.csv` profiled twice, the second time with the `newsletter` column dropped, a new row added and the `plan` column blanked on the first eight rows. The console prints:

```
Rows: 21 -> 22 (+4.8%)
Columns: 7 -> 6
Removed columns: newsletter
drift: 0 type change(s), 1 missing-share shift(s), 2 cardinality shift(s), 0 added and 1 removed column(s)
```

and the Markdown report it writes carries the detail:

| Column | Before | After | Change |
| --- | ---: | ---: | ---: |
| `plan` missing share | 0.0% | 36.4% | +36.4 pp |
| `plan` distinct values | 2 | 3 | +50.0% |
| `age` distinct values | 18 | 13 | -27.8% |

A change is a question to ask about the extract, not proof that the upstream system broke. The tests cover identical profiles, added and removed columns, type changes, both thresholds at their boundaries, a zero baseline for cardinality, and two profiles built from the real sample file.

## Input and output checks

The CSV reader accepts quoted commas, quoted multiline fields and a UTF-8 byte-order mark. It trims header labels and assigns distinct names to duplicate or blank labels without replacing existing labels such as `id.1`. JSON preserves the resulting labels; Markdown flattens line breaks in labels for display. If a record has too many or too few fields, or has invalid CSV quoting, the command exits 2 with a line number before writing reports. Blank physical lines are skipped.

Give the CSV, Markdown and JSON different paths. The command rejects identical paths, symlinks and hard links that would make it overwrite the input or one report with the other. Existing report files at separate paths can still be replaced.

The assistant verified these checks and ran 21 offline tests on 17 December 2026 (Linux, Python 3.10.12, pandas 2.3.3). The Mac setup instructions were not tested on a Mac.

## Example output

Running it on the bundled `sample_data/customers.csv` (21 rows, with deliberate problems) prints:

```
21 rows x 7 columns, 5 issue(s) found.

| column | kind | missing | unique | notes |
|---|---|---|---|---|
| customer_id | text | 0 (0.0%) | 20 | high cardinality: 20 distinct values in 21 rows (identifier-like) |
| name | text | 0 (0.0%) | 20 | high cardinality: 20 distinct values in 21 rows (identifier-like) |
| signup_date | date | 1 (4.8%) | 19 |  |
| age | number | 1 (4.8%) | 18 | mixed types: 2 non-numeric value(s) in a numeric column |
| plan | categorical | 0 (0.0%) | 2 |  |
| newsletter | boolean | 0 (0.0%) | 2 |  |
| last_login_days | number | 0 (0.0%) | 18 | 2 outlier(s) beyond 1.5x the interquartile range |
```

plus an issue list: one fully duplicated row, the two identifier-like columns, the mixed-type `age` column and the `last_login_days` outliers.

## How it decides a column's kind

A column is classed by what at least 90% of its non-empty cells parse as; below that, a bare majority still wins over the other parser, so a mostly-numeric column with a few bad cells is reported as numeric with the bad cells counted, not silently reclassed. Date parsing tries day-first and month-first orders and keeps whichever parses more cells.

For numeric columns, accepted forms include `-12.5`, `1,234.50` and `2e3`. Commas must group thousands, so `12,34` is not silently changed to `1234`. Infinities and values outside the finite floating-point range are not numeric readings. Unparseable cells in a numeric column are counted as mixed types and left out of its statistics. Use a decimal point, not a decimal comma.

The assistant verified numeric parsing and strict JSON output on 22 December 2026 (Linux, Python 3.10.12, pandas 2.3.3).

Honest limits: genuinely ambiguous dates (`03/04/2026`) cannot be resolved from the file alone. Duplicate detection is on whole rows after whitespace trimming, so the same customer twice with different casing is not caught. The outlier rule is a simple IQR screen, not a verdict that a value is wrong.

## Files

| file | what it does |
|---|---|
| `profiler.py` | the whole tool: loader, type inference, profiler, Markdown/JSON renderers, CLI |
| `tests/test_profiler.py` | Offline tests on small synthetic CSVs: missing tokens, duplicate headers, every column kind, row issues, report files, the `--fail-on-issues` exit code, malformed CSVs and output path checks |
| `sample_data/customers.csv` | 21-row sample with deliberate issues for a first run |
| `requirements.txt` | pandas only |

## Assistance and attribution

This project was created with the help of an AI assistant (Instinct), which wrote the code, tests, sample data and this README from the brief "make new projects", and ran and verified the results quoted here on 14 December 2026 (Linux, Python 3.10, pandas 2.x). Say that plainly if asked. Before presenting it, run it on your own CSV, read `profiler.py` until you can explain each step, and change something to see what breaks. Do not claim work you cannot explain.

Code: your own to licence as you choose.
