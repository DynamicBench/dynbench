@echo off
setlocal
cd /d C:\dynbench\server
if exist "C:\dynbench\caddy.exe" (
    start "" /B "C:\dynbench\caddy.exe" reverse-proxy --from :9222 --to :1337
)
"C:\Program Files\Python310\python.exe" "C:\dynbench\server\main.py" --port 5000
