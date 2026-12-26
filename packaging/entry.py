# Entry point for the standalone binary (PyInstaller).
import sys

from op_tak.cli import main

if __name__ == "__main__":
    sys.exit(main())
