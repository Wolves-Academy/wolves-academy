# -*- coding: utf-8 -*-
"""Full read-only backup of every academy table (Postgres) or database file (SQLite).

    python tools/backup.py                 # uses DATABASE_URL, else .env.prod, else local SQLite files
    python tools/backup.py --out D:\\safe   # choose the folder

Writes backups/<stamp>/<academy>.json (all rows of all tables) + MANIFEST.txt (row counts, sha256).
Only SELECT statements are ever sent. Run it BEFORE every production deploy/migration.
"""
import argparse
import hashlib
import json
import os
import shutil
import sys
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


def _url():
    url = os.environ.get("DATABASE_URL") or os.environ.get("POSTGRES_URL")
    if not url and os.path.exists(os.path.join(ROOT, ".env.prod")):
        for line in open(os.path.join(ROOT, ".env.prod"), encoding="utf-8"):
            if line.strip().startswith(("DATABASE_URL=", "POSTGRES_URL=")):
                url = line.split("=", 1)[1].strip().strip('"').strip("'")
    return url


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=os.path.join(ROOT, "backups"))
    a = ap.parse_args()
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    out = os.path.join(a.out, "prod-" + stamp)
    os.makedirs(out, exist_ok=True)
    if _url():
        os.environ["DATABASE_URL"] = _url()
    import database as db
    manifest = []
    for slug, info in db.ACADEMIES.items():
        dump = {}
        if db.is_postgres():
            import psycopg
            with psycopg.connect(db._pg_url(), autocommit=True, prepare_threshold=None) as c:
                tables = [r[0] for r in c.execute(
                    "SELECT table_name FROM information_schema.tables WHERE table_schema=%s AND table_type='BASE TABLE' "
                    "ORDER BY 1", (info["schema"],)).fetchall()]
                for t in tables:
                    cur = c.execute(f'SELECT * FROM "{info["schema"]}"."{t}"')
                    cols = [d.name for d in cur.description]
                    dump[t] = {"columns": cols, "rows": [list(r) for r in cur.fetchall()]}
        else:
            path = db.sqlite_path(slug)
            if not os.path.exists(path):
                continue
            shutil.copy2(path, os.path.join(out, os.path.basename(path)))   # exact file copy as well
            import sqlite3
            c = sqlite3.connect(path)
            for (t,) in c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"):
                cur = c.execute(f'SELECT * FROM "{t}"')
                dump[t] = {"columns": [d[0] for d in cur.description], "rows": [list(r) for r in cur.fetchall()]}
            c.close()
        if not dump:
            continue
        fn = os.path.join(out, slug + ".json")
        with open(fn, "w", encoding="utf-8") as f:
            json.dump(dump, f, ensure_ascii=False, default=str)
        h = hashlib.sha256(open(fn, "rb").read()).hexdigest()
        manifest.append(f"{slug}.json sha256={h}")
        manifest += [f"  {t}: {len(v['rows'])} rows" for t, v in dump.items()]
    with open(os.path.join(out, "MANIFEST.txt"), "w", encoding="utf-8") as f:
        f.write("\n".join(manifest) + "\n")
    print("\n".join(manifest))
    print("BACKUP_OK", out)


if __name__ == "__main__":
    main()
