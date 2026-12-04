; Inno Setup 6 script. Packages the PyInstaller output (Python runtime + libraries + MT5 bridge + UI) - no Python or Node needed.
#ifndef AppVersion
  #define AppVersion "1.0.0"
#endif

[Setup]
AppId={{6F1E2A44-52A1-4C7B-9D34-3C7D5B1A9E01}
AppName=Exness MT5 Trader
AppVersion={#AppVersion}
AppPublisher=Independent
DefaultDirName={autopf}\ExnessTrader
DefaultGroupName=Exness MT5 Trader
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
OutputDir=Output
OutputBaseFilename=ExnessTrader-Setup-{#AppVersion}
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
InfoBeforeFile=RISK_DISCLOSURE.txt
UninstallDisplayName=Exness MT5 Trader
DisableProgramGroupPage=yes

[Files]
Source: "..\dist\ExnessTrader\*"; DestDir: "{app}"; Flags: recursesubdirs ignoreversion
Source: "MicrosoftEdgeWebview2Setup.exe"; DestDir: "{tmp}"; Flags: deleteafterinstall skipifsourcedoesntexist

[Icons]
Name: "{group}\Exness MT5 Trader"; Filename: "{app}\ExnessTrader.exe"
Name: "{group}\Exness MT5 Trader (offline simulator)"; Filename: "{app}\ExnessTrader.exe"; Parameters: "--simulator"
Name: "{autodesktop}\Exness MT5 Trader"; Filename: "{app}\ExnessTrader.exe"; Tasks: desktopicon

[Tasks]
Name: "desktopicon"; Description: "Create a desktop shortcut"; Flags: unchecked

[Run]
; Edge WebView2 runtime renders the window; installed silently only when missing (Windows 11 already has it)
Filename: "{tmp}\MicrosoftEdgeWebview2Setup.exe"; Parameters: "/silent /install"; StatusMsg: "Installing Microsoft Edge WebView2 runtime..."; Check: NeedsWebView2; Flags: skipifdoesntexist
Filename: "{app}\ExnessTrader.exe"; Description: "Start Exness MT5 Trader"; Flags: nowait postinstall skipifsilent

[Code]
function NeedsWebView2: Boolean;
var v: String;
begin
  Result := not (RegQueryStringValue(HKLM, 'SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}', 'pv', v) or
                 RegQueryStringValue(HKCU, 'Software\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}', 'pv', v));
  if not Result then Result := (v = '') or (v = '0.0.0.0');
end;

[UninstallDelete]
; user data (settings, audit database) lives in %APPDATA%\ExnessTrader and is intentionally kept on uninstall
Type: filesandordirs; Name: "{app}"
