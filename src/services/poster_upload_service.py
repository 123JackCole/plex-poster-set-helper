"""Download posters and upload them to Plex.

Flow for a batch of posters (process_posters):
  1. resolve each poster to Plex items (PlexService.find_in_library / find_collection);
  2. de-duplicate per Plex target: when several sets cover the same item, the one
     from the later line of the bulk file wins (poster.order), so each target gets
     at most one upload per run;
  3. skip a target whose image URL equals the one uploaded last time
     (upload_state.json), unless force=True;
  4. upload through the shared PlexWriteGate (one write at a time, paced, retried
     when Plex is busy) and make sure the show/movie/collection carries the app's
     labels -- at most one label write per item per run, none when already set.
"""

import os
import tempfile
import threading
import time
from collections import Counter
from urllib.parse import urlparse

import requests

from ..core.logger import get_logger
from ..core.models import PosterInfo
from .plex_writer import PlexWriteGate
from .upload_state import UploadState

MAIN_LABEL = "plex_poster_set_helper"
SOURCE_LABELS = ("plex_poster_set_helper_mediux", "plex_poster_set_helper_posterdb")

# ThePosterDB answers 429 Too Many Requests after a short burst and then lets about
# 30 image downloads a minute through (Set Posters runs of 2026-12-07/14).
DOWNLOAD_INTERVALS = {"theposterdb.com": 2.0}   # seconds between downloads, per host
RATE_LIMIT_WAITS = (60, 120, 300)              # waits before retrying a 429 (unless Retry-After)


class PosterUploadService:
    """Service for downloading and uploading posters to Plex."""

    def __init__(self, plex_service, dry_run: bool = False, force: bool = False):
        self.plex_service = plex_service
        self.logger = get_logger()
        self.session = requests.Session()
        # Add headers to mimic a real browser
        self.session.headers.update({
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36',
            'Accept': 'image/avif,image/webp,image/apng,image/svg+xml,image/*,*/*;q=0.8',
            'Accept-Language': 'en-US,en;q=0.9',
            'Accept-Encoding': 'gzip, deflate, br',
            'Referer': 'https://mediux.pro/',
            'Sec-Fetch-Dest': 'image',
            'Sec-Fetch-Mode': 'no-cors',
            'Sec-Fetch-Site': 'same-origin',
        })
        config = getattr(plex_service, "config", None)
        interval = getattr(config, "plex_write_interval", 1.0) if config else 1.0
        self.dry_run = dry_run
        self.force = force
        self.gate = PlexWriteGate(interval=interval, dry_run=dry_run)
        self.state = UploadState()
        self.stats = Counter()
        self.missing_targets = Counter()   # (library, show title) -> count of seasons/episodes not in Plex
        self._lock = threading.Lock()
        self._download_lock = threading.Lock()
        self._last_download = {}           # host -> monotonic time of the last download
        self._labelled = set()            # ratingKeys whose labels were checked this run
        self._collection_cache = {}
        self._seasons = {}                 # show ratingKey -> {index: season}
        self._episodes = {}                # season ratingKey -> {index: episode}

    # ------------------------------------------------------------------ resolve
    def _resolve(self, poster: PosterInfo):
        ps = self.plex_service
        if poster.is_collection():
            libraries = ps.movie_libraries + ps.tv_libraries
            with self._lock:
                if poster.title in self._collection_cache:
                    return self._collection_cache[poster.title]
            found = ps.find_collection(libraries, poster.title)
            with self._lock:
                self._collection_cache[poster.title] = found
            return found
        libraries = ps.movie_libraries if poster.is_movie() else ps.tv_libraries
        return ps.find_in_library(libraries, poster.title, poster.year, tmdb_id=poster.tmdb_id)

    @staticmethod
    def _is_art(poster: PosterInfo) -> bool:
        return bool(getattr(poster, "backdrop", False)) or poster.season == "Backdrop"

    @staticmethod
    def _target_parts(poster: PosterInfo):
        """(season, episode) part of the state key; None for show/movie level."""
        if not poster.is_tv_show():
            return None, None
        if poster.episode is not None and isinstance(poster.episode, int):
            return poster.season, poster.episode
        if isinstance(poster.season, int):
            return poster.season, None
        return None, None

    # ------------------------------------------------------------------ targets
    def _season(self, show, index):
        with self._lock:
            seasons = self._seasons.get(show.ratingKey)
        if seasons is None:
            seasons = {s.index: s for s in show.seasons()}
            with self._lock:
                self._seasons[show.ratingKey] = seasons
        return seasons.get(index)

    def _episode(self, season, index):
        with self._lock:
            episodes = self._episodes.get(season.ratingKey)
        if episodes is None:
            episodes = {e.index: e for e in season.episodes()}
            with self._lock:
                self._episodes[season.ratingKey] = episodes
        return episodes.get(index)

    def _get_target(self, item, poster: PosterInfo):
        season_no, episode_no = self._target_parts(poster)
        if season_no is None:
            return item
        try:
            season = self._season(item, season_no)
            if season is None or episode_no is None:
                return season
            return self._episode(season, episode_no)
        except Exception as e:
            self.logger.warning(f"Could not read seasons/episodes of '{item.title}': {e}")
            return None

    @staticmethod
    def _describe(item, poster: PosterInfo) -> str:
        lib = getattr(item, "librarySectionTitle", "?")
        text = f"{lib}: {item.title}"
        season_no, episode_no = PosterUploadService._target_parts(poster)
        if episode_no is not None:
            text += f" S{season_no}E{episode_no}"
        elif season_no is not None:
            text += f" Season {season_no}"
        if PosterUploadService._is_art(poster):
            text += " (backdrop)"
        return text

    # ------------------------------------------------------------------ labels
    def _ensure_labels(self, item, source: str):
        """Make sure the matched show/movie/collection carries the app's labels.

        Seasons and episodes are not labelled: the reset tools find items by the
        show/movie label and reset their children from there.
        """
        with self._lock:
            if item.ratingKey in self._labelled:
                return
            self._labelled.add(item.ratingKey)
        try:
            current = [t.tag for t in (item.labels or [])]
        except Exception:
            return  # item type without labels
        current_cf = {t.casefold() for t in current}
        wanted = [MAIN_LABEL, f"{MAIN_LABEL}_{source}"]
        missing = [w for w in wanted if w.casefold() not in current_cf]
        stale = [t for t in current
                 if t.casefold() in SOURCE_LABELS and t.casefold() != wanted[1].casefold()]
        if not missing and not stale:
            self.stats["labels_already_set"] += 1
            return
        desc = f"{getattr(item, 'librarySectionTitle', '?')}: {item.title}"
        try:
            if missing:   # one PUT: current labels + missing
                self.gate.write("label", f"{desc} +{missing}", item.addLabel, missing)
            if stale:     # only when an item switches source (mediux <-> posterdb)
                self.gate.write("label", f"{desc} -{stale}", item.removeLabel, stale)
        except Exception as e:
            self.logger.error(f"✗ Could not update labels on {desc}: {e}")

    # ------------------------------------------------------------------ io
    def _pace_download(self, host: str):
        """Keep downloads from one host at least DOWNLOAD_INTERVALS[host] seconds apart."""
        interval = DOWNLOAD_INTERVALS.get(host, 0)
        if not interval:
            return
        with self._download_lock:
            wait = self._last_download.get(host, 0) + interval - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self._last_download[host] = time.monotonic()

    def _download_image(self, url: str):
        host = (urlparse(url).hostname or "").lower().removeprefix("www.")
        try:
            for attempt in range(len(RATE_LIMIT_WAITS) + 1):
                self._pace_download(host)
                response = self.session.get(url, timeout=30)
                if response.status_code != 429:
                    break
                self.stats["download_rate_limited"] += 1
                if attempt == len(RATE_LIMIT_WAITS):
                    break
                retry_after = response.headers.get("Retry-After", "")
                wait = (max(5, min(int(retry_after), 300)) if retry_after.isdigit()
                        else RATE_LIMIT_WAITS[attempt])
                self.logger.warning(f"{host} answered 429 Too Many Requests; waiting {wait} s, then retrying")
                time.sleep(wait)
            response.raise_for_status()
            suffix = '.jpg'
            if url.lower().endswith('.png'):
                suffix = '.png'
            elif url.lower().endswith('.webp'):
                suffix = '.webp'
            temp_file = tempfile.NamedTemporaryFile(suffix=suffix, delete=False)
            temp_file.write(response.content)
            temp_file.close()
            return temp_file.name
        except Exception as e:
            self.logger.error(f"✗ Error downloading image {url}: {e}")
            return None

    @staticmethod
    def _cleanup_temp_file(filepath: str):
        try:
            if filepath and os.path.exists(filepath):
                os.remove(filepath)
        except Exception:
            pass

    # ------------------------------------------------------------------ main
    def process_posters(self, posters):
        """Resolve, de-duplicate (later bulk-file line wins) and upload a batch."""
        plan = {}
        for poster in sorted(posters, key=lambda p: getattr(p, "order", 0)):
            self.stats["posters_scraped"] += 1
            items = self._resolve(poster)
            if not items:
                self.stats["posters_without_plex_match"] += 1
                continue
            season_no, episode_no = self._target_parts(poster)
            for item in items:
                key = UploadState.key(item.ratingKey, season_no, episode_no, self._is_art(poster))
                if key in plan:
                    self.stats["duplicates_dropped"] += 1
                    old = plan[key][0]
                    self.logger.debug(f"DUPLICATE {self._describe(item, poster)}: {old.url} (order {old.order}) "
                                      f"replaced by {poster.url} (order {poster.order})")
                plan[key] = (poster, item)

        for key, (poster, item) in plan.items():
            self._apply(key, poster, item)
        self.state.save()

    def process_poster(self, poster: PosterInfo):
        """Process a single poster (GUI / single URL)."""
        self.process_posters([poster])

    def _apply(self, key, poster: PosterInfo, item):
        desc = self._describe(item, poster)
        if not self.force and self.state.is_current(key, poster.url):
            self.stats["unchanged_skipped"] += 1
            self.logger.debug(f"UNCHANGED {desc}")
            return

        target = self._get_target(item, poster)
        if target is None:
            self.stats["target_not_in_plex"] += 1
            with self._lock:
                self.missing_targets[(getattr(item, "librarySectionTitle", "?"), item.title)] += 1
            self.logger.debug(f"NOT IN PLEX {desc}")
            return

        art = self._is_art(poster)
        if self.dry_run:
            self.gate.write("upload", desc, None)
            self.stats["would_upload"] += 1
            self._ensure_labels(item, poster.source)
            return

        image_path = self._download_image(poster.url)
        if not image_path:
            self.stats["download_failed"] += 1
            return
        try:
            upload = target.uploadArt if art else target.uploadPoster
            self.gate.write("upload", desc, upload, filepath=image_path)
            self.state.record(key, poster.url, desc)
            self.stats["uploaded"] += 1
            self.logger.info(f"✓ Uploaded {'backdrop' if art else 'poster'}: {desc}")
            self._ensure_labels(item, poster.source)
        except Exception as e:
            self.stats["upload_failed"] += 1
            self.logger.error(f"✗ Upload failed for {desc}: {e}")
        finally:
            self._cleanup_temp_file(image_path)

    # ------------------------------------------------------------------ report
    def summary_lines(self):
        ps = self.plex_service
        s, g = self.stats, self.gate.stats
        lines = [
            f"Mode: {'DRY RUN (no Plex writes)' if self.dry_run else 'live'}{' + force' if self.force else ''}",
            f"Posters scraped: {s['posters_scraped']}, without a Plex match: {s['posters_without_plex_match']}",
            f"Title lookups by method: {dict(ps.match_stats)}",
            f"Plex targets: duplicates dropped {s['duplicates_dropped']}, unchanged skipped {s['unchanged_skipped']}, "
            f"season/episode not in Plex {s['target_not_in_plex']}",
            f"Uploads: done {s['uploaded']}, would upload {s['would_upload']}, failed {s['upload_failed']}, "
            f"download failed {s['download_failed']} (429 rate-limit answers: {s['download_rate_limited']})",
            f"Labels: already set {s['labels_already_set']}, writes {g['label']}, would write {g['would_label']}",
            f"Plex writes: {g['plex_writes']}, busy errors {g['busy_errors']}, retries {g['retries']}, "
            f"gave up {g['gave_up']}",
        ]
        return lines

    def write_report(self, path: str):
        notes = {}
        for category, text in self.plex_service.match_notes:
            notes.setdefault(category, []).append(text)
        with open(path, "w", encoding="utf-8") as f:
            f.write("Plex Poster Set Helper - match report\n\n")
            for line in self.summary_lines():
                f.write(line + "\n")
            order = ["AMBIGUOUS (skipped)", "SAME TITLE, OTHER YEAR (not matched)", "TITLE AFTER GUID MISS",
                     "MATCHED IN SEVERAL LIBRARIES", "YEAR +-1", "FUZZY"]
            for category in order + sorted(set(notes) - set(order)):
                rows = sorted(set(notes.get(category, [])))
                if not rows:
                    continue
                f.write(f"\n== {category}: {len(rows)}\n")
                for r in rows:
                    f.write(f"  {r}\n")
            if self.missing_targets:
                f.write(f"\n== SEASONS/EPISODES IN THE SET BUT NOT IN PLEX (by show): {len(self.missing_targets)}\n")
                for (lib, title), n in self.missing_targets.most_common():
                    f.write(f"  {lib}: {title} - {n}\n")
