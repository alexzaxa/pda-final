from __future__ import annotations

import argparse
from datetime import datetime
from pathlib import Path
import shutil
import sqlite3
import tempfile
import zipfile
from contextlib import closing

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
DB = DATA / "restaurant.db"
BACKUPS = ROOT / "backups"


def sqlite_copy(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(source)) as src, closing(sqlite3.connect(destination)) as dst:
        src.backup(dst); dst.commit()


def main() -> None:
    parser = argparse.ArgumentParser(description="Offline restaurant PDA restore")
    parser.add_argument("backup")
    args = parser.parse_args()
    archive_path = Path(args.backup).expanduser().resolve()
    if not archive_path.exists():
        raise SystemExit(f"Backup not found: {archive_path}")
    DATA.mkdir(parents=True, exist_ok=True)
    BACKUPS.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    safety = BACKUPS / f"offline-pre-restore-{stamp}.db"
    if DB.exists():
        sqlite_copy(DB, safety)
    with tempfile.TemporaryDirectory(prefix="restaurant-pda-restore-") as temp:
        temp_path = Path(temp)
        with zipfile.ZipFile(archive_path) as archive:
            try:
                database_entry = archive.getinfo("restaurant.db")
            except KeyError:
                raise SystemExit("The selected ZIP does not contain restaurant.db")
            if database_entry.is_dir() or database_entry.file_size <= 0 or database_entry.file_size > 2_000_000_000:
                raise SystemExit("The backup database has an invalid size")
            archive.extract("restaurant.db", temp_path)
        candidate = temp_path / "restaurant.db"
        with closing(sqlite3.connect(candidate)) as conn:
            check = conn.execute("PRAGMA integrity_check").fetchone()[0]
        if check != "ok":
            raise SystemExit(f"Restore cancelled: backup integrity check returned {check}")
        sqlite_copy(candidate, DB)
    print(f"Restore complete: {archive_path.name}")
    if safety.exists():
        print(f"Safety database: {safety}")


if __name__ == "__main__":
    main()
