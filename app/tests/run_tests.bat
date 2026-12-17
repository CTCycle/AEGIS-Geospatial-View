@echo off
setlocal EnableDelayedExpansion

set "SCRIPT_DIR=%~dp0"
for %%I in ("%SCRIPT_DIR%..\..") do set "PROJECT_ROOT=%%~fI"
set "APP_DIR=%PROJECT_ROOT%\app"
set "SERVER_DIR=%APP_DIR%\server"
set "CLIENT_DIR=%APP_DIR%\client"
set "TESTS_DIR=%APP_DIR%\tests"
set "RUNTIME_CACHE_DIR=%PROJECT_ROOT%\runtimes\cache"
set "PYTHON_BYTECODE_CACHE_DIR=%RUNTIME_CACHE_DIR%\python"
set "UV_CACHE_DIR=%RUNTIME_CACHE_DIR%\uv"
set "NPM_CACHE_DIR=%RUNTIME_CACHE_DIR%\npm"
set "PIP_CACHE_DIR=%RUNTIME_CACHE_DIR%\pip"
set "PLAYWRIGHT_BROWSERS_DIR=%RUNTIME_CACHE_DIR%\playwright-browsers"
set "PYTEST_CACHE_DIR=%RUNTIME_CACHE_DIR%\pytest"
set "PYTEST_TEMP_DIR=%RUNTIME_CACHE_DIR%\pytest-tmp"
set "RUFF_CACHE_DIR=%RUNTIME_CACHE_DIR%\ruff"
set "COVERAGE_DIR=%RUNTIME_CACHE_DIR%\coverage"
set "SETTINGS_ENV=%PROJECT_ROOT%\settings\.env"
set "VENV_PYTHON=%SERVER_DIR%\.venv\Scripts\python.exe"
set "RUNTIME_NPM=%PROJECT_ROOT%\runtimes\nodejs\npm.cmd"

set "FASTAPI_HOST=127.0.0.1"
set "FASTAPI_PORT=8000"
set "UI_HOST=127.0.0.1"
set "UI_PORT=8001"
set "TEST_RESULT=0"
set "LIVE_SERVER_PHASE=SKIPPED"
set "PYTEST_PHASE=SKIPPED"
set "STARTED_BACKEND=0"
set "STARTED_FRONTEND=0"
set "SKIP_LIVE_SERVERS=0"
set "SKIP_FRONTEND=0"
set "REUSE_SERVERS=0"
set "TEST_DATA_DIR="
for %%D in ("%RUNTIME_CACHE_DIR%" "%PYTHON_BYTECODE_CACHE_DIR%" "%PYTEST_CACHE_DIR%" "%PYTEST_TEMP_DIR%" "%RUFF_CACHE_DIR%" "%UV_CACHE_DIR%" "%NPM_CACHE_DIR%" "%PIP_CACHE_DIR%" "%COVERAGE_DIR%" "%PLAYWRIGHT_BROWSERS_DIR%") do (
  if not exist "%%~D" mkdir "%%~D"
  if not exist "%%~D" (
    echo [ERROR] Unable to create canonical cache directory: "%%~D"
    exit /b 1
  )
)
set "AEGIS_CACHE_ROOT=%RUNTIME_CACHE_DIR%"
set "PYTHONPYCACHEPREFIX=%PYTHON_BYTECODE_CACHE_DIR%"
set "UV_CACHE_DIR=%UV_CACHE_DIR%"
set "RUFF_CACHE_DIR=%RUFF_CACHE_DIR%"
set "NPM_CONFIG_CACHE=%NPM_CACHE_DIR%"
set "PIP_CACHE_DIR=%PIP_CACHE_DIR%"
set "PLAYWRIGHT_BROWSERS_PATH=%PLAYWRIGHT_BROWSERS_DIR%"
set "COVERAGE_FILE=%COVERAGE_DIR%\.coverage"
set PYTEST_ADDOPTS=--basetemp="%PYTEST_TEMP_DIR%"
if /i "%STANDARD_TEST_SKIP_LIVE_SERVERS%"=="true" set "SKIP_LIVE_SERVERS=1"
if "%STANDARD_TEST_SKIP_LIVE_SERVERS%"=="1" set "SKIP_LIVE_SERVERS=1"
if /i "%STANDARD_TEST_SKIP_FRONTEND%"=="true" set "SKIP_FRONTEND=1"
if "%STANDARD_TEST_SKIP_FRONTEND%"=="1" set "SKIP_FRONTEND=1"
if /i "%STANDARD_TEST_REUSE_SERVERS%"=="true" set "REUSE_SERVERS=1"
if "%STANDARD_TEST_REUSE_SERVERS%"=="1" set "REUSE_SERVERS=1"

if exist "%SETTINGS_ENV%" (
  for /f "usebackq tokens=* delims=" %%L in ("%SETTINGS_ENV%") do (
    set "line=%%L"
    if not "!line!"=="" if "!line:~0,1!" NEQ "#" if "!line:~0,1!" NEQ ";" (
      for /f "tokens=1,* delims==" %%A in ("!line!") do (
        if /i "%%A"=="FASTAPI_HOST" set "FASTAPI_HOST=%%B"
        if /i "%%A"=="FASTAPI_PORT" set "FASTAPI_PORT=%%B"
        if /i "%%A"=="UI_HOST" set "UI_HOST=%%B"
        if /i "%%A"=="UI_PORT" set "UI_PORT=%%B"
      )
    )
  )
)

set "TEST_FASTAPI_HOST=%FASTAPI_HOST%"
set "TEST_UI_HOST=%UI_HOST%"
if /i "%TEST_FASTAPI_HOST%"=="0.0.0.0" set "TEST_FASTAPI_HOST=127.0.0.1"
if /i "%TEST_FASTAPI_HOST%"=="::" set "TEST_FASTAPI_HOST=127.0.0.1"
if /i "%TEST_UI_HOST%"=="0.0.0.0" set "TEST_UI_HOST=127.0.0.1"
if /i "%TEST_UI_HOST%"=="::" set "TEST_UI_HOST=127.0.0.1"

set "APP_TEST_BACKEND_URL=http://%TEST_FASTAPI_HOST%:%FASTAPI_PORT%"
set "APP_TEST_FRONTEND_URL=http://%TEST_UI_HOST%:%UI_PORT%"
set "API_BASE_URL=%APP_TEST_BACKEND_URL%"
set "UI_BASE_URL=%APP_TEST_FRONTEND_URL%"

if exist "%VENV_PYTHON%" (
  set "PYTHON_CMD=%VENV_PYTHON%"
) else (
  echo [ERROR] Missing backend venv: "%VENV_PYTHON%"
  exit /b 1
)

if exist "%RUNTIME_NPM%" (
  set "NPM_CMD=%RUNTIME_NPM%"
) else (
  set "NPM_CMD=npm"
)

set "UVICORN_APP=server.app:app"
set "BACKEND_WORKDIR=%APP_DIR%"
set "PYTHONPATH=%APP_DIR%"

set "PYTEST_TARGET=%TESTS_DIR%"
if not "%STANDARD_TEST_PYTEST_TARGET%"=="" set "PYTEST_TARGET=%STANDARD_TEST_PYTEST_TARGET%"

set "NEED_FRONTEND=0"
echo %PYTEST_TARGET% | findstr /I "\\e2e" >nul 2>&1
if not errorlevel 1 set "NEED_FRONTEND=1"
if /i "%PYTEST_TARGET%"=="%TESTS_DIR%" set "NEED_FRONTEND=1"
if "%SKIP_FRONTEND%"=="1" set "NEED_FRONTEND=0"


echo.
echo ============================================================
echo  Standard Test Runner
echo ============================================================
echo [INFO] Project root: %PROJECT_ROOT%
echo [INFO] Backend URL : %APP_TEST_BACKEND_URL%
echo [INFO] Frontend URL: %APP_TEST_FRONTEND_URL%
echo [INFO] Target      : %PYTEST_TARGET%
echo.

if "%SKIP_LIVE_SERVERS%"=="1" goto run_pytests

rem Tests change settings and conversations, so an app that is already open is
rem only used when the caller asks for it.
set "BACKEND_RUNNING=0"
set "FRONTEND_RUNNING=0"
netstat -ano | findstr LISTENING | findstr /C:":%FASTAPI_PORT% " >nul 2>&1
if not errorlevel 1 set "BACKEND_RUNNING=1"
netstat -ano | findstr LISTENING | findstr /C:":%UI_PORT% " >nul 2>&1
if not errorlevel 1 if "%NEED_FRONTEND%"=="1" set "FRONTEND_RUNNING=1"
if "%REUSE_SERVERS%"=="0" if not "%BACKEND_RUNNING%%FRONTEND_RUNNING%"=="00" (
  echo [ERROR] Port %FASTAPI_PORT% or %UI_PORT% is already in use.
  echo [ERROR] Close the running app first, or set STANDARD_TEST_REUSE_SERVERS=true
  echo [ERROR] to test against it. Tests then change that app's own data.
  exit /b 1
)

set "LIVE_SERVER_PHASE=PASS"
if "%BACKEND_RUNNING%"=="0" (
  if not defined AEGIS_DATA_DIR (
    set "TEST_DATA_DIR=%RUNTIME_CACHE_DIR%\test-runtime\run-tests-%RANDOM%%RANDOM%"
    mkdir "!TEST_DATA_DIR!"
    if errorlevel 1 exit /b 1
    set "AEGIS_DATA_DIR=!TEST_DATA_DIR!"
  )
  echo [INFO] Starting backend server with data in "!AEGIS_DATA_DIR!"...
  start "" /B /D "%BACKEND_WORKDIR%" "%PYTHON_CMD%" -m uvicorn %UVICORN_APP% --host %FASTAPI_HOST% --port %FASTAPI_PORT% --log-level warning --ws-max-size 65536 --ws-ping-interval 15 --ws-ping-timeout 10
  set "STARTED_BACKEND=1"
  rem Pytest gives in-process tests a data directory of their own.
  if defined TEST_DATA_DIR set "AEGIS_DATA_DIR="
)

if "%NEED_FRONTEND%"=="1" if "%FRONTEND_RUNNING%"=="0" (
  if not exist "%CLIENT_DIR%\node_modules" (
    echo [INFO] Installing frontend dependencies...
    call "%NPM_CMD%" --prefix "%CLIENT_DIR%" install
    if errorlevel 1 set "TEST_RESULT=1" & goto cleanup
  )
  echo [INFO] Starting frontend preview server...
  start "" /B /D "%CLIENT_DIR%" "%NPM_CMD%" run preview -- --host %UI_HOST% --port %UI_PORT%
  set "STARTED_FRONTEND=1"
)

set "ATTEMPTS=0"
:wait_loop
if %ATTEMPTS% geq 90 (
  set "LIVE_SERVER_PHASE=FAIL"
  set "TEST_RESULT=1"
  goto cleanup
)
curl -s --max-time 2 "%APP_TEST_BACKEND_URL%/docs" >nul 2>&1
if errorlevel 1 (
  set /a ATTEMPTS+=1
  ping -n 2 127.0.0.1 >nul
  goto wait_loop
)
if "%NEED_FRONTEND%"=="1" (
  curl -s --max-time 2 "%APP_TEST_FRONTEND_URL%" >nul 2>&1
  if errorlevel 1 (
    set /a ATTEMPTS+=1
    ping -n 2 127.0.0.1 >nul
    goto wait_loop
  )
)

:run_pytests
echo [STEP] Running Python tests...
"%PYTHON_CMD%" -m pytest -c "%SERVER_DIR%\pyproject.toml" -o "cache_dir=%PYTEST_CACHE_DIR%" --basetemp "%PYTEST_TEMP_DIR%" "%PYTEST_TARGET%" -v --tb=short %*
if errorlevel 1 (
  set "PYTEST_PHASE=FAIL"
  set "TEST_RESULT=1"
) else (
  set "PYTEST_PHASE=PASS"
)

:cleanup
if "%STARTED_BACKEND%"=="1" (
  for /f "tokens=5" %%P in ('netstat -ano ^| findstr LISTENING ^| findstr /C:":%FASTAPI_PORT% "') do taskkill /PID %%P /F >nul 2>&1
)
if "%STARTED_FRONTEND%"=="1" (
  for /f "tokens=5" %%P in ('netstat -ano ^| findstr LISTENING ^| findstr /C:":%UI_PORT% "') do taskkill /PID %%P /F >nul 2>&1
)
if defined TEST_DATA_DIR (
  rem Windows releases the database files shortly after the backend exits.
  for /l %%I in (1,1,10) do if exist "%TEST_DATA_DIR%" (
    rmdir /s /q "%TEST_DATA_DIR%" >nul 2>&1
    if exist "%TEST_DATA_DIR%" ping -n 2 127.0.0.1 >nul
  )
  if exist "%TEST_DATA_DIR%" echo [WARN] Could not delete "%TEST_DATA_DIR%"
)

echo.
echo ============================================================
echo  Test Summary
echo ============================================================
echo  Live server phase   : %LIVE_SERVER_PHASE%
echo  Python tests        : %PYTEST_PHASE%
echo ============================================================
echo.

exit /b %TEST_RESULT%

