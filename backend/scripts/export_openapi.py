"""Write docs/api-spec.yaml from the live FastAPI app (keeps the spec in sync).

Usage, from the backend/ directory:
    python scripts/export_openapi.py

Needs pyyaml (in requirements-dev.txt). The vector store is stubbed so no
embedding model is loaded just to describe the routes.
"""
import os
import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

# Satisfy settings validation without real credentials
os.environ.setdefault("GROQ_API_KEY", "openapi-export")

stub = types.ModuleType("app.rag.vector_store")
stub.vector_store = types.SimpleNamespace(vector_store=None)
sys.modules["app.rag.vector_store"] = stub

import yaml  # noqa: E402

from app.main import app  # noqa: E402

out = ROOT.parent / "docs" / "api-spec.yaml"
out.write_text(yaml.safe_dump(app.openapi(), sort_keys=False, allow_unicode=True), encoding="utf-8")
print(f"Wrote {out}")
