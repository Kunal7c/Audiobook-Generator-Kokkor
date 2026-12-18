#!/usr/bin/env python3
"""Native folder picker: opens a Qt/KDE file dialog with a Select button
and prints the chosen directory to stdout (empty + exit 1 if cancelled).
Usage: choose_folder.py [start_dir]
"""
import sys
from pathlib import Path

from PyQt5.QtWidgets import QApplication, QFileDialog


def main() -> int:
    start = Path(sys.argv[1]).expanduser() if len(sys.argv) > 1 else Path.home()
    start.mkdir(parents=True, exist_ok=True)
    app = QApplication(sys.argv)
    ret = QFileDialog.getExistingDirectory(
        None, "Pick output folder", str(start),
        QFileDialog.ShowDirsOnly | QFileDialog.DontUseNativeDialog,
    )
    path = ret[0] if isinstance(ret, tuple) else ret
    if path:
        print(path)
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
