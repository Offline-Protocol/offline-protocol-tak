# SPDX-License-Identifier: AGPL-3.0-only
# Entry point for the standalone binary (PyInstaller).
import sys

from op_tak.cli import main

if __name__ == "__main__":
    sys.exit(main())
