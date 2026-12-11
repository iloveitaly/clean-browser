import contextlib
import datetime
import io
import os
import plistlib
import re
import subprocess
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import chrome_bookmarks
import click
from AppKit import NSRunningApplication  # type: ignore
from Foundation import NSDate, NSRunLoop  # type: ignore
from ScriptingBridge import SBApplication  # type: ignore
from todoist_api_python.api import TodoistAPI

import clean_workspace.patch as _  # noqa: F401
from clean_workspace.internet import (
    DEFAULT_WAIT_TIMEOUT,
    wait_for_internet_connection,
)

from .utils import (
    _extract_urls_from_markdown,
    _get_labels,
    _get_project,
    _todoist_api_key,
    only_one,
)
from .version import __version__ as __version__


def export_to_todoist(task_description, description, todoist_project, todoist_label):
    key = _todoist_api_key()
    assert key is not None
    api = TodoistAPI(key)

    project = _get_project(api, todoist_project)
    labels = _get_labels(api, todoist_label)

    date_str = datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%d")
    task_content = f"{date_str}: {description}" if description else date_str

    # https://developer.todoist.com/rest/v2#create-a-new-task
    api.add_task(
        content=task_content,
        description=task_description,
        # date is serialized in the task description, no need for a due date
        due_string="no date",
        # confusing, but labels are strings not IDs
        labels=labels,
        project_id=project.id if project else None,
    )

    print("todoist task created")


APP_BUNDLE_IDS = {
    "Safari": "com.apple.Safari",
    "Google Chrome": "com.google.Chrome",
}
# SBApplication.setTimeout_ takes AppleEvent ticks (1/60s); 600 ticks = 10s
SB_TIMEOUT_TICKS = 10 * 60
# Wait briefly after termination so macOS LaunchServices finishes deregistering
# the dead process (opening too early can fail with error -600).
LAUNCHSERVICES_SETTLE_DELAY = 1.5
REOPEN_MAX_ATTEMPTS = 3
REOPEN_RETRY_DELAY = 1.5
SAFARI_BOOKMARKS_PATH = Path.home() / "Library" / "Safari" / "Bookmarks.plist"


def _collect_sb_browser_urls(
    browser_name: str, bundle_id: str
) -> list[tuple[str | None, str]]:
    urls: list[tuple[str | None, str]] = []
    try:
        app = SBApplication.applicationWithBundleIdentifier_(bundle_id)
        if not app or not app.isRunning():
            return urls
        if hasattr(app, "setTimeout_"):
            app.setTimeout_(SB_TIMEOUT_TICKS)
        for window in app.windows() or []:
            for tab in window.tabs() or []:
                urls.append((tab.URL(), tab.name() or ""))
    except Exception as e:  # noqa: BLE001
        print(f"Warning: failed to read tabs from {browser_name}: {e}")
    return urls


def get_browser_urls() -> list[tuple[str | None, str]]:
    browser_urls = _collect_sb_browser_urls(
        "Google Chrome", APP_BUNDLE_IDS["Google Chrome"]
    )
    # it doesn't look possible to close out the tabs with SBApplication :/
    # instead we just close out the whole application below
    browser_urls.extend(_collect_sb_browser_urls("Safari", APP_BUNDLE_IDS["Safari"]))
    return browser_urls


def _extract_safari_bookmark_urls(nodes: list[Any]) -> list[str]:
    urls: list[str] = []
    for node in nodes:
        if not isinstance(node, dict):
            continue
        url = node.get("URLString")
        if isinstance(url, str) and url:
            urls.append(url)
        children = node.get("Children")
        if isinstance(children, list):
            urls.extend(_extract_safari_bookmark_urls(children))
    return urls


def get_bookmarks_urls(safari_bookmarks_path: Path | None = None) -> list[str]:
    raw_bookmark_urls = [
        bookmark.url for bookmark in chrome_bookmarks.urls if bookmark.url
    ]

    # read all safari bookmarks, don't include these in the printout
    plist_path = safari_bookmarks_path or SAFARI_BOOKMARKS_PATH
    bookmarks_plist: Any = None
    try:
        with open(plist_path, "rb") as f:
            bookmarks_plist = plistlib.load(f)
    except FileNotFoundError:
        bookmarks_plist = None
    except (PermissionError, plistlib.InvalidFileException, OSError) as e:
        print(f"Warning: failed to read Safari bookmarks from {plist_path}: {e}")
        bookmarks_plist = None

    if isinstance(bookmarks_plist, dict):
        """
        In [31]: [bookmark["Title"] for bookmark in bookmarks["Children"]]
        Out[31]: ['History', 'BookmarksBar', 'BookmarksMenu', 'com.apple.ReadingList']
        """
        bookmarks_bar = next(
            (
                child
                for child in bookmarks_plist.get("Children", [])
                if isinstance(child, dict) and child.get("Title") == "BookmarksBar"
            ),
            None,
        )
        if bookmarks_bar and isinstance(bookmarks_bar.get("Children"), list):
            raw_bookmark_urls.extend(
                _extract_safari_bookmark_urls(bookmarks_bar["Children"])
            )

    return [bookmark.split("#")[0] for bookmark in raw_bookmark_urls if bookmark]


def _wait_until_stopped(bundle_id: str, timeout: float) -> list[Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        NSRunLoop.currentRunLoop().runUntilDate_(
            NSDate.dateWithTimeIntervalSinceNow_(0.1)
        )
        running = NSRunningApplication.runningApplicationsWithBundleIdentifier_(
            bundle_id
        )
        if not running or all(app.isTerminated() for app in running):
            return []
    return [
        app
        for app in (
            NSRunningApplication.runningApplicationsWithBundleIdentifier_(bundle_id)
            or []
        )
        if not app.isTerminated()
    ]


def _reopen_application(
    app_name: str,
    *,
    settle_delay: float = LAUNCHSERVICES_SETTLE_DELAY,
    max_attempts: int = REOPEN_MAX_ATTEMPTS,
    retry_delay: float = REOPEN_RETRY_DELAY,
) -> bool:
    if settle_delay > 0:
        time.sleep(settle_delay)

    returncode = 0
    for attempt in range(1, max_attempts + 1):
        result = subprocess.run(["open", "-g", "-a", app_name], check=False)
        returncode = getattr(result, "returncode", 0)
        if returncode == 0:
            return True
        if attempt < max_attempts and retry_delay > 0:
            time.sleep(retry_delay)

    print(
        f"Warning: failed to reopen {app_name} after {max_attempts} attempts (exit code {returncode})",
        flush=True,
    )
    return False


def restart_application(
    app_name: str, bundle_id: str | None = None, timeout: float = 10.0
) -> None:
    bundle_id = bundle_id or APP_BUNDLE_IDS.get(app_name)
    if not bundle_id:
        subprocess.run(
            [
                "osascript",
                "-e",
                f'with timeout of {max(1, int(timeout))} seconds\ntell application "{app_name}" to quit\nend timeout',
            ],
            check=False,
        )
        _reopen_application(app_name)
        return

    apps = [
        app
        for app in (
            NSRunningApplication.runningApplicationsWithBundleIdentifier_(bundle_id)
            or []
        )
        if not app.isTerminated()
    ]
    if not apps:
        return

    for app in apps:
        app.terminate()

    survivors = _wait_until_stopped(bundle_id, timeout)
    for app in survivors:
        print(
            f"{app_name} (PID {app.processIdentifier()}) did not quit cleanly; force-terminating",
            flush=True,
        )
        app.forceTerminate()

    if survivors:
        _wait_until_stopped(bundle_id, 2.0)

    _reopen_application(app_name)


def quit_browsers():
    restart_application("Safari", timeout=10.0)
    restart_application("Google Chrome", timeout=10.0)


# the syntax we use is starting and ending with `/`, like sed
def _is_regex_entry(entry: str):
    return entry.startswith("/") and entry.endswith("/")


# assume `regex_blacklist` contains the raw regex strings (starting & ending with /)
def _in_regex_blacklist(regex_blacklist, url):
    for regex in regex_blacklist:
        if re.search(regex[1:-1], url):
            return True

    return False


def _is_http_url(url: str | None) -> bool:
    if not url:
        return False
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    return (
        parsed.scheme in ("http", "https")
        and bool(parsed.netloc)
        and bool(parsed.hostname)
    )


def _extract_host(url: str) -> str:
    try:
        return urlsplit(url).hostname or ""
    except ValueError:
        return ""


def _get_existing_web_archive_links(todoist_project, todoist_label) -> set[str]:
    # TODO should probably refactor to DRY this up
    key = _todoist_api_key()
    assert key is not None
    api = TodoistAPI(key)

    project = _get_project(api, todoist_project)
    labels = _get_labels(api, todoist_label)

    # filter by label + project to find all of the existing links and construct an 'already archived' link DB
    filter = f"#{project.name}"
    if labels:
        filter += f" & @{only_one(labels)}"

    all_web_archive_tasks = [
        item for page in api.filter_tasks(query=filter) for item in page
    ]
    archived_links: set[str] = set()
    for task in all_web_archive_tasks:
        for field in (task.description, task.content):
            if field:
                archived_links.update(
                    url.split("#")[0] for url in _extract_urls_from_markdown(field)
                )

    return archived_links


def clean_workspace(
    tab_description,
    blacklist_domains_file_path,
    blacklist_urls_file_path,
    todoist_project,
    todoist_label,
):
    raw_browser_urls = get_browser_urls()

    # filter out blank/non-http URLs, strip anchors, deduplicate, and sort by host
    browser_urls: list[tuple[str, str]] = [
        (url.split("#")[0], name or "")
        for url, name in raw_browser_urls
        if url is not None and _is_http_url(url)
    ]
    browser_urls = list(dict.fromkeys(browser_urls))
    browser_urls.sort(key=lambda x: _extract_host(x[0]))

    # user configurable blacklist for urls you don't want to archive
    with open(blacklist_urls_file_path) as f:
        raw_url_blacklist = f.read().splitlines()

    # split url_blacklist into regex_blacklist and url_blacklist
    # we could use `itertools.partion` here to do this more efficiently, but it's not worth the extra complexity
    url_regex_blacklist = [
        entry for entry in raw_url_blacklist if _is_regex_entry(entry)
    ]
    url_blacklist = {entry for entry in raw_url_blacklist if not _is_regex_entry(entry)}

    with open(blacklist_domains_file_path) as f:
        raw_domain_blacklist = f.read().splitlines()

    domain_regex_blacklist = [
        domain for domain in raw_domain_blacklist if _is_regex_entry(domain)
    ]

    # filter out all regex entries, normalize to lowercase, and include `www.` variants
    base_domain_blacklist = [
        domain.lower() for domain in raw_domain_blacklist if not _is_regex_entry(domain)
    ]
    domain_blacklist = {
        *base_domain_blacklist,
        *(f"www.{domain}" for domain in base_domain_blacklist),
    }

    bookmark_urls = set(get_bookmarks_urls())

    # TODO output skipped domains if verbose flag is set

    browser_urls = [
        x for x in browser_urls if _extract_host(x[0]) not in domain_blacklist
    ]

    browser_urls = [
        x
        for x in browser_urls
        if not _in_regex_blacklist(domain_regex_blacklist, _extract_host(x[0]))
    ]

    browser_urls = [x for x in browser_urls if x[0] not in url_blacklist]

    # regex url blacklist is separate from the url blacklist
    browser_urls = [
        x for x in browser_urls if not _in_regex_blacklist(url_regex_blacklist, x[0])
    ]

    # if the url is in the bookmark list of chrome or safari, skip it
    browser_urls = [x for x in browser_urls if x[0] not in bookmark_urls]

    existing_archived_links = _get_existing_web_archive_links(
        todoist_project, todoist_label
    )

    # filter out all urls that have already been archived
    browser_urls = [x for x in browser_urls if x[0] not in existing_archived_links]

    if not browser_urls:
        print("no urls to add, exiting", flush=True)
        # still could be urls we don't care about and over time this could junk up browser processes in my experience
        quit_browsers()
        sys.exit()

    # We use a try/except block here because the AI summarization is an optional feature.
    # If the user installed the package without the `[ai]` extra (e.g., `uv tool install clean-workspace`),
    # `pydantic-ai` won't be available. We catch the ImportError to gracefully skip summarization
    # and continue archiving the tabs to Todoist without crashing the tool.
    try:
        from clean_workspace.ai import summarize_links

        if not tab_description and (summary := summarize_links(browser_urls)):
            tab_description = summary
            print(summary)
    except ImportError:
        pass

    task_description = _generate_todoist_content(browser_urls)
    print(task_description)

    export_to_todoist(
        task_description,
        tab_description,
        todoist_project,
        todoist_label,
    )

    # since we've archived all content we can now close out Safari & Chrome
    quit_browsers()


# join url and name with "-" and print to stdout, use markdown list format for each entry
def _generate_todoist_content(
    browser_urls: Sequence[tuple[str, str | None]],
) -> str:
    todoist_content = ""
    for url, name in browser_urls:
        entry = f"{url} - {name}" if name else url
        todoist_content += f"* {entry}\n"

    return todoist_content


@click.command()
@click.option("--blacklist-domains", type=click.Path(), default=None)
@click.option("--blacklist-urls", type=click.Path(), default=None)
@click.option("--tab-description", default="", help="Description for tab")
@click.option(
    "--todoist-label",
    default="web-archive",
    show_default=True,
    help="label in todoist for all created tasks",
)
@click.option(
    "--todoist-project",
    default="Web Archive",
    show_default=True,
    help="project in todoist for all created tasks",
)
@click.option(
    "--wait-timeout",
    type=float,
    default=DEFAULT_WAIT_TIMEOUT,
    envvar="CLEAN_WORKSPACE_WAIT_TIMEOUT",
    show_default=True,
    help="Maximum seconds to wait for an internet connection",
)
def main(
    tab_description,
    blacklist_domains,
    blacklist_urls,
    todoist_label,
    todoist_project,
    wait_timeout,
):
    if isinstance(sys.stdout, io.TextIOWrapper):
        with contextlib.suppress(ValueError, io.UnsupportedOperation):
            sys.stdout.reconfigure(line_buffering=True)

    wait_for_internet_connection(wait_timeout)

    if not _todoist_api_key():
        print("todoist api key not found in environment")
        return

    home_dir = os.path.expanduser("~")
    local_dir = Path(__file__).parent

    if blacklist_domains is None:
        default_domains_path = os.path.join(
            home_dir, ".config", "clean-workspace", "blacklist_domains.txt"
        )
        blacklist_domains = (
            default_domains_path
            if os.path.exists(default_domains_path)
            else str(local_dir / "blacklist_domains.txt")
        )

    if blacklist_urls is None:
        default_urls_path = os.path.join(
            home_dir, ".config", "clean-workspace", "blacklist_urls.txt"
        )

        blacklist_urls = (
            default_urls_path
            if os.path.exists(default_urls_path)
            else str(local_dir / "blacklist_urls.txt")
        )

    clean_workspace(
        tab_description,
        blacklist_domains,
        blacklist_urls,
        todoist_project,
        todoist_label,
    )
