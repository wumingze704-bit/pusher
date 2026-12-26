#!/bin/bash
# T17-1 复测（隔离环境，没有任何并发任务）：daily --dry-run --force，/usr/bin/time -v 测量
cd /opt/vcp || exit 1
/usr/bin/time -v .venv/bin/python main.py daily --dry-run --force \
  > reports/test/logs/t17_1c_daily.out 2> reports/test/logs/t17_1c_time.txt
echo "exit=$?" >> reports/test/logs/t17_1c_time.txt
