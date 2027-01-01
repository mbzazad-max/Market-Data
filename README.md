# market-data

Shared candles for all dashboards. Each series is stored once, as CSV text (`data/<source>/<SYMBOL>_<TF>.csv`,
columns `time,open,high,low,close,volume`, time = candle open in unix seconds UTC), merged by time with no duplicates.

- `series.json`: every series this repo keeps. `dashboards.json`: which dashboard repos rebuild when their series change.
- `manifest.json`: per series, last closed candle, fetch time and row count. Check it before fetching anything; fetch only what is stale.
- Every dashboard reads its candles from this repo only; no dashboard fetches Binance or TradingView itself.
- Timeframes: **1H**, **4H** and **1D** (1W and longer are built by each dashboard from 1D).
- **Binance** candles: the GitHub workflow `binance.yml` (`tools/binance_fetch.py`) fetches them from the Binance klines API
  (data-api.binance.vision first, api.binance.com second) every 4 hours, 7 min after each 4H close, for every Binance series in
  `series.json`: 1H, 4H and 1D are topped up together (1H arrives four candles at a time). A new Binance series with a
  `seed_count` is seeded there too (its newest N closed candles), so adding a coin is one line in `series.json`.
  The laptop uploader (`uploader/`, see its README.txt) still works as the fallback for any Binance series.
- **TradingView** candles (market gauges, 1H and 4H) come from the owner's PC every 4 hours (since 20 Nov 2026):
  the TradingView Desktop downloader + `upload_gauges.py` (folder `SPOT\tvdl`, `download_and_upload.bat`) send only new candles
  as `incoming/tv-<time>/`, one commit per run ("Upload TradingView gauges from desktop"). The daily 11:30 Sydney Claude task
  (`TV_TASK.md`) now loads only the US economic calendar and reports if the PC uploads look stalled; it no longer fetches candles.
- **S&P 500** (`tv/SP_SPX`, 1H, 4H, 1D; added 26 Nov 2026): seeded from the owner's TradingView export, topped up by the
  same PC run as the gauges (folder `SPOT\Market_gauge_Upload`). US market hours only, so it has overnight, weekend and holiday
  gaps; the importer's open-gap guard skips session breaks and the check flags it only after 4 days with nothing new.
  1D time = 00:00 UTC of the New York trading date. Used by the BTC & ETH dashboard (S&P 500 tab) and the Structure Shift board.
- **Gold and silver** (`tv/TVC_GOLD/1D`, `tv/TVC_SILVER/1D`; added 28 Nov 2026, `market_hours: "metals"`): seeded once from
  TradingView (daily from Jan 2008), topped up by the owner's PC **once a day** with `metals_daily.bat` in `SPOT\Market_gauge_Upload`
  (daily only; the 4-hourly gauge run skips them). 1D time = 00:00 UTC of the trading date (TradingView stamps the bar at the
  22:00/23:00 UTC session open the evening before; the uploader moves it). Closed Friday ~22:00 to Sunday ~23:00 UTC, so the check
  flags them only after 4 days with nothing new. Used by the Metal Cycle dashboard (repo `metal`, `/metal/`) and the gold and silver pages of Dip Buy (repo `dip-buy`).
- **Before Binance** (frozen, loaded once on 23 Dec 2026): `tv/OKX_GRAMUSDT/1D` (GRAM, Toncoin before the rename), `tv/KUCOIN_HYPEUSDT/1D`,
  `tv/KUCOIN_TAOUSDT/1D`, `tv/KUCOIN_ONDOUSDT/1D` and `tv/GATE_RENDERUSDT/1D`. Daily candles for the days before Binance listed the coin, used by the
  lowest / highest prices on the Fear & Greed Structure tab. Daily closes are within 0.5% of Binance on every shared day.
- **Coinbase BTCUSD, 13 Nov to 30 Dec 2026** (`tv/COINBASE_BTC-USD/1D`, frozen, loaded once from TradingView on 31 Dec 2026): the days after the frozen
  `tv/COINBASE_BTCUSD/1D`, for SMA Movement conditions 5 and 6 (`sma-status`). A separate id, so dashboards that read the frozen history and then Binance
  keep their numbers. Newer days come from `binance/BTCUSDT`.
- `.github/workflows/import.yml` merges `incoming/` into `data/`, updates the manifest and asks the dashboards in
  `dashboards.json` that use a changed series to rebuild. Other workflows: `binance.yml` (above), `check.yml` (Check dashboards), `fng.yml`.

Closed candles only: a candle is kept only if it had closed by the data's own fetch time (never the time the import runs).
A Binance candle that already exists must never change; if it does, that upload is rejected and the last good data stays.

## Fear & Greed inputs (`data/sentiment/`, since 19 Dec 2026)
Daily inputs for three signals of the CFGI-style Fear & Greed index in Structure Shift (`build/cfgi.js`), fetched by
`sentiment.yml` (09:20 UTC daily, `tools/fetch_sentiment.py`, coins in `tools/sentiment.json`). One CSV per coin, time = UTC midnight:
- `orderbook/<SYM>.csv` `time,imb1,imb2,imb5,snaps`: mean (bid - ask) / (bid + ask) notional within 1%, 2% and 5% of price, from the
  Binance USD-M futures `bookDepth` archive (data.binance.vision, from 2023-01-01).
- `whale/<SYM>.csv` `time,top_pos,top_acc,all_acc,oi_usd,rows`: daily mean of the Binance futures top-trader long/short ratio by position
  and by account, and the all-account ratio (`metrics` archive, from 2020-09 for BTC, 2021-12 for most coins), and the day's last open interest.
- `search/<SYM>.csv` `time,views`: English Wikipedia page views of the coin's article (Wikimedia API, from 2015-07-01), the free stand-in
  for Google Trends. Rewritten in full each run; coins without an article of their own have none.
Order book and whale only append new days. Social has no free history and is not collected.

## Check dashboards (on demand)
Actions → **Check dashboards** → **Run workflow**. It compares every dashboard in `dashboards.json` with `manifest.json`: last closed candle and row count per series, reading times, the dashboard's last build, and the live page (`site`) against its repo. The report is on the run's **Summary** page; the run turns red when something needs attention. Tick "rebuild" to also restart every dashboard that is behind or failed. Script: `tools/check_dashboards.py`.

## Readings history (CSV)
CoinGlass and CoinMarketCap readings (loaded by the daily 11:30 task in READINGS_TASK.md, or any time with "Run now")
are also kept as history, one row per load, in `data/history/`:
`coinglass_btc.csv`, `coinglass_eth.csv`, `coinglass_sol.csv`, `coinglass_bnb.csv` (funding, open interest, liquidations),
`cmc_global.csv` (market cap, volume, fear & greed, altcoin season, dominance, open interest, funding, ETF assets) and
`cmc_quotes.csv` (SOL and BNB price, rank, market cap, volume, % changes). Plain numbers; `fetched_at` (unix s, UTC) is the key.
The importer adds the rows (tools/snap_history.py); `python3 tools/snap_history.py backfill` rebuilds them from git history.
