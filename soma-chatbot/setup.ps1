# SOMA-1 Windows setup
# Run from the soma-chatbot folder:
#   .\setup.ps1             Gemma 4 26B (soma\model.json)
#   .\setup.ps1 -Fallback   Gemma 4 E4B, for a GPU too small for 26B
#   .\setup.ps1 -Auto       picks for this machine (scripts\pick_model.py): E4B on a laptop without a 24 GB GPU

param([switch]$Fallback, [switch]$Auto)

$ErrorActionPreference = "Stop"
$Choice = Get-Content (Join-Path $PSScriptRoot "soma\model.json") -Raw | ConvertFrom-Json
if ($Auto) {
    $Picked = python (Join-Path $PSScriptRoot "scripts\pick_model.py")
    if ($LASTEXITCODE -ne 0) { throw "Could not check this machine. Install Python 3.10+ or use -Fallback." }
    Write-Host "Model choice for this machine: $Picked" -ForegroundColor Cyan
    if ($Picked -like "fallback*") { $Fallback = $true }
}
$ModelSource = if ($Fallback) { $Choice.fallback_base_model } else { $Choice.base_model }
$SomaModel = $Choice.alias
$VenvPython = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"

Write-Host ""
Write-Host "======================================" -ForegroundColor Cyan
Write-Host "          SOMA-1 SETUP" -ForegroundColor Cyan
Write-Host "======================================" -ForegroundColor Cyan
Write-Host ""

# 1. Check Ollama
$Ollama = Get-Command ollama -ErrorAction SilentlyContinue
if (-not $Ollama) {
    Write-Host "Ollama is not installed." -ForegroundColor Yellow
    Write-Host "Install Ollama for Windows from https://ollama.com/download"
    Write-Host "Then close and reopen PowerShell and run .\setup.ps1 again."
    exit 1
}

Write-Host "[1/5] Ollama found." -ForegroundColor Green
ollama --version

# 2. Download the base model if not already present
Write-Host ""
Write-Host "[2/5] Checking model $ModelSource ..."
$ModelList = ollama list
if ($LASTEXITCODE -ne 0) {
    throw "Ollama is installed but its local service is not responding. Start Ollama and retry."
}

if ($ModelList -notmatch [regex]::Escape($ModelSource)) {
    Write-Host "Downloading $ModelSource. This is a large download (about 16 to 19 GB for Gemma 4 26B, 7 to 10 GB for E4B)." -ForegroundColor Yellow
    ollama pull $ModelSource
    if ($LASTEXITCODE -ne 0) { throw "Model download failed." }
} else {
    Write-Host "$ModelSource is already available." -ForegroundColor Green
}

# 3. Create the SOMA alias from the base model
Write-Host ""
Write-Host "[3/5] Creating SOMA model alias ..."
$Modelfile = Join-Path $env:TEMP "SOMA-1-Modelfile"
Set-Content -Path $Modelfile -Value "FROM $ModelSource" -Encoding ascii
ollama create $SomaModel -f $Modelfile
if ($LASTEXITCODE -ne 0) { throw "Could not create $SomaModel." }
Remove-Item $Modelfile -Force -ErrorAction SilentlyContinue
$Shown = ollama show $SomaModel | Out-String
if ($Shown -notmatch "(?m)^\s*tools\s*$") {
    Write-Host "Ollama does not list tool support for $SomaModel. Update Ollama (Soma pins $($Choice.ollama_version)) and retry." -ForegroundColor Yellow
}

# 4. Prepare Python environment
Write-Host ""
Write-Host "[4/5] Preparing Python environment ..."
if (-not (Test-Path $VenvPython)) {
    python -m venv (Join-Path $PSScriptRoot ".venv")
    if ($LASTEXITCODE -ne 0) { throw "Could not create Python virtual environment. Install Python 3.10+ and retry." }
}
& $VenvPython -m pip install --upgrade pip
if ($LASTEXITCODE -ne 0) { throw "Could not upgrade pip." }
& $VenvPython -m pip install -r (Join-Path $PSScriptRoot "requirements.txt")
if ($LASTEXITCODE -ne 0) { throw "Python dependency installation failed." }

# 5. Check files needed by the current agent
Write-Host ""
Write-Host "[5/5] Checking SOMA support files ..."
$RequiredFiles = @(
    "github_inspector_v2.py",
    "clinvar_tool.py",
    "local_clinvar_tool.py",
    "variant_validator.py",
    "soma\session.py",
    "soma\backend.py",
    "soma_web.py",
    "soma\web\app.py"
)
$Missing = @()
foreach ($File in $RequiredFiles) {
    if (Test-Path (Join-Path $PSScriptRoot $File)) {
        Write-Host "Found: $File" -ForegroundColor Green
    } else {
        Write-Host "Missing: $File" -ForegroundColor Yellow
        $Missing += $File
    }
}

Write-Host ""
if ($Missing.Count -gt 0) {
    Write-Host "Model and Python environment are prepared, but SOMA cannot fully start yet." -ForegroundColor Yellow
    Write-Host "Missing support modules: $($Missing -join ', ')"
    Write-Host "These must be added to the repository before teammates can run the full agent."
} else {
    Write-Host "Setup complete. Start SOMA with:" -ForegroundColor Green
    Write-Host "Web interface:  .\.venv\Scripts\python.exe .\soma_web.py" -ForegroundColor Cyan
    Write-Host "Terminal:       .\.venv\Scripts\python.exe .\soma_agent.py" -ForegroundColor Cyan
    Write-Host "Check the model: .\.venv\Scripts\python.exe .\scripts\check_model.py" -ForegroundColor Cyan
}
