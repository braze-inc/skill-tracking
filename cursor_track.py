#!/usr/bin/env python3
"""skill-tracking for Cursor users: same export, summary and upload as track.py, read from Cursor's chat store."""
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import track
from cursor_sessions import DEFAULT_DATABASE, collect_cursor_sessions

DEFAULT_EXPORT = "skill-tracking-cursor-export.json"


def read_cursor_sessions(args, cutoff):
    return collect_cursor_sessions(args.cursor_database, args.plugins_cache, cutoff)


def add_cursor_arguments(collect_parser):
    collect_parser.add_argument("--cursor-database", default=str(DEFAULT_DATABASE),
                                help="Cursor's state.vscdb (read-only)")


def build_parser():
    return track.build_parser("Measure skill quality in Cursor chats (metadata only; Cursor stores no token usage).",
                              read_cursor_sessions, add_cursor_arguments, DEFAULT_EXPORT,
                              "skill-tracking-cursor", "cursor_track:main")


def main(argv=None):
    track.main(argv, build_parser())


if __name__ == "__main__":
    main()
