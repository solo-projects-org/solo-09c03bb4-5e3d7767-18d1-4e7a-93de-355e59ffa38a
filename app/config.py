"""运行配置：数据库路径由环境变量 WIND_DB_PATH 覆盖。"""

from __future__ import annotations

import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent


def default_db_path() -> str:
    env_path = os.environ.get("WIND_DB_PATH", "").strip()
    if env_path:
        return env_path
    return str(BASE_DIR / "data" / "wind.db")
