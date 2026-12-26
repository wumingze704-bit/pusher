#!/bin/bash
# 准备回测副本 /opt/vcp_test_bt 并启动回测（T12 / T14）
set -e
sudo rm -rf /opt/vcp_test_bt
sudo cp -a /opt/vcp/. /opt/vcp_test_bt/
sudo chown -R ubuntu:ubuntu /opt/vcp_test_bt
sudo rm -rf /opt/vcp_test_bt/.venv /opt/vcp_test_bt/.pytest_cache /opt/vcp_test_bt/__pycache__
sudo rm -rf /opt/vcp_test_bt/tests/__pycache__ /opt/vcp_test_bt/reports/bt_*
cp /opt/vcp/reports/test/scripts/run_bt.sh /opt/vcp_test_bt/reports/test/scripts/
cp /opt/vcp/reports/test/scripts/s_backtest.py /opt/vcp_test_bt/reports/test/scripts/
cd /opt/vcp_test_bt
/opt/vcp/.venv/bin/python -c "import config; print('root', config.PATHS.root)"
nohup bash /opt/vcp_test_bt/reports/test/scripts/run_bt.sh > /dev/null 2>&1 &
echo bt_launched
