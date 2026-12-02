; Inno Setup 6 – инсталатор за ErpNet Фискален Агент + вграден ErpNet.FP
; Компилиране:  iscc /DAppVersion=1.0.0 /DErpNetVersion=1.1.0.1694 packaging\installer.iss
; Очаква: dist\ErpNetFiscalAgent\ (PyInstaller) и vendor\ErpNet.FP.Setup.msi (packaging\fetch_erpnet.py)

#ifndef AppVersion
  #define AppVersion "1.0.0"
#endif
#ifndef ErpNetVersion
  #define ErpNetVersion "1.1.0.1694"
#endif
#define AppName "ErpNet Фискален Агент"
#define AppExe "ErpNetFiscalAgent.exe"
#define AppPublisher "Devixa"
#define ErpNetDisplayName "ErpNet.FP - Fiscal Print Server"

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
; ErpNet.FP се инсталира като Windows услуга → нужни са администраторски права
PrivilegesRequired=admin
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
SetupLogging=yes

[Languages]
Name: "bg"; MessagesFile: "compiler:Languages\Bulgarian.isl"
Name: "en"; MessagesFile: "compiler:Default.isl"

[CustomMessages]
bg.AutoStart=Стартирай автоматично с Windows (препоръчително)
en.AutoStart=Start automatically with Windows (recommended)
bg.Startup=Стартиране:
en.Startup=Startup:
bg.Components=Компоненти:
en.Components=Components:
bg.InstallErpNet=Инсталирай ErpNet.FP {#ErpNetVersion} (сървърът, който говори с касовите апарати)
en.InstallErpNet=Install ErpNet.FP {#ErpNetVersion} (the server that talks to the fiscal printers)
bg.InstallingErpNet=Инсталиране на ErpNet.FP {#ErpNetVersion}…
en.InstallingErpNet=Installing ErpNet.FP {#ErpNetVersion}…
bg.ErpNetFailed=ErpNet.FP не можа да се инсталира (код %1).%nПодробности: %2%n%nМожете да го инсталирате ръчно от github.com/erpnet/ErpNet.FP/releases
en.ErpNetFailed=ErpNet.FP could not be installed (code %1).%nDetails: %2%n%nYou can install it manually from github.com/erpnet/ErpNet.FP/releases
bg.RemoveErpNet=Да се премахне ли и ErpNet.FP (сървърът за касовите апарати)?%n%nИзберете „Не“, ако друга програма на този компютър също печата през него.
en.RemoveErpNet=Remove ErpNet.FP (the fiscal print server) as well?%n%nChoose "No" if another program on this computer also prints through it.
bg.Launch=Стартирай {#AppName}
en.Launch=Launch {#AppName}

[Tasks]
Name: "erpnet"; Description: "{cm:InstallErpNet}"; GroupDescription: "{cm:Components}"; Check: ErpNetNeedsInstall
Name: "autostart"; Description: "{cm:AutoStart}"; GroupDescription: "{cm:Startup}"
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked

[Files]
Source: "..\dist\ErpNetFiscalAgent\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "..\vendor\ErpNet.FP.Setup.msi"; DestDir: "{tmp}"; Flags: deleteafterinstall; Tasks: erpnet

[Icons]
Name: "{group}\{#AppName}"; Filename: "{app}\{#AppExe}"
Name: "{group}\ErpNet.FP админ панел"; Filename: "http://localhost:8001/"
Name: "{group}\{cm:UninstallProgram,{#AppName}}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\{#AppExe}"; Tasks: desktopicon

[Registry]
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; \
  ValueName: "ErpNetFiscalAgent"; ValueData: """{app}\{#AppExe}"" --minimized"; \
  Flags: uninsdeletevalue; Tasks: autostart

[Run]
; Защитна стена: входящи UDP 47800 (откриване на Raspberry Pi приемниците на бутоните)
Filename: "{sys}\netsh.exe"; Parameters: "advfirewall firewall delete rule name=""ErpNet Fiscal Agent"""; Flags: runhidden
Filename: "{sys}\netsh.exe"; Parameters: "advfirewall firewall add rule name=""ErpNet Fiscal Agent"" dir=in action=allow program=""{app}\{#AppExe}"" enable=yes profile=private,domain"; Flags: runhidden
Filename: "{app}\{#AppExe}"; Description: "{cm:Launch}"; Flags: nowait postinstall skipifsilent runasoriginaluser

[UninstallRun]
Filename: "{sys}\taskkill.exe"; Parameters: "/F /IM {#AppExe}"; Flags: runhidden; RunOnceId: "KillAgent"
Filename: "{sys}\netsh.exe"; Parameters: "advfirewall firewall delete rule name=""ErpNet Fiscal Agent"""; Flags: runhidden; RunOnceId: "DelFirewall"

[UninstallDelete]
; Настройките в %APPDATA%\ErpNetFiscalAgent остават (токен, журнал на УНП)
Type: filesandordirs; Name: "{app}"

[Code]
const
  UninstallKey = 'SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall';

{ Намира инсталирания ErpNet.FP в списъка с програми. Връща ProductCode (име на ключа) и версията. }
function FindErpNetIn(RootKey: Integer; var ProductCode, Version: String): Boolean;
var
  Names: TArrayOfString;
  I: Integer;
  Name: String;
begin
  Result := False;
  if not RegGetSubkeyNames(RootKey, UninstallKey, Names) then Exit;
  for I := 0 to GetArrayLength(Names) - 1 do
  begin
    if RegQueryStringValue(RootKey, UninstallKey + '\' + Names[I], 'DisplayName', Name) and
       (Name = '{#ErpNetDisplayName}') then
    begin
      ProductCode := Names[I];
      RegQueryStringValue(RootKey, UninstallKey + '\' + Names[I], 'DisplayVersion', Version);
      Result := True;
      Exit;
    end;
  end;
end;

function FindErpNet(var ProductCode, Version: String): Boolean;
begin
  Result := FindErpNetIn(HKLM64, ProductCode, Version) or FindErpNetIn(HKLM32, ProductCode, Version);
end;

{ Сравнява версии "1.1.0.1694": -1 ако A < B, 0 ако равни, 1 ако A > B }
function CompareVersions(A, B: String): Integer;
var
  PA, PB, NA, NB: Integer;
begin
  Result := 0;
  while (Result = 0) and ((A <> '') or (B <> '')) do
  begin
    PA := Pos('.', A);
    PB := Pos('.', B);
    if PA = 0 then begin NA := StrToIntDef(A, 0); A := ''; end
    else begin NA := StrToIntDef(Copy(A, 1, PA - 1), 0); Delete(A, 1, PA); end;
    if PB = 0 then begin NB := StrToIntDef(B, 0); B := ''; end
    else begin NB := StrToIntDef(Copy(B, 1, PB - 1), 0); Delete(B, 1, PB); end;
    if NA < NB then Result := -1
    else if NA > NB then Result := 1;
  end;
end;

{ Задачата "Инсталирай ErpNet.FP" се показва само ако липсва или е по-стар от вградения }
function ErpNetNeedsInstall: Boolean;
var
  Code, Ver: String;
begin
  Result := (not FindErpNet(Code, Ver)) or (CompareVersions(Ver, '{#ErpNetVersion}') < 0);
end;

procedure InstallErpNet;
var
  ResultCode: Integer;
  LogFile: String;
begin
  LogFile := ExpandConstant('{commonappdata}\ErpNetFiscalAgent\erpnet-install.log');
  ForceDirectories(ExtractFileDir(LogFile));
  WizardForm.StatusLabel.Caption := CustomMessage('InstallingErpNet');
  if (not Exec('msiexec.exe',
        '/i "' + ExpandConstant('{tmp}\ErpNet.FP.Setup.msi') + '" /qn /norestart /l*v "' + LogFile + '"',
        '', SW_HIDE, ewWaitUntilTerminated, ResultCode)) or
     ((ResultCode <> 0) and (ResultCode <> 3010)) then
  begin
    Log('ErpNet.FP msiexec failed: ' + IntToStr(ResultCode));
    SuppressibleMsgBox(FmtMessage(CustomMessage('ErpNetFailed'), [IntToStr(ResultCode), LogFile]),
      mbError, MB_OK, IDOK);
  end
  else
    Log('ErpNet.FP installed, code ' + IntToStr(ResultCode));
end;

procedure CurStepChanged(CurStep: TSetupStep);
begin
  if (CurStep = ssPostInstall) and WizardIsTaskSelected('erpnet') then
    InstallErpNet;
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  Code, Ver: String;
  ResultCode: Integer;
begin
  if (CurUninstallStep = usUninstall) and FindErpNet(Code, Ver) then
    if SuppressibleMsgBox(CustomMessage('RemoveErpNet'), mbConfirmation, MB_YESNO or MB_DEFBUTTON2, IDNO) = IDYES then
    begin
      Exec('msiexec.exe', '/x ' + Code + ' /qn /norestart', '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
      Log('ErpNet.FP uninstall code ' + IntToStr(ResultCode));
    end;
end;
