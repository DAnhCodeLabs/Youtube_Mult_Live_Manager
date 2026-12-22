@echo off
setlocal DisableDelayedExpansion
pushd "%~dp0" || exit /b 1
rem Every runtime lives inside this project; nothing is installed into Windows.
rem Exit codes are compared with 0: a Python that Windows cannot load ends with a negative
rem code, which "if errorlevel 1" takes for success.
rem dev.py check: is everything installed, and does it still match the checkout (git pull)?
".venv\Scripts\python.exe" -c "import encodings" >nul 2>&1
if not "%ERRORLEVEL%"=="0" goto setup
".venv\Scripts\python.exe" -I dev.py check
if not "%ERRORLEVEL%"=="0" goto setup
if not exist ".venv\Scripts\pythonw.exe" goto setup
goto launch

:setup
echo.
echo StreamNexa: installing what this machine is missing (about 300 MB, a few minutes).
echo Keep this window open. If the network drops, open run.bat again to continue.
echo.
if not exist ".runtime" mkdir ".runtime"
if not exist "%SystemRoot%\System32\ucrtbase.dll" call :ucrt || goto stop
set "BOOT=.runtime\backend-python312\python.exe"
if not exist "%BOOT%" set "BOOT=.runtime\qt-python310\python.exe"
if not exist "%BOOT%" call :bootstrap || goto failed
"%BOOT%" -I dev.py setup
if not "%ERRORLEVEL%"=="0" goto failed
rem Only for a plain double-click: test runs pass arguments and must never touch Windows.
if "%~1"=="" if not defined STREAMNEXA_NO_AUTOSTART ".venv\Scripts\python.exe" -I dev.py autostart

:launch
start "" ".venv\Scripts\pythonw.exe" "%~dp0dev.py" launch %* || goto failed
popd
exit /b 0

:bootstrap
rem First run on a clean checkout: fetch the pinned PSF package. dev.py then
rem re-verifies the Authenticode signature of every interpreter.
set "PKG=.runtime\python-3.12.10.nupkg"
set "URL=https://www.nuget.org/api/v2/package/python/3.12.10"
set "SHA=0eb85c2dfccccf1b17352de4c397f69194035b7d37149eacc16f1147d93de3b8"
set "NEW=.runtime\backend-python312.new"
call :fetch || exit /b 1
if exist "%NEW%" rmdir /s /q "%NEW%"
mkdir "%NEW%"
call :unpack || exit /b 1
rem Renamed only when complete, so an interrupted unpack is never mistaken for a runtime.
if exist ".runtime\backend-python312" rmdir /s /q ".runtime\backend-python312"
move "%NEW%" ".runtime\backend-python312" >nul || exit /b 1
set "BOOT=.runtime\backend-python312\python.exe"
exit /b 0

rem Windows 8.1 / Server 2012 R2 without its Universal C Runtime update cannot start Python, Qt or
rem FFmpeg at all. This is the one component that has to go into Windows itself.
:ucrt
echo Installing the Windows update KB2999226 (Universal C Runtime) from Microsoft...
set "PKG=.runtime\Windows8.1-KB2999226-x64.msu"
set "URL=https://download.microsoft.com/download/D/1/3/D13E3150-3BB2-4B22-9D8A-47EE2D609FFF/Windows8.1-KB2999226-x64.msu"
set "SHA=9f707096c7d279ed4bc2a40ba695efac69c20406e0ca97e2b3e08443c6381d15"
call :fetch || exit /b 1
rem DISM installs the package itself: wusa.exe needs the Windows Update service, which many VPS
rem images disable (error 1058). Full paths: Git has its own expand on some machines.
set "CAB=.runtime\Windows8.1-KB2999226-x64.cab"
"%SystemRoot%\System32\expand.exe" -F:Windows8.1-KB2999226-x64.cab "%PKG%" ".runtime" >nul || exit /b 1
powershell -NoProfile -Command "$q=[char]34; $f=Join-Path $pwd $env:CAB; try { exit (Start-Process (Join-Path $env:SystemRoot 'System32\dism.exe') -ArgumentList ('/Online /Add-Package /NoRestart /PackagePath:' + $q + $f + $q) -Verb RunAs -Wait -PassThru).ExitCode } catch { exit 1 }"
set "CODE=%ERRORLEVEL%"
if exist "%SystemRoot%\System32\ucrtbase.dll" exit /b 0
echo.
if "%CODE%"=="3010" (
  echo Windows needs one restart to finish this update. Restart, then open run.bat again.
) else (
  echo The update could not be installed: code %CODE%.
  echo Restart Windows and open run.bat again. If it still fails, send the last lines of
  echo %SystemRoot%\Logs\DISM\dism.log
)
exit /b 1

rem PKG, URL and SHA describe one pinned file; a damaged download is deleted, never used.
:fetch
if not exist "%PKG%" call :download || exit /b 1
rem Older certutil prints the hash as separate bytes; compare without spaces.
set "GOT="
for /f "skip=1 delims=" %%h in ('certutil -hashfile "%PKG%" SHA256') do if not defined GOT set "GOT=%%h"
set "GOT=%GOT: =%"
if /i not "%GOT%"=="%SHA%" (del "%PKG%" & exit /b 1)
exit /b 0

rem curl/tar ship with Windows 10 1803 / Server 2019. Older Windows only has PowerShell's .NET
rem classes for these two steps; no script of this project is written in PowerShell.
:download
where curl.exe >nul 2>&1 && curl.exe -fsSL --retry 3 -o "%PKG%.tmp" "%URL%" && move /y "%PKG%.tmp" "%PKG%" >nul && exit /b 0
powershell -NoProfile -Command "[Net.ServicePointManager]::SecurityProtocol='Tls12'; (New-Object Net.WebClient).DownloadFile($env:URL, [IO.Path]::GetFullPath((Join-Path $pwd ($env:PKG + '.tmp'))))" && move /y "%PKG%.tmp" "%PKG%" >nul && exit /b 0
exit /b 1

:unpack
where tar.exe >nul 2>&1 && tar.exe -xf "%PKG%" -C "%NEW%" --strip-components=1 tools && exit /b 0
powershell -NoProfile -Command "$ErrorActionPreference='Stop'; Add-Type -A System.IO.Compression.FileSystem; $x=Join-Path $pwd ($env:NEW + '.zip'); [IO.Compression.ZipFile]::ExtractToDirectory((Join-Path $pwd $env:PKG), $x); Remove-Item $env:NEW -Recurse -Force; Move-Item (Join-Path $x 'tools') $env:NEW; Remove-Item $x -Recurse -Force" && exit /b 0
exit /b 1

:failed
echo.
echo StreamNexa could not prepare or start its project-local runtime.
echo Check the network, free disk space (2 GB) and pending Windows updates, then open run.bat again.

:stop
pause
popd
exit /b 1
