#!/bin/bash
# T17-1：生产实例 daily --dry-run，用 /usr/bin/time -v 测量耗时与最大内存
cd /opt/vcp || exit 1
/usr/bin/time -v .venv/bin/python main.py daily --dry-run \
  > reports/test/logs/t17_1_daily.out 2> reports/test/logs/t17_1_time.txt
echo "exit=$?" >> reports/test/logs/t17_1_time.txt
