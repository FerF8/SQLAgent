#!/usr/bin/env python3
"""
SQL Agent CLI with human-in-the-loop review.
Usage: python main.py [--db path/to.db]
Environment: loaded from .env if present (see .env.example).
"""
import argparse
import json
import os
import sys

from dotenv import load_dotenv

# Load .env from the directory containing this script (project root), not cwd
_env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
load_dotenv(_env_path)

from agent import get_backend, propose_sql, summarize_results
from db import execute_read_only, get_connection, get_schema


def run_review_loop(db_path: str | None) -> None:
    try:
        conn = get_connection(db_path)
        schema = get_schema(conn)
    except ValueError as e:
        print(f"Database error: {e}", file=sys.stderr)
        sys.exit(1)
    backend = get_backend()
    print(f"LLM backend: {backend}")
    if backend == "openai" and os.environ.get("OPENAI_API_KEY"):
        key = (os.environ.get("OPENAI_API_KEY") or "").strip()
        prefix = key[:12] + "..." if len(key) > 12 else "(check key length)"
        print(f"OpenAI key: {prefix}")
    print("Schema available to the agent:")
    print(schema)
    print("\nAsk a natural language question (or 'quit' to exit).\n")

    while True:
        try:
            question = input("You: ").strip()
        except EOFError:
            break
        if not question:
            continue
        if question.lower() in ("quit", "exit", "q"):
            break

        try:
            sql, explanation = propose_sql(backend, schema, question)
        except ValueError as e:
            print(f"Agent: {e}\n")
            continue

        print(f"\nProposed SQL:\n{sql}")
        print(f"\nExplanation: {explanation}\n")

        while True:
            choice = input("Approve (y), Reject (n), or Edit (e): ").strip().lower()
            if choice == "y":
                break
            if choice == "n":
                sql = None
                break
            if choice == "e":
                print("Paste your SQL (end with a line containing only ';;'):")
                lines = []
                while True:
                    line = input()
                    if line.strip() == ";;":
                        break
                    lines.append(line)
                sql = "\n".join(lines).strip()
                if sql:
                    print(f"\nEdited SQL:\n{sql}")
                    confirm = input("Run this query? (y/n): ").strip().lower()
                    if confirm == "y":
                        break
                    sql = None
                break
            print("Please enter y, n, or e.")

        if not sql:
            print("Query not run.\n")
            continue

        rows, err = execute_read_only(conn, sql)
        if err:
            print(f"Error: {err}\n")
            continue

        print(f"\nRows returned: {len(rows)}")
        if rows:
            print(json.dumps(rows[:20], default=str, indent=2))
            if len(rows) > 20:
                print(f"... and {len(rows) - 20} more rows.")

        try:
            summary = summarize_results(backend, question, sql, rows)
            print(f"\nSummary: {summary}")
        except Exception as e:
            print(f"\n(Summary skipped: {e})")
        print()

    conn.close()
    print("Bye.")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="SQL Agent with human-in-the-loop review (Anthropic or Ollama)"
    )
    parser.add_argument(
        "--db",
        default=None,
        help="Path to SQLite database file (default: in-memory)",
    )
    args = parser.parse_args()
    run_review_loop(args.db)
    sys.exit(0)


if __name__ == "__main__":
    main()
