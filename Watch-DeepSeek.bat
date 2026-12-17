@echo off
title Lemon — Live DeepSeek V4.1 Flash Watcher
cd /d "%~dp0"
uv run python .agents/skills/deepseek-executor/scripts/watch_deepseek.py
pause
