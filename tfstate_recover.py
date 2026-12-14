#!/usr/bin/env python3
# Copyright IBM Corp. 2021, 2026
# SPDX-License-Identifier: MPL-2.0

"""Launcher: run the tool from a checkout without installing it (python3 tfstate_recover.py ...)."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

from tfstate_recover.cli import main  # noqa: E402

if __name__ == "__main__":
    main()
