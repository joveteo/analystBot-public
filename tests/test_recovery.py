"""A failed send, a stock split or a missing bar must be repaired by a later run."""

from __future__ import annotations

import logging
import os
import tempfile
import unittest
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
from unittest.mock import MagicMock, patch

from analystbot.api.fred import DEFAULT_FRED_SERIES, FredSeriesConfig
from analystbot.api.tastytrade import BarRequest, TastytradeClient, _is_sandbox_env
from analystbot.api.telegram import TelegramClient
from analystbot.core import log_config
from analystbot.core.config import Settings
from analystbot.db.date_utils import date_str_to_unix
from analystbot.db.fred_repo import FredRepository
from analystbot.db.sqlite import connect
from analystbot.db.stock_repo import StockRepository
from analystbot.pipeline.runner import run_pipeline
from analystbot.services import market_data
from analystbot.services.fred_chart_catalog import (
    VIX_SERIES_ID,
    select_fred_chart_work,
)
from analystbot.services.fred_data import (
    FredDataService,
    read_fred_update_state,
    write_fred_update_state,
)
from analystbot.services.notifications.delivery import NotificationService
from analystbot.services.rrg_charts import RrgChartConfig
from tests.test_tastytrade_market_bars import _candle

FULL_FROM = "2026-01-02"
LAST = "2026-02-03"


def _settings(case: unittest.TestCase, **values: str) -> Settings:
    folder = tempfile.TemporaryDirectory()
    case.addCleanup(folder.cleanup)
    settings = Settings(project_root=Path(folder.name), _loaded=True, **values)
    settings.ensure_directories()
    return settings


def _bar(day: str, close: float, symbol: str = "AAPL") -> dict[str, object]:
    return {
        "symbol": symbol,
        "date": date_str_to_unix(day),
        "open": close,
        "high": close * 1.01,
        "low": close * 0.99,
        "close": close,
    }


class FredDeliveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.settings = _settings(
            self,
            telegram_bot_token="token",
            telegram_chat_id="chat",
            telegram_chat_fred_id="1",
            telegram_chat_chart_id="2",
        )
        self.conn = connect(self.settings.db_path)
        self.addCleanup(self.conn.close)
        self.repo = FredRepository(self.conn)

    def _update(self, rows: dict[str, float], force_full: bool = False) -> None:
        client = MagicMock()
        client.fetch_series_observations.return_value = [
            {"date": day, "value": value} for day, value in rows.items()
        ]
        FredDataService(self.settings).update_series(
            FredSeriesConfig("GDPC1", "q", "Percent", "GDP"),
            client,
            self.repo,
            force_full,
        )

    def test_a_chart_stays_due_until_it_was_sent(self) -> None:
        self._update({"2026-07-01": 1.0})
        # The next run starts with an empty list and finds nothing new.
        write_fred_update_state(self.settings, [], [])
        self._update({"2026-07-01": 1.0})
        graphs = self.settings.data_dir / "fred_graphs"
        graphs.mkdir()
        (graphs / "gdpc1.png").write_bytes(b"png")
        client = MagicMock()
        client.send_photo.side_effect = [False, True]
        with patch(
            "analystbot.services.notifications.delivery.TelegramClient",
            return_value=client,
        ):
            service = NotificationService(self.settings)
            self.assertFalse(service.send_fred_charts())
            self.assertTrue(service.send_fred_charts())
            self.assertTrue(service.send_fred_charts())
        self.assertEqual(client.send_photo.call_count, 2)
        self.assertEqual(self.repo.get_pending_series_ids(), [])

    def test_the_vix_chart_stays_due_until_the_album_was_sent(self) -> None:
        self.repo.add_pending(VIX_SERIES_ID)
        graphs = self.settings.data_dir / "fred_graphs"
        graphs.mkdir()
        (graphs / "vix.png").write_bytes(b"png")
        client = MagicMock()
        client.send_photo.side_effect = [False, True]
        with patch(
            "analystbot.services.notifications.delivery.TelegramClient",
            return_value=client,
        ):
            service = NotificationService(self.settings)
            stages = ["FRED Graphs"]
            self.assertFalse(service.send_chart_album(succeeded_stages=stages))
            self.assertTrue(service.send_chart_album(succeeded_stages=stages))
            self.assertTrue(service.send_chart_album(succeeded_stages=stages))
        self.assertEqual(client.send_photo.call_count, 2)

    def test_a_rebuild_only_announces_a_new_latest_value(self) -> None:
        self._update({"2026-04-01": 1.0, "2026-07-01": 2.0})
        self.repo.clear_pending(["GDPC1"])
        self._update({"2026-04-01": 1.0, "2026-07-01": 2.0}, force_full=True)
        self.assertEqual(self.repo.get_pending_series_ids(), [])
        self._update({"2026-07-01": 2.0, "2026-10-01": 3.0}, force_full=True)
        self.assertEqual(self.repo.get_pending_series_ids(), ["GDPC1"])
        self.assertEqual(len(self.repo.get_series_data("GDPC1")), 2)

    def test_a_rebuild_that_gets_no_data_keeps_the_stored_rows(self) -> None:
        self._update({"2026-07-01": 2.0})
        self._update({}, force_full=True)
        self.assertEqual(len(self.repo.get_series_data("GDPC1")), 1)

    def test_every_series_belongs_to_a_chart_that_is_sent(self) -> None:
        for config in DEFAULT_FRED_SERIES:
            with self.subTest(config.series_id):
                work = select_fred_chart_work({config.series_id})
                self.assertTrue(
                    config.series_id == VIX_SERIES_ID
                    or work.send_individuals
                    or work.send_combined
                )

    def test_state_without_a_file_lists_what_is_due(self) -> None:
        self.assertIsNone(read_fred_update_state(self.settings))
        self.repo.add_pending("UNRATE")
        state = read_fred_update_state(self.settings)
        assert state is not None
        self.assertEqual(state["updated_series_ids"], ["UNRATE"])

    def test_charts_without_a_topic_are_skipped(self) -> None:
        self.settings.telegram_chat_chart_id = None
        with patch.object(NotificationService, "_album_heatmap_item") as item:
            self.assertTrue(NotificationService(self.settings).send_chart_album())
        item.assert_not_called()


class PhotoRetryTests(unittest.TestCase):
    """Against a real HTTP server that refuses empty files, as Telegram does."""

    def setUp(self) -> None:
        received: list[tuple[bool, bool]] = []
        answers = [429]

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                body = self.rfile.read(int(self.headers["Content-Length"]))
                with_photo = b"PNGDATA" in body
                received.append((with_photo, b"message_thread_id" in body))
                status = answers.pop(0) if answers else 200 if with_photo else 400
                reply = (
                    b'{"ok": true}'
                    if status == 200
                    else b'{"ok": false, "description": "Bad Request: file is empty"}'
                )
                self.send_response(status)
                self.send_header("Retry-After", "0")
                self.send_header("Content-Length", str(len(reply)))
                self.end_headers()
                self.wfile.write(reply)

            def log_message(self, *_args: object) -> None:
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.received = received
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.photo = Path(folder.name) / "a.png"
        self.photo.write_bytes(b"PNGDATA")
        url = patch.object(
            TelegramClient, "base_url", f"http://127.0.0.1:{server.server_port}"
        )
        url.start()
        self.addCleanup(url.stop)
        self.client = TelegramClient("token", "chat")

    def test_a_retried_photo_is_complete_and_keeps_its_topic(self) -> None:
        self.assertTrue(self.client.send_photo(self.photo, topic_id="7"))
        self.assertEqual(self.received, [(True, True), (True, True)])

    def test_a_retried_album_is_complete_and_keeps_its_topic(self) -> None:
        album = [(self.photo, "one"), (self.photo, "two")]
        self.assertTrue(self.client.send_media_group(album, topic_id="7"))
        self.assertEqual(self.received, [(True, True), (True, True)])

    def test_a_refused_photo_is_not_moved_to_another_topic(self) -> None:
        self.photo.write_bytes(b"")
        self.assertFalse(self.client.send_photo(self.photo, topic_id="7"))
        self.assertEqual(self.received, [(False, True), (False, True)])


class MarketHistoryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.settings = _settings(
            self,
            tastytrade_client_secret="secret",
            tastytrade_refresh_token="refresh",
        )
        conn = connect(self.settings.db_path)
        self.addCleanup(conn.close)
        self.repo = StockRepository(conn)

    def _run(
        self, *fetches: dict[str, object], force_full: bool = False
    ) -> tuple[bool, MagicMock]:
        client = MagicMock()
        client.get_daily_bars_batch.side_effect = list(fetches)

        def plan(
            _service: object, symbol: str, _repo: object, force: bool = False
        ) -> BarRequest:
            return BarRequest(symbol, FULL_FROM if force else "2026-01-05", LAST)

        with (
            patch.object(
                market_data.TastytradeClient, "from_settings", return_value=client
            ),
            patch.object(market_data.MarketDataService, "plan_update", plan),
        ):
            ok = market_data.run(self.settings, symbols=["AAPL"], force_full=force_full)
        return ok, client

    def _closes(self) -> list[float]:
        return [row["close_price"] for row in self.repo.get_stock_data("AAPL")]

    def _seed(self, *days: str) -> None:
        for day in days:
            self.assertTrue(self.repo.upsert_ohlc(_bar(day, 500.0)))

    def test_a_split_replaces_the_whole_history(self) -> None:
        self._seed("2025-12-30", FULL_FROM, "2026-01-05")
        recent = [_bar("2026-01-05", 50.0), _bar(LAST, 51.0)]
        ok, client = self._run(
            {"AAPL": recent}, {"AAPL": [_bar(FULL_FROM, 49.0), *recent]}
        )
        self.assertTrue(ok)
        retry = client.get_daily_bars_batch.call_args_list[1].args[0]
        self.assertEqual([plan.from_date for plan in retry], [FULL_FROM])
        self.assertEqual(self._closes(), [49.0, 50.0, 51.0])

    def test_nothing_changes_when_the_full_fetch_is_missing_or_short(self) -> None:
        self._seed("2025-12-30", FULL_FROM, "2026-01-05")
        recent = [_bar("2026-01-05", 50.0), _bar(LAST, 51.0)]
        for full in (None, [_bar(LAST, 51.0)]):
            with self.subTest(full=full):
                ok, _ = self._run({"AAPL": recent}, {"AAPL": full})
                self.assertFalse(ok)
                self.assertEqual(self._closes(), [500.0] * 3)

    def test_an_ordinary_correction_is_saved_at_once(self) -> None:
        self._seed("2026-01-05")
        ok, client = self._run({"AAPL": [_bar("2026-01-05", 501.0), _bar(LAST, 400.0)]})
        self.assertTrue(ok)
        client.get_daily_bars_batch.assert_called_once()
        self.assertEqual(self._closes(), [501.0, 400.0])

    def test_a_rebuild_drops_older_bars_only_when_it_reaches_back(self) -> None:
        self._seed("2025-12-30")
        self.assertTrue(self._run({"AAPL": [_bar(LAST, 51.0)]}, force_full=True)[0])
        self.assertEqual(self._closes(), [500.0, 51.0])
        full = [_bar(FULL_FROM, 49.0), _bar(LAST, 51.0)]
        self.assertTrue(self._run({"AAPL": full}, force_full=True)[0])
        self.assertEqual(self._closes(), [49.0, 51.0])

    def _plan(self, symbol: str) -> BarRequest:
        service = market_data.MarketDataService(self.settings)
        with patch.object(
            service, "get_latest_completed_market_date", return_value=date(2026, 9, 14)
        ):
            plan = service.plan_update(symbol, self.repo)
        assert plan is not None
        return plan

    def test_a_recent_missing_session_is_requested_again(self) -> None:
        # 7 September is Labor Day. 9 September is missing.
        days = ("03", "04", "08", "10", "11")
        self._seed(*(f"2026-09-{day}" for day in days))
        self.assertEqual(self._plan("AAPL").from_date, "2026-09-09")
        self._seed("2026-09-09")
        self.assertEqual(self._plan("AAPL").from_date, "2026-09-11")

    def test_rrg_symbols_get_the_history_the_chart_needs(self) -> None:
        config = RrgChartConfig()
        needed = 7 * (config.min_weeks_required + config.tail_length)
        self.assertGreaterEqual(market_data.RRG_MIN_HISTORY_DAYS, needed)
        self.assertEqual(market_data.RRG_SYMBOLS, {config.benchmark, *config.sectors})
        two_years = (datetime.now() - timedelta(days=700)).strftime("%Y-%m-%d")
        for stored in (None, "2026-09-11"):
            if stored:
                self.repo.upsert_ohlc(_bar(stored, 100.0, "XLK"))
            self.assertLess(self._plan("XLK").from_date, two_years)
        self.repo.upsert_ohlc(_bar("2024-10-01", 100.0, "XLK"))
        # Only the last few sessions are requested again, not two years.
        self.assertGreater(self._plan("XLK").from_date, "2026-08-01")


class CandleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.client = TastytradeClient("secret", "refresh")

    def test_a_low_slightly_above_the_close_is_corrected(self) -> None:
        bar = self.client.candle_to_bar(
            _candle("KO{=1d}", LAST, open_=100.2, high=101.0, low=100.1, close=100.0)
        )
        assert bar is not None
        self.assertEqual((bar["low"], bar["high"]), (100.0, 101.0))

    def test_a_large_mismatch_is_rejected_with_a_warning(self) -> None:
        with patch("analystbot.api.tastytrade.logger.log") as log:
            self.assertIsNone(
                self.client.candle_to_bar(
                    _candle("KO{=1d}", LAST, high=110.0, low=103.0, close=100.0)
                )
            )
        level, message, *values = log.call_args.args
        self.assertEqual(level, logging.WARNING)
        self.assertIn(f"KO on {LAST}", message % tuple(values))


class SettingsTests(unittest.TestCase):
    def test_unknown_values_stop_the_run(self) -> None:
        for name, value in (
            ("tastytrade_env", "sandbx"),
            ("rrg_run_timezone", "Europe/Londn"),
        ):
            with self.subTest(name):
                settings = _settings(self, **{name: value})
                self.assertEqual(len(settings.invalid_settings()), 1)
                self.assertFalse(run_pipeline(settings, []))
        good = _settings(self, tastytrade_env="cert", rrg_run_timezone="Europe/London")
        self.assertEqual(good.invalid_settings(), [])
        with self.assertRaises(ValueError):
            _is_sandbox_env("sandbx")

    def test_the_fred_key_is_not_printed(self) -> None:
        self.assertNotIn("hidden", repr(_settings(self, fred_api_key="hidden")))


class MessageDateTests(unittest.TestCase):
    def test_the_watchlist_shows_the_trading_day(self) -> None:
        settings = _settings(
            self,
            telegram_bot_token="token",
            telegram_chat_id="chat",
            telegram_chat_vixfix_id="1",
        )
        conn = connect(settings.db_path)
        StockRepository(conn).upsert_ohlc(_bar(LAST, 100.0))
        conn.close()
        client = MagicMock()
        client.send_message.return_value = True
        with patch(
            "analystbot.services.notifications.delivery.TelegramClient",
            return_value=client,
        ):
            self.assertTrue(NotificationService(settings).send_vixfix_watchlist())
        self.assertIn(f"({LAST})", client.send_message.call_args_list[0].args[0])


class LogTests(unittest.TestCase):
    def test_only_old_daily_logs_are_deleted(self) -> None:
        today = datetime.now()
        with (
            tempfile.TemporaryDirectory() as folder,
            patch.dict(os.environ, {"ANALYSTBOT_LOG_TO_FILE": "1"}),
            patch.object(log_config, "_get_logs_dir", return_value=Path(folder)),
        ):
            old = f"analystbot_{today - timedelta(days=200):%Y-%m-%d}.log"
            keep = [f"analystbot_{today:%Y-%m-%d}.log", "cron.log"]
            for name in (old, *keep):
                (Path(folder) / name).touch()
            self.assertEqual(log_config.prune_logs(), 1)
            self.assertEqual(sorted(os.listdir(folder)), sorted(keep))


if __name__ == "__main__":
    unittest.main()
