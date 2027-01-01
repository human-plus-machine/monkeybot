#!/usr/bin/env python3

from __future__ import annotations

import json
import sys

from browser_mcp.server import tool_surface


def main() -> int:
    json.dump(tool_surface(), sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
