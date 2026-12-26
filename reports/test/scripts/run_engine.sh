#!/bin/bash
# 依次运行服务器上的引擎检查（T09 / T10 / T11 / T13 / T16），输出到 reports/test/logs/eng_<task>.out
cd /opt/vcp || exit 1
for t in t11 t09 t10 t13 t16; do
  .venv/bin/python reports/test/scripts/s_engine.py "$t" > "reports/test/logs/eng_${t}.out" 2>&1
done
echo done > reports/test/logs/eng_done.flag
