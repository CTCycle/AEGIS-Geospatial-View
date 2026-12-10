#Requires -Version 7.0
[CmdletBinding()]
param(
    [ValidateSet('Launch', 'ClearCache', 'RemoveLogs', 'Uninstall', 'RemoveAllData', 'KillApplicationProcesses')]
    [string]$Action,
    [switch]$Launch,
    [switch]$RebuildFrontend,
    [switch]$WhatIf,
    [switch]$ConfirmRemoval
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
$script:ProcessAegisDataDirOverride = [Environment]::GetEnvironmentVariable('AEGIS_DATA_DIR', 'Process')

$RootDir = $PSScriptRoot
$AppDir = Join-Path $RootDir 'app'
$ServerDir = Join-Path $AppDir 'server'
$ClientDir = Join-Path $AppDir 'client'
$TestsDir = Join-Path $AppDir 'tests'
$SettingsDir = Join-Path $RootDir 'settings'
$RuntimesDir = Join-Path $RootDir 'runtimes'
$DataDir = Join-Path $RootDir 'data'
$DefaultRuntimeDataDir = Join-Path $DataDir 'runtime'
$IngestionDataDir = Join-Path $DataDir 'geospatial'
$VectorsDir = Join-Path $DataDir 'vectors'
$RuntimeCacheDir = Join-Path $RuntimesDir 'cache'
$MobilityDatabaseCacheDir = Join-Path $RuntimeCacheDir 'mobility-database'
$MobilityDatabaseCatalogPath = Join-Path $MobilityDatabaseCacheDir 'feeds_v2.csv'
$PythonDir = Join-Path $RuntimesDir 'python'
$PythonExe = Join-Path $PythonDir 'python.exe'
$PythonPth = Join-Path $PythonDir 'python314._pth'
$UvDir = Join-Path $RuntimesDir 'uv'
$UvExe = Join-Path $UvDir 'uv.exe'
$NodeDir = Join-Path $RuntimesDir 'nodejs'
$NodeExe = Join-Path $NodeDir 'node.exe'
$NpmCmd = Join-Path $NodeDir 'npm.cmd'
$UvCacheDir = Join-Path $RuntimeCacheDir 'uv'
$NpmCacheDir = Join-Path $RuntimeCacheDir 'npm'
$PipCacheDir = Join-Path $RuntimeCacheDir 'pip'
$PythonBytecodeCacheDir = Join-Path $RuntimeCacheDir 'python'
$PlaywrightBrowsersDir = Join-Path $RuntimeCacheDir 'playwright-browsers'
$PytestCacheDir = Join-Path $RuntimeCacheDir 'pytest'
$PytestTempDir = Join-Path $RuntimeCacheDir 'pytest-tmp'
$RuffCacheDir = Join-Path $RuntimeCacheDir 'ruff'
$CoverageDir = Join-Path $RuntimeCacheDir 'coverage'
$AngularCacheDir = Join-Path $RuntimeCacheDir 'angular'
$TestRuntimeCacheDir = Join-Path $RuntimeCacheDir 'test-runtime'
$CacheDirectories = @(
    $RuntimeCacheDir,
    $UvCacheDir,
    $NpmCacheDir,
    $PipCacheDir,
    $PythonBytecodeCacheDir,
    $PlaywrightBrowsersDir,
    $PytestCacheDir,
    $PytestTempDir,
    $RuffCacheDir,
    $CoverageDir,
    $AngularCacheDir,
    $TestRuntimeCacheDir
)
$VenvDir = Join-Path $ServerDir '.venv'
$FrontendStateScript = Join-Path $ClientDir 'scripts\frontend-state.cjs'
$DotEnvPath = Join-Path $SettingsDir '.env'
$DotEnvExamplePath = Join-Path $SettingsDir '.env.example'
$LogsDir = Join-Path $DataDir 'logs'
$TestScript = Join-Path $AppDir 'tests\run_tests.bat'
$InitializeDatabaseScript = Join-Path $AppDir 'scripts\initialize_database.py'
$PythonVersion = '3.14.7'
$PythonArchiveName = "python-$PythonVersion-embed-amd64.zip"
$PythonArchiveUri = "https://www.python.org/ftp/python/$PythonVersion/$PythonArchiveName"
$UvAmd64Uri = 'https://github.com/astral-sh/uv/releases/latest/download/uv-x86_64-pc-windows-msvc.zip'
$UvArm64Uri = 'https://github.com/astral-sh/uv/releases/latest/download/uv-aarch64-pc-windows-msvc.zip'
$NodeVersion = '22.23.1'
$NodeArchiveName = "node-v$NodeVersion-win-x64.zip"
$NodeArchiveUri = "https://nodejs.org/dist/v$NodeVersion/$NodeArchiveName"
$script:NextProgressId = 1
$script:ActiveProgressActivities = [Collections.Generic.Dictionary[int, string]]::new()
$script:LauncherInteractive = -not [Console]::IsInputRedirected -and -not [Console]::IsOutputRedirected
$script:PreviewOnly = [bool]$WhatIf
$script:CleanupDiscoveryErrors = [Collections.Generic.List[string]]::new()

# -----------------------------------------------------------------------------
# RUNTIME AND DOWNLOAD HELPERS
# -----------------------------------------------------------------------------
function Invoke-DownloadAndExtract {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)]
        [string]$Uri,
        [Parameter(Mandatory)]
        [string]$ArchivePath,
        [Parameter(Mandatory)]
        [string]$DestinationPath
    )
    $ErrorActionPreference = 'Stop'
    $previousProgressPreference = $ProgressPreference
    $activity = "AEGIS: download and extract $([IO.Path]::GetFileName($ArchivePath))"
    $progressId = Start-LauncherProgress -Activity $activity -Status "Downloading $Uri"
    try {
        $ProgressPreference = 'SilentlyContinue'
        New-Item -ItemType Directory -Path (Split-Path -Parent $ArchivePath) -Force | Out-Null
        New-Item -ItemType Directory -Path $DestinationPath -Force | Out-Null
        Invoke-WebRequest -Uri $Uri -OutFile $ArchivePath
        $ProgressPreference = $previousProgressPreference
        Update-LauncherProgress -Id $progressId -Activity $activity -Status 'Extracting archive'
        Expand-Archive -LiteralPath $ArchivePath -DestinationPath $DestinationPath -Force
    }
    finally {
        $ProgressPreference = $previousProgressPreference
        Remove-Item -LiteralPath $ArchivePath -Force -ErrorAction SilentlyContinue
        Complete-LauncherProgress $progressId
    }
}

function Enable-EmbeddedPythonSitePackages {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)]
        [string]$Path
    )
    if (-not (Test-Path -LiteralPath $Path)) {
        return
    }
    $content = Get-Content -LiteralPath $Path -Raw
    $patched = $content -replace '(?m)^#import site\s*$', 'import site'
    if ($patched -ne $content) {
        Set-Content -LiteralPath $Path -Value $patched -NoNewline
    }
}

function Find-UvExecutable {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)]
        [string]$SearchPath
    )
    Get-ChildItem -LiteralPath $SearchPath -Recurse -Filter 'uv.exe' -File -ErrorAction SilentlyContinue |
        Select-Object -First 1 -ExpandProperty FullName
}

function Get-PythonRuntimeVersion {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)]
        [string]$PythonExecutable
    )
    & $PythonExecutable -c 'import platform; print(platform.python_version())'
    if ($LASTEXITCODE -ne 0) {
        throw "Unable to execute Python at $PythonExecutable."
    }
}

function Test-PythonRuntimeVersion {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)]
        [string]$PythonExecutable
    )
    if (-not (Test-Path -LiteralPath $PythonExecutable)) {
        return $false
    }
    try {
        return (Get-PythonRuntimeVersion -PythonExecutable $PythonExecutable).Trim() -eq $PythonVersion
    }
    catch {
        return $false
    }
}

function Wait-HttpHealth {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)]
        [string]$Uri,
        [System.Diagnostics.Process]$Process,
        [ValidateRange(1, 600)]
        [int]$TimeoutSeconds = 60,
        [ValidateRange(1, 60)]
        [int]$IntervalSeconds = 1
    )
    $deadline = [DateTime]::UtcNow.AddSeconds($TimeoutSeconds)
    $activity = "AEGIS: wait for health $Uri"
    $progressId = Start-LauncherProgress -Activity $activity -Status "Waiting up to $TimeoutSeconds seconds"
    try {
        do {
            if ($null -ne $Process) {
                $Process.Refresh()
                if ($Process.HasExited) {
                    throw "Service process $($Process.Id) exited with code $($Process.ExitCode) before becoming healthy at $Uri."
                }
            }
            $elapsed = [int](([DateTime]::UtcNow - $deadline.AddSeconds(-$TimeoutSeconds)).TotalSeconds)
            Update-LauncherProgress -Id $progressId -Activity $activity -Status "Waiting for healthy response; ${elapsed}s elapsed"
            try {
                $response = Invoke-WebRequest -UseBasicParsing -Uri $Uri -TimeoutSec 2
                if ($response.StatusCode -ge 200 -and $response.StatusCode -lt 300) {
                    return $true
                }
            }
            catch {
            }
            Start-Sleep -Seconds $IntervalSeconds
        } while ([DateTime]::UtcNow -lt $deadline)
        return $false
    }
    finally {
        Complete-LauncherProgress $progressId
    }
}

function Write-Status {
    param(
        [Parameter(Mandatory)]
        [ValidateSet('STEP', 'OK', 'INFO', 'WARN', 'FATAL', 'SUCCESS', 'RUN', 'WAIT')]
        [string]$Level,

        [Parameter(Mandatory)]
        [string]$Message
    )

    Clear-LauncherProgress
    $color = switch ($Level) {
        'STEP' { 'Cyan' }
        'OK' { 'Green' }
        'INFO' { 'Gray' }
        'WARN' { 'Yellow' }
        'FATAL' { 'Red' }
        'SUCCESS' { 'Green' }
        'RUN' { 'Cyan' }
        'WAIT' { 'Yellow' }
    }
    Write-Host "[$Level] $Message" -ForegroundColor $color
}

function Write-LaunchTiming {
    param(
        [Parameter(Mandatory)][string]$Phase,
        [Parameter(Mandatory)][long]$ElapsedMilliseconds
    )
    Write-Host ('[TIME] {0,-42} {1,8} ms' -f "$($Phase):", $ElapsedMilliseconds) -ForegroundColor Gray
}

function Start-LauncherProgress {
    param([Parameter(Mandatory)][string]$Activity, [Parameter(Mandatory)][string]$Status)
    $id = $script:NextProgressId++
    $script:ActiveProgressActivities[$id] = $Activity
    if ($script:LauncherInteractive) { Write-Progress -Id $id -Activity $Activity -Status $Status }
    return $id
}

function Update-LauncherProgress {
    param(
        [Parameter(Mandatory)][int]$Id,
        [Parameter(Mandatory)][string]$Activity,
        [Parameter(Mandatory)][string]$Status,
        [Nullable[int]]$PercentComplete
    )
    if (-not $script:ActiveProgressActivities.ContainsKey($Id)) { return }
    $activity = $script:ActiveProgressActivities[$Id]
    $progress = @{ Id = $Id; Activity = $activity; Status = $Status }
    if ($null -ne $PercentComplete) { $progress.PercentComplete = $PercentComplete }
    if ($script:LauncherInteractive) { Write-Progress @progress }
}

function Complete-LauncherProgress([int]$Id) {
    if ($script:ActiveProgressActivities.ContainsKey($Id)) {
        $activity = $script:ActiveProgressActivities[$Id]
        try {
            if ($script:LauncherInteractive) {
                try { Write-Progress -Id $Id -Activity $activity -Completed } catch { }
            }
        }
        finally {
            [void]$script:ActiveProgressActivities.Remove($Id)
        }
    }
}

function Clear-LauncherProgress {
    foreach ($id in @($script:ActiveProgressActivities.Keys)) {
        Complete-LauncherProgress -Id $id
    }
}

function Invoke-TrackedLauncherAction {
    param(
        [Parameter(Mandatory)][string]$Name,
        [Parameter(Mandatory)][scriptblock]$Action
    )
    Write-Status RUN "Starting $Name"
    try {
        & $Action
        Write-Status SUCCESS "$Name completed"
    }
    catch {
        if ($_.Exception -is [System.OperationCanceledException]) {
            Write-Status INFO "$Name cancelled: $($_.Exception.Message)"
        }
        else {
            Write-Status FATAL "$Name failed: $($_.Exception.Message)"
        }
        throw
    }
    finally {
        Clear-LauncherProgress
    }
}

# -----------------------------------------------------------------------------
# ENVIRONMENT AND CACHE CONFIGURATION
# -----------------------------------------------------------------------------
function Import-EnvironmentFile {
    $environmentSourcePath = $DotEnvPath
    if (-not (Test-Path -LiteralPath $environmentSourcePath)) {
        $environmentSourcePath = $DotEnvExamplePath
    }
    if (-not (Test-Path -LiteralPath $environmentSourcePath)) {
        throw "Missing environment file and template: $DotEnvPath"
    }

    $defaults = [ordered]@{
        FASTAPI_HOST = '127.0.0.1'
        FASTAPI_PORT = '8000'
        UI_HOST = '127.0.0.1'
        UI_PORT = '8001'
        RELOAD = 'false'
        BACKEND_LOGS_VISIBLE = 'true'
    }
    foreach ($entry in $defaults.GetEnumerator()) {
        [Environment]::SetEnvironmentVariable($entry.Key, $entry.Value, 'Process')
    }

    foreach ($rawLine in Get-Content -LiteralPath $environmentSourcePath) {
        $line = $rawLine.Trim()
        if (-not $line -or $line.StartsWith('#') -or $line.StartsWith(';') -or -not $line.Contains('=')) {
            continue
        }

        $parts = $line.Split('=', 2)
        $key = $parts[0].Trim()
        $value = $parts[1].Trim()
        if (-not $key) {
            continue
        }
        if (($value.StartsWith('"') -and $value.EndsWith('"')) -or
            ($value.StartsWith("'") -and $value.EndsWith("'"))) {
            $value = $value.Substring(1, $value.Length - 2)
        }
        [Environment]::SetEnvironmentVariable($key, $value, 'Process')
    }

    if (-not [string]::IsNullOrWhiteSpace($script:ProcessAegisDataDirOverride)) {
        [Environment]::SetEnvironmentVariable('AEGIS_DATA_DIR', $script:ProcessAegisDataDirOverride, 'Process')
    }
}

function Set-LauncherEnvironment {
    foreach ($cachePath in $CacheDirectories) {
        New-Item -ItemType Directory -Path $cachePath -Force -ErrorAction Stop | Out-Null
        if (-not (Test-Path -LiteralPath $cachePath -PathType Container)) {
            throw "Canonical cache directory could not be created: $cachePath"
        }
    }
    $env:AEGIS_CACHE_ROOT = $RuntimeCacheDir
    $env:UV_CACHE_DIR = $UvCacheDir
    $env:UV_PROJECT_ENVIRONMENT = $VenvDir
    $env:UV_LINK_MODE = 'copy'
    $env:NPM_CONFIG_CACHE = $NpmCacheDir
    $env:PIP_CACHE_DIR = $PipCacheDir
    $env:PLAYWRIGHT_BROWSERS_PATH = $PlaywrightBrowsersDir
    $env:PYTHONPYCACHEPREFIX = $PythonBytecodeCacheDir
    $env:RUFF_CACHE_DIR = $RuffCacheDir
    $env:COVERAGE_FILE = Join-Path $CoverageDir '.coverage'
    $env:PYTEST_ADDOPTS = '--basetemp="' + $PytestTempDir + '"'
    Remove-Item Env:\PYTHONHOME -ErrorAction SilentlyContinue
    Remove-Item Env:\PYTHONPATH -ErrorAction SilentlyContinue
    Remove-Item Env:\PYTHONNOUSERSITE -ErrorAction SilentlyContinue
    $env:PATH = "$NodeDir;$($env:PATH)"
}

# -----------------------------------------------------------------------------
# PORTABLE RUNTIMES AND DEPENDENCIES
# -----------------------------------------------------------------------------
function Ensure-NodeRuntime {
    New-Item -ItemType Directory -Path $RuntimesDir, $NodeDir -Force | Out-Null

    Write-Status STEP 'Installing Node.js (portable)'
    if (Test-Path -LiteralPath $NodeExe) {
        $installedNodeVersion = ([string](& $NodeExe --version 2>$null)).Trim()
        if ($installedNodeVersion -ne "v$NodeVersion") {
            # A stale runtime would keep failing the dependency state and reinstall on every launch.
            Write-Status INFO "Replacing portable Node.js $installedNodeVersion with v$NodeVersion"
            [void](Remove-LauncherPath -Path $NodeDir -AllowedRoot $RuntimesDir -KeepRoot -Activity 'AEGIS: replace Node.js runtime' -Strict)
        }
    }
    if (-not (Test-Path -LiteralPath $NodeExe)) {
        Write-Status INFO "Downloading $NodeArchiveUri"
        Invoke-DownloadAndExtract -Uri $NodeArchiveUri -ArchivePath (Join-Path $NodeDir $NodeArchiveName) -DestinationPath $NodeDir
    }
    $nestedNodeDir = Join-Path $NodeDir "node-v$NodeVersion-win-x64"
    if (Test-Path -LiteralPath (Join-Path $nestedNodeDir 'node.exe')) {
        Get-ChildItem -LiteralPath $nestedNodeDir -Force | Move-Item -Destination $NodeDir -Force
        [void](Remove-LauncherPath -Path $nestedNodeDir -AllowedRoot $NodeDir -Activity 'AEGIS: flatten Node.js runtime' -Strict)
    }
    if (-not (Test-Path -LiteralPath $NodeExe) -or -not (Test-Path -LiteralPath $NpmCmd)) {
        throw "The portable Node.js runtime is incomplete at $NodeDir."
    }
    $nodeVersionOutput = & $NodeExe --version
    if ($LASTEXITCODE -ne 0) {
        throw "Unable to execute Node.js at $NodeExe."
    }
    Write-Status OK "Node.js ready: $nodeVersionOutput"
}

function Ensure-PortableRuntimes {
    New-Item -ItemType Directory -Path $RuntimesDir, $PythonDir, $UvDir -Force | Out-Null

    Write-Status STEP 'Setting up Python (embeddable) locally'
    $pythonExists = Test-Path -LiteralPath $PythonExe
    $pythonNeedsUpdate = $false
    $currentPythonVersion = $null
    if ($pythonExists) {
        try {
            $currentPythonVersion = (Get-PythonRuntimeVersion -PythonExecutable $PythonExe).Trim()
            $pythonNeedsUpdate = $currentPythonVersion -ne $PythonVersion
        }
        catch {
            $pythonNeedsUpdate = $true
        }
    }
    if (-not $pythonExists -or $pythonNeedsUpdate) {
        $pythonAction = if ($pythonExists) { "Updating portable Python from $currentPythonVersion to $PythonVersion" } else { "Downloading portable Python $PythonVersion" }
        Write-Status INFO "$pythonAction from $PythonArchiveUri"
        Invoke-DownloadAndExtract -Uri $PythonArchiveUri -ArchivePath (Join-Path $PythonDir $PythonArchiveName) -DestinationPath $PythonDir
    }
    Enable-EmbeddedPythonSitePackages -Path $PythonPth
    Write-Status OK "Python ready: $(Get-PythonRuntimeVersion -PythonExecutable $PythonExe)"

    Write-Status STEP 'Installing uv (portable)'
    if (-not (Test-Path -LiteralPath $UvExe)) {
        $uvUri = if ($env:PROCESSOR_ARCHITECTURE -eq 'ARM64') { $UvArm64Uri } else { $UvAmd64Uri }
        Write-Status INFO "Downloading $uvUri"
        Invoke-DownloadAndExtract -Uri $uvUri -ArchivePath (Join-Path $UvDir 'uv.zip') -DestinationPath $UvDir
        $foundUv = Find-UvExecutable -SearchPath $UvDir
        if (-not $foundUv) {
            throw 'uv.exe was not found after extraction.'
        }
        if ([IO.Path]::GetFullPath($foundUv) -ne [IO.Path]::GetFullPath($UvExe)) {
            Copy-Item -LiteralPath $foundUv -Destination $UvExe -Force
        }
    }
    $uvVersion = & $UvExe --version
    if ($LASTEXITCODE -ne 0) {
        throw "Unable to execute uv at $UvExe."
    }
    Write-Status OK ($uvVersion -join ' ')

    Ensure-NodeRuntime
}

function Ensure-VirtualEnvironment {
    $venvPython = Join-Path $VenvDir 'Scripts\python.exe'
    if (Test-PythonRuntimeVersion -PythonExecutable $venvPython) {
        return
    }

    $currentVenvVersion = $null
    if (Test-Path -LiteralPath $venvPython) {
        try { $currentVenvVersion = (Get-PythonRuntimeVersion -PythonExecutable $venvPython).Trim() } catch { }
    }
    $versionDescription = if ($currentVenvVersion) { "from $currentVenvVersion to $PythonVersion" } else { "for Python $PythonVersion" }
    Write-Status INFO "Recreating backend virtual environment $versionDescription"
    & $UvExe venv --python $PythonExe --clear --prompt aegis $VenvDir
    if ($LASTEXITCODE -ne 0) {
        throw "Unable to recreate the backend virtual environment at $VenvDir. Stop running application processes and retry."
    }
}

function Build-Frontend {
    if (-not (Test-Path -LiteralPath (Join-Path $ClientDir 'package.json'))) {
        throw "Frontend package manifest was not found at $ClientDir."
    }

    Write-Status STEP 'Building frontend'
    Push-Location $ClientDir
    try {
        & $NpmCmd run build
        if ($LASTEXITCODE -ne 0) {
            throw "Frontend build failed with exit code $LASTEXITCODE."
        }
    }
    finally {
        Pop-Location
    }
}

function Sync-Dependencies {
    param(
        [bool]$BuildFrontend = $false,
        [ValidateSet('Standard', 'Development')]
        [string]$InstallationType = 'Standard',
        [switch]$SkipBackend,
        [switch]$SkipFrontend
    )

    if (-not $SkipBackend) {
        Write-Status STEP 'Installing Python dependencies with uv'
        Ensure-VirtualEnvironment
        $uvArguments = @('sync', '--locked', '--python', $PythonExe, '--no-install-project')
        if ($InstallationType -eq 'Development') {
            $uvArguments += '--all-extras'
        }
        Push-Location $ServerDir
        try {
            & $UvExe @uvArguments
            if ($LASTEXITCODE -ne 0) {
                throw "uv sync failed with exit code $LASTEXITCODE."
            }
        }
        finally {
            Pop-Location
        }
    }

    if (-not $SkipFrontend) {
        Sync-FrontendDependencies
    }

    if ($BuildFrontend) {
        Build-Frontend
    }
}

function Sync-FrontendDependencies {
    Write-Status STEP 'Installing frontend dependencies'
    Invoke-FrontendStateCommand -Command 'invalidate-dependencies'
    Push-Location $ClientDir
    try {
        if (Test-Path -LiteralPath (Join-Path $ClientDir 'package-lock.json')) {
            & $NpmCmd ci
        }
        else {
            & $NpmCmd install
        }
        if ($LASTEXITCODE -ne 0) {
            throw "npm dependency installation failed with exit code $LASTEXITCODE."
        }
        Invoke-FrontendStateCommand -Command 'record-dependencies'
    }
    finally {
        Pop-Location
    }
}

# -----------------------------------------------------------------------------
# APPLICATION ACTIONS
# -----------------------------------------------------------------------------
function Invoke-RebuildFrontend {
    Import-EnvironmentFile
    Set-LauncherEnvironment
    Ensure-NodeRuntime
    if (-not (Test-FrontendDependenciesReady)) {
        Sync-FrontendDependencies
    }
    Build-Frontend
    Write-Status SUCCESS 'Frontend rebuilt successfully.'
}

function Invoke-FrontendStateCommand {
    param(
        [Parameter(Mandatory)][string]$Command,
        [switch]$ExpectState
    )
    if (-not (Test-Path -LiteralPath $NodeExe) -or
        -not (Test-Path -LiteralPath $FrontendStateScript)) {
        throw 'Node.js or the frontend state evaluator is missing.'
    }
    $output = @(& $NodeExe $FrontendStateScript $Command 2>&1)
    $exitCode = $LASTEXITCODE
    if (-not $ExpectState) {
        if ($exitCode -ne 0) {
            throw "Frontend state command '$Command' failed with exit code ${exitCode}: $($output -join [Environment]::NewLine)"
        }
        return
    }
    $status = if ($output.Count -gt 0) { [string]$output[-1] } else { '' }
    $status = $status.Trim()
    $expectedExitCode = switch ($status) {
        'Current' { 0 }
        'Missing' { 2 }
        'Stale' { 3 }
        default { -1 }
    }
    if ($expectedExitCode -lt 0 -or $exitCode -ne $expectedExitCode) {
        throw "Frontend state evaluator '$Command' failed with exit code ${exitCode}: $($output -join [Environment]::NewLine)"
    }
    return $status
}

function Get-FrontendDependencyState {
    return Invoke-FrontendStateCommand -Command 'dependency-state' -ExpectState
}

function Get-FrontendBuildState {
    return Invoke-FrontendStateCommand -Command 'build-state' -ExpectState
}

function Ensure-FrontendBuildCurrent {
    param([switch]$Force)

    if ($Force) {
        Write-Status STEP 'Frontend rebuild requested; rebuilding.'
        Build-Frontend
        return
    }
    $state = Get-FrontendBuildState
    switch ($state) {
        'Current' {
            Write-Status OK 'Frontend production build is current; skipped rebuild.'
        }
        { $_ -in @('Missing', 'Stale') } {
            Write-Status STEP "Frontend production build is $($state.ToLowerInvariant()); rebuilding."
            Build-Frontend
        }
        default { throw "Unsupported frontend build state '$state'." }
    }
}

function Test-FrontendDependenciesReady {
    $frontendModules = Join-Path $ClientDir 'node_modules'
    foreach ($path in @(
            $NodeExe,
            $NpmCmd,
            (Join-Path $ClientDir 'package.json'),
            (Join-Path $ClientDir 'package-lock.json'),
            (Join-Path $frontendModules '.package-lock.json'),
            (Join-Path $frontendModules '.aegis-dependency-state.json'),
            (Join-Path $frontendModules '@angular/cli/bin/ng.js'))) {
        if (-not (Test-Path -LiteralPath $path)) { return $false }
    }
    return (Get-FrontendDependencyState) -eq 'Current'
}

function Test-BackendDependenciesReady {
    $backendEntrypoint = Join-Path $ServerDir 'app.py'
    $venvPython = Join-Path $VenvDir 'Scripts\python.exe'

    if (-not (Test-Path -LiteralPath $UvExe) -or
        -not (Test-Path -LiteralPath $venvPython) -or
        -not (Test-Path -LiteralPath $backendEntrypoint)) {
        return $false
    }

    $pythonCheck = "import sys; import alembic, fastapi, filelock, uvicorn; assert tuple(sys.version_info[:3]) == ($($PythonVersion.Replace('.', ', ')))"
    & $venvPython -c $pythonCheck *> $null
    if ($LASTEXITCODE -ne 0) { return $false }

    # Keep launch fast and read-only when the locked production dependencies are present.
    & $UvExe sync --project $ServerDir --check --locked --no-install-project --inexact --offline --no-python-downloads --no-progress *> $null
    return ($LASTEXITCODE -eq 0)
}

function Get-PortListenerPids {
    param([Parameter(Mandatory)][int]$Port)

    $pattern = "^\s*TCP\s+\S+:$Port\s+\S+\s+LISTENING\s+(\d+)\s*$"
    @(netstat.exe -ano -p TCP 2>$null) | ForEach-Object {
        if ($_ -match $pattern) {
            [int]$Matches[1]
        }
    } | Sort-Object -Unique
}

function Stop-PortListeners {
    param([Parameter(Mandatory)][int]$Port)

    foreach ($processId in @(Get-PortListenerPids -Port $Port)) {
        Write-Status INFO "Releasing port $Port from PID $processId."
        & taskkill.exe /PID $processId /T /F | Out-Null
    }

    $deadline = [DateTime]::UtcNow.AddSeconds(20)
    while (@(Get-PortListenerPids -Port $Port).Count -gt 0 -and [DateTime]::UtcNow -lt $deadline) {
        Start-Sleep -Seconds 1
    }
    if (@(Get-PortListenerPids -Port $Port).Count -gt 0) {
        throw "Port $Port is still occupied after 20 seconds."
    }
}

function Get-ConfiguredApplicationPorts {
    $configuredPorts = [ordered]@{}
    $rawValue = [Environment]::GetEnvironmentVariable('FASTAPI_PORT', 'Process')
    $port = 0
    if (-not [int]::TryParse($rawValue, [ref]$port) -or $port -lt 1 -or $port -gt 65535) {
        throw "FASTAPI_PORT must be a TCP port from 1 through 65535; received '$rawValue'."
    }
    return [int[]]@($port)
}

function Get-PortConflicts {
    param([Parameter(Mandatory)][int[]]$Ports)

    $byProcessId = [Collections.Generic.Dictionary[int, object]]::new()
    foreach ($port in @($Ports | Sort-Object -Unique)) {
        foreach ($processId in @(Get-PortListenerPids -Port $port)) {
            if ($byProcessId.ContainsKey($processId)) {
                $entry = $byProcessId[$processId]
                if (-not $entry.Ports.Contains($port)) { [void]$entry.Ports.Add($port) }
                continue
            }
            $processName = 'unavailable'
            $startTimeUtcTicks = $null
            try {
                $process = Get-Process -Id $processId -ErrorAction Stop
                $processName = $process.ProcessName
                try { $startTimeUtcTicks = $process.StartTime.ToUniversalTime().Ticks } catch { }
            }
            catch { }
            $occupiedPorts = [Collections.Generic.List[int]]::new()
            [void]$occupiedPorts.Add($port)
            $byProcessId[$processId] = [pscustomobject]@{
                ProcessId = [int]$processId
                ProcessName = $processName
                StartTimeUtcTicks = $startTimeUtcTicks
                Ports = $occupiedPorts
            }
        }
    }
    return @(
        $byProcessId.Values |
            Sort-Object ProcessId |
            ForEach-Object {
                [pscustomobject]@{
                    ProcessId = $_.ProcessId
                    ProcessName = $_.ProcessName
                    StartTimeUtcTicks = $_.StartTimeUtcTicks
                    Ports = @($_.Ports | Sort-Object -Unique)
                }
            }
    )
}

function Get-PortConflictSignature {
    param([object[]]$Conflicts)

    return (@(
        $Conflicts |
            Sort-Object ProcessId |
            ForEach-Object {
                $ports = @($_.Ports | Sort-Object -Unique) -join ','
                "$($_.ProcessId)|$($_.ProcessName)|$($_.StartTimeUtcTicks)|$ports"
            }
    ) -join ';')
}

function Write-PortConflicts {
    param([Parameter(Mandatory)][object[]]$Conflicts)

    Write-Status WARN 'The configured AEGIS ports are already occupied:'
    foreach ($conflict in $Conflicts) {
        $ports = @($conflict.Ports | Sort-Object -Unique) -join ', '
        Write-Host "  PID $($conflict.ProcessId) ($($conflict.ProcessName)) — port(s) $ports"
    }
}

function Confirm-PortConflictTermination {
    param([Parameter(Mandatory)][object[]]$Conflicts)

    Write-PortConflicts -Conflicts $Conflicts
    $unresolvedOwners = @(
        $Conflicts | Where-Object {
            [string]::IsNullOrWhiteSpace([string]$_.ProcessName) -or
                $_.ProcessName -eq 'unavailable' -or
                $null -eq $_.StartTimeUtcTicks
        }
    )
    if ($unresolvedOwners.Count -gt 0) {
        $details = @(
            $unresolvedOwners | ForEach-Object {
                "PID $($_.ProcessId) ($($_.ProcessName)), port(s) $(@($_.Ports) -join ', ')"
            }
        ) -join '; '
        throw "Unable to resolve the identity of configured port owner(s); no existing process was terminated: $details."
    }
    if (-not $script:LauncherInteractive) {
        $details = @(
            $Conflicts | ForEach-Object {
                "PID $($_.ProcessId) ($($_.ProcessName)), port(s) $(@($_.Ports) -join ', ')"
            }
        ) -join '; '
        throw "Launch is non-interactive and a configured port is occupied; no existing process was terminated: $details."
    }
    $answer = (Read-Host '  Terminate these process trees and continue? [y/N]').Trim()
    return $answer.ToLowerInvariant() -in @('y', 'yes')
}

function Resolve-LaunchPortConflicts {
    param([Parameter(Mandatory)][int[]]$Ports)

    $conflicts = @(Get-PortConflicts -Ports $Ports)
    while ($conflicts.Count -gt 0) {
        if (-not (Confirm-PortConflictTermination -Conflicts $conflicts)) {
            throw [System.OperationCanceledException]::new(
                'Launch cancelled. No existing processes were terminated.'
            )
        }

        $currentConflicts = @(Get-PortConflicts -Ports $Ports)
        if ((Get-PortConflictSignature $currentConflicts) -ne (Get-PortConflictSignature $conflicts)) {
            $conflicts = $currentConflicts
            continue
        }
        if ($currentConflicts.Count -eq 0) { return }

        $authorizedByPid = @{}
        foreach ($conflict in $currentConflicts) {
            $authorizedByPid[[int]$conflict.ProcessId] = $conflict
        }
        $terminated = [Collections.Generic.HashSet[int]]::new()
        $taskkillFailures = [Collections.Generic.List[string]]::new()
        $ownershipChanged = $false
        foreach ($conflict in $currentConflicts) {
            $processId = [int]$conflict.ProcessId
            if (-not $terminated.Add($processId)) { continue }

            $latestForPid = @(
                Get-PortConflicts -Ports $Ports |
                    Where-Object { $_.ProcessId -eq $processId }
            ) | Select-Object -First 1
            if ($null -eq $latestForPid) { continue }
            if ((Get-PortConflictSignature @($latestForPid)) -ne
                (Get-PortConflictSignature @($authorizedByPid[$processId]))) {
                $ownershipChanged = $true
                break
            }

            Write-Status INFO "Terminating confirmed PID $processId on port(s) $(@($conflict.Ports) -join ', ')."
            $nativeOutput = @(& taskkill.exe /PID $processId /T /F 2>&1)
            $nativeExitCode = $LASTEXITCODE
            if ($nativeExitCode -ne 0) {
                [void]$taskkillFailures.Add("PID ${processId}: exit code ${nativeExitCode}; $($nativeOutput -join ' ')")
            }
        }
        if ($ownershipChanged) {
            $conflicts = @(Get-PortConflicts -Ports $Ports)
            continue
        }

        $deadline = [DateTime]::UtcNow.AddSeconds(20)
        $remaining = @(Get-PortConflicts -Ports $Ports)
        while ($remaining.Count -gt 0 -and [DateTime]::UtcNow -lt $deadline) {
            Start-Sleep -Seconds 1
            $remaining = @(Get-PortConflicts -Ports $Ports)
        }
        if ($remaining.Count -gt 0) {
            $newOwners = @(
                $remaining | Where-Object {
                    $ownerId = [int]$_.ProcessId
                    -not $authorizedByPid.ContainsKey($ownerId) -or
                        (Get-PortConflictSignature @($_)) -ne
                        (Get-PortConflictSignature @($authorizedByPid[$ownerId]))
                }
            )
            if ($newOwners.Count -gt 0) {
                if ($taskkillFailures.Count -gt 0) {
                    Write-Status WARN ('A termination command failed before ownership changed: ' + ($taskkillFailures -join '; '))
                }
                $conflicts = $remaining
                continue
            }
            $identity = @(
                $remaining | ForEach-Object {
                    "PID $($_.ProcessId) ($($_.ProcessName)), port(s) $(@($_.Ports) -join ', ')"
                }
            ) -join '; '
            $failureText = if ($taskkillFailures.Count -gt 0) {
                ' Termination errors: ' + ($taskkillFailures -join '; ')
            } else { '' }
            throw "Configured ports remain occupied after 20 seconds: $identity.$failureText"
        }
        if ($taskkillFailures.Count -gt 0) {
            Write-Status WARN ('A termination command failed, but the configured ports are now free: ' + ($taskkillFailures -join '; '))
        }
        return
    }
}

function Stop-StartedProcessTree {
    param([System.Diagnostics.Process[]]$Processes)

    foreach ($process in $Processes) {
        if ($null -eq $process) { continue }
        try {
            $process.Refresh()
            if ($process.HasExited) { continue }
            $output = @(& taskkill.exe /PID $process.Id /T /F 2>&1)
            if ($LASTEXITCODE -ne 0) {
                $process.Refresh()
                if (-not $process.HasExited) {
                    Write-Status WARN "Could not stop launch-owned process tree $($process.Id): $($output -join ' ')"
                }
            }
        }
        catch {
            Write-Status WARN "Could not inspect or stop launch-owned process $($process.Id): $($_.Exception.Message)"
        }
    }
}

function Get-BrowserHost {
    param([Parameter(Mandatory)][string]$HostName)
    if ($HostName -in @('0.0.0.0', '::')) {
        return '127.0.0.1'
    }
    return $HostName
}

function Invoke-LaunchApplication {
    $launchStopwatch = [Diagnostics.Stopwatch]::StartNew()
    $environmentStarted = $launchStopwatch.ElapsedMilliseconds
    try {
        Import-EnvironmentFile
        Set-LauncherEnvironment
        $applicationPorts = Get-ConfiguredApplicationPorts
    }
    finally {
        Write-LaunchTiming -Phase 'Environment and launch configuration' -ElapsedMilliseconds ($launchStopwatch.ElapsedMilliseconds - $environmentStarted)
    }

    $portPreflightStarted = $launchStopwatch.ElapsedMilliseconds
    try {
        Resolve-LaunchPortConflicts -Ports $applicationPorts
    }
    finally {
        Write-LaunchTiming -Phase 'Port checks' -ElapsedMilliseconds ($launchStopwatch.ElapsedMilliseconds - $portPreflightStarted)
    }

    $dependencySetupStarted = $launchStopwatch.ElapsedMilliseconds
    try {
        # Repair only the side that is stale: a lockfile change must not trigger uv sync, and vice versa.
        $backendReady = Test-BackendDependenciesReady
        $frontendReady = Test-FrontendDependenciesReady
        if (-not ($backendReady -and $frontendReady)) {
            $staleSides = @(@{ Backend = $backendReady; Frontend = $frontendReady }.GetEnumerator() |
                Where-Object { -not $_.Value } | ForEach-Object { $_.Key.ToLowerInvariant() } | Sort-Object)
            Write-Status STEP "Required $($staleSides -join ' and ') dependencies are missing or stale; installing them."
            Ensure-PortableRuntimes
            Sync-Dependencies -BuildFrontend $false -InstallationType 'Standard' -SkipBackend:$backendReady -SkipFrontend:$frontendReady
        }
        else {
            Write-Status OK 'Application environments and frontend dependencies are ready; skipped dependency installation.'
        }
    }
    finally {
        Write-LaunchTiming -Phase 'Dependency check and setup' -ElapsedMilliseconds ($launchStopwatch.ElapsedMilliseconds - $dependencySetupStarted)
    }

    $frontendBuildStarted = $launchStopwatch.ElapsedMilliseconds
    try {
        Ensure-FrontendBuildCurrent -Force:$RebuildFrontend
    }
    finally {
        Write-LaunchTiming -Phase 'Frontend production build check' -ElapsedMilliseconds ($launchStopwatch.ElapsedMilliseconds - $frontendBuildStarted)
    }

    $fastApiPort = [int]$env:FASTAPI_PORT
    $browserBackendHost = Get-BrowserHost -HostName $env:FASTAPI_HOST
    $appUri = "http://${browserBackendHost}:$fastApiPort/"
    $backendHealthUri = "${appUri}api/health"

    $finalPortCheckStarted = $launchStopwatch.ElapsedMilliseconds
    try {
        Resolve-LaunchPortConflicts -Ports $applicationPorts
    }
    finally {
        Write-LaunchTiming -Phase 'Final port check' -ElapsedMilliseconds ($launchStopwatch.ElapsedMilliseconds - $finalPortCheckStarted)
    }

    $backendPreparationStarted = $launchStopwatch.ElapsedMilliseconds
    try {
        $venvPython = Join-Path $VenvDir 'Scripts\python.exe'
        if (-not (Test-Path -LiteralPath $venvPython)) {
            throw "Virtual-environment Python was not found at $venvPython."
        }

        $backendModule = 'server.app:app'
        $backendWorkingDirectory = $AppDir
        $env:PYTHONPATH = $AppDir

        $backendArguments = @('-m', 'uvicorn', $backendModule, '--host', $env:FASTAPI_HOST, '--port', "$fastApiPort", '--log-level', 'info', '--ws-max-size', '65536', '--ws-ping-interval', '15', '--ws-ping-timeout', '10')
        if ($env:RELOAD -ieq 'true') {
            $backendArguments += '--reload'
        }
    }
    finally {
        Write-LaunchTiming -Phase 'Backend launch preparation' -ElapsedMilliseconds ($launchStopwatch.ElapsedMilliseconds - $backendPreparationStarted)
    }

    # The backend serves the built SPA and the API from one origin; this launcher
    # owns its lifecycle until Ctrl+C or backend exit.
    $backendProcess = $null
    $started = $false
    try {
        $backendProcessStartStarted = $launchStopwatch.ElapsedMilliseconds
        try {
            Write-Status RUN "Launching backend ($backendModule)"
            if ($env:BACKEND_LOGS_VISIBLE -ieq 'true') {
                # Sharing the launcher console lets Ctrl+C reach uvicorn for a graceful shutdown,
                # with or without output redirection.
                $backendProcess = Start-Process -FilePath $venvPython -ArgumentList $backendArguments -WorkingDirectory $backendWorkingDirectory -NoNewWindow -PassThru
            }
            else {
                New-Item -ItemType Directory -Path $LogsDir -Force | Out-Null
                $stdoutLog = Join-Path $LogsDir 'backend-console.log'
                $stderrLog = Join-Path $LogsDir 'backend-console.err.log'
                $backendProcess = Start-Process -FilePath $venvPython -ArgumentList $backendArguments -WorkingDirectory $backendWorkingDirectory -NoNewWindow -RedirectStandardOutput $stdoutLog -RedirectStandardError $stderrLog -PassThru
                Write-Status INFO "Backend output is written to $stdoutLog and $stderrLog."
            }
        }
        finally {
            Write-LaunchTiming -Phase 'Backend process start' -ElapsedMilliseconds ($launchStopwatch.ElapsedMilliseconds - $backendProcessStartStarted)
        }

        $backendReadinessStarted = $launchStopwatch.ElapsedMilliseconds
        try {
            Write-Status WAIT "Waiting for backend readiness at $backendHealthUri"
            if (-not (Wait-HttpHealth -Uri $backendHealthUri -Process $backendProcess -TimeoutSeconds 60 -IntervalSeconds 1)) {
                throw "Backend did not become ready within 60 seconds at $backendHealthUri."
            }
            Write-Status OK 'Backend health check passed.'
        }
        finally {
            Write-LaunchTiming -Phase 'Backend health readiness' -ElapsedMilliseconds ($launchStopwatch.ElapsedMilliseconds - $backendReadinessStarted)
        }

        $frontendReadinessStarted = $launchStopwatch.ElapsedMilliseconds
        try {
            if (-not (Wait-HttpHealth -Uri $appUri -Process $backendProcess -TimeoutSeconds 15 -IntervalSeconds 1)) {
                throw "The backend did not serve the built frontend at $appUri."
            }
            $started = $true
        }
        finally {
            Write-LaunchTiming -Phase 'Frontend readiness' -ElapsedMilliseconds ($launchStopwatch.ElapsedMilliseconds - $frontendReadinessStarted)
        }
        $launchStopwatch.Stop()
        Write-LaunchTiming -Phase 'Total time to application readiness' -ElapsedMilliseconds $launchStopwatch.ElapsedMilliseconds

        try {
            Start-Process -FilePath $appUri -ErrorAction Stop | Out-Null
        }
        catch {
            Write-Status WARN "The browser could not be opened automatically. Open $appUri manually."
        }
        Clear-LauncherProgress
        Write-Host ''
        Write-Status SUCCESS "AEGIS is running at $appUri (backend PID $($backendProcess.Id))."
        Write-Host '  Press Ctrl+C to stop.'
        while (-not $backendProcess.HasExited) {
            Start-Sleep -Milliseconds 500
            $backendProcess.Refresh()
        }
        $backendProcess.WaitForExit()
        if ($backendProcess.ExitCode -ne 0) {
            throw "Backend exited unexpectedly with code $($backendProcess.ExitCode)."
        }
        Write-Status INFO 'Backend stopped.'
    }
    finally {
        if ($started -and $null -ne $backendProcess -and -not $backendProcess.HasExited) {
            Write-Status INFO 'Stopping AEGIS; waiting for the backend to shut down.'
            if (-not $backendProcess.WaitForExit(10000)) {
                Write-Status WARN 'Backend did not exit within 10 seconds; terminating its process tree.'
            }
        }
        Stop-StartedProcessTree -Processes @($backendProcess)
    }
}

function Invoke-InstallOrUpdate {
    Import-EnvironmentFile
    Set-LauncherEnvironment
    Ensure-PortableRuntimes
    Write-Status OK 'Portable runtimes ready.'
    $installationType = Read-InstallationType
    Sync-Dependencies -BuildFrontend $true -InstallationType $installationType
    if (Test-Path -LiteralPath $UvCacheDir) {
        [void](Remove-PathBestEffort -Path $UvCacheDir -AllowedRoot $RuntimeCacheDir)
    }
    Write-Status SUCCESS 'Dependencies installed, frontend built, and uv cache pruning attempted.'
}

function Read-InstallationType {
    Clear-LauncherProgress
    Write-Host '  [1] Development - include Ruff, Pyright, and pytest'
    Write-Host '  [2] Standard    - install runtime dependencies only'
    $selection = (Read-Host '  Select installation profile [1-2]').Trim()
    switch ($selection) {
        '1' { return 'Development' }
        '2' { return 'Standard' }
        default { throw 'Invalid installation profile. Enter 1 for Development or 2 for Standard.' }
    }
}

function Invoke-InitializeDatabase {
    Import-EnvironmentFile
    Set-LauncherEnvironment
    Ensure-PortableRuntimes
    if (-not (Test-Path -LiteralPath $InitializeDatabaseScript)) {
        throw "Missing database initialization script: $InitializeDatabaseScript"
    }

    Push-Location $AppDir
    try {
        & $UvExe run --project server --python $PythonExe python -m scripts.initialize_database
        if ($LASTEXITCODE -ne 0) {
            throw "Database initialization failed with exit code $LASTEXITCODE."
        }
    }
    finally {
        Pop-Location
    }
    Write-Status SUCCESS 'Database initialization completed.'
}

# -----------------------------------------------------------------------------
# SOURCE CONTROL ACTIONS
# -----------------------------------------------------------------------------
function Get-GitExecutable {
    $gitCommand = Get-Command git.exe -CommandType Application -ErrorAction SilentlyContinue |
        Select-Object -First 1
    if (-not $gitCommand) {
        throw 'Git was not found on PATH. Install Git before using source-control options.'
    }
    return $gitCommand.Path
}

function Invoke-GitCommand {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)]
        [string[]]$Arguments
    )

    $gitExecutable = Get-GitExecutable
    $display = "git $($Arguments -join ' ')"
    Write-Status RUN $display
    $output = @(& $gitExecutable -C $RootDir @Arguments)
    $exitCode = if ($null -eq $LASTEXITCODE) { 0 } else { [int]$LASTEXITCODE }
    if ($exitCode -ne 0) {
        throw "Git command failed: $display (exit code $exitCode)."
    }
    Write-Status OK "Completed $display"
    return $output
}

function Invoke-ApplicationUpdate {
    $statusLines = @(Invoke-GitCommand -Arguments @('status', '--porcelain'))
    if ($statusLines.Count -gt 0) {
        throw 'The working tree contains local changes. Commit or stash them before updating from main.'
    }

    $currentBranch = (@(Invoke-GitCommand -Arguments @('branch', '--show-current')) -join [Environment]::NewLine).Trim()
    if (-not $currentBranch) {
        throw 'The repository is in a detached HEAD state. Switch to a local branch before updating.'
    }

    if ($currentBranch -ne 'main') {
        throw "Update requires the main branch to be checked out; current branch is '$currentBranch'. No files were changed."
    }

    Write-Status RUN 'Updating the application from origin/main with git pull.'
    Invoke-GitCommand -Arguments @('pull', '--ff-only', 'origin', 'main') |
        ForEach-Object { Write-Host "  $_" }
    Write-Status SUCCESS 'Application update from origin/main completed.'
}

function Invoke-CheckForUpdates {
    $localMainCommit = ((Invoke-GitCommand -Arguments @('rev-parse', 'main')) | Select-Object -First 1).Trim()
    if (-not $localMainCommit) {
        throw 'The local main branch could not be resolved.'
    }

    Write-Status RUN 'Checking origin/main for a newer application version (read-only).'
    $gitExecutable = Get-GitExecutable
    $remoteLines = @(& $gitExecutable -C $RootDir ls-remote origin refs/heads/main)
    if ($LASTEXITCODE -ne 0) {
        throw 'Unable to check origin/main. Verify the Git remote and network connection.'
    }
    $remoteLine = $remoteLines | Select-Object -First 1
    $remoteCommit = if ($remoteLine) { ($remoteLine -split "`t", 2)[0].Trim() } else { '' }
    if (-not $remoteCommit) {
        throw 'The origin/main branch could not be resolved.'
    }

    if ($remoteCommit -eq $localMainCommit) {
        Write-Status SUCCESS 'The local main branch is up to date with origin/main.'
        return
    }

    Write-Status WARN 'A newer or different main branch revision is available on origin.'
    Write-Host "  Local main:  $localMainCommit" -ForegroundColor DarkGray
    Write-Host "  Origin main: $remoteCommit" -ForegroundColor DarkGray
    Write-Status INFO 'No files were downloaded or changed. Use Update application to apply the revision.'
}

# -----------------------------------------------------------------------------
# DATABASE, DATA, AND MAINTENANCE ACTIONS
# -----------------------------------------------------------------------------
function Confirm-DestructiveAction([string]$Description) {
    if (-not $script:LauncherInteractive) {
        throw "The destructive action '$Description' requires an interactive console; no files were changed."
    }
    Clear-LauncherProgress
    $confirmation = ([string](Read-Host "Continue to $($Description)? [y/N]")).Trim()
    if ($confirmation -notmatch '^(?i:y|yes)$') {
        Write-Status INFO 'Operation cancelled. No changes were made.'
        return $false
    }
    return $true
}

function Get-ConfiguredDataDirectory {
    $configuredDataDir = if ($null -eq $env:AEGIS_DATA_DIR) { '' } else { $env:AEGIS_DATA_DIR.Trim() }
    if (-not $configuredDataDir) {
        return $DefaultRuntimeDataDir
    }

    if ($configuredDataDir.StartsWith('~')) {
        $userProfileDir = [Environment]::GetFolderPath('UserProfile')
        $configuredDataDir = Join-Path $userProfileDir $configuredDataDir.TrimStart([char]'~', [char]'\', [char]'/')
    }
    if ([IO.Path]::IsPathRooted($configuredDataDir)) {
        return [IO.Path]::GetFullPath($configuredDataDir)
    }
    return [IO.Path]::GetFullPath((Join-Path $RootDir $configuredDataDir))
}

function Get-NormalizedPath {
    param([Parameter(Mandatory)][string]$Path)

    if ([string]::IsNullOrWhiteSpace($Path)) {
        throw 'Refusing to use an empty filesystem path.'
    }
    $fullPath = [IO.Path]::GetFullPath($Path)
    $pathRoot = [IO.Path]::GetPathRoot($fullPath)
    if ($fullPath.Equals($pathRoot, [StringComparison]::OrdinalIgnoreCase)) {
        return $pathRoot
    }
    return $fullPath.TrimEnd([char]'\', [char]'/')
}

function Test-PathWithin {
    param(
        [Parameter(Mandatory)][string]$Path,
        [Parameter(Mandatory)][string]$Root
    )

    $candidate = Get-NormalizedPath -Path $Path
    $boundary = Get-NormalizedPath -Path $Root
    return $candidate.Equals($boundary, [StringComparison]::OrdinalIgnoreCase) -or
        $candidate.StartsWith($boundary.TrimEnd('\') + '\', [StringComparison]::OrdinalIgnoreCase)
}

function Test-ValidatedCleanupTarget {
    param(
        [Parameter(Mandatory)][string]$Path,
        [Parameter(Mandatory)][string]$AllowedRoot
    )

    $candidate = Get-NormalizedPath -Path $Path
    $boundary = Get-NormalizedPath -Path $AllowedRoot
    $volumeRoot = [IO.Path]::GetPathRoot($candidate)
    if ($candidate.Equals($volumeRoot, [StringComparison]::OrdinalIgnoreCase) -or
        $candidate.Equals((Get-NormalizedPath -Path $RootDir), [StringComparison]::OrdinalIgnoreCase)) {
        throw "Refusing to remove a filesystem or repository root: $candidate"
    }
    if (-not (Test-PathWithin -Path $candidate -Root $boundary)) {
        throw "Refusing to remove a path outside its approved application location: $candidate"
    }

    $current = $candidate
    while ($current) {
        if (Test-Path -LiteralPath $current) {
            $item = Get-Item -LiteralPath $current -Force -ErrorAction Stop
            if (($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) {
                throw "Refusing to traverse or remove a symbolic link or junction: $current"
            }
        }
        if ($current.Equals($volumeRoot, [StringComparison]::OrdinalIgnoreCase)) { break }
        $current = [IO.Path]::GetDirectoryName($current)
    }
    return $candidate
}

function Test-SafeDataDirectory {
    param([Parameter(Mandatory)][string]$Path)

    $candidate = Get-NormalizedPath -Path $Path
    $root = Get-NormalizedPath -Path $RootDir
    $defaultRuntimeRoot = Get-NormalizedPath -Path $DefaultRuntimeDataDir
    $volumeRoot = [IO.Path]::GetPathRoot($candidate)
    $userProfile = Get-NormalizedPath -Path ([Environment]::GetFolderPath('UserProfile'))
    $windowsDirectory = Get-NormalizedPath -Path ([Environment]::GetFolderPath('Windows'))

    if ($candidate.Equals($defaultRuntimeRoot, [StringComparison]::OrdinalIgnoreCase)) {
        return
    }
    if (Test-PathWithin -Path $candidate -Root $defaultRuntimeRoot) {
        return
    }
    if ((Test-PathWithin -Path $candidate -Root $root) -or
        (Test-PathWithin -Path $root -Root $candidate)) {
        throw "Refusing to use a configured data directory that overlaps the application checkout: $Path"
    }
    if ($candidate.Equals($volumeRoot, [StringComparison]::OrdinalIgnoreCase) -or
        (Test-PathWithin -Path $userProfile -Root $candidate) -or
        (Test-PathWithin -Path $windowsDirectory -Root $candidate)) {
        throw "Refusing to use a filesystem, profile, or Windows directory as the application data root: $Path"
    }
}

function Resolve-DatabasePathValue {
    param(
        [Parameter(Mandatory)][string]$Value,
        [Parameter(Mandatory)][string]$DataRoot
    )
    $candidate = $Value.Trim()
    if (-not $candidate) { throw 'Database configuration contains an empty database_path.' }
    if ($candidate.StartsWith('~')) {
        $profile = [Environment]::GetFolderPath('UserProfile')
        $candidate = Join-Path $profile $candidate.TrimStart([char]'~', [char]'\', [char]'/')
    }
    if (-not [IO.Path]::IsPathRooted($candidate)) { $candidate = Join-Path $DataRoot $candidate }
    $candidate = Get-NormalizedPath -Path $candidate
    $forbiddenRoots = @($AppDir, $SettingsDir, $RuntimesDir)
    foreach ($forbiddenRoot in $forbiddenRoots) {
        if (Test-PathWithin -Path $candidate -Root $forbiddenRoot) {
            throw "Configured SQLite path overlaps application source or managed runtimes: $candidate"
        }
    }
    if ((Test-PathWithin -Path $candidate -Root $RootDir) -and
        -not (Test-PathWithin -Path $candidate -Root $DataDir)) {
        throw "Configured SQLite path is inside the repository but outside its application data area: $candidate"
    }
    if (Test-PathWithin -Path $candidate -Root (Join-Path $DataDir 'catalog')) {
        throw "Refusing to remove a SQLite file from the static source catalog: $candidate"
    }
    if (Test-Path -LiteralPath $candidate -PathType Container) {
        throw "Configured SQLite path is a directory, not a file: $candidate"
    }
    return $candidate
}

function Get-CompleteRemovalTargets {
    param([Parameter(Mandatory)][string]$DataRoot)
    Test-SafeDataDirectory -Path $DataRoot
    $targets = [Collections.Generic.List[object]]::new()
    $settingsPath = Join-Path $DataRoot 'database-settings.json'
    $settingsBackup = "$settingsPath.bak"
    $activeDatabasePath = $null
    $primaryExists = Test-Path -LiteralPath $settingsPath -PathType Leaf
    $backupExists = Test-Path -LiteralPath $settingsBackup -PathType Leaf
    foreach ($configurationPath in @($settingsPath, $settingsBackup)) {
        if (-not (Test-Path -LiteralPath $configurationPath -PathType Leaf)) { continue }
        try {
            Test-ValidatedCleanupTarget -Path $configurationPath -AllowedRoot $DataRoot | Out-Null
            $configuration = Get-Content -LiteralPath $configurationPath -Raw -ErrorAction Stop | ConvertFrom-Json -ErrorAction Stop
            $activeDatabasePath = Resolve-DatabasePathValue -Value ([string]$configuration.database_path) -DataRoot $DataRoot
            if ($configurationPath -eq $settingsBackup -and -not $primaryExists) {
                Write-Status WARN 'Primary database settings are missing; using the recovery copy to resolve the active SQLite path.'
            }
            elseif ($configurationPath -eq $settingsBackup) {
                Write-Status WARN 'Primary database settings are invalid; using the recovery copy to resolve the active SQLite path.'
            }
            break
        }
        catch {
            if ($configurationPath -eq $settingsPath -and $backupExists) { continue }
            throw "Cannot safely resolve the active SQLite data path from $configurationPath. No persistent data was removed. $($_.Exception.Message)"
        }
    }
    if (-not $activeDatabasePath) {
        if ($primaryExists -or $backupExists) {
            throw 'Cannot safely resolve the active SQLite data path from the available settings. No persistent data was removed.'
        }
        $activeDatabasePath = Get-NormalizedPath -Path (Join-Path $DataRoot 'database.db')
    }

    [void]$targets.Add((New-CleanupTarget -Path $settingsPath -AllowedRoot $DataRoot -PreserveNames @()))
    [void]$targets.Add((New-CleanupTarget -Path $settingsBackup -AllowedRoot $DataRoot -PreserveNames @()))
    foreach ($databasePath in @($activeDatabasePath)) {
        $databaseParent = Split-Path -Parent $databasePath
        $databaseName = Split-Path -Leaf $databasePath
        $databaseBoundary = [IO.Path]::GetPathRoot($databasePath)
        foreach ($suffix in @('', '-journal', '-wal', '-shm', '.migration.lock')) {
            $targetPath = "$databasePath$suffix"
            [void]$targets.Add((New-CleanupTarget -Path $targetPath -AllowedRoot $databaseBoundary -PreserveNames @()))
        }
        if (Test-Path -LiteralPath $databaseParent -PathType Container) {
            $backupPattern = "$databaseName.migration-backup-*.db"
            try {
                foreach ($backup in @(Get-ChildItem -LiteralPath $databaseParent -Filter $backupPattern -File -Force -ErrorAction Stop)) {
                    [void]$targets.Add((New-CleanupTarget -Path $backup.FullName -AllowedRoot $databaseParent -PreserveNames @()))
                }
            }
            catch { throw "Unable to enumerate SQLite recovery files beside $databasePath. No persistent data was removed. $($_.Exception.Message)" }
        }
    }

    # These are AEGIS-owned persistent data roots, shown and confirmed as complete trees.
    foreach ($dataDirectory in @($IngestionDataDir, $VectorsDir, (Join-Path $DataRoot 'geospatial'))) {
        [void]$targets.Add((New-CleanupTarget -Path $dataDirectory -AllowedRoot (Split-Path -Parent $dataDirectory) -KeepRoot))
    }
    foreach ($target in @(Get-LogCleanupTargets)) { [void]$targets.Add($target) }
    return @($targets | Sort-Object Path -Unique)
}

function Invoke-RemoveAllData {
    $script:CleanupDiscoveryErrors = [Collections.Generic.List[string]]::new()
    Import-EnvironmentFile
    $configuredDataDir = Get-ConfiguredDataDirectory
    $targets = @(Get-CompleteRemovalTargets -DataRoot $configuredDataDir)
    Show-CleanupPlan -Targets $targets -Activity 'AEGIS: remove all application data'
    if ($WhatIf -or $script:PreviewOnly) { return }
    if (-not $ConfirmRemoval -and -not (Confirm-DestructiveAction 'remove all listed application data')) { return }
    Assert-NoActiveAegisProcesses
    [void](Invoke-CleanupTargets -Targets $targets -Activity 'AEGIS: remove all application data' -Strict)
}

function Invoke-TestSuite {
    if (-not (Test-Path -LiteralPath $TestScript)) {
        throw "Missing test runner: $TestScript"
    }
    & cmd.exe /d /c $TestScript
    $exitCode = $LASTEXITCODE
    if ($exitCode -ne 0) {
        throw "Test suite failed with exit code $exitCode."
    }
    Write-Status SUCCESS 'Test suite completed successfully.'
}

function Remove-ApplicationLogs {
    $script:CleanupDiscoveryErrors = [Collections.Generic.List[string]]::new()
    $targets = @(Get-LogCleanupTargets)
    Show-CleanupPlan -Targets $targets -Activity 'AEGIS: remove application logs'
    if ($WhatIf -or $script:PreviewOnly) { return }
    if (-not $ConfirmRemoval -and -not (Confirm-DestructiveAction 'remove the listed application log files')) { return }
    Assert-NoActiveAegisProcesses
    [void](Invoke-CleanupTargets -Targets $targets -Activity 'AEGIS: remove application logs' -Strict)
}

function Remove-LauncherPath {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)]
        [string]$Path,
        [Parameter(Mandatory)]
        [string]$AllowedRoot,
        [switch]$KeepRoot,
        [string[]]$PreserveNames = @('.gitkeep'),
        [switch]$Strict,
        [switch]$WhatIf,
        [string]$Activity = 'AEGIS: remove files'
    )

    $fullPath = Test-ValidatedCleanupTarget -Path $Path -AllowedRoot $AllowedRoot
    $removed = [Collections.Generic.List[string]]::new()
    $skipped = [Collections.Generic.List[string]]::new()
    $preserved = [Collections.Generic.List[string]]::new()
    $enumerationErrors = [Collections.Generic.List[string]]::new()
    $result = [ordered]@{
        Target = $fullPath
        Path = $fullPath
        Planned = 0
        PlannedCount = 0
        Removed = 0
        RemovedCount = 0
        RemovedPaths = $removed
        Preserved = 0
        PreservedEntries = $preserved
        Skipped = 0
        SkippedPaths = $skipped
        EnumerationErrors = $enumerationErrors
        WhatIf = [bool]$WhatIf
    }

    try { $item = Get-Item -LiteralPath $fullPath -Force -ErrorAction Stop }
    catch {
        if ($_.CategoryInfo.Category -eq [System.Management.Automation.ErrorCategory]::ObjectNotFound) {
            Write-Status INFO "Cleanup target is already absent: $fullPath"
            return [pscustomobject]$result
        }
        $message = "$fullPath ($($_.Exception.GetBaseException().Message))"
        [void]$enumerationErrors.Add($message)
        [void]$skipped.Add($message)
        $result.Skipped = 1
        Write-Status WARN "Skipped inaccessible path: $message"
        if ($Strict) { throw }
        return [pscustomobject]$result
    }

    if (($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) {
        $message = "$fullPath (symbolic links and junctions are never traversed)"
        [void]$skipped.Add($message)
        Write-Status WARN "Skipped reparse point: $message"
        $result.Skipped = 1
        $result.SkippedPaths = $skipped
        if ($Strict) { throw "Removal of '$fullPath' was incomplete because it is a reparse point." }
        return [pscustomobject]$result
    }

    # Pre-order walk with .NET enumeration; the attributes it returns are reused for every entry, and
    # reversing the walk yields children before parents without sorting the whole tree.
    $walk = [Collections.Generic.List[IO.FileSystemInfo]]::new()
    $pending = [Collections.Generic.Stack[string]]::new()
    if ($item.PSIsContainer) {
        if (-not $KeepRoot) { $walk.Add([IO.DirectoryInfo]::new($fullPath)) }
        $pending.Push($fullPath)
    } else { $walk.Add([IO.FileInfo]::new($fullPath)) }
    while ($pending.Count -gt 0) {
        $directoryPath = $pending.Pop()
        try { $children = [IO.DirectoryInfo]::new($directoryPath).GetFileSystemInfos() }
        catch {
            $message = "$directoryPath ($($_.Exception.GetBaseException().Message))"
            [void]$enumerationErrors.Add($message)
            [void]$skipped.Add($message)
            Write-Status WARN "Unable to enumerate cleanup path: $message"
            continue
        }
        $isTargetRoot = $directoryPath.Equals($fullPath, [StringComparison]::OrdinalIgnoreCase)
        foreach ($child in $children) {
            if (($child.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) {
                $message = "$($child.FullName) (symbolic links and junctions are never traversed)"
                [void]$skipped.Add($message)
                [void]$preserved.Add($child.FullName)
                Write-Status WARN "Skipped reparse point: $message"
                continue
            }
            if ($isTargetRoot -and $child.Name -in $PreserveNames) {
                [void]$preserved.Add($child.FullName)
            } else {
                $walk.Add($child)
            }
            if ($child -is [IO.DirectoryInfo]) { $pending.Push($child.FullName) }
        }
    }
    if ($KeepRoot -and $item.PSIsContainer) { [void]$preserved.Insert(0, $fullPath) }
    $candidates = [IO.FileSystemInfo[]]::new($walk.Count)
    for ($index = 0; $index -lt $walk.Count; $index++) { $candidates[$walk.Count - 1 - $index] = $walk[$index] }
    $result.Planned = $candidates.Count
    $result.PlannedCount = $candidates.Count
    $result.Preserved = $preserved.Count
    foreach ($preservedPath in $preserved) {
        Write-Host "  PRESERVED $preservedPath" -ForegroundColor DarkGray
    }
    # The target and every ancestor up to the volume root were validated above; directories below it are
    # checked once each per run, so the per-entry revalidation no longer re-walks the whole ancestor chain.
    $boundary = Get-NormalizedPath -Path $AllowedRoot
    $boundaryPrefix = $boundary.TrimEnd('\') + '\'
    $repositoryRoot = Get-NormalizedPath -Path $RootDir
    $verifiedDirectories = [Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)
    [void]$verifiedDirectories.Add($fullPath)
    $targetParent = [IO.Path]::GetDirectoryName($fullPath)
    if ($targetParent) { [void]$verifiedDirectories.Add($targetParent) }
    $progressId = $null
    try {
        if ($candidates.Count -gt 0) {
            $progressId = Start-LauncherProgress -Activity $Activity -Status "0 of $($candidates.Count) items"
        }
        for ($index = 0; $index -lt $candidates.Count; $index++) {
            $entry = $candidates[$index]
            if ($WhatIf) {
                Write-Host "  WOULD REMOVE $($entry.FullName)"
                continue
            }
            # Write-Progress is slow; refresh it periodically rather than for every entry.
            if ($null -ne $progressId -and ($index % 100 -eq 0 -or $index -eq $candidates.Count - 1)) {
                Update-LauncherProgress -Id $progressId -Activity $Activity -Status "$($index + 1) of $($candidates.Count): $($entry.Name)" -PercentComplete ([int](($index + 1) * 100 / [Math]::Max(1, $candidates.Count)))
            }
            try {
                $entryPath = $entry.FullName
                if ($entryPath.Equals($repositoryRoot, [StringComparison]::OrdinalIgnoreCase) -or
                    $entryPath.Equals([IO.Path]::GetPathRoot($entryPath), [StringComparison]::OrdinalIgnoreCase)) {
                    throw "Refusing to remove a filesystem or repository root: $entryPath"
                }
                if (-not ($entryPath.Equals($boundary, [StringComparison]::OrdinalIgnoreCase) -or
                        $entryPath.StartsWith($boundaryPrefix, [StringComparison]::OrdinalIgnoreCase))) {
                    throw "Refusing to remove a path outside its approved application location: $entryPath"
                }
                $walked = [Collections.Generic.List[string]]::new()
                $current = [IO.Path]::GetDirectoryName($entryPath)
                while ($current -and -not $verifiedDirectories.Contains($current)) {
                    if (([IO.File]::GetAttributes($current) -band [IO.FileAttributes]::ReparsePoint) -ne 0) {
                        throw "Refusing to traverse or remove a symbolic link or junction: $current"
                    }
                    $walked.Add($current)
                    $current = [IO.Path]::GetDirectoryName($current)
                }
                if (-not $current) { throw "Cannot validate the ancestor chain for cleanup path '$entryPath'." }
                foreach ($directory in $walked) { [void]$verifiedDirectories.Add($directory) }
                $attributes = [IO.File]::GetAttributes($entryPath)
                if (($attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) {
                    throw "Refusing to traverse or remove a symbolic link or junction: $entryPath"
                }
                if (($attributes -band [IO.FileAttributes]::ReadOnly) -ne 0) {
                    [IO.File]::SetAttributes($entryPath, $attributes -band (-bnot [IO.FileAttributes]::ReadOnly))
                }
                if (($attributes -band [IO.FileAttributes]::Directory) -ne 0) {
                    [IO.Directory]::Delete($entryPath, $false)
                    [void]$verifiedDirectories.Remove($entryPath)
                } else {
                    [IO.File]::Delete($entryPath)
                }
                [void]$removed.Add($entryPath)
            }
            catch {
                $message = "$($entry.FullName) ($($_.Exception.GetBaseException().Message))"
                [void]$skipped.Add($message)
                Write-Status WARN "Failed to remove cleanup path: $message"
            }
        }
    }
    finally {
        if ($null -ne $progressId) { Complete-LauncherProgress -Id $progressId }
    }
    $result.Removed = $removed.Count
    $result.RemovedCount = $removed.Count
    $result.Skipped = $skipped.Count
    $result.SkippedPaths = $skipped

    if ($Strict -and ($skipped.Count -gt 0 -or $enumerationErrors.Count -gt 0)) {
        throw "Removal of '$fullPath' was incomplete. Skipped $($skipped.Count) item(s) and encountered $($enumerationErrors.Count) enumeration error(s)."
    }
    if ($WhatIf) { Write-Status INFO "Previewed $($candidates.Count) path(s) under $fullPath; no files were changed." }
    return [pscustomobject]$result
}

function Remove-PathBestEffort([string]$Path, [string]$AllowedRoot) {
    $result = Remove-LauncherPath -Path $Path -AllowedRoot $AllowedRoot -Activity "AEGIS: remove $([IO.Path]::GetFileName($Path))"
    return $result.Skipped -eq 0 -and $result.EnumerationErrors.Count -eq 0
}

function New-CleanupTarget {
    param(
        [Parameter(Mandatory)][string]$Path,
        [Parameter(Mandatory)][string]$AllowedRoot,
        [string[]]$PreserveNames = @('.gitkeep'),
        [switch]$KeepRoot
    )
    return [pscustomobject]@{
        Path = [IO.Path]::GetFullPath($Path)
        AllowedRoot = [IO.Path]::GetFullPath($AllowedRoot)
        PreserveNames = $PreserveNames
        KeepRoot = [bool]$KeepRoot
    }
}

function Get-ConfiguredExternalFilePath {
    param([Parameter(Mandatory)][string]$Path)
    $expanded = $Path.Trim()
    if ($expanded.StartsWith('~')) {
        $profile = [Environment]::GetFolderPath('UserProfile')
        $expanded = Join-Path $profile $expanded.TrimStart([char]'~', [char]'\', [char]'/')
    }
    if (-not [IO.Path]::IsPathRooted($expanded)) {
        $expanded = Join-Path $AppDir $expanded
    }
    return Get-NormalizedPath -Path $expanded
}

function Get-RecognizedLocalCacheTargets {
    $targets = [Collections.Generic.List[object]]::new()
    $seen = [Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)
    $roots = @($ServerDir, $TestsDir, (Join-Path $AppDir 'scripts'), $ClientDir, (Join-Path $RootDir 'scripts'))
    $cacheDirectoryNames = @('__pycache__', '.pytest_cache', '.ruff_cache', 'htmlcov')
    $qaRoots = @(
        (Get-NormalizedPath -Path (Join-Path $RootDir 'assets\QA')),
        (Get-NormalizedPath -Path (Join-Path $ServerDir 'assets\QA'))
    )

    # Catch old source-root cache residue without recursively walking unrelated
    # repository content such as data, QA evidence, dependencies, or runtimes.
    try { $rootItems = @(Get-ChildItem -LiteralPath $RootDir -Force -ErrorAction Stop) }
    catch {
        [void]$script:CleanupDiscoveryErrors.Add("$RootDir ($($_.Exception.GetBaseException().Message))")
        Write-Status WARN "Unable to inspect repository-root cache leftovers under $RootDir ($($_.Exception.GetBaseException().Message))"
        $rootItems = @()
    }
    foreach ($item in $rootItems) {
        if (($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) { continue }
        if ($item.PSIsContainer -and $item.Name -in $cacheDirectoryNames) {
            if ($seen.Add((Get-NormalizedPath -Path $item.FullName))) {
                [void]$targets.Add((New-CleanupTarget -Path $item.FullName -AllowedRoot $RootDir -PreserveNames @()))
            }
        }
        elseif (-not $item.PSIsContainer -and
            ($item.Name -match '^\.coverage(?:\..+)?$' -or $item.Extension -in @('.pyc', '.pyo'))) {
            if ($seen.Add((Get-NormalizedPath -Path $item.FullName))) {
                [void]$targets.Add((New-CleanupTarget -Path $item.FullName -AllowedRoot $RootDir -PreserveNames @()))
            }
        }
    }

    foreach ($scanRoot in $roots) {
        if (-not (Test-Path -LiteralPath $scanRoot -PathType Container)) { continue }
        $pending = [Collections.Generic.Stack[string]]::new()
        $pending.Push((Get-NormalizedPath -Path $scanRoot))
        while ($pending.Count -gt 0) {
            $directory = $pending.Pop()
            $insideQa = $false
            foreach ($qaRoot in $qaRoots) {
                if ($directory.Equals($qaRoot, [StringComparison]::OrdinalIgnoreCase) -or
                    $directory.StartsWith($qaRoot.TrimEnd('\') + '\', [StringComparison]::OrdinalIgnoreCase)) { $insideQa = $true; break }
            }
            if ($insideQa) { continue }
            try { $children = [IO.DirectoryInfo]::new($directory).GetFileSystemInfos() }
            catch {
                [void]$script:CleanupDiscoveryErrors.Add("$directory ($($_.Exception.GetBaseException().Message))")
                Write-Status WARN "Unable to inspect for local caches under $directory ($($_.Exception.GetBaseException().Message))"
                continue
            }
            foreach ($child in $children) {
                if (($child.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) { continue }
                if ($child -is [IO.DirectoryInfo]) {
                    if ($child.Name -eq '.venv') { continue }
                    if ($child.Name -in @('dist', 'dist-ssr')) { continue }
                    if ($child.Name -eq 'node_modules') {
                        $nodeCache = Join-Path $child.FullName '.cache'
                        if ((Test-Path -LiteralPath $nodeCache) -and $seen.Add((Get-NormalizedPath -Path $nodeCache))) {
                            [void]$targets.Add((New-CleanupTarget -Path $nodeCache -AllowedRoot $child.FullName -PreserveNames @()))
                        }
                        continue
                    }
                    if ($child.Name -eq '.angular') {
                        $angularCache = Join-Path $child.FullName 'cache'
                        if ((Test-Path -LiteralPath $angularCache) -and $seen.Add((Get-NormalizedPath -Path $angularCache))) {
                            [void]$targets.Add((New-CleanupTarget -Path $angularCache -AllowedRoot $child.FullName -PreserveNames @()))
                        }
                        continue
                    }
                    if ($child.Name -in $cacheDirectoryNames) {
                        if ($seen.Add((Get-NormalizedPath -Path $child.FullName))) {
                            [void]$targets.Add((New-CleanupTarget -Path $child.FullName -AllowedRoot $scanRoot -PreserveNames @()))
                        }
                        continue
                    }
                    [void]$pending.Push($child.FullName)
                    continue
                }
                if ($child.Name -match '^\.coverage(?:\..+)?$' -or $child.Extension -in @('.pyc', '.pyo')) {
                    if ($seen.Add((Get-NormalizedPath -Path $child.FullName))) {
                        [void]$targets.Add((New-CleanupTarget -Path $child.FullName -AllowedRoot $scanRoot -PreserveNames @()))
                    }
                }
            }
        }
    }
    return @($targets)
}

function Get-CacheCleanupTargets {
    Import-EnvironmentFile
    $targets = [Collections.Generic.List[object]]::new()
    [void]$targets.Add((New-CleanupTarget -Path $RuntimeCacheDir -AllowedRoot $RuntimesDir -KeepRoot))
    [void]$targets.Add((New-CleanupTarget -Path (Join-Path $AppDir 'runtimes\cache') -AllowedRoot (Join-Path $AppDir 'runtimes') -KeepRoot))
    [void]$targets.Add((New-CleanupTarget -Path (Join-Path $ClientDir 'dist') -AllowedRoot $ClientDir -PreserveNames @()))
    foreach ($localTarget in @(Get-RecognizedLocalCacheTargets)) { [void]$targets.Add($localTarget) }

    foreach ($target in @(Get-MobilityCatalogCacheTargets)) { [void]$targets.Add($target) }
    return @($targets | Sort-Object Path -Unique)
}

function Get-MobilityCatalogCacheTargets {
    $targets = [Collections.Generic.List[object]]::new()
    $configuredDataDir = Get-ConfiguredDataDirectory
    $legacyCatalog = Join-Path $configuredDataDir 'geospatial\mobility_database_feeds_v2.csv'
    [void]$targets.Add((New-CleanupTarget -Path $legacyCatalog -AllowedRoot $configuredDataDir -PreserveNames @()))

    $catalogOverride = [Environment]::GetEnvironmentVariable('AEGIS_MOBILITY_DATABASE_CATALOG_PATH', 'Process')
    if (-not [string]::IsNullOrWhiteSpace($catalogOverride)) {
        $overridePath = Get-ConfiguredExternalFilePath -Path $catalogOverride
        if (Test-Path -LiteralPath $overridePath -PathType Container) {
            throw "Configured Mobility Database cache path is a directory; refusing recursive deletion: $overridePath"
        }
        $protectedRoots = @(
            $SettingsDir,
            (Join-Path $DataDir 'catalog'),
            (Join-Path $RootDir 'assets\QA'),
            (Join-Path $ServerDir 'assets\QA'),
            $VectorsDir,
            (Join-Path $IngestionDataDir 'uploads')
        )
        foreach ($protectedRoot in $protectedRoots) {
            if (Test-PathWithin -Path $overridePath -Root $protectedRoot) {
                throw "Configured Mobility Database cache path overlaps protected application data: $overridePath"
            }
        }
        if ($overridePath -in @(
            (Join-Path $configuredDataDir 'database-settings.json'),
            (Join-Path $configuredDataDir 'database-settings.json.bak')
        )) {
            throw "Configured Mobility Database cache path overlaps database settings: $overridePath"
        }
        [void]$targets.Add((New-CleanupTarget -Path $overridePath -AllowedRoot $overridePath -PreserveNames @()))
    }
    return @($targets)
}

function Get-LogCleanupTargets {
    $targets = [Collections.Generic.List[object]]::new()
    if (Test-Path -LiteralPath $LogsDir -PathType Container) {
        try {
            foreach ($log in @(Get-ChildItem -LiteralPath $LogsDir -Filter '*.log' -File -Force -ErrorAction Stop)) {
                [void]$targets.Add((New-CleanupTarget -Path $log.FullName -AllowedRoot $LogsDir -PreserveNames @()))
            }
        }
        catch {
            [void]$script:CleanupDiscoveryErrors.Add("$LogsDir ($($_.Exception.Message))")
            Write-Status WARN "Unable to enumerate application logs under $LogsDir ($($_.Exception.Message))"
        }
    }
    return @($targets)
}

function Show-CleanupPlan {
    param(
        [Parameter(Mandatory)][object[]]$Targets,
        [Parameter(Mandatory)][string]$Activity
    )
    Write-Status INFO "$Activity target preview:"
    if ($Targets.Count -eq 0) {
        Write-Host '  No matching locations found.' -ForegroundColor DarkGray
        return
    }
    foreach ($target in $Targets) {
        try {
            $result = Remove-LauncherPath -Path $target.Path -AllowedRoot $target.AllowedRoot -PreserveNames $target.PreserveNames -KeepRoot:$target.KeepRoot -WhatIf -Activity $Activity
            if ($result.Planned -eq 0 -and $result.Preserved -eq 0 -and $result.Skipped -eq 0) {
                Write-Host "  NO CHANGE $($target.Path)" -ForegroundColor DarkGray
            }
        }
        catch {
            [void]$script:CleanupDiscoveryErrors.Add("$($target.Path) ($($_.Exception.Message))")
            Write-Status WARN "Skipped unsafe cleanup target: $($target.Path) ($($_.Exception.Message))"
        }
    }
}

function Invoke-CleanupTargets {
    param(
        [Parameter(Mandatory)][object[]]$Targets,
        [Parameter(Mandatory)][string]$Activity,
        [switch]$Strict
    )
    $removed = 0
    $skipped = 0
    $failed = $script:CleanupDiscoveryErrors.Count
    foreach ($target in $Targets) {
        try {
            $result = Remove-LauncherPath -Path $target.Path -AllowedRoot $target.AllowedRoot -PreserveNames $target.PreserveNames -KeepRoot:$target.KeepRoot -Activity $Activity
            $removed += $result.Removed
            $skipped += $result.Skipped
            $failed += $result.EnumerationErrors.Count
            if ($result.Removed -gt 0) {
                Write-Status INFO "Cleaned $($target.Path): removed $($result.Removed) item(s)."
            }
        }
        catch {
            $failed++
            Write-Status WARN "Cleanup failed for $($target.Path) ($($_.Exception.Message))"
        }
    }
    $level = if ($skipped -gt 0 -or $failed -gt 0) { 'WARN' } else { 'SUCCESS' }
    Write-Status $level "$Activity completed: removed $removed path(s), skipped $skipped, failed $failed."
    if ($Strict -and ($skipped -gt 0 -or $failed -gt 0)) {
        throw "$Activity was incomplete: $skipped path(s) skipped and $failed failure(s)."
    }
    return [pscustomobject]@{ Removed = $removed; Skipped = $skipped; Failed = $failed }
}

function Get-ActiveAegisProcesses {
    try { $processes = @(Get-CimInstance -ClassName Win32_Process -ErrorAction Stop) }
    catch { throw "Unable to verify AEGIS process state; no changes were made. $($_.Exception.Message)" }
    return @(
        $processes | Where-Object {
            $_.ProcessId -ne $PID -and
                ($_.Name -in @('python.exe', 'node.exe')) -and
                (([string]$_.ExecutablePath).StartsWith($RootDir, [StringComparison]::OrdinalIgnoreCase) -or
                    ([string]$_.CommandLine).IndexOf($RootDir, [StringComparison]::OrdinalIgnoreCase) -ge 0)
        }
    )
}

function Assert-NoActiveAegisProcesses {
    $active = @(Get-ActiveAegisProcesses)
    if ($active.Count -gt 0) {
        $details = @($active | ForEach-Object { "PID $($_.ProcessId) $($_.Name)" }) -join ', '
        throw "AEGIS-owned processes are still running ($details). Stop the application or test process before cleanup. No processes were terminated."
    }
}

function Stop-ApplicationProcesses {
    $active = @(Get-ActiveAegisProcesses)
    if ($active.Count -eq 0) {
        Write-Status INFO 'No AEGIS application processes were found.'
        return
    }
    foreach ($process in $active) {
        Write-Host "  PID $($process.ProcessId) $($process.Name)"
    }
    if ($WhatIf) { return }
    if (-not $ConfirmRemoval -and -not (Confirm-DestructiveAction 'stop the listed application process trees')) { return }

    # Re-read after the prompt so a reused PID is never terminated.
    foreach ($process in @(Get-ActiveAegisProcesses)) {
        # A child may already be gone with its parent's tree; the recheck below is authoritative.
        & taskkill.exe /PID $process.ProcessId /T /F *> $null
    }
    $deadline = [DateTime]::UtcNow.AddSeconds(20)
    while (@(Get-ActiveAegisProcesses).Count -gt 0 -and [DateTime]::UtcNow -lt $deadline) {
        Start-Sleep -Milliseconds 500
    }
    $remaining = @(Get-ActiveAegisProcesses)
    if ($remaining.Count -gt 0) {
        throw "AEGIS processes are still running after 20 seconds: PID $($remaining.ProcessId -join ', ')."
    }
    Write-Status SUCCESS 'All AEGIS application processes are stopped.'
}

function Clear-ApplicationCache {
    $script:CleanupDiscoveryErrors = [Collections.Generic.List[string]]::new()
    $targets = @(Get-CacheCleanupTargets)
    Show-CleanupPlan -Targets $targets -Activity 'AEGIS: clear caches and generated frontend output'
    if ($WhatIf -or $script:PreviewOnly) { return }
    if (-not $ConfirmRemoval -and -not (Confirm-DestructiveAction 'clear application caches and generated frontend output')) { return }
    Assert-NoActiveAegisProcesses
    $result = Invoke-CleanupTargets -Targets $targets -Activity 'AEGIS: clear caches and generated frontend output' -Strict
    New-Item -ItemType Directory -Path $RuntimeCacheDir -Force -ErrorAction Stop | Out-Null
    if (-not (Test-Path -LiteralPath (Join-Path $RuntimeCacheDir '.gitkeep'))) {
        New-Item -ItemType File -Path (Join-Path $RuntimeCacheDir '.gitkeep') -Force | Out-Null
    }
    if ($result.Skipped -gt 0 -or $result.Failed -gt 0) { return }
}

function Uninstall-Application {
    $script:CleanupDiscoveryErrors = [Collections.Generic.List[string]]::new()
    Import-EnvironmentFile
    $targets = [Collections.Generic.List[object]]::new()
    foreach ($path in @(
        $RuntimesDir,
        (Join-Path $AppDir 'runtimes\cache'),
        $VenvDir,
        (Join-Path $RootDir '.venv'),
        (Join-Path $ClientDir 'node_modules'),
        (Join-Path $ClientDir 'dist')
    )) {
        $keepRoot = $path -in @($RuntimesDir, (Join-Path $AppDir 'runtimes\cache'))
        $preserveNames = if ($keepRoot) { @('.gitkeep') } else { @() }
        [void]$targets.Add((New-CleanupTarget -Path $path -AllowedRoot $RootDir -PreserveNames $preserveNames -KeepRoot:$keepRoot))
    }
    foreach ($target in @(Get-RecognizedLocalCacheTargets)) { [void]$targets.Add($target) }
    foreach ($target in @(Get-MobilityCatalogCacheTargets)) { [void]$targets.Add($target) }
    foreach ($target in @(Get-LogCleanupTargets)) { [void]$targets.Add($target) }
    $targets = @($targets | Sort-Object Path -Unique)
    Show-CleanupPlan -Targets $targets -Activity 'AEGIS: uninstall application'
    if ($WhatIf -or $script:PreviewOnly) { return }
    if (-not $ConfirmRemoval -and -not (Confirm-DestructiveAction 'remove managed runtimes, dependencies, caches, builds, and application logs')) { return }
    Assert-NoActiveAegisProcesses
    $result = Invoke-CleanupTargets -Targets $targets -Activity 'AEGIS: uninstall application' -Strict

    # Keep the runtime placeholder so subsequent installs can recreate managed runtimes.
    New-Item -ItemType Directory -Path $RuntimesDir -Force | Out-Null
    $runtimeKeepFile = Join-Path $RuntimesDir '.gitkeep'
    if (-not (Test-Path -LiteralPath $runtimeKeepFile)) { New-Item -ItemType File -Path $runtimeKeepFile -Force | Out-Null }
    if ($result.Skipped -gt 0 -or $result.Failed -gt 0) { return }
}

function Wait-ForMenuReturn {
    Clear-LauncherProgress
    Write-Host ''
    Write-Host '  Press any key to return to the menu...' -ForegroundColor DarkGray
    if (-not $script:LauncherInteractive) {
        return
    }
    [Console]::ReadKey($true) | Out-Null
}

function Write-MenuRule {
    param([string]$Character = '-')

    Write-Host "  $($Character * 57)" -ForegroundColor DarkCyan
}

function Write-MenuSection {
    param([Parameter(Mandatory)][string]$Title)

    Write-Host "  $Title" -ForegroundColor DarkCyan
}

function Get-LauncherMenuEntries {
    return @(

        [pscustomobject]@{ Section = 'SETUP & VALIDATION'; Label = 'Install / update dependencies'; Description = 'Sync and build'; Key = 'Install'; Destructive = $false }
        [pscustomobject]@{ Section = 'SETUP & VALIDATION'; Label = 'Rebuild frontend'; Description = 'Run frontend production build'; Key = 'Rebuild'; Destructive = $false }
        [pscustomobject]@{ Section = 'SETUP & VALIDATION'; Label = 'Initialize database'; Description = 'Create, upgrade, and seed SQLite schema'; Key = 'Database'; Destructive = $false }
        [pscustomobject]@{ Section = 'SETUP & VALIDATION'; Label = 'Run test suite'; Description = 'Validate installation'; Key = 'Tests'; Destructive = $false }
        [pscustomobject]@{ Section = 'SOURCE CONTROL'; Label = 'Check for updates'; Description = 'Report main branch status only'; Key = 'Check'; Destructive = $false }
        [pscustomobject]@{ Section = 'SOURCE CONTROL'; Label = 'Update application'; Description = 'Pull the latest main branch'; Key = 'Update'; Destructive = $false }
        [pscustomobject]@{ Section = 'DATA & MAINTENANCE'; Label = 'Remove logs'; Description = 'Clear application logs'; Key = 'Logs'; Destructive = $true }
        [pscustomobject]@{ Section = 'DATA & MAINTENANCE'; Label = 'Clear cache'; Description = 'Remove caches and generated frontend output'; Key = 'Cache'; Destructive = $true }
        [pscustomobject]@{ Section = 'DATA & MAINTENANCE'; Label = 'Remove all data'; Description = 'Delete user-generated data'; Key = 'AllData'; Destructive = $true }
        [pscustomobject]@{ Section = 'DATA & MAINTENANCE'; Label = 'Uninstall application'; Description = 'Remove local runtimes, dependencies, caches, builds, and logs'; Key = 'Uninstall'; Destructive = $true }
        [pscustomobject]@{ Section = 'DATA & MAINTENANCE'; Label = 'Kill all application processes'; Description = 'Stop backend, tests, and tooling'; Key = 'Kill'; Destructive = $true }
        [pscustomobject]@{ Section = 'EXIT'; Label = 'Exit'; Description = 'Close launcher'; Key = 'Exit'; Destructive = $false }
    )
}

function Write-MenuOption {
    param(
        [Parameter(Mandatory)][pscustomobject]$Entry,
        [Parameter(Mandatory)][int]$NumberWidth,
        [Parameter(Mandatory)][int]$LabelWidth
    )

    $color = if ($Entry.Destructive) { 'Yellow' } elseif ($Entry.Key -eq 'Exit') { 'DarkGray' } else { 'White' }
    Write-Host ("  {0,$NumberWidth}. {1,-$LabelWidth}  {2}" -f $Entry.Number, $Entry.Label, $Entry.Description) -ForegroundColor $color
}

function Show-LauncherMenu {
    Clear-LauncherProgress
    if ($script:LauncherInteractive) { try { Clear-Host } catch { } }
    $entries = @(Get-LauncherMenuEntries)
    for ($index = 0; $index -lt $entries.Count; $index++) {
        $entries[$index] = [pscustomobject]@{
            Number = $index + 1
            Section = $entries[$index].Section
            Label = $entries[$index].Label
            Description = $entries[$index].Description
            Key = $entries[$index].Key
            Destructive = $entries[$index].Destructive
        }
    }
    $numberWidth = ([string]$entries.Count).Length
    $labelWidth = ($entries | ForEach-Object { $_.Label.Length } | Measure-Object -Maximum).Maximum
    Write-Host ''
    Write-MenuRule
    Write-Host '  AEGIS' -ForegroundColor Cyan -NoNewline
    Write-Host '  /  GEOSPATIAL VIEW' -ForegroundColor White
    Write-Host '  Local application control center' -ForegroundColor DarkGray
    Write-MenuRule
    Write-Host ''
    $lastSection = $null
    foreach ($entry in $entries) {
        if ($entry.Section -ne $lastSection) {
            if ($null -ne $lastSection) { Write-Host '' }
            Write-MenuSection -Title $entry.Section
            $lastSection = $entry.Section
        }
        Write-MenuOption -Entry $entry -NumberWidth $numberWidth -LabelWidth $labelWidth
    }
    Write-MenuRule
    Write-Host ''
    return $entries
}

if ($RebuildFrontend -and -not ($Launch -or $Action -eq 'Launch')) {
    Write-Status FATAL 'Use -RebuildFrontend together with -Launch.'
    exit 2
}

if ($Launch -or $Action -eq 'Launch') {
    try {
        Invoke-TrackedLauncherAction -Name 'Launch application' -Action {
            Invoke-LaunchApplication
        }
        exit 0
    }
    catch {
        if ($_.Exception -is [System.OperationCanceledException]) {
            exit 0
        }
        Write-Status FATAL $_.Exception.Message
        exit 1
    }
}

if ($Action -eq 'ClearCache') {
    try {
        Invoke-TrackedLauncherAction -Name 'Clear canonical cache' -Action {
            Clear-ApplicationCache
        }
        exit 0
    }
    catch {
        Write-Status FATAL $_.Exception.Message
        exit 1
    }
}

if ($Action -in @('RemoveLogs', 'Uninstall', 'RemoveAllData', 'KillApplicationProcesses')) {
    try {
        $selectedAction = $Action
        $actionName = switch ($Action) {
            'RemoveLogs' { 'Remove application logs' }
            'Uninstall' { 'Uninstall application' }
            'RemoveAllData' { 'Remove all application data' }
            'KillApplicationProcesses' { 'Kill all application processes' }
        }
        Invoke-TrackedLauncherAction -Name $actionName -Action {
            switch ($selectedAction) {
                'RemoveLogs' { Remove-ApplicationLogs }
                'Uninstall' { Uninstall-Application }
                'RemoveAllData' { Invoke-RemoveAllData }
                'KillApplicationProcesses' { Stop-ApplicationProcesses }
            }
        }
        exit 0
    }
    catch {
        Write-Status FATAL $_.Exception.Message
        exit 1
    }
}

if ($WhatIf) {
    Write-Status FATAL 'Use -WhatIf with a cleanup action, for example -Action Uninstall -WhatIf.'
    exit 2
}

while ($true) {
    $entries = @(Show-LauncherMenu)
    $maxOption = $entries.Count
    if (-not $script:LauncherInteractive) { break }
    Clear-LauncherProgress
    $selection = (Read-Host "  Select an option (1-$maxOption)").Trim()

    if ($selection -notmatch '^[1-9][0-9]*$' -or [int]$selection -lt 1 -or [int]$selection -gt $maxOption) {
        Write-Status WARN "Invalid option. Enter a number from 1 to $maxOption."
        Wait-ForMenuReturn
        continue
    }

    $entry = $entries[[int]$selection - 1]
    if ($entry.Key -eq 'Exit') { break }

    try {
        Invoke-TrackedLauncherAction -Name $entry.Label -Action {
            switch ($entry.Key) {

                'Install' { Invoke-InstallOrUpdate }
                'Rebuild' { Invoke-RebuildFrontend }
                'Database' { Invoke-InitializeDatabase }
                'Tests' { Invoke-TestSuite }
                'Check' { Invoke-CheckForUpdates }
                'Update' { Invoke-ApplicationUpdate }
                'Logs' { Remove-ApplicationLogs }
                'Cache' { Clear-ApplicationCache }
                'AllData' { Invoke-RemoveAllData }
                'Uninstall' { Uninstall-Application }
                'Kill' { Stop-ApplicationProcesses }
            }
        }
    }
    catch {
        if ($_.Exception -is [System.OperationCanceledException]) {
            continue
        }
        Write-Status FATAL $_.Exception.Message
        if ([Console]::IsInputRedirected) {
            exit 1
        }
    }

    Wait-ForMenuReturn
}
Clear-LauncherProgress
