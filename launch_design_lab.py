"""Launch only the isolated interface concepts, without the bot or user data."""
import sys
from pathlib import Path

root = Path(__file__).resolve().parent
try:
    import PySide6  # noqa: F401
except ImportError:
    # Reuse the project's existing Windows smoke-test runtime when available.
    test_deps = root / '.test-deps'
    if test_deps.is_dir():
        sys.path.insert(0, str(test_deps))

from design_lab.app import main

if __name__ == '__main__':
    raise SystemExit(main())
