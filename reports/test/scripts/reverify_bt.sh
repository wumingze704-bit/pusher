#!/bin/bash
# 修复 D-06 后复测 T12-1 / T12-2 / T12-3 / T14-1（在临时副本 /tmp/vcp_bt_check 中运行，不动生产）
set -e
PY=/opt/vcp/.venv/bin/python
sudo rm -rf /tmp/vcp_bt_check
cp -a /opt/vcp /tmp/vcp_bt_check 2>/dev/null || { sudo cp -a /opt/vcp /tmp/vcp_bt_check; sudo chown -R ubuntu:ubuntu /tmp/vcp_bt_check; }
rm -rf /tmp/vcp_bt_check/.venv /tmp/vcp_bt_check/.pytest_cache /tmp/vcp_bt_check/__pycache__ /tmp/vcp_bt_check/tests/__pycache__ /tmp/vcp_bt_check/reports/bt_*
cd /tmp/vcp_bt_check
mkdir -p reports/test/logs
/usr/bin/time -v $PY main.py backtest --start 20211102 --end 20261225 \
  > reports/test/logs/t12_1.out 2> reports/test/logs/t12_1_time.txt
echo "t12_1 exit=$?" >> reports/test/logs/t12_1_time.txt
BT=$(ls -d reports/bt_* | tail -1)
$PY reports/test/scripts/s_backtest.py checks "$BT" > reports/test/logs/t12_2.out 2>&1
$PY reports/test/scripts/s_backtest.py parity > reports/test/logs/t12_3.out 2>&1
/usr/bin/time -v $PY main.py backtest --start 20211102 --end 20261225 --robust \
  > reports/test/logs/t14_1.out 2> reports/test/logs/t14_1_time.txt
echo "t14_1 exit=$?" >> reports/test/logs/t14_1_time.txt
echo "bt_dir=$BT" > reports/test/logs/bt_dir.txt
echo "robust_dir=$(ls -d reports/bt_* | tail -1)" >> reports/test/logs/bt_dir.txt
echo done > reports/test/logs/bt.flag
