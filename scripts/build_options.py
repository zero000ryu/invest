#!/usr/bin/env python3
"""Option chains (market bid / ask / last / IV / open interest) for the options page.

Layout, one folder per ticker so the page only downloads the expiry you look at:
  data/options/<SYMBOL>/index.json        {symbol, price, asOf, expiries: [{exp, kind, n, asOf}]}
  data/options/<SYMBOL>/<YYYY-MM-DD>.json {exp, asOf, price, calls: [[strike, bid, ask, last, iv, oi, vol]], puts: [...]}
  data/options/index.json                 {updatedAt, symbols}

Expiries kept (at most MAX_EXP): the next weeklies within 3 weeks, every monthly (third Friday) within a year,
and every expiry from one year out to MAX_DTE (LEAPS). All listed strikes are kept.

  python scripts/build_options.py --all        # every expiry of every ticker in data/stocks.json (after the close)
  python scripts/build_options.py --intraday   # expiries within INTRADAY_DTE days, only while US markets are open

The workflow pushes data/options to the `options-data` branch as a single commit, so history does not grow,
and the Pages deploy copies it next to the page. Yahoo Finance option quotes are delayed about 15 minutes.
"""
import argparse, concurrent.futures as cf, datetime as dt, json, math, os, re, shutil, sys, threading, time
from zoneinfo import ZoneInfo

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, 'data')
OUT = os.path.join(DATA, 'options')
EXTRA = os.path.join(DATA, 'options-intraday.txt')
WEEKLY_DAYS, MAX_WEEKLY = 21, 5   # near-term expiries
MAX_DTE, MAX_EXP = 1100, 24        # LEAPS out to about three years
INTRADAY_DTE = 45                  # refreshed every 30 minutes during the session
NY = ZoneInfo('America/New_York')
RATE = 8            # Yahoo requests per second across all threads; about 2,400 in a minute got rate limited
COOLDOWN = 60       # seconds every thread waits after a "Too Many Requests"
RETRIES = 5


class Limiter:
    """Spaces requests out across threads and pauses all of them after a rate-limit answer."""
    def __init__(self, rate):
        self.gap, self.lock, self.next, self.pause_until = 1 / rate, threading.Lock(), 0.0, 0.0

    def wait(self):
        with self.lock:
            now = time.monotonic()
            start = max(now, self.next, self.pause_until)
            self.next = start + self.gap
        time.sleep(max(0, start - time.monotonic()))

    def cool_down(self):
        with self.lock:
            self.pause_until = max(self.pause_until, time.monotonic() + COOLDOWN)


LIMIT = Limiter(RATE)


def rate_limited(err):
    return 'too many requests' in str(err).lower() or 'rate limit' in str(err).lower() or type(err).__name__ == 'YFRateLimitError'


def call(fn, *args):
    """One Yahoo request with pacing. Rate limits pause every thread and retry up to RETRIES times;
    any other error is retried once after a short wait (a bad ticker must not stall the run)."""
    other = 0
    for attempt in range(RETRIES):
        LIMIT.wait()
        try:
            return fn(*args)
        except Exception as err:
            if rate_limited(err) and attempt < RETRIES - 1:
                LIMIT.cool_down()
                continue
            other += 1
            if other > 1 or attempt == RETRIES - 1:
                raise
            time.sleep(2)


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
    return now.weekday() < 5 and dt.time(9, 30) <= now.time() <= dt.time(16, 20)


def third_friday(y, m):
    d = dt.date(y, m, 15)
    return d + dt.timedelta(days=(4 - d.weekday()) % 7)


def monthlies(dates):
    """Standard monthly expiries: the third Friday, or the Thursday before it when that Friday is a holiday."""
    have, out = set(dates), set()
    for y, m in {(d.year, d.month) for d in dates}:
        f = third_friday(y, m)
        if f in have:
            out.add(f)
        elif f - dt.timedelta(days=1) in have:
            out.add(f - dt.timedelta(days=1))
    return out


def pick_expiries(expiries, today):
    """[(dte, 'YYYY-MM-DD', kind)] with kind weekly / monthly / leaps."""
    dates = sorted({dt.date.fromisoformat(e) for e in expiries if (dt.date.fromisoformat(e) - today).days >= 0})
    monthly = monthlies(dates)
    is_monthly = monthly.__contains__
    out = []
    # near term: the very next expiry, then Friday weeklies (tickers with daily expiries would otherwise fill this up)
    soon = [d for d in dates if (d - today).days <= WEEKLY_DAYS]
    weekly = sorted(set(soon[:1] + [d for d in soon if d.weekday() == 4 or d in monthly]))[:MAX_WEEKLY]
    for d in dates:
        dte = (d - today).days
        if dte > MAX_DTE:
            break
        if d in weekly:
            kind = 'monthly' if is_monthly(d) else 'weekly'
        elif dte <= 365:
            if not is_monthly(d):
                continue
            kind = 'monthly'
        else:
            kind = 'leaps'
        out.append((dte, d.isoformat(), kind))
    if len(out) > MAX_EXP:  # keep the near ones and spread the rest
        near, far = out[:MAX_EXP // 2], out[MAX_EXP // 2:]
        step = len(far) / (MAX_EXP - len(near))
        out = near + [far[int(i * step)] for i in range(MAX_EXP - len(near))]
    return out


def rows(df):
    out = []
    for r in df.itertuples(index=False):
        k = num(r.strike)
        if k is None:
            continue
        iv = num(getattr(r, 'impliedVolatility', None), 4)
        out.append([k, num(r.bid), num(r.ask), num(r.lastPrice),
                    round(iv * 100, 1) if iv and 0.005 < iv < 5 else None,
                    int(r.openInterest) if num(getattr(r, 'openInterest', None)) else 0,
                    int(r.volume) if num(getattr(r, 'volume', None)) else 0])
    return out


def write_json(path, obj):
    with open(path + '.tmp', 'w', encoding='utf-8') as fh:
        json.dump(obj, fh, ensure_ascii=False, separators=(',', ':'))
    os.replace(path + '.tmp', path)


def read_json(path):
    try:
        with open(path, encoding='utf-8') as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def update_ticker(t, intraday):
    """Fetch this ticker's expiries and write its folder. Returns the number of expiry files written."""
    import yfinance as yf
    tk = yf.Ticker(yf_symbol(t))
    today = dt.datetime.now(NY).date()
    picked = pick_expiries(call(lambda: tk.options) or (), today)
    if not picked:
        return 0
    folder = os.path.join(OUT, t)
    os.makedirs(folder, exist_ok=True)
    old = read_json(os.path.join(folder, 'index.json')) or {}
    old_by = {e['exp']: e for e in old.get('expiries', [])}
    now = dt.datetime.now(dt.timezone.utc).isoformat(timespec='minutes')
    price, entries, written = old.get('price'), [], 0
    for dte, exp, kind in picked:
        path = os.path.join(folder, f'{exp}.json')
        if intraday and dte > INTRADAY_DTE:  # far expiries: keep the after-close file
            if exp in old_by and os.path.exists(path):
                entries.append({**old_by[exp], 'kind': kind})
            continue
        try:
            ch = call(tk.option_chain, exp)
        except Exception as err:  # keep this expiry's last file rather than lose it
            print(f'  {t} {exp}: {err}', file=sys.stderr)
            if exp in old_by and os.path.exists(path):
                entries.append({**old_by[exp], 'kind': kind})
            continue
        und = getattr(ch, 'underlying', None) or {}
        p = num(und.get('regularMarketPrice'))
        if p:
            price = p
        calls, puts = rows(ch.calls), rows(ch.puts)
        if not calls and not puts:
            continue
        write_json(path, {'exp': exp, 'asOf': now, 'price': price, 'calls': calls, 'puts': puts})
        entries.append({'exp': exp, 'kind': kind, 'n': len({r[0] for r in calls} | {r[0] for r in puts}), 'asOf': now})
        written += 1
    keep = {e['exp'] for e in entries}
    for f in os.listdir(folder):  # expired or no longer picked
        if re.fullmatch(r'\d{4}-\d{2}-\d{2}\.json', f) and f[:-5] not in keep:
            os.remove(os.path.join(folder, f))
    if entries:
        write_json(os.path.join(folder, 'index.json'),
                   {'symbol': t, 'price': price, 'asOf': now, 'expiries': sorted(entries, key=lambda e: e['exp'])})
    return written


def tickers_all():
    with open(os.path.join(DATA, 'stocks.json'), encoding='utf-8') as f:
        out = [it['symbol'] for it in json.load(f)['items']]
    if os.path.exists(EXTRA):
        for line in open(EXTRA, encoding='utf-8'):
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
    tickers = [t.strip().upper() for t in a.only.split(',') if t.strip()] if a.only else tickers_all()
    os.makedirs(OUT, exist_ok=True)
    for f in os.listdir(OUT):  # files from the old one-file-per-ticker layout
        if f.endswith('.json') and f != 'index.json':
            os.remove(os.path.join(OUT, f))
    print(f'{len(tickers)} tickers, {"intraday" if a.intraday else "all expiries"}')
    ok = files = none = 0
    failed = []
    with cf.ThreadPoolExecutor(a.workers) as ex:
        futs = {ex.submit(update_ticker, t, a.intraday): t for t in tickers}
        for n, f in enumerate(cf.as_completed(futs), 1):
            t = futs[f]
            try:
                w = f.result()
            except Exception as e:  # keep this ticker's previous files
                failed.append(t)
                print(f'  {t}: {e}', file=sys.stderr)
                continue
            if w:
                ok += 1
                files += w
            else:
                none += 1
            if n % 100 == 0:
                print(f'  {n}/{len(tickers)}')
    symbols = sorted(d for d in os.listdir(OUT) if os.path.isfile(os.path.join(OUT, d, 'index.json')))
    if not a.only:  # tickers dropped from the universe
        for d in os.listdir(OUT):
            if os.path.isdir(os.path.join(OUT, d)) and d not in tickers:
                shutil.rmtree(os.path.join(OUT, d))
        symbols = [s for s in symbols if s in tickers]
    write_json(os.path.join(OUT, 'index.json'),
               {'updatedAt': dt.datetime.now(dt.timezone.utc).isoformat(timespec='minutes'), 'symbols': symbols})
    print(f'tickers updated: {ok} ({files} expiry files), without options: {none}, failed: {len(failed)} {failed[:20]}')
    if tickers and ok == 0 and failed:
        sys.exit('no chain could be fetched')


if __name__ == '__main__':
    main()
