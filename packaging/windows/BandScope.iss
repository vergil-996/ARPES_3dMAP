; BandScope per-user installer.
; Build examples:
;   ISCC.exe /DAppVersion=2.4.0 /DBuildFlavor=CPU BandScope.iss
;   ISCC.exe /DAppVersion=2.4.0 /DBuildFlavor=NVIDIA BandScope.iss

#ifndef AppVersion
  #define AppVersion "2.4.0"
#endif

#ifndef BuildFlavor
  #define BuildFlavor "CPU"
#endif

#if BuildFlavor == "NVIDIA"
  #define AppExeName "BandScope_NVIDIA.exe"
  #define SourceDir "..\..\dist\BandScope_NVIDIA"
#else
  #define AppExeName "BandScope.exe"
  #define SourceDir "..\..\dist\BandScope"
#endif

[Setup]
AppId={{C27AF165-8849-4704-A56F-69C63C6C2821}
AppName=BandScope
AppVersion={#AppVersion}
AppVerName=BandScope {#AppVersion} ({#BuildFlavor})
AppPublisher=vergil-996
AppPublisherURL=https://github.com/vergil-996/ARPES_3dMAP
AppSupportURL=https://github.com/vergil-996/ARPES_3dMAP/issues
AppUpdatesURL=https://github.com/vergil-996/ARPES_3dMAP/releases
DefaultDirName={localappdata}\Programs\BandScope
DisableDirPage=auto
UsePreviousAppDir=yes
DefaultGroupName=BandScope
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
OutputDir=..\..\release
OutputBaseFilename=BandScope-{#AppVersion}-Windows-x64-{#BuildFlavor}-Setup
SetupIconFile=..\..\assets\app.ico
UninstallDisplayIcon={app}\{#AppExeName}
Compression=lzma2/ultra64
SolidCompression=yes
WizardStyle=modern
CloseApplications=yes
RestartApplications=no
VersionInfoVersion={#AppVersion}.0
VersionInfoProductName=BandScope
VersionInfoProductVersion={#AppVersion}.0
VersionInfoCompany=vergil-996
VersionInfoDescription=BandScope multidimensional ARPES visualization and analysis workbench

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式"; GroupDescription: "附加快捷方式："; Flags: unchecked

[InstallDelete]
; PyInstaller onedir dependencies live below _internal.  Removing that exact
; generated directory prevents stale CPU/GPU libraries surviving a flavor
; switch while leaving user-created files elsewhere untouched.
Type: filesandordirs; Name: "{app}\_internal"
Type: files; Name: "{app}\BandScope.exe"
Type: files; Name: "{app}\BandScope_NVIDIA.exe"
Type: files; Name: "{app}\ARPES_3dMAP_v2.exe"
Type: files; Name: "{app}\ARPES_3dMAP_v2_NVIDIA.exe"

[Files]
; Never ship or register user files for removal, even after a local smoke run.
Source: "{#SourceDir}\*"; DestDir: "{app}"; Excludes: "\UserData,\UserData\*,\Cache,\Cache\*,\.bandscope-*,\.bandscope-*\*"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\BandScope"; Filename: "{app}\{#AppExeName}"; WorkingDir: "{app}"
Name: "{autodesktop}\BandScope"; Filename: "{app}\{#AppExeName}"; WorkingDir: "{app}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#AppExeName}"; Description: "启动 BandScope"; WorkingDir: "{app}"; Flags: nowait postinstall skipifsilent

[Code]
function PlainReceiptDirectory(const Folder: String): Boolean;
var
  Info: TFindRec;
begin
  Result := False;
  if not DirExists(Folder) then
    if not CreateDir(Folder) then Exit;
  if FindFirst(Folder, Info) then
  begin
    { FILE_ATTRIBUTE_REPARSE_POINT includes symlinks and directory junctions. }
    Result := (Info.Attributes and $400) = 0;
    FindClose(Info);
  end;
end;

procedure RecordSuccessfulUpdate;
var
  Id, Base, Folder, Receipt, SourceExe: String;
  Lines: TArrayOfString;
  Info: TFindRec;
  I: Integer;
begin
  { Only a download ID may come from the command line, never a write path. }
  Id := ExpandConstant('{param:BandScopeUpdate|}');
  if Length(Id) <> 32 then Exit;
  for I := 1 to Length(Id) do
    if Pos(Copy(Id, I, 1), '0123456789abcdef') = 0 then Exit;
  Base := ExpandConstant('{localappdata}\BandScope');
  if not PlainReceiptDirectory(Base) then Exit;
  Folder := Base + '\installation-receipts';
  if not PlainReceiptDirectory(Folder) then Exit;
  Receipt := Folder + '\' + Id + '.ini';
  if FindFirst(Receipt + '*', Info) then
  begin
    FindClose(Info);
    Exit;
  end;
  SourceExe := ExpandConstant('{srcexe}');
  SetArrayLength(Lines, 9);
  Lines[0] := '[installed]';
  Lines[1] := 'id=' + Id;
  Lines[2] := 'version={#AppVersion}';
  Lines[3] := 'flavor={#BuildFlavor}';
  Lines[4] := 'directory=' + ExpandConstant('{app}');
  Lines[5] := 'executable={#AppExeName}';
  Lines[6] := 'source=' + SourceExe;
  Lines[7] := 'sha256=' + GetSHA256OfFile(SourceExe);
  Lines[8] := 'executable_sha256=' + GetSHA256OfFile(ExpandConstant('{app}\{#AppExeName}'));
  if SaveStringsToUTF8File(Receipt + '.tmp', Lines, False) then
    RenameFile(Receipt + '.tmp', Receipt);
end;

procedure CurStepChanged(CurStep: TSetupStep);
begin
  if CurStep = ssDone then
    try
      RecordSuccessfulUpdate;
    except
      Log('Update receipt unavailable. The download will be kept.');
    end;
end;
