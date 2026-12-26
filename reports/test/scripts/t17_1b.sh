#!/bin/bash
# T17-1 复测（干净环境）：daily --dry-run --force，用 /usr/bin/time -v 测量
cd /opt/vcp || exit 1
/usr/bin/time -v .venv/bin/python main.py daily --dry-run --force \
  > reports/test/logs/t17_1b_daily.out 2> reports/test/logs/t17_1b_time.txt
echo "exit=$?" >> reports/test/logs/t17_1b_time.txt
