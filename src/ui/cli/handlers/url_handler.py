from typing import List, Tuple
from concurrent.futures import ThreadPoolExecutor, as_completed
from .base_handler import BaseHandler
from ....utils.helpers import get_exe_dir
from ....utils.text_utils import is_comment
import os
import shutil
import time
from urllib.parse import urlparse

class URLHandler(BaseHandler):
    """Handler for URL processing operations."""
    
    def handle_single_url(self):
        """Handle single URL input."""
        url = input("Enter the URL: ").strip()
        if url:
            self.process_url(url)
        else:
            print("No URL provided.")
            
    def handle_bulk_import(self):
        """Handle bulk import from file."""
        # Show available bulk files
        if self.config.bulk_files and len(self.config.bulk_files) > 1:
            print("\nAvailable bulk import files:")
            for i, filename in enumerate(self.config.bulk_files, 1):
                print(f"  {i}. {filename}")
            print(f"  {len(self.config.bulk_files) + 1}. Enter custom path")
            
            choice = input(f"\nSelect a file (1-{len(self.config.bulk_files) + 1}) or press [Enter] for default: ").strip()
            
            if not choice:
                file_path = self.config.bulk_files[0]
            elif choice.isdigit():
                idx = int(choice) - 1
                if 0 <= idx < len(self.config.bulk_files):
                    file_path = self.config.bulk_files[idx]
                elif idx == len(self.config.bulk_files):
                    file_path = input("Enter custom file path: ").strip()
                else:
                    print("Invalid selection.")
                    return
            else:
                file_path = choice
        else:
            file_path = input(f"Enter the path to the bulk import file, or press [Enter] to use '{self.config.bulk_files[0] if self.config.bulk_files else 'bulk_import.txt'}': ").strip()
            if not file_path:
                file_path = self.config.bulk_files[0] if self.config.bulk_files else "bulk_import.txt"
        
        self.process_bulk_file(file_path)
    
    def process_url(self, url: str):
        """Process a single URL.
        
        Args:
            url: URL to process.
        """
        self.app._setup_services()
        
        if not self._check_libraries():
            return
        
        try:
            self.logger.info(f"Processing URL: {url}")
            print(f"\nScraping: {url}")
            movie_posters, show_posters, collection_posters = self.scraper_factory.scrape_url(url)
            
            self.logger.debug(f"Scraped {len(collection_posters)} collections, {len(movie_posters)} movies, {len(show_posters)} shows")
            print(f"Found {len(collection_posters)} collection posters, {len(movie_posters)} movie posters, {len(show_posters)} show posters.")
            
            # Process all posters
            all_posters = collection_posters + movie_posters + show_posters
            self.upload_service.process_posters(all_posters)
            for line in self.upload_service.summary_lines():
                self.logger.info(line)

            self.logger.info(f"Successfully completed processing: {url}")
            print(f"\nCompleted processing: {url}")
        
        except Exception as e:
            self.logger.exception(f"Error processing URL {url}: {str(e)}")
            print(f"Error processing URL: {str(e)}")
            
    def process_bulk_file(self, file_path: str, concurrent: bool = True, limit: int = 0):
        """Process bulk import file in two phases.

        Phase 1 scrapes every URL (concurrently, max_workers). Phase 2 matches
        and uploads everything in one pass: each Plex target gets the image from
        the LAST line of the file that covers it, unchanged images are skipped,
        and all Plex writes go through one paced gate.

        Args:
            file_path: Path to bulk import file.
            concurrent: Whether to scrape concurrently (default True).
            limit: Only process the first N URLs (0 = all).
        """
        # Convert relative path to absolute for cross-platform compatibility
        if not os.path.isabs(file_path):
            file_path = os.path.join(get_exe_dir(), file_path)
        
        self.app._setup_services()
        
        if not self._check_libraries():
            return
        
        try:
            with open(file_path, 'r', encoding='utf-8-sig') as file:
                urls = file.readlines()
            
            valid_urls = []
            for url in urls:
                url = url.strip()
                if not is_comment(url):
                    valid_urls.append(url)
            
            if not valid_urls:
                self.logger.warning("No valid URLs found in file.")
                return
            if limit:
                valid_urls = valid_urls[:limit]

            total_urls = len(valid_urls)
            max_workers = getattr(self.config, 'max_workers', 3)

            self.logger.info(f"Processing {total_urls} URLs from {file_path}")

            # Phase 1: scrape
            started = time.monotonic()
            results = {}
            if concurrent and total_urls > 1:
                self.logger.info(f"Phase 1: scraping with {max_workers} concurrent workers")
                with ThreadPoolExecutor(max_workers=max_workers) as executor:
                    futures = {executor.submit(self._scrape_one, i, url): (i, url)
                               for i, url in enumerate(valid_urls, 1)}
                    for done, future in enumerate(as_completed(futures), 1):
                        i, url = futures[future]
                        results[i] = future.result()
                        self._log_scrape(done, total_urls, url, results[i])
            else:
                self.logger.info("Phase 1: scraping sequentially")
                for i, url in enumerate(valid_urls, 1):
                    results[i] = self._scrape_one(i, url)
                    self._log_scrape(i, total_urls, url, results[i])
            scrape_seconds = time.monotonic() - started

            # Phase 2: match + upload, in file order (later lines win)
            all_posters = [p for i in sorted(results) for p in results[i][0]]
            self.logger.info(f"Phase 1 done in {scrape_seconds / 60:.1f} min: {len(all_posters)} posters. "
                             f"Phase 2: matching and uploading")
            self.upload_service.process_posters(all_posters)

            failed = [valid_urls[i - 1] for i in sorted(results) if results[i][1]]
            empty = [valid_urls[i - 1] for i in sorted(results) if not results[i][1] and not results[i][0]]
            self.logger.info("=" * 60)
            self.logger.info(f"Bulk import completed in {(time.monotonic() - started) / 60:.1f} min "
                             f"(scraping {scrape_seconds / 60:.1f} min)")
            self.logger.info(f"URLs: {total_urls}, failed to scrape: {len(failed)}, gave 0 posters: {len(empty)}")
            for url in failed:
                self.logger.info(f"  failed: {url}")
            for url in empty:
                self.logger.warning(f"  0 posters: {url}")
            # Every URL of one site returning nothing means the site changed or blocks the scraper
            for site in sorted({urlparse(u).hostname for u in valid_urls}):
                site_urls = [u for u in valid_urls if urlparse(u).hostname == site]
                if len(site_urls) >= 3 and all(u in empty or u in failed for u in site_urls):
                    self.logger.error(f"All {len(site_urls)} {site} URLs gave no posters: the site may have "
                                      f"changed or be blocking the scraper. Check one URL by hand.")
            for line in self.upload_service.summary_lines():
                self.logger.info(line)
            self._write_report()

        except FileNotFoundError:
            self.logger.error(f"File not found: {file_path}")

    def _scrape_one(self, order: int, url: str):
        """Scrape one URL. Returns (posters, error or None)."""
        try:
            movie_posters, show_posters, collection_posters = self.scraper_factory.scrape_url(
                url, should_process_item=self.should_process_item)
            posters = collection_posters + movie_posters + show_posters
            for p in posters:
                p.order = order
            return posters, None
        except Exception as e:
            self.logger.exception(f"Error scraping {url}: {e}")
            return [], str(e)

    def _log_scrape(self, done: int, total: int, url: str, result):
        posters, error = result
        if error:
            self.logger.error(f"✗ [{done}/{total}] {url}: {error}")
        elif not posters:
            self.logger.warning(f"⚠ [{done}/{total}] {url}: 0 posters")
        else:
            self.logger.info(f"✓ [{done}/{total}] {url}: {len(posters)} posters")

    def _write_report(self):
        log_path = self.logger.log_file_path or ""
        base = os.path.splitext(os.path.basename(log_path))[0] if log_path else "run"
        report_dir = os.path.dirname(log_path) if log_path else get_exe_dir()
        report = os.path.join(report_dir, f"{base}-mismatch_report.txt")
        try:
            self.upload_service.write_report(report)
            shutil.copyfile(report, os.path.join(get_exe_dir(), "mismatch_report.txt"))
            self.logger.info(f"Match report: {report}")
        except Exception as e:
            self.logger.error(f"Could not write match report: {e}")

    def should_process_item(self, title, year=None, kind=None, tmdb_id=None, movie_ids=None):
        """Callback function to check if a title is in the library.
        If the title is not found, we can skip the entire MediUX set to save time.

        Args:
            title: Title to check.
            year: Optional year to check.
            kind: "show", "movie" or "collection" when known.
            tmdb_id: TMDb id from the set, when known.
            movie_ids: For a collection: TMDb ids of its movies. The set is worth
                fetching when Plex has at least one of them.
        """
        plex_service = self.app.plex_service
        if kind == "collection":
            if not movie_ids:
                return True
            return any(plex_service.has_tmdb_id(plex_service.movie_libraries, m) for m in movie_ids)
        if kind == "show":
            libraries = plex_service.tv_libraries
        elif kind == "movie":
            libraries = plex_service.movie_libraries
        else:
            libraries = plex_service.movie_libraries + plex_service.tv_libraries

        results = plex_service.find_in_library(libraries, title, year, tmdb_id=tmdb_id)
        return results is not None
