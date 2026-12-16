# Postgres smoke test on a throwaway in-memory PGlite server
$env:PYTHONPATH = "$PSScriptRoot\..\.pydeps;D:\Dream Academy Bot\venv\Lib\site-packages"
$env:PYTHONIOENCODING = "utf-8"
npx -y -p @electric-sql/pglite-socket pglite-server --port 5545 --include-database-url --exit-after-run -r "C:\Users\LENOVO\AppData\Local\Programs\Python\Python311\python.exe -u tests\pg_smoke.py"
