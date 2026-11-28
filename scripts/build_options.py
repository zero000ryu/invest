#!/usr/bin/env python3
"""Option chains (market bid / ask / last / IV / open interest) for the options page.

Writes one small file per ticker, data/options/<SYMBOL>.json, with up to four expiries between
5 and 75 days out and strikes within +-50% of the stock price. The files are not committed to main:
the workflow pushes them to the `options-data` branch as a single commit (so history does not grow)
and the Pages deploy copies them next to the page.

  python scripts/build_options.py --all            # every ticker in data/stocks.json (after the close)
  python scripts/build_options.py --intraday       # same tickers plus data/options-intraday.txt, only while US markets are open

Yahoo Finance option quotes are delayed (about 15 minutes).
"""
import argparse, concurrent.futures as cf, datetime as dt, json, math, os, sys, time
from zoneinfo import ZoneInfo

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, 'data')
OUT = os.path.join(DATA, 'options')
INTRADAY = os.path.join(DATA, 'options-intraday.txt')
MIN_DTE, MAX_DTE, MAX_EXP = 5, 75, 4
BAND = 0.50          # strikes kept: within +-50% of the stock price (deep OTM puts for hedges, far calls for covered calls)
NY = ZoneInfo('America/New_York')


def yf_symbol(t):
    return t.replace('.', '-')


def num(v, nd=2):
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(v) or math.isinf(v) else round(v, nd)


def market_open(now=None):
    now = (now or dt.datetime.now(dt.timezone.utc)).astimezone(NY)
    # regular session plus a few minutes for delayed quotes to settle; exchange holidays just give an unchanged chain
    return now.weekday() < 5 and dt.time(9, 30) <= now.time() <= dt.time(16, 20)


def pick_expiries(expiries, today):
    """Up to MAX_EXP expiries between MIN_DTE and MAX_DTE days: the nearest, ~2 weeks, ~1 month, ~2 months."""
    cands = []
    for e in expiries:
        d = (dt.date.fromisoformat(e) - today).days
        if MIN_DTE <= d <= MAX_DTE:
            cands.append((d, e))
    if len(cands) <= MAX_EXP:
        return cands
    chosen = []
    for target in (7, 14, 30, 60):
        best = min((c for c in cands if c not in chosen), key=lambda c: abs(c[0] - target), default=None)
        if best:
            chosen.append(best)
    return sorted(set(chosen))


def rows(df, lo, hi):
    out = []
    for r in df.itertuples(index=False):
        k = num(r.strike)
        if k is None or not lo <= k <= hi:
            continue
        iv = num(getattr(r, 'impliedVolatility', None), 4)
        out.append([k, num(r.bid), num(r.ask), num(r.lastPrice),
                    round(iv * 100, 1) if iv and 0.005 < iv < 5 else None,
                    int(r.openInterest) if num(getattr(r, 'openInterest', None)) else 0,
                    int(r.volume) if num(getattr(r, 'volume', None)) else 0])
    return out


def chain(t):
    import yfinance as yf
    tk = yf.Ticker(yf_symbol(t))
    today = dt.datetime.now(NY).date()
    exps = pick_expiries(tk.options or (), today)
    if not exps:
        return None
    price, out = None, []
    for d, e in exps:
        for attempt in range(3):
            try:
                ch = tk.option_chain(e)
                break
            except Exception as err:
                if attempt == 2:
                    raise
                time.sleep(3 * (attempt + 1))
        und = getattr(ch, 'underlying', None) or {}
        price = price or num(und.get('regularMarketPrice'))
        if not price:  # fall back to the strike where calls and puts cost the same
            both = ch.calls.merge(ch.puts, on='strike', suffixes=('_c', '_p'))
            if len(both):
                price = num(both.iloc[(both['lastPrice_c'] - both['lastPrice_p']).abs().argsort()[:1]]['strike'].iloc[0])
        if not price:
            continue
        lo, hi = price * (1 - BAND), price * (1 + BAND)
        out.append({'exp': e, 'dte': d, 'calls': rows(ch.calls, lo, hi), 'puts': rows(ch.puts, lo, hi)})
    if not out:
        return None
    return {'symbol': t, 'price': price, 'asOf': dt.datetime.now(dt.timezone.utc).isoformat(timespec='minutes'),
            'cols': ['strike', 'bid', 'ask', 'last', 'iv', 'oi', 'vol'], 'expiries': out}


def tickers_all():
    with open(os.path.join(DATA, 'stocks.json'), encoding='utf-8') as f:
        return [it['symbol'] for it in json.load(f)['items']]


def tickers_intraday():
    out = []
    for line in open(INTRADAY, encoding='utf-8'):
        t = line.split('#')[0].strip().upper()
        if t and t not in out:
            out.append(t)
    return out


def main():
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument('--all', action='store_true')
    g.add_argument('--intraday', action='store_true')
    g.add_argument('--only', default='')
    ap.add_argument('--workers', type=int, default=4)
    ap.add_argument('--force', action='store_true', help='run --intraday even when the market is closed')
    a = ap.parse_args()

    if a.intraday and not a.force and not market_open():
        print('US market closed: nothing to refresh')
        return
    if a.all or a.intraday:  # every ticker in the daily data, plus any extra listed for intraday
        tickers = tickers_all()
        if os.path.exists(INTRADAY):
            tickers += [t for t in tickers_intraday() if t not in tickers]
    else:
        tickers = [t.strip().upper() for t in a.only.split(',') if t.strip()]
    os.makedirs(OUT, exist_ok=True)
    print(f'{len(tickers)} tickers')
    ok, none, failed = 0, 0, []
    with cf.ThreadPoolExecutor(a.workers) as ex:
        futs = {ex.submit(chain, t): t for t in tickers}
        for n, f in enumerate(cf.as_completed(futs), 1):
            t = futs[f]
            try:
                c = f.result()
            except Exception as e:  # keep the previous file for this ticker
                failed.append(t)
                print(f'  {t}: {e}', file=sys.stderr)
                continue
            if not c:
                none += 1
                continue
            path = os.path.join(OUT, f'{t}.json')
            with open(path + '.tmp', 'w', encoding='utf-8') as fh:
                json.dump(c, fh, ensure_ascii=False, separators=(',', ':'))
            os.replace(path + '.tmp', path)
            ok += 1
            if n % 100 == 0:
                print(f'  {n}/{len(tickers)}')
    index = sorted(f[:-5] for f in os.listdir(OUT) if f.endswith('.json') and f != 'index.json')
    with open(os.path.join(OUT, 'index.json'), 'w', encoding='utf-8') as fh:
        json.dump({'updatedAt': dt.datetime.now(dt.timezone.utc).isoformat(timespec='minutes'), 'symbols': index}, fh,
                  separators=(',', ':'))
    print(f'chains written: {ok}, no listed options in range: {none}, failed: {len(failed)} {failed[:20]}')
    if tickers and ok == 0 and failed:
        sys.exit('no chain could be fetched')


if __name__ == '__main__':
    main()
