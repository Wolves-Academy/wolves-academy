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
    return "GATE_BACKUP_OK"


if __name__ == "__main__":
    main({"backup": gate_backup})
