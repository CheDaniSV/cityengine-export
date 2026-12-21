@echo off
setlocal
set "qgis=%~1"
if not defined qgis for /f "delims=" %%D in ('dir /b /ad /o-n "%ProgramFiles%\QGIS *" 2^>nul') do if not defined qgis set "qgis=%ProgramFiles%\%%D"
if not exist "%qgis%\bin\python-qgis.bat" (
  echo Pass the QGIS installation folder as the first argument.
  exit /b 1
)
call "%qgis%\bin\python-qgis.bat" -m pip install --only-binary=:all: --no-deps --upgrade --target "%~dp0_vendor" almeshopt==0.1.12
exit /b %errorlevel%
