@echo off
REM start-launcher.bat — Run the VibeCoded Tools launcher (Windows)
REM
REM Run after first-install.bat has completed. Locates the built Tauri
REM .exe and starts it. We use `start` (not direct invocation) so the
REM launcher detaches from this cmd window and the window can close.
REM
REM Search paths cover:
REM   - dev-build:    launcher\src-tauri\target\release\vct-launcher-temp.exe
REM   - planned v1.0: launcher\src-tauri\target\release\vct-launcher.exe
REM   - debug build:  launcher\src-tauri\target\debug\vct-launcher-temp.exe
REM   - bundle:       launcher\src-tauri\target\release\bundle\nsis\*.exe
REM   - bundled:      launcher\dist\windows-x64\vct-launcher.exe
REM   - installed:    %LOCALAPPDATA%\Programs\VCT Launcher\vct-launcher.exe
REM
REM Frontend-embedded check (added 2026-04-28 mirror of bash version):
REM A release binary built without launcher\build\ populated will compile
REM fine but render "Could not connect to localhost" at startup because
REM no SvelteKit assets were embedded. We refuse to launch any such
REM binary by counting "_app/immutable/assets" string occurrences via
REM PowerShell's -SimpleMatch -Encoding Byte; threshold is >=5.
REM Background: regression at commit 5abb8cf, fix d576ad6.

setlocal
cd /d "%~dp0"

set "FOUND="
set "SKIPPED="

REM First-match-wins search through known binary locations. Each match
REM goes through _is_valid_binary (checks frontend-embedded asset refs).
REM If a candidate exists but lacks embedded frontend, we record it in
REM SKIPPED and continue probing.
call :probe "%~dp0launcher\src-tauri\target\release\vct-launcher.exe"
if not defined FOUND call :probe "%~dp0launcher\src-tauri\target\release\vct-launcher-temp.exe"
if not defined FOUND call :probe "%~dp0launcher\src-tauri\target\release\launcher.exe"
if not defined FOUND call :probe "%~dp0launcher\src-tauri\target\debug\vct-launcher-temp.exe"
if not defined FOUND call :probe "%~dp0launcher\dist\windows-x64\vct-launcher.exe"
if not defined FOUND call :probe "%LOCALAPPDATA%\Programs\VCT Launcher\vct-launcher.exe"

REM UPDATER-02: an update that ended between renaming the binaries aside
REM (vct-launcher.exe renamed to vct-launcher.exe.old-PID) and putting them back
REM leaves the bytes next to an empty canonical path. Put them back with the
REM one Python home for that rule (vco_lib.dist_binary_repair restore-backups:
REM only onto a MISSING canonical path, only for a pid that is gone), then
REM probe the dist slot again.
set "DIST_SLOT=%~dp0launcher\dist\windows-x64"
if not defined FOUND if exist "%DIST_SLOT%\vct-launcher.exe.old-*" if exist "%~dp0.venv\Scripts\python.exe" (
    "%~dp0.venv\Scripts\python.exe" -m vco_lib.dist_binary_repair restore-backups --dir "%DIST_SLOT%" --name vct-launcher.exe --name vct-hub.exe
    call :probe "%DIST_SLOT%\vct-launcher.exe"
)

if "%FOUND%"=="" (
    echo ERROR: launcher binary not found.
    echo.
    if exist "%DIST_SLOT%\vct-launcher.exe.old-*" (
        echo An interrupted update left the launcher as %DIST_SLOT%\vct-launcher.exe.old-^<number^>.
        echo If an update is still running, wait for it to finish. Otherwise restore it from
        echo a terminal in this folder with ONE of:
        echo   git checkout HEAD -- launcher/dist/windows-x64/
        echo   .venv\Scripts\python.exe install.py --update
        echo.
        goto :interrupted_update
    )
    if defined SKIPPED (
        echo Skipped broken binary/binaries ^(no embedded frontend^):
        echo %SKIPPED%
        echo.
        echo Rebuild with: bash scripts\build-bundled-launcher.sh
        echo.
    )
    echo Run first-install.bat first to set up VibeCoded Tools.
    echo If you already did, the launcher binary may not have been built yet.
    echo Build it manually:
    echo   cd launcher
    echo   npm ci
    echo   npx tauri build --no-bundle
    echo.
    pause
    exit /b 1
)

REM `start "" ...`: the empty string is the WINDOW TITLE arg required
REM by `start` when the path is quoted; without it, cmd interprets the
REM quoted path as the title and doesn't actually launch anything.
REM This is a known Windows cmd gotcha.
start "" "%FOUND%" %*
exit /b 0

REM Top-level on purpose: an `exit /b 1` inside a NESTED if-block loses its
REM exit code in cmd (the caller saw 0 on the interrupted-update path).
:interrupted_update
pause
exit /b 1

REM ─── helpers ────────────────────────────────────────────────────────────
:probe
REM %~1 = candidate exe path
if not exist "%~1" goto :eof
REM Count occurrences of the SvelteKit asset path in the binary via the
REM shared helper at scripts/lib/asset-ref-count.ps1 (DEDUP-15, v0.2.53
REM Track H + Track A). If the count is >=5 (the canonical
REM VCT_ASSET_REF_MIN), treat the binary as healthy. If <5, log to
REM SKIPPED and keep probing.
REM
REM The helper sources its marker substring + threshold from a single
REM PowerShell module — the bash sibling asset-ref-count.sh uses the
REM SAME marker. Pre-DEDUP-15 the marker was duplicated inline in 4
REM places (start-launcher.bat, first-install.bat, and the .sh
REM siblings); a copy-paste drift in any one of them silently
REM mis-classified embedded vs non-embedded launcher binaries.
set "PROBE_PATH=%~1"
set "PROBE_COUNT="
for /f "usebackq tokens=*" %%C in (`powershell -NoProfile -ExecutionPolicy Bypass -Command ". '%~dp0scripts\lib\asset-ref-count.ps1'; Get-AssetRefCount -Path '%PROBE_PATH:'=''%'"`) do set "PROBE_COUNT=%%C"
if not defined PROBE_COUNT set "PROBE_COUNT=0"
if %PROBE_COUNT% GEQ 5 (
    set "FOUND=%~1"
) else (
    echo WARNING: %~1 has no embedded frontend ^(found %PROBE_COUNT% asset refs, expected ^>=5^) — skipping.
    set "SKIPPED=%SKIPPED% %~1"
)
goto :eof
