from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pandas_market_calendars as mcal

from analystbot.api.tastytrade import BarRequest, TastytradeClient
from analystbot.core.config import Settings
from analystbot.core.log_config import log_script_end, log_script_start, setup_logger
from analystbot.core.validation import validate_symbol
from analystbot.db import StockRepository, connect
from analystbot.db.date_utils import date_str_to_unix, unix_to_datetime

logger = setup_logger("services.market_data")

_NYSE_TZ = ZoneInfo("America/New_York")


RRG_HISTORY_DAYS = 730
RRG_MIN_HISTORY_DAYS = 600
# A session missing from the last few is requested again on every update.
RECHECK_SESSIONS = 10
# A refetched close this far from the stored one means a stock split.
RESCALE_TOLERANCE = 0.01
# Weekends and holidays allowed between the requested and the first bar.
HISTORY_START_SLACK = timedelta(days=10)

ETF_WATCHLIST = (
    "TLT",
    "SCHD",
    "PHYS",
    "GLD",
    "SPY",
    "QQQ",
    "IWM",
    "DIA",
    "XLC",
    "XLY",
    "XLP",
    "XLF",
    "XLV",
    "XLE",
    "XLB",
    "XLI",
    "XLRE",
    "XLU",
    "XLK",
)

SHARE_CLASS_ALIASES: dict[str, str] = {
    "GOOG": "GOOGL",
    "GOOGM": "GOOGL",
    "GOOGN": "GOOGL",
    "BRK.A": "BRK.B",
}


def canonical_company_symbol(symbol: str) -> str:
    normalized = symbol.strip().upper().replace("-", ".")
    return SHARE_CLASS_ALIASES.get(normalized, normalized)


def collapse_share_classes(
    ranked_symbols: Sequence[str], *, limit: int = 100
) -> tuple[str, ...]:
    selected: list[str] = []
    seen: set[str] = set()
    for raw in ranked_symbols:
        if not raw or not raw.strip():
            continue
        symbol = canonical_company_symbol(raw)
        if not validate_symbol(symbol):
            raise RuntimeError(f"Invalid hard-coded symbol: {raw}")
        if symbol in seen:
            continue
        seen.add(symbol)
        selected.append(symbol)
        if len(selected) >= limit:
            break
    if len(selected) != limit:
        raise RuntimeError(
            "Need "
            f"{limit} unique companies after collapsing share classes, "
            f"got {len(selected)}"
        )
    return tuple(selected)


_TOP_COMPANIES_RANKED = (
    "NVDA",
    "AAPL",
    "GOOG",
    "MSFT",
    "AMZN",
    "SPCX",
    "AVGO",
    "META",
    "TSLA",
    "MU",
    "BRK.B",
    "LLY",
    "JPM",
    "WMT",
    "AMD",
    "V",
    "XOM",
    "JNJ",
    "INTC",
    "MA",
    "ABBV",
    "CSCO",
    "BAC",
    "ORCL",
    "CVX",
    "PLTR",
    "COST",
    "KO",
    "CAT",
    "LRCX",
    "AMAT",
    "DELL",
    "MRK",
    "UNH",
    "PG",
    "MS",
    "GE",
    "NFLX",
    "HD",
    "GS",
    "PM",
    "WFC",
    "PANW",
    "RTX",
    "GEV",
    "ANET",
    "TXN",
    "SNDK",
    "KLAC",
    "C",
    "IBM",
    "TMO",
    "AXP",
    "MRVL",
    "CRWD",
    "VZ",
    "APH",
    "AMGN",
    "CRM",
    "TMUS",
    "QCOM",
    "PEP",
    "SCHW",
    "DIS",
    "ADI",
    "DE",
    "MCD",
    "T",
    "GILD",
    "ABT",
    "BLK",
    "NEE",
    "WELL",
    "UNP",
    "BA",
    "COP",
    "SCCO",
    "WDC",
    "PFE",
    "IBKR",
    "BX",
    "UBER",
    "GLW",
    "DHR",
    "TJX",
    "NOW",
    "NEM",
    "ISRG",
    "PLD",
    "BKNG",
    "VRTX",
    "BMY",
    "COF",
    "PGR",
    "SPGI",
    "CVS",
    "LMT",
    "PH",
    "SNOW",
    "MO",
)
TOP_100_COMPANIES = collapse_share_classes(_TOP_COMPANIES_RANKED)


def _build_default_watchlist() -> tuple[str, ...]:
    if len(TOP_100_COMPANIES) != 100 or len(set(TOP_100_COMPANIES)) != 100:
        raise RuntimeError("TOP_100_COMPANIES must contain 100 unique symbols")
    leftover_classes = sorted(
        symbol
        for symbol in TOP_100_COMPANIES
        if canonical_company_symbol(symbol) != symbol
    )
    if leftover_classes:
        raise RuntimeError(
            "TOP_100_COMPANIES contains extra share classes: "
            + ", ".join(leftover_classes)
        )

    all_symbols = (*ETF_WATCHLIST, *TOP_100_COMPANIES)
    invalid = [symbol for symbol in all_symbols if not validate_symbol(symbol)]
    if invalid:
        raise RuntimeError(f"Invalid hard-coded symbols: {', '.join(invalid)}")

    return tuple(sorted(set(all_symbols)))


DEFAULT_WATCHLIST = _build_default_watchlist()

REQUIRED_MARKET_SYMBOLS = frozenset(
    {
        "SPY",
        "QQQ",
        "IWM",
        "XLC",
        "XLY",
        "XLP",
        "XLF",
        "XLV",
        "XLE",
        "XLB",
        "XLI",
        "XLRE",
        "XLU",
        "XLK",
    }
)


RRG_SYMBOLS = frozenset(
    {"SPY", *(symbol for symbol in ETF_WATCHLIST if symbol.startswith("XL"))}
)


class TradingCalendar:
    def __init__(self):
        self.calendar = mcal.get_calendar("NYSE")

    def session_close(self, day: date) -> datetime | None:
        schedule = self.calendar.schedule(start_date=day, end_date=day)
        if schedule.empty:
            return None
        close: datetime = schedule["market_close"].iloc[0].to_pydatetime()
        return close

    def recent_sessions(self, last: date, count: int) -> list[int]:
        schedule = self.calendar.schedule(
            start_date=last - timedelta(days=2 * count + 10), end_date=last
        )
        return [date_str_to_unix(f"{day:%Y-%m-%d}") for day in schedule.index[-count:]]


class MarketDataService:
    def __init__(self, settings: Settings, historical_days: int = 365):
        self.settings = settings
        self.historical_days = historical_days
        self.calendar = TradingCalendar()
        self._recent: tuple[date, list[int]] | None = None

    def _lacks_rrg_history(
        self, symbol: str, repo: StockRepository, end_date: date
    ) -> bool:
        if symbol.upper() not in RRG_SYMBOLS:
            return False
        earliest = repo.get_earliest_timestamp(symbol)
        oldest_needed = end_date - timedelta(days=RRG_MIN_HISTORY_DAYS)
        return earliest is None or unix_to_datetime(earliest).date() > oldest_needed

    def _first_missing_session(
        self, symbol: str, repo: StockRepository, end_date: date
    ) -> date | None:
        if self._recent is None or self._recent[0] != end_date:
            sessions = self.calendar.recent_sessions(end_date, RECHECK_SESSIONS)
            self._recent = (end_date, sessions)
        stored = repo.get_existing_timestamps(symbol, limit=2 * RECHECK_SESSIONS)
        for session in self._recent[1]:
            if stored and min(stored) < session and session not in stored:
                return unix_to_datetime(session).date()
        return None

    def get_latest_completed_market_date(
        self, current_time: datetime | None = None
    ) -> date:
        now = current_time or datetime.now(UTC)
        if now.tzinfo is None:
            now = now.replace(tzinfo=UTC)
        candidate = now.astimezone(_NYSE_TZ).date()
        while True:
            close = self.calendar.session_close(candidate)
            if close is not None and now >= close:
                return candidate
            candidate -= timedelta(days=1)

    def plan_update(
        self,
        symbol: str,
        repo: StockRepository,
        force_full: bool = False,
    ) -> BarRequest | None:
        today = datetime.now(UTC).date()
        end_date = self.get_latest_completed_market_date()

        history_days = self.historical_days
        if symbol.upper() in RRG_SYMBOLS:
            history_days = max(history_days, RRG_HISTORY_DAYS)

        if (
            force_full
            or not repo.symbol_exists(symbol)
            or self._lacks_rrg_history(symbol, repo, end_date)
        ):
            start_date = today - timedelta(days=history_days)
            logger.info(f"{symbol}: Full fetch from {start_date}")
        else:
            latest_ts = repo.get_latest_timestamp(symbol)
            if latest_ts:
                latest_dt = unix_to_datetime(latest_ts)
                start_date = latest_dt.date()
                missing = self._first_missing_session(symbol, repo, end_date)
                if missing is not None and missing < start_date:
                    logger.info(f"{symbol}: Requesting again from {missing}")
                    start_date = missing
            else:
                start_date = today - timedelta(days=history_days)

        if start_date > end_date:
            logger.debug(f"{symbol}: Already up to date")
            return None

        return BarRequest(
            symbol=symbol.upper(),
            from_date=start_date.strftime("%Y-%m-%d"),
            to_date=end_date.strftime("%Y-%m-%d"),
        )

    def scale_changed(
        self, symbol: str, bars: list[dict[str, Any]], repo: StockRepository
    ) -> bool:
        fresh = {bar["date"]: bar["close"] for bar in bars}
        for day, stored in repo.get_closes(symbol, fresh).items():
            if stored and abs(fresh[day] / stored - 1) > RESCALE_TOLERANCE:
                logger.warning(
                    "%s: close of %s was stored as %s and is now %s, probably a "
                    "stock split; refetching the full history",
                    symbol,
                    unix_to_datetime(day).date(),
                    stored,
                    fresh[day],
                )
                return True
        return False

    def covers_history(
        self, request: BarRequest, bars: list[dict[str, Any]], repo: StockRepository
    ) -> bool:
        oldest = repo.get_earliest_timestamp(request.symbol) or 0
        wanted = max(date_str_to_unix(request.from_date), oldest)
        first = min((bar["date"] for bar in bars), default=None)
        return (
            first is not None and first <= wanted + HISTORY_START_SLACK.total_seconds()
        )

    def drop_older_bars(
        self, request: BarRequest, bars: list[dict[str, Any]], repo: StockRepository
    ) -> None:
        if self.covers_history(request, bars, repo):
            repo.delete_before(request.symbol, min(bar["date"] for bar in bars))

    def persist_bars(
        self,
        symbol: str,
        bars: list[dict[str, Any]],
        repo: StockRepository,
    ) -> tuple[int, int, int]:
        fetched = len(bars)
        inserted, skipped = repo.upsert_ohlc_batch(bars)
        logger.info(
            f"{symbol}: fetched={fetched}, inserted={inserted}, skipped={skipped}"
        )
        return fetched, inserted, skipped


def run(
    settings: Settings,
    symbols: list[str] | None = None,
    force_full: bool = False,
) -> bool:
    log_script_start(logger, "Market Data Update")
    start_time = datetime.now()

    is_valid, missing = settings.validate("market_data")
    if not is_valid:
        logger.error(f"Missing required settings: {missing}")
        log_script_end(logger, "Market Data Update", start_time, False)
        return False

    try:
        client = TastytradeClient.from_settings(settings)
        service = MarketDataService(settings)

        if symbols:
            target_symbols = [s.upper() for s in symbols if validate_symbol(s)]
        else:
            target_symbols = list(DEFAULT_WATCHLIST)

        if not target_symbols:
            logger.error("No valid symbols to process")
            log_script_end(logger, "Market Data Update", start_time, False)
            return False

        logger.info(f"Processing {len(target_symbols)} symbols")

        conn = connect(settings.db_path)
        repo = StockRepository(conn)

        total_fetched = 0
        total_inserted = 0
        total_skipped = 0
        failed_symbols = []

        try:
            if symbols is None:
                deleted_symbols, deleted_rows = repo.delete_symbols_except(
                    set(DEFAULT_WATCHLIST)
                )
                if deleted_symbols:
                    logger.info(
                        "Pruned %s leftover symbols (%s rows) outside the watchlist",
                        deleted_symbols,
                        deleted_rows,
                    )

            plans: list[BarRequest] = []
            for symbol in target_symbols:
                plan = service.plan_update(symbol, repo, force_full)
                if plan is None:
                    continue
                plans.append(plan)

            fetched_by_symbol: dict[str, list[dict[str, Any]] | None] = {}
            if plans:
                fetched_by_symbol = client.get_daily_bars_batch(plans)

            planned = {plan.symbol.upper(): plan for plan in plans}
            rescaled: set[str] = set()
            for symbol in target_symbols:
                try:
                    if symbol not in planned:
                        continue
                    bars = fetched_by_symbol.get(symbol)
                    if bars is None:
                        logger.warning(f"{symbol}: API fetch failed")
                        failed_symbols.append(symbol)
                        continue
                    if not force_full and service.scale_changed(symbol, bars, repo):
                        rescaled.add(symbol)
                        failed_symbols.append(symbol)
                        continue
                    fetched, inserted, skipped = service.persist_bars(
                        symbol, bars, repo
                    )
                    total_fetched += fetched
                    total_inserted += inserted
                    total_skipped += skipped

                    if (fetched == 0 and skipped > 0) or (
                        fetched > 0 and inserted == 0
                    ):
                        failed_symbols.append(symbol)
                    elif force_full:
                        service.drop_older_bars(planned[symbol], bars, repo)
                except Exception as e:
                    logger.error(f"Failed to update {symbol}: {e}")
                    failed_symbols.append(symbol)

            if failed_symbols:
                retry_plans = [
                    plan
                    for plan in (
                        service.plan_update(
                            symbol, repo, force_full or symbol in rescaled
                        )
                        for symbol in failed_symbols
                    )
                    if plan is not None
                ]
                if retry_plans:
                    logger.info("Retrying %s failed symbol(s) once", len(retry_plans))
                    retry_fetched = client.get_daily_bars_batch(retry_plans)
                    retry_by_symbol = {plan.symbol: plan for plan in retry_plans}
                    recovered: list[str] = []
                    for symbol in failed_symbols:
                        bars = retry_fetched.get(symbol)
                        if bars is None:
                            continue
                        full = force_full or symbol in rescaled
                        if symbol in rescaled and not service.covers_history(
                            retry_by_symbol[symbol], bars, repo
                        ):
                            logger.warning(
                                "%s: full refetch was incomplete; not saved", symbol
                            )
                            continue
                        try:
                            fetched, inserted, skipped = service.persist_bars(
                                symbol, bars, repo
                            )
                        except Exception as e:
                            logger.error("Retry failed for %s: %s", symbol, e)
                            continue
                        total_fetched += fetched
                        total_inserted += inserted
                        total_skipped += skipped
                        if fetched > 0 and inserted > 0:
                            recovered.append(symbol)
                            if full:
                                service.drop_older_bars(
                                    retry_by_symbol[symbol], bars, repo
                                )
                    if recovered:
                        logger.info(
                            "Recovered %s symbol(s) on retry: %s",
                            len(recovered),
                            ", ".join(recovered[:10]),
                        )
                        failed_symbols = [
                            symbol
                            for symbol in failed_symbols
                            if symbol not in recovered
                        ]

        finally:
            conn.close()

        total = len(target_symbols)
        successful = total - len(failed_symbols)
        success_rate = (successful / total * 100) if total > 0 else 0
        missing_required = sorted(
            symbol
            for symbol in REQUIRED_MARKET_SYMBOLS
            if symbol in failed_symbols
            and (symbols is None or symbol in {s.upper() for s in symbols})
        )
        workflow_success = successful > 0 and success_rate >= 80
        if missing_required:
            logger.error(
                "Required chart symbols failed: %s", ", ".join(missing_required)
            )
            workflow_success = False

        logger.info("Market data update summary:")
        logger.info(f"   Symbols processed: {successful}/{total} ({success_rate:.1f}%)")
        logger.info(f"   Total fetched: {total_fetched}")
        logger.info(f"   Total inserted: {total_inserted}")
        logger.info(f"   Total skipped: {total_skipped}")

        if failed_symbols:
            logger.warning(f"   Failed: {', '.join(failed_symbols[:10])}")
            if len(failed_symbols) > 10:
                logger.warning(f"   ... and {len(failed_symbols) - 10} more")

        log_script_end(logger, "Market Data Update", start_time, workflow_success)
        return workflow_success

    except Exception as e:
        logger.error(f"Workflow failed: {e}", exc_info=True)
        log_script_end(logger, "Market Data Update", start_time, False)
        return False
