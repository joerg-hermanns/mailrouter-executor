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
      .\install.ps1 -DataDir D:\MailRouterExecutor    # other data folder
      .\install.ps1 -NoFirewall -NoStart              # no firewall rule / do not start the service yet
      .\install.ps1 -Uninstall                        # remove the service, its firewall rule and .venv
      .\install.ps1 -Uninstall -RemoveData            # ... and the data folder (config, secrets, certificate, jobs)
  Steps: Python environment (.venv) + packages, data folder (config.yaml, access.txt, TLS certificate, restricted
  permissions), service (automatic start, restart after a crash), firewall rule for the port.
  Running it again updates an existing installation: config.yaml, access.txt, the certificate and the jobs are kept.
  Without options an update keeps the service account (and its password), the data folder, the port and the
  choice about the firewall rule of the existing installation. Back to LocalSystem: -User LocalSystem.
  Python 3.10+ (recommended: 3.14, 64 bit) must be installed for all users – see README.
#>
param(
    [string]$DataDir = "$env:ProgramData\MailRouterExecutor",
    [string[]]$Names = @(),  # extra DNS names / IPs for the certificate (only used when a new one is created)
    [int]$Port = 0,          # 0 = keep the port of config.yaml (443 for a new installation)
    [string]$PythonVersion = "",
    [string]$User = "",      # empty = LocalSystem (new installation) / keep the account (update)
    [switch]$NoFirewall,
    [switch]$NoStart,
    [switch]$Uninstall,      # remove the service, the firewall rule and .venv (data folder kept)
    [switch]$RemoveData      # with -Uninstall: delete the data folder too
)
$ErrorActionPreference = "Stop"     # cmdlet errors abort; native programs are checked via $LASTEXITCODE
Set-Location $PSScriptRoot          # relative paths below (.venv, requirements.txt) refer to the program folder

# service, firewall and the ACL of the data folder all need administrator rights
$principal = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw "Please run this script in a PowerShell started as administrator."
}
if ($RemoveData -and -not $Uninstall) { throw "-RemoveData only together with -Uninstall." }

# An existing installation: its data folder is in the service's command line (--data "..."). Use it unless
# -DataDir is given, so an update or -Uninstall -RemoveData without options acts on the right folder.
$existing = Get-CimInstance Win32_Service -Filter "Name='MailRouterExecutor'" -ErrorAction SilentlyContinue
if ($existing -and -not $PSBoundParameters.ContainsKey("DataDir") -and $existing.PathName -match '--data "([^"]+)"') {
    $DataDir = $Matches[1]
}
if ($existing) { Write-Host "Existing installation: account $($existing.StartName), data folder $DataDir" }

# ---------------------------------------------------------------- uninstall
# Prefer "service remove" of the program itself; fall back to sc.exe when .venv is missing or broken, so a
# damaged installation can always be removed.
if ($Uninstall) {
    $serviceName = "MailRouterExecutor"                 # = SERVICE_NAME in executor\service.py
    $firewallRule = "MailRouter Executor (HTTPS)"       # = FIREWALL_RULE in executor\service.py
    $venvPy = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
    $svc = Get-Service $serviceName -ErrorAction SilentlyContinue
    if ($svc) {
        Write-Host "Removing the service $serviceName ..."
        $removed = $false
        if (Test-Path $venvPy) {
            & $venvPy -m executor --data $DataDir service remove       # stops it, removes it and the firewall rule
            $removed = ($LASTEXITCODE -eq 0)
        }
        if (-not $removed) {                                            # .venv missing or broken: by hand
            if ($svc.Status -ne "Stopped") { Stop-Service $serviceName -Force -ErrorAction SilentlyContinue }
            & sc.exe delete $serviceName | Out-Null
            if ($LASTEXITCODE -ne 0) { throw "Removing the service failed (sc.exe delete: exit code $LASTEXITCODE)." }
            Write-Host "service '$serviceName' removed"
        }
        # the service process keeps files of .venv open until it has ended
        for ($i = 0; $i -lt 30 -and (Get-Service $serviceName -ErrorAction SilentlyContinue); $i++) { Start-Sleep 1 }
        if (Get-Service $serviceName -ErrorAction SilentlyContinue) {
            Write-Warning "The service is marked for deletion but still exists - it disappears after a restart of Windows (or when the Services window is closed)."
        }
    } else {
        Write-Host "Service $serviceName is not installed."
    }
    & netsh advfirewall firewall delete rule "name=$firewallRule" | Out-Null     # nothing to do if it is gone

    if (Test-Path (Join-Path $PSScriptRoot ".venv")) {
        Write-Host "Removing the Python environment (.venv) ..."
        try {
            Remove-Item -Recurse -Force (Join-Path $PSScriptRoot ".venv")
        } catch {
            Write-Warning "Could not remove .venv completely (files still in use?): $($_.Exception.Message)"
        }
    }

    if ($RemoveData) {
        if (Test-Path $DataDir) {
            Write-Host "Removing the data folder $DataDir (config.yaml, client secrets, certificate, jobs, log) ..."
            Remove-Item -Recurse -Force $DataDir
        } else {
            Write-Host "Data folder $DataDir does not exist."
        }
    } elseif (Test-Path $DataDir) {
        Write-Host ""
        Write-Host "Kept the data folder $DataDir (config.yaml, client secrets, certificate, jobs)."
        Write-Host "A new installation uses it again. To delete it too:  .\install.ps1 -Uninstall -RemoveData"
    }
    Write-Host ""
    Write-Host "MailRouter Executor is uninstalled. The program folder itself can now be deleted:"
    Write-Host "  cd \; Remove-Item -Recurse -Force `"$PSScriptRoot`""
    Write-Host "In MailRouter delete or deactivate this executor (App-Settings -> Executors)."
    return
}

# ---------------------------------------------------------------- install / update
# The service runs the Python code of this folder with the service account's rights, so the folder must not be
# writable by ordinary users.
if ($PSScriptRoot -like "$env:SystemDrive\Users\*") {
    Write-Warning ("The program folder is inside a user profile. The service runs this code as " +
                   "$(if ($User) { $User } else { 'LocalSystem' }) - anyone who can change these files can run " +
                   "code with its rights. Recommended: C:\Program Files\MailRouterExecutor (see README).")
}

# ---------------------------------------------------------------- Python
# Prefer the launcher "py" (can pick a version: py -3.14); without it fall back to python.exe on the PATH.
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
# the service runs the base interpreter (not the .venv launcher), so it must be readable for the service account
if ($pyPath -like "$env:SystemDrive\Users\*") {
    Write-Warning ("Python is installed for one user only ($pyPath). The service account may not be able to use " +
                   "it - reinstall Python with 'Install for all users' (see README).")
}
Write-Host "Python $pyVersion ($pyPath)"

# the running service keeps files of .venv open (pip could not replace them)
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

# installed with -NoFirewall before (no rule now): do not open the port on an update either
if ($existing -and -not $NoFirewall) {
    & netsh advfirewall firewall show rule "name=MailRouter Executor (HTTPS)" | Out-Null
    if ($LASTEXITCODE -ne 0) {
        $NoFirewall = [switch]$true
        Write-Host "No firewall rule in the existing installation - none is created (open the port yourself if needed)."
    }
}

# ------------------------------------------------------------ data folder
# init keeps existing files (config.yaml, access.txt, certificate); it only creates what is missing, sets the
# port if -Port was given and restricts the folder's permissions.
$nameArgs = @(); foreach ($n in $Names) { $nameArgs += @("--name", $n) }
if ($Port -gt 0) { $nameArgs += @("--port", $Port) }
& $venvPy -m executor --data $DataDir init @nameArgs
if ($LASTEXITCODE -ne 0) { throw "init failed" }

# ---------------------------------------------------------------- service
# On an update "service install" changes the existing registration (Python path, command line); without --user
# it keeps the account and its password.
$svcArgs = @("--data", $DataDir, "service", "install")
if ($User) { $svcArgs += @("--user", $User) }
if (-not $NoFirewall) { $svcArgs += "--firewall" }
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
