#!/usr/bin/env python3
"""Backward-compatible launcher for ``python noisy.py --config config.json``.

The implementation lives in the ``noisy`` package next to this file; this
thin script only keeps the historical invocation (and e.g. existing systemd
units that use it) working.

Copyright (C) 2026 Kyrylo Pikhno (https://github.com/KyryloPikhno/Noisy).
Inspired by the original noisy by Itay Hury (https://github.com/1tayH/noisy).
Licensed under the GNU GPLv3 License, see the LICENSE file for details.
"""

from noisy.cli import main

if __name__ == "__main__":
    main()
