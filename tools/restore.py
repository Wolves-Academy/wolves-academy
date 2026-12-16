# -*- coding: utf-8 -*-
"""Restore one academy from a tools/backup.py folder into an EMPTY target. Never touches a database you did not name.

    python tools/restore.py backups/prod-2026... --academy amman --target-url postgresql://...   (Postgres)
    python tools/restore.py backups/prod-2026... --academy wolves --sqlite-file C:\\tmp\\wolves.db   (SQLite)

The target must already have the tables (start the app once against it, or run database.init_db) and must
contain NO players, unless --wipe is given (which empties every table of that academy first).
Rows keep their ids; sequences are moved past the highest id.
"""
import argparse
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("folder")
    ap.add_argument("--academy", required=True)
    ap.add_argument("--target-url")
    ap.add_argument("--sqlite-file")
    ap.add_argument("--wipe", action="store_true")
    a = ap.parse_args(argv)
    if bool(a.target_url) == bool(a.sqlite_file):
        sys.exit("give exactly one of --target-url or --sqlite-file")
    dump = json.load(open(os.path.join(a.folder, a.academy + ".json"), encoding="utf-8"))
    import database as db
    schema = db.ACADEMIES[a.academy]["schema"]
    if a.sqlite_file:
        import sqlite3
        c = sqlite3.connect(a.sqlite_file)
        q = lambda t: f'"{t}"'                      # noqa: E731
        ph = "?"
        run = lambda sql, p=(): c.execute(sql, p)   # noqa: E731
        commit = c.commit
    else:
        import psycopg
        c = psycopg.connect(a.target_url, autocommit=True, prepare_threshold=None)
        q = lambda t: f'"{schema}"."{t}"'           # noqa: E731
        ph = "%s"
        run = lambda sql, p=(): c.execute(sql, p)   # noqa: E731
        commit = lambda: None                       # noqa: E731
    have = run(f"SELECT COUNT(*) FROM {q('players')}").fetchone()[0]
    if have and not a.wipe:
        sys.exit(f"REFUSED: target already has {have} players (use --wipe to empty it first)")
    order = [t for t in ["groups", "players", "coaches", "subscriptions", "payments", "attendance"] if t in dump]
    order += [t for t in dump if t not in order]
    if a.wipe:
        for t in reversed(order):
            run(f"DELETE FROM {q(t)}")
    for seeded in ("settings", "groups"):          # created by the app on first start; the backup replaces them
        if seeded in dump:
            run(f"DELETE FROM {q(seeded)}")
    for t in order:
        cols = dump[t]["columns"]
        have_cols = {r[1] if a.sqlite_file else r[0] for r in (
            run(f'PRAGMA table_info("{t}")') if a.sqlite_file else
            run("SELECT ordinal_position, column_name FROM information_schema.columns WHERE table_schema=%s "
                "AND table_name=%s", (schema, t))).fetchall()} if a.sqlite_file else {
            r[0] for r in run("SELECT column_name FROM information_schema.columns WHERE table_schema=%s AND table_name=%s",
                              (schema, t)).fetchall()}
        keep = [i for i, col in enumerate(cols) if col in have_cols]
        names = ", ".join(f'"{cols[i]}"' for i in keep)
        for row in dump[t]["rows"]:
            run(f"INSERT INTO {q(t)} ({names}) VALUES ({', '.join([ph] * len(keep))})", [row[i] for i in keep])
        if not a.sqlite_file and "id" in cols and dump[t]["rows"]:
            run(f"SELECT setval(pg_get_serial_sequence(%s, 'id'), (SELECT MAX(id) FROM {q(t)}))",
                (f'"{schema}"."{t}"',))
        print(f"{t}: {len(dump[t]['rows'])} rows")
    commit()
    print("RESTORE_OK")


if __name__ == "__main__":
    main()
