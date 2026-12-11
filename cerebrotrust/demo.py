"""``cerebro demo``: the offline Larkspur demo, from an installed package.

The demo's files (``demo/`` in the repository) ship inside the wheel as
``cerebrotrust._demo``. This copies them into a folder you choose, runs
``run_demo.py`` there, and tells you what to open next. Nothing is written
inside the installed package.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from importlib import resources
from pathlib import Path

SKIP = {"__pycache__", ".cerebrotrust", "__init__.py"}


def source() -> Path:
    """Where the demo files are: the installed package data, or the repo checkout."""
    try:
        root = Path(str(resources.files("cerebrotrust._demo")))
        if (root / "run_demo.py").is_file():
            return root
    except (ModuleNotFoundError, TypeError):
        pass
    repo = Path(__file__).resolve().parent.parent / "demo"
    if (repo / "run_demo.py").is_file():
        return repo
    raise FileNotFoundError("the demo files are missing from this installation")


def copy(dest: Path, force: bool = False) -> bool:
    """Copy the demo into ``dest``. Returns False when an earlier copy was kept."""
    if (dest / "run_demo.py").exists() and not force:
        return False
    if dest.exists() and any(dest.iterdir()) and not (dest / "run_demo.py").exists():
        raise FileExistsError(f"{dest} is not empty; choose another folder")

    def walk(src: Path, out: Path) -> None:
        out.mkdir(parents=True, exist_ok=True)
        for item in src.iterdir():
            if item.name in SKIP:
                continue
            if item.is_dir():
                walk(item, out / item.name)
            else:
                shutil.copyfile(item, out / item.name)

    walk(source(), dest)
    return True


def run(dest: Path, serve: bool = False, port: int = 8765, force: bool = False) -> int:
    dest = dest.resolve()
    try:
        fresh = copy(dest, force)
    except (FileExistsError, FileNotFoundError) as e:
        print(f"cerebro demo: {e}", file=sys.stderr)
        return 2
    print(f"{'Copied' if fresh else 'Reusing'} the Larkspur demo in {dest}")
    code = subprocess.call([sys.executable, "run_demo.py"], cwd=dest)
    if code:
        return code
    db = dest / ".cerebrotrust" / "cerebro.db"
    print("\nNext:")
    print(f"  cd {dest}")
    print("  cerebro experiments              # the two model runs")
    print("  cerebro compare larkspur-quick larkspur-careful")
    print("  cerebro patterns                 # recurring failures in the production logs")
    print("  cerebro serve                    # browse traces at http://127.0.0.1:8765")
    if serve:
        from .server import serve as start
        from .store import get_store
        server = start(get_store(db), port, "127.0.0.1")
        print(f"\ncerebro viewer on http://127.0.0.1:{port}  (store: {db}); Ctrl+C to stop")
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
    return 0
