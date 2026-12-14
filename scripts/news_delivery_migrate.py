"""CLI миграции журнала доставки новостей (только SQLite).

Примеры:
    python scripts/news_delivery_migrate.py --db path/to/test.sqlite --check
    python scripts/news_delivery_migrate.py --db path/to/test.sqlite --apply
    python scripts/news_delivery_migrate.py --db path/to/test.sqlite --rollback
    python scripts/news_delivery_migrate.py --print-postgres-ddl

По умолчанию --apply снимает резервную копию рядом с БД. Production не
поддерживается: для Postgres скрипт только печатает DDL, который нужно
проверить на отдельном стенде.
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from storage import news_migrations  # noqa: E402


def _backup(path: Path) -> Path:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    target = path.with_name(path.name + f".bak-{stamp}")
    shutil.copy2(path, target)
    return target


def main() -> int:
    ap = argparse.ArgumentParser(description="Журнал доставки новостей: миграция SQLite")
    ap.add_argument("--db", default="", help="путь к SQLite-файлу")
    action = ap.add_mutually_exclusive_group(required=True)
    action.add_argument("--check", action="store_true")
    action.add_argument("--apply", action="store_true")
    action.add_argument("--rollback", action="store_true")
    action.add_argument("--print-postgres-ddl", action="store_true")
    ap.add_argument("--no-backup", action="store_true")
    args = ap.parse_args()

    if args.print_postgres_ddl:
        print(news_migrations.postgres_ddl())
        return 0
    if not args.db:
        ap.error("--db обязателен для --check/--apply/--rollback")
    path = Path(args.db).resolve()
    if not path.exists():
        print(json.dumps({"error": "db_not_found", "path": str(path)}, ensure_ascii=False))
        return 2

    if args.check:
        result = news_migrations.status_sqlite(path)
    elif args.rollback:
        result = news_migrations.rollback_sqlite(path)
    else:
        result = {"backup": None}
        if not args.no_backup:
            result["backup"] = str(_backup(path))
        result.update(news_migrations.migrate_sqlite(path))
        result["status"] = news_migrations.status_sqlite(path)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
