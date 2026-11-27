<#
  upload-projects.ps1
  Uploads selected project folders from D:\Apps to GitHub as PRIVATE repos.

  Before the first run (once):
    winget install --id GitHub.cli -e
    winget install --id Git.Git -e
    gh auth login            # choose GitHub.com, HTTPS, log in with browser

  Run (in PowerShell):
    powershell -ExecutionPolicy Bypass -File .\upload-projects.ps1
    # or pick folders directly:
    powershell -ExecutionPolicy Bypass -File .\upload-projects.ps1 -Projects "Rakit","PLPS + TA"
    # dry run (shows what would happen, changes nothing):
    powershell -ExecutionPolicy Bypass -File .\upload-projects.ps1 -DryRun
#>
param(
  [string]$Root = "D:\Apps",
  [string[]]$Projects,
  [switch]$DryRun
)

$ErrorActionPreference = "Stop"

foreach ($tool in "git", "gh") {
  if (-not (Get-Command $tool -ErrorAction SilentlyContinue)) {
    Write-Host "Missing '$tool'. Install it first (see the top of this script)." -ForegroundColor Red
    exit 1
  }
}
gh auth status *> $null
if ($LASTEXITCODE -ne 0) { Write-Host "Run 'gh auth login' first." -ForegroundColor Red; exit 1 }

# ---------- 1. List folders and let the user choose ----------
$dirs = Get-ChildItem -Path $Root -Directory | Sort-Object Name
if (-not $Projects) {
  Write-Host "`nFolders in ${Root}:`n"
  for ($i = 0; $i -lt $dirs.Count; $i++) {
    $d = $dirs[$i]
    $status = "no git"
    if (Test-Path (Join-Path $d.FullName ".git")) {
      $remote = git -C $d.FullName remote get-url origin 2>$null
      $status = if ($remote) { "git, remote: $remote" } else { "git, NO remote" }
    }
    "{0,3}) {1,-35} [{2}]" -f ($i + 1), $d.Name, $status | Write-Host
  }
  $pick = Read-Host "`nNumbers to upload, comma-separated (e.g. 1,3,4)"
  $Projects = $pick -split "," | ForEach-Object { $dirs[[int]$_.Trim() - 1].Name }
}

# ---------- Defaults ----------
$defaultIgnore = @"
# dependencies / build output
node_modules/
dist/
build/
out/
.next/
.vite/
.cache/
coverage/
__pycache__/
*.pyc
venv/
.venv/
# Firebase local state
.firebase/
firebase-debug*.log
# secrets
.env
.env.*
!.env.example
*service-account*.json
*serviceAccount*.json
*-firebase-adminsdk-*.json
*.pem
*.key
# OS / editor
.DS_Store
Thumbs.db
desktop.ini
.vscode/*
!.vscode/extensions.json
.idea/
# logs
*.log
"@

# Patterns that usually mean a real secret is in the code
$secretPatterns = @(
  "-----BEGIN (RSA |EC |OPENSSH )?PRIVATE KEY-----",
  '"private_key"\s*:',
  "sk-[A-Za-z0-9_-]{20,}",          # OpenAI/Anthropic style keys
  "AKIA[0-9A-Z]{16}",                # AWS
  "ghp_[A-Za-z0-9]{30,}",            # GitHub token
  "xox[baprs]-[A-Za-z0-9-]{10,}",    # Slack
  "(password|passwd|secret|token)\s*[:=]\s*['""][^'""]{6,}['""]"
)

function To-RepoName([string]$name) {
  $n = $name.ToLower() -replace "[^a-z0-9._-]+", "-"
  return $n.Trim("-")
}

# ---------- 2. Process each project ----------
foreach ($p in $Projects) {
  $path = Join-Path $Root $p
  Write-Host "`n=== $p ===" -ForegroundColor Cyan
  if (-not (Test-Path $path)) { Write-Host "Not found: $path" -ForegroundColor Red; continue }

  Push-Location $path
  try {
    $remote = $null
    if (Test-Path ".git") { $remote = git remote get-url origin 2>$null }
    if ($remote) { Write-Host "Already has a remote ($remote) - skipping." -ForegroundColor Yellow; continue }

    # .gitignore
    if (-not (Test-Path ".gitignore")) {
      Write-Host "Adding default .gitignore"
      if (-not $DryRun) { Set-Content -Path ".gitignore" -Value $defaultIgnore -Encoding UTF8 }
    } else {
      Write-Host ".gitignore exists - check it covers node_modules/, dist/, .env"
    }

    # git init
    if (-not (Test-Path ".git")) {
      Write-Host "git init"
      if (-not $DryRun) { git init -b main | Out-Null }
    }

    # Files that would be uploaded (respects .gitignore)
    if ($DryRun -and -not (Test-Path ".git")) {
      $files = Get-ChildItem -Recurse -File | Where-Object { $_.FullName -notmatch "\\(node_modules|dist|build|\.git)\\" } |
        ForEach-Object { Resolve-Path -Relative $_.FullName }
    } else {
      $files = git ls-files --others --cached --exclude-standard
    }

    # Big files (GitHub rejects > 100 MB, warns > 50 MB)
    $big = $files | Where-Object { (Test-Path $_) -and (Get-Item $_).Length -gt 50MB }
    if ($big) {
      Write-Host "Files over 50 MB (add them to .gitignore or use Git LFS):" -ForegroundColor Red
      $big | ForEach-Object { Write-Host "   $_" }
    }

    # Secret scan
    $hits = @()
    foreach ($f in $files) {
      if (-not (Test-Path $f)) { continue }
      if ((Get-Item $f).Length -gt 2MB) { continue }
      $m = Select-String -Path $f -Pattern $secretPatterns -ErrorAction SilentlyContinue | Select-Object -First 1
      if ($m) { $hits += "$($m.Path):$($m.LineNumber)" }
      if ($f -match "(^|[\\/])\.env($|\.)" -and $f -notmatch "\.example$") { $hits += "$f (env file)" }
    }
    if ($hits) {
      Write-Host "Possible secrets found:" -ForegroundColor Red
      $hits | Select-Object -Unique | ForEach-Object { Write-Host "   $_" }
      Write-Host "(Firebase web 'apiKey' in client code is public by design and OK.)"
      $ans = Read-Host "Upload anyway? Repo will be PRIVATE. [y/N]"
      if ($ans -ne "y") { Write-Host "Skipped $p."; continue }
    }

    if ($big) {
      $ans = Read-Host "Big files listed above will make the push fail. Continue anyway? [y/N]"
      if ($ans -ne "y") { Write-Host "Skipped $p."; continue }
    }

    $repo = To-RepoName $p
    Write-Host "Creating private repo '$repo' and pushing ($($files.Count) files)"
    if ($DryRun) { continue }

    git add -A
    git diff --cached --quiet
    if ($LASTEXITCODE -ne 0) { git commit -m "Import project into GitHub" | Out-Null }
    $branch = git branch --show-current
    gh repo create $repo --private --source . --remote origin --push
    if ($LASTEXITCODE -eq 0) {
      Write-Host "Done: https://github.com/$(gh api user --jq .login)/$repo (branch $branch)" -ForegroundColor Green
    } else {
      Write-Host "Push failed for $p - read the error above." -ForegroundColor Red
    }
  } finally {
    Pop-Location
  }
}
Write-Host "`nAll done."
