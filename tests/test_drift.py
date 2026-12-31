"""Tests for comparing two profiler JSON profiles."""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import drift


def profile(columns: dict, rows: int = 100) -> dict:
    return {"rows": rows, "column_count": len(columns), "issues": [],
            "columns": {name: {"kind": kind, "missing_pct": missing, "unique": unique, "issues": []}
                        for name, (kind, missing, unique) in columns.items()}}


BASE = {"id": ("number", 0.0, 100), "age": ("number", 2.0, 60), "plan": ("categorical", 1.0, 3)}


def test_identical_profiles_show_no_drift():
    result = drift.compare(profile(BASE), profile(BASE))
    assert result["has_drift"] is False
    assert result["rows_change_pct"] == 0.0
    assert "No structural or threshold-level change" in drift.render_markdown(result, "a", "b")


def test_added_and_removed_columns_are_reported():
    after = {k: v for k, v in BASE.items() if k != "plan"}
    after["region"] = ("categorical", 0.0, 9)
    result = drift.compare(profile(BASE), profile(after))
    assert result["columns_added"] == ["region"]
    assert result["columns_removed"] == ["plan"]
    assert result["has_drift"] is True


def test_type_changes_are_reported_once_per_column():
    after = dict(BASE, age=("text", 2.0, 60))
    result = drift.compare(profile(BASE), profile(after))
    assert result["type_changes"] == [{"column": "age", "before": "number", "after": "text"}]


def test_missing_shift_respects_the_threshold():
    small = dict(BASE, age=("number", 6.9, 60))
    assert drift.compare(profile(BASE), profile(small))["missing_shifts"] == []
    big = dict(BASE, age=("number", 7.0, 60))
    shift = drift.compare(profile(BASE), profile(big))["missing_shifts"]
    assert shift == [{"column": "age", "before_pct": 2.0, "after_pct": 7.0, "change_pp": 5.0}]
    loose = drift.compare(profile(BASE), profile(small), missing_threshold=10.0)
    assert loose["missing_shifts"] == []


def test_cardinality_shift_respects_the_threshold_and_skips_zero_baselines():
    after = dict(BASE, age=("number", 2.0, 72), plan=("categorical", 1.0, 3))
    result = drift.compare(profile(BASE), profile(after))
    assert [c["column"] for c in result["cardinality_shifts"]] == ["age"]
    assert result["cardinality_shifts"][0]["change_pct"] == 20.0
    empty = {"id": ("number", 0.0, 0)}
    assert drift.compare(profile(empty), profile({"id": ("number", 0.0, 5)}))["cardinality_shifts"] == []


def test_shifts_are_sorted_by_size():
    after = dict(BASE, age=("number", 30.0, 60), plan=("categorical", 12.0, 3))
    shifts = drift.compare(profile(BASE), profile(after))["missing_shifts"]
    assert [s["column"] for s in shifts] == ["age", "plan"]


def test_row_change_is_reported_as_a_percentage():
    result = drift.compare(profile(BASE, rows=100), profile(BASE, rows=80))
    assert result["rows_change_pct"] == -20.0
    assert result["has_drift"] is False  # row count alone is not treated as drift
    zero = drift.compare(profile(BASE, rows=0), profile(BASE, rows=5))
    assert zero["rows_change_pct"] is None


def test_negative_thresholds_are_rejected():
    with pytest.raises(ValueError):
        drift.compare(profile(BASE), profile(BASE), missing_threshold=-1)


def test_load_profile_rejects_other_json(tmp_path):
    good = tmp_path / "good.json"
    good.write_text(json.dumps(profile(BASE)), encoding="utf-8")
    assert drift.load_profile(good)["rows"] == 100
    cases = {
        "missing": tmp_path / "nope.json",
        "not json": tmp_path / "bad.json",
        "no columns": tmp_path / "cols.json",
        "no rows": tmp_path / "rows.json",
        "no kind": tmp_path / "kind.json",
        "text share": tmp_path / "share.json",
    }
    cases["not json"].write_text("{oops", encoding="utf-8")
    cases["no columns"].write_text(json.dumps({"rows": 1}), encoding="utf-8")
    cases["no rows"].write_text(json.dumps({"columns": {}}), encoding="utf-8")
    cases["no kind"].write_text(json.dumps({"rows": 1, "columns": {"a": {"missing_pct": 0}}}), encoding="utf-8")
    cases["text share"].write_text(json.dumps(
        {"rows": 1, "columns": {"a": {"kind": "number", "missing_pct": "lots"}}}), encoding="utf-8")
    for name, path in cases.items():
        with pytest.raises(ValueError):
            drift.load_profile(path)


def test_cli_exit_codes_and_output(tmp_path, capsys):
    before = tmp_path / "before.json"
    after = tmp_path / "after.json"
    before.write_text(json.dumps(profile(BASE)), encoding="utf-8")
    after.write_text(json.dumps(profile(dict(BASE, age=("text", 2.0, 60)))), encoding="utf-8")
    assert drift.main([str(before), str(before)]) == 0
    assert drift.main([str(before), str(after)]) == 0
    assert drift.main([str(before), str(after), "--fail-on-drift"]) == 1
    out = tmp_path / "drift.md"
    assert drift.main([str(before), str(after), "--out", str(out)]) == 0
    assert "Inferred type changed" in out.read_text(encoding="utf-8")
    assert drift.main([str(before), str(tmp_path / "missing.json")]) == 2


def test_real_profiles_from_the_sample_file(tmp_path):
    """Two profiles of real CSVs, one with a column removed and a share moved."""
    import csv
    import profiler

    source = Path(__file__).resolve().parent.parent / "sample_data" / "customers.csv"
    rows = list(csv.DictReader(source.open(encoding="utf-8")))
    changed = tmp_path / "changed.csv"
    with changed.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream)
        fields = [f for f in rows[0] if f != "newsletter"]
        writer.writerow(fields)
        for row in rows:
            writer.writerow([row[f] for f in fields])
    old = tmp_path / "old.json"
    new = tmp_path / "new.json"
    old.write_text(json.dumps(profiler.profile(profiler.load_csv(source)[0])), encoding="utf-8")
    new.write_text(json.dumps(profiler.profile(profiler.load_csv(changed)[0])), encoding="utf-8")
    result = drift.compare(drift.load_profile(old), drift.load_profile(new))
    assert result["columns_removed"] == ["newsletter"]
    assert result["rows_before"] == result["rows_after"] == 21
