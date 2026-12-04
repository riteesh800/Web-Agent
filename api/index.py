import os
import sys
from pathlib import Path

_project_root = Path(__file__).resolve().parent.parent
if str(_project_root) not in sys.path:
    sys.path.insert(0, str(_project_root))

os.environ.setdefault("VERCEL", "1")

from core_config.environment_loader import configure_serverless_runtime_dirs

configure_serverless_runtime_dirs()

from backend.gateway import build_server_app

app = build_server_app()
