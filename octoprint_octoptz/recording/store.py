"""Recording and snapshot files: listing, safe download paths, storage
usage and retention. Video segments are written by MediaMTX (fMP4);
snapshots are written here."""

import os
import shutil
import time
from typing import Dict, List, Optional

ALLOWED_EXT = (".mp4", ".ts", ".jpg", ".jpeg")


class RecordingStore:
    def __init__(self, root: str):
        self.root = os.path.realpath(root)

    def set_root(self, root: str):
        self.root = os.path.realpath(root)

    def _ensure(self):
        os.makedirs(self.root, exist_ok=True)

    def resolve(self, rel: str) -> Optional[str]:
        """Map a client-supplied relative path to a file under root, or None."""
        if not rel or "\0" in rel:
            return None
        full = os.path.realpath(os.path.join(self.root, rel))
        if not full.startswith(self.root + os.sep):
            return None
        if not full.lower().endswith(ALLOWED_EXT) or not os.path.isfile(full):
            return None
        return full

    def save_snapshot(self, cam_id: str, jpeg: bytes) -> str:
        d = os.path.join(self.root, cam_id, "snapshots")
        os.makedirs(d, exist_ok=True)
        name = time.strftime("%Y-%m-%d_%H-%M-%S") + f"-{int(time.time() * 1000) % 1000:03d}.jpg"
        path = os.path.join(d, name)
        with open(path, "wb") as f:
            f.write(jpeg)
        return os.path.relpath(path, self.root)

    def list(self, cam_id: Optional[str] = None) -> List[Dict]:
        self._ensure()
        out = []
        base = os.path.join(self.root, cam_id) if cam_id else self.root
        for dirpath, _dirs, files in os.walk(base):
            for f in files:
                if not f.lower().endswith(ALLOWED_EXT):
                    continue
                full = os.path.join(dirpath, f)
                try:
                    st = os.stat(full)
                except OSError:
                    continue
                rel = os.path.relpath(full, self.root)
                out.append({"path": rel, "camera": rel.split(os.sep)[0], "size": st.st_size,
                            "modified": int(st.st_mtime),
                            "type": "snapshot" if f.lower().endswith((".jpg", ".jpeg")) else "video"})
        out.sort(key=lambda r: r["modified"], reverse=True)
        return out

    def delete(self, rel: str) -> bool:
        full = self.resolve(rel)
        if not full:
            return False
        os.remove(full)
        return True

    def usage(self) -> Dict:
        self._ensure()
        total = sum(r["size"] for r in self.list())
        disk = shutil.disk_usage(self.root)
        return {"bytes": total, "disk_free": disk.free, "disk_total": disk.total, "path": self.root}

    def enforce_limit(self, max_bytes: int) -> int:
        """Delete oldest files until under ``max_bytes``. Returns files removed."""
        if max_bytes <= 0:
            return 0
        files = sorted(self.list(), key=lambda r: r["modified"])
        total = sum(r["size"] for r in files)
        removed = 0
        for r in files:
            if total <= max_bytes:
                break
            if self.delete(r["path"]):
                total -= r["size"]
                removed += 1
        return removed
