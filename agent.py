"""
SQL agent with pluggable LLM backends.
Supports OpenAI (default), Anthropic Claude, and Ollama (free, local).
The agent only proposes SQL; execution is done by the caller after human review.
"""
import os
import re
from typing import Any, Literal

Backend = Literal["openai", "anthropic", "ollama"]

# ---------------------------------------------------------------------------
# Anthropic (tool use)
# ---------------------------------------------------------------------------

PROPOSE_SQL_TOOL = {
    "name": "propose_sql",
    "description": "Propose a single read-only SQL query (SELECT) to answer the user's question. Use the provided schema only. Do not run the query yourself.",
    "input_schema": {
        "type": "object",
        "properties": {
            "sql": {"type": "string", "description": "The proposed SQL query (SELECT only)."},
            "explanation": {"type": "string", "description": "Brief explanation of what the query does."},
        },
        "required": ["sql", "explanation"],
    },
}

ANTHROPIC_SYSTEM = """You are a helpful SQL assistant. You have access to a read-only database.

Database schema:
{schema}

Rules:
- Propose only SELECT queries. No INSERT, UPDATE, DELETE, or DDL.
- Use the schema above; do not invent tables or columns.
- When the user asks a question, call the propose_sql tool exactly once with your SQL and a short explanation.
- If the question is ambiguous or cannot be answered with the schema, say so and do not call the tool."""

# ---------------------------------------------------------------------------
# OpenAI & Ollama (prompt-based with optional tool use)
# ---------------------------------------------------------------------------

OPENAI_SYSTEM = """You are a helpful SQL assistant for a read-only database.

Database schema:
{schema}

Rules:
- Propose only SELECT queries. No INSERT, UPDATE, DELETE, or DDL.
- Use only tables and columns from the schema above.
- When the user asks a question, respond with exactly two parts:
  1. Your SQL inside a fenced code block: ```sql
  ... your SELECT ...
  ```
  2. A short explanation on the next line starting with "Explanation: "
- If the question cannot be answered with this schema, reply without a code block and explain why."""

OLLAMA_SYSTEM = """You are a helpful SQL assistant for a read-only database.

Database schema:
{schema}

Rules:
- Propose only SELECT queries. No INSERT, UPDATE, DELETE, or DDL.
- Use only tables and columns from the schema above.
- When the user asks a question, respond with exactly two parts:
  1. Your SQL inside a fenced code block: ```sql
  ... your SELECT ...
  ```
  2. A short explanation on the next line starting with "Explanation: "
- If the question cannot be answered with this schema, reply without a code block and explain why."""


def _parse_sql_from_response(text: str) -> tuple[str, str]:
    """Extract SQL and explanation from Ollama-style response (markdown code block + Explanation:)."""
    sql = ""
    explanation = ""

    # ```sql ... ``` or ``` ... ```
    match = re.search(r"```(?:sql)?\s*\n(.*?)```", text, re.DOTALL | re.IGNORECASE)
    if match:
        sql = match.group(1).strip()

    # Explanation: ...
    exp_match = re.search(r"Explanation:\s*(.+?)(?=\n\n|\n```|$)", text, re.DOTALL | re.IGNORECASE)
    if exp_match:
        explanation = exp_match.group(1).strip()

    return sql, explanation


# ---------------------------------------------------------------------------
# Backend-agnostic API
# ---------------------------------------------------------------------------

def get_backend() -> Backend:
    """Backend from env: LLM_BACKEND=openai (default), anthropic, or ollama."""
    v = (os.environ.get("LLM_BACKEND") or "openai").strip().lower()
    if v in ("openai", "anthropic", "ollama"):
        return v
    return "openai"


def propose_sql(
    backend: Backend,
    schema: str,
    user_question: str,
    *,
    model: str | None = None,
    max_tokens: int = 1024,
) -> tuple[str, str]:
    """
    Propose SQL for the given question. Returns (sql, explanation).
    """
    if backend == "anthropic":
        return _propose_sql_anthropic(schema, user_question, model=model, max_tokens=max_tokens)
    if backend == "openai":
        return _propose_sql_openai(schema, user_question, model=model, max_tokens=max_tokens)
    return _propose_sql_ollama(schema, user_question, model=model, max_tokens=max_tokens)


def summarize_results(
    backend: Backend,
    user_question: str,
    sql: str,
    rows: list[dict[str, Any]],
    *,
    model: str | None = None,
    max_tokens: int = 512,
) -> str:
    """Summarize query results in natural language."""
    if backend == "anthropic":
        return _summarize_anthropic(user_question, sql, rows, model=model, max_tokens=max_tokens)
    if backend == "openai":
        return _summarize_openai(user_question, sql, rows, model=model, max_tokens=max_tokens)
    return _summarize_ollama(user_question, sql, rows, model=model, max_tokens=max_tokens)


# ---------------------------------------------------------------------------
# Anthropic implementation
# ---------------------------------------------------------------------------

def _anthropic_client():
    import anthropic
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        raise ValueError(
            "ANTHROPIC_API_KEY is not set. Set it with: export ANTHROPIC_API_KEY='your-key' "
            "Or use another backend: export LLM_BACKEND=openai or LLM_BACKEND=ollama"
        )
    return anthropic.Anthropic()


def _propose_sql_anthropic(
    schema: str,
    user_question: str,
    *,
    model: str | None = None,
    max_tokens: int = 1024,
) -> tuple[str, str]:
    client = _anthropic_client()
    model = model or "claude-sonnet-4-20250514"
    system = ANTHROPIC_SYSTEM.format(schema=schema)
    response = client.messages.create(
        model=model,
        max_tokens=max_tokens,
        system=system,
        tools=[PROPOSE_SQL_TOOL],
        tool_choice="auto",
        messages=[{"role": "user", "content": user_question}],
    )
    for block in response.content:
        if block.type == "tool_use" and block.name == "propose_sql":
            inp = block.input
            return (inp.get("sql") or "").strip(), (inp.get("explanation") or "").strip()
    text_parts = [block.text for block in response.content if getattr(block, "text", None)]
    raise ValueError("Agent did not propose SQL. Response: " + (" ".join(text_parts) or " (empty)"))


def _summarize_anthropic(
    user_question: str,
    sql: str,
    rows: list[dict[str, Any]],
    *,
    model: str | None = None,
    max_tokens: int = 512,
) -> str:
    import json
    client = _anthropic_client()
    model = model or "claude-sonnet-4-20250514"
    data_preview = json.dumps(rows[:50], default=str)
    if len(rows) > 50:
        data_preview += f"\n... and {len(rows) - 50} more rows."
    prompt = f"""The user asked: "{user_question}"

We ran this SQL:
{sql}

Results ({len(rows)} rows):
{data_preview}

Summarize the results in a short, clear answer for the user. Do not repeat the SQL."""
    response = client.messages.create(
        model=model,
        max_tokens=max_tokens,
        messages=[{"role": "user", "content": prompt}],
    )
    text_parts = [block.text for block in response.content if getattr(block, "text", None)]
    return " ".join(text_parts).strip() if text_parts else "No summary generated."


# ---------------------------------------------------------------------------
# OpenAI implementation
# ---------------------------------------------------------------------------

def _openai_error_message(exc: Exception) -> str:
    """Turn OpenAI API errors into a short, actionable message."""
    msg = str(exc)
    if "401" in msg or "invalid_api_key" in msg or "Incorrect API key" in msg:
        return (
            "Invalid or expired OpenAI API key. "
            "Check your key at https://platform.openai.com/api-keys or use the free backend: export LLM_BACKEND=ollama"
        )
    if "429" in msg or "rate_limit" in msg:
        return "OpenAI rate limit exceeded. Wait a moment or use another backend: export LLM_BACKEND=ollama"
    return f"OpenAI API error: {exc}"


def _openai_client():
    from openai import OpenAI
    raw = os.environ.get("OPENAI_API_KEY") or ""
    api_key = raw.strip().strip('"').strip("'")
    if not api_key:
        raise ValueError(
            "OPENAI_API_KEY is not set. Set it with: export OPENAI_API_KEY='your-key' "
            "Or use another backend: export LLM_BACKEND=ollama"
        )
    return OpenAI(api_key=api_key)


def _propose_sql_openai(
    schema: str,
    user_question: str,
    *,
    model: str | None = None,
    max_tokens: int = 1024,
) -> tuple[str, str]:
    client = _openai_client()
    model = model or os.environ.get("OPENAI_MODEL", "gpt-4o-mini")
    system = OPENAI_SYSTEM.format(schema=schema)
    try:
        resp = client.chat.completions.create(
            model=model,
            max_tokens=max_tokens,
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": user_question},
            ],
        )
    except Exception as e:
        raise ValueError(_openai_error_message(e)) from e
    text = (resp.choices[0].message.content or "").strip()
    sql, explanation = _parse_sql_from_response(text)
    if not sql:
        raise ValueError("Agent did not propose SQL. Response: " + (text[:500] or " (empty)"))
    return sql, explanation or "No explanation provided."


def _summarize_openai(
    user_question: str,
    sql: str,
    rows: list[dict[str, Any]],
    *,
    model: str | None = None,
    max_tokens: int = 512,
) -> str:
    import json
    client = _openai_client()
    model = model or os.environ.get("OPENAI_MODEL", "gpt-4o-mini")
    data_preview = json.dumps(rows[:50], default=str)
    if len(rows) > 50:
        data_preview += f"\n... and {len(rows) - 50} more rows."
    prompt = f"""The user asked: "{user_question}"

We ran this SQL:
{sql}

Results ({len(rows)} rows):
{data_preview}

Summarize the results in one or two short sentences for the user. Do not repeat the SQL."""
    try:
        resp = client.chat.completions.create(
            model=model,
            max_tokens=max_tokens,
            messages=[{"role": "user", "content": prompt}],
        )
        text = (resp.choices[0].message.content or "").strip()
        return text or "No summary generated."
    except Exception as e:
        return f"(Summary skipped: {_openai_error_message(e)})"


# ---------------------------------------------------------------------------
# Ollama implementation (OpenAI-compatible API)
# ---------------------------------------------------------------------------

def _ollama_client():
    from openai import OpenAI
    base_url = os.environ.get("OLLAMA_BASE_URL", "http://localhost:11434/v1")
    return OpenAI(base_url=base_url, api_key="ollama")


def _propose_sql_ollama(
    schema: str,
    user_question: str,
    *,
    model: str | None = None,
    max_tokens: int = 1024,
) -> tuple[str, str]:
    client = _ollama_client()
    model = model or os.environ.get("OLLAMA_MODEL", "llama3.2")
    system = OLLAMA_SYSTEM.format(schema=schema)
    try:
        resp = client.chat.completions.create(
            model=model,
            max_tokens=max_tokens,
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": user_question},
            ],
        )
    except Exception as e:
        raise ValueError(
            f"Cannot reach Ollama at {os.environ.get('OLLAMA_BASE_URL', 'http://localhost:11434')}. "
            "Install Ollama (https://ollama.com) and run e.g. 'ollama pull llama3.2'. Error: " + str(e)
        ) from e
    text = (resp.choices[0].message.content or "").strip()
    sql, explanation = _parse_sql_from_response(text)
    if not sql:
        raise ValueError("Agent did not propose SQL. Response: " + (text[:500] or " (empty)"))
    return sql, explanation or "No explanation provided."


def _summarize_ollama(
    user_question: str,
    sql: str,
    rows: list[dict[str, Any]],
    *,
    model: str | None = None,
    max_tokens: int = 512,
) -> str:
    import json
    client = _ollama_client()
    model = model or os.environ.get("OLLAMA_MODEL", "llama3.2")
    data_preview = json.dumps(rows[:50], default=str)
    if len(rows) > 50:
        data_preview += f"\n... and {len(rows) - 50} more rows."
    prompt = f"""The user asked: "{user_question}"

We ran this SQL:
{sql}

Results ({len(rows)} rows):
{data_preview}

Summarize the results in one or two short sentences for the user. Do not repeat the SQL."""
    try:
        resp = client.chat.completions.create(
            model=model,
            max_tokens=max_tokens,
            messages=[{"role": "user", "content": prompt}],
        )
        text = (resp.choices[0].message.content or "").strip()
        return text or "No summary generated."
    except Exception as e:
        return f"(Summary skipped: {e})"
