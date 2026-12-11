"""Unit tests for clean_workspace fixes."""

import plistlib
from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

import clean_workspace
from clean_workspace import internet


def _make_fake_running_app(pid: int = 1234, *, terminates_on_terminate: bool = True):
    state = {"terminated": False, "terminate_calls": 0, "force_calls": 0}

    class FakeApp:
        def processIdentifier(self) -> int:
            return pid

        def isTerminated(self) -> bool:
            return state["terminated"]

        def terminate(self) -> bool:
            state["terminate_calls"] += 1
            if terminates_on_terminate:
                state["terminated"] = True
            return True

        def forceTerminate(self) -> bool:
            state["force_calls"] += 1
            state["terminated"] = True
            return True

    return FakeApp(), state


class TestRestartApplication:
    def test_returns_early_when_not_running(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sub_calls: list[list[str]] = []
        monkeypatch.setattr(
            clean_workspace,
            "NSRunningApplication",
            SimpleNamespace(runningApplicationsWithBundleIdentifier_=lambda _bid: []),
        )
        monkeypatch.setattr(
            clean_workspace.subprocess,
            "run",
            lambda cmd, **_kwargs: sub_calls.append(cmd),
        )

        clean_workspace.restart_application("Safari")
        assert sub_calls == []

    def test_clean_termination_uses_background_open(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake_app, state = _make_fake_running_app(terminates_on_terminate=True)
        sub_calls: list[list[str]] = []
        run_loop_ticks: list[object] = []
        sleeps: list[float] = []

        monkeypatch.setattr(
            clean_workspace,
            "NSRunningApplication",
            SimpleNamespace(
                runningApplicationsWithBundleIdentifier_=lambda _bid: [fake_app]
            ),
        )
        monkeypatch.setattr(
            clean_workspace,
            "NSRunLoop",
            SimpleNamespace(
                currentRunLoop=lambda: SimpleNamespace(
                    runUntilDate_=lambda date: run_loop_ticks.append(date)
                )
            ),
        )
        monkeypatch.setattr(
            clean_workspace.time,
            "sleep",
            lambda secs: sleeps.append(secs),
        )
        monkeypatch.setattr(
            clean_workspace.subprocess,
            "run",
            lambda cmd, **_kwargs: (
                sub_calls.append(cmd) or SimpleNamespace(returncode=0)
            ),
        )

        clean_workspace.restart_application("Safari", timeout=1.0)

        assert state["terminate_calls"] == 1
        assert state["force_calls"] == 0
        assert len(run_loop_ticks) >= 1
        assert sleeps == [clean_workspace.LAUNCHSERVICES_SETTLE_DELAY]
        assert sub_calls == [["open", "-g", "-a", "Safari"]]

    def test_stuck_app_is_force_terminated_after_timeout(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        fake_app, state = _make_fake_running_app(
            pid=9876, terminates_on_terminate=False
        )
        sub_calls: list[list[str]] = []
        monotonic_values = iter([0.0, 0.05, 0.2, 0.25, 0.35])

        monkeypatch.setattr(
            clean_workspace,
            "NSRunningApplication",
            SimpleNamespace(
                runningApplicationsWithBundleIdentifier_=lambda _bid: [fake_app]
            ),
        )
        monkeypatch.setattr(
            clean_workspace,
            "NSRunLoop",
            SimpleNamespace(
                currentRunLoop=lambda: SimpleNamespace(runUntilDate_=lambda _date: None)
            ),
        )
        monkeypatch.setattr(
            clean_workspace.time,
            "monotonic",
            lambda: next(monotonic_values, 100.0),
        )
        monkeypatch.setattr(clean_workspace.time, "sleep", lambda _secs: None)
        monkeypatch.setattr(
            clean_workspace.subprocess,
            "run",
            lambda cmd, **_kwargs: (
                sub_calls.append(cmd) or SimpleNamespace(returncode=0)
            ),
        )

        clean_workspace.restart_application("Safari", timeout=0.1)

        out = capsys.readouterr().out
        assert "PID 9876" in out
        assert "force-terminating" in out
        assert state["terminate_calls"] == 1
        assert state["force_calls"] == 1
        assert sub_calls == [["open", "-g", "-a", "Safari"]]

    def test_reopen_retries_after_transient_launchservices_failure(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        fake_app, _state = _make_fake_running_app(terminates_on_terminate=True)
        sub_calls: list[list[str]] = []
        sleeps: list[float] = []
        returncodes = iter([1, 0])

        monkeypatch.setattr(
            clean_workspace,
            "NSRunningApplication",
            SimpleNamespace(
                runningApplicationsWithBundleIdentifier_=lambda _bid: [fake_app]
            ),
        )
        monkeypatch.setattr(
            clean_workspace,
            "NSRunLoop",
            SimpleNamespace(
                currentRunLoop=lambda: SimpleNamespace(runUntilDate_=lambda _date: None)
            ),
        )
        monkeypatch.setattr(
            clean_workspace.time, "sleep", lambda secs: sleeps.append(secs)
        )
        monkeypatch.setattr(
            clean_workspace.subprocess,
            "run",
            lambda cmd, **_kwargs: (
                sub_calls.append(cmd) or SimpleNamespace(returncode=next(returncodes))
            ),
        )

        clean_workspace.restart_application("Google Chrome", timeout=1.0)

        assert sub_calls == [
            ["open", "-g", "-a", "Google Chrome"],
            ["open", "-g", "-a", "Google Chrome"],
        ]
        assert sleeps == [
            clean_workspace.LAUNCHSERVICES_SETTLE_DELAY,
            clean_workspace.REOPEN_RETRY_DELAY,
        ]
        assert capsys.readouterr().out == ""

    def test_reopen_logs_warning_when_all_attempts_fail(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        sub_calls: list[list[str]] = []
        sleeps: list[float] = []

        monkeypatch.setattr(
            clean_workspace.time, "sleep", lambda secs: sleeps.append(secs)
        )
        monkeypatch.setattr(
            clean_workspace.subprocess,
            "run",
            lambda cmd, **_kwargs: (
                sub_calls.append(cmd) or SimpleNamespace(returncode=1)
            ),
        )

        ok = clean_workspace._reopen_application(
            "Google Chrome", settle_delay=0.5, max_attempts=3, retry_delay=0.25
        )

        assert ok is False
        assert len(sub_calls) == 3
        assert sleeps == [0.5, 0.25, 0.25]
        out = capsys.readouterr().out
        assert "failed to reopen Google Chrome" in out
        assert "exit code 1" in out

    def test_unknown_app_uses_applescript_with_timeout_and_background_open(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sub_calls: list[list[str]] = []
        monkeypatch.setattr(clean_workspace.time, "sleep", lambda _secs: None)
        monkeypatch.setattr(
            clean_workspace.subprocess,
            "run",
            lambda cmd, **_kwargs: (
                sub_calls.append(cmd) or SimpleNamespace(returncode=0)
            ),
        )

        clean_workspace.restart_application("CustomBrowser", timeout=5.0)

        assert len(sub_calls) == 2
        assert sub_calls[0][:2] == ["osascript", "-e"]
        assert "with timeout of 5 seconds" in sub_calls[0][2]
        assert 'tell application "CustomBrowser" to quit' in sub_calls[0][2]
        assert sub_calls[1] == ["open", "-g", "-a", "CustomBrowser"]


class TestTodoistDeduplication:
    def test_extracts_links_from_description_and_content_and_strips_fragments(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        tasks = [
            SimpleNamespace(
                content="2026-12-03: daily tabs",
                description="* https://example.com/a#section - A\n* https://example.com/b",
            ),
            SimpleNamespace(
                content="* https://legacy.example.com/c#top - Legacy",
                description="",
            ),
            SimpleNamespace(
                content="2026-12-01: empty",
                description=None,
            ),
        ]

        class FakeAPI:
            def __init__(self, _key: str) -> None:
                pass

            def filter_tasks(self, query: str):
                assert query == "#Web Archive & @web-archive"
                return [tasks]

        monkeypatch.setattr(clean_workspace, "_todoist_api_key", lambda: "test-key")
        monkeypatch.setattr(clean_workspace, "TodoistAPI", FakeAPI)
        monkeypatch.setattr(
            clean_workspace,
            "_get_project",
            lambda _api, name: SimpleNamespace(id="proj-1", name=name),
        )
        monkeypatch.setattr(clean_workspace, "_get_labels", lambda _api, label: [label])

        links = clean_workspace._get_existing_web_archive_links(
            "Web Archive", "web-archive"
        )
        assert isinstance(links, set)
        assert links == {
            "https://example.com/a",
            "https://example.com/b",
            "https://legacy.example.com/c",
        }


class TestBrowserUrlsAndContent:
    def test_coalesces_none_tab_names_and_sets_sb_timeout(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        recorded_timeouts: list[int] = []

        class FakeTab:
            def __init__(self, url: str | None, name: str | None) -> None:
                self._url = url
                self._name = name

            def URL(self) -> str | None:
                return self._url

            def name(self) -> str | None:
                return self._name

        class FakeWindow:
            def __init__(self, tabs: list[FakeTab]) -> None:
                self._tabs = tabs

            def tabs(self) -> list[FakeTab]:
                return self._tabs

        class FakeSBApp:
            def __init__(self, tabs: list[FakeTab]) -> None:
                self._tabs = tabs

            def isRunning(self) -> bool:
                return True

            def setTimeout_(self, ticks: int) -> None:
                recorded_timeouts.append(ticks)

            def windows(self) -> list[FakeWindow]:
                return [FakeWindow(self._tabs)]

        apps = {
            "com.google.Chrome": FakeSBApp([FakeTab("https://chrome.test", "Chrome")]),
            "com.apple.Safari": FakeSBApp([FakeTab("https://safari.test", None)]),
        }

        monkeypatch.setattr(
            clean_workspace,
            "SBApplication",
            SimpleNamespace(applicationWithBundleIdentifier_=lambda bid: apps.get(bid)),
        )

        urls = clean_workspace.get_browser_urls()
        assert urls == [
            ("https://chrome.test", "Chrome"),
            ("https://safari.test", ""),
        ]
        assert recorded_timeouts == [
            clean_workspace.SB_TIMEOUT_TICKS,
            clean_workspace.SB_TIMEOUT_TICKS,
        ]

    def test_continues_when_one_browser_raises(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        class BrokenApp:
            def isRunning(self) -> bool:
                return True

            def windows(self):
                raise RuntimeError("AppleEvent timed out")

        class WorkingApp:
            def isRunning(self) -> bool:
                return True

            def windows(self):
                return [
                    SimpleNamespace(
                        tabs=lambda: [
                            SimpleNamespace(
                                URL=lambda: "https://ok.example.com",
                                name=lambda: "OK",
                            )
                        ]
                    )
                ]

        apps = {
            "com.google.Chrome": BrokenApp(),
            "com.apple.Safari": WorkingApp(),
        }
        monkeypatch.setattr(
            clean_workspace,
            "SBApplication",
            SimpleNamespace(applicationWithBundleIdentifier_=lambda bid: apps.get(bid)),
        )

        urls = clean_workspace.get_browser_urls()
        assert urls == [("https://ok.example.com", "OK")]
        assert "failed to read tabs from Google Chrome" in capsys.readouterr().out

    def test_generate_todoist_content_handles_empty_and_none_names(self) -> None:
        content = clean_workspace._generate_todoist_content(
            [
                ("https://example.com/1", "Title"),
                ("https://example.com/2", ""),
                ("https://example.com/3", None),
            ]
        )
        assert content == (
            "* https://example.com/1 - Title\n"
            "* https://example.com/2\n"
            "* https://example.com/3\n"
        )


class TestUrlValidationAndCleanWorkspace:
    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            ("https://example.com/path", True),
            ("http://localhost:3000/test", True),
            (None, False),
            ("", False),
            ("about:blank#http", False),
            ("chrome://settings/?q=http", False),
            ("javascript:void('http')", False),
            ("file:///tmp/http", False),
            ("http:///path", False),
            ("http://:8080/path", False),
            ("http://[invalid/", False),
        ],
    )
    def test_is_http_url(self, url: str | None, expected: bool) -> None:
        assert clean_workspace._is_http_url(url) is expected

    def test_extract_host(self) -> None:
        assert clean_workspace._extract_host("http://localhost:3000/foo") == "localhost"
        assert (
            clean_workspace._extract_host("https://Sub.Example.COM/bar")
            == "sub.example.com"
        )
        assert clean_workspace._extract_host("http://[invalid/") == ""

    def test_clean_workspace_deduplicates_filters_and_exports(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        domains_file = tmp_path / "blacklist_domains.txt"
        domains_file.write_text("Blocked.com\n/.*zoom\\.us/\n")
        urls_file = tmp_path / "blacklist_urls.txt"
        urls_file.write_text("https://skip.example.com/exact\n/.*secret.*/\n")

        monkeypatch.setattr(
            clean_workspace,
            "get_browser_urls",
            lambda: [
                ("about:blank#http", "Blank"),
                ("https://www.blocked.com/page", "Blocked"),
                ("https://us02web.zoom.us/j/123", "Zoom"),
                ("https://skip.example.com/exact", "Exact Skip"),
                ("https://other.example.com/secret-page", "Secret"),
                ("https://bookmarked.example.com/home#top", "Bookmark"),
                ("https://archived.example.com/old#sec", "Already Archived"),
                ("https://keep.example.com/article#frag", None),
            ],
        )
        monkeypatch.setattr(
            clean_workspace,
            "get_bookmarks_urls",
            lambda: ["https://bookmarked.example.com/home"],
        )
        monkeypatch.setattr(
            clean_workspace,
            "_get_existing_web_archive_links",
            lambda _p, _l: {"https://archived.example.com/old"},
        )

        exported: list[tuple[str, str, str, str]] = []
        quit_called: list[bool] = []
        monkeypatch.setattr(
            clean_workspace,
            "export_to_todoist",
            lambda desc, summary, proj, label: exported.append(
                (desc, summary, proj, label)
            ),
        )
        monkeypatch.setattr(
            clean_workspace, "quit_browsers", lambda: quit_called.append(True)
        )

        clean_workspace.clean_workspace(
            "Focus work",
            str(domains_file),
            str(urls_file),
            "Web Archive",
            "web-archive",
        )

        assert exported == [
            (
                "* https://keep.example.com/article\n",
                "Focus work",
                "Web Archive",
                "web-archive",
            )
        ]
        assert quit_called == [True]


class TestGetBookmarksUrls:
    def test_walks_nested_folders_and_strips_fragments(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        plist_path = tmp_path / "Bookmarks.plist"
        plist_data = {
            "Children": [
                {
                    "Title": "History",
                    "Children": [{"URLString": "https://history.example.com"}],
                },
                {
                    "Title": "BookmarksBar",
                    "Children": [
                        {"URLString": "https://top.example.com/#section"},
                        {
                            "Title": "Work",
                            "Children": [
                                {"URLString": "https://nested.example.com/docs#intro"},
                                {
                                    "Title": "Deep",
                                    "Children": [
                                        {"URLString": "https://deep.example.com/page"}
                                    ],
                                },
                            ],
                        },
                    ],
                },
            ]
        }
        plist_path.write_bytes(plistlib.dumps(plist_data))

        monkeypatch.setattr(
            clean_workspace.chrome_bookmarks,
            "urls",
            [SimpleNamespace(url="https://chrome-bm.example.com/#frag")],
        )

        bookmarks = clean_workspace.get_bookmarks_urls(safari_bookmarks_path=plist_path)
        assert bookmarks == [
            "https://chrome-bm.example.com/",
            "https://top.example.com/",
            "https://nested.example.com/docs",
            "https://deep.example.com/page",
        ]

    @pytest.mark.parametrize("exc_type", [FileNotFoundError, PermissionError])
    def test_handles_missing_or_unreadable_safari_bookmarks(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        exc_type: type[OSError],
    ) -> None:
        monkeypatch.setattr(
            clean_workspace.chrome_bookmarks,
            "urls",
            [SimpleNamespace(url="https://chrome-only.example.com")],
        )
        missing_path = tmp_path / "Missing.plist"
        if exc_type is PermissionError:
            missing_path.write_bytes(b"data")

            def fail_open(*_args, **_kwargs):
                raise PermissionError("denied")

            monkeypatch.setattr("builtins.open", fail_open)

        bookmarks = clean_workspace.get_bookmarks_urls(
            safari_bookmarks_path=missing_path
        )
        assert bookmarks == ["https://chrome-only.example.com"]


class TestInternetWaitTimeout:
    def test_succeeds_immediately_when_connected(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(internet, "is_internet_connected", lambda: True)
        internet.wait_for_internet_connection(max_wait_time=0)

    def test_raises_when_offline_with_zero_timeout(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(internet, "is_internet_connected", lambda: False)
        with pytest.raises(ConnectionError, match="no internet connection"):
            internet.wait_for_internet_connection(max_wait_time=0)

    def test_reads_timeout_from_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("CLEAN_WORKSPACE_WAIT_TIMEOUT", "0")
        monkeypatch.setattr(internet, "is_internet_connected", lambda: False)
        with pytest.raises(ConnectionError, match="no internet connection"):
            internet.wait_for_internet_connection()

    @pytest.mark.parametrize(
        ("cli_args", "env", "expected"),
        [
            (["--wait-timeout", "15"], {}, 15.0),
            ([], {"CLEAN_WORKSPACE_WAIT_TIMEOUT": "42"}, 42.0),
        ],
    )
    def test_cli_forwards_wait_timeout(
        self,
        monkeypatch: pytest.MonkeyPatch,
        cli_args: list[str],
        env: dict[str, str],
        expected: float,
    ) -> None:
        received: list[float | None] = []
        monkeypatch.setattr(
            clean_workspace,
            "wait_for_internet_connection",
            lambda timeout=None: received.append(timeout),
        )
        monkeypatch.setattr(clean_workspace, "_todoist_api_key", lambda: None)

        runner = CliRunner()
        result = runner.invoke(clean_workspace.main, cli_args, env=env)
        assert result.exit_code == 0
        assert received == [expected]
