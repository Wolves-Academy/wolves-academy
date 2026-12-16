# -*- coding: utf-8 -*-
"""The backup tool reads every table of both academies and never writes."""
import subprocess
from harness import *


def gate_backup():
    with db.use_academy("amman"):
        con = db.get_db(); new_player(con, "Backup Kid"); con.close()
    with db.use_academy("wolves"):
        con = db.get_db(); new_player(con, "Wolves Backup", gid=None); con.close()
    out = os.path.join(TMP, "bk")
    env = dict(os.environ)
    r = subprocess.run([sys.executable, os.path.join(ROOT, "tools", "backup.py"), "--out", out],
                       capture_output=True, text=True, env={**env, "PYTHONPATH": os.pathsep.join(sys.path), "WSA_DB_PATH": db.DB_PATH},
                       cwd=ROOT)
    check("BACKUP_OK" in r.stdout, "backup ran: " + (r.stdout + r.stderr)[-300:])
    check(r.stdout.count("players: 1 rows") == 2, "both academies dumped: " + r.stdout[-300:])
    # restore into a fresh empty database and compare
    folder = os.path.join(out, sorted(os.listdir(out))[-1])
    fresh = os.path.join(TMP, "restored.db")
    db.DB_PATH, keep = fresh, db.DB_PATH
    db.init_db("amman")
    db.DB_PATH = keep
    sys.path.insert(0, os.path.join(ROOT, "tools"))
    import restore
    restore.main([folder, "--academy", "amman", "--sqlite-file", fresh])
    import sqlite3
    c = sqlite3.connect(fresh)
    check(c.execute("SELECT full_name FROM players").fetchone()[0] == "Backup Kid", "restored the player")
    try:
        restore.main([folder, "--academy", "amman", "--sqlite-file", fresh])
        check(False, "second restore into non-empty target must refuse")
    except SystemExit as e:
        check("REFUSED" in str(e), "refuses a non-empty target")
    return "GATE_BACKUP_OK"


if __name__ == "__main__":
    main({"backup": gate_backup})
