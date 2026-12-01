@echo off
chcp 65001 >nul
cd /d "B:\Repos\Pessoal\agy-voice"
"B:\Repos\Pessoal\agy-voice\.venv\Scripts\python.exe" "B:\Repos\Pessoal\agy-voice\service\setup_autologin.py" %*
