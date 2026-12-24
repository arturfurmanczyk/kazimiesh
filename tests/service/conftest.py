import sys
from pathlib import Path

# Test folders are not packages, so the shared helpers need their folder on the path.
sys.path.insert(0, str(Path(__file__).parent))
sys.path.insert(0, str(Path(__file__).parent.parent / "nightly"))
