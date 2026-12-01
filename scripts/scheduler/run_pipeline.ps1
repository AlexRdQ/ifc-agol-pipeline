<#
.SYNOPSIS
    Task Scheduler wrapper for the IFC -> SLPK pipeline: preflight, self-healing, retry, alerting.

.DESCRIPTION
    Single entry point for unattended runs. It never fails silently:

      1. Preflight checks, each with an automatic remedy where one exists
           - another run already active          -> skip (alert if it looks stuck)
           - Python interpreter missing           -> auto-discover ArcGIS Pro's python
           - low disk space                       -> purge old temp files, re-check
           - Python dependencies / settings       -> report (cannot be fixed unattended)
           - input share / selection manifest     -> wait and retry (network after a reboot)
           - ArcGIS licence (arcpy)               -> wait and retry (licence service / token refresh)
           - ArcGIS Online reachable              -> wait and retry
      2. Run main_ifc_to_slpk.py. A failure is retried once after a pause (transient
         network/AGOL errors are the common case), unless the error is clearly permanent.
      3. E-mail the operators (scripts/scheduler/notify.py) whenever something could not be
         fixed automatically, a run failed, or it only succeeded after a remedy or retry.
         If that e-mail cannot be sent, a .NET SMTP fallback is tried and an
         ALERT_UNSENT_*.txt file is left in <DataRoot>\logs\scheduler.

    Exit codes: 0 OK / skipped, 1 pipeline failed, 2 preflight failed.

.PARAMETER RunMode
    full | process-only | build-only | build-and-publish | publish-only

.PARAMETER SettingsFile
    Settings YAML to use (exported as PIPELINE_SETTINGS). Default: src\config\settings.yaml.

.PARAMETER DataRoot
    Where wrapper logs, the maintenance lock and the success marker live. Default: paths.working_root.

.PARAMETER ExtraPythonPath
    Folder with packages installed outside the ArcGIS Pro environment (pip install --target).

.PARAMETER PreflightOnly
    Run every check (and remedy) but not the pipeline. Useful after fixing a reported problem.

.PARAMETER NoEmail
    Log alerts instead of e-mailing them (manual testing).

.PARAMETER FreshStart
    Clear caches, state DB, exclude list and metrics before running (reprocesses every IFC).

.EXAMPLE
    powershell -NoProfile -ExecutionPolicy Bypass -File scripts\scheduler\run_pipeline.ps1 -RunMode full
#>
param(
    [ValidateSet("full", "process-only", "build-only", "build-and-publish", "publish-only")]
    [string]$RunMode = "full",
    [switch]$FreshStart,
    [switch]$WithInventory,
    [string]$SettingsFile = "",
    [string]$PythonExe = "",
    [string]$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path,
    [string]$DataRoot = "",
    [string]$ExtraPythonPath = "",
    [string]$NotifyScript = (Join-Path $PSScriptRoot "notify.py"),
    [string]$PortalHost = "www.arcgis.com",
    [int]$ShareRetries = 10,
    [int]$ShareRetryDelaySec = 30,
    [int]$LicenseRetries = 3,
    [int]$LicenseRetryDelaySec = 120,
    [int]$MinFreeGB = 20,
    [int]$MaxAttempts = 2,
    [int]$RetryDelaySec = 300,
    [int]$StuckRunHours = 30,
    [int]$StaleSuccessDays = 3,
    [switch]$NoEmail,
    [switch]$PreflightOnly
)

$ErrorActionPreference = "Stop"
$script:StartedAt = Get-Date

if ($SettingsFile) { $env:PIPELINE_SETTINGS = (Resolve-Path $SettingsFile).Path }
if (-not $PythonExe) {
    # ArcGIS Pro's interpreter, wherever Pro is installed.
    $proDir = (Get-ItemProperty "HKLM:\SOFTWARE\ESRI\ArcGISPro" -ErrorAction SilentlyContinue).InstallDir
    $PythonExe = if ($proDir) { Join-Path $proDir "bin\Python\envs\arcgispro-py3\python.exe" } else { "C:\Program Files\ArcGIS\Pro\bin\Python\envs\arcgispro-py3\python.exe" }
}
if (-not $DataRoot) {
    # working_root from the settings file (simple "key: value" read; the real loader runs in preflight).
    $settingsPath = if ($env:PIPELINE_SETTINGS) { $env:PIPELINE_SETTINGS } else { Join-Path $RepoRoot "src\config\settings.yaml" }
    $line = if (Test-Path $settingsPath) { Select-String -LiteralPath $settingsPath -Pattern "^\s*working_root\s*:\s*(.+?)\s*(#.*)?$" | Select-Object -First 1 } else { $null }
    $DataRoot = if ($line) { $line.Matches[0].Groups[1].Value.Trim().Trim('"').Trim("'") } else { Join-Path $RepoRoot ".runtime" }
}
if (-not (Test-Path $DataRoot)) { New-Item -ItemType Directory -Path $DataRoot -Force | Out-Null }
$script:Remedies = New-Object System.Collections.Generic.List[string]
$script:Warnings = New-Object System.Collections.Generic.List[string]

if ($ExtraPythonPath -and (Test-Path $ExtraPythonPath)) { $env:PYTHONPATH = $ExtraPythonPath }
$env:PIPELINE_REPO_ROOT = $RepoRoot
$env:PYTHONIOENCODING = "utf-8"

$LockFile = Join-Path $DataRoot "maintenance.lock"
if (Test-Path $LockFile) {
    Write-Host "[$(Get-Date -Format s)] Maintenance lock present ($LockFile); skipping run."
    exit 0
}

$RunLogDir = Join-Path $DataRoot "logs\scheduler"
if (-not (Test-Path $RunLogDir)) { New-Item -ItemType Directory -Path $RunLogDir -Force | Out-Null }
$Stamp = Get-Date -Format "yyyyMMdd_HHmmss"
$RunLog = Join-Path $RunLogDir ("{0}_{1}.log" -f $RunMode, $Stamp)
$PyOut = Join-Path $RunLogDir ("{0}_{1}.python.log" -f $RunMode, $Stamp)
$PreOut = Join-Path $RunLogDir ("preflight_{0}.txt" -f $Stamp)
$SuccessMarker = Join-Path $DataRoot "state\last_success.txt"
Start-Transcript -Path $RunLog -Force | Out-Null

function Write-Log([string]$msg) { Write-Host "[$(Get-Date -Format s)] $msg" }

function Get-Tail([string]$path, [int]$lines = 60) {
    if ($path -and (Test-Path $path)) { return ((Get-Content -LiteralPath $path -Tail $lines -ErrorAction SilentlyContinue) -join "`n") }
    return ""
}

function Get-LatestPipelineLog {
    Get-ChildItem -Path (Join-Path $DataRoot "logs") -Filter "ifc_to_slpk_*.log" -File -ErrorAction SilentlyContinue |
        Where-Object { $_.LastWriteTime -ge $script:StartedAt.AddMinutes(-1) } |
        Sort-Object LastWriteTime -Descending | Select-Object -First 1
}

function Read-SettingsValue([string]$key) {
    # Minimal `key: value` lookup, only for the SMTP fallback when Python itself is broken.
    $settings = if ($env:PIPELINE_SETTINGS) { $env:PIPELINE_SETTINGS } else { Join-Path $RepoRoot "src\config\settings.yaml" }
    if (-not (Test-Path $settings)) { return $null }
    $line = Select-String -LiteralPath $settings -Pattern ("^\s*{0}\s*:\s*(.+?)\s*(#.*)?$" -f [regex]::Escape($key)) | Select-Object -First 1
    if (-not $line) { return $null }
    $value = $line.Matches[0].Groups[1].Value.Trim().Trim('"').Trim("'")
    if ($value -in @("null", "~", "")) { return $null }
    return $value
}

function Send-SmtpFallback([string]$subject, [string]$body) {
    try {
        $sender = Read-SettingsValue "sender_email"
        $server = Read-SettingsValue "smtp_server"; if (-not $server) { $server = "smtp.office365.com" }
        $port = Read-SettingsValue "smtp_port"; if (-not $port) { $port = 587 }
        $password = $env:SMTP_PASSWORD
        $envFile = Join-Path $RepoRoot ".env"
        if (-not $password -and (Test-Path $envFile)) {
            $m = Select-String -LiteralPath $envFile -Pattern '^\s*SMTP_PASSWORD\s*=\s*(.+)$' | Select-Object -First 1
            if ($m) { $password = $m.Matches[0].Groups[1].Value.Trim().Trim('"').Trim("'") }
        }
        if (-not $password) { $password = Read-SettingsValue "sender_password" }
        $recipientsRaw = Read-SettingsValue "recipients"
        $recipients = @()
        if ($recipientsRaw) { $recipients = $recipientsRaw.Trim("[", "]").Split(",") | ForEach-Object { $_.Trim().Trim('"').Trim("'") } | Where-Object { $_ } }
        if (-not ($sender -and $password -and $recipients)) { return $false }
        $client = New-Object System.Net.Mail.SmtpClient($server, [int]$port)
        $client.EnableSsl = $true
        $client.Credentials = New-Object System.Net.NetworkCredential($sender, $password)
        $mail = New-Object System.Net.Mail.MailMessage
        $mail.From = $sender
        foreach ($r in $recipients) { $mail.To.Add($r) }
        $mail.Subject = "[GIS 3D Pipeline] $subject"
        $mail.Body = $body
        $client.Send($mail)
        return $true
    }
    catch {
        Write-Log "SMTP fallback failed: $($_.Exception.Message)"
        return $false
    }
}

function Send-Alert([string]$subject, [string]$body, [string[]]$attachments = @()) {
    $elapsed = (Get-Date) - $script:StartedAt
    $parts = @(
        $body.Trim(), "",
        "Host: $env:COMPUTERNAME   Run mode: $RunMode   Started: $($script:StartedAt.ToString('yyyy-MM-dd HH:mm'))   Elapsed: $([int]$elapsed.TotalMinutes) min"
    )
    if ($script:Remedies.Count) { $parts += @("", "Fixed automatically:") + ($script:Remedies | ForEach-Object { "  - $_" }) }
    if ($script:Warnings.Count) { $parts += @("", "Warnings:") + ($script:Warnings | ForEach-Object { "  - $_" }) }
    $parts += @("", "Wrapper log: $RunLog")
    $text = $parts -join "`n"
    if ($NoEmail) { Write-Log "E-mail disabled (-NoEmail). Would send: $subject`n$text"; return }

    $bodyFile = Join-Path $RunLogDir ("alert_{0}.txt" -f $Stamp)
    [IO.File]::WriteAllText($bodyFile, $text, (New-Object System.Text.UTF8Encoding($false)))
    $sent = $false
    if ((Test-Path $PythonExe) -and (Test-Path $NotifyScript)) {
        $notifyArgs = @($NotifyScript, "--subject", $subject, "--body-file", $bodyFile)
        foreach ($a in $attachments) { if ($a -and (Test-Path $a)) { $notifyArgs += @("--attach", $a) } }
        $prev = $ErrorActionPreference; $ErrorActionPreference = "Continue"
        & $PythonExe @notifyArgs 2>&1 | ForEach-Object { Write-Host "  notify> $_" }
        $sent = ($LASTEXITCODE -eq 0)
        $ErrorActionPreference = $prev
    }
    if (-not $sent) { $sent = Send-SmtpFallback $subject $text }
    if ($sent) { Write-Log "Alert e-mail sent: $subject" }
    else {
        $unsent = Join-Path $RunLogDir ("ALERT_UNSENT_{0}.txt" -f $Stamp)
        Copy-Item $bodyFile $unsent -Force
        Write-Log "COULD NOT SEND ALERT E-MAIL. Saved as $unsent"
    }
}

function Stop-Run([int]$code) {
    Pop-Location -ErrorAction SilentlyContinue
    Write-Log "Wrapper exit code $code"
    Stop-Transcript | Out-Null
    exit $code
}

function Write-SuccessMarker {
    # Antivirus/indexers can hold the file for a moment; a successful run must never fail here.
    New-Item -ItemType Directory -Path (Split-Path $SuccessMarker) -Force | Out-Null
    foreach ($i in 1..10) {
        try { [IO.File]::WriteAllText($SuccessMarker, (Get-Date -Format s)); return }
        catch { Start-Sleep -Seconds 3 }
    }
    $script:Warnings.Add("Could not update $SuccessMarker (file locked); the stale-success check may warn early.")
}

# Any unexpected wrapper error still produces an alert instead of a silent non-zero exit.
trap {
    Write-Log "UNEXPECTED WRAPPER ERROR: $($_.Exception.Message) at $($_.InvocationInfo.PositionMessage)"
    try { Send-Alert "FAILED: wrapper error" "The scheduler wrapper itself failed: $($_.Exception.Message)" @($RunLog) } catch {}
    Stop-Run 3
}

function Stop-Preflight([string]$what, [string]$action, [string]$detail = "") {
    Write-Log "PREFLIGHT FAILED: $what"
    $body = "The scheduled pipeline run did NOT start.`n`nProblem: $what`n`nWhat to do: $action"
    if ($detail) { $body += "`n`nDetails:`n$detail" }
    Send-Alert "FAILED (not started): $what" $body @($RunLog)
    Stop-Run 2
}

function Invoke-Python([string[]]$arguments, [string]$outFile) {
    $errFile = "$outFile.err"
    $p = Start-Process -FilePath $PythonExe -ArgumentList $arguments -WorkingDirectory $RepoRoot `
        -NoNewWindow -PassThru -RedirectStandardOutput $outFile -RedirectStandardError $errFile
    $null = $p.Handle  # needed for a reliable ExitCode in Windows PowerShell
    $p.WaitForExit()
    if (Test-Path $errFile) {
        Get-Content -LiteralPath $errFile | Add-Content -LiteralPath $outFile
        Remove-Item -LiteralPath $errFile -Force
    }
    return $p.ExitCode
}

function Test-Tcp([string]$hostName, [int]$port = 443, [int]$timeoutMs = 5000) {
    try {
        $client = New-Object System.Net.Sockets.TcpClient
        $ok = $client.BeginConnect($hostName, $port, $null, $null).AsyncWaitHandle.WaitOne($timeoutMs)
        $connected = $ok -and $client.Connected
        $client.Close()
        return $connected
    }
    catch { return $false }
}

function Get-FailureHint([string]$text) {
    # Returns @(cause, action, isPermanent). Permanent causes are not retried.
    switch -Regex ($text) {
        "Product License has not been initialized|NotInitialized|not licensed" {
            return @("ArcGIS licence", "Open ArcGIS Pro on this machine as the task user and re-authorise / sign in (Settings > Licensing). Named User: tick 'Sign me in automatically'.", $true) }
        "ModuleNotFoundError|No module named" {
            return @("missing Python dependency", "Install the missing package into $ExtraPythonPath (pip install --target) or the ArcGIS Pro environment.", $true) }
        "Invalid username or password|Unable to generate token|Invalid token" {
            return @("ArcGIS Online credentials rejected", "Check AGOL_USERNAME / AGOL_PASSWORD in .env and that the account is not locked or expired.", $true) }
        "No space left|not enough space|disk is full" {
            return @("disk full", "Free space on the data drive ($DataRoot).", $true) }
        "WinError 53|WinError 64|WinError 67|network path was not found" {
            return @("network share lost during the run", "Check the IFC share and the stored credential (cmdkey /list).", $false) }
        "timed out|Timeout|ConnectionError|Max retries exceeded|Service Unavailable|Bad Gateway" {
            return @("network / ArcGIS Online unavailable", "Usually transient. If it repeats, check internet access and status.arcgis.com.", $false) }
        "KeyboardInterrupt" {
            return @("run interrupted (window closed / Ctrl+C / shutdown)", "Nothing to fix if it was intentional; the next run resumes from the saved state.", $false) }
        default { return @("pipeline error", "See the attached logs (Python traceback at the end).", $false) }
    }
}

Write-Log "Wrapper start: RunMode=$RunMode FreshStart=$FreshStart Repo=$RepoRoot"

# --- 0. Staleness: was the last success too long ago? (surfaces silent outages) ---
if (Test-Path $SuccessMarker) {
    $last = (Get-Item $SuccessMarker).LastWriteTime
    $days = ((Get-Date) - $last).TotalDays
    if ($days -gt $StaleSuccessDays) { $script:Warnings.Add(("Previous successful run was {0:N1} days ago ({1:yyyy-MM-dd HH:mm})." -f $days, $last)) }
}

# --- 1. Another run already active? ---
$others = Get-CimInstance Win32_Process -Filter "Name = 'python.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -match "main_ifc_to_slpk\.py" }
if ($others) {
    $oldest = $others | Sort-Object CreationDate | Select-Object -First 1
    $age = (Get-Date) - $oldest.CreationDate
    Write-Log "Another pipeline run is active (PID $($oldest.ProcessId), started $($oldest.CreationDate)); skipping."
    if ($age.TotalHours -gt $StuckRunHours) {
        Send-Alert "WARNING: pipeline run looks stuck ($([int]$age.TotalHours) h)" ("A run started at $($oldest.CreationDate) (PID $($oldest.ProcessId)) is still active, so this run was skipped.`n`n" +
            "What to do: check the latest log in $DataRoot\logs. If it is not progressing, stop it (Stop-Process -Id $($oldest.ProcessId)); the next run resumes from the saved state.") @($RunLog)
    }
    Stop-Run 0
}

# --- 2. Interpreter and repository ---
if (-not (Test-Path $PythonExe)) {
    $proDir = (Get-ItemProperty "HKLM:\SOFTWARE\ESRI\ArcGISPro" -ErrorAction SilentlyContinue).InstallDir
    $candidate = if ($proDir) { Join-Path $proDir "bin\Python\envs\arcgispro-py3\python.exe" } else { $null }
    if ($candidate -and (Test-Path $candidate)) {
        $script:Remedies.Add("Python not found at $PythonExe; used $candidate (from the ArcGIS Pro install). Update -PythonExe.")
        $PythonExe = $candidate
    }
    else { Stop-Preflight "ArcGIS Pro Python not found" "Check that ArcGIS Pro is installed, or pass -PythonExe to the wrapper." "Looked for: $PythonExe" }
}
if (-not (Test-Path (Join-Path $RepoRoot "main_ifc_to_slpk.py"))) {
    Stop-Preflight "repository not found" "Check -RepoRoot ($RepoRoot)."
}

# --- 3. Disk space ---
$driveName = (Get-Item $DataRoot).PSDrive.Name
$freeGB = [math]::Round((Get-PSDrive $driveName).Free / 1GB, 1)
if ($freeGB -lt $MinFreeGB) {
    Write-Log "Low disk space on ${driveName}: ($freeGB GB); purging temp files older than 3 days..."
    $cutoff = (Get-Date).AddDays(-3)
    Get-ChildItem $env:TEMP -Force -ErrorAction SilentlyContinue | Where-Object { $_.LastWriteTime -lt $cutoff } |
        Remove-Item -Recurse -Force -ErrorAction SilentlyContinue
    $after = [math]::Round((Get-PSDrive $driveName).Free / 1GB, 1)
    $script:Remedies.Add("Low disk space on ${driveName}: ($freeGB GB); old temp files purged -> $after GB free.")
    if ($after -lt [math]::Max(5, $MinFreeGB / 4)) {
        Stop-Preflight "disk almost full ($after GB free on ${driveName}:)" "Free space on ${driveName}: (old staging/cache folders under $DataRoot are the usual suspects)."
    }
    if ($after -lt $MinFreeGB) { $script:Warnings.Add("Only $after GB free on ${driveName}: (threshold $MinFreeGB GB).") }
}

# --- 4. Python dependencies + settings (the real loader tells us which inputs to check) ---
$probe = "import yaml, arcgis, pandas, sys; sys.path.insert(0, 'src'); from config.config import get_settings; s = get_settings(); " +
    "print('INPUT=' + str(s.paths.input_ifc_root)); " +
    "sel = getattr(s, 'selection', None); m = getattr(s.paths, 'selection_manifest', None); " +
    "print('MANIFEST=' + (str(m) if (sel is not None and sel.enabled and m) else ''))"
$code = Invoke-Python @("-c", "`"$probe`"") $PreOut
if ($code -ne 0) {
    Stop-Preflight "Python dependencies or settings broken" "Fix the error below (missing package -> install into $ExtraPythonPath; settings error -> check src\config\settings.yaml / .env)." (Get-Tail $PreOut 15)
}
$probeText = Get-Content -LiteralPath $PreOut
$inputs = @(
    ($probeText | Where-Object { $_ -like "INPUT=*" } | Select-Object -First 1) -replace "^INPUT=", ""
    ($probeText | Where-Object { $_ -like "MANIFEST=*" } | Select-Object -First 1) -replace "^MANIFEST=", ""
) | Where-Object { $_ }

# --- 5. Inputs (share and manifest) ---
foreach ($path in $inputs) {
    $ok = $false
    for ($i = 1; $i -le $ShareRetries; $i++) {
        if (Test-Path -LiteralPath $path) { $ok = $true; break }
        Write-Log "Input not reachable: $path (attempt $i/$ShareRetries); retrying in ${ShareRetryDelaySec}s..."
        # No 'net use' here: without cached credentials it prompts and a non-interactive task hangs forever.
        Start-Sleep -Seconds $ShareRetryDelaySec
    }
    if (-not $ok) {
        $server = if ($path -match '^\\\\([^\\]+)') { $Matches[1] } else { "<server>" }
        Stop-Preflight "input not reachable: $path" ("Check the server is up and the stored credential is valid. Re-store it as the task user ($env:USERNAME) with:`n  cmdkey /add:$server /user:DOMAIN\user /pass`n(the password is typed at the prompt).")
    }
    if ($i -gt 1) { $script:Remedies.Add("Input $path became reachable after $i attempts.") }
}
Write-Log "Inputs OK: $($inputs -join ', ')"

# --- 6. ArcGIS licence ---
$licOk = $false
for ($i = 1; $i -le $LicenseRetries; $i++) {
    $code = Invoke-Python @("-c", "`"import arcpy, sys; p = arcpy.ProductInfo(); print(p); sys.exit(0 if p != 'NotInitialized' else 5)`"") $PreOut
    if ($code -eq 0) { $licOk = $true; break }
    Write-Log "ArcGIS licence not available (attempt $i/$LicenseRetries): $(Get-Tail $PreOut 1)"
    if ($i -lt $LicenseRetries) { Start-Sleep -Seconds $LicenseRetryDelaySec }
}
if (-not $licOk) {
    Stop-Preflight "ArcGIS Pro licence not available" ("Log on to this machine as $env:USERNAME, open ArcGIS Pro and re-authorise the licence (Settings > Licensing).`n" +
        "Named User: sign in and tick 'Sign me in automatically'. Single Use: re-authorise from My Esri and check its expiry date.") (Get-Tail $PreOut 15)
}
if ($i -gt 1) { $script:Remedies.Add("ArcGIS licence became available after $i attempts.") }
Write-Log "ArcGIS licence OK: $(Get-Tail $PreOut 1)"

# --- 7. ArcGIS Online reachable (only for modes that publish) ---
if ($RunMode -in @("full", "build-and-publish", "publish-only")) {
    $ok = $false
    for ($i = 1; $i -le 5; $i++) {
        if (Test-Tcp $PortalHost 443) { $ok = $true; break }
        Write-Log "${PortalHost}:443 not reachable (attempt $i/5); retrying in 60s..."
        Start-Sleep -Seconds 60
    }
    if (-not $ok) { Stop-Preflight "$PortalHost unreachable" "Check the internet connection / proxy of this machine." }
    if ($i -gt 1) { $script:Remedies.Add("$PortalHost became reachable after $i attempts.") }
}

if ($PreflightOnly) {
    Write-Log "Preflight OK (-PreflightOnly): pipeline not started."
    if ($script:Remedies.Count -or $script:Warnings.Count) { Write-Log ("Notes:`n  " + (($script:Remedies + $script:Warnings) -join "`n  ")) }
    Stop-Run 0
}

# --- 8. Run the pipeline (one retry for transient failures) ---
$pyArgs = @("main_ifc_to_slpk.py", "--run-mode", $RunMode)
if ($FreshStart) { $pyArgs += "--fresh-start" }
$attempt = 0
$exitCode = -1
$hint = $null
$firstHint = $null
Push-Location $RepoRoot
while ($attempt -lt $MaxAttempts) {
    $attempt++
    if ($attempt -gt 1) {
        # Never repeat a fresh start: the first attempt already cleared the state.
        $pyArgs = @($pyArgs | Where-Object { $_ -ne "--fresh-start" })
        Write-Log "Retrying in $RetryDelaySec s (attempt $attempt/$MaxAttempts)..."
        Start-Sleep -Seconds $RetryDelaySec
    }
    Write-Log "Starting pipeline: python $($pyArgs -join ' ') (attempt $attempt/$MaxAttempts). Output: $PyOut"
    Add-Content -LiteralPath $PyOut -Value "===== attempt $attempt $(Get-Date -Format s) =====" -ErrorAction SilentlyContinue
    $exitCode = Invoke-Python $pyArgs "$PyOut.part"
    Get-Content -LiteralPath "$PyOut.part" | Add-Content -LiteralPath $PyOut
    Remove-Item -LiteralPath "$PyOut.part" -Force
    if ($exitCode -eq 0) { break }
    $hint = Get-FailureHint (Get-Tail $PyOut 80)
    if (-not $firstHint) { $firstHint = $hint }
    Write-Log "Pipeline failed with exit code $exitCode ($($hint[0]))."
    if ($hint[2]) { Write-Log "Permanent error; not retrying."; break }
}

if ($exitCode -ne 0) {
    $pipelineLog = Get-LatestPipelineLog
    $body = "The scheduled pipeline run FAILED (exit code $exitCode after $attempt attempt(s)).`n`n" +
        "Probable cause: $($hint[0])`nWhat to do: $($hint[1])`n`n" +
        "The next scheduled run resumes from the saved state once the cause is fixed.`n`n" +
        "Last lines of the Python output:`n------------------------------------------------------------`n$(Get-Tail $PyOut 40)"
    $files = @($PyOut, $RunLog)
    if ($pipelineLog) { $files += $pipelineLog.FullName }
    Send-Alert "FAILED: $($hint[0])" $body $files
    Stop-Run 1
}

Write-Log "Pipeline run completed successfully."
Write-SuccessMarker
if ($attempt -gt 1) { $script:Remedies.Add("Run failed on the first attempt ($($firstHint[0])) and succeeded on attempt $attempt.") }

if ($WithInventory) {
    $invOut = Join-Path $RunLogDir ("inventory_{0}.log" -f $Stamp)
    if ((Invoke-Python @("scripts\admin.py", "fields") $invOut) -ne 0) {
        $script:Warnings.Add("Field inventory script failed; see $invOut.")
    }
}

# Housekeeping: keep 90 days of wrapper logs.
Get-ChildItem $RunLogDir -File -ErrorAction SilentlyContinue | Where-Object { $_.LastWriteTime -lt (Get-Date).AddDays(-90) } |
    Remove-Item -Force -ErrorAction SilentlyContinue

if ($script:Remedies.Count -or $script:Warnings.Count) {
    Send-Alert "OK with notes: run completed, see details" "The pipeline run completed, but something needed attention (details below). The normal summary e-mail is sent separately by the pipeline." @($RunLog)
}
Stop-Run 0
