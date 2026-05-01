#!/usr/bin/env python3
"""
Minimal web UI for the SQL agent (human-in-the-loop).
Run: uv run python app.py
Environment: loaded from .env if present (see .env.example).
"""
import os
from functools import wraps

from dotenv import load_dotenv

# Load .env from the directory containing this script (project root), not cwd
_env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
load_dotenv(_env_path)

import json
from urllib.parse import quote, urlparse

from flask import Flask, redirect, render_template_string, request, session, url_for

from agent import get_backend, propose_sql, summarize_results
from db import (
    execute_read_only,
    get_connection,
    get_connection_multi,
    get_schema,
    get_schema_multi,
    get_schema_tables,
    get_schema_tables_multi,
)
from relations import (
    add_relation,
    add_relation_multi,
    format_relations_for_llm,
    get_relations,
    get_relations_multi,
    remove_relation,
    remove_relation_multi,
)
from db_connections import (
    add as add_connection,
    get_connection_string,
    list_names as list_connection_names,
    load_all as load_connections,
    remove as remove_connection,
)

app = Flask(__name__)
app.secret_key = os.environ.get("FLASK_SECRET_KEY", "change-me-in-production")

# Login credentials from env (required for web access)
WEB_USER = (os.environ.get("WEB_USER") or "").strip()
WEB_PASSWORD = (os.environ.get("WEB_PASSWORD") or "").strip()


def login_required(f):
    @wraps(f)
    def wrapped(*args, **kwargs):
        if not WEB_USER or not WEB_PASSWORD:
            return f(*args, **kwargs)  # login not configured: allow access
        if not session.get("logged_in"):
            return redirect(url_for("login", next=request.url))
        return f(*args, **kwargs)
    return wrapped


LOGIN_HTML = """
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>SQL Agent – Login</title>
  <style>
    * { box-sizing: border-box; }
    body { font-family: system-ui, sans-serif; max-width: 360px; margin: 4rem auto; padding: 1rem; }
    label { display: block; margin-top: 0.75rem; font-weight: 500; }
    input[type="text"], input[type="password"] { width: 100%; padding: 0.5rem; margin-top: 0.25rem; }
    button { margin-top: 1rem; padding: 0.5rem 1rem; cursor: pointer; background: #333; color: #fff; border: none; border-radius: 4px; font-size: 1rem; }
    .error { color: #c00; margin-top: 0.5rem; }
    .muted { color: #666; font-size: 0.9rem; }
  </style>
</head>
<body>
  <h1>SQL Agent</h1>
  <p class="muted">Sign in to use the SQL agent.</p>
  <form method="post" action="{{ url_for('login') }}">
    <input type="hidden" name="next" value="{{ next or '' }}">
    <label for="username">Username</label>
    <input type="text" id="username" name="username" required autocomplete="username">
    <label for="password">Password</label>
    <input type="password" id="password" name="password" required autocomplete="current-password">
    <button type="submit">Log in</button>
  </form>
  {% if error %}
  <p class="error">{{ error }}</p>
  {% endif %}
  {% if config_error %}
  <p class="error">{{ config_error }}</p>
  {% endif %}
</body>
</html>
"""


def _mask_connection_string(s: str) -> str:
    """Return a safe display version of a connection string (no passwords)."""
    if not s or not s.strip():
        return ""
    s = s.strip()
    if s.lower().startswith("mysql+pymysql://"):
        s = "mysql://" + s[17:]
    if s.lower().startswith("mysql://"):
        try:
            parsed = urlparse(s)
            host = parsed.hostname or ""
            port = parsed.port or 3306
            db = (parsed.path or "/").strip("/") or ""
            return f"mysql://***@{host}:{port}/{db}"
        except Exception:
            return "mysql://***"
    return s


def _mermaid_er(relations: list[dict], alias_to_display: dict[str, str] | None = None) -> str:
    """Generate Mermaid erDiagram lines. Supports multi-DB (from_alias.from_table) and single-DB."""
    lines = ["erDiagram"]
    seen: set[tuple[str, str]] = set()
    alias_to_display = alias_to_display or {}
    for r in relations:
        fa, ft, fc = r.get("from_alias"), (r.get("from_table") or "").strip(), (r.get("from_column") or "").strip()
        ta, tt, tc = r.get("to_alias"), (r.get("to_table") or "").strip(), (r.get("to_column") or "").strip()
        if not (ft and fc and tt and tc):
            ft, fc = (r.get("from_table") or "").strip(), (r.get("from_column") or "").strip()
            tt, tc = (r.get("to_table") or "").strip(), (r.get("to_column") or "").strip()
            if not (ft and fc and tt and tc):
                continue
            fa, ta = "main", "main"
        # Entity names: use alias_table so cross-DB is distinct
        a_pre = (alias_to_display.get(fa or "") or fa or "main") + "_"
        b_pre = (alias_to_display.get(ta or "") or ta or "main") + "_"
        a = (a_pre + ft).upper().replace("-", "_").replace(" ", "_")[:50]
        b = (b_pre + tt).upper().replace("-", "_").replace(" ", "_")[:50]
        key = (a, b, fc)
        if key in seen:
            continue
        seen.add(key)
        lines.append('    {} ||--o{{ {} : "{}"'.format(a, b, fc))
    return "\n".join(lines) if len(lines) > 1 else "erDiagram\n    %% Add relations above"


RELATIONS_HTML = """
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Schema relations – SQL Agent</title>
  <script src="https://cdn.jsdelivr.net/npm/mermaid/dist/mermaid.min.js"></script>
  <style>
    * { box-sizing: border-box; }
    body { font-family: system-ui, sans-serif; max-width: 900px; margin: 0 auto; padding: 1rem; }
    h1 { font-size: 1.35rem; }
    h2 { font-size: 1.1rem; margin-top: 1.5rem; }
    label { display: block; margin-top: 0.5rem; font-weight: 500; }
    input[type="text"], select { padding: 0.4rem; margin-top: 0.2rem; }
    select { min-width: 10rem; }
    .row { display: flex; flex-wrap: wrap; gap: 1rem; align-items: flex-end; margin-top: 0.5rem; }
    .row label { margin-top: 0; }
    button, .btn { display: inline-block; padding: 0.4rem 0.8rem; margin: 0.2rem 0.2rem 0 0; cursor: pointer; border: 1px solid #333; background: #fff; text-decoration: none; font-size: 0.9rem; border-radius: 4px; }
    button.primary { background: #333; color: #fff; border-color: #333; }
    .card { border: 1px solid #ddd; border-radius: 6px; padding: 1rem; margin: 1rem 0; background: #fafafa; }
    .muted { color: #666; font-size: 0.9rem; }
    .error { color: #c00; }
    #mermaid-wrap { background: #fff; padding: 1rem; border-radius: 6px; border: 1px solid #eee; min-height: 120px; }
    .rel-list { list-style: none; padding: 0; margin: 0; }
    .rel-list li { padding: 0.35rem 0; border-bottom: 1px solid #eee; display: flex; justify-content: space-between; align-items: center; gap: 1rem; }
    .rel-list li:last-child { border-bottom: none; }
  </style>
</head>
<body>
  <h1>Schema relations</h1>
  <p class="muted">Define how tables link. Select one or more databases to relate tables across DBs (SQLite: multiple files; MySQL: same server).</p>
  <form method="get" action="{{ url_for('relations') }}">
    <label>Database(s)</label>
    <div style="margin-top: 0.5rem; display: flex; flex-wrap: wrap; gap: 0.5rem 1.5rem;">
      {% for name in (connection_names or []) %}
      <label style="display: inline-flex; align-items: center; gap: 0.35rem; margin: 0; font-weight: normal;">
        <input type="checkbox" name="db_path" value="{{ name }}" {% if name in (db_paths or []) %}checked{% endif %}> {{ name }}
      </label>
      {% endfor %}
      <label style="display: inline-flex; align-items: center; gap: 0.35rem; margin: 0; font-weight: normal;">
        <input type="checkbox" name="db_path" value="__other__" id="rel_other_cb" {% if custom_db_path %}checked{% endif %}> Other…
      </label>
    </div>
    <div id="rel_custom_wrap" style="margin-top: 0.5rem; {% if not custom_db_path %}display: none;{% endif %}">
      <input type="text" name="db_custom" value="{{ custom_db_path or '' }}" placeholder="e.g. other.db" style="width: 20rem;">
    </div>
    <button type="submit" style="margin-top: 0.5rem;">Load schema</button>
  </form>
  {% if error %}
  <div class="card error">{{ error }}</div>
  {% endif %}
  {% if multi_db and schema_tables_multi %}
  <h2>Add cross-DB relation</h2>
  <p class="muted">From column (e.g. foreign key) → To column (e.g. primary key). Tables can be in different databases.</p>
  <form method="post" action="{{ url_for('relations') }}">
    {% for p in (db_paths or []) %}<input type="hidden" name="db_path" value="{{ p }}">{% endfor %}
    <input type="hidden" name="action" value="add">
    <div class="row">
      <label>From DB <select name="from_alias" required>{% for a in aliases %}<option value="{{ a }}">{{ alias_to_display.get(a, a) }}</option>{% endfor %}</select></label>
      <label>From table <select name="from_table" required></select></label>
      <label>From column <select name="from_column" required></select></label>
      <label>To DB <select name="to_alias" required>{% for a in aliases %}<option value="{{ a }}">{{ alias_to_display.get(a, a) }}</option>{% endfor %}</select></label>
      <label>To table <select name="to_table" required></select></label>
      <label>To column <select name="to_column" required></select></label>
      <button type="submit" class="primary">Add relation</button>
    </div>
  </form>
  {% elif schema_tables is defined and schema_tables is not none and schema_tables %}
  <h2>Add relation</h2>
  <p class="muted">From column (e.g. foreign key) → To column (e.g. primary key).</p>
  <form method="post" action="{{ url_for('relations') }}">
    {% for p in (db_paths or []) %}<input type="hidden" name="db_path" value="{{ p }}">{% endfor %}
    <input type="hidden" name="action" value="add">
    <div class="row">
      <label>From table <select name="from_table" required>{% for t in schema_tables.keys() %}<option value="{{ t }}">{{ t }}</option>{% endfor %}</select></label>
      <label>From column <select name="from_column" required></select></label>
      <label>To table <select name="to_table" required>{% for t in schema_tables.keys() %}<option value="{{ t }}">{{ t }}</option>{% endfor %}</select></label>
      <label>To column <select name="to_column" required></select></label>
      <button type="submit" class="primary">Add relation</button>
    </div>
  </form>
  {% endif %}
  {% if schema_tables or schema_tables_multi %}
  <h2>Current relations</h2>
  {% if relations %}
  <ul class="rel-list">
    {% for r in relations %}
    <li>
      <span>{% if r.from_alias %}{{ alias_to_display.get(r.from_alias, r.from_alias) }}.{% endif %}{{ r.from_table }}.{{ r.from_column }} → {% if r.to_alias %}{{ alias_to_display.get(r.to_alias, r.to_alias) }}.{% endif %}{{ r.to_table }}.{{ r.to_column }}</span>
      <form method="post" action="{{ url_for('relations') }}" style="display: inline;">
        {% for p in (db_paths or []) %}<input type="hidden" name="db_path" value="{{ p }}">{% endfor %}
        <input type="hidden" name="action" value="remove">
        {% if r.from_alias %}<input type="hidden" name="from_alias" value="{{ r.from_alias }}">{% endif %}
        <input type="hidden" name="from_table" value="{{ r.from_table }}">
        <input type="hidden" name="from_column" value="{{ r.from_column }}">
        {% if r.to_alias %}<input type="hidden" name="to_alias" value="{{ r.to_alias }}">{% endif %}
        <input type="hidden" name="to_table" value="{{ r.to_table }}">
        <input type="hidden" name="to_column" value="{{ r.to_column }}">
        <button type="submit">Remove</button>
      </form>
    </li>
    {% endfor %}
  </ul>
  {% else %}
  <p class="muted">No relations defined. Add one above.</p>
  {% endif %}
  <h2>Diagram</h2>
  <div id="mermaid-wrap"><div class="mermaid">{{ mermaid_src }}</div></div>
  <script>
    mermaid.initialize({ startOnLoad: true, theme: 'neutral', er: { useMaxWidth: true } });
  </script>
  {% if multi_db and schema_tables_multi %}
  <script>
    (function() {
      var schemaMulti = {{ schema_tables_multi_json | safe }};
      var fromAlias = document.querySelector('select[name="from_alias"]');
      var toAlias = document.querySelector('select[name="to_alias"]');
      var fromTable = document.querySelector('select[name="from_table"]');
      var toTable = document.querySelector('select[name="to_table"]');
      var fromCol = document.querySelector('select[name="from_column"]');
      var toCol = document.querySelector('select[name="to_column"]');
      function fillTables(aliasSelect, tableSelect) {
        var a = aliasSelect.value;
        tableSelect.innerHTML = '';
        (schemaMulti[a] && Object.keys(schemaMulti[a]) || []).forEach(function(t) {
          var o = document.createElement('option');
          o.value = t;
          o.textContent = t;
          tableSelect.appendChild(o);
        });
      }
      function fillColumns(aliasSelect, tableSelect, colSelect) {
        var a = aliasSelect.value;
        var t = tableSelect.value;
        colSelect.innerHTML = '';
        ((schemaMulti[a] && schemaMulti[a][t]) || []).forEach(function(c) {
          var o = document.createElement('option');
          o.value = c;
          o.textContent = c;
          colSelect.appendChild(o);
        });
      }
      function refreshFrom() { fillTables(fromAlias, fromTable); fillColumns(fromAlias, fromTable, fromCol); }
      function refreshTo() { fillTables(toAlias, toTable); fillColumns(toAlias, toTable, toCol); }
      if (fromAlias) fromAlias.addEventListener('change', refreshFrom);
      if (fromTable) fromTable.addEventListener('change', function() { fillColumns(fromAlias, fromTable, fromCol); });
      if (toAlias) toAlias.addEventListener('change', refreshTo);
      if (toTable) toTable.addEventListener('change', function() { fillColumns(toAlias, toTable, toCol); });
      refreshFrom();
      refreshTo();
    })();
  </script>
  {% else %}
  <script>
    (function() {
      var schemaTables = {{ schema_tables_json | safe }};
      var fromTable = document.querySelector('select[name="from_table"]');
      var toTable = document.querySelector('select[name="to_table"]');
      var fromCol = document.querySelector('select[name="from_column"]');
      var toCol = document.querySelector('select[name="to_column"]');
      function fillColumns(tableSelect, colSelect) {
        var table = tableSelect.value;
        colSelect.innerHTML = '';
        (schemaTables[table] || []).forEach(function(c) {
          var o = document.createElement('option');
          o.value = c;
          o.textContent = c;
          colSelect.appendChild(o);
        });
      }
      if (fromTable) fromTable.addEventListener('change', function() { fillColumns(fromTable, fromCol); });
      if (toTable) toTable.addEventListener('change', function() { fillColumns(toTable, toCol); });
      if (fromTable) fillColumns(fromTable, fromCol);
      if (toTable) fillColumns(toTable, toCol);
    })();
  </script>
  {% endif %}
  <script>
    (function() {
      var cb = document.getElementById('rel_other_cb');
      var wrap = document.getElementById('rel_custom_wrap');
      if (cb) cb.addEventListener('change', function() { if (wrap) wrap.style.display = cb.checked ? '' : 'none'; });
    })();
  </script>
  {% endif %}
  <p class="muted" style="margin-top: 1.5rem;"><a href="{{ url_for('index') }}">Back to agent</a> · <a href="{{ url_for('logout') }}">Log out</a></p>
</body>
</html>
"""


DATABASES_HTML = """
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Databases – SQL Agent</title>
  <style>
    * { box-sizing: border-box; }
    body { font-family: system-ui, sans-serif; max-width: 720px; margin: 0 auto; padding: 1rem; }
    h1 { font-size: 1.35rem; }
    h2 { font-size: 1.1rem; margin-top: 1.5rem; }
    label { display: block; margin-top: 0.5rem; font-weight: 500; }
    input[type="text"], input[type="password"] { width: 100%; max-width: 28rem; padding: 0.4rem; margin-top: 0.2rem; }
    button, .btn { display: inline-block; padding: 0.4rem 0.8rem; margin: 0.2rem 0.2rem 0 0; cursor: pointer; border: 1px solid #333; background: #fff; text-decoration: none; font-size: 0.9rem; border-radius: 4px; }
    button.primary { background: #333; color: #fff; border-color: #333; }
    .card { border: 1px solid #ddd; border-radius: 6px; padding: 1rem; margin: 1rem 0; background: #fafafa; }
    .muted { color: #666; font-size: 0.9rem; }
    .error { color: #c00; }
    .conn-list { list-style: none; padding: 0; margin: 0; }
    .conn-list li { padding: 0.5rem 0; border-bottom: 1px solid #eee; display: flex; justify-content: space-between; align-items: center; gap: 1rem; }
    .conn-list li:last-child { border-bottom: none; }
    .conn-name { font-weight: 500; }
    .conn-mask { font-family: ui-monospace, monospace; font-size: 0.85rem; color: #666; }
  </style>
</head>
<body>
  <h1>Databases</h1>
  <p class="muted">Add named connections so the main page shows only a description (no credentials). Stored in <code>db_connections.json</code>; add it to <code>.gitignore</code> to avoid committing secrets.</p>
  {% if error %}
  <div class="card error">{{ error }}</div>
  {% endif %}
  <h2>Add connection</h2>
  <form method="post" action="{{ url_for('databases') }}">
    <input type="hidden" name="action" value="add">
    <label>Description name (e.g. Local sample, Production)
      <input type="text" name="conn_name" required placeholder="e.g. Local sample">
    </label>
    <label>Connection string (path or MySQL URL)
      <input type="text" name="conn_string" required placeholder="e.g. sample.db or mysql://user:pass@host:3306/db">
    </label>
    <button type="submit" class="primary" style="margin-top: 0.5rem;">Add</button>
  </form>
  <h2>Saved connections</h2>
  {% if connections %}
  <ul class="conn-list">
    {% for name, _ in connections|dictsort %}
    <li>
      <span><span class="conn-name">{{ name }}</span> <span class="conn-mask">{{ conn_mask.get(name, '') }}</span></span>
      <form method="post" action="{{ url_for('databases') }}" style="display: inline;">
        <input type="hidden" name="action" value="remove">
        <input type="hidden" name="conn_name" value="{{ name }}">
        <button type="submit">Remove</button>
      </form>
    </li>
    {% endfor %}
  </ul>
  {% else %}
  <p class="muted">No saved connections. Add one above to use a description name on the main page.</p>
  {% endif %}
  <p class="muted" style="margin-top: 1.5rem;"><a href="{{ url_for('index') }}">Back to agent</a> · <a href="{{ url_for('logout') }}">Log out</a></p>
</body>
</html>
"""

INDEX_HTML = """
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>SQL Agent</title>
  <style>
    * { box-sizing: border-box; }
    body { font-family: system-ui, sans-serif; max-width: 720px; margin: 0 auto; padding: 1rem; }
    label { display: block; margin-top: 0.75rem; font-weight: 500; }
    input[type="text"], textarea { width: 100%; padding: 0.5rem; margin-top: 0.25rem; }
    textarea { min-height: 80px; font-family: ui-monospace, monospace; font-size: 0.9rem; }
    button, .btn { display: inline-block; padding: 0.5rem 1rem; margin: 0.25rem 0.25rem 0 0; cursor: pointer; border: 1px solid #333; background: #fff; text-decoration: none; font-size: 0.9rem; border-radius: 4px; }
    button.primary { background: #333; color: #fff; border-color: #333; }
    .card { border: 1px solid #ddd; border-radius: 6px; padding: 1rem; margin: 1rem 0; background: #fafafa; }
    pre { overflow-x: auto; padding: 0.75rem; background: #f0f0f0; border-radius: 4px; font-size: 0.85rem; }
    table { width: 100%; border-collapse: collapse; font-size: 0.9rem; }
    th, td { border: 1px solid #ddd; padding: 0.4rem 0.6rem; text-align: left; }
    th { background: #eee; }
    .error { color: #c00; }
    .muted { color: #666; font-size: 0.9rem; }
    #loading-overlay { display: none; position: fixed; inset: 0; background: rgba(255,255,255,0.95); z-index: 100; flex-direction: column; align-items: center; justify-content: center; gap: 1.5rem; }
    #loading-overlay.active { display: flex; }
    .eyes-wrap { display: flex; gap: 2rem; }
    .eye { width: 64px; height: 40px; background: #fff; border: 2px solid #333; border-radius: 50%; position: relative; overflow: hidden; }
    .pupil { width: 18px; height: 18px; background: #222; border-radius: 50%; position: absolute; top: 50%; left: 50%; margin: -9px 0 0 -9px; animation: look 1.5s ease-in-out infinite; }
    .eye:nth-child(2) .pupil { animation-delay: 0.1s; }
    @keyframes look { 0%, 100% { transform: translate(-50%, -50%) translateX(-14px); } 50% { transform: translate(-50%, -50%) translateX(14px); } }
    .loading-msg { font-size: 0.95rem; color: #555; }
  </style>
</head>
<body>
  <div id="loading-overlay" aria-hidden="true">
    <div class="eyes-wrap" aria-label="Loading">
      <div class="eye"><span class="pupil"></span></div>
      <div class="eye"><span class="pupil"></span></div>
    </div>
    <p class="loading-msg">Getting your result…</p>
  </div>
  <div id="main-content">
  <h1>SQL Agent</h1>
  <p class="muted">Ask a question in plain language. Review the proposed SQL, then approve or edit before it runs.</p>

  <form method="post" action="{{ url_for('ask') }}" class="agent-form" id="ask-form">
    <label>Database(s) — select one or more to relate tables across DBs (SQLite: multiple files; MySQL: same server)</label>
    <div style="margin-top: 0.5rem; display: flex; flex-wrap: wrap; gap: 0.5rem 1.5rem;">
      {% for name in connection_names or [] %}
      <label style="display: inline-flex; align-items: center; gap: 0.35rem; margin: 0; font-weight: normal;">
        <input type="checkbox" name="db_path" value="{{ name }}" {% if name in (db_paths or []) %}checked{% endif %}> {{ name }}
      </label>
      {% endfor %}
      <label style="display: inline-flex; align-items: center; gap: 0.35rem; margin: 0; font-weight: normal;">
        <input type="checkbox" name="db_path" value="__other__" id="db_other_cb" {% if custom_db_path %}checked{% endif %}> Other…
      </label>
    </div>
    <div id="db_custom_wrap" style="margin-top: 0.5rem; {% if not custom_db_path %}display: none;{% endif %}">
      <label for="db_custom">Path or URL (one custom DB)</label>
      <input type="text" name="db_custom" id="db_custom" value="{{ custom_db_path or '' }}" placeholder="e.g. other.db">
    </div>
    <label for="question" style="margin-top: 0.75rem;">Question</label>
    <input type="text" id="question" name="question" value="{{ question or '' }}" placeholder="e.g. How many employees are there?" required>
    <button type="submit" class="primary" style="margin-top: 0.75rem;">Ask</button>
  </form>

  {% if proposed_sql is defined and proposed_sql is not none %}
  <div class="card" id="proposed-card">
    <h3>Proposed SQL</h3>
    <pre>{{ proposed_sql }}</pre>
    <p class="muted">{{ explanation or '' }}</p>
    <form method="post" action="{{ url_for('run') }}" class="agent-form" style="display: inline;">
      {% for p in (db_paths or []) %}<input type="hidden" name="db_path" value="{{ p }}">{% endfor %}
      <input type="hidden" name="question" value="{{ question or '' }}">
      <input type="hidden" name="sql" value="{{ proposed_sql }}">
      <button type="submit" class="primary">Approve & Run</button>
    </form>
    <form method="get" action="{{ url_for('index') }}" style="display: inline;">
      {% for p in (db_paths or []) %}<input type="hidden" name="db_path" value="{{ p }}">{% endfor %}
      <button type="submit">Reject</button>
    </form>
    <form method="post" action="{{ url_for('run') }}" class="agent-form" style="margin-top: 0.5rem;">
      {% for p in (db_paths or []) %}<input type="hidden" name="db_path" value="{{ p }}">{% endfor %}
      <input type="hidden" name="question" value="{{ question or '' }}">
      <label for="sql_edit">Or edit SQL and run:</label>
      <textarea id="sql_edit" name="sql" rows="4">{{ proposed_sql }}</textarea>
      <button type="submit" class="primary">Run edited SQL</button>
    </form>
  </div>
  {% endif %}

  {% if error %}
  <div class="card error" id="error-card">{{ error }}</div>
  {% endif %}

  {% if results is defined and results is not none %}
  <div class="card" id="results-card">
    <h3>Results ({{ row_count }} row{{ 's' if row_count != 1 else '' }})</h3>
    {% if results %}
    <div style="overflow-x: auto;">
      <table>
        <thead><tr>{% for k in results[0].keys() %}<th>{{ k }}</th>{% endfor %}</tr></thead>
        <tbody>
        {% for row in results[:100] %}
        <tr>{% for v in row.values() %}<td>{{ v }}</td>{% endfor %}</tr>
        {% endfor %}
        </tbody>
      </table>
    </div>
    {% if row_count > 100 %}<p class="muted">Showing first 100 of {{ row_count }} rows.</p>{% endif %}
    {% else %}
    <p class="muted">No rows returned.</p>
    {% endif %}
    {% if summary %}
    <p><strong>Summary:</strong> {{ summary }}</p>
    {% endif %}
  </div>
  {% endif %}
  <p class="muted" style="margin-top: 1.5rem;"><a href="{{ url_for('databases') }}">Databases</a> · <a href="{{ url_for('relations') }}{% for p in (db_paths or []) %}{% if loop.first %}?{% else %}&{% endif %}db_path={{ p | urlencode }}{% endfor %}">Schema relations</a> · <a href="{{ url_for('logout') }}">Log out</a></p>
  </div>
  <script>
    (function() {
      var overlay = document.getElementById('loading-overlay');
      var dbOtherCb = document.getElementById('db_other_cb');
      var dbCustomWrap = document.getElementById('db_custom_wrap');
      if (dbOtherCb) dbOtherCb.addEventListener('change', function() {
        if (dbCustomWrap) dbCustomWrap.style.display = dbOtherCb.checked ? '' : 'none';
      });
      function onSubmit() {
        var proposed = document.getElementById('proposed-card');
        var results = document.getElementById('results-card');
        var err = document.getElementById('error-card');
        if (proposed) proposed.style.visibility = 'hidden';
        if (results) results.innerHTML = '';
        if (err) err.innerHTML = '';
        overlay.classList.add('active');
      }
      document.querySelectorAll('form.agent-form').forEach(function(f) {
        f.addEventListener('submit', onSubmit);
      });
    })();
  </script>
</body>
</html>
"""


@app.route("/login", methods=["GET", "POST"])
def login():
    config_error = None
    if not WEB_USER or not WEB_PASSWORD:
        config_error = "Login is disabled: set WEB_USER and WEB_PASSWORD in the environment."
    if request.method == "GET":
        return render_template_string(
            LOGIN_HTML,
            next=request.args.get("next", ""),
            config_error=config_error,
        )
    username = (request.form.get("username") or "").strip()
    password = (request.form.get("password") or "")
    next_url = (request.form.get("next") or "").strip() or url_for("index")
    if config_error:
        return render_template_string(LOGIN_HTML, config_error=config_error)
    if username == WEB_USER and password == WEB_PASSWORD:
        session["logged_in"] = True
        return redirect(next_url)
    return render_template_string(
        LOGIN_HTML,
        next=request.form.get("next", ""),
        error="Invalid username or password.",
    )


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


def _get_db_paths_from_request(use_form: bool = False) -> list[str]:
    """Get list of selected DB names/paths from request (form or args). Replaces __other__ with db_custom."""
    source = request.form if use_form else request.args
    paths = source.getlist("db_path") or []
    if "__other__" in paths:
        paths = [p for p in paths if p != "__other__"]
        custom = (source.get("db_custom") or "").strip()
        if custom:
            paths.append(custom)
    return [p for p in paths if p]


@app.route("/")
@login_required
def index():
    db_paths = _get_db_paths_from_request(use_form=False)
    question = request.args.get("question") or ""
    connection_names = list_connection_names()
    custom_db_path = next((p for p in db_paths if p not in connection_names), "") if db_paths else ""
    return render_template_string(
        INDEX_HTML,
        db_paths=db_paths,
        custom_db_path=custom_db_path,
        question=question,
        connection_names=connection_names,
    )


@app.route("/databases", methods=["GET", "POST"])
@login_required
def databases():
    if request.method == "POST":
        action = (request.form.get("action") or "").strip()
        if action == "add":
            name = (request.form.get("conn_name") or "").strip()
            conn_str = (request.form.get("conn_string") or "").strip()
            try:
                add_connection(name, conn_str)
            except ValueError as e:
                conns = load_connections()
                return render_template_string(
                    DATABASES_HTML,
                    connections=conns,
                    conn_mask={n: _mask_connection_string(c) for n, c in conns.items()},
                    error=str(e),
                )
        elif action == "remove":
            remove_connection((request.form.get("conn_name") or "").strip())
        return redirect(url_for("databases"))
    connections = load_connections()
    conn_mask = {n: _mask_connection_string(c) for n, c in connections.items()}
    return render_template_string(
        DATABASES_HTML,
        connections=connections,
        conn_mask=conn_mask,
    )


@app.route("/relations", methods=["GET", "POST"])
@login_required
def relations():
    if request.method == "GET":
        db_paths = request.args.getlist("db_path") or []
    else:
        db_paths = request.form.getlist("db_path") or []
    db_paths = [p.strip() for p in db_paths if p and p.strip()]
    if "__other__" in db_paths:
        db_paths = [p for p in db_paths if p != "__other__"]
        custom = (request.form.get("db_custom") or request.args.get("db_custom") or "").strip()
        if custom:
            db_paths.append(custom)
    conn_strs = [get_connection_string(p) for p in db_paths] if db_paths else []
    multi_db = len(conn_strs) > 1

    if request.method == "POST":
        action = (request.form.get("action") or "").strip()
        if action == "add":
            if multi_db:
                add_relation_multi(
                    conn_strs,
                    request.form.get("from_alias", ""),
                    request.form.get("from_table", ""),
                    request.form.get("from_column", ""),
                    request.form.get("to_alias", ""),
                    request.form.get("to_table", ""),
                    request.form.get("to_column", ""),
                )
            else:
                add_relation(
                    conn_strs[0] if conn_strs else None,
                    request.form.get("from_table", ""),
                    request.form.get("from_column", ""),
                    request.form.get("to_table", ""),
                    request.form.get("to_column", ""),
                )
        elif action == "remove":
            if multi_db:
                remove_relation_multi(
                    conn_strs,
                    request.form.get("from_alias", ""),
                    request.form.get("from_table", ""),
                    request.form.get("from_column", ""),
                    request.form.get("to_alias", ""),
                    request.form.get("to_table", ""),
                    request.form.get("to_column", ""),
                )
            else:
                remove_relation(
                    conn_strs[0] if conn_strs else None,
                    request.form.get("from_table", ""),
                    request.form.get("from_column", ""),
                    request.form.get("to_table", ""),
                    request.form.get("to_column", ""),
                )
        qs = "&".join("db_path=" + quote(p) for p in db_paths) if db_paths else ""
        return redirect(url_for("relations") + ("?" + qs if qs else ""))

    schema_tables = None
    schema_tables_multi = None
    aliases = []
    alias_to_display = {}
    error = None

    if conn_strs:
        try:
            if multi_db:
                conn, aliases = get_connection_multi(conn_strs)
                schema_tables_multi = get_schema_tables_multi(conn, aliases)
                alias_to_display = {a: (db_paths[i] if i < len(db_paths) else a) for i, a in enumerate(aliases)}
                conn.close()
            else:
                conn = get_connection(conn_strs[0])
                schema_tables = get_schema_tables(conn)
                conn.close()
        except ValueError as e:
            error = str(e)

    if multi_db:
        relations_list = get_relations_multi(conn_strs)
    else:
        relations_list = get_relations(conn_strs[0] if conn_strs else None)

    mermaid_src = _mermaid_er(relations_list, alias_to_display if multi_db else None)
    schema_tables_json = json.dumps(schema_tables) if schema_tables else "{}"
    schema_tables_multi_json = json.dumps(schema_tables_multi) if schema_tables_multi else "{}"

    return render_template_string(
        RELATIONS_HTML,
        db_paths=db_paths,
        connection_names=list_connection_names(),
        custom_db_path=next((p for p in db_paths if p not in list_connection_names()), "") if db_paths else "",
        multi_db=multi_db,
        aliases=aliases,
        alias_to_display=alias_to_display,
        schema_tables=schema_tables,
        schema_tables_multi=schema_tables_multi,
        schema_tables_json=schema_tables_json,
        schema_tables_multi_json=schema_tables_multi_json,
        relations=relations_list,
        mermaid_src=mermaid_src,
        error=error,
    )


@app.route("/ask", methods=["POST"])
@login_required
def ask():
    db_paths = _get_db_paths_from_request(use_form=True)
    question = (request.form.get("question") or "").strip()
    connection_names = list_connection_names()
    custom_db_path = next((p for p in db_paths if p not in connection_names), "") if db_paths else ""
    if not question:
        return render_template_string(
            INDEX_HTML,
            db_paths=db_paths,
            custom_db_path=custom_db_path,
            question=question,
            connection_names=connection_names,
            error="Please enter a question.",
        )
    conn_strs = [get_connection_string(p) for p in db_paths] if db_paths else []
    try:
        if len(conn_strs) > 1:
            conn, aliases = get_connection_multi(conn_strs)
            schema = get_schema_multi(conn, aliases)
            relations_list = get_relations_multi(conn_strs)
        else:
            conn_str = conn_strs[0] if conn_strs else None
            conn = get_connection(conn_str)
            schema = get_schema(conn)
            relations_list = get_relations(conn_str)
        conn.close()
    except ValueError as e:
        return render_template_string(
            INDEX_HTML,
            db_paths=db_paths,
            custom_db_path=custom_db_path,
            question=question,
            connection_names=connection_names,
            error=str(e),
        )
    relations_text = format_relations_for_llm(relations_list)
    schema_with_relations = schema + ("\n\n" + relations_text if relations_text else "")
    backend = get_backend()
    try:
        proposed_sql, explanation = propose_sql(backend, schema_with_relations, question)
    except ValueError as e:
        return render_template_string(
            INDEX_HTML,
            db_paths=db_paths,
            custom_db_path=custom_db_path,
            question=question,
            connection_names=connection_names,
            error=str(e),
        )
    return render_template_string(
        INDEX_HTML,
        db_paths=db_paths,
        custom_db_path=custom_db_path,
        question=question,
        connection_names=connection_names,
        proposed_sql=proposed_sql,
        explanation=explanation,
    )


@app.route("/run", methods=["POST"])
@login_required
def run():
    db_paths = _get_db_paths_from_request(use_form=True)
    question = (request.form.get("question") or "").strip()
    sql = (request.form.get("sql") or "").strip()
    connection_names = list_connection_names()
    custom_db_path = next((p for p in db_paths if p not in connection_names), "") if db_paths else ""
    if not sql:
        return render_template_string(
            INDEX_HTML,
            db_paths=db_paths,
            custom_db_path=custom_db_path,
            question=question,
            connection_names=connection_names,
            error="No SQL to run.",
        )
    conn_strs = [get_connection_string(p) for p in db_paths] if db_paths else []
    try:
        if len(conn_strs) > 1:
            conn, _ = get_connection_multi(conn_strs)
        else:
            conn_str = conn_strs[0] if conn_strs else None
            conn = get_connection(conn_str)
        rows, err = execute_read_only(conn, sql)
        conn.close()
    except ValueError as e:
        return render_template_string(
            INDEX_HTML,
            db_paths=db_paths,
            custom_db_path=custom_db_path,
            question=question,
            connection_names=connection_names,
            error=str(e),
        )
    if err:
        return render_template_string(
            INDEX_HTML,
            db_paths=db_paths,
            custom_db_path=custom_db_path,
            question=question,
            connection_names=connection_names,
            proposed_sql=sql,
            error=err,
        )
    summary = ""
    try:
        backend = get_backend()
        summary = summarize_results(backend, question, sql, rows)
    except Exception as e:
        summary = f"(Summary skipped: {e})"
    return render_template_string(
        INDEX_HTML,
        db_paths=db_paths,
        custom_db_path=custom_db_path,
        question=question,
        connection_names=connection_names,
        results=rows,
        row_count=len(rows),
        summary=summary,
    )


def main():
    import os
    port = int(os.environ.get("PORT", 5050))
    app.run(host="0.0.0.0", port=port, debug=False)


if __name__ == "__main__":
    main()
