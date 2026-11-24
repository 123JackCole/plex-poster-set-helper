"""Remembers which image was last uploaded to each Plex target.

The weekly run used to re-upload every poster, backdrop and title card,
even when nothing had changed. With this file, an image whose URL matches
the one uploaded last time is skipped (no Plex write at all).

File: upload_state.json next to main.py (git-ignored).
Key:  "<ratingKey>|<season>|<episode>|<poster|art>", where ratingKey is the
      show / movie / collection the set matched, so no extra Plex lookups
      are needed to decide.
Reset: resetting an item to its default posters (CLI/GUI reset) forgets its
       keys, and `python main.py bulk --force` ignores the file for a run.
"""

import json
import os
import threading
from datetime import datetime

from ..utils.helpers import get_exe_dir

STATE_FILE = os.path.join(get_exe_dir(), "upload_state.json")


class UploadState:
    _instance = None
    _instance_lock = threading.Lock()

    def __new__(cls):
        with cls._instance_lock:
            if cls._instance is None:
                inst = super().__new__(cls)
                inst._lock = threading.Lock()
                inst._data = None
                inst._dirty = 0
                cls._instance = inst
        return cls._instance

    def _load(self):
        if self._data is None:
            try:
                with open(STATE_FILE, "r", encoding="utf-8") as f:
                    self._data = json.load(f)
            except (FileNotFoundError, ValueError):
                self._data = {}

    @staticmethod
    def key(rating_key, season, episode, art: bool) -> str:
        return f"{rating_key}|{season if season is not None else ''}|{episode if episode is not None else ''}|{'art' if art else 'poster'}"

    def is_current(self, key: str, url: str) -> bool:
        with self._lock:
            self._load()
            entry = self._data.get(key)
            return bool(entry) and entry.get("url") == url

    def record(self, key: str, url: str, description: str):
        with self._lock:
            self._load()
            self._data[key] = {"url": url, "at": datetime.now().isoformat(timespec="seconds"), "target": description}
            self._dirty += 1
            if self._dirty >= 50:
                self._save_locked()

    def forget_item(self, rating_key) -> int:
        """Forget every key of one show/movie/collection (after a reset)."""
        prefix = f"{rating_key}|"
        with self._lock:
            self._load()
            keys = [k for k in self._data if k.startswith(prefix)]
            for k in keys:
                del self._data[k]
            if keys:
                self._save_locked()
            return len(keys)

    def save(self):
        with self._lock:
            if self._data is not None and self._dirty:
                self._save_locked()

    def _save_locked(self):
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self._data, f, ensure_ascii=False, indent=0, sort_keys=True)
        os.replace(tmp, STATE_FILE)
        self._dirty = 0
