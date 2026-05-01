"""
Store and format table relations for LLM context.
Relations are keyed by database (path or MySQL URL) and saved in schema_relations.json.
Keys never include credentials (no user/password in MySQL URLs).
"""
import json
import os
from typing import Any
from urllib.parse import urlparse

_RELATIONS_FILE = "schema_relations.json"


def _db_key(db_path: str | None) -> str:
    """Normalize db_path into a stable key for storage. Never includes credentials."""
    if not db_path or not db_path.strip():
        return ":default"
    s = db_path.strip()
    lower = s.lower()
    if lower.startswith("mysql+pymysql://"):
        s = "mysql://" + s[17:]
        lower = "mysql://"
    if lower.startswith("mysql://"):
        parsed = urlparse(s)
        host = parsed.hostname or ""
        port = parsed.port or 3306
        db = (parsed.path or "/").strip("/") or ""
        return f"mysql://{host}:{port}/{db}"
    return os.path.abspath(os.path.expanduser(s))


def _normalize_key(key: str) -> str:
    """Convert a stored key (possibly with credentials) to the safe key format."""
    if not key or key == ":default":
        return key
    k = key.strip()
    if k.lower().startswith("mysql+pymysql://"):
        k = "mysql://" + k[17:]
    if k.lower().startswith("mysql://"):
        parsed = urlparse(k)
        host = parsed.hostname or ""
        port = parsed.port or 3306
        db = (parsed.path or "/").strip("/") or ""
        return f"mysql://{host}:{port}/{db}"
    return k


def _path() -> str:
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), _RELATIONS_FILE)


def load_all() -> dict[str, list[dict[str, str]]]:
    """Load all relations: { db_key: [ ... ] }. Keys are normalized (no credentials)."""
    p = _path()
    if not os.path.isfile(p):
        return {}
    try:
        with open(p, encoding="utf-8") as f:
            data = json.load(f)
    except (json.JSONDecodeError, OSError):
        return {}
    if not isinstance(data, dict):
        return {}
    # Migrate to safe keys (strip credentials from any MySQL URL keys)
    out: dict[str, list[dict[str, str]]] = {}
    needs_rewrite = False
    for k, v in data.items():
        safe_key = _normalize_key(k)
        if safe_key != k:
            needs_rewrite = True
        rows = v if isinstance(v, list) else []
        if safe_key not in out:
            out[safe_key] = []
        out[safe_key].extend(rows)
    if needs_rewrite:
        with open(p, "w", encoding="utf-8") as f:
            json.dump(out, f, indent=2)
    return out


def _multi_key(conn_strs: list[str]) -> str:
    """Stable key for a set of connection strings (for multi-DB relations)."""
    if not conn_strs:
        return ":default"
    keys = sorted(_db_key(c) for c in conn_strs if c and str(c).strip())
    return "|".join(keys) if keys else ":default"


def get_relations(db_path: str | None) -> list[dict[str, str]]:
    """Relations for this database only (single-DB)."""
    key = _db_key(db_path)
    return list(load_all().get(key, []))


def get_relations_multi(conn_strs: list[str]) -> list[dict[str, str]]:
    """Relations for multiple databases (cross-DB). Each relation has from_alias, from_table, from_column, to_alias, to_table, to_column."""
    if not conn_strs or len(conn_strs) <= 1:
        return get_relations(conn_strs[0] if conn_strs else None)
    key = _multi_key(conn_strs)
    return list(load_all().get(key, []))


def save_relations(db_path: str | None, relations: list[dict[str, str]]) -> None:
    """Overwrite relations for this database."""
    key = _db_key(db_path)
    all_data = load_all()
    all_data[key] = relations
    with open(_path(), "w", encoding="utf-8") as f:
        json.dump(all_data, f, indent=2)


def save_relations_multi(conn_strs: list[str], relations: list[dict[str, str]]) -> None:
    """Overwrite relations for this multi-DB set."""
    key = _multi_key(conn_strs)
    all_data = load_all()
    all_data[key] = relations
    with open(_path(), "w", encoding="utf-8") as f:
        json.dump(all_data, f, indent=2)


def add_relation(
    db_path: str | None,
    from_table: str,
    from_column: str,
    to_table: str,
    to_column: str,
) -> None:
    """Append one relation (no duplicate check)."""
    rels = get_relations(db_path)
    rels.append({
        "from_table": from_table.strip(),
        "from_column": from_column.strip(),
        "to_table": to_table.strip(),
        "to_column": to_column.strip(),
    })
    save_relations(db_path, rels)


def remove_relation(
    db_path: str | None,
    from_table: str,
    from_column: str,
    to_table: str,
    to_column: str,
) -> None:
    """Remove one matching relation."""
    rels = get_relations(db_path)
    rels = [
        r
        for r in rels
        if not (
            r.get("from_table") == from_table
            and r.get("from_column") == from_column
            and r.get("to_table") == to_table
            and r.get("to_column") == to_column
        )
    ]
    save_relations(db_path, rels)


def add_relation_multi(
    conn_strs: list[str],
    from_alias: str,
    from_table: str,
    from_column: str,
    to_alias: str,
    to_table: str,
    to_column: str,
) -> None:
    """Append one cross-DB relation (alias.table.column -> alias.table.column)."""
    rels = get_relations_multi(conn_strs)
    rels.append({
        "from_alias": from_alias.strip(),
        "from_table": from_table.strip(),
        "from_column": from_column.strip(),
        "to_alias": to_alias.strip(),
        "to_table": to_table.strip(),
        "to_column": to_column.strip(),
    })
    save_relations_multi(conn_strs, rels)


def remove_relation_multi(
    conn_strs: list[str],
    from_alias: str,
    from_table: str,
    from_column: str,
    to_alias: str,
    to_table: str,
    to_column: str,
) -> None:
    """Remove one matching cross-DB relation."""
    rels = get_relations_multi(conn_strs)
    rels = [
        r
        for r in rels
        if not (
            r.get("from_alias") == from_alias
            and r.get("from_table") == from_table
            and r.get("from_column") == from_column
            and r.get("to_alias") == to_alias
            and r.get("to_table") == to_table
            and r.get("to_column") == to_column
        )
    ]
    save_relations_multi(conn_strs, rels)


def format_relations_for_llm(relations: list[dict[str, Any]]) -> str:
    """Turn relations into text appended to schema for the LLM. Supports both single-DB and multi-DB (alias) format."""
    if not relations:
        return ""
    lines = ["Relations (use these for JOINs):"]
    for r in relations:
        if r.get("from_alias") and r.get("to_alias"):
            # Multi-DB: alias.table.column -> alias.table.column
            fa, ft, fc = r.get("from_alias"), r.get("from_table"), r.get("from_column")
            ta, tt, tc = r.get("to_alias"), r.get("to_table"), r.get("to_column")
            if fa and ft and fc and ta and tt and tc:
                lines.append(f"- {fa}.{ft}.{fc} -> {ta}.{tt}.{tc}")
        else:
            # Single-DB: table.column -> table.column
            ft, fc, tt, tc = r.get("from_table"), r.get("from_column"), r.get("to_table"), r.get("to_column")
            if ft and fc and tt and tc:
                lines.append(f"- {ft}.{fc} -> {tt}.{tc}")
    if len(lines) == 1:
        return ""
    return "\n".join(lines)
