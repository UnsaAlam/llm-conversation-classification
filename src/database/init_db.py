import sqlite3
from pathlib import Path

DB_PATH = Path(__file__).resolve().parents[2] / "data" / "pipeline.db"
SCHEMA_PATH = Path(__file__).resolve().parent / "schema.sql"

MIGRATIONS = [
    ("rulings", "split", "TEXT NOT NULL DEFAULT 'dev'"),
    ("classifications", "model_name", "TEXT"),
    ("classifications", "prompt_version", "TEXT"),
]

def ensure_column(conn, table, column, definition):
    existing = [row[1] for row in conn.execute(f"PRAGMA table_info({table})")]
    if column not in existing:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
        print(f"Migrated: added {table}.{column}")


def init_db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA foreign_keys = ON")
    with open(SCHEMA_PATH, "r") as f:
        conn.executescript(f.read())
    for table, column, definition in MIGRATIONS:
        ensure_column(conn, table, column, definition)
    conn.commit()
    conn.close()
    print(f"Database initialized at {DB_PATH}")


if __name__ == "__main__":
    init_db()