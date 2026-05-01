"""
Database layer: schema introspection and read-only SQL execution.
Supports SQLite (file path or :memory:) and MySQL (connection URL).
Timeout and connection errors are caught and surfaced with clear messages.
"""
import os
import sqlite3
from typing import Any
from urllib.parse import urlparse, unquote

# Set on connections to distinguish backend
SQLITE = "sqlite"
MYSQL = "mysql"

# Default timeouts (seconds). Override with DB_TIMEOUT env var.
DEFAULT_CONNECT_TIMEOUT = 30


def _get_timeout() -> float:
    """Connection/query timeout from DB_TIMEOUT env (seconds)."""
    try:
        return max(1.0, float(os.environ.get("DB_TIMEOUT", DEFAULT_CONNECT_TIMEOUT)))
    except (TypeError, ValueError):
        return DEFAULT_CONNECT_TIMEOUT


def _is_timeout_error(exc: BaseException) -> bool:
    """True if the exception is timeout-related."""
    msg = str(exc).lower()
    if "timeout" in msg or "timed out" in msg:
        return True
    if isinstance(exc, TimeoutError):
        return True
    # SQLite busy timeout often surfaces as "database is locked"
    if isinstance(exc, sqlite3.OperationalError) and "locked" in msg:
        return True
    # PyMySQL: OperationalError with timeout errno (2006) or message
    if type(exc).__name__ == "OperationalError" and "2006" in str(getattr(exc, "args", ())):
        return True
    return False


def _normalize_db_error(exc: BaseException) -> str:
    """Return a user-friendly message for DB errors, emphasizing timeouts."""
    if _is_timeout_error(exc):
        return f"Database timeout: {exc!s}"
    return str(exc)


class _ConnectionWrapper:
    """Wraps a DB connection so we can attach _db_type (sqlite3.Connection doesn't allow new attrs)."""
    __slots__ = ("_conn", "_db_type")

    def __init__(self, conn: Any, db_type: str) -> None:
        self._conn = conn
        self._db_type = db_type

    def execute(self, *args: Any, **kwargs: Any) -> Any:
        return self._conn.execute(*args, **kwargs)

    def cursor(self, *args: Any, **kwargs: Any) -> Any:
        return self._conn.cursor(*args, **kwargs)

    def close(self) -> None:
        self._conn.close()


def _is_mysql_url(db_path: str) -> bool:
    return db_path is not None and (
        db_path.strip().lower().startswith("mysql://")
        or db_path.strip().lower().startswith("mysql+pymysql://")
    )


def _parse_mysql_url(url: str) -> dict[str, Any]:
    """Parse mysql:// or mysql+pymysql:// URL into connection kwargs."""
    # Normalize to one scheme for parsing
    s = url.strip()
    if s.lower().startswith("mysql+pymysql://"):
        s = "mysql://" + s[17:]
    elif s.lower().startswith("mysql://"):
        s = s
    else:
        raise ValueError("Invalid MySQL URL")
    parsed = urlparse(s)
    if parsed.hostname is None:
        raise ValueError("Invalid MySQL URL: missing host")
    kwargs: dict[str, Any] = {
        "host": parsed.hostname,
        "user": unquote(parsed.username or ""),
        "password": unquote(parsed.password or "") or None,
        "database": (parsed.path or "/").strip("/") or None,
        "port": parsed.port or 3306,
        "cursorclass": None,  # set below for DictCursor
    }
    try:
        import pymysql.cursors
        kwargs["cursorclass"] = pymysql.cursors.DictCursor
    except Exception:
        pass
    return kwargs


def _mysql_host_port(conn_str: str) -> tuple[str, int]:
    """Return (host, port) for a MySQL URL. Used to check same server."""
    kwargs = _parse_mysql_url(conn_str)
    return (kwargs["host"], kwargs["port"])


def get_connection(db_path: str | None):
    """
    Open a database connection.
    - If db_path is None or ':memory:', use SQLite in-memory.
    - If db_path looks like a path (no scheme), use SQLite file.
    - If db_path starts with mysql:// or mysql+pymysql://, use MySQL.
    Raises ValueError with a clear message on timeout or connection failure.
    """
    timeout = _get_timeout()
    try:
        if db_path is None or db_path.strip() == "" or db_path.strip() == ":memory:":
            conn = sqlite3.connect(":memory:", timeout=timeout)
            conn.row_factory = sqlite3.Row
            return _ConnectionWrapper(conn, SQLITE)

        if _is_mysql_url(db_path):
            import pymysql
            kwargs = _parse_mysql_url(db_path)
            connect_kw = {k: v for k, v in kwargs.items() if v is not None}
            connect_kw["connect_timeout"] = int(timeout)
            conn = pymysql.connect(**connect_kw)
            return _ConnectionWrapper(conn, MYSQL)

        # SQLite file
        conn = sqlite3.connect(db_path, timeout=timeout)
        conn.row_factory = sqlite3.Row
        return _ConnectionWrapper(conn, SQLITE)
    except sqlite3.OperationalError as e:
        raise ValueError(_normalize_db_error(e)) from e
    except Exception as e:
        if "pymysql" in type(e).__module__ or "MySQLdb" in type(e).__module__:
            raise ValueError(_normalize_db_error(e)) from e
        raise


def get_connection_multi(conn_strs: list[str]) -> tuple[Any, list[str]]:
    """
    Open a connection for multiple databases.
    - All SQLite: first is main, rest attached as db1, db2, ...; aliases = ["main", "db1", "db2", ...].
    - All MySQL (same server): one connection; aliases = list of database names. Use database.table in SQL.
    - Mixed or MySQL different servers: raises ValueError.
    """
    conn_strs = [s.strip() for s in conn_strs if s and s.strip()]
    if not conn_strs:
        conn = get_connection(None)
        return conn, ["main"]
    if len(conn_strs) == 1:
        conn = get_connection(conn_strs[0])
        db_type = getattr(conn, "_db_type", SQLITE)
        if db_type == MYSQL:
            kwargs = _parse_mysql_url(conn_strs[0])
            db_name = kwargs.get("database")
            return conn, [db_name] if db_name else ["main"]
        return conn, ["main"]

    mysql_count = sum(1 for s in conn_strs if _is_mysql_url(s))
    sqlite_count = len(conn_strs) - mysql_count
    if mysql_count and sqlite_count:
        raise ValueError("Multi-DB cannot mix SQLite and MySQL. Use all SQLite or all MySQL (same server).")

    if mysql_count:
        # All MySQL: must be same host:port
        host, port = _mysql_host_port(conn_strs[0])
        db_names: list[str] = []
        for s in conn_strs:
            h, p = _mysql_host_port(s)
            if (h, p) != (host, port):
                raise ValueError(
                    "Multi-DB MySQL only supports multiple databases on the same server (same host and port)."
                )
            kwargs = _parse_mysql_url(s)
            db = (kwargs.get("database") or "").strip()
            if db and db not in db_names:
                db_names.append(db)
        if not db_names:
            raise ValueError("At least one MySQL URL must include a database name.")
        import pymysql
        timeout = _get_timeout()
        kwargs = _parse_mysql_url(conn_strs[0])
        connect_kw = {k: v for k, v in kwargs.items() if v is not None}
        connect_kw["connect_timeout"] = int(timeout)
        conn = pymysql.connect(**connect_kw)
        return _ConnectionWrapper(conn, MYSQL), db_names

    # All SQLite
    timeout = _get_timeout()
    conn = sqlite3.connect(conn_strs[0], timeout=timeout)
    conn.row_factory = sqlite3.Row
    for i in range(1, len(conn_strs)):
        alias = f"db{i}"
        conn.execute("ATTACH DATABASE ? AS " + alias, (conn_strs[i],))
    return _ConnectionWrapper(conn, SQLITE), ["main"] + [f"db{i}" for i in range(1, len(conn_strs))]


def get_schema_multi(conn, aliases: list[str]) -> str:
    """
    Combined schema for a multi-DB connection.
    SQLite: alias = main, db1, db2 (attached). MySQL: alias = database name. Use alias.table in SQL.
    """
    db_type = getattr(conn, "_db_type", SQLITE)
    c = conn._conn if isinstance(conn, _ConnectionWrapper) else conn

    if db_type == MYSQL:
        return _get_schema_mysql_multi(c, aliases)

    lines = [
        "Tables (use the given alias in SQL, e.g. main.employees, db1.departments):",
    ]
    for alias in aliases:
        try:
            cursor = c.execute(
                f"SELECT name FROM {alias}.sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
            tables = [row[0] for row in cursor.fetchall()]
        except sqlite3.OperationalError:
            continue
        for table in tables:
            cursor = c.execute(f"PRAGMA {alias}.table_info({table})")
            col_infos = cursor.fetchall()
            col_desc = ", ".join(f"{col[1]} ({col[2]})" for col in col_infos)
            lines.append(f"- {alias}.{table}({col_desc})")
    if len(lines) == 1:
        return "No user tables found."
    return "\n".join(lines)


def _get_schema_mysql_multi(conn, db_names: list[str]) -> str:
    """Combined schema for multiple MySQL databases on one connection. Use database.table in SQL."""
    lines = [
        "Tables (use database.table in SQL, e.g. orders.customers, inventory.products):",
    ]
    for db in db_names:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT table_name FROM information_schema.tables
                WHERE table_schema = %s AND table_type = 'BASE TABLE'
                ORDER BY table_name
                """,
                (db,),
            )
            rows = cur.fetchall()
        tables = []
        for r in rows:
            if isinstance(r, dict):
                tables.append(r.get("table_name") or r.get("TABLE_NAME") or next(iter(r.values())))
            else:
                tables.append(r[0])
        for table in tables:
            with conn.cursor() as cur:
                cur.execute(f"DESCRIBE `{db}`.`{table}`")
                columns = cur.fetchall()
            if columns and isinstance(columns[0], dict):
                col_desc = ", ".join(
                    f"{c.get('Field') or c.get('FIELD') or ''} ({c.get('Type') or c.get('TYPE') or ''})"
                    for c in columns
                )
            else:
                col_desc = ", ".join(f"{c[0]} ({c[1]})" for c in columns)
            lines.append(f"- {db}.{table}({col_desc})")
    if len(lines) == 1:
        return "No user tables found."
    return "\n".join(lines)


def get_schema_tables_multi(conn, aliases: list[str]) -> dict[str, dict[str, list[str]]]:
    """
    Return { alias: { table_name: [col1, col2, ...] } } for multi-DB UI.
    """
    db_type = getattr(conn, "_db_type", SQLITE)
    c = conn._conn if isinstance(conn, _ConnectionWrapper) else conn

    if db_type == MYSQL:
        out: dict[str, dict[str, list[str]]] = {}
        for db in aliases:
            with c.cursor() as cur:
                cur.execute(
                    """
                    SELECT table_name FROM information_schema.tables
                    WHERE table_schema = %s AND table_type = 'BASE TABLE'
                    ORDER BY table_name
                    """,
                    (db,),
                )
                rows = cur.fetchall()
            tables = []
            for r in rows:
                if isinstance(r, dict):
                    tables.append(r.get("table_name") or r.get("TABLE_NAME") or next(iter(r.values())))
                else:
                    tables.append(r[0])
            out[db] = {}
            for table in tables:
                with c.cursor() as cur:
                    cur.execute(f"DESCRIBE `{db}`.`{table}`")
                    cols = cur.fetchall()
                out[db][table] = [
                    c.get("Field") or c.get("FIELD") or (c[0] if not isinstance(c, dict) else next(iter(c.values())))
                    for c in cols
                ]
        return out

    out = {}
    for alias in aliases:
        try:
            cursor = c.execute(
                f"SELECT name FROM {alias}.sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
            tables = [row[0] for row in cursor.fetchall()]
        except sqlite3.OperationalError:
            out[alias] = {}
            continue
        out[alias] = {}
        for table in tables:
            cursor = c.execute(f"PRAGMA {alias}.table_info({table})")
            out[alias][table] = [col[1] for col in cursor.fetchall()]
    return out


def get_schema(conn) -> str:
    """
    Return a readable schema summary for the LLM: tables and their columns.
    Raises ValueError on timeout or other DB errors.
    """
    db_type = getattr(conn, "_db_type", SQLITE)
    c = conn._conn if isinstance(conn, _ConnectionWrapper) else conn
    try:
        if db_type == MYSQL:
            return _get_schema_mysql(c)
        return _get_schema_sqlite(c)
    except sqlite3.Error as e:
        raise ValueError(_normalize_db_error(e)) from e
    except Exception as e:
        if "pymysql" in type(e).__module__ or "MySQLdb" in type(e).__module__:
            raise ValueError(_normalize_db_error(e)) from e
        raise


def get_schema_tables(conn) -> dict[str, list[str]]:
    """
    Return tables and their column names for UI/relations: { "table_name": ["col1", "col2", ...] }.
    Raises ValueError on timeout or other DB errors.
    """
    db_type = getattr(conn, "_db_type", SQLITE)
    c = conn._conn if isinstance(conn, _ConnectionWrapper) else conn
    try:
        if db_type == MYSQL:
            return _get_schema_tables_mysql(c)
        return _get_schema_tables_sqlite(c)
    except sqlite3.Error as e:
        raise ValueError(_normalize_db_error(e)) from e
    except Exception as e:
        if "pymysql" in type(e).__module__ or "MySQLdb" in type(e).__module__:
            raise ValueError(_normalize_db_error(e)) from e
        raise


def _get_schema_tables_sqlite(conn: sqlite3.Connection) -> dict[str, list[str]]:
    cursor = conn.execute(
        """
        SELECT name FROM sqlite_master
        WHERE type = 'table' AND name NOT LIKE 'sqlite_%'
        ORDER BY name
        """
    )
    tables = [row[0] for row in cursor.fetchall()]
    out: dict[str, list[str]] = {}
    for table in tables:
        cursor = conn.execute(f"PRAGMA table_info({table})")
        columns = [c["name"] for c in cursor.fetchall()]
        out[table] = columns
    return out


def _get_schema_sqlite(conn: sqlite3.Connection) -> str:
    tables_dict = _get_schema_tables_sqlite(conn)
    if not tables_dict:
        return "No user tables found."
    lines = []
    for table, columns in tables_dict.items():
        cursor = conn.execute(f"PRAGMA table_info({table})")
        col_infos = cursor.fetchall()
        col_desc = ", ".join(f"{c['name']} ({c['type']})" for c in col_infos)
        lines.append(f"- {table}({col_desc})")
    return "\n".join(lines)


def _get_schema_tables_mysql(conn) -> dict[str, list[str]]:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT table_name FROM information_schema.tables
            WHERE table_schema = DATABASE()
            AND table_type = 'BASE TABLE'
            ORDER BY table_name
            """
        )
        rows = cur.fetchall()
    tables = []
    for r in rows:
        if isinstance(r, dict):
            tables.append(r.get("table_name") or r.get("TABLE_NAME") or next(iter(r.values())))
        else:
            tables.append(r[0])
    out: dict[str, list[str]] = {}
    for table in tables:
        with conn.cursor() as cur:
            cur.execute(f"DESCRIBE `{table}`")
            columns = cur.fetchall()
        if columns and isinstance(columns[0], dict):
            out[table] = [c["Field"] for c in columns]
        else:
            out[table] = [c[0] for c in columns]
    return out


def _get_schema_mysql(conn) -> str:
    tables_dict = _get_schema_tables_mysql(conn)
    if not tables_dict:
        return "No user tables found."
    lines = []
    for table, col_names in tables_dict.items():
        with conn.cursor() as cur:
            cur.execute(f"DESCRIBE `{table}`")
            columns = cur.fetchall()
        if columns and isinstance(columns[0], dict):
            col_desc = ", ".join(f"{c['Field']} ({c['Type']})" for c in columns)
        else:
            col_desc = ", ".join(f"{c[0]} ({c[1]})" for c in columns)
        lines.append(f"- {table}({col_desc})")
    return "\n".join(lines)


def execute_read_only(conn, sql: str) -> tuple[list[dict[str, Any]] | None, str | None]:
    """
    Execute SQL that is expected to be read-only (SELECT).
    Returns (rows, None) on success, or (None, error_message) on failure.
    Rejects obvious write operations for safety.
    """
    sql_upper = sql.strip().upper()
    for keyword in ("INSERT", "UPDATE", "DELETE", "DROP", "CREATE", "ALTER", "TRUNCATE"):
        if keyword in sql_upper:
            return None, f"Rejected: '{keyword}' statements are not allowed (read-only)."

    db_type = getattr(conn, "_db_type", SQLITE)
    c = conn._conn if isinstance(conn, _ConnectionWrapper) else conn
    if db_type == MYSQL:
        return _execute_read_only_mysql(c, sql)
    return _execute_read_only_sqlite(c, sql)


def _execute_read_only_sqlite(conn: sqlite3.Connection, sql: str) -> tuple[list[dict[str, Any]] | None, str | None]:
    try:
        cursor = conn.execute(sql)
        rows = cursor.fetchall()
        return [dict(row) for row in rows], None
    except sqlite3.Error as e:
        return None, _normalize_db_error(e)


def _execute_read_only_mysql(conn, sql: str) -> tuple[list[dict[str, Any]] | None, str | None]:
    try:
        cur = conn.cursor()
        cur.execute(sql)
        rows = cur.fetchall()
        desc = cur.description
        cur.close()
        if not rows:
            return [], None
        if isinstance(rows[0], dict):
            return rows, None
        names = [d[0] for d in desc] if desc else []
        return [dict(zip(names, row)) for row in rows], None
    except Exception as e:
        return None, _normalize_db_error(e)


def close_connection(conn) -> None:
    """Close the connection. Safe for both SQLite and MySQL."""
    if hasattr(conn, "close"):
        conn.close()
