; Inno Setup installer for Lemon D2C Tax & Books OS (Windows x64)
; Builds dist\LemonSetup.exe. Installs per-user without admin rights.
; Uninstalling removes only program files; your books in
; %LOCALAPPDATA%\Lemon\lemon.db and config.json are preserved.

#define MyAppName "Lemon D2C Tax & Books OS"
#define MyAppVersion "0.1.0"
#define MyAppPublisher "Lemon"
#define MyAppExeName "Lemon.exe"

[Setup]
AppId={{B7B7A5D0-4E0F-4C75-9D4D-6C5E8A4B1C3E}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppPublisher={#MyAppPublisher}
DefaultDirName={localappdata}\Programs\Lemon
DefaultGroupName=Lemon
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
OutputDir=..\dist
OutputBaseFilename=LemonSetup
Compression=lzma2
SolidCompression=yes
ArchitecturesInstallIn64BitMode=x64compatible
WizardStyle=modern
UninstallDisplayName={#MyAppName}

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "Create a Desktop shortcut"; GroupDescription: "Additional shortcuts:"; Flags: unchecked

[Files]
Source: "..\dist\Lemon\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\Lemon D2C Tax & Books OS"; Filename: "{app}\{#MyAppExeName}"
Name: "{group}\Uninstall Lemon"; Filename: "{uninstallexe}"
Name: "{autodesktop}\Lemon D2C Tax & Books OS"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "Launch Lemon"; Flags: nowait postinstall skipifsilent

[UninstallDelete]
; Only the installed application folder is removed. User books and secrets
; stored under %LOCALAPPDATA%\Lemon\ are intentionally left untouched.
Type: filesandordirs; Name: "{app}"
