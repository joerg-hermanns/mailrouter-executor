<#
.SYNOPSIS
  Installs or updates MailRouter Executor as a Windows service (Windows Server 2016+ / Windows 10/11).

.DESCRIPTION
  Run in an elevated PowerShell (as administrator) from the project folder:
      .\install.ps1                                   # port 443, data in C:\ProgramData\MailRouterExecutor
      .\install.ps1 -Names executor1.example.com      # DNS name(s) for the TLS certificate
      .\install.ps1 -Port 8443                        # other HTTPS port (default 443, e.g. when IIS uses 443)
      .\install.ps1 -PythonVersion 3.14               # use exactly this Python (default: newest installed)
      .\install.ps1 -User "NT SERVICE\MailRouterExecutor"   # run under a virtual service account
  Steps: Python environment (.venv) + packages, data folder (config.yaml, access.txt, TLS certificate, restricted
  permissions), service (automatic start, restart after a crash), firewall rule for the port.
  Running it again updates an existing installation: config.yaml, access.txt, the certificate and the jobs are kept.
  Python 3.10+ (recommended: 3.14, 64 bit) must be installed for all users – see README.
#>
param(
    [string]$DataDir = "$env:ProgramData\MailRouterExecutor",
    [string[]]$Names = @(),
    [int]$Port = 0,
    [string]$PythonVersion = "",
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
if ($PSScriptRoot -like "$env:SystemDrive\Users\*") {
    Write-Warning ("The program folder is inside a user profile. The service runs this code as " +
                   "$(if ($User) { $User } else { 'LocalSystem' }) - anyone who can change these files can run " +
                   "code with its rights. Recommended: C:\Program Files\MailRouterExecutor (see README).")
}

# ---------------------------------------------------------------- Python
$python = Get-Command py -ErrorAction SilentlyContinue
if ($python) {
    $pyArgs = @(if ($PythonVersion) { "-$PythonVersion" } else { "-3" })
} elseif ($PythonVersion) {
    throw "The Python launcher 'py' is missing - reinstall Python with 'py launcher' selected."
} else {
    $python = Get-Command python -ErrorAction SilentlyContinue
    if (-not $python) { throw "Python not found - install Python 3.14 for all users first (see README)." }
    $pyArgs = @()
}
$pyVersion = & $python.Source @pyArgs -c "import sys; print('%d.%d' % sys.version_info[:2])"
if ($LASTEXITCODE -ne 0 -or -not $pyVersion) { throw "Python $PythonVersion not found (py $($pyArgs -join ' '))." }
& $python.Source @pyArgs -c "import sys; assert sys.version_info >= (3, 10)"
if ($LASTEXITCODE -ne 0) { throw "Python 3.10 or newer is required (found $pyVersion)." }
$pyPath = & $python.Source @pyArgs -c "import sys; print(sys.executable)"
if ($pyPath -like "$env:SystemDrive\Users\*") {
    Write-Warning ("Python is installed for one user only ($pyPath). The service account may not be able to use " +
                   "it - reinstall Python with 'Install for all users' (see README).")
}
Write-Host "Python $pyVersion ($pyPath)"

# the running service keeps files of .venv open
$svc = Get-Service MailRouterExecutor -ErrorAction SilentlyContinue
if ($svc -and $svc.Status -ne "Stopped") {
    Write-Host "Stopping the service ..."
    Stop-Service MailRouterExecutor -Force
}

# .venv from another Python version (Python upgraded) or broken: create it again
$venvPy = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
if (Test-Path .venv) {
    $venvVersion = $null
    try { $venvVersion = & $venvPy -c "import sys; print('%d.%d' % sys.version_info[:2])" 2>$null } catch { }
    if ($venvVersion -ne $pyVersion) {
        Write-Host "Python environment is for $(if ($venvVersion) { $venvVersion } else { 'a removed Python' }) - creating it again for $pyVersion ..."
        Remove-Item -Recurse -Force .venv
    }
}
if (-not (Test-Path .venv)) {
    Write-Host "Creating Python environment (.venv) ..."
    & $python.Source @pyArgs -m venv .venv
    if ($LASTEXITCODE -ne 0) { throw "creating .venv failed" }
}
& $venvPy -m pip install --disable-pip-version-check -q --upgrade -r requirements.txt
if ($LASTEXITCODE -ne 0) { throw "pip install failed" }

# ------------------------------------------------------------ data folder
$nameArgs = @(); foreach ($n in $Names) { $nameArgs += @("--name", $n) }
if ($Port -gt 0) { $nameArgs += @("--port", $Port) }
& $venvPy -m executor --data $DataDir init @nameArgs
if ($LASTEXITCODE -ne 0) { throw "init failed" }

# ---------------------------------------------------------------- service
$svcArgs = @("--data", $DataDir, "service", "install")
if ($User) { $svcArgs += @("--user", $User) }
if (-not $NoFirewall) { $svcArgs += "--firewall" }
if ($svc) {
    Write-Host "Service already installed - installing it again ..."
    & $venvPy -m executor --data $DataDir service remove | Out-Null
}
& $venvPy -m executor @svcArgs
if ($LASTEXITCODE -ne 0) { throw "service install failed" }

Write-Host ""
Write-Host "Next steps (see README, 'Adding an executor to MailRouter'):"
Write-Host "  1. Commands:      edit $DataDir\config.yaml (section 'commands:')"
Write-Host "  2. MailRouter:    .\.venv\Scripts\python.exe -m executor --data `"$DataDir`" add-client <name>"
Write-Host "                    -> MailRouter: App-Settings -> Executors -> + New executor -> paste the block"
Write-Host "  3. Access list:   add the address of the MailRouter server to $DataDir\access.txt"
Write-Host "  4. Restart:       .\.venv\Scripts\python.exe -m executor service restart"
if (-not $NoStart) {
    & $venvPy -m executor --data $DataDir service start
}
