#!/bin/bash
# TEST-PLAN §4：准备测试副本 /opt/vcp_test 与冷启动副本 /opt/vcp_test_init，并检查路径隔离
set -e
sudo rm -rf /opt/vcp_test /opt/vcp_test_init
sudo mkdir -p /opt/vcp_test
sudo cp -a /opt/vcp/. /opt/vcp_test/ && sudo chown -R ubuntu:ubuntu /opt/vcp_test
sudo rm -rf /opt/vcp_test/.venv /opt/vcp_test/.pytest_cache /opt/vcp_test/__pycache__ /opt/vcp_test/tests/__pycache__
sudo mkdir -p /opt/vcp_test_init/data /opt/vcp_test_init/logs
sudo cp -a /opt/vcp/config.py /opt/vcp/data_manager.py /opt/vcp/vcp_engine.py /opt/vcp/notifier.py /opt/vcp/main.py \
      /opt/vcp/requirements.txt /opt/vcp/pytest.ini /opt/vcp/.env /opt/vcp/tools /opt/vcp_test_init/ && sudo chown -R ubuntu:ubuntu /opt/vcp_test_init
du -sh /opt/vcp_test /opt/vcp_test_init
PY=/opt/vcp/.venv/bin/python
echo "--- /opt/vcp_test paths ---"
cd /opt/vcp_test && $PY -c "import config; print(config.PATHS)"
echo "--- /opt/vcp_test_init paths ---"
cd /opt/vcp_test_init && $PY -c "import config; print(config.PATHS)"
