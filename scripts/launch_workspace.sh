#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ADVISOR_PORT="${ADVISOR_PORT:-8765}"
ETF_DASHBOARD_URL="${ETF_DASHBOARD_URL:-http://127.0.0.1:8766}"

if [[ -f "${ROOT_DIR}/.env" ]]; then
  set -a
  # shellcheck disable=SC1091
  source "${ROOT_DIR}/.env"
  set +a
fi

PYTHON_BIN="${ROOT_DIR}/.venv/bin/python"
if [[ ! -x "${PYTHON_BIN}" ]]; then
  PYTHON_BIN="$(command -v python3)"
fi

echo "============================================================"
echo "  椒盐研究 · 统一投研工作台（本地自部署 BYOK 模式）"
echo "  访问地址：http://127.0.0.1:${ADVISOR_PORT}"
echo "  ETF 面板联动：${ETF_DASHBOARD_URL}"
echo "  请在网页「模型设置」中配置您自己的 API Key 与数据源"
echo "============================================================"

cd "${ROOT_DIR}"
export PYTHONPATH="${ROOT_DIR}/src"
export ETF_DASHBOARD_URL
exec "${PYTHON_BIN}" -m advisor.web.server --host 127.0.0.1 --port "${ADVISOR_PORT}"
