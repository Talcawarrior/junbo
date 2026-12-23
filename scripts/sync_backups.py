"""D: yokken C:'ye alinan yedekleri D: takilinca tasir (2026-12-22).

Kullanici: "d her zaman takili degil, yokken c ye alinacak, varken, oraya tasinacak".
JunboDataWatchdog her tick'te, D: (JUNBO_BACKUP_DIR) takiliysa ve C: yedek
klasorunde bekleyen yedek varsa bunu calistirir. Elle de calisir:

    python scripts/sync_backups.py

Bir kosu --budget saniye dolunca yeni yedege baslamaz (gorevin 30 dk siniri
var); kalanlar sonraki tick'te tasinir. D:'de olusan fazlalik sonraki yedekte
normal sinirla (etiket/prefix basina 7) budanir. Log: <veri>/logs/backup_sync.log
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from utils.backup_mover import GB, sync_fallback_backups  # noqa: E402
from utils.db_paths import get_data_dir  # noqa: E402


def _log(msg: str) -> None:
    line = f"{datetime.now():%Y-%m-%d %H:%M:%S} {msg}"
    print(line, flush=True)
    try:
        log_file = Path(get_data_dir()) / "logs" / "backup_sync.log"
        log_file.parent.mkdir(parents=True, exist_ok=True)
        with open(log_file, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="C:'deki gecici yedekleri D:'ye tasir.")
    ap.add_argument("--budget", type=float, default=480, help="bu kadar saniye sonra yeni yedege baslama")
    args = ap.parse_args(argv)
    res = sync_fallback_backups(budget_s=args.budget, log=_log)
    if res is None:
        return 0
    note = " (sure doldu; kalanlar sonraki turda)" if res.out_of_time else ""
    _log(f"tasindi: {res.moved_files} dosya, {res.moved_bytes / GB:.1f} GB{note}")
    if res.skipped_recent:
        _log(f"atlandi (yaziliyor): {len(res.skipped_recent)} dosya")
    for err in res.errors:
        _log(f"SORUN: {err}")
    return 1 if res.errors else 0


if __name__ == "__main__":
    sys.exit(main())
