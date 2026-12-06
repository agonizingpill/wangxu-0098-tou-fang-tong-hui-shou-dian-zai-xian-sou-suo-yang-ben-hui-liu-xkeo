"""Test bootstrap: put backend/ on sys.path and supply placeholder env.

The pure planner tests never touch the database; the handler tests call the
route functions directly with a fake connection.  Placeholder environment
variables only allow the FastAPI app modules to import (config validates
presence / JWT length at import time).
"""

import os
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

for _key, _value in {
    "DATABASE_URL": "postgresql://wangxu@127.0.0.1:17897/wangxu",
    "REDIS_URL": "redis://127.0.0.1:6379/0",
    "PROJECT_ID": "wangxu-0098",
    "JWT_SECRET": "test-jwt-secret-at-least-32-characters-long",
    "SEED_DEMO": "false",
}.items():
    os.environ.setdefault(_key, _value)
