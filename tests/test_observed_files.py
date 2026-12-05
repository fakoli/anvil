"""compare_observed_files: the pure comparison behind the observed-files report
(#299) — what a branch changed against the claim's scope and the report."""

from typing import Any

from anvil.claims.conflicts import MAX_OBSERVED_FILES_LISTED, compare_observed_files


def _findings(
    observed: list[str], expected: list[str], reported: list[str]
) -> dict[str, Any]:
    """The three finding lists, after checking every count is its list's."""
    report: dict[str, Any] = compare_observed_files(observed, expected, reported)
    assert report.pop("files") == observed
    assert report.pop("files_count") == len(observed)
    lists = {name: report[name] for name in report if not name.endswith("_count")}
    if reported:  # with nothing reported one count deliberately outruns its list
        assert all(report[f"{name}_count"] == len(lists[name]) for name in lists)
    return lists


def test_change_inside_scope_and_fully_reported_finds_nothing() -> None:
    assert _findings(
        ["src/a.py", "src/b.py"], ["src/a.py", "src/b.py", "src/c.py"],
        ["src/b.py", "src/a.py"],
    ) == {"outside_scope": [], "reported_not_changed": [], "changed_not_reported": []}


def test_file_outside_the_declared_scope_is_drift() -> None:
    lists = _findings(
        ["docs/extra.md", "src/a.py"], ["src/a.py"], ["docs/extra.md", "src/a.py"]
    )
    assert lists["outside_scope"] == ["docs/extra.md"]


def test_empty_scope_means_unknown_not_covers_nothing() -> None:
    """The claim-guard rule: no declared scope reports no drift at all."""
    lists = _findings(["docs/extra.md", "src/a.py"], [], ["docs/extra.md", "src/a.py"])
    assert lists["outside_scope"] == []


def test_report_and_diff_disagree_in_both_directions() -> None:
    lists = _findings(
        ["src/a.py", "src/b.py"], [], ["src/a.py", "src/ghost.py", "src/ghost.py"]
    )
    assert lists["reported_not_changed"] == ["src/ghost.py"]  # once, not per mention
    assert lists["changed_not_reported"] == ["src/b.py"]


def test_nothing_reported_is_a_count_not_a_list_of_every_file() -> None:
    report = compare_observed_files(["src/a.py", "src/b.py"], [], [])
    assert report["changed_not_reported"] == []
    assert report["changed_not_reported_count"] == 2
    assert report["reported_not_changed_count"] == 0


def test_paths_match_as_the_overlap_gates_match_them() -> None:
    """Relative spelling, separators and case are the gates' identity, so a
    scope or a report written differently from git's name is still the file."""
    lists = _findings(
        ["src/a.py", "src/b.py", "src/c.py"],
        ["./src/A.py", "src\\b.py", "lib/../src/c.py"],
        ["./src/a.py", "SRC/B.PY", "src/./c.py"],
    )
    assert lists == {
        "outside_scope": [], "reported_not_changed": [], "changed_not_reported": [],
    }


def test_directory_or_pattern_in_scope_covers_only_itself() -> None:
    """No gate reads an entry as a directory or a glob, and neither does this."""
    lists = _findings(["src/a.py"], ["src/", "src", "src/*.py"], ["src/a.py"])
    assert lists["outside_scope"] == ["src/a.py"]


def test_names_the_portable_path_rules_reject_are_compared_as_written() -> None:
    """Git may name anything, and a report is free text: neither may raise."""
    observed = ["aux.c", "what?.txt", "trailing. /x"]
    lists = _findings(observed, ["src/a.py"], ["what?.txt", "/abs/aux.c", "../up.py", ""])
    assert lists["outside_scope"] == observed
    assert lists["changed_not_reported"] == ["aux.c", "trailing. /x"]
    assert lists["reported_not_changed"] == ["/abs/aux.c", "../up.py", ""]


def test_each_list_is_capped_and_its_count_is_not() -> None:
    total = MAX_OBSERVED_FILES_LISTED + 50
    observed = [f"src/f{index:04}.py" for index in range(total)]
    reported = [f"gone/f{index:04}.py" for index in range(total)]
    report = compare_observed_files(observed, ["only/this.py"], reported)
    for name in ("files", "outside_scope", "reported_not_changed", "changed_not_reported"):
        assert len(report[name]) == MAX_OBSERVED_FILES_LISTED, name  # type: ignore[arg-type]
        assert report[f"{name}_count"] == total, name
    assert report["files"] == observed[:MAX_OBSERVED_FILES_LISTED]
