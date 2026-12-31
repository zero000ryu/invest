#!/usr/bin/env python3
"""Intraday stock quotes for the page: price, change, volume and the best bid / ask with their sizes.

Writes data/options/quotes.json (published with the option chains on the `options-data` branch, so main
history does not grow). The page lays these over the after-close data in data/stocks.json.

Yahoo Finance quotes are delayed (about 15 minutes). Only the best bid and best ask are available
(Level 1); the full order book (all pending orders) needs paid Level 2 data.

  python scripts/build_quotes.py            # every ticker in data/stocks.json
  python scripts/build_quotes.py --only AAPL,MSFT
"""
import argparse, concurrent.futures as cf, datetime as dt, json, math, os, sys, threading, time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, 'data')
OUT = os.path.join(DATA, 'options', 'quotes.json')
RATE = 8  # requests per second across threads


class Limiter:
    def __init__(self, rate):
        self.gap, self.lock, self.next, self.pause_until = 1 / rate, threading.Lock(), 0.0, 0.0

    def wait(self):
        with self.lock:
            start = max(time.monotonic(), self.next, self.pause_until)
            self.next = start + self.gap
        time.sleep(max(0, start - time.monotonic()))

    def cool_down(self, seconds=60):
        with self.lock:
            self.pause_until = max(self.pause_until, time.monotonic() + seconds)


LIMIT = Limiter(RATE)


def num(v, nd=2):
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(v) or math.isinf(v) else round(v, nd)


def quote(t):
    import yfinance as yf
    for attempt in range(5):
        LIMIT.wait()
        try:
            i = yf.Ticker(t.replace('.', '-')).info or {}
            break
        except Exception as err:
            if attempt < 4 and ('too many requests' in str(err).lower() or 'rate limit' in str(err).lower()):
                LIMIT.cool_down()
                continue
            raise
    price = num(i.get('regularMarketPrice') or i.get('currentPrice'))
    if not price:
        return None
    prev = num(i.get('regularMarketPreviousClose') or i.get('previousClose'))
    q = {'price': price, 'chg1d': round((price / prev - 1) * 100, 2) if prev else None,
         'volume': i.get('regularMarketVolume') or i.get('volume'),
         'bid': num(i.get('bid')), 'ask': num(i.get('ask')), 'bidSize': i.get('bidSize'), 'askSize': i.get('askSize'),
         't': (dt.datetime.fromtimestamp(i['regularMarketTime'], dt.timezone.utc).isoformat(timespec='minutes')
               if isinstance(i.get('regularMarketTime'), (int, float)) else None)}
    if q['volume'] and i.get('averageVolume'):
        q['relVol'] = round(q['volume'] / i['averageVolume'], 2)
    return {k: v for k, v in q.items() if v is not None}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--only', default='')
    ap.add_argument('--workers', type=int, default=4)
    a = ap.parse_args()
    if a.only:
        tickers = [t.strip().upper() for t in a.only.split(',') if t.strip()]
    else:
        with open(os.path.join(DATA, 'stocks.json'), encoding='utf-8') as f:
            tickers = [it['symbol'] for it in json.load(f)['items']]
    try:
        with open(OUT, encoding='utf-8') as f:
            quotes = json.load(f).get('quotes', {})
    except (OSError, ValueError):
        quotes = {}
    ok, failed = 0, []
    with cf.ThreadPoolExecutor(a.workers) as ex:
        futs = {ex.submit(quote, t): t for t in tickers}
        for f in cf.as_completed(futs):
            t = futs[f]
            try:
                q = f.result()
            except Exception as e:  # keep the previous quote
                failed.append(t)
                print(f'  {t}: {e}', file=sys.stderr)
                continue
            if q:
                quotes[t] = q
                ok += 1
    quotes = {t: q for t, q in quotes.items() if t in tickers}
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT + '.tmp', 'w', encoding='utf-8') as f:
        json.dump({'asOf': dt.datetime.now(dt.timezone.utc).isoformat(timespec='minutes'), 'quotes': quotes}, f,
                  separators=(',', ':'))
    os.replace(OUT + '.tmp', OUT)
    print(f'quotes: {ok} updated, {len(failed)} failed {failed[:20]}')
    if tickers and ok == 0 and failed:
        sys.exit('no quote could be fetched')


if __name__ == '__main__':
    main()
