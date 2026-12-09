<#
.SYNOPSIS
  Installs MailRouter Executor as a Windows service (Windows Server 2016+ / Windows 10/11).

.DESCRIPTION
  Run in an elevated PowerShell (as administrator) from the project folder:
      .\install.ps1                                   # port 443, data in C:\ProgramData\MailRouterExecutor
      .\install.ps1 -Names executor1.example.com      # DNS name(s) for the TLS certificate
      .\install.ps1 -Port 8443                       # other HTTPS port (default 443, e.g. when IIS uses 443)
      .\install.ps1 -User "NT SERVICE\MailRouterExecutor"   # run under a virtual service account
  Steps: Python venv + packages, data folder (config.yaml, access.txt, TLS certificate, restricted permissions),
  service (automatic start, restart after a crash), firewall rule for the port.
  Python 3.10+ must be installed for all users (python.org installer, "Install for all users").
#>
param(
    [string]$DataDir = "$env:ProgramData\MailRouterExecutor",
    [string[]]$Names = @(),
    [int]$Port = 0,
    [string]$User = "",
    [switch]$NoFirewall,
    [switch]$NoStart
)
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

$principal = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw "Please run this script in a PowerShell started as administrator."
}

$python = (Get-Command py -ErrorAction SilentlyContinue)
$pyArgs = @("-3")
if (-not $python) { $python = Get-Command python -ErrorAction Stop; $pyArgs = @() }
& $python.Source @pyArgs -c "import sys; assert sys.version_info >= (3, 10), 'Python 3.10+ needed'"
if ($LASTEXITCODE -ne 0) { throw "Python 3.10 or newer is required." }

if (-not (Test-Path .venv)) {
    Write-Host "Creating Python environment (.venv) ..."
    & $python.Source @pyArgs -m venv .venv
}
$venvPy = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
& $venvPy -m pip install --disable-pip-version-check -q -r requirements.txt
if ($LASTEXITCODE -ne 0) { throw "pip install failed" }

$nameArgs = @(); foreach ($n in $Names) { $nameArgs += @("--name", $n) }
if ($Port -gt 0) { $nameArgs += @("--port", $Port) }
& $venvPy -m executor --data $DataDir init @nameArgs
if ($LASTEXITCODE -ne 0) { throw "init failed" }

$svcArgs = @("--data", $DataDir, "service", "install")
if ($User) { $svcArgs += @("--user", $User) }
if (-not $NoFirewall) { $svcArgs += "--firewall" }
if (Get-Service MailRouterExecutor -ErrorAction SilentlyContinue) {
    Write-Host "Service already installed - reinstalling ..."
    & $venvPy -m executor --data $DataDir service remove | Out-Null
}
& $venvPy -m executor @svcArgs
if ($LASTEXITCODE -ne 0) { throw "service install failed" }

Write-Host ""
Write-Host "Next steps:"
Write-Host "  1. Commands:      edit $DataDir\config.yaml (section 'commands:')"
Write-Host "  2. MailRouter:    .\.venv\Scripts\python.exe -m executor --data `"$DataDir`" add-client <name>"
Write-Host "                    -> put the printed block into config.yaml of MailRouter (executors:)"
Write-Host "  3. Access list:   add the address of the MailRouter server to $DataDir\access.txt"
Write-Host "  4. Start:         .\.venv\Scripts\python.exe -m executor service start"
if (-not $NoStart) {
    & $venvPy -m executor --data $DataDir service start
}
