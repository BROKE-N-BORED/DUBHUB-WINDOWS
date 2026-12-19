; Canonical-route alternative: Inno Setup script for the
; PyInstaller output of windows\DUBHUB.spec (build on Windows with
; Inno Setup 6, free from jrsoftware.org). The shipped Dec 18
; installer used the equivalent NSIS script (windows\dubhub.nsi)
; because Inno Setup cannot run in the Linux build VM; both scripts
; describe the same install: per-user, app + icon + shortcuts +
; uninstaller, watcher task created by the app's own code, user
; data folder never touched.

[Setup]
AppName=DUBHUB
AppVersion=2.4.2
AppPublisher=Broke n' Bored Studio
DefaultDirName={localappdata}\Programs\DUBHUB
PrivilegesRequired=lowest
OutputBaseFilename=DUBHUB-Setup-v2.4.2
SetupIconFile=icon.ico
UninstallDisplayIcon={app}\icon.ico
Compression=lzma2
SolidCompression=yes

[Files]
Source: "dist\DUBHUB\*"; DestDir: "{app}"; \
  Flags: recursesubdirs createallsubdirs

[Icons]
Name: "{group}\DUBHUB"; Filename: "{app}\DUBHUB.exe"; \
  IconFilename: "{app}\icon.ico"
Name: "{autodesktop}\DUBHUB"; Filename: "{app}\DUBHUB.exe"; \
  IconFilename: "{app}\icon.ico"

[Run]
; The watcher task, created by the app's own install step (task
; starts disabled on a fresh install; Settings turns it on).
Filename: "{app}\DUBHUB.exe"; Parameters: "--firstrun-install"; \
  Flags: runhidden waituntilterminated

[UninstallRun]
Filename: "{app}\DUBHUB.exe"; Parameters: "--firstrun-uninstall"; \
  Flags: runhidden waituntilterminated
; NOTE: {localappdata}\agent-farm (the records/database) is kept.
