"""Download pinned Meta GAIA2 filesystem backing store with retry (used at Docker build time)."""
from __future__ import annotations

import sys
import time
from huggingface_hub import snapshot_download

REPO_ID = "meta-agents-research-environments/gaia2_filesystem"
REVISION = sys.argv[1]
LOCAL_DIR = sys.argv[2]

for attempt in range(1, 6):
    try:
        snapshot_download(
            REPO_ID,
            repo_type="dataset",
            revision=REVISION,
            local_dir=LOCAL_DIR,
            max_workers=4,
        )
        break
    except Exception as exc:
        if attempt == 5:
            raise
        print(f"gaia2_filesystem retry {attempt}/5 after {type(exc).__name__}: {exc}", flush=True)
        time.sleep(5 * attempt)
