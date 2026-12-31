@echo off
setlocal
echo ========================================================================
echo   AstroHome Suite (AHS) Windows Suite - Dry Run Preview
echo ========================================================================
python cli_runner.py --task all --dry-run
echo.
set /p PROCEED=Execute live shutil synchronization and WBPP rebuild? (Y/N): 
if /I "%PROCEED%"=="Y" (
    python cli_runner.py --task all
) else (
    echo Operation cancelled. Review config.json before running live.
)
pause
