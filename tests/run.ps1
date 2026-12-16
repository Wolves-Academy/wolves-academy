# usage: powershell tests/run.ps1 [tests/test_f_x.py] <gate|all>   (default file: test_app.py)
$env:PYTHONPATH = "D:\Wolves Sports Academy\.pydeps;D:\Dream Academy Bot\venv\Lib\site-packages"
$env:PYTHONIOENCODING = "utf-8"
$py = "C:\Users\LENOVO\AppData\Local\Programs\Python\Python311\python.exe"
if ($args.Count -gt 0 -and $args[0] -like "*.py") { & $py -u @args } else { & $py -u "$PSScriptRoot\test_app.py" @args }
