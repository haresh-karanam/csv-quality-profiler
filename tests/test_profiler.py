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


def test_preserves_quoted_headers_and_assigns_unique_labels(tmp_path):
    p = write(tmp_path, '\ufeff"region, name",id, id ,id.1,,"line\nbreak"\nNorth,a,b,c,d,e\n')
    df, issues = pr.load_csv(p)
    assert list(df.columns) == ["region, name", "id", "id.2", "id.1", "column_5", "line\nbreak"]
    assert list(df.iloc[0]) == ["North", "a", "b", "c", "d", "e"]
    assert len(issues) == 2
    assert pr.profile(df, issues)["column_count"] == 6


@pytest.mark.parametrize("bad", ["a,b\n1\n", "a,b\n1,2,3\n", 'a,b\n"unterminated\n'])
def test_malformed_csv_fails_before_writing_reports(tmp_path, capsys, bad):
    src = write(tmp_path, bad)
    out = tmp_path / "report.md"
    with pytest.raises(SystemExit) as exc:
        pr.main([str(src), "--out", str(out)])
    assert exc.value.code == 2
    assert "line 2" in capsys.readouterr().err
    assert not out.exists()


def test_header_only_reports_zero_data_rows(tmp_path):
    df, issues = pr.load_csv(write(tmp_path, "a,b\n"))
    result = pr.profile(df, issues)
    assert result["rows"] == 0 and result["column_count"] == 2


@pytest.mark.parametrize("alias_kind", ["same", "symlink", "hardlink"])
def test_cannot_write_a_report_over_the_input(tmp_path, alias_kind):
    src = write(tmp_path, "a\n1\n2\n")
    alias = tmp_path / "alias.md"
    if alias_kind == "same":
        alias = src
    elif alias_kind == "symlink":
        alias.symlink_to(src)
    else:
        alias.hardlink_to(src)
    with pytest.raises(SystemExit) as exc:
        pr.main([str(src), "--out", str(alias)])
    assert exc.value.code == 2
    assert src.read_text() == "a\n1\n2\n"


def test_report_paths_cannot_overwrite_each_other(tmp_path):
    src = write(tmp_path, "a\n1\n2\n")
    dest = write(tmp_path, "old report", "report.md")
    with pytest.raises(SystemExit) as exc:
        pr.main([str(src), "--out", str(dest), "--json", str(dest)])
    assert exc.value.code == 2
    assert dest.read_text() == "old report"


def test_markdown_keeps_multiline_labels_and_markup_in_one_cell(tmp_path):
    df, issues = pr.load_csv(write(tmp_path, '"line\nbreak | <tag>",b\n1,2\n'))
    md = pr.render_markdown(pr.profile(df, issues), "data.csv")
    assert any(line.startswith("| line break &#124; &#60;tag&#62; |")
               for line in md.splitlines())


def test_number_parser_checks_thousands_and_finiteness():
    values = pd.Series(["-1,234.50", "+2e3", ".5", "12,34", "1,,000", "inf", "-Infinity", "1e500"])
    parsed = pr._to_number(values)
    assert parsed.iloc[:3].tolist() == [-1234.5, 2000.0, 0.5]
    assert parsed.iloc[3:].isna().all()


def test_numeric_profile_does_not_silently_count_bad_grouping():
    result = pr.classify_column(pd.Series(["10", "20", "30", "12,34", "-inf"]))
    assert result["kind"] == "number"
    assert result["stats"]["mean"] == 20.0
    assert any("2 non-numeric" in issue for issue in result["issues"])


def test_json_keeps_large_finite_aggregates(tmp_path):
    source = write(tmp_path, 'amount\n1.6e308\n1.5e308\n1.7e308\ninf\n')
    target = tmp_path / "report.json"
    assert pr.main([str(source), "--json", str(target)]) == 0

    def reject_constant(token):
        pytest.fail(f"non-standard JSON token: {token}")

    result = json.loads(target.read_text(), parse_constant=reject_constant)
    assert result["columns"]["amount"]["stats"]["mean"] == pytest.approx(1.6e308)
    assert result["columns"]["amount"]["stats"]["median"] == pytest.approx(1.6e308)
