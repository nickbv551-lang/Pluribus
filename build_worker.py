"""Stage the shared bot files for Wrangler's Python module collector."""
from pathlib import Path
from shutil import copyfile


ROOT = Path(__file__).resolve().parent
OUTPUT = ROOT / ".worker"
MODULES = (
    "worker/cloudflare_app.py",
    "worker/admin_auth.py",
    "pluribus/__init__.py",
    "pluribus/admin_data.py",
    "pluribus/bot.py",
    "pluribus/active.py",
    "pluribus/guide.py",
    "pluribus/matrix.py",
    "pluribus/network.py",
    "pluribus/storage.py",
    "pluribus/sharing.py",
)

for filepath in MODULES:
    target = OUTPUT / filepath.removeprefix("worker/")
    target.parent.mkdir(parents=True, exist_ok=True)
    copyfile(ROOT / filepath, target)
