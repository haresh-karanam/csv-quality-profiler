"""csv-quality-profiler: profile a CSV file and report data-quality issues.

Reads a CSV, infers what each column really holds (number, date, boolean,
categorical or free text), and reports the problems that break downstream
analysis: missing values hiding behind tokens like "n/a", mixed types in
one column, duplicate rows, constant columns, padded whitespace and numeric
outliers. Writes a JSON profile and a Markdown report, and can fail the
shell with --fail-on-issues so it gates a pipeline in CI.

Everything runs offline on the local file: no uploads, no API keys.

Honest caveats: type inference is a heuristic - a column is classed by what
at least 90% of its non-empty cells parse as, so a mostly-numeric column is
reported as numeric with the remainder counted as mixed-type cells. Date
parsing tries day-first and month-first orders and uses whichever parses
more cells; genuinely ambiguous dates (03/04/2026) cannot be resolved from
the file alone. Duplicate detection is on whole rows after whitespace
trimming, so "same customer twice with different casing" is not caught.
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import re
import sys
from itertools import count
from pathlib import Path

import pandas as pd

MISSING_TOKENS = {"", "na", "n/a", "null", "none", "nan", "-", "?"}
BOOLEAN_TOKENS = {"0", "1", "true", "false", "yes", "no", "y", "n", "t", "f"}
TYPE_THRESHOLD = 0.9
MAJORITY_THRESHOLD = 0.5
HIGH_MISSING_PCT = 20.0
HIGH_CARDINALITY_RATIO = 0.5
CATEGORY_MAX_UNIQUE = 10
CATEGORY_MAX_RATIO = 0.05
OUTLIER_IQR_FACTOR = 1.5
NUMBER = re.compile(r"[+-]?(?:(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")


def load_csv(path: Path) -> tuple[pd.DataFrame, list[str]]:
    """Read comma-delimited UTF-8 CSV and preserve every input column."""
    issues: list[str] = []
    with path.open(newline="", encoding="utf-8-sig") as stream:
        reader = csv.reader(stream, strict=True)
        try:
            header = next((row for row in reader if row), None)
            if header is None:
                return pd.DataFrame(), ["file is empty"]
            names = [name.strip() for name in header]
            reserved = set(names)
            used: set[str] = set()
            unique = []
            for pos, name in enumerate(names, 1):
                label = name
                if not name or name in used:
                    base = name or f"column_{pos}"
                    label = base
                    suffix = count(1)
                    while label in reserved or label in used:
                        label = f"{base}.{next(suffix)}"
                    problem = f"duplicate column name {name!r}" if name else "blank column name"
                    issues.append(f"{problem} at column {pos}; reported as {label!r}")
                unique.append(label)
                used.add(label)
            records = []
            for row in reader:
                if not row:
                    continue
                if len(row) != len(names):
                    raise ValueError(f"CSV record ending on line {reader.line_num}: "
                                     f"expected {len(names)} fields, got {len(row)}")
                records.append(row)
        except csv.Error as exc:
            raise ValueError(f"Invalid CSV near line {reader.line_num}: {exc}") from exc
    df = pd.DataFrame(records, columns=unique, dtype=str)
    df = df.apply(lambda col: col.str.strip())
    df = df.mask(df.apply(lambda col: col.str.lower()).isin(MISSING_TOKENS))
    return df, issues


def _parse_share(s: pd.Series, parser) -> tuple[pd.Series, float]:
    """Parse non-null cells; return the parsed series and the share that parsed."""
    non_null = s.dropna()
    if non_null.empty:
        return non_null, 0.0
    parsed = parser(non_null)
    return parsed, float(parsed.notna().mean())


def _to_number(s: pd.Series) -> pd.Series:
    def parse(text: str) -> float:
        if NUMBER.fullmatch(text):
            value = float(text.replace(",", ""))
            if math.isfinite(value):
                return value
        return math.nan

    return s.map(parse).astype(float)


def _to_date(s: pd.Series) -> pd.Series:
    """Parse dates, choosing day-first or month-first by which parses more cells."""
    best = pd.Series(pd.NaT, index=s.index)
    best_n = -1
    for dayfirst in (True, False):
        parsed = pd.to_datetime(s, errors="coerce", dayfirst=dayfirst, format="mixed")
        n = int(parsed.notna().sum())
        if n > best_n:
            best, best_n = parsed, n
    return best


def classify_column(s: pd.Series) -> dict:
    """Profile one column: inferred kind, stats and issues."""
    n = len(s)
    missing = int(s.isna().sum())
    non_null = s.dropna()
    unique = int(non_null.nunique())
    col: dict = {
        "rows": n,
        "missing": missing,
        "missing_pct": round(100 * missing / n, 1) if n else 0.0,
        "unique": unique,
        "issues": [],
    }
    padded = int((non_null != non_null.str.strip()).sum()) if len(non_null) else 0
    if padded:
        col["issues"].append(f"{padded} value(s) still have padded whitespace after trimming")

    nums, num_share = _parse_share(non_null, _to_number)
    dates, date_share = _parse_share(non_null, _to_date)
    lowered = non_null.str.lower()

    # A column is classed by what at least 90% of its non-empty cells parse
    # as; below that, a bare majority still wins over the other parser, so a
    # mostly-numeric column with a few bad cells is reported as numeric with
    # the remainder counted, not silently reclassed.
    if unique <= 1 and n > 0:
        col["kind"] = "constant"
        col["issues"].append("constant column: one value or none, carries no information")
    elif num_share >= TYPE_THRESHOLD or (num_share >= MAJORITY_THRESHOLD and num_share >= date_share):
        col["kind"] = "number"
        bad = int((nums.isna()).sum())
        if bad:
            col["issues"].append(f"mixed types: {bad} non-numeric value(s) in a numeric column")
        v = nums.dropna()
        # Scaling unusually large magnitudes before interpolation keeps
        # differences and IQR limits finite. Mean uses a scaled sum.
        magnitude = float(v.abs().max())
        scaled = v / magnitude if magnitude else v
        mean = math.fsum(scaled) / len(scaled) * magnitude if magnitude else 0.0
        # Use ordinary values when possible to keep the original IQR precision.
        spread_scale = magnitude if magnitude > 1e300 else 1.0
        spread = v / spread_scale
        col["stats"] = {"min": float(v.min()), "mean": round(mean, 3),
                        "median": float(spread.median()) * spread_scale, "max": float(v.max())}
        q1, q3 = spread.quantile(0.25), spread.quantile(0.75)
        iqr = q3 - q1
        if iqr > 0:
            out = int(((spread < q1 - OUTLIER_IQR_FACTOR * iqr) |
                       (spread > q3 + OUTLIER_IQR_FACTOR * iqr)).sum())
            if out:
                col["issues"].append(f"{out} outlier(s) beyond {OUTLIER_IQR_FACTOR}x the interquartile range")
    elif date_share >= TYPE_THRESHOLD or (date_share >= MAJORITY_THRESHOLD and date_share > num_share):
        col["kind"] = "date"
        bad = int(dates.isna().sum())
        if bad:
            col["issues"].append(f"mixed types: {bad} unparseable date value(s)")
        v = dates.dropna()
        col["stats"] = {"min": str(v.min().date()), "max": str(v.max().date())}
    elif lowered.isin(BOOLEAN_TOKENS).all() and len(non_null):
        col["kind"] = "boolean"
        col["stats"] = {"true_share": round(float(lowered.isin(
            {"1", "true", "yes", "y", "t"}).mean()), 3)}
    elif unique <= CATEGORY_MAX_UNIQUE or (n and unique / n <= CATEGORY_MAX_RATIO):
        col["kind"] = "categorical"
        top = non_null.value_counts().head(3)
        col["stats"] = {"top": [{"value": str(k), "count": int(c)} for k, c in top.items()]}
    else:
        col["kind"] = "text"
        if n and unique / n > HIGH_CARDINALITY_RATIO:
            col["issues"].append(
                f"high cardinality: {unique} distinct values in {n} rows (identifier-like)")
    if col["missing_pct"] > HIGH_MISSING_PCT:
        col["issues"].append(f"high missing share: {col['missing_pct']}% of rows are empty")
    return col


def profile(df: pd.DataFrame, file_issues: list[str] | None = None) -> dict:
    """Profile the whole frame: per-column results plus row-level issues."""
    columns = {str(c): classify_column(df[c]) for c in df.columns}
    dup_rows = int(df.duplicated().sum()) if len(df) else 0
    empty_rows = int(df.isna().all(axis=1).sum()) if len(df) else 0
    issues = list(file_issues or [])
    if dup_rows:
        issues.append(f"{dup_rows} fully duplicated row(s)")
    if empty_rows:
        issues.append(f"{empty_rows} fully empty row(s)")
    for name, col in columns.items():
        issues.extend(f"{name}: {i}" for i in col["issues"])
    return {"rows": int(len(df)), "column_count": int(len(df.columns)),
            "columns": columns, "issues": issues}


def _markdown_text(value: str) -> str:
    """Keep CSV-supplied labels literal and on one Markdown line."""
    text = value.replace("\r\n", "\n").replace("\r", "\n").replace("\n", " ")
    return "".join(f"&#{ord(c)};" if c in "&<>|`*_~[]!\\" else c for c in text)


def render_markdown(p: dict, source: str) -> str:
    """Render the profile dict as a Markdown report."""
    lines = [f"# Data quality report: `{_markdown_text(source)}`", "",
             f"{p['rows']} rows x {p['column_count']} columns, "
             f"{len(p['issues'])} issue(s) found.", "",
             "| column | kind | missing | unique | notes |", "|---|---|---|---|---|"]
    for name, c in p["columns"].items():
        note = "; ".join(c["issues"]) if c["issues"] else ""
        lines.append(f"| {_markdown_text(name)} | {c['kind']} | {c['missing']} ({c['missing_pct']}%) "
                     f"| {c['unique']} | {_markdown_text(note)} |")
    if p["issues"]:
        lines += ["", "## Issues", ""] + [f"- {_markdown_text(i)}" for i in p["issues"]]
    lines += ["", "Generated by csv-quality-profiler. Type inference is a heuristic: "
              "a column is classed by what at least 90% of its non-empty cells parse as."]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Profile a CSV and report data-quality issues.")
    ap.add_argument("csv", type=Path, help="CSV file to profile")
    ap.add_argument("--out", type=Path, help="write the Markdown report here (default: print it)")
    ap.add_argument("--json", type=Path, help="also write the raw profile as JSON here")
    ap.add_argument("--fail-on-issues", action="store_true",
                    help="exit 1 when any issue is found, so the check can gate CI")
    args = ap.parse_args(argv)
    try:
        paths = [p for p in (args.csv, args.out, args.json) if p is not None]
        for i, path in enumerate(paths):
            for other in paths[:i]:
                if path.resolve() == other.resolve() or (
                    path.exists() and other.exists() and path.samefile(other)
                ):
                    raise ValueError("input CSV and report paths must point to different files")
        df, file_issues = load_csv(args.csv)
    except (OSError, RuntimeError, ValueError) as exc:
        ap.error(str(exc))
    p = profile(df, file_issues)
    md = render_markdown(p, args.csv.name)
    try:
        if args.out:
            args.out.write_text(md, encoding="utf-8")
        else:
            print(md)
        if args.json:
            args.json.write_text(json.dumps(p, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    except OSError as exc:
        ap.error(str(exc))
    print(f"{len(p['issues'])} issue(s) in {args.csv.name}", file=sys.stderr)
    return 1 if (args.fail_on_issues and p["issues"]) else 0


if __name__ == "__main__":
    raise SystemExit(main())
