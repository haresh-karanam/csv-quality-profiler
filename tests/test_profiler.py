"""Tests for csv-quality-profiler, on small CSVs written to a temp dir."""
import json
import subprocess
import sys
from pathlib import Path

import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import profiler as pr


def write(tmp_path, text, name="data.csv"):
    p = tmp_path / name
    p.write_text(text, encoding="utf-8")
    return p


def test_missing_tokens_normalised(tmp_path):
    p = write(tmp_path, "a,b\n1,x\nn/a,y\n-,z\n?,x\n")
    df, issues = pr.load_csv(p)
    assert issues == []
    assert df["a"].isna().sum() == 3
    assert df["b"].notna().all()


def test_duplicate_header_flagged(tmp_path):
    p = write(tmp_path, "a,a\n1,2\n")
    df, issues = pr.load_csv(p)
    assert any("duplicate column name" in i for i in issues)


def test_numeric_column_stats_and_mixed_types():
    s = pd.Series(["10", "20", "30", "oops"])
    c = pr.classify_column(s)
    assert c["kind"] == "number"
    assert c["stats"]["max"] == 30.0
    assert any("mixed types" in i for i in c["issues"])


def test_date_column_dayfirst_range():
    s = pd.Series(["31/01/2026", "15/02/2026", "03/03/2026", "not a date"])
    c = pr.classify_column(s)
    assert c["kind"] == "date"
    assert c["stats"] == {"min": "2026-01-31", "max": "2026-03-03"}
    assert any("unparseable date" in i for i in c["issues"])


def test_boolean_and_categorical_and_text():
    assert pr.classify_column(pd.Series(["yes", "no", "yes", "no"]))["kind"] == "boolean"
    cat = pr.classify_column(pd.Series(["red", "blue", "red", "green", "red"]))
    assert cat["kind"] == "categorical"
    assert cat["stats"]["top"][0] == {"value": "red", "count": 3}
    txt = pr.classify_column(pd.Series([f"user-{i}" for i in range(50)]))
    assert txt["kind"] == "text"
    assert any("high cardinality" in i for i in txt["issues"])


def test_constant_column_flagged():
    c = pr.classify_column(pd.Series(["same", "same", "same"]))
    assert c["kind"] == "constant"
    assert any("constant column" in i for i in c["issues"])


def test_high_missing_and_outliers():
    mostly_missing = pd.Series(["1", None, None, None, None])
    assert any("high missing" in i for i in pr.classify_column(mostly_missing)["issues"])
    outlier = pd.Series([str(x) for x in [10, 11, 12, 11, 10, 12, 11, 10, 1000]])
    assert any("outlier" in i for i in pr.classify_column(outlier)["issues"])


def test_profile_rows_and_issue_rollup():
    df = pd.DataFrame({"a": ["1", "1", "2"], "b": [None, None, None]})
    p = pr.profile(df, [])
    assert p["rows"] == 3 and p["column_count"] == 2
    assert any("fully duplicated row" in i for i in p["issues"])
    assert any(i.startswith("b:") and "constant" in i for i in p["issues"])


def test_empty_file(tmp_path):
    p = write(tmp_path, "")
    df, issues = pr.load_csv(p)
    assert df.empty and issues == ["file is empty"]
    assert pr.profile(df, issues)["rows"] == 0


def test_markdown_and_json_and_fail_flag(tmp_path):
    csv = write(tmp_path, "a,b\n1,x\n2,x\n1,x\nn/a,y\n")
    md = tmp_path / "report.md"
    js = tmp_path / "report.json"
    rc = pr.main([str(csv), "--out", str(md), "--json", str(js), "--fail-on-issues"])
    assert rc == 1  # duplicate row + missing token are issues
    text = md.read_text()
    assert text.startswith("# Data quality report: `data.csv`")
    assert "| a | number |" in text
    parsed = json.loads(js.read_text())
    assert parsed["rows"] == 4
    assert any("fully duplicated row" in i for i in parsed["issues"])
    # a clean file exits 0 under the flag
    clean = write(tmp_path, "a\n1\n2\n3\n", name="clean.csv")
    assert pr.main([str(clean), "--fail-on-issues"]) == 0


def test_cli_end_to_end(tmp_path):
    csv = write(tmp_path, "a\n1\n2\n2\n")
    md = tmp_path / "r.md"
    r = subprocess.run([sys.executable, str(Path(pr.__file__)), str(csv), "--out", str(md)],
                       capture_output=True, text=True)
    assert r.returncode == 0
    assert "1 issue(s)" in r.stderr
    assert md.exists()
