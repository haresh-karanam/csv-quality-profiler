"""Compare two csv-quality-profiler JSON profiles and report what changed.

A profile on its own says how clean one extract is. The question a pipeline
asks every day is "what changed since the last one": a column that vanished,
a type that flipped from number to text, a missing share that jumped, a row
count that halved. This compares two profiles written by profiler.py --json
and reports only those changes.

    python drift.py old.json new.json
    python drift.py old.json new.json --out drift.md --fail-on-drift

Thresholds are deliberately explicit: a missing share has to move by
--missing-threshold percentage points (default 5) and a distinct-value count
by --cardinality-threshold percent (default 20) before it is reported, so
ordinary churn does not page anyone.

Descriptive only. A change here is a question to ask about the extract, not
proof that the upstream system broke.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


def load_profile(path: Path) -> dict:
    """Read a profile written by profiler.py --json, rejecting anything else."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except OSError as exc:
        raise ValueError(f"{path}: {exc.strerror}") from None
    except json.JSONDecodeError as exc:
        raise ValueError(f"{path}: not valid JSON ({exc.msg} at line {exc.lineno})") from None
    if not isinstance(data, dict) or not isinstance(data.get("columns"), dict):
        raise ValueError(f"{path}: not a profiler JSON profile (no columns object)")
    if not isinstance(data.get("rows"), int):
        raise ValueError(f"{path}: profile has no integer row count")
    for name, col in data["columns"].items():
        if not isinstance(col, dict) or "kind" not in col:
            raise ValueError(f"{path}: column {name!r} has no inferred kind")
        share = col.get("missing_pct", 0.0)
        if not isinstance(share, (int, float)) or isinstance(share, bool):
            raise ValueError(f"{path}: column {name!r} has a non-numeric missing_pct")
    return data


def _unique(col: dict) -> int:
    value = col.get("unique", 0)
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def compare(old: dict, new: dict, missing_threshold: float = 5.0,
            cardinality_threshold: float = 20.0) -> dict:
    """Structural and distributional changes between two profiles."""
    if missing_threshold < 0 or cardinality_threshold < 0:
        raise ValueError("thresholds must not be negative")
    before, after = old["columns"], new["columns"]
    added = sorted(set(after) - set(before))
    removed = sorted(set(before) - set(after))
    types, missing, cardinality = [], [], []
    for name in sorted(set(before) & set(after)):
        b, a = before[name], after[name]
        if b.get("kind") != a.get("kind"):
            types.append({"column": name, "before": b.get("kind"), "after": a.get("kind")})
        b_share, a_share = float(b.get("missing_pct") or 0.0), float(a.get("missing_pct") or 0.0)
        if abs(a_share - b_share) >= missing_threshold:
            missing.append({"column": name, "before_pct": b_share, "after_pct": a_share,
                            "change_pp": round(a_share - b_share, 1)})
        b_unique, a_unique = _unique(b), _unique(a)
        if b_unique:
            change = 100 * (a_unique - b_unique) / b_unique
            if abs(change) >= cardinality_threshold:
                cardinality.append({"column": name, "before": b_unique, "after": a_unique,
                                    "change_pct": round(change, 1)})
    rows_before, rows_after = old["rows"], new["rows"]
    rows_change = 100 * (rows_after - rows_before) / rows_before if rows_before else None
    missing.sort(key=lambda item: -abs(item["change_pp"]))
    cardinality.sort(key=lambda item: -abs(item["change_pct"]))
    return {
        "rows_before": rows_before, "rows_after": rows_after,
        "rows_change_pct": None if rows_change is None else round(rows_change, 1),
        "columns_before": len(before), "columns_after": len(after),
        "columns_added": added, "columns_removed": removed,
        "type_changes": types, "missing_shifts": missing, "cardinality_shifts": cardinality,
        "has_drift": bool(added or removed or types or missing or cardinality),
    }


def render_markdown(d: dict, old_name: str, new_name: str) -> str:
    def clean(text: str) -> str:
        return "".join(f"&#{ord(c)};" if c in "&<>|`*_~[]!\\" else c for c in text)

    def code(text: str) -> str:
        # Inside a code span only the backtick itself needs handling.
        return text.replace("`", "'")

    lines = ["# Data drift report", "",
             f"Comparing `{code(old_name)}` (before) with `{code(new_name)}` (after).", ""]
    rows_change = "n/a" if d["rows_change_pct"] is None else f"{d['rows_change_pct']:+.1f}%"
    lines.append(f"- Rows: {d['rows_before']:,} -> {d['rows_after']:,} ({rows_change})")
    lines.append(f"- Columns: {d['columns_before']} -> {d['columns_after']}")
    if not d["has_drift"]:
        lines += ["", "No structural or threshold-level change between these two profiles.", ""]
        return "\n".join(lines)
    if d["columns_added"]:
        lines.append(f"- Added columns: {', '.join(clean(c) for c in d['columns_added'])}")
    if d["columns_removed"]:
        lines.append(f"- Removed columns: {', '.join(clean(c) for c in d['columns_removed'])}")
    if d["type_changes"]:
        lines += ["", "## Inferred type changed", "", "| Column | Before | After |", "| --- | --- | --- |"]
        lines += [f"| {clean(t['column'])} | {t['before']} | {t['after']} |" for t in d["type_changes"]]
    if d["missing_shifts"]:
        lines += ["", "## Missing share moved", "",
                  "| Column | Before | After | Change |", "| --- | ---: | ---: | ---: |"]
        lines += [f"| {clean(m['column'])} | {m['before_pct']}% | {m['after_pct']}% | {m['change_pp']:+.1f} pp |"
                  for m in d["missing_shifts"]]
    if d["cardinality_shifts"]:
        lines += ["", "## Distinct values moved", "",
                  "| Column | Before | After | Change |", "| --- | ---: | ---: | ---: |"]
        lines += [f"| {clean(c['column'])} | {c['before']:,} | {c['after']:,} | {c['change_pct']:+.1f}% |"
                  for c in d["cardinality_shifts"]]
    lines += ["", "A change is a question to ask about the extract, not proof that the upstream system broke.", ""]
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("before", type=Path, help="profile JSON of the earlier extract")
    ap.add_argument("after", type=Path, help="profile JSON of the later extract")
    ap.add_argument("--missing-threshold", type=float, default=5.0,
                    help="percentage points a missing share must move to be reported (default 5)")
    ap.add_argument("--cardinality-threshold", type=float, default=20.0,
                    help="percent a distinct-value count must move to be reported (default 20)")
    ap.add_argument("--out", type=Path, help="write the Markdown report here instead of stdout")
    ap.add_argument("--fail-on-drift", action="store_true", help="exit 1 when any change is found")
    args = ap.parse_args(argv)
    try:
        drift = compare(load_profile(args.before), load_profile(args.after),
                        args.missing_threshold, args.cardinality_threshold)
    except (OSError, ValueError) as exc:
        print(f"drift: {exc}", file=sys.stderr)
        return 2
    report = render_markdown(drift, args.before.name, args.after.name)
    if args.out:
        args.out.write_text(report, encoding="utf-8")
        print(f"wrote {args.out}", file=sys.stderr)
    else:
        print(report)
    if drift["has_drift"]:
        print(f"drift: {len(drift['type_changes'])} type change(s), "
              f"{len(drift['missing_shifts'])} missing-share shift(s), "
              f"{len(drift['cardinality_shifts'])} cardinality shift(s), "
              f"{len(drift['columns_added'])} added and {len(drift['columns_removed'])} removed column(s)",
              file=sys.stderr)
    return 1 if (args.fail_on_drift and drift["has_drift"]) else 0


if __name__ == "__main__":
    raise SystemExit(main())
