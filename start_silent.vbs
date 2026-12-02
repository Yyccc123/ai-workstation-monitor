Set fso = CreateObject("Scripting.FileSystemObject")
dirPath = fso.GetParentFolderName(WScript.ScriptFullName)
scriptPath = dirPath & "\monitor.py"
Set WshShell = CreateObject("WScript.Shell")
WshShell.Run "pythonw.exe -X utf8 """ & scriptPath & """", 0, False
