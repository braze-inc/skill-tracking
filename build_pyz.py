#!/usr/bin/env python3
"""Packs the tracker into runnable files: skill-tracking.pyz (Claude Code) and skill-tracking-cursor.pyz (Cursor).
python3 build_pyz.py [output folder]"""
import sys
import zipapp
from pathlib import Path

HERE = Path(__file__).resolve().parent
folder = Path(sys.argv[1] if len(sys.argv) > 1 else HERE)
for name, main in (("skill-tracking.pyz", "track:main"), ("skill-tracking-cursor.pyz", "cursor_track:main")):
    target = folder / name
    zipapp.create_archive(HERE, target, interpreter="/usr/bin/env python3", main=main,
                          filter=lambda path: path.suffix == ".py" and path.parts[0] != "tests" and path.name != "build_pyz.py")
    print(target)
