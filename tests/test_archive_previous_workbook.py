"""DD v3.4.30: the live folder holds ONE workbook. A previous workbook that is
open (locked) is waited for and archived once closed, never left beside the new
one. Run: python tests/test_archive_previous_workbook.py"""
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import data_dictionary_v3 as dd  # noqa: E402

results = []


def check(name, ok, got=""):
    results.append(bool(ok))
    print(("PASS" if ok else "FAIL"), name, "" if ok else got)


tmp = Path(tempfile.mkdtemp())
live, arch = tmp / "live", tmp / "archive"
live.mkdir()
dd.ARCHIVE_DIR = arch

old = live / "Data Dictionary - Acme - 2026-11-23.xlsx"
old.write_bytes(b"morning")
stuck = dd._archive_previous_waiting(live, "Acme", wait=5, poll=1)
check("an old workbook that is not open: archived at once",
      not stuck and not old.exists() and (arch / old.name).read_bytes() == b"morning")

again = live / "Data Dictionary - Acme - 2026-11-23 (new).xlsx"
again.write_bytes(b"afternoon")
if sys.platform == "win32":
    fh = open(again, "rb")      # Windows will not move a file that is open
    threading.Thread(target=lambda: (time.sleep(2), fh.close()), daemon=True).start()
    t0 = time.time()
    stuck = dd._archive_previous_waiting(live, "Acme", wait=10, poll=1)
    check("a locked workbook: waited for, then archived",
          not stuck and not again.exists() and (arch / again.name).exists()
          and 1.5 < time.time() - t0 < 9, (stuck, time.time() - t0))

    third = live / "Data Dictionary - Acme - 2026-11-24.xlsx"
    third.write_bytes(b"x")
    fh2 = open(third, "rb")
    stuck = dd._archive_previous_waiting(live, "Acme", wait=2, poll=1)
    fh2.close()
    check("still open after the wait: reported as stuck, not lost", stuck == [third] and third.exists(), stuck)
    third.unlink()

# v3.4.31: a workbook from before 2026-11-13 is named by the sandbox, not its title.
dd.SANDBOX_TITLES = {"roi-prod": "Acme ROI Prod"}
legacy = live / "Data Dictionary - roi-prod - 2026-11-19.xlsx"
legacy.write_bytes(b"old name")
other = live / "Data Dictionary - uk-prod - 2026-11-19.xlsx"
other.write_bytes(b"another sandbox")
stuck = dd._archive_previous_waiting(live, "Acme ROI Prod", wait=2, poll=1)
check("an old sandbox-named workbook is archived too; another sandbox's is not",
      not stuck and not legacy.exists() and (arch / legacy.name).exists() and other.exists())
print(f"\n{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
