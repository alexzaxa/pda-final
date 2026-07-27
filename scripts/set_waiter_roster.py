from __future__ import annotations

import shutil
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path


ROSTER = {
    "waiter1": "Αφροδίτη",
    "waiter2": "Άννα",
    "waiter3": "Μαργαρίτα",
    "waiter4": "Ποπη",
    "waiter5": "Ντίνα",
    "waiter6": "Μαριος",
}


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit("Usage: set_waiter_roster.py PATH_TO_RESTAURANT_DB")
    database = Path(sys.argv[1]).resolve()
    if not database.is_file() or database.name.lower() != "restaurant.db":
        raise SystemExit(f"Restaurant database not found: {database}")

    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup_dir = database.parent.parent / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    backup = backup_dir / f"restaurant-before-waiter-roster-{timestamp}.db"
    shutil.copy2(database, backup)

    now = datetime.now(timezone.utc).isoformat()
    with sqlite3.connect(database) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        for username, display_name in ROSTER.items():
            updated = connection.execute(
                """UPDATE users SET display_name=?,active=1,deleted_at=NULL
                   WHERE username=? AND role='waiter' AND account_type='standard'""",
                (display_name, username),
            ).rowcount
            if updated != 1:
                raise RuntimeError(f"Missing standard waiter profile: {username}")
        placeholders = ",".join("?" for _ in ROSTER)
        connection.execute(
            f"""UPDATE users SET active=0,deleted_at=COALESCE(deleted_at,?)
                WHERE role='waiter' AND account_type='standard'
                  AND username NOT IN ({placeholders})""",
            (now, *ROSTER),
        )
        connection.execute(
            """INSERT INTO audit_log(user_id,action,entity_type,entity_id,details,created_at)
               VALUES(NULL,'update_waiter_roster','users',NULL,?,?)""",
            ("active_waiters=" + ",".join(ROSTER.values()), now),
        )
        connection.commit()

    print(f"Backup: {backup}")
    print(f"Active waiters updated: {len(ROSTER)}")


if __name__ == "__main__":
    main()
