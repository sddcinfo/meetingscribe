"""``python -m meeting_scribe.net_daemon`` entry point.

Single-line indirection to keep ``daemon.main`` testable in isolation
without ``if __name__ == '__main__'`` ceremony.
"""

from __future__ import annotations

import sys

from meeting_scribe.net_daemon.daemon import main

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
