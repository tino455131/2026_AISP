"""Offline acceptance entry for TOOL03 (P28-A): ``python -m meeting_ai.check_summarize_meeting [--candidate PATH]``."""
import sys

from .meeting_tools.acceptance import main

if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
