"""surface_key: the pure classifier behind shared-surface collision hints."""

import pytest

from anvil.claims.conflicts import surface_key


@pytest.mark.parametrize(
    ("path", "key"),
    [
        # Directory surfaces match a whole path component, at any depth.
        ("migrations/0007_add_orders.sql", "migrations"),
        ("db/migrations/0007_add_orders.sql", "db/migrations"),
        ("db/migrations/0007_add_invoices.sql", "db/migrations"),
        ("app/migrate/versions/a1.py", "app/migrate"),
        ("src/generated/client/types.ts", "src/generated"),
        # The key is scoped, so sibling apps stay distinct.
        ("billing/migrations/0002.py", "billing/migrations"),
        # Not a component match, and not a directory.
        ("src/notmigrations/x.sql", None),
        ("src/migrations_old/x.sql", None),
        ("docs/migrations", None),
        # File surfaces match the basename, case-insensitively.
        ("services/api/package.json", "services/api/package.json"),
        ("services/web/package.json", "services/web/package.json"),
        ("Cargo.toml", "cargo.toml"),
        ("Cargo.lock", "cargo.lock"),
        ("bin/uv.lock", "bin/uv.lock"),
        ("Gemfile", "gemfile"),
        ("go.sum", "go.sum"),
        ("app/build.gradle.kts", "app/build.gradle.kts"),
        ("src/App/App.csproj", "src/app/app.csproj"),
        ("requirements-dev.txt", "requirements-dev.txt"),
        ("src/api/types.generated.ts", "src/api/types.generated.ts"),
        (".env.example", ".env.example"),
        # Spelling is normalized.
        (".\\db\\Migrations\\0001.sql", "db/migrations"),
        ("./pyproject.toml", "pyproject.toml"),
        # Ordinary paths are not surfaces.
        ("src/app/main.py", None),
        ("README.md", None),
        ("package.json.bak", None),
        (".env", None),
        ("", None),
        ("./", None),
    ],
)
def test_surface_key(path: str, key: str | None) -> None:
    assert surface_key(path) == key


def test_differently_named_migrations_share_a_surface() -> None:
    a = surface_key("db/migrations/0007_add_orders.sql")
    b = surface_key("db/migrations/0007_add_invoices.sql")
    assert a == b == "db/migrations"
