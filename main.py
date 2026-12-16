"""Main entry point for Plex Poster Set Helper."""

import sys
import atexit
import subprocess

from src.ui.gui import PlexPosterGUI
from src.ui.cli import PlexPosterCLI


# Interactive CLI mode flag
INTERACTIVE_CLI = True  # Set to False when building executable for GUI default


def check_playwright_browsers():
    """Check if Playwright browsers are installed."""
    try:
        # Try to check if chromium is installed
        result = subprocess.run(
            [sys.executable, "-m", "playwright", "install", "--dry-run", "chromium"],
            capture_output=True,
            text=True,
            timeout=5
        )
        return True
    except Exception:
        return False


def prompt_playwright_install():
    """Prompt user to install Playwright browsers."""
    print("\n" + "="*60)
    print("⚠ WARNING: Playwright browser not detected!")
    print("="*60)
    print("\nThe scraping functionality requires Playwright's Chromium browser.")
    print("\nTo install it, run:")
    print("  python -m playwright install chromium")
    print("\nOr use the automated setup script:")
    print("  python setup.py")
    print("\n" + "="*60)
    
    response = input("\nWould you like to install it now? (y/n): ").strip().lower()
    if response in ['y', 'yes']:
        print("\nInstalling Playwright Chromium browser...")
        try:
            subprocess.check_call([sys.executable, "-m", "playwright", "install", "chromium"])
            print("✓ Installation complete!\n")
            return True
        except subprocess.CalledProcessError as e:
            print(f"✗ Installation failed: {e}")
            print("Please try running manually: python -m playwright install chromium\n")
            return False
    else:
        print("\nNote: Scraping will not work until Playwright is properly installed.\n")
        return False


def cleanup():
    """Cleanup function called on exit."""
    print("Exiting application. Cleanup complete.")


def main():
    """Main application entry point."""
    # Emoji/non-ASCII titles must not crash output when stdout is redirected
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding='utf-8', errors='replace')
        except Exception:
            pass

    # Register cleanup function
    atexit.register(cleanup)
    
    # Check for Playwright browsers (skip for built executables)
    if not getattr(sys, 'frozen', False):
        if not check_playwright_browsers():
            unattended = (len(sys.argv) > 1 and sys.argv[1].lower() == 'bulk') or not sys.stdin.isatty()
            if unattended:
                # Never wait for keyboard input in a scheduled/bulk run (it would hang the task)
                print("⚠ Playwright check did not confirm Chromium; continuing. "
                      "If scraping fails, run: python -m playwright install chromium")
            else:
                prompt_playwright_install()
    
    # Check for command-line arguments
    if len(sys.argv) > 1:
        command = sys.argv[1].lower()
        
        if command == 'gui':
            # Launch GUI
            app = PlexPosterGUI()
            app.run()
        
        elif command == 'cli':
            # Launch interactive CLI
            cli = PlexPosterCLI()
            cli.run()
        
        elif command == 'bulk':
            # Process bulk import file:
            #   python main.py bulk [file] [--dry-run] [--force] [--limit N]
            args = sys.argv[2:]
            dry_run = '--dry-run' in args
            force = '--force' in args
            limit = 0
            if '--limit' in args:
                try:
                    limit = int(args[args.index('--limit') + 1])
                except (IndexError, ValueError):
                    print("--limit needs a number")
                    sys.exit(1)
            positional = [a for i, a in enumerate(args)
                          if not a.startswith('--') and not (i > 0 and args[i - 1] == '--limit')]

            cli = PlexPosterCLI()
            cli.dry_run, cli.force = dry_run, force
            log_path = cli.logger.start_run_log("dryrun" if dry_run else "run")
            cli.logger.info(f"Bulk run started: {' '.join(sys.argv[1:])} (log: {log_path})")
            if not sys.stdin.isatty() and '--no-delay' not in args:
                # Scheduled run: MediUX asks clients to spread scheduled syncs (not all on the hour)
                import random, time
                delay = random.randint(0, 180)
                cli.logger.info(f"Scheduled run: waiting {delay} s before starting")
                time.sleep(delay)

            if positional:
                file_path = positional[0]
            else:
                # Use first bulk file from config or default
                file_path = cli.config.bulk_files[0] if cli.config.bulk_files else "bulk_import.txt"

            try:
                cli.process_bulk_file(file_path, limit=limit)
            except Exception as e:
                cli.logger.exception(f"Bulk run failed: {e}")
                sys.exit(1)
        
        elif command.startswith('http'):
            # Process single URL
            cli = PlexPosterCLI()
            cli.process_url(command)
        
        else:
            print("Usage:")
            print("  python main.py gui              - Launch GUI")
            print("  python main.py cli              - Launch interactive CLI")
            print("  python main.py bulk [file] [--dry-run] [--force] [--limit N]")
            print("                                  - Process bulk import file")
            print("  python main.py <url>            - Process single URL")
            sys.exit(1)
    
    else:
        # No arguments provided
        if INTERACTIVE_CLI:
            # Launch interactive CLI
            cli = PlexPosterCLI()
            cli.run()
        else:
            # Launch GUI by default (for built executable)
            app = PlexPosterGUI()
            app.run()


if __name__ == "__main__":
    main()
