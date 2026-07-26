#!/usr/bin/env python3
"""Compatibility wrapper. Use scripts/heisenberg_live_smoke.py for new integrations."""
from heisenberg_live_smoke import main

if __name__ == "__main__":
    raise SystemExit(main())
