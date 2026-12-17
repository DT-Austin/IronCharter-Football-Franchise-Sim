@echo off
REM Iron Charter EXE builder - double-click me. Needs Python 3.13 (py launcher).
REM Final layout: IronCharter\IronCharter.exe right beside this file - no
REM dist folder to click through. IronCharter.exe is the ONLY loose file;
REM everything else lives in game-data\ saves\ mods\ voices\ docs\ folders.
REM Zip the IronCharter folder as-is for itch.io / GitHub releases.
REM Rebuilding preserves your saves\, mods\ and voices\ inside IronCharter\.
cd /d "%~dp0"
echo Installing build tools into Python 3.13...
py -3.13 -m pip install --upgrade pyinstaller pywebview kokoro-onnx==0.6.1
if errorlevel 1 goto fail
echo Building IronCharter.exe (a few minutes)...
py -3.13 -m PyInstaller --noconfirm --distpath .build-tmp --workpath .build-tmp-work IronCharter.spec
if errorlevel 1 goto fail

REM --- Move the built game up to .\IronCharter (no dist nesting) ---
REM Replace exe + game-data only; saves/mods/voices already there survive.
if not exist "IronCharter" mkdir "IronCharter"
if exist "IronCharter\IronCharter.exe" del /q "IronCharter\IronCharter.exe"
if exist "IronCharter\game-data" rmdir /s /q "IronCharter\game-data"
robocopy ".build-tmp\IronCharter" "IronCharter" /e /xd "%CD%\IronCharter\saves" "%CD%\IronCharter\mods" "%CD%\IronCharter\voices" >nul
if errorlevel 8 goto fail
rmdir /s /q ".build-tmp" 2>nul
rmdir /s /q ".build-tmp-work" 2>nul

REM --- Player-facing folders beside the EXE ---
for %%D in (saves mods voices docs) do if not exist "IronCharter\%%D" mkdir "IronCharter\%%D"
copy /y README.md "IronCharter\docs\" >nul
copy /y docs\MODDING.md docs\VOICES.md docs\BUILD-EXE.md "IronCharter\docs\" >nul
if not exist "IronCharter\mods\load-order.txt" (
  xcopy /e /i /y mods "IronCharter\mods" >nul
)

REM --- Verify: root holds IronCharter.exe + folders, nothing else ---
set BAD=
for %%F in ("IronCharter\*") do if /i not "%%~nxF"=="IronCharter.exe" set BAD=%%~nxF
if defined BAD (
  echo LAYOUT CHECK FAILED: loose file in root: %BAD%
  goto fail
)
echo.
echo DONE. Your game:
echo   IronCharter\
echo     IronCharter.exe   ^<-- only loose file, double-click to play
tree /a "IronCharter" | findstr /v /c:"No subfolders"
echo Copy your voices model files into IronCharter\voices\ for the real show cast.
echo To publish: zip the IronCharter folder and upload that.
explorer IronCharter
pause
exit /b 0
:fail
echo BUILD FAILED - screenshot this window and send it to Atlas.
pause
exit /b 1
