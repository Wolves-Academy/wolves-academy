# usage: powershell tests/run.ps1 <gate|all>   (sets up the local python path)
$env:PYTHONPATH = "$PSScriptRoot\..\.pydeps;D:\Dream Academy Bot\venv\Lib\site-packages"
$env:PYTHONIOENCODING = "utf-8"
& "C:\Users\LENOVO\AppData\Local\Programs\Python\Python311\python.exe" -u "$PSScriptRoot\test_app.py" @args
