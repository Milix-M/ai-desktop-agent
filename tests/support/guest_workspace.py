import importlib.util
from pathlib import Path

spec = importlib.util.spec_from_file_location(
    "workspace_files", Path(__file__).resolve().parents[2] / "desktop" / "workspace-files.py"
)


workspace = importlib.util.module_from_spec(spec)


spec.loader.exec_module(workspace)
