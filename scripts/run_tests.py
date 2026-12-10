#!/usr/bin/env python3
"""Run offline suites including unittest and pytest fixtures."""
import subprocess
import sys
from pathlib import Path
root = Path(__file__).resolve().parents[1]
ruff = subprocess.run([sys.executable, '-m', 'ruff', 'check', '.', '--select', 'F401,F841'], cwd=root).returncode
if ruff:
    raise SystemExit(ruff)
raise SystemExit(subprocess.run([sys.executable, '-m', 'pytest', '-q', 'skills', 'tests'], cwd=root).returncode)
