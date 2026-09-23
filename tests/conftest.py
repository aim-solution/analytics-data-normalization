from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PILOT = ROOT / "projects" / "thermal-insulation-ua"


@pytest.fixture
def root():
    return ROOT


@pytest.fixture
def pilot():
    return PILOT


@pytest.fixture
def dim_rules():
    return {
        "dimensions": {
            "thickness_range": [10, 400],
            "width_range": [100, 2000],
            "length_range": [200, 20000],
        }
    }
