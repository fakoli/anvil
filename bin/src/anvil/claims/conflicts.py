"""Portable file identity for claim conflict comparisons, without filesystem I/O."""

from collections.abc import Iterable
from fnmatch import fnmatchcase

from anvil.planning.inference import _canonical_project_path


def canonical_claim_file_scope(paths: Iterable[str]) -> set[str]:
    """Compare legacy and canonical reservations using execution-plan identity.

    Keep the authored spellings in events and proof bindings. Comparisons alone
    normalize relative spellings and conservatively fold case, as bundle wave
    planning does. Invalid reservations raise BundlePlanningError; callers must
    refuse the candidate rather than discard an uncomparable active lock.
    """
    return {_canonical_project_path(path).casefold() for path in paths}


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
