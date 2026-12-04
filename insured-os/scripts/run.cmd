@echo off
rem Insured OS launcher for Windows shells (cmd.exe and PowerShell).
rem
rem Usage: scripts\run.cmd <path relative to the plugin root> [args...]
rem   e.g. scripts\run.cmd scripts/hooks/pre_send.py
rem
rem Finds Python 3.9 or newer (INSURED_OS_PYTHON if set, then python3,
rem python, then "py -3") and checks the version for real. That check also
rem catches the Windows Store "python" alias, which only opens the Store.
rem No usable Python: ask before apparent sends and keep the application stop.
rem logging hooks (post_*) exit 0, informational hooks (session_*, D48) exit 0
rem and print nothing; a session_* script that ran always exits 0 with its
rem error output dropped. A pre_* hook that crashes with any exit
rem code other than 0 or 2 is turned into exit 2. Only .py files inside the
rem plugin folder run; absolute paths and ".." are refused.
rem An empty argument ("") is passed on as empty; it doesn't end the list.
rem JSON can't pass through cmd's quoting, so send ios_check.py its item on
rem standard input or with --input FILE, never as --item {...} here.
setlocal EnableExtensions DisableDelayedExpansion

set "IOS_TARGET=%~1"
set "IOS_NAME=%~n1"
if "%IOS_TARGET%"=="" (
  echo Usage: run.cmd scripts/hooks/pre_send.py [arguments]. The path is relative to the Insured OS plugin folder. 1>&2
  exit /b 2
)

for %%I in ("%~dp0..") do set "IOS_ROOT=%%~fI"

set "IOS_KIND=other"
if /i "%IOS_NAME:~0,4%"=="pre_" set "IOS_KIND=pre"
if /i "%IOS_NAME:~0,5%"=="post_" set "IOS_KIND=post"
if /i "%IOS_NAME:~0,8%"=="session_" set "IOS_KIND=session"

echo(%IOS_TARGET%| findstr /r /c:"\.\." /c:"^[\\/]" /c:"^[A-Za-z]:" >nul && goto refuse
if /i not "%IOS_TARGET:~-3%"==".py" goto refuse

set "IOS_TARGET_W=%IOS_TARGET:/=\%"
set "IOS_SCRIPT=%IOS_ROOT%\%IOS_TARGET_W%"
if not exist "%IOS_SCRIPT%" (
  echo Insured OS couldn't find %IOS_TARGET% inside the plugin folder. The plugin may need reinstalling. 1>&2
  exit /b 2
)

set "IOS_ARGS="
:collect
shift
if "%~1"=="" if "%1"=="" goto args_done
set IOS_ARGS=%IOS_ARGS% "%~1"
goto collect
:args_done

set "IOS_PY="
if defined INSURED_OS_PYTHON call :try "%INSURED_OS_PYTHON%"
if not defined IOS_PY call :try python3
if not defined IOS_PY call :try python
if not defined IOS_PY call :try py -3
if not defined IOS_PY goto nopython

set "PYTHONDONTWRITEBYTECODE=1"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
if "%IOS_KIND%"=="session" goto run_session
%IOS_PY% -B "%IOS_SCRIPT%" %IOS_ARGS%
set "IOS_RC=%ERRORLEVEL%"
if "%IOS_RC%"=="0" exit /b 0
if "%IOS_KIND%"=="post" exit /b 0
if "%IOS_KIND%"=="pre" if not "%IOS_RC%"=="2" (
  echo The Insured OS safety check stopped with an error, so I blocked this step to be safe. Try again, and if it keeps happening say 'run a system check'. 1>&2
  exit /b 2
)
exit /b %IOS_RC%

:run_session
rem Informational hook: no stderr, always exit 0 (D48).
%IOS_PY% -B "%IOS_SCRIPT%" %IOS_ARGS% 2>nul
exit /b 0

:try
%* -c "import sys; sys.exit(0 if sys.version_info[:2] >= (3, 9) else 1)" >nul 2>&1 <nul
if not errorlevel 1 set "IOS_PY=%*"
exit /b 0

:nopython
if "%IOS_KIND%"=="session" exit /b 0
if "%IOS_KIND%"=="post" (
  echo Insured OS needs Python 3.9 or newer, and I couldn't find it on this computer. Say 'run a system check'. 1>&2
  exit /b 0
)
if /i "%IOS_NAME%"=="pre_shell_send" exit /b 0
if /i "%IOS_NAME%"=="pre_site_publish" goto no_python_ask_site
if /i "%IOS_NAME%"=="pre_send" goto no_python_read
if /i "%IOS_NAME%"=="pre_eapp_action" goto no_python_read
if "%IOS_KIND%"=="pre" (
  echo Insured OS can't run its safety check because Python isn't installed yet. Say 'run a system check'. 1>&2
) else (
  echo Insured OS needs Python 3.9 or newer, and I couldn't find it on this computer. Say 'run a system check'. 1>&2
)
exit /b 2

:no_python_read
set "IOS_INPUT=%TEMP%\insured-os-hook-%RANDOM%-%RANDOM%.tmp"
more > "%IOS_INPUT%" 2>nul
if /i "%IOS_NAME%"=="pre_eapp_action" goto no_python_eapp
findstr /i /c:"tool_name" "%IOS_INPUT%" >nul || goto no_python_allow
findstr /i /c:"send" /c:"sms" /c:"text" /c:"message" /c:"mail" /c:"whatsapp" /c:"call" /c:"voicemail" /c:"post" /c:"publish" /c:"broadcast" /c:"campaign" /c:"envelope" /c:"reply" /c:"forward" /c:"execute" "%IOS_INPUT%" >nul || goto no_python_allow
del /q "%IOS_INPUT%" 2>nul
echo {"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"ask","permissionDecisionReason":"Python isn't on this computer, so I can't run the automatic check. Before you allow this: make sure you've read the exact words, and that this person hasn't asked you to stop. To get the automatic check back, say 'run a system check'."}}
exit /b 0

:no_python_ask_site
echo {"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"ask","permissionDecisionReason":"Python isn't on this computer, so I can't check this page before it goes live. Please read it over before you allow this."}}
exit /b 0

:no_python_eapp
findstr /i /c:"submit" /c:"bind" /c:"pay" /c:"purchase" /c:"enviar solicitud" /c:"firmar" /c:"pagar" "%IOS_INPUT%" >nul && goto no_python_block
findstr /i /c:"sign" "%IOS_INPUT%" >nul || goto no_python_allow
findstr /i /r /c:"sign.*sign" "%IOS_INPUT%" >nul && goto no_python_block
findstr /i /v /c:"sign in" /c:"sign-in" /c:"signin" /c:"sign up" /c:"sign out" /c:"log in" "%IOS_INPUT%" | findstr /i /c:"sign" >nul && goto no_python_block
goto no_python_allow

:no_python_block
del /q "%IOS_INPUT%" 2>nul
echo I stopped here because this step looks like a sign, submit, bind or payment step. Please hand over to the agent. 1>&2
exit /b 2

:no_python_allow
del /q "%IOS_INPUT%" 2>nul
exit /b 0

:refuse
echo Insured OS only runs its own scripts, so it won't run "%IOS_TARGET%". Give a path inside the plugin folder, like scripts/hooks/pre_send.py. 1>&2
exit /b 2
