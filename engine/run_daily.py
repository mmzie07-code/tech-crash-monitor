"""Run once per day after US close. Writes data/latest.json and appends data/history.json."""
import importlib, json, os, signal, socket, sys, time, datetime as dt
sys.path.insert(0, os.path.dirname(__file__))
from checks import load_data, run_all
import aiwatch, crypto, currencies, economy, oil, world, markets, brief, calendar_feed, outlook, quotes, earnings, universe, history, recaps, fundamentals, snapshots, ipos, overlooked, housing, about

DATA = os.path.join(os.path.dirname(__file__), "..", "data")


# A data source that trickles or hangs used to stall the whole nightly run (one night it hit GitHub's 6-hour limit and nothing was saved).
# Every step now has a time budget: past it, the step fails like any other error, keeps last night's file, and the run carries on.
class StepTimeout(BaseException):   # BaseException so the broad `except Exception` retry loops inside a step can't swallow it
    pass


def _alarm(*_):
    raise StepTimeout()


def bounded(module, fn, seconds):
    orig = getattr(module, fn)
    name = "%s.%s" % (module.__name__, fn)

    def run(*a, **k):
        t0 = time.time()
        signal.signal(signal.SIGALRM, _alarm)
        signal.alarm(seconds)
        try:
            return orig(*a, **k)
        except StepTimeout:
            raise RuntimeError("%s timed out after %ds" % (name, seconds))
        finally:
            signal.alarm(0)
            print("step %s: %.0fs" % (name, time.time() - t0))
    setattr(module, fn, run)


def add_time_limits():
    socket.setdefaulttimeout(30)   # for any request that didn't set its own
    for mod, fn, seconds in STEPS:
        try:
            bounded(importlib.import_module(mod), fn, seconds)
        except Exception as e:
            print("no time limit for %s.%s: %s" % (mod, fn, e))


STEPS = [("universe", "build", 900), ("history", "main", 1200), ("fundamentals", "build", 900), ("snapshots", "main", 900), ("about", "main", 900), ("earnings", "build", 600),
         ("quotes", "build", 600), ("housing", "build", 600), ("overlooked", "build", 600), ("ipos", "build", 300), ("calendar_feed", "build", 300), ("outlook", "build", 300),
         ("recaps", "build", 600), ("markets", "build", 600), ("crypto", "build", 300), ("economy", "build", 600), ("oil", "build", 300), ("currencies", "build", 600),
         ("currencies", "build_dollar100", 300), ("world", "build", 900), ("brief", "build", 300), ("aiwatch", "build", 900), ("ai_outlook", "run", 900), ("smallcaps", "refresh", 1800),
         ("mscore", "main", 900), ("worldmix", "build", 600), ("worldmacro", "build", 600), ("snap", "update", 900)]


def level(score):
    return "Low" if score < 25 else "Elevated" if score < 50 else "High" if score < 75 else "Severe"


def summarize(checks):
    known = [c for c in checks if c["status"] != "unknown"]

    def sc(group=None):
        # stretch = fragility, unweighted (it can't be timed); overall/trigger = weighted by backtest evidence
        k = [c for c in known if (group is None or c["group"] == group) and (c["weight"] > 0 or group == "stretch")]
        wt = (lambda c: 1) if group == "stretch" else (lambda c: c["weight"])
        w = sum(wt(c) for c in k)
        return round(100 * sum(wt(c) for c in k if c["status"] == "warn") / w) if w else None
    return dict(score=sc(), stretch=sc("stretch"), trigger=sc("trigger"),
                warnings=sum(c["status"] == "warn" for c in known), evaluated=len(known), total=len(checks))


def morning():
    """Early-morning refresh: only the pieces that change overnight (after-close earnings results, today's calendar, recaps). Market numbers stay as of last night's close."""
    for name, path, make, fmt in (("earnings", "earnings.json", earnings.build, dict(indent=1)), ("ipos", "ipos.json", ipos.build, dict(indent=1)),
                                  ("calendar", "calendar.json", calendar_feed.build, dict(indent=1)), ("outlook", "outlook.json", outlook.build, dict(indent=1))):
        try:
            json.dump(make(), open(os.path.join(DATA, path), "w"), **fmt)
            print(name, "written")
        except Exception as e:
            print(name, "failed:", e)
    try:
        rc, tried, done = recaps.build()
        json.dump(rc, open(os.path.join(DATA, "recaps.json"), "w"), indent=1)
        print("recaps written (%d new)" % done)
    except Exception as e:
        print("recaps failed:", e)
    write_crypto()
    write_economy()
    write_oil()
    try:   # the AI Watch Index changes with filings and credit data, so it is refreshed before the open too
        write_ai(run_all(load_data()))
    except Exception as e:
        print("ai refresh failed:", e)


def write_ai(checks):
    """The AI Watch Index (data/aiwatch.json) and its headline numbers in latest.json. Keeps the previous files if anything fails."""
    try:
        try:
            import mfeatures
            F2 = mfeatures.index_frame(refresh_days=0)
        except Exception as e:
            print("long-history features unavailable:", e); F2 = None
        r = aiwatch.build(checks, F2)
        json.dump(r, open(os.path.join(DATA, "aiwatch.json"), "w"), separators=(",", ":"))
        lp = os.path.join(DATA, "latest.json"); snap = json.load(open(lp))
        snap.update(ai_heat=r["heat"], ai_health=r["health"], ai_zone=r["zone"], ai_indicators=r["coverage"]["n"], ai_updated=r["generated"])
        json.dump(snap, open(lp, "w"), indent=1)
        print("ai index written: health %s (%s), %d indicators" % (r["health"], r["zone"], r["coverage"]["n"]))
        try:
            import ai_outlook
            o = ai_outlook.run(F2, ai=r)
            json.dump(o, open(os.path.join(DATA, "ai_outlook.json"), "w"), separators=(",", ":"))
            print("ai outlook written: P(15%% fall in 60d) %s" % o["crash"]["ens15"])
        except Exception as e:
            print("ai outlook failed:", e)
    except Exception as e:
        print("ai index failed:", e)


def write_forecasts():
    """Volatility ranges and odds for every price on the site, earnings reaction bands, and economy forecasts. Each keeps its previous file if it fails.
    First refreshes a rotating batch of smaller companies' volatility (data/small.json), then runs the AI-run practice portfolios on the new prices."""
    try:
        import smallcaps
        smallcaps.refresh(max_n=700, budget_s=1200)
    except Exception as e:
        print("small-company refresh failed:", e)
    for name in ("forecast", "econ_forecast", "ai_fund"):
        try:
            __import__(name).main()
        except Exception as e:
            print(name, "failed:", e)


def write_model():
    """Score the trained crash-risk models (data/model/model.json) on today's data. Keeps yesterday's files if anything fails."""
    try:
        import mscore
        mscore.main()
        print("model scored")
    except Exception as e:
        print("model scoring failed:", e)


def write_mix():
    """Who makes goods and food and who spends (data/world/mix.json). World Bank figures change once a year, so refreshed monthly. Keeps the old file if it fails."""
    p = os.path.join(DATA, "world", "mix.json")
    try:
        if os.path.exists(p) and (dt.datetime.now().timestamp() - os.path.getmtime(p)) < 25 * 86400:
            return
        import worldmix
        json.dump(worldmix.build(), open(p, "w"), separators=(",", ":"))
        print("producer/consumer mix written")
    except Exception as e:
        print("mix failed:", e)


def write_macro():
    """Debt, inflation, rates, remittances, internet use, high-tech exports (data/world/macro.json). Yearly figures, so refreshed monthly. Keeps the old file if it fails."""
    p = os.path.join(DATA, "world", "macro.json")
    try:
        if os.path.exists(p) and (dt.datetime.now().timestamp() - os.path.getmtime(p)) < 25 * 86400:
            return
        import worldmacro
        worldmacro.build()
    except Exception as e:
        print("macro failed:", e)


def write_oil():
    try:
        json.dump(oil.build(), open(os.path.join(DATA, "oil.json"), "w"), separators=(",", ":"))
        print("oil written")
    except Exception as e:
        print("oil failed:", e)


def write_economy():
    try:
        json.dump(economy.build(), open(os.path.join(DATA, "economy.json"), "w"), separators=(",", ":"))
        print("economy written")
    except Exception as e:
        print("economy failed:", e)


def write_crypto():
    try:
        json.dump(crypto.build(), open(os.path.join(DATA, "crypto.json"), "w"), separators=(",", ":"))
        print("crypto written")
    except Exception as e:
        print("crypto failed:", e)


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "morning":
        return morning()
    d = load_data()
    checks = run_all(d)
    s = summarize(checks)
    q = d["QQQ"]
    snap = dict(date=q[-1][0], generated=dt.datetime.utcnow().isoformat() + "Z", level=level(s["score"]), health=100 - s["score"],
                **s, checks=checks, qqq_last=round(q[-1][1], 2),
                qqq_series=[[x, round(c, 2)] for x, c in q[-250:]],
                disclaimer="Educational analysis only. Not investment advice. Past signals do not predict future returns.")
    os.makedirs(DATA, exist_ok=True)
    json.dump(snap, open(os.path.join(DATA, "latest.json"), "w"), indent=1)
    hp = os.path.join(DATA, "history.json")
    hist = json.load(open(hp)) if os.path.exists(hp) else []
    hist = [h for h in hist if h["date"] != snap["date"]] + [dict(
        date=snap["date"], score=s["score"], health=100 - s["score"], stretch=s["stretch"], trigger=s["trigger"], level=snap["level"])]
    json.dump(hist, open(hp, "w"), indent=1)
    try:
        mk = markets.build()
        json.dump(mk, open(os.path.join(DATA, "markets.json"), "w"), indent=1)
        print("markets: %s" % {k: len(v) for k, v in mk.items() if isinstance(v, list)})
    except Exception as e:
        print("markets snapshot failed:", e)
    try:
        sec, srch = universe.build()
        json.dump(sec, open(os.path.join(DATA, "sectors.json"), "w"), separators=(",", ":"))
        json.dump(srch, open(os.path.join(DATA, "search.json"), "w"), separators=(",", ":"))
        print("sectors + search written")
    except Exception as e:
        print("universe failed:", e)
    try:   # works from last night's stock list, so an unreachable screener doesn't also stop the price history
        history.main()
    except Exception as e:
        print("history failed:", e)
    try:
        fo, missing, bs = fundamentals.build()
        json.dump(fo, open(os.path.join(DATA, "fundamentals.json"), "w"), separators=(",", ":"))
        if bs.get("stocks"):
            json.dump(bs, open(os.path.join(DATA, "balance.json"), "w"), separators=(",", ":"))
        print("fundamentals written: %d companies" % len(fo["stocks"]))
    except Exception as e:
        print("fundamentals failed:", e)
    try:
        snapshots.main()
    except Exception as e:
        print("snapshots failed:", e)
    try:
        about.main()
    except Exception as e:
        print("about failed:", e)
    try:
        json.dump(earnings.build(), open(os.path.join(DATA, "earnings.json"), "w"), indent=1)
        print("earnings written")
    except Exception as e:
        print("earnings failed:", e)
    try:
        json.dump(quotes.build(), open(os.path.join(DATA, "quotes.json"), "w"), separators=(",", ":"))
        print("quotes written")
    except Exception as e:
        print("quotes failed:", e)
    try:
        json.dump(housing.build(), open(os.path.join(DATA, "housing.json"), "w"), separators=(",", ":"))
        print("housing written")
    except Exception as e:
        print("housing failed:", e)
    try:
        json.dump(overlooked.build(), open(os.path.join(DATA, "overlooked.json"), "w"), separators=(",", ":"))
        print("overlooked written")
    except Exception as e:
        print("overlooked failed:", e)
    try:
        json.dump(ipos.build(), open(os.path.join(DATA, "ipos.json"), "w"), indent=1)
        print("ipos written")
    except Exception as e:
        print("ipos failed:", e)
    try:
        json.dump(calendar_feed.build(), open(os.path.join(DATA, "calendar.json"), "w"), indent=1)
        print("calendar written")
    except Exception as e:
        print("calendar failed:", e)
    try:
        json.dump(outlook.build(), open(os.path.join(DATA, "outlook.json"), "w"), indent=1)
        print("outlook written")
    except Exception as e:
        print("outlook failed:", e)
    try:
        rc, tried, done = recaps.build()
        json.dump(rc, open(os.path.join(DATA, "recaps.json"), "w"), indent=1)
        print("recaps written (%d new)" % done)
    except Exception as e:
        print("recaps failed:", e)
    write_crypto()
    write_economy()
    write_oil()
    write_mix()
    write_macro()
    write_model()
    write_ai(checks)
    write_forecasts()
    try:
        json.dump(currencies.build(), open(os.path.join(DATA, "currencies.json"), "w"), separators=(",", ":"))
        print("currencies written")
    except Exception as e:
        print("currencies failed:", e)
    try:
        w, ws = world.build()
        os.makedirs(os.path.join(DATA, "world"), exist_ok=True)
        json.dump(w, open(os.path.join(DATA, "world", "world.json"), "w"), separators=(",", ":"))
        json.dump(ws, open(os.path.join(DATA, "world", "world-series.json"), "w"), separators=(",", ":"))
        print("world written")
    except Exception as e:
        print("world failed:", e)
    try:
        json.dump(currencies.build_dollar100(), open(os.path.join(DATA, "dollar100.json"), "w"), separators=(",", ":"))
        print("dollar100 written")
    except Exception as e:
        print("dollar100 failed:", e)
    try:
        json.dump(brief.build(), open(os.path.join(DATA, "brief.json"), "w"), indent=1)
        print("brief written")
    except Exception as e:
        print("brief failed:", e)
    print("%s  score=%s (%s)  stretch=%s trigger=%s  %d/%d warnings" % (
        snap["date"], s["score"], snap["level"], s["stretch"], s["trigger"], s["warnings"], s["evaluated"]))
    for c in checks:
        print("  #%-2d %-8s %-7s %s" % (c["id"], c["status"].upper(), c["group"], c["detail"]))


if __name__ == "__main__":
    add_time_limits()
    main()
