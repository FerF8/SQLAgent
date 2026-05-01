#!/usr/bin/env python3
"""Create a sample SQLite database for trying the SQL agent."""
import sqlite3

DB_PATH = "sample.db"


def main() -> None:
    conn = sqlite3.connect(DB_PATH)
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS departments (
            id INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            location TEXT
        );
        CREATE TABLE IF NOT EXISTS employees (
            id INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            department_id INTEGER,
            salary REAL,
            hire_date TEXT,
            FOREIGN KEY (department_id) REFERENCES departments(id)
        );
        INSERT OR REPLACE INTO departments (id, name, location) VALUES
            (1, 'Engineering', 'New York'),
            (2, 'Sales', 'Chicago'),
            (3, 'Marketing', 'Boston');
        INSERT OR REPLACE INTO employees (id, name, department_id, salary, hire_date) VALUES
            (1, 'Alice', 1, 95000, '2022-01-15'),
            (2, 'Bob', 1, 88000, '2023-03-20'),
            (3, 'Carol', 2, 72000, '2021-11-01'),
            (4, 'Dave', 2, 68000, '2024-02-10'),
            (5, 'Eve', 3, 81000, '2022-07-05');
    """)
    conn.commit()
    conn.close()
    print(f"Created {DB_PATH} with tables: departments, employees")


if __name__ == "__main__":
    main()
