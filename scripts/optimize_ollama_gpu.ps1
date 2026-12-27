# Tối ưu Ollama cho GPU 4GB VRAM (NVIDIA GeForce RTX 3050 Laptop)
param(
    [ValidateSet("3b", "7b")]
    [string]$Profile = "3b"
)

$ErrorActionPreference = "Stop"

Write-Host "==> 1. Cấu hình biến môi trường tối ưu VRAM cho Ollama..." -ForegroundColor Cyan
$envVars = @{
    "OLLAMA_FLASH_ATTENTION"   = "1"
    "OLLAMA_KV_CACHE_TYPE"     = "q8_0"
    "OLLAMA_NUM_PARALLEL"      = "1"
    "OLLAMA_MAX_LOADED_MODELS" = "1"
    "OLLAMA_KEEP_ALIVE"        = "30m"
}

foreach ($kv in $envVars.GetEnumerator()) {
    [Environment]::SetEnvironmentVariable($kv.Key, $kv.Value, "User")
    Set-Item -Path "Env:\$($kv.Key)" -Value $kv.Value
    Write-Host "   Set $($kv.Key)=$($kv.Value)"
}

Write-Host "==> 2. Khởi động lại tiến trình Ollama để nhận cấu hình Flash Attention & KV Cache Q8..." -ForegroundColor Cyan
Get-Process -Name "ollama*" -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
Start-Sleep -Seconds 2
$ollamaApp = Join-Path $env:LOCALAPPDATA "Programs\Ollama\ollama app.exe"
if (Test-Path $ollamaApp) {
    Start-Process -FilePath $ollamaApp -WindowStyle Hidden
} else {
    Start-Process -FilePath "ollama" -ArgumentList "serve" -WindowStyle Hidden
}
Start-Sleep -Seconds 4

$rootDir = Split-Path -Parent $PSScriptRoot
if ($Profile -eq "3b") {
    $has3b = (ollama list | Select-String "qwen2.5:3b-instruct")
    if (-not $has3b) {
        Write-Host "==> 3a. Tải qwen2.5:3b-instruct..." -ForegroundColor Green
        ollama pull qwen2.5:3b-instruct
    }
    Write-Host "==> 3. Tạo model qwen2.5-3b-fast (nạp 100% vào 4GB VRAM, nhanh gấp ~5-10 lần)..." -ForegroundColor Green
    ollama create qwen2.5-3b-fast -f (Join-Path $rootDir "ollama\Modelfile.qwen3b")
    Write-Host "`nHoàn tất! Hãy đặt trong file .env:" -ForegroundColor Yellow
    Write-Host "   LLM_MODEL=qwen2.5-3b-fast" -ForegroundColor Yellow
} else {
    Write-Host "==> 3. Cập nhật model qwen2.5-7b-8k với num_ctx=4096 để giảm tràn VRAM..." -ForegroundColor Green
    ollama create qwen2.5-7b-8k -f (Join-Path $rootDir "ollama\Modelfile.qwen8k")
    Write-Host "`nHoàn tất! Model qwen2.5-7b-8k đã được tối ưu KV cache." -ForegroundColor Yellow
}
