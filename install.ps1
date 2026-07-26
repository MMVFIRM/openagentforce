$ErrorActionPreference = "Stop"
if (-not (Test-Path ".venv")) { py -3 -m venv .venv }
& .\.venv\Scripts\python.exe -m pip install --upgrade pip
& .\.venv\Scripts\python.exe -m pip install -e .
if (-not (Test-Path ".env")) { & .\.venv\Scripts\cap.exe init }
Write-Host "Installation complete."
Write-Host "Start with: .\\.venv\\Scripts\\cap.exe serve"
Write-Host "Then open: http://127.0.0.1:8000/setup"
Write-Host "Admin key:" (Get-Content .cap-admin-key)
