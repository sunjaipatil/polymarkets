import requests
import time
from collections import Counter
import sys
from dotenv import load_dotenv
import os
from datetime import datetime
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
load_dotenv()
BASE_URL = os.getenv("BASE_URL")
AMBIGUOUS_DUPLICATE_TICKERS = {"KXHIGHTHOU", "KXHIGHHOU"}
MIN_OPEN_INTEREST = 100
class KalshiAPIclient:
    def __init__(self, base_url):
        self.base_url = base_url
        self.session = requests.Session()
        self.sleep_time = 0.1
        self.limit = 1000

        retry_strategy = Retry(
            total=5,
            backoff_factor=0.5,          # 0.5s, 1s, 2s, 4s, 8s between retries
            status_forcelist=[429, 500, 502, 503, 504],
            allowed_methods=["GET"],
            connect=5,                    # retry on connection errors too
            read=5,
        )
        adapter = HTTPAdapter(max_retries=retry_strategy)
        self.session.mount("https://", adapter)
        self.session.mount("http://", adapter)

    def get_historical_cutoff(self):
        response = self.session.get(f"{self.base_url}/historical/cutoff")
        response.raise_for_status()
        return response.json()
    def get_series(self, category: str, include_volume: bool = True) -> list[dict]:
        """Raw series list for a category. No filtering, no research decisions."""
        resp = self.session.get(
            f"{self.base_url}/series",
            params={"category": category, "include_volume": include_volume}
        )
        resp.raise_for_status()
        return resp.json().get("series", [])

    def fetch_all_settled_markets(self, series_ticker: str, max_pages: int = 50) -> list[dict]:
        """Page through /markets?status=settled until cursor runs out or max_pages hit."""
        all_markets = []
        cursor = None
        page = 0

        while page < max_pages:
            params = {"series_ticker": series_ticker, "status": "settled", "limit": self.limit}
            if cursor:
                params["cursor"] = cursor

            resp = self.session.get(f"{self.base_url}/markets", params=params)
            resp.raise_for_status()
            
            data = resp.json()
            markets = data.get("markets", [])
            all_markets.extend(markets)
            cursor = data.get("cursor")
            page += 1

            print(f"  page {page}: +{len(markets)} markets (running total {len(all_markets)})")

            if not cursor or not markets:
                break
            time.sleep(self.sleep_time)  # be polite to the API

        return all_markets
    def fetch_candlesticks(self, series_ticker: str, ticker: str, target_ts: int,
                        window_hours: int = 4) -> list[dict]:
        params = {
            "start_ts": target_ts - window_hours * 3600,
            "end_ts": target_ts + window_hours * 3600,
            "period_interval": 60,
        }
        url = f"{self.base_url}/series/{series_ticker}/markets/{ticker}/candlesticks"
        resp = self.session.get(url, params=params)
        resp.raise_for_status()
        return resp.json().get("candlesticks", [])





def filter_daily_high_temp_series(all_series: list[dict]) -> list[dict]:
    daily_temp = [s for s in all_series
                  if s.get("frequency") == "daily" and s.get("tags") == ["Daily temperature"]]
    highs = [s for s in daily_temp
             if s["ticker"].startswith("KXHIGH")
             and ("high" in s.get("title", "").lower() or "max" in s.get("title", "").lower())]

    by_title = {}
    for s in highs:
        by_title.setdefault(s["title"], []).append(s)
    final = [max(group, key=lambda s: s.get("volume_fp") or 0) for group in by_title.values()]

    return [s for s in final if s["ticker"] not in AMBIGUOUS_DUPLICATE_TICKERS]


def summarize_volume(markets: list[dict]) -> None:
    if not markets:
        print("No markets found — stop here, something's wrong with the query.")
        return

    close_times = sorted(
        datetime.fromisoformat(m["close_time"].replace("Z", "+00:00"))
        for m in markets if m.get("close_time")
    )

    span_days = (close_times[-1] - close_times[0]).days
    results = Counter(m.get("result") for m in markets)

    print(f"\n--- VOLUME SUMMARY ---")
    print(f"Total settled markets: {len(markets)}")
    print(f"Earliest close_time:   {close_times[0]}")
    print(f"Latest close_time:     {close_times[-1]}")
    print(f"Date span:             {span_days} days")
    print(f"Result breakdown:      {dict(results)}")
    print(f"90-day threshold met:  {'YES' if span_days >= 90 else 'NO'}")


def compute_horizon_ts(close_time_str: str, horizon_hours: int = 24) -> int:
    close_dt = datetime.fromisoformat(close_time_str.replace("Z", "+00:00"))
    return int(close_dt.timestamp()) - horizon_hours * 3600





def select_candle_at_horizon(candlesticks: list[dict], target_ts: int) -> dict | None:
    """Last candle ending at or before target_ts. Never after (no look-ahead)."""
    valid = [c for c in candlesticks if c["end_period_ts"] <= target_ts]
    if not valid:
        return None
    return max(valid, key=lambda c: c["end_period_ts"])


def extract_implied_prob(candle: dict) -> tuple[str | None, str]:
    """
    Return (price, source) where source tells us whether it came from an actual
    trade or had to fall back to the bid/ask quote midpoint.
    Some hours have no trades at all -> candle['price'] fields are missing.
    """
    price_block = candle.get("price", {})
    if "close_dollars" in price_block:
        return price_block["close_dollars"], "trade"

    bid = candle.get("yes_bid", {}).get("close_dollars")
    ask = candle.get("yes_ask", {}).get("close_dollars")
    if bid is not None and ask is not None:
        midpoint = (float(bid) + float(ask)) / 2
        return f"{midpoint:.4f}", "bid_ask_midpoint"

    return None, "no_data"


def sample_pairing_check(client: KalshiAPIclient, series_ticker: str, markets: list[dict], sample_size: int = 20) -> None:
    """
    Try the full price/outcome pairing on a handful of real markets.
    We're checking for breakage, not building the real dataset yet.
    """
    print(f"\n--- SAMPLE PAIRING CHECK (n={min(sample_size, len(markets))}) ---")
    successes, empties, no_valid_candle = 0, 0, 0
    source_counts = Counter()

    for m in markets[:sample_size]:
        ticker = m["ticker"]
        target_ts = compute_horizon_ts(m["close_time"])
        candles = client.fetch_candlesticks(series_ticker, ticker, target_ts)

        if not candles:
            print(f"  {ticker}: EMPTY response")
            empties += 1
            time.sleep(0.2)
            continue

        candle = select_candle_at_horizon(candles, target_ts)
        if candle is None:
            print(f"  {ticker}: candles exist but none at/before target_ts")
            no_valid_candle += 1
            time.sleep(0.2)
            continue

        implied_prob, source = extract_implied_prob(candle)
        outcome = m.get("result")
        print(f"  {ticker}: implied_prob={implied_prob}  outcome={outcome}  source={source}")
        source_counts[source] += 1
        successes += 1
        time.sleep(0.2)

    print(f"\nSuccesses: {successes} | Empty responses: {empties} | No valid candle: {no_valid_candle}")
    print(f"Price source breakdown: {dict(source_counts)}")

def build_full_dataset(client: KalshiAPIclient, series_ticker: str, markets: list[dict], city_tag: str = None) -> list[dict]:
    """
    Run the pairing logic across every settled market.
    Returns one dict per successfully-paired market: date, ticker, event_ticker,
    implied_prob, result, source, open_interest, liquid (bool), city.
    """
    rows = []
    for i, m in enumerate(markets):
        ticker = m["ticker"]
        target_ts = compute_horizon_ts(m["close_time"])
        candles = client.fetch_candlesticks(series_ticker, ticker, target_ts)
        candle = select_candle_at_horizon(candles, target_ts) if candles else None

        if candle is None:
            time.sleep(0.15)
            continue

        implied_prob, source = extract_implied_prob(candle)
        if implied_prob is None:
            time.sleep(0.15)
            continue

        open_interest = float(candle.get("open_interest_fp", 0))
        close_date = m["close_time"][:10]
        
        rows.append({
            "date": close_date,
            "ticker": ticker,
            "event_ticker": m.get("event_ticker"),
            "implied_prob": float(implied_prob),
            "result": m.get("result"),
            "source": source,
            "open_interest": open_interest,
            "liquid": open_interest >= MIN_OPEN_INTEREST,
            "city": city_tag or series_ticker,
        })

        if (i + 1) % 50 == 0:
            print(f"  [{series_ticker}] processed {i + 1}/{len(markets)}...")
        time.sleep(0.15)

    return rows


def build_multi_city_dataset(client: KalshiAPIclient, series_tickers: list[str]) -> list[dict]:
    """Repeat the full pipeline across several cities, tagging each row by city."""
    all_rows = []
    for series_ticker in series_tickers:
        print(f"\n=== {series_ticker} ===")
        markets = client.fetch_all_settled_markets(series_ticker)
        
        print(f"  {len(markets)} settled markets found")
        rows = build_full_dataset(client, series_ticker, markets, city_tag=series_ticker)
        all_rows.extend(rows)
    return all_rows

client = KalshiAPIclient(BASE_URL)
all_series = client.get_series("Climate and Weather")
city_series = filter_daily_high_temp_series(all_series)
city_tickers = [s["ticker"] for s in city_series]

rows = build_multi_city_dataset(client, city_tickers)
__import__("IPython").embed()


print(f"Historical cutoff:{client.get_historical_cutoff()}")
