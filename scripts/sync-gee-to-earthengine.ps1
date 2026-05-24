param(
    # Sync direction: push local gee -> Earth Engine, or pull Earth Engine -> local gee.
    [ValidateSet("push", "pull")]
    [string]$Action = "pull",

    # Local folder that contains the GEE scripts tracked in the main repo.
    [string]$SourceDir = "gee",

    # Earth Engine Git repository URL (HTTPS). If omitted, HEAT_GEE_REMOTE_URL is used.
    [string]$RemoteUrl = "",

    # Remote branch to sync to. Most Earth Engine repos use master.
    [string]$Branch = "master",

    # Commit message used when changes are detected.
    [string]$CommitMessage = "sync: update scripts from GEE repo",

    # Optional local path for the temporary clone used during sync.
    [string]$WorkDir = "",

    # If set, show what would happen without pushing changes.
    [switch]$DryRun
)

# Stop on errors so sync never continues in a partial/unsafe state.
$ErrorActionPreference = "Stop"

# Receives: Function inputs declared in the signature for Require-Command.
# Produces: Return value and side effects defined by Require-Command.
function Require-Command {
    param([string]$Name)

    # Fail early if required tooling is missing.
    if (-not (Get-Command $Name -ErrorAction SilentlyContinue)) {
        throw "Required command '$Name' is not available in PATH."
    }
}

# Receives: Function inputs declared in the signature for Load-DotEnv.
# Produces: Return value and side effects defined by Load-DotEnv.
function Load-DotEnv {
    param([string]$FilePath)

    # .env is optional; skip silently when absent.
    if (-not (Test-Path $FilePath)) {
        return
    }

    # Parse simple KEY=VALUE pairs and export only when not already defined.
    foreach ($line in Get-Content $FilePath) {
        $trimmed = $line.Trim()

        # Ignore empty lines and comments.
        if ([string]::IsNullOrWhiteSpace($trimmed) -or $trimmed.StartsWith("#")) {
            continue
        }

        # Ignore malformed lines that do not contain '='.
        $eqIndex = $trimmed.IndexOf("=")
        if ($eqIndex -lt 1) {
            continue
        }

        $key = $trimmed.Substring(0, $eqIndex).Trim()
        $value = $trimmed.Substring($eqIndex + 1).Trim()

        # Do not overwrite process-level variables already set by caller/shell.
        if ($key.Length -gt 0 -and -not (Test-Path "Env:$key")) {
            Set-Item -Path "Env:$key" -Value $value
        }
    }
}

# Git is the only hard runtime dependency.
Require-Command -Name "git"

# Resolve repository root from script location so calls work from any cwd.
$repoRoot = Resolve-Path (Join-Path $PSScriptRoot "..")
# Load local project configuration from .env (if present).
Load-DotEnv -FilePath (Join-Path $repoRoot ".env")

# Command argument wins; otherwise read from environment/.env.
if ([string]::IsNullOrWhiteSpace($RemoteUrl)) {
    $RemoteUrl = $env:HEAT_GEE_REMOTE_URL
}

# Remote URL is required to know where to publish GEE scripts.
if ([string]::IsNullOrWhiteSpace($RemoteUrl)) {
    throw "Remote URL is required. Pass -RemoteUrl or define HEAT_GEE_REMOTE_URL in .env or environment variables."
}

# Source folder is the local, parent-repo-tracked GEE script directory.
$sourcePath = Resolve-Path (Join-Path $repoRoot $SourceDir)

if (-not (Test-Path $sourcePath)) {
    throw "Source folder not found: $sourcePath"
}

# Use a temp clone by default to avoid accidental writes to the main repo.
if ([string]::IsNullOrWhiteSpace($WorkDir)) {
    # Keep temporary clone outside the main repo to avoid accidental staging.
    $WorkDir = Join-Path $env:TEMP "heat-analysis-gee-sync"
}

# Clone once; later runs reuse the same workdir.
if (-not (Test-Path $WorkDir)) {
    Write-Host "Cloning Earth Engine repo into temporary workdir..."
    git clone $RemoteUrl $WorkDir | Out-Host
} else {
    # Keep origin aligned with the selected URL so env/config changes are applied.
    git -C $WorkDir remote set-url origin $RemoteUrl | Out-Host
}

Write-Host "Preparing temporary clone..."
# Refresh remote refs so branch/reset operations use latest remote state.
git -C $WorkDir fetch origin | Out-Host

$remoteBranchRef = "refs/remotes/origin/$Branch"
$branchExists = git -C $WorkDir show-ref --verify --quiet $remoteBranchRef

# Always force local working branch to mirror remote branch before sync.
if ($LASTEXITCODE -eq 0) {
    git -C $WorkDir checkout $Branch | Out-Host
    git -C $WorkDir reset --hard "origin/$Branch" | Out-Host
} else {
    # Create local branch if remote branch does not exist yet.
    git -C $WorkDir checkout -B $Branch | Out-Host
}

if ($Action -eq "push") {
    Write-Host "Action=push: syncing files from $sourcePath to temporary clone..."

    # Mirror local gee content into the temporary clone root.
    # /MIR keeps target exactly equal to source (including deletions).
    # /XD .git prevents accidental copy of git metadata.
    robocopy $sourcePath $WorkDir /MIR /XF .DS_Store Thumbs.db /XD .git | Out-Null

    # Robocopy returns nonzero for non-error outcomes; >7 means failure.
    if ($LASTEXITCODE -gt 7) {
        throw "robocopy failed with exit code $LASTEXITCODE"
    }

    # Stage all mirrored changes and inspect whether anything changed.
    git -C $WorkDir add -A | Out-Host
    $status = git -C $WorkDir status --porcelain

    if ([string]::IsNullOrWhiteSpace($status)) {
        Write-Host "No changes detected. Earth Engine repo is already in sync."
        exit 0
    }

    Write-Host "Changes detected in Earth Engine clone:"
    git -C $WorkDir status --short | Out-Host

    # Dry run shows diff status only; no commit/push side effects.
    if ($DryRun) {
        Write-Host "Dry run enabled. Skipping commit and push."
        exit 0
    }

    # Publish synchronized content to configured Earth Engine branch.
    git -C $WorkDir commit -m $CommitMessage | Out-Host
    git -C $WorkDir push origin $Branch | Out-Host

    Write-Host "Push sync completed successfully."
    exit 0
}

Write-Host "Action=pull: syncing files from temporary clone to $sourcePath..."

# Mirror remote content into local gee folder.
# This keeps local gee exactly aligned with the chosen remote branch.
if ($DryRun) {
    Write-Host "Dry run enabled. Showing planned pull changes only..."
    robocopy $WorkDir $sourcePath /MIR /L /XF .DS_Store Thumbs.db /XD .git | Out-Host
    if ($LASTEXITCODE -gt 7) {
        throw "robocopy failed with exit code $LASTEXITCODE"
    }
    exit 0
}

robocopy $WorkDir $sourcePath /MIR /XF .DS_Store Thumbs.db /XD .git | Out-Null

if ($LASTEXITCODE -gt 7) {
    throw "robocopy failed with exit code $LASTEXITCODE"
}

Write-Host "Pull sync completed successfully."
