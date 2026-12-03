; Inno Setup script for CodeBridge
; Build: ISCC installer.iss  (after running pyinstaller codebridge.spec)

[Setup]
AppName=CodeBridge
AppVersion=0.1.0
DefaultDirName={autopf}\CodeBridge
DefaultGroupName=CodeBridge
OutputBaseFilename=CodeBridge-Setup-0.1.0
Compression=lzma2
SolidCompression=yes
ArchitecturesInstallIn64BitMode=x64compatible

[Files]
Source: "dist\CodeBridge\*"; DestDir: "{app}"; Flags: recursesubdirs
Source: "bundled\frpc.exe"; DestDir: "{app}\bundled"

[Icons]
Name: "{group}\CodeBridge"; Filename: "{app}\CodeBridge.exe"
Name: "{userdesktop}\CodeBridge"; Filename: "{app}\CodeBridge.exe"

[Tasks]
Name: autostart; Description: "开机自启动"; Flags: unchecked

[Registry]
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; \
  ValueType: string; ValueName: "CodeBridge"; ValueData: """{app}\CodeBridge.exe"""; \
  Flags: uninsdeletevalue; Tasks: autostart
