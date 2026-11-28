"""SQLite path setup. Session tables are added with the session layer."""

from pathlib import Path


def ensure_sqlite_parent(db_path: str) -> Path:
    """Create the parent directory for the SQLite file and return the file path."""
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    return path
