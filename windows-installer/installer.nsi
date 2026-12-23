; AI Copper Maker — Windows installer.
;
; Built with NSIS (makensis). Not a self-contained app bundle: it copies the
; app's source (Python backend + HTML/JS frontend) into a per-user install
; directory and creates shortcuts. First real launch still needs
; install-windows.ps1 to be run once (installs Ollama, sets up the Python
; venv, pulls a model) — this installer offers to run it automatically at
; the end, same as any normal Windows installer's "Launch now" checkbox.
;
; Expects two command-line defines from the build script (build.sh):
;   /DSTAGE_DIR="<path to staged app source>"   (built via `git ls-files` so
;                                                 no personal data/secrets
;                                                 ever end up in the package)
;   /DAPP_VERSION="1.1.0"
;
; CI builds the .exe, then installs and uninstalls it on Windows.

!ifndef STAGE_DIR
  !error "STAGE_DIR must be defined, e.g. makensis /DSTAGE_DIR=path /DAPP_VERSION=1.1.0 installer.nsi"
!endif
!ifndef APP_VERSION
  !define APP_VERSION "1.1.0"
!endif

!include "MUI2.nsh"

; Used by both the installer (shortcuts of older versions) and the uninstaller.
!macro RemoveShortcuts NAME
  Delete "$SMPROGRAMS\${NAME}\${NAME}.lnk"
  Delete "$SMPROGRAMS\${NAME}\First-Time Setup.lnk"
  Delete "$SMPROGRAMS\${NAME}\Uninstall.lnk"
  RMDir "$SMPROGRAMS\${NAME}"
  Delete "$DESKTOP\${NAME}.lnk"
!macroend

Name "AI Copper Maker"
OutFile "dist\AI-Copper-Maker-Setup.exe"
Unicode true

; Per-user install under %LOCALAPPDATA% — no admin rights needed to install
; or run. The app writes its own data (conversations, config, account
; credentials) into the same directory as the code, so it must be writable
; by the current user without elevation, the same way the Linux/macOS
; install (a plain user-owned checkout) works.
RequestExecutionLevel user
InstallDir "$LOCALAPPDATA\Programs\AI-Copper-Maker"
InstallDirRegKey HKCU "Software\LLM-Coder" "InstallDir"

VIProductVersion "${APP_VERSION}.0"
VIAddVersionKey "ProductName" "AI Copper Maker"
VIAddVersionKey "FileVersion" "${APP_VERSION}.0"
VIAddVersionKey "ProductVersion" "${APP_VERSION}.0"
VIAddVersionKey "LegalCopyright" "CopperArch"
VIAddVersionKey "FileDescription" "AI Copper Maker installer"

!define MUI_ABORTWARNING
!define MUI_FINISHPAGE_RUN "$INSTDIR\install-windows.bat"
!define MUI_FINISHPAGE_RUN_TEXT "Run first-time setup now (installs Ollama, downloads a model, sets up Python — opens a console window)"
!define MUI_FINISHPAGE_RUN_NOTCHECKED

!insertmacro MUI_PAGE_LICENSE "${STAGE_DIR}\LICENSE"
!insertmacro MUI_PAGE_DIRECTORY
!insertmacro MUI_PAGE_INSTFILES
!insertmacro MUI_PAGE_FINISH

!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES

!insertmacro MUI_LANGUAGE "English"

Section "AI Copper Maker (required)" SecMain
  SectionIn RO
  SetOutPath "$INSTDIR"
  File /r "${STAGE_DIR}\*.*"

  WriteRegStr HKCU "Software\LLM-Coder" "InstallDir" "$INSTDIR"
  WriteUninstaller "$INSTDIR\Uninstall.exe"

  !insertmacro RemoveShortcuts "LLM Coder"
  CreateDirectory "$SMPROGRAMS\AI Copper Maker"
  CreateShortCut "$SMPROGRAMS\AI Copper Maker\AI Copper Maker.lnk" "$INSTDIR\launch-windows.bat" "" "$INSTDIR\launch-windows.bat" 0
  CreateShortCut "$SMPROGRAMS\AI Copper Maker\First-Time Setup.lnk" "$INSTDIR\install-windows.bat" "" "$INSTDIR\install-windows.bat" 0
  CreateShortCut "$SMPROGRAMS\AI Copper Maker\Uninstall.lnk" "$INSTDIR\Uninstall.exe"
  CreateShortCut "$DESKTOP\AI Copper Maker.lnk" "$INSTDIR\launch-windows.bat" "" "$INSTDIR\launch-windows.bat" 0
SectionEnd

Section "Uninstall"
  MessageBox MB_YESNO|MB_ICONQUESTION \
    "This will delete the AI Copper Maker program folder, which also holds your saved conversations, email/calendar accounts, skills, and settings (they live alongside the code, the same way the Linux/macOS install works).$\n$\nMake sure AI Copper Maker isn't currently running (close its console window / the browser tab won't stop the backend), then continue to delete everything?" \
    /SD IDYES IDYES +2
  Abort

  RMDir /r "$INSTDIR"
  !insertmacro RemoveShortcuts "AI Copper Maker"
  !insertmacro RemoveShortcuts "LLM Coder"
  DeleteRegKey HKCU "Software\LLM-Coder"
SectionEnd
