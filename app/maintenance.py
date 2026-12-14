"""Process-wide locks shared by restore, scheduler jobs and backup endpoints."""
from __future__ import annotations

import threading

# Held for the whole duration of a database restore. Jobs skip while it is held and the web app answers 503.
maintenance_lock = threading.Lock()
# One backup (create + optional upload) at a time: nightly job, /ops/backup/run and /ops/onedrive/backup-now.
backup_lock = threading.Lock()

BUSY_MESSAGE = "กำลังกู้คืนข้อมูล โปรดลองใหม่"
BACKUP_BUSY_MESSAGE = "มีการสำรองข้อมูลกำลังทำงานอยู่"
