"""MediUX scraper built on the public MediUX API (https://docs.mediux.io/api/).

MediUX moved from mediux.pro to mediux.io (2026-12). The site now sits behind a
bot check, so set pages can no longer be scraped. The public API needs no
account or key. This module reads it the way the "Sync efficiently" guide asks:

- one request at a time, at least MIN_INTERVAL seconds apart, with a User-Agent
  that names the app;
- every URL is requested once per run (answers, 404s included, are remembered);
- 429: wait Retry-After, else 10 minutes; 503: wait Retry-After, else 60 s.

Routes used (public, no query strings):
  /show-set/{id}  /movie-set/{id}  /collection-set/{id}      one set
  /users/{username}/sets                                      a creator's set kinds
  /users/{username}/sets/{show-sets|movie-sets|collection-sets}/pages/{n}
Images: https://img.mediux.io/assets/original/{id}.{extension}

Old mediux.pro URLs keep working: set ids and usernames are unchanged.
MediUX show and movie ids are TMDb ids.
"""

import re
import threading
import time
from typing import List, Optional, Tuple

import requests

from ..core.logger import get_logger
from ..core.models import PosterInfo

API_URL = "https://api.mediux.io"
IMAGE_URL = "https://img.mediux.io/assets/original"
USER_AGENT = "plex-poster-set-helper/2026.12 (+https://github.com/bbrown430/plex-poster-set-helper)"

SET_ROUTES = ("show-set", "movie-set", "collection-set")
KIND_PAGES = {"showSet": "show-sets", "movieSet": "movie-sets", "collectionSet": "collection-sets"}
PLACEHOLDER_SEASON = 1_000_000

_SET_URL = re.compile(r"/sets/(\d+)")
_USER_URL = re.compile(r"/users?/([^/?#]+)")


class MediuxApiError(Exception):
    """The API could not answer (never the same as "there is nothing")."""


class MediuxApiClient:
    """Sequential, paced, memoising client for the public MediUX API. Thread-safe."""

    MIN_INTERVAL = 0.5       # seconds between requests
    MAX_RETRIES = 2
    RATE_LIMIT_WAIT = 600    # 429 without Retry-After
    UNAVAILABLE_WAIT = 60    # 503 without Retry-After

    def __init__(self):
        self.logger = get_logger()
        self.session = requests.Session()
        self.session.headers["User-Agent"] = USER_AGENT
        self._lock = threading.Lock()
        self._memo = {}
        self._last = 0.0
        self.requests = 0

    def get(self, path: str) -> Optional[dict]:
        """Response body for an API path, or None for 404/410. Raises MediuxApiError otherwise."""
        with self._lock:   # one request at a time, across scraper threads
            if path not in self._memo:
                self._memo[path] = self._fetch(path)
            return self._memo[path]

    def _fetch(self, path: str) -> Optional[dict]:
        for attempt in range(self.MAX_RETRIES + 1):
            wait = self._last + self.MIN_INTERVAL - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            try:
                response = self.session.get(API_URL + path, timeout=30)
            except requests.RequestException as e:
                raise MediuxApiError(f"could not reach MediUX for {path}: {e}") from e
            finally:
                self._last = time.monotonic()
                self.requests += 1
            status = response.status_code
            if status not in (429, 503) or attempt == self.MAX_RETRIES:
                break
            header = response.headers.get("Retry-After", "")
            wait = int(header) if header.isdigit() else (
                self.RATE_LIMIT_WAIT if status == 429 else self.UNAVAILABLE_WAIT)
            self.logger.warning(f"MediUX answered {status} for {path}; waiting {wait} s, then retrying")
            time.sleep(wait)
        if status in (404, 410):
            return None
        if status != 200:
            raise MediuxApiError(f"MediUX answered {status} for {path}")
        try:
            body = response.json()
        except ValueError as e:
            raise MediuxApiError(f"MediUX sent invalid JSON for {path}") from e
        if not isinstance(body, dict) or body.get("data") is None:
            raise MediuxApiError(f"MediUX sent no data for {path}")
        return body


def _image_url(image: Optional[dict]) -> Optional[str]:
    if not image or not image.get("id"):
        return None
    return f"{IMAGE_URL}/{image['id']}.{image.get('extension') or 'jpg'}"


def _str_id(value) -> Optional[str]:
    return str(value) if value not in (None, "") else None


class MediuxApiScraper:
    """Turns MediUX set and creator URLs into PosterInfo lists (movies, shows, collections)."""

    def __init__(self, config=None, client: MediuxApiClient = None):
        self.config = config
        self.client = client or MediuxApiClient()
        self.logger = get_logger()

    # ------------------------------------------------------------------ entry points
    def scrape_url(self, url: str, should_process_item=None) -> Tuple[List[PosterInfo], List[PosterInfo], List[PosterInfo]]:
        m = _SET_URL.search(url)
        if m:
            return self.scrape_set(int(m.group(1)), should_process_item)
        m = _USER_URL.search(url)
        if m:
            return self.scrape_creator(m.group(1), should_process_item)
        raise ValueError(f"Unsupported MediUX URL (expected /sets/<id> or /user/<name>): {url}")

    def scrape_set(self, set_id: int, should_process_item=None):
        for route in SET_ROUTES:
            body = self.client.get(f"/{route}/{set_id}")
            if body is not None:
                return self._parse_set(body["data"], should_process_item)
        raise MediuxApiError(f"MediUX set {set_id} not found (no show, movie or collection set)")

    def scrape_creator(self, username: str, should_process_item=None):
        username = username.lower()
        kinds = self.client.get(f"/users/{username}/sets")
        if kinds is None:
            raise MediuxApiError(f"MediUX creator '{username}' not found")
        movies, shows, collections = [], [], []
        listed = fetched = 0
        for kind in kinds["data"]:
            family = KIND_PAGES.get(kind.get("kind"))
            if not family:
                continue   # game, music, book, ... sets
            for page in range(1, int(kind.get("totalPages") or 0) + 1):
                body = self.client.get(f"/users/{username}/sets/{family}/pages/{page}")
                if body is None:
                    break
                for summary in body["data"]:
                    listed += 1
                    if should_process_item and not self._wanted(summary, should_process_item):
                        continue
                    detail = self.client.get(f"/{family[:-1]}/{summary['id']}")
                    if detail is None:
                        continue
                    fetched += 1
                    m, s, c = self._parse_set(detail["data"], None)  # already checked
                    movies += m; shows += s; collections += c
        self.logger.info(f"MediUX creator '{username}': {listed} sets listed, {fetched} fetched "
                         f"(the rest are for titles not in Plex)")
        return movies, shows, collections

    # ------------------------------------------------------------------ filters
    @staticmethod
    def _call_check(callback, title, year, kind, tmdb_id=None, movie_ids=None):
        try:
            return callback(title, year, kind=kind, tmdb_id=tmdb_id, movie_ids=movie_ids)
        except TypeError:   # older callbacks only take (title, year)
            return True if kind == "collection" else callback(title, year)

    def _wanted(self, summary: dict, callback) -> bool:
        """Check a set summary (creator listing) against Plex before fetching its detail."""
        entity = summary.get("entity") or {}
        kind = entity.get("kind")
        if kind in ("show", "movie"):
            return self._call_check(callback, entity.get("title"), entity.get("year"), kind,
                                    _str_id(entity.get("id")))
        if kind == "collection":
            return self._call_check(callback, entity.get("title"), None, "collection",
                                    movie_ids=[_str_id(i) for i in summary.get("movieIds") or []])
        return True

    def _allowed(self, file_type: str) -> bool:
        filters = getattr(self.config, "mediux_filters", None) if self.config else None
        return not filters or file_type in filters

    # ------------------------------------------------------------------ parsing
    def _parse_set(self, data: dict, should_process_item=None):
        kind = data.get("kind")
        if kind == "showSet":
            return [], self._parse_show(data.get("show") or {}, should_process_item), []
        if kind == "movieSet":
            return self._parse_movie(data.get("movie") or {}, should_process_item), [], []
        if kind == "collectionSet":
            return self._parse_collection(data.get("collection") or {}, should_process_item)
        self.logger.warning(f"MediUX set {data.get('id')}: kind '{kind}' is not supported, skipped")
        return [], [], []

    def _parse_show(self, show: dict, check) -> List[PosterInfo]:
        title, year, tmdb = show.get("title"), show.get("year"), _str_id(show.get("id"))
        if check and not self._call_check(check, title, year, "show", tmdb):
            return []
        out = []

        def add(image, file_type, season, episode):
            url = _image_url(image)
            if url and self._allowed(file_type):
                out.append(PosterInfo(title=title, url=url, source="mediux", year=year,
                                      season=season, episode=episode, tmdb_id=tmdb))

        add(show.get("poster"), "poster", "Cover", None)
        add(show.get("backdrop"), "backdrop", "Backdrop", None)
        for season in show.get("seasons") or []:
            number = season.get("seasonNumber")
            if number is None:
                continue
            if number >= PLACEHOLDER_SEASON:
                # Since the 2026 move MediUX stores some seasons as
                # 1,000,000 + an internal id; the real number is not given.
                self.logger.debug(f"MediUX: '{title}' season {number} is a placeholder number, skipped")
                continue
            add(season.get("poster"), "poster", number, "Cover")
            for episode in season.get("episodes") or []:
                if episode.get("episodeNumber") is not None:
                    add(episode.get("titlecard"), "title_card", number, episode["episodeNumber"])
        return out

    def _movie_posters(self, movie: dict) -> List[PosterInfo]:
        title, year, tmdb = movie.get("title"), movie.get("year"), _str_id(movie.get("id"))
        out = []
        for image, file_type, backdrop in ((movie.get("poster"), "poster", False),
                                           (movie.get("backdrop"), "backdrop", True)):
            url = _image_url(image)
            if url and year and self._allowed(file_type):
                out.append(PosterInfo(title=title, url=url, source="mediux", year=year,
                                      tmdb_id=tmdb, backdrop=backdrop))
        return out

    def _parse_movie(self, movie: dict, check) -> List[PosterInfo]:
        if check and not self._call_check(check, movie.get("title"), movie.get("year"), "movie",
                                          _str_id(movie.get("id"))):
            return []
        return self._movie_posters(movie)

    def _parse_collection(self, collection: dict, check):
        films = collection.get("movies") or []
        if check and not self._call_check(check, collection.get("title"), None, "collection",
                                          movie_ids=[_str_id(m.get("id")) for m in films]):
            return [], [], []
        collections = []
        for image, file_type, backdrop in ((collection.get("poster"), "poster", False),
                                           (collection.get("backdrop"), "backdrop", True)):
            url = _image_url(image)
            if url and collection.get("title") and self._allowed(file_type):
                # year=None marks a collection (PosterInfo.is_collection)
                collections.append(PosterInfo(title=collection["title"], url=url, source="mediux",
                                              backdrop=backdrop))
        movies = [p for film in films for p in self._movie_posters(film)]
        return movies, [], collections
