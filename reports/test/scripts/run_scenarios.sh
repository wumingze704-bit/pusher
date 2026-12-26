#!/bin/bash
# 在测试副本 /opt/vcp_test 中依次运行场景测试（T07-2/3/4、T08-1/2/3/4、T07A-4、T17-2/3、T15-2/3）
cd /opt/vcp_test || exit 1
PY=/opt/vcp/.venv/bin/python
mkdir -p reports/test/logs
for t in t07_2 t07_3 t07_4 t08_1 t08_2 t08_3 t08_4 t07a_4 t17_2 t17_3 t15_2 t15_3; do
  echo "== $t $(date +%H:%M:%S)" >> reports/test/logs/scenarios.progress
  $PY reports/test/scripts/c_scenarios.py "$t" > "reports/test/logs/c_${t}.out" 2>&1
done
echo done > reports/test/logs/scenarios.flag
