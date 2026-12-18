@echo off
py -3 "%~dp0spotik_local_replacer.py"
if errorlevel 1 pause
