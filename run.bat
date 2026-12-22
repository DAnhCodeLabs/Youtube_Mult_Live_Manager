@echo off
setlocal DisableDelayedExpansion
pushd "%~dp0" || exit /b 1
rem Every runtime lives inside this project; nothing is installed into Windows.
".venv\Scripts\python.exe" -c "import encodings" >nul 2>&1
if errorlevel 1 goto setup
if not exist ".venv\Scripts\pythonw.exe" goto setup
if not exist ".runtime\qt-python310\pythonw.exe" goto setup
goto launch

:setup
set "BOOT=.runtime\backend-python312\python.exe"
if not exist "%BOOT%" set "BOOT=.runtime\qt-python310\python.exe"
if not exist "%BOOT%" call :bootstrap || goto failed
"%BOOT%" -I dev.py setup
if errorlevel 1 goto failed

:launch
start "" ".venv\Scripts\pythonw.exe" "%~dp0dev.py" launch %*
if errorlevel 1 goto failed
popd
exit /b 0

:bootstrap
rem First run on a clean checkout: fetch the pinned PSF package with Windows'
rem own curl/tar. dev.py re-verifies the SHA-256 and Authenticode signature.
set "PKG=.runtime\python-3.12.10.nupkg"
set "SHA=0eb85c2dfccccf1b17352de4c397f69194035b7d37149eacc16f1147d93de3b8"
if not exist ".runtime" mkdir ".runtime"
if not exist "%PKG%" curl.exe -fsSL -o "%PKG%" "https://www.nuget.org/api/v2/package/python/3.12.10" || exit /b 1
certutil -hashfile "%PKG%" SHA256 | findstr /i /x "%SHA%" >nul || (del "%PKG%" & exit /b 1)
if not exist ".runtime\backend-python312" mkdir ".runtime\backend-python312"
tar.exe -xf "%PKG%" -C ".runtime\backend-python312" --strip-components=1 tools || exit /b 1
set "BOOT=.runtime\backend-python312\python.exe"
exit /b 0

:failed
echo StreamNexa could not prepare or start its project-local runtime. Run run.bat again after checking the network.
pause
popd
exit /b 1
