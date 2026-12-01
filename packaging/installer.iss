; Inno Setup 6 – инсталатор за ErpNet Фискален Агент
; Компилиране:  iscc /DAppVersion=1.0.0 packaging\installer.iss
; Очаква PyInstaller резултата в dist\ErpNetFiscalAgent\

#ifndef AppVersion
  #define AppVersion "1.0.0"
#endif
#define AppName "ErpNet Фискален Агент"
#define AppExe "ErpNetFiscalAgent.exe"
#define AppPublisher "Devixa"

[Setup]
AppId={{6B2F3E8A-5C1D-4E7B-9A3F-2D8C4B1E7F60}
AppName={#AppName}
AppVersion={#AppVersion}
AppVerName={#AppName} {#AppVersion}
AppPublisher={#AppPublisher}
AppPublisherURL=https://github.com/stoicho88/erpnet-fiscal-agent
DefaultDirName={autopf}\ErpNetFiscalAgent
DefaultGroupName={#AppName}
DisableProgramGroupPage=yes
; Без администраторски права по подразбиране (инсталира за текущия потребител);
; потребителят може да избере "за всички" в диалога
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
OutputDir=..\dist\installer
OutputBaseFilename=ErpNetFiscalAgent-Setup-{#AppVersion}
SetupIconFile=..\assets\icon.ico
UninstallDisplayIcon={app}\{#AppExe}
WizardStyle=modern
Compression=lzma2/max
SolidCompression=yes
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0
CloseApplications=force
RestartApplications=no

[Languages]
Name: "bg"; MessagesFile: "compiler:Languages\Bulgarian.isl"
Name: "en"; MessagesFile: "compiler:Default.isl"

[CustomMessages]
bg.AutoStart=Стартирай автоматично с Windows (препоръчително)
en.AutoStart=Start automatically with Windows (recommended)
bg.Startup=Стартиране:
en.Startup=Startup:
bg.GetErpNet=Отвори страницата за изтегляне на ErpNet.FP (нужен е за връзка с касовия апарат)
en.GetErpNet=Open the ErpNet.FP download page (required to talk to the fiscal printer)
bg.Launch=Стартирай {#AppName}
en.Launch=Launch {#AppName}

[Tasks]
Name: "autostart"; Description: "{cm:AutoStart}"; GroupDescription: "{cm:Startup}"
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked

[Files]
Source: "..\dist\ErpNetFiscalAgent\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\{#AppName}"; Filename: "{app}\{#AppExe}"
Name: "{group}\{cm:UninstallProgram,{#AppName}}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\{#AppExe}"; Tasks: desktopicon

[Registry]
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; \
  ValueName: "ErpNetFiscalAgent"; ValueData: """{app}\{#AppExe}"" --minimized"; \
  Flags: uninsdeletevalue; Tasks: autostart

[Run]
Filename: "{app}\{#AppExe}"; Description: "{cm:Launch}"; Flags: nowait postinstall skipifsilent
Filename: "https://github.com/erpnet/ErpNet.FP/releases"; Description: "{cm:GetErpNet}"; \
  Flags: shellexec postinstall skipifsilent unchecked; Check: not ErpNetInstalled

[UninstallRun]
Filename: "{sys}\taskkill.exe"; Parameters: "/F /IM {#AppExe}"; Flags: runhidden; RunOnceId: "KillAgent"

[UninstallDelete]
; Настройките в %APPDATA%\ErpNetFiscalAgent остават (токен, журнал на УНП) – изтриват се ръчно при нужда
Type: filesandordirs; Name: "{app}"

[Code]
function ErpNetInstalled: Boolean;
begin
  { ErpNet.FP се инсталира като Windows услуга }
  Result := RegKeyExists(HKLM, 'SYSTEM\CurrentControlSet\Services\ErpNetFPServer') or
            DirExists(ExpandConstant('{commonpf}\ErpNet.FP')) or
            DirExists(ExpandConstant('{commonpf32}\ErpNet.FP'));
end;
