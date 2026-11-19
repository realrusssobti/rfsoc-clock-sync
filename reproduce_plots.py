"""Regenerate the November 19 live bench figures offline from the archived CSVs."""
from pathlib import Path
import subprocess
import sys

live = Path(__file__).resolve().parent / "live"
scripts = [live / "analyze.py", live / "locked_zoom.py"]
for name in ("analyze.py", "compare.py", "spike_analysis.py"):
    scripts.extend(sorted(live.glob(f"*/{name}")))
for script in scripts:
    print(f"Running {script.relative_to(live)}", flush=True)
    subprocess.run([sys.executable, script.name], cwd=script.parent, check=True)
