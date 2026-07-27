from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import app  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description="Restaurant PDA maintenance utility")
    sub = parser.add_subparsers(dest="command", required=True)
    backup = sub.add_parser("backup")
    backup.add_argument("--reason", default="manual-script")
    sub.add_parser("integrity")
    args = parser.parse_args()

    app.init_db()
    if args.command == "backup":
        if args.reason == "scheduled-task":
            latest = app.row("SELECT created_at FROM backup_records WHERE status='success' ORDER BY id DESC LIMIT 1")
            if latest and app.parse_dt(latest["created_at"]).astimezone().date().isoformat() == app.local_today():
                print(json.dumps({"ok": True, "skipped": True, "reason": "A successful backup already exists today"}, ensure_ascii=False, indent=2))
                return
        print(json.dumps(app.create_database_backup(args.reason, None), ensure_ascii=False, indent=2))
    elif args.command == "integrity":
        result = app.database_integrity()
        print(json.dumps(result, ensure_ascii=False, indent=2))
        if not result["ok"]:
            raise SystemExit(2)


if __name__ == "__main__":
    main()
