from pathlib import Path
import sqlite3
from contextlib import closing
import sys

if len(sys.argv) != 3:
    raise SystemExit("Usage: backup_database.py SOURCE_DB DESTINATION_DB")
source = Path(sys.argv[1]).resolve()
destination = Path(sys.argv[2]).resolve()
if not source.exists():
    raise SystemExit(f"Database not found: {source}")
destination.parent.mkdir(parents=True, exist_ok=True)
with closing(sqlite3.connect(source)) as src, closing(sqlite3.connect(destination)) as dst:
    src.backup(dst); dst.commit()
print(destination)
