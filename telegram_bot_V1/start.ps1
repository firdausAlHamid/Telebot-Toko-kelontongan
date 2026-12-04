# ============================================================
#  start.ps1 - Jalanin semua: API server + ngrok + Telegram bot
#  Cara pakai (dari folder telegram_bot_V1):
#      powershell -ExecutionPolicy Bypass -File .\start.ps1
# ============================================================
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
$PORT = 8001

# Pilih python: venv kalau ada, kalau nggak pakai global
$PY = if (Test-Path ".\venv\Scripts\python.exe") { (Resolve-Path ".\venv\Scripts\python.exe").Path } else { "python" }
Write-Host "[0] Python: $PY" -ForegroundColor DarkGray

# 1. Cek MySQL
if (-not (Get-Process mysqld -ErrorAction SilentlyContinue)) {
    Write-Host "[!] MySQL belum jalan. Nyalain dulu MySQL di XAMPP/Laragon, terus jalanin script ini lagi." -ForegroundColor Red
    exit 1
}
Write-Host "[1] MySQL OK" -ForegroundColor Green

# 2. Matikan sisa proses lama (ngrok, api server, bot) biar nggak bentrok
Get-Process ngrok -ErrorAction SilentlyContinue | Stop-Process -Force
Get-CimInstance Win32_Process -Filter "Name like 'python%'" |
    Where-Object { $_.CommandLine -match "main\.py|api_server" } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
Start-Sleep -Seconds 1

# 3. API server (FastAPI) - serve /miniapp & /website
Start-Process -FilePath $PY -ArgumentList "-m uvicorn api_server:app --host 0.0.0.0 --port $PORT --reload" `
    -WorkingDirectory $PSScriptRoot -WindowStyle Minimized
Write-Host "[2] API server jalan di http://localhost:$PORT" -ForegroundColor Green

# 4. Cari ngrok.exe (PATH, folder project, WinGet, Downloads)
$ngrokCmd = Get-Command ngrok -ErrorAction SilentlyContinue
$NGROK = if ($ngrokCmd) { $ngrokCmd.Source } else {
    @(
        (Join-Path $PSScriptRoot "ngrok.exe"),
        (Join-Path $env:LOCALAPPDATA "Microsoft\WinGet\Links\ngrok.exe"),
        (Join-Path $env:LOCALAPPDATA "Programs\ngrok\ngrok.exe"),
        "C:\ngrok\ngrok.exe",
        (Join-Path $env:USERPROFILE "Downloads\ngrok.exe")
    ) | Where-Object { $_ -and (Test-Path $_) } | Select-Object -First 1
}

if (-not $NGROK) {
    Write-Host "[!] ngrok.exe tidak ditemukan di komputer ini." -ForegroundColor Red
    Write-Host "    Cara pasang cepat di PowerShell:" -ForegroundColor Yellow
    Write-Host "      1) winget install ngrok.ngrok" -ForegroundColor White
    Write-Host "      2) Tutup & buka ulang terminal, lalu: ngrok config add-authtoken <TOKEN_NGROK>" -ForegroundColor White
    Write-Host "    Atau taruh file ngrok.exe langsung ke dalam folder: $PSScriptRoot" -ForegroundColor Yellow
    Write-Host "    (Catatan: jika cuma mau mencoba bot/Mini App saat laptop teman lain sudah aktif, cukup buka Bot di Telegram - tidak perlu jalanin start.ps1)" -ForegroundColor DarkGray
    exit 1
}

# 4b. ngrok (coba domain tetap dulu; kalau bukan akun pemilik domain, otomatis fallback ke dynamic URL)
$DOMAIN = "finally-matching-upstage.ngrok-free.dev"
$url = $null

# Coba dengan domain jika didefinisikan
if ($DOMAIN) {
    Start-Process -FilePath $NGROK -ArgumentList "http --url=$DOMAIN 127.0.0.1:$PORT" -WindowStyle Minimized
    Write-Host "[3] Nunggu ngrok (mencoba domain $DOMAIN)..." -ForegroundColor Yellow
    for ($i = 0; $i -lt 5; $i++) {
        Start-Sleep -Seconds 1
        try {
            $t = Invoke-RestMethod "http://127.0.0.1:4040/api/tunnels" -TimeoutSec 2
            $match = $t.tunnels | Where-Object { $_.public_url -like "https://$DOMAIN*" } | Select-Object -First 1
            if ($match) {
                $url = $match.public_url
                break
            }
        } catch {}
    }
}

# Kalau domain gagal (misal akun developer berbeda), fallback otomatis ke dynamic ngrok http
if (-not $url) {
    Write-Host "[!] Domain $DOMAIN bukan milik akun ini. Beralih ke tunnel dinamis..." -ForegroundColor Yellow
    Get-Process ngrok -ErrorAction SilentlyContinue | Stop-Process -Force
    Start-Sleep -Seconds 1
    Start-Process -FilePath $NGROK -ArgumentList "http 127.0.0.1:$PORT" -WindowStyle Minimized
    Write-Host "[3] Nunggu ngrok dinamis..." -ForegroundColor Yellow
    for ($i = 0; $i -lt 15; $i++) {
        Start-Sleep -Seconds 1
        try {
            $t = Invoke-RestMethod "http://127.0.0.1:4040/api/tunnels" -TimeoutSec 2
            $httpsTunnel = $t.tunnels | Where-Object { $_.public_url -like "https://*" } | Select-Object -First 1
            if ($httpsTunnel) {
                $url = $httpsTunnel.public_url
                break
            }
        } catch {}
    }
}

if (-not $url) {
    Write-Host "[!] Gagal mendapatkan tunnel ngrok. Pastikan authtoken sudah benar: ngrok config add-authtoken <token>" -ForegroundColor Red
    exit 1
}

Write-Host "[3] ngrok URL aktif: $url" -ForegroundColor Green

# 5. Update API_BASE_URL di .env tanpa menghapus key lain jika ada
$envLines = @()
if (Test-Path ".env") {
    $envLines = @(Get-Content -Path ".env" | Where-Object { $_ -notmatch '^\s*API_BASE_URL=' })
}
$envLines += "API_BASE_URL=$url"
Set-Content -Path ".env" -Value $envLines -Encoding ascii
Write-Host "[4] .env di-update (API_BASE_URL=$url)" -ForegroundColor Green

# 6. Bot (jalan di jendela ini, Ctrl+C buat stop)
Write-Host "[5] Start bot... (Ctrl+C buat berhenti)" -ForegroundColor Cyan
Write-Host "    Mini App: $url/miniapp/index.html" -ForegroundColor DarkGray
& $PY main.py
