"""Plex service for managing Plex server connections and operations."""

from typing import List, Optional, Tuple
import xml.etree.ElementTree
import re
import unicodedata
from collections import Counter
from difflib import SequenceMatcher

from plexapi.server import PlexServer
import plexapi.exceptions
import requests
import threading

from ..core.config import Config
from ..core.logger import get_logger

# Plex adds disambiguators to titles ("Foundation (2021)", "Laid (US)") and
# HAMA adds tags ("One Piece [anidb-69]"); they are ignored when comparing.
_TITLE_SUFFIX = re.compile(r"(\s*\[[^\]]*\])+$|\s*\((?:\d{4}|US|UK|AU|NZ|CA|JP|KR)\)$", re.IGNORECASE)
_MAPPING_YEAR = re.compile(r"^(.*\S)\s+\((\d{4})\)$")
FUZZY_CUTOFF = 0.95
YEAR_WINDOW = 1


def normalize_title(title: Optional[str]) -> str:
    """Lower-case, strip accents/punctuation and Plex/HAMA suffixes."""
    s = title or ""
    for _ in range(3):
        s = _TITLE_SUFFIX.sub("", s).strip()
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()
    s = s.casefold().replace("&", " and ")
    s = re.sub(r"[^\w\s]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


# Sequel/part numbers: "Blood and Honey 2" must not fuzzy-match "Blood and Honey".
# Single letters (I, V, X) are left out: they are also words and titles.
_NUMBER_TOKEN = re.compile(r"^(?:\d+|ii|iii|iv|vi|vii|viii|ix)$")


def title_numbers(norm: str) -> Counter:
    """Number tokens of a normalized title (digits and Roman II-IX)."""
    return Counter(t for t in norm.split() if _NUMBER_TOKEN.match(t))


class _LibraryIndex:
    """All items of one library, read once per run (one Plex GET)."""

    def __init__(self, library):
        self.library = library
        self.rows = []
        self.by_tmdb = {}
        for item in library.all():
            names = {normalize_title(item.title),
                     normalize_title(getattr(item, "originalTitle", None)),
                     normalize_title(getattr(item, "titleSort", None))} - {""}
            tmdb = set()
            try:
                tmdb = {g.id[7:] for g in item.guids if g.id.startswith("tmdb://")}
            except Exception:
                pass
            row = {"item": item, "title": item.title, "year": item.year, "names": names}
            self.rows.append(row)
            for t in tmdb:
                self.by_tmdb.setdefault(t, row)
        self.has_tmdb = bool(self.by_tmdb)


class PlexService:
    """Service for interacting with Plex Media Server."""
    
    def __init__(self, config: Config = None):
        """Initialize Plex service.
        
        Args:
            config: Configuration object containing Plex settings.
        """
        self.config = config
        self.plex: Optional[PlexServer] = None
        self.tv_libraries: List = []
        self.movie_libraries: List = []
        
        self._library_titles_cache = {}
        self._cache_lock = threading.Lock()
        self._index = {}            # library title -> _LibraryIndex
        self._match_cache = {}      # (library titles, title, year, tmdb) -> [items]
        self.match_stats = Counter()
        self.match_notes = []       # report lines: (category, text)
        self.logger = get_logger()
    
    def setup(self, gui_mode: bool = False) -> Tuple[List, List]:
        """Setup Plex server connection and libraries.
        
        Args:
            gui_mode: Whether running in GUI mode for error handling.
            
        Returns:
            Tuple of (tv_libraries, movie_libraries).
        """
        if not self.config or not self.config.base_url or not self.config.token:
            error_msg = "Invalid Plex token or base URL. Please provide valid values in config.json or via the GUI."
            self._handle_error(error_msg, gui_mode)
            return None, None
        
        try:
            self.plex = PlexServer(self.config.base_url, self.config.token)
        except requests.exceptions.RequestException as e:
            self._handle_error(f"Unable to connect to Plex server: {str(e)}", gui_mode)
            return None, None
        except plexapi.exceptions.Unauthorized as e:
            self._handle_error(f"Invalid Plex token: {str(e)}", gui_mode)
            return None, None
        except xml.etree.ElementTree.ParseError as e:
            self._handle_error(f"Received invalid XML from Plex server: {str(e)}", gui_mode)
            return None, None
        except Exception as e:
            self._handle_error(f"Unexpected error: {str(e)}", gui_mode)
            return None, None
        
        # Setup TV libraries
        self.tv_libraries = self._setup_libraries(
            self.config.tv_library, 
            "TV library",
            gui_mode
        )
        
        # Setup movie libraries
        self.movie_libraries = self._setup_libraries(
            self.config.movie_library,
            "Movie library",
            gui_mode
        )
        
        return self.tv_libraries, self.movie_libraries
    
    def _setup_libraries(self, library_names: any, library_type: str, gui_mode: bool) -> List:
        """Setup library sections.
        
        Args:
            library_names: String or list of library names.
            library_type: Type description for error messages.
            gui_mode: Whether in GUI mode.
            
        Returns:
            List of library objects.
        """
        if isinstance(library_names, str):
            library_names = [library_names]
        elif not isinstance(library_names, list):
            error_msg = f"{library_type} must be either a string or a list"
            self._handle_error(error_msg, gui_mode)
            return []
        
        libraries = []
        for lib_name in library_names:
            try:
                plex_lib = self.plex.library.section(lib_name)
                libraries.append(plex_lib)
            except plexapi.exceptions.NotFound as e:
                error_msg = f'{library_type} named "{lib_name}" not found: {str(e)}'
                self._handle_error(error_msg, gui_mode)
        
        return libraries
    
    # ------------------------------------------------------------------
    # Matching
    #
    # Old behaviour (replaced 2026-11): plexapi `library.get(title)` is a
    # substring search, so "You" matched "How Heavy Are the Dumbbells You
    # Lift?" and "FROM" matched "Colin from Accounts"; a fuzzy title that
    # failed the year window then fell back to ANY year (remakes: Berserk
    # 2016 -> 1997, Moana 2026 -> 2016). Evidence: audit/evidence/
    # poster-match-replay-2026-11-23.
    #
    # New order, per library:
    #   1. TMDb GUID, when the set gives a TMDb id and the library has
    #      tmdb:// GUIDs (TV Shows, Movies). Title and year don't matter.
    #   2. Title equal after normalize_title() (title, originalTitle or
    #      titleSort), year within +-1 (closest year wins; a tie is skipped).
    #   3. Fuzzy (>= 0.95) on normalised titles, year within +-1.
    #   No "any year" fallback. Near misses go to the mismatch report;
    #   real exceptions can be pinned with a title mapping, optionally
    #   with years: "Title (2017)": "Title (2015)".
    # ------------------------------------------------------------------
    def _get_index(self, library) -> _LibraryIndex:
        with self._cache_lock:
            idx = self._index.get(library.title)
            if idx is None:
                self.logger.info(f"Reading library '{library.title}' for matching...")
                idx = _LibraryIndex(library)
                self._index[library.title] = idx
                with_tmdb = len({id(row) for row in idx.by_tmdb.values()})
                self.logger.info(f"Library '{library.title}': {len(idx.rows)} items, "
                                 f"{with_tmdb} with TMDb GUIDs")
            return idx

    def has_tmdb_id(self, libraries: List, tmdb_id) -> bool:
        """True when any of the libraries has an item with this TMDb GUID (no title check)."""
        return any(str(tmdb_id) in self._get_index(lib).by_tmdb for lib in libraries)

    def _apply_mapping(self, title: str, year: Optional[int]):
        mappings = self.config.title_mappings or {}
        target = None
        if year is not None and f"{title} ({year})" in mappings:
            target = mappings[f"{title} ({year})"]
        elif title in mappings:
            target = mappings[title]
        if target is None:
            return title, year, False
        m = _MAPPING_YEAR.match(target)
        if m:
            return m.group(1), int(m.group(2)), True
        return target, year, True

    @staticmethod
    def _year_ok(row, year) -> bool:
        return year is None or (row["year"] is not None and abs(row["year"] - year) <= YEAR_WINDOW)

    def _match_in_index(self, idx: _LibraryIndex, norm: str, year, tmdb_id):
        """Return (row, method) or (None, reason)."""
        guid_missed = False
        if tmdb_id and idx.has_tmdb:
            row = idx.by_tmdb.get(str(tmdb_id))
            if row:
                return row, "guid"
            guid_missed = True
        suffix = "(guid-miss)" if guid_missed else ""

        cands = [r for r in idx.rows if norm in r["names"] and self._year_ok(r, year)]
        if cands:
            dist = lambda r: abs((r["year"] or 0) - year) if year is not None else 0
            best = min(dist(r) for r in cands)
            best_rows = [r for r in cands if dist(r) == best]
            if len(best_rows) > 1:
                return None, "ambiguous:" + "; ".join(f"'{r['title']}' ({r['year']})" for r in best_rows)
            row = best_rows[0]
            if year is None or row["year"] == year:
                return row, "title" + suffix
            return row, f"title-year{row['year'] - year:+d}" + suffix

        matcher = SequenceMatcher()
        matcher.set_seq2(norm)
        numbers = title_numbers(norm)
        scored = []
        for r in idx.rows:
            if not self._year_ok(r, year):
                continue
            best = 0.0
            for n in r["names"]:
                if title_numbers(n) != numbers:
                    continue  # different sequel/part number: never a fuzzy match
                matcher.set_seq1(n)
                if matcher.real_quick_ratio() >= FUZZY_CUTOFF and matcher.quick_ratio() >= FUZZY_CUTOFF:
                    best = max(best, matcher.ratio())
            if best >= FUZZY_CUTOFF:
                scored.append((best, r))
        if scored:
            top = max(s for s, _ in scored)
            top_rows = [r for s, r in scored if s == top]
            if len(top_rows) > 1:
                return None, "ambiguous:" + "; ".join(f"'{r['title']}' ({r['year']})" for r in top_rows)
            row = top_rows[0]
            yr = "" if year is None or row["year"] == year else f"-year{row['year'] - year:+d}"
            return row, f"fuzzy{yr}({top:.3f})" + suffix
        return None, "miss"

    def _note(self, category: str, text: str):
        with self._cache_lock:
            self.match_notes.append((category, text))

    def find_in_library(self, libraries: List, title: str, year: Optional[int] = None,
                        tmdb_id: Optional[str] = None) -> Optional[List]:
        """Find an item by TMDb id / title / year in each of the given libraries.

        Args:
            libraries: List of library objects to search.
            title: Title from the poster set.
            year: Optional year from the poster set.
            tmdb_id: Optional TMDb id from the poster set (MediUX).

        Returns:
            List of found items (at most one per library) or None.
        """
        cache_key = (tuple(lib.title for lib in libraries), title, year, str(tmdb_id) if tmdb_id else None)
        with self._cache_lock:
            if cache_key in self._match_cache:
                return self._match_cache[cache_key]

        mapped, myear, used_mapping = self._apply_mapping(title, year)
        norm = normalize_title(mapped)
        items, parts, methods = [], [], []
        for lib in libraries:
            try:
                idx = self._get_index(lib)
            except Exception as e:
                self.logger.error(f"Could not read library '{lib.title}': {e}")
                continue
            row, method = self._match_in_index(idx, norm, myear, tmdb_id)
            if row:
                items.append(row["item"])
                methods.append(method)
                parts.append(f"{lib.title}: '{row['title']}' ({row['year']}) [{row['item'].ratingKey}] via {method}")
            elif method.startswith("ambiguous"):
                parts.append(f"{lib.title}: {method}")
                self._note("AMBIGUOUS (skipped)", f"'{title}' ({year}) in {lib.title}: {method[10:]}")

        label = f"'{title}' ({year})" + (f" tmdb={tmdb_id}" if tmdb_id else "") + \
                (f" mapped to '{mapped}' ({myear})" if used_mapping else "")
        if items:
            self.logger.debug(f"MATCH {label} -> " + " | ".join(parts))
            for m, p in zip(methods, parts):
                if m != "guid" and m != "title":
                    category = ("YEAR +-1" if m.startswith("title-year") else
                                "FUZZY" if m.startswith("fuzzy") else "TITLE AFTER GUID MISS")
                    self._note(category, f"{label} -> {p}")
            if len(items) > 1:
                self._note("MATCHED IN SEVERAL LIBRARIES", f"{label} -> " + " | ".join(parts))
            with self._cache_lock:
                m = methods[0]
                self.match_stats["guid" if m == "guid" else
                                 "title year+-1" if m.startswith("title-year") else
                                 "fuzzy" if m.startswith("fuzzy") else "title"] += 1
        else:
            self.logger.debug(f"MISS  {label}" + (f" ({'; '.join(parts)})" if parts else ""))
            with self._cache_lock:
                self.match_stats["miss"] += 1
            # Same title in another year? That is the case the old any-year fallback "fixed"
            # (usually wrongly). List it so a real one can be pinned with a title mapping.
            for lib in libraries:
                idx = self._index.get(lib.title)
                if not idx:
                    continue
                others = [r for r in idx.rows if norm in r["names"]]
                if others:
                    found = ", ".join(f"'{r['title']}' ({r['year']})" for r in others[:3])
                    self._note("SAME TITLE, OTHER YEAR (not matched)",
                               f"{label} -> {lib.title} has {found}. If it is the same title, add a "
                               f"title mapping \"{title} ({year})\": \"{others[0]['title']} ({others[0]['year']})\"")

        result = items or None
        with self._cache_lock:
            self._match_cache[cache_key] = result
        return result
    
    def find_collection(self, libraries: List, title: str) -> Optional[List]:
        """Find collection in library by title.
        
        Args:
            libraries: List of library objects to search.
            title: Collection title to search for.
            
        Returns:
            List of found collections or None.
        """
        collections = []
        
        # Try different title variations
        search_titles = [title]
        
        # If title ends with " Collection", also try without it
        if title.endswith(" Collection"):
            search_titles.append(title[:-11].strip())
        # If title doesn't end with " Collection", also try adding it
        else:
            search_titles.append(f"{title} Collection")
        
        for lib in libraries:
            try:
                movie_collections = lib.collections()
                for plex_collection in movie_collections:
                    # Check exact matches first
                    if plex_collection.title in search_titles:
                        collections.append(plex_collection)
                        continue
                    
                    # Try case-insensitive match
                    for search_title in search_titles:
                        if plex_collection.title.lower() == search_title.lower():
                            collections.append(plex_collection)
                            break
            except:
                pass
        
        if collections:
            return collections
        
        # No match: note it in the debug log only (no console print, no extra Plex query)
        self.logger.debug(f"Collection not in Plex: '{title}'")
        
        return None
    
    def _handle_error(self, message: str, gui_mode: bool):
        """Handle errors consistently.
        
        Args:
            message: Error message.
            gui_mode: Whether in GUI mode.
        """
        if gui_mode:
            # In GUI mode, we'll need to handle this with a callback
            # For now, just print
            print(message)
        else:
            print(message)
    
    def get_items_by_label(self, label: str) -> List:
        """Get all items with a specific label.
        
        Args:
            label: Label to search for.
            
        Returns:
            List of items with the specified label.
        """
        items = []
        
        # Search in all configured libraries
        all_libraries = self.tv_libraries + self.movie_libraries
        
        for library in all_libraries:
            try:
                # Search for items with the label
                labeled_items = library.search(label=label)
                items.extend(labeled_items)
            except Exception as e:
                print(f"Error searching library {library.title}: {str(e)}")
        
        return items
    
    def remove_label_from_items(self, items: List, label: str) -> int:
        """Remove a label from a list of items.
        
        Note: Only shows have labels, not their seasons/episodes.
        
        Args:
            items: List of Plex items.
            label: Label to remove.
            
        Returns:
            Number of items successfully processed.
        """
        count = 0
        for item in items:
            try:
                item.removeLabel(label)
                count += 1
            except Exception as e:
                # Silently continue if label doesn't exist
                pass
        
        return count
    
    def delete_posters_from_items(self, items: List) -> int:
        """Reset items to use their default posters.
        
        Note: This does not delete uploaded poster files from Plex's database,
        it only selects the default poster from metadata agents.
        Use a tool like ImageMaid to clean up orphaned uploaded files.
        
        Args:
            items: List of Plex items.
            
        Returns:
            Number of items successfully processed.
        """
        from .upload_state import UploadState
        state = UploadState()
        count = 0
        for item in items:
            # If this is a show, also reset all its labeled seasons and episodes
            if item.type == 'show':
                count += self._reset_show_and_children(item)
            else:
                count += self._reset_single_item(item)
            # The next bulk run must upload this item's images again
            state.forget_item(item.ratingKey)

        return count
    
    def _reset_show_and_children(self, show) -> int:
        """Reset a show and all its seasons/episodes.
        
        Args:
            show: TV show item.
            
        Returns:
            Number of items successfully processed.
        """
        count = 0
        
        # Reset the show poster itself
        count += self._reset_single_item(show)
        
        # Reset ALL seasons and episodes (they don't have labels, only the show does)
        try:
            for season in show.seasons():
                # Reset season poster
                count += self._reset_single_item(season)
                
                # Reset all episodes in this season
                try:
                    for episode in season.episodes():
                        count += self._reset_single_item(episode)
                except Exception as e:
                    print(f"⚠ Could not process episodes in season {season.index}: {str(e)}")
        except Exception as e:
            print(f"✗ Error processing seasons for {show.title}: {str(e)}")
        
        return count
    
    def _reset_single_item(self, item) -> int:
        """Reset a single item's poster and background art to default.
        
        Args:
            item: Plex item to reset.
            
        Returns:
            1 if successful, 0 if failed.
        """
        try:
            # Unlock the poster/art so we can modify it
            try:
                item.edit(**{'poster.locked': 0, 'art.locked': 0})
            except:
                pass  # If locking not supported, continue anyway
            
            # Reset poster
            all_posters = item.posters()
            
            if all_posters:
                # Find the first non-uploaded poster (from agents/providers)
                default_poster = None
                
                for poster in all_posters:
                    if poster.provider != 'upload':
                        default_poster = poster
                        break
                
                # Set the default poster as active
                if default_poster:
                    try:
                        item.setPoster(default_poster)
                        item_desc = f"{item.title}"
                        if item.type == 'episode':
                            item_desc = f"episode {item.title}"
                        print(f"✓ Reset to default poster: {item_desc}")
                    except Exception as e:
                        print(f"✗ Could not set default poster for {item.title}: {str(e)}")
                else:
                    print(f"⚠ No default poster found for: {item.title} (only uploaded posters exist)")
            else:
                print(f"ℹ No posters found for: {item.title}")
            
            # Reset background art (for shows, movies, etc.)
            # Episodes don't typically have background art
            if item.type in ['show', 'movie', 'season']:
                try:
                    all_arts = item.arts()
                    
                    if all_arts:
                        # Find the first non-uploaded art (from agents/providers)
                        default_art = None
                        
                        for art in all_arts:
                            if art.provider != 'upload':
                                default_art = art
                                break
                        
                        # Set the default art as active
                        if default_art:
                            try:
                                item.setArt(default_art)
                                print(f"✓ Reset to default background: {item.title}")
                            except Exception as e:
                                print(f"✗ Could not set default background for {item.title}: {str(e)}")
                        else:
                            print(f"⚠ No default background found for: {item.title} (only uploaded backgrounds exist)")
                except Exception as e:
                    # Don't fail the whole operation if background reset fails
                    print(f"ℹ Could not reset background for {item.title}: {str(e)}")
            
            return 1
        except Exception as e:
            print(f"✗ Error processing {item.title}: {str(e)}")
            return 0