"""Make the pl31 package importable without loading the Home Assistant integration."""

import pathlib
import sys

DIRECT = pathlib.Path(__file__).resolve().parents[2] / "custom_components/visonic/direct"
if str(DIRECT) not in sys.path:
    sys.path.insert(0, str(DIRECT))
