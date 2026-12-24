' Run a .bat helper in a hidden window (no console window) and wait for it.
Set sh = CreateObject("WScript.Shell")
If WScript.Arguments.Count < 1 Then WScript.Quit 2
sh.Run "cmd /c """ & WScript.Arguments(0) & """", 0, True
