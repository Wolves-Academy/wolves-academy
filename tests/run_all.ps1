# every test file, every gate: powershell tests/run_all.ps1
$fail = 0
foreach ($f in (Get-ChildItem "$PSScriptRoot\test_*.py" | Sort-Object Name)) {
  Write-Host "### $($f.Name)"
  & "$PSScriptRoot\run.ps1" $f.FullName all
  if ($LASTEXITCODE -ne 0) { $fail = 1 }
}
exit $fail
