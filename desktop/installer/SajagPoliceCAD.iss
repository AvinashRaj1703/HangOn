; Signed-ready Inno Setup installer script for Sajag Police CAD Desktop (.exe)
; Build on Windows with Inno Setup 6:
;   iscc /DSIGNTOOL="signtool ..." desktop\installer\SajagPoliceCAD.iss

#define MyAppName "Sajag Police CAD"
#define MyAppVersion "1.0.0"
#define MyAppPublisher "Sajag Emergency Response Pilot"
#define MyAppExeName "Sajag_Police_CAD.exe"

[Setup]
AppId={{8D6E4A2F-59B1-4F22-A3E7-98F5C4A2C112}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppPublisher={#MyAppPublisher}
DefaultDirName={localappdata}\Programs\SajagPoliceCAD
DefaultGroupName={#MyAppName}
PrivilegesRequired=lowest
OutputDir=..\..\dist\Sajag_Police_CAD_Installer
OutputBaseFilename=SajagPoliceCAD-Setup-{#MyAppVersion}
SetupIconFile=..\sajag_police.ico
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
#ifdef SIGNTOOL
SignTool=signtool
SignedUninstaller=yes
#endif

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"

[Files]
Source: "..\..\dist\Sajag_Police_CAD_Windows\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; IconFilename: "{app}\sajag_police.ico"
Name: "{group}\Uninstall {#MyAppName}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; IconFilename: "{app}\sajag_police.ico"; Tasks: desktopicon

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "{cm:LaunchProgram,{#StringChange(MyAppName, '&', '&&')}}"; Flags: nowait postinstall skipifsilent
