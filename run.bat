@echo off
cd /d "%~dp0"

rem Cek apakah .venv python berfungsi; kalau tidak, pakai python system
set "PY=python"
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" -c "import sys" >nul 2>&1
    if not errorlevel 1 set "PY=.venv\Scripts\python.exe"
    if errorlevel 1 echo [warn] .venv rusak, memakai python system
)

if not exist ".venv\Scripts\python.exe" (
    echo Membuat virtual environment...
    python -m venv .venv
)
echo Memastikan dependency terinstall...
%PY% -m pip install -q -r requirements.txt

echo.
echo === Mencoba membuka port 8000 di Windows Firewall ===
echo (Izinkan prompt Administrator jika muncul untuk akses dari perangkat lain)
powershell -Command "Start-Process netsh -ArgumentList 'advfirewall firewall add rule name=\"SmartTollDash\" dir=in action=allow protocol=TCP localport=8000' -Verb RunAs -WindowStyle Hidden; Start-Sleep -Seconds 2" 2>nul

echo.
echo === Menghentikan server lama (supaya kode terbaru yang dipakai) ===
powershell -NoProfile -Command "(Get-CimInstance Win32_Process -Filter \"Name='python.exe' or Name='python3.11.exe'\").Where({$_.CommandLine -match 'uvicorn' -and $_.CommandLine -match 'app.server'}) | ForEach-Object { taskkill /PID $_.ProcessId /F | Out-Null }" 2>nul
timeout /t 2 /nobreak >nul

echo.
echo Membuka dashboard otomatis setelah server siap...
start "" /b powershell -NoProfile -Command "for($i=0;$i -lt 90;$i++){ try { Invoke-WebRequest -Uri 'http://127.0.0.1:8000/api/info' -UseBasicParsing -TimeoutSec 2 | Out-Null; Start-Process 'http://127.0.0.1:8000'; break } catch { Start-Sleep -Seconds 1 } }"

echo.
echo Dashboard juga bisa diakses perangkat lain di jaringan via:
echo   http://192.168.1.72:8000
echo.
echo Menjalankan server (tekan Ctrl+C untuk stop)...
%PY% -m uvicorn app.server:app --host 0.0.0.0 --port 8000
