Set WshShell = CreateObject("WScript.Shell")
WshShell.CurrentDirectory = "B:\Repos\Pessoal\agy-voice"
WshShell.Run """B:\Repos\Pessoal\agy-voice\.venv\Scripts\pythonw.exe"" ""B:\Repos\Pessoal\agy-voice\service\main.py""", 0, False
