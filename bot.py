"""Start the DMarket research bot:  python bot.py      (stop with Ctrl+C)

Works with any Python on PATH: if it is not the project's .venv, it relaunches itself with
.venv\\Scripts\\python.exe so the pinned dependencies are used.
Other options: --once, --status, --forget-keys.
"""
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
VENV_PY = ROOT / ".venv" / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")


def _in_venv() -> bool:
    return Path(sys.prefix).resolve() == (ROOT / ".venv").resolve()


if __name__ == "__main__":
    if not _in_venv():
        if not VENV_PY.exists():
            sys.exit(f"Project .venv not found at {VENV_PY}. Create it first (see README.md).")
        child = subprocess.Popen([str(VENV_PY), "-E", "-s", str(ROOT / "bot.py"), *sys.argv[1:]], cwd=ROOT)
        while True:  # Ctrl+C reaches the child too; wait for its clean shutdown instead of killing it
            try:
                sys.exit(child.wait())
            except KeyboardInterrupt:
                continue
    from dmr.bot import main

    sys.exit(main())
