# Copyright IBM Corp. 2021, 2026
# SPDX-License-Identifier: MPL-2.0

import shutil
from pathlib import Path

import pytest

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def basic_dir(tmp_path: Path) -> Path:
    """Writable copy of the 'basic' fixture (the tool writes next to the .tf files)."""
    dest = tmp_path / "basic"
    shutil.copytree(FIXTURES / "basic", dest)
    return dest
