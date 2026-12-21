"""GUI 入口：python run_app.py"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

from shiftscope.app.main import main  # noqa: E402

if __name__ == "__main__":
    main()
