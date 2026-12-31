; AstroHome Suite (AHS) Windows 11 x64 Inno Setup 6 Script
; Produces a single standalone AstroPixelsSuite-Setup-2.0.0-win11-x64.exe
; Build via packaging\Build-Win11-x64-Exe.ps1 on Windows 11 x64.

#define MyAppName "AstroHome Suite (AHS)"
#define MyAppVersion "2.0.0"
#define MyAppPublisher "AstroHome Suite (AHS)"

[Setup]
AppId={{8D6B4F7A-9C14-4C95-B471-8A4C9E1B1164}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppPublisher={#MyAppPublisher}
DefaultDirName=D:\AstroHomeSuite
DefaultGroupName=AstroHome Suite (AHS)
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0.19041
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
OutputDir=..\dist-win11-x64
OutputBaseFilename=AstroPixelsSuite-Setup-2.0.0-win11-x64
ChangesEnvironment=yes
SetupIconFile=..\app\astrohomesuite.ico
UninstallDisplayIcon={app}\app\astrohomesuite.ico

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "Create a &Desktop shortcut"; GroupDescription: "Additional icons:"
Name: "addpath"; Description: "Add AstroHome Suite (AHS) CLI ('astrohomesuite') to User PATH"; GroupDescription: "Environment & Extras:"
Name: "extras"; Description: "Install optional Python scientific extras (astropy, numpy, Pillow, tifffile) after setup"; GroupDescription: "Environment & Extras:"

[Files]
Source: "..\app\*"; DestDir: "{app}\app"; Excludes: "config.json"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "..\app\config.json"; DestDir: "{app}\app"; Flags: onlyifdoesntexist
Source: "..\runtime\python\*"; DestDir: "{app}\runtime\python"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "..\install\*"; DestDir: "{app}\install"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "..\requirements-extras.txt"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{group}\AstroHome Suite (AHS) V 2.0"; Filename: "{app}\runtime\python\pythonw.exe"; Parameters: """{app}\app\desktop_gui.py"""; WorkingDir: "{app}\app"; IconFilename: "{app}\app\astrohomesuite.ico"; IconIndex: 0
Name: "{group}\AstroHome Suite (AHS) CLI (Dry-Run & Sync)"; Filename: "{app}\runtime\python\python.exe"; Parameters: """{app}\app\cli_runner.py"" --task all --dry-run"; WorkingDir: "{app}\app"; IconFilename: "{app}\app\astrohomesuite.ico"; IconIndex: 0
Name: "{group}\Install Optional Python Extras"; Filename: "powershell.exe"; Parameters: "-NoLogo -NoProfile -ExecutionPolicy Bypass -File ""{app}\install\install_extras.ps1"" -InstallDir ""{app}"""; WorkingDir: "{app}"
Name: "{autodesktop}\AstroHome Suite (AHS) V 2.0"; Filename: "{app}\runtime\python\pythonw.exe"; Parameters: """{app}\app\desktop_gui.py"""; WorkingDir: "{app}\app"; Tasks: desktopicon; IconFilename: "{app}\app\astrohomesuite.ico"; IconIndex: 0

[Run]
Filename: "powershell.exe"; Parameters: "-NoLogo -NoProfile -ExecutionPolicy Bypass -File ""{app}\install\install_extras.ps1"" -InstallDir ""{app}"""; Tasks: extras; StatusMsg: "Bootstrapping pip and installing optional Astropy/NumPy/Pillow extras..."
Filename: "{app}\runtime\python\pythonw.exe"; Parameters: """{app}\app\desktop_gui.py"""; WorkingDir: "{app}\app"; Description: "Launch AstroHome Suite (AHS) Desktop App"; Flags: nowait postinstall skipifsilent
