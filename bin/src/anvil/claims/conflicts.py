"""Portable file identity for claim conflict comparisons, without filesystem I/O."""

from collections.abc import Iterable
from fnmatch import fnmatchcase

from anvil.planning.inference import BundlePlanningError, _canonical_project_path

# Paths carried per list in an observed-files report. The counts are exact.
MAX_OBSERVED_FILES_LISTED = 200


def canonical_claim_file_scope(paths: Iterable[str]) -> set[str]:
    """Compare legacy and canonical reservations using execution-plan identity.

    Keep the authored spellings in events and proof bindings. Comparisons alone
    normalize relative spellings and conservatively fold case, as bundle wave
    planning does. Invalid reservations raise BundlePlanningError; callers must
    refuse the candidate rather than discard an uncomparable active lock.
    """
    return {_canonical_project_path(path).casefold() for path in paths}


def _file_identity(path: str) -> str:
    """The identity ``canonical_claim_file_scope`` compares by, without the
    refusal: a name from git or from a report is data, not a reservation, so
    one the portable-path rules reject is compared as it is written."""
    try:
        return _canonical_project_path(path).casefold()
    except BundlePlanningError:
        return path


def compare_observed_files(
    observed: Iterable[str], expected: Iterable[str], reported: Iterable[str]
) -> dict[str, object]:
    """Compare the files a branch changed with the claim's scope and the report.

    *observed* is what git says the branch changed, *expected* the claim's
    ``expected_files``, *reported* the list given at submit. Returns four
    lists, each with its exact ``<name>_count`` beside it:

    - ``files``: *observed*, as given.
    - ``outside_scope``: observed and not in *expected*. Always empty when
      *expected* is: no declared scope means unknown, not "covers nothing".
    - ``reported_not_changed``: reported and not observed.
    - ``changed_not_reported``: observed and not reported. When nothing was
      reported the list stays empty and only the count speaks: every entry
      would repeat ``files``.

    Entries are whole paths, matched as the overlap gates match them; a
    directory or a pattern in *expected* covers nothing but itself. A list
    holds at most ``MAX_OBSERVED_FILES_LISTED`` paths, each spelled as its
    source spelled it. Pure: no I/O.
    """
    files = list(observed)
    told = list(dict.fromkeys(reported))
    scope = {_file_identity(path) for path in expected}
    said = {_file_identity(path) for path in told}
    changed = {_file_identity(path) for path in files}
    lists = {
        "files": files,
        "outside_scope": [
            path for path in files if scope and _file_identity(path) not in scope
        ],
        "reported_not_changed": [
            path for path in told if _file_identity(path) not in changed
        ],
        "changed_not_reported": [
            path for path in files if _file_identity(path) not in said
        ],
    }
    report: dict[str, object] = {}
    for name, paths in lists.items():
        report[name] = paths[:MAX_OBSERVED_FILES_LISTED]
        report[f"{name}_count"] = len(paths)
    if not said:
        report["changed_not_reported"] = []
    return report


# Directories whose files collide by being siblings, not by sharing a name:
# two branches that each add a migration merge cleanly and still clash.
_SURFACE_DIRS = frozenset({"migrations", "migrate", "generated"})

# Files that many unrelated changes funnel through: package manifests,
# lockfiles, generated sources, env templates. Basename globs, matched
# case-insensitively.
# ponytail: constants, not config. Make the list configurable when a real
# project needs a different one.
_SURFACE_FILE_GLOBS = (
    "package.json", "pyproject.toml", "setup.py", "setup.cfg", "requirements*.txt",
    "pipfile", "cargo.toml", "go.mod", "gemfile", "pom.xml", "build.gradle*",
    "*.csproj", "composer.json",
    "*.lock", "package-lock.json", "npm-shrinkwrap.json", "pnpm-lock.yaml",
    "go.sum", "bun.lockb",
    "*.generated.*",
    ".env.example", ".env.sample", ".env.template",
)


def surface_key(path: str) -> str | None:
    """Name the shared surface a path belongs to, or None.

    Two change sets that produce the same key may collide even when their
    paths differ or their edits merge textually. A heuristic: a shared key is
    a prompt to look, never proof. Pure and total: no I/O, never raises.

    The key is scoped to its directory so `app1/migrations` and
    `app2/migrations`, or two packages' manifests, stay distinct.
    """
    parts = [p for p in path.replace("\\", "/").casefold().split("/") if p not in ("", ".")]
    if not parts:
        return None
    for index, part in enumerate(parts[:-1]):
        if part in _SURFACE_DIRS:
            return "/".join(parts[: index + 1])
    if any(fnmatchcase(parts[-1], glob) for glob in _SURFACE_FILE_GLOBS):
        return "/".join(parts)
    return None
