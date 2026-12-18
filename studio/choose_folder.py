#!/usr/bin/env python3
"""Native Qt dialog: pick an output folder or an EPUB file.

Usage: choose_folder.py [start_dir] [mode]
  mode "dir"  (default) — pick an output folder
  mode "file"           — pick an .epub file
Prints the chosen path to stdout; empty + exit 1 if cancelled.
"""
import sys
from pathlib import Path

from PyQt5.QtWidgets import QApplication, QFileDialog


def main() -> int:
    args = [a for a in sys.argv[1:] if not a.startswith("-")]
    mode = args[1] if len(args) > 1 else "dir"
    start = Path(args[0]).expanduser() if args else Path.home()
    start.mkdir(parents=True, exist_ok=True)
    app = QApplication(sys.argv)
    if mode == "file":
        path = QFileDialog.getOpenFileName(
            None, "Pick EPUB", str(start), "EPUB (*.epub)")[0]
    else:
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
