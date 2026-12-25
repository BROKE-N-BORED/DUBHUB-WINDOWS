; DUBHUB for Windows -- NSIS installer (free toolchain, $0).
; Per-user install (no admin), app + icon + shortcuts + uninstaller,
; and the background-watcher Task Scheduler entry is created by the
; app's own install step (agent_farm.watcher.install_watcher), which
; writes the task DISABLED on a fresh install -- turning the watcher
; on stays one click in the app's Settings, exactly like Linux.
; The user's data folder (%LOCALAPPDATA%\agent-farm) is never
; touched by install or uninstall: records stay the user's.

!include "MUI2.nsh"

Name "DUBHUB"
OutFile "..\DUBHUB-Setup-v2.4.13.exe"
InstallDir "$LOCALAPPDATA\Programs\DUBHUB"
InstallDirRegKey HKCU "Software\BrokeNBored\DUBHUB" "InstallDir"
RequestExecutionLevel user
SetCompressor /SOLID zlib

!define MUI_ICON "icon.ico"
!define MUI_UNICON "icon.ico"
!insertmacro MUI_PAGE_WELCOME
!insertmacro MUI_PAGE_DIRECTORY
!insertmacro MUI_PAGE_INSTFILES
!insertmacro MUI_PAGE_FINISH
!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES
!insertmacro MUI_LANGUAGE "English"

Section "DUBHUB" SecMain
  SetOutPath "$INSTDIR"
  File /r "staging\DUBHUB\*.*"

  ; Shortcuts: the windowless runtime runs the app's own launcher.
  CreateDirectory "$SMPROGRAMS\DUBHUB"
  CreateShortCut "$SMPROGRAMS\DUBHUB\DUBHUB.lnk" \
    "$INSTDIR\pythonw.exe" '"$INSTDIR\app\run.py"' \
    "$INSTDIR\icon.ico" 0 SW_SHOWNORMAL "" "DUBHUB"
  CreateShortCut "$DESKTOP\DUBHUB.lnk" \
    "$INSTDIR\pythonw.exe" '"$INSTDIR\app\run.py"' \
    "$INSTDIR\icon.ico" 0 SW_SHOWNORMAL "" "DUBHUB"
  CreateShortCut "$SMPROGRAMS\DUBHUB\Uninstall DUBHUB.lnk" \
    "$INSTDIR\Uninstall.exe" "" "$INSTDIR\icon.ico"

  WriteUninstaller "$INSTDIR\Uninstall.exe"
  WriteRegStr HKCU "Software\BrokeNBored\DUBHUB" "InstallDir" "$INSTDIR"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\DUBHUB" \
    "DisplayName" "DUBHUB"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\DUBHUB" \
    "DisplayVersion" "2.4.13"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\DUBHUB" \
    "DisplayIcon" "$INSTDIR\icon.ico"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\DUBHUB" \
    "UninstallString" '"$INSTDIR\Uninstall.exe"'
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\DUBHUB" \
    "Publisher" "Broke n' Bored Studio"

  ; The watcher task, created by the app's own code (task starts
  ; disabled on a fresh install; Settings turns it on).
  ExecWait '"$INSTDIR\python.exe" "$INSTDIR\app\firstrun.py" install'
SectionEnd

Section "Uninstall"
  ; Remove the watcher task first (best effort), then the program.
  ExecWait '"$INSTDIR\python.exe" "$INSTDIR\app\firstrun.py" uninstall'
  Delete "$SMPROGRAMS\DUBHUB\DUBHUB.lnk"
  Delete "$SMPROGRAMS\DUBHUB\Uninstall DUBHUB.lnk"
  RMDir "$SMPROGRAMS\DUBHUB"
  Delete "$DESKTOP\DUBHUB.lnk"
  DeleteRegKey HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\DUBHUB"
  DeleteRegKey HKCU "Software\BrokeNBored\DUBHUB"
  RMDir /r "$INSTDIR"
  ; NOTE: %LOCALAPPDATA%\agent-farm (the records/database) is kept.
SectionEnd
