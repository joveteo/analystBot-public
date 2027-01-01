# analystBot

A Python bot that collects daily market and economic data, calculates technical indicators, renders charts, and delivers them to a [Telegram group](https://t.me/JsAnalystBot).

![Telegram overview](assets/screenshots/telegram-overview.png)

## Features

- **[Williams VixFix](https://github.com/joveteo/trading-view-scripts/blob/main/Larry%20Williams%20VixFix/README.md) signals**: daily buy and sell watchlists for a universe of major ETFs and the 100 largest U.S. companies by market cap (a fixed list from September 2026, in `services/market_data.py`)
- **[Supertrend](https://github.com/joveteo/trading-view-scripts/blob/main/custom/Custom%20Supertrend/README.md) chart**: SPY, QQQ, and IWM on one image
- **Market heatmap**: the same 100 companies grouped by GICS sector and industry, sized by market cap and coloured by 1-day change
- **Sector rotation (RRG)**: weekly Relative Rotation Graph of the 11 SPDR sector ETFs against SPY
- **Economic charts from FRED**: GDP, consumer spending, CPI and PCE inflation, payrolls, unemployment, housing starts, Treasury yields, financial stress, and VIX, with recession shading
- **Telegram delivery**: messages and albums routed to separate forum topics, sent only when new data is available

| VixFix watchlist | Supertrend |
| --- | --- |
| ![VixFix watchlist](assets/screenshots/vixfix-watchlist.png) | ![Supertrend chart](assets/screenshots/supertrend.png) |

| Market heatmap | Sector RRG |
| --- | --- |
| ![Market heatmap](assets/screenshots/heatmap.png) | ![Sector RRG](assets/screenshots/rrg.png) |

| Economic charts | VIX |
| --- | --- |
| ![FRED charts](assets/screenshots/fred-charts.png) | ![VIX chart](assets/screenshots/vix.png) |

## Requirements

- Python 3.12 or newer
- A [tastytrade](https://tastytrade.com) account with an OAuth application for market data, or see [Alternative data source](#alternative-data-source)
- A Telegram bot from [@BotFather](https://t.me/BotFather) and a group with topics enabled
- A [FRED API key](https://fred.stlouisfed.org/docs/api/api_key.html) (optional, for economic charts)

TradingView versions of the indicators are in [trading-view-scripts](https://github.com/joveteo/trading-view-scripts).

## Installation

```bash
git clone https://github.com/joveteo/analystBot-public.git
cd analystBot-public
python3 -m venv venv
source venv/bin/activate
pip install -c constraints.txt .
cp .env.example .env
chmod 600 .env
```

## Configuration

Fill in `.env`:

| Variable | Required | Description |
| --- | --- | --- |
| `TASTYTRADE_CLIENT_SECRET` | Yes | tastytrade OAuth client secret |
| `TASTYTRADE_REFRESH_TOKEN` | Yes | tastytrade OAuth refresh token |
| `TASTYTRADE_CLIENT_ID` | No | tastytrade OAuth client ID |
| `TASTYTRADE_ENV` | No | `production` (default) or `sandbox` |
| `TASTYTRADE_USER_AGENT` | No | User-Agent in `product/version` form; defaults to `analystbot/5.4` |
| `TELEGRAM_BOT_TOKEN` | Yes | Telegram bot token |
| `TELEGRAM_CHAT_ID` | Yes | Telegram group chat ID |
| `TELEGRAM_CHAT_VIXFIX_ID` | Yes | Topic ID for VixFix watchlists |
| `TELEGRAM_CHAT_CHART_ID` | No | Topic ID for Supertrend, heatmap, RRG, and VIX charts |
| `TELEGRAM_CHAT_FRED_ID` | No | Topic ID for economic charts |
| `FRED_API_KEY` | No | FRED API key; economic stages are skipped without it |
| `RRG_RUN_TIMEZONE` | No | IANA timezone that decides when a week has ended for the weekly RRG chart (default `UTC`) |

A missing required variable or an unknown value stops the run before anything is fetched. Without an optional topic ID, its charts are skipped.

These can be set in the environment, not in `.env`:

| Variable | Description |
| --- | --- |
| `APP_ENV_FILE` | Path of the settings file to read instead of `.env` |
| `ANALYSTBOT_ROOT` | Folder that holds `.env`, `data/` and `logs/` (default: the checkout) |
| `ANALYSTBOT_LOG_TO_FILE` | `0` turns the daily log files off |

**tastytrade OAuth**

1. In tastytrade, go to **Manage → My Profile → API → OAuth Applications** and create a client with the `read` scope.
2. Save the client secret.
3. Create a grant with the `read` scope and save the refresh token.

Production and sandbox credentials are not interchangeable.

**Telegram**

1. Create a bot with @BotFather and add it to a group with topics enabled.
2. Create a topic for each message type.
3. Use the group ID for `TELEGRAM_CHAT_ID` and each topic's thread ID for the `TELEGRAM_CHAT_*_ID` variables.

### Alternative data source

If you do not have a tastytrade account, [Massive](https://massive.com) (formerly Polygon.io) provides daily OHLC aggregates and company market caps through a REST API, with a free tier for end-of-day data. Massive is not built in; to use it, replace the client in `src/analystbot/api/tastytrade.py` with one that calls Massive's aggregates and ticker details endpoints and returns the same bar format.

## Usage

```bash
python -m analystbot
```

Runtime data is stored in `data/` and logs in `logs/`, where files older than 180 days are deleted. The exit code is 1 when market data could not be updated or a message could not be delivered, so cron or a monitor can notice.

The first run sends every economic chart. After that, each chart is sent only when FRED publishes new data for that series. A chart that could not be sent is sent by a later run. The RRG chart is sent once a week, on the first run after the week has ended.

### Options

| Command | Description |
| --- | --- |
| `python -m analystbot` | Run the full pipeline |
| `python -m analystbot --rebuild` | Fetch the full price history (one year, two for the RRG symbols) and FRED data again, without sending messages |
| `python -m analystbot --rebuild --symbols AAPL,MSFT` | Rebuild only the given symbols |
| `--supertrend`, `--heatmap`, `--rrg`, `--vix` | Generate and send a market chart from the stored data |
| `--gdp`, `--real-pce`, `--cpi`, `--pce`, `--nonfarm`, `--unemployment`, `--housing`, `--treasury-10y`, `--yield-spread`, `--stress` | Generate and send an economic chart from the stored data |

Chart flags can be combined, for example `python -m analystbot --vix --rrg`. They do not fetch new prices or FRED data, so run the full pipeline or `--rebuild` once first.

### Scheduling

Run once per trading day after the U.S. market close (16:00 in New York). Cron uses the time zone of the computer. This line is for one set to UTC; the close is at 20:00 or 21:00 UTC:

```cron
30 22 * * 1-5 cd /path/to/analystBot-public && venv/bin/python -m analystbot
```

In Tokyo (UTC+9), for example, the same moment is `30 7 * * 2-6`.

## Development

```bash
pip install -c constraints.txt -e ".[dev]"
ruff check src tests
ruff format --check src tests
mypy -p analystbot
python -m unittest discover -s tests -t .
```

## Disclaimer

This project is for informational and educational purposes only and is not financial advice.

## License

[MIT](LICENSE)
