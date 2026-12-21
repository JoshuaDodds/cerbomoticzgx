"""Exercise health details through the dashboard's actual fetch/render path."""
import shutil
import subprocess
from pathlib import Path

import pytest


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_hvac_health_details():
    script = Path(__file__).parent / "js" / "hvac_health.js"
    subprocess.run(["node", str(script)], check=True, timeout=30)
