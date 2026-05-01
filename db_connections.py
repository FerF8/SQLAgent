"""
Named database connections: display name -> connection string (path or MySQL URL).
Stored in db_connections.json (add to .gitignore to avoid committing credentials).
"""
import json
import os

_CONNECTIONS_FILE = "db_connections.json"


def _path() -> str:
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), _CONNECTIONS_FILE)


def load_all() -> dict[str, str]:
    """Load all named connections: { "Display Name": "path or mysql://...", ... }."""
    p = _path()
    if not os.path.isfile(p):
        return {}
    try:
        with open(p, encoding="utf-8") as f:
            data = json.load(f)
    except (json.JSONDecodeError, OSError):
        return {}
    return data if isinstance(data, dict) else {}


def save_all(connections: dict[str, str]) -> None:
    """Overwrite the connections file."""
    with open(_path(), "w", encoding="utf-8") as f:
        json.dump(connections, f, indent=2)


def list_names() -> list[str]:
    """Return sorted list of connection display names."""
    return sorted(load_all().keys())


def get_connection_string(name_or_path: str) -> str:
    """
    Resolve user input to the actual connection string.
    If name_or_path is a saved connection name, return its connection string.
    Otherwise return name_or_path as-is (custom path/URL).
    """
    if not name_or_path or not name_or_path.strip():
        return name_or_path or ""
    s = name_or_path.strip()
    all_ = load_all()
    return all_.get(s, s)


def add(name: str, connection_string: str) -> None:
    """Add or update a named connection."""
    name = name.strip()
    if not name:
        raise ValueError("Connection name is required.")
    data = load_all()
    data[name] = connection_string.strip()
    save_all(data)


def remove(name: str) -> None:
    """Remove a named connection by display name."""
    data = load_all()
    data.pop(name, None)
    save_all(data)
