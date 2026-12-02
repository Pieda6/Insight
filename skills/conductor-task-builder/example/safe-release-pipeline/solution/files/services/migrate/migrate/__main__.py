"""Apply the accounts database migrations.

Run from the service directory: python3 -m migrate --db PATH [--down]

Migrations are migrations/NNNN_name.sql, applied in order, each once; the applied ones are
recorded in schema_migrations. --down reverts the latest applied migration with its
NNNN_name.down.sql file.
"""
import argparse
import glob
import os
import re
import sqlite3

HERE = os.path.dirname(os.path.abspath(__file__))
MIGRATIONS = os.path.join(HERE, "..", "migrations")


def available():
    found = []
    for path in glob.glob(os.path.join(MIGRATIONS, "*.sql")):
        m = re.fullmatch(r"(\d{4})_([a-z0-9_]+)\.sql", os.path.basename(path))
        if m:
            found.append((int(m.group(1)), m.group(2), path))
    return sorted(found)


def statements(sql):
    """Split a migration into complete SQL statements (trigger bodies contain semicolons)."""
    out, current = [], ""
    for line in sql.splitlines(keepends=True):
        current += line
        if sqlite3.complete_statement(current):
            if current.strip():
                out.append(current)
            current = ""
    if current.strip():
        out.append(current)
    return out


def main():
    parser = argparse.ArgumentParser(prog="migrate")
    parser.add_argument("--db", required=True)
    parser.add_argument("--down", action="store_true")
    args = parser.parse_args()
    os.makedirs(os.path.dirname(os.path.abspath(args.db)), exist_ok=True)
    conn = sqlite3.connect(args.db, timeout=30, isolation_level=None)
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations "
                 "(version INTEGER PRIMARY KEY, name TEXT NOT NULL)")
    applied = {row[0] for row in conn.execute("SELECT version FROM schema_migrations")}
    if args.down:
        if not applied:
            return
        version = max(applied)
        for number, name, path in available():
            if number == version:
                with open(path[:-4] + ".down.sql") as fh:
                    sql = fh.read()
                conn.execute("BEGIN IMMEDIATE")
                for statement in statements(sql):
                    conn.execute(statement)
                conn.execute("DELETE FROM schema_migrations WHERE version = ?", (version,))
                conn.execute("COMMIT")
                print("reverted %04d_%s" % (number, name))
        return
    for number, name, path in available():
        if number in applied:
            continue
        with open(path) as fh:
            sql = fh.read()
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute("SELECT 1 FROM schema_migrations WHERE version = ?", (number,)).fetchone():
            conn.execute("ROLLBACK")  # applied by a concurrent run
            continue
        for statement in statements(sql):
            conn.execute(statement)
        conn.execute("INSERT INTO schema_migrations (version, name) VALUES (?, ?)", (number, name))
        conn.execute("COMMIT")
        print("applied %04d_%s" % (number, name))


if __name__ == "__main__":
    main()
