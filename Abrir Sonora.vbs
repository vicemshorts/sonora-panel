Option Explicit

Dim sh, fso, dir, tmp, f, outTxt
Set sh = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
dir = fso.GetParentFolderName(WScript.ScriptFullName)
sh.CurrentDirectory = dir

' Verifica se o painel ja esta rodando na porta 8770 (sem janela de console)
tmp = sh.ExpandEnvironmentStrings("%TEMP%") & "\sonora_8770.txt"
sh.Run "cmd /c netstat -ano | findstr "":8770"" | findstr ""LISTENING"" > """ & tmp & """", 0, True
outTxt = ""
If fso.FileExists(tmp) Then
  Set f = fso.OpenTextFile(tmp, 1, False)
  If Not f.AtEndOfStream Then outTxt = f.ReadAll
  f.Close
  On Error Resume Next
  fso.DeleteFile tmp, True
  On Error GoTo 0
End If

If InStr(outTxt, "LISTENING") = 0 Then
  Dim pyw
  pyw = dir & "\.venv\Scripts\pythonw.exe"
  If Not fso.FileExists(pyw) Then pyw = "pythonw"

  On Error Resume Next
  ' Inicia sem janela de console (usa o .venv quando existir)
  sh.Run """" & pyw & """ ""app.py"" --no-browser", 0, False
  If Err.Number <> 0 Then
    Err.Clear
    sh.Run "python ""app.py"" --no-browser", 0, False
  End If
  On Error GoTo 0
  WScript.Sleep 1500
End If

' Abre o painel no navegador padrao
sh.Run "http://127.0.0.1:8770", 1, False
