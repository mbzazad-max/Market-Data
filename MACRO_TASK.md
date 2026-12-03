# Daily yields + dollar load (for the scheduled Claude task "Metal macro load")

Added 3 Dec 2026 for the Metal dashboard's Macro tab (owner's choice: the TradingView connector, once a day).
It loads exactly four daily series and nothing else:

| Series | TradingView symbol |
|---|---|
| tv/FRED_DFII10/1D | FRED:DFII10 (10-year real yield; FRED publishes 1-2 days late) |
| tv/TVC_DXY/1D | TVC:DXY |
| tv/TVC_US10Y/1D | TVC:US10Y |
| tv/TVC_US02Y/1D | TVC:US02Y |

Gold and silver are NOT loaded here (they come from the owner's PC, metals_daily.bat). The US economic calendar is NOT
loaded here either (it already arrives in snap/tv_econ_us). Claude only LOADS data; it calculates nothing.

1. Clone this repo (`mbzazad-max/market-data`, push access) and `cd` into it.
2. `python3 tools/tv_plan.py --task macro --max-seed 4` prints the jobs (only these four series, only when a closed day is
   missing). If `jobs` is empty, stop and report "Yields and dollar already current".
3. Run `date -u +%s` and keep the number as FETCHED_AT, BEFORE the first TradingView call. The importer drops every bar
   that had not closed at FETCHED_AT (TradingView's last bar is always forming).
4. For each job call the TradingView connector `mcp-tv-get-ohlcv` with exactly its symbol, interval, count and
   format=columns. Save each answer unchanged as a JSON file under /tmp/tv/ (a large answer is saved to a file by the tool:
   use that file). Never edit numbers.
5. `python3 tools/tv_stage.py FETCHED_AT /tmp/tv/*.json` writes `incoming/tv-FETCHED_AT/` (it moves the bar times to 00:00
   UTC of the trading date, as series.json `day_time` asks).
6. Commit `incoming/tv-FETCHED_AT/` in ONE commit ("TradingView macro load FETCHED_AT") and push to main (on a rejected push:
   `git pull --rebase` and push again, at most 3 times). GitHub then imports it, updates manifest.json and tells the Metal
   dashboard to rebuild.
7. Report: series loaded (with the newest day), and any failed call (symbol + error). Retry a failed call once only.
   A failed series keeps its last good data; the Metal Macro tab shows it as behind.
