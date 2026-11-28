#!/usr/bin/env bash
# 启动 harness 本地测试控制台 (WSL 内执行, 然后在 Windows 浏览器开 http://localhost:8765)
cd "$(dirname "$0")" || exit 1
exec /home/yys/miniconda3/envs/kaggle/bin/python server.py --host 0.0.0.0 --port 8765
