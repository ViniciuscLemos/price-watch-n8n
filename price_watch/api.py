"""Small HTTP API that n8n calls on a schedule."""

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
from flask import Flask, jsonify, render_template, request

from price_watch import steam, store

WATCHLIST = Path(os.getenv("WATCHLIST", Path(__file__).parents[1] / "watchlist.json"))
MAX_GAMES = 100


def load_watchlist(path: Path = WATCHLIST) -> dict[int, int | None]:
    """The games to watch, each with its target price in cents (None when it has none).

    In the file the target is in the store's currency, like "target": 39.90.
    """
    games = {}
    for entry in json.loads(path.read_text("utf-8")):
        if "appid" not in entry:
            raise ValueError(f"every game in {path.name} needs an appid, this one has none: {entry!r}")
        # the second line used to win in silence, so a target set on the first one was lost
        if int(entry["appid"]) in games:
            raise ValueError(f"appid {entry['appid']} is in {path.name} twice")
        target = entry.get("target")
        if target is not None and (not isinstance(target, (int, float)) or target <= 0):
            raise ValueError(f"target for {entry['appid']} must be a positive price, got {target!r}")
        games[int(entry["appid"])] = round(target * 100) if target else None
    return games


def create_app(db_path: str | None = None, fetch_prices=steam.fetch_prices,
               fetch_games=steam.fetch_games, watchlist=load_watchlist,
               fetch_wishlist=steam.fetch_wishlist, profile: str | None = None) -> Flask:
    app = Flask(__name__)
    db_path = db_path or os.getenv("DB_PATH", "price_watch.db")
    # a Steam profile (id, url or custom name) whose wishlist is watched too
    profile = profile if profile is not None else os.getenv("STEAM_PROFILE", "")

    @app.get("/health")
    def health():
        return {"ok": True}

    @app.post("/check")
    def check():
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            # a json list or string here used to crash with a 500
            body = {}
        appids = body.get("appids")
        targets = {}
        warnings = []
        if appids is None:
            watched = watchlist()
            targets = {k: v for k, v in watched.items() if v}
            appids = list(watched)
            if profile:
                try:
                    appids += [a for a in fetch_wishlist(profile) if a not in watched]
                except (steam.ProfileError, requests.RequestException) as error:
                    # the list in the file still gets checked, n8n gets told why the rest didn't
                    warnings.append(f"wishlist skipped: {error}")
        elif (not isinstance(appids, list) or not appids or len(appids) > MAX_GAMES
              or not all(isinstance(a, int) and not isinstance(a, bool) and a > 0 for a in appids)):
            return {"error": f"appids must be a list of 1 to {MAX_GAMES} Steam app ids"}, 400

        conn = store.connect(db_path)
        try:
            prices = fetch_prices(appids)
            # name and banner only for games it hasn't seen yet
            unknown = [p.appid for p in prices if not store.known(conn, p.appid)]
            ended = store.sales_ended(conn, prices)
            deals = store.record(conn, prices, fetch_games(unknown) if unknown else {}, targets)
        except requests.RequestException as error:
            # n8n shows this on the failed node, which says more than a bare 500
            return {"error": f"the Steam store didn't answer: {error}"}, 502
        finally:
            conn.close()
        return jsonify(checked=len(prices), deals=deals, sales_ended=ended, warnings=warnings)

    @app.get("/")
    def page():
        conn = store.connect(db_path)
        try:
            rows = [dict(r) for r in conn.execute("SELECT * FROM games ORDER BY discount DESC, name")]
            for row in rows:
                row["history"] = [h["price"] for h in store.history(conn, row["appid"])]
        finally:
            conn.close()
        targets = watchlist()
        games = []
        for row in rows:
            target = targets.get(row["appid"])
            games.append({
                **row,
                "price": row["final"],
                "url": steam.store_page(row["appid"]),
                "price_text": money(row["final"], row["currency"]),
                "full_text": money(row["initial"], row["currency"]),
                "lowest_text": money(row["lowest"], row["currency"]),
                "target_text": money(target, row["currency"]) if target else "",
                "sparkline": sparkline(row["history"]),
            })
        currency = rows[0]["currency"] if rows else "BRL"
        on_sale = sum(1 for g in games if g["discount"])
        # last_seen is ISO in UTC, so the biggest string is the latest check
        last_check = max((r["last_seen"] for r in rows), default="")[:16].replace("T", " ")
        return render_template("index.html", games=games, currency=currency, on_sale=on_sale,
                               last_check=last_check)

    # the user only picks a key, the SQL comes from here
    sorts = {"discount": "discount DESC, name", "price": "final, name", "name": "name"}

    @app.get("/games")
    def games():
        targets = watchlist()
        on_sale = request.args.get("on_sale", "0")
        if on_sale not in ("0", "1"):
            return {"error": "on_sale must be 0 or 1"}, 400
        # "buy now": only the ones at the lowest price this has ever seen
        at_lowest = request.args.get("at_lowest", "0")
        if at_lowest not in ("0", "1"):
            return {"error": "at_lowest must be 0 or 1"}, 400
        # "my price": only the games that reached the target set in the watchlist
        at_target = request.args.get("at_target", "0")
        if at_target not in ("0", "1"):
            return {"error": "at_target must be 0 or 1"}, 400
        sort = request.args.get("sort", "discount")
        if sort not in sorts:
            return {"error": f"sort must be one of: {', '.join(sorts)}"}, 400
        # in cents, like everything else in the API: max_price=5000 is R$ 50,00
        max_price = request.args.get("max_price", "")
        if max_price and not max_price.isdigit():
            return {"error": "max_price must be a whole number of cents"}, 400
        # "only the big sales": min_discount=50 is half price or less
        min_discount = request.args.get("min_discount", "0")
        if not min_discount.isdigit() or int(min_discount) > 100:
            return {"error": "min_discount must be a whole percent from 0 to 100"}, 400
        # part of the name, any case: q=hollow finds Hollow Knight
        q = request.args.get("q", "").strip()
        if len(q) > 100:
            return {"error": "q must have at most 100 characters"}, 400
        # % and _ are wildcards in LIKE, so they're escaped to mean themselves
        pattern = "%" + q.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        conn = store.connect(db_path)
        try:
            rows = conn.execute(
                "SELECT appid, name, currency, final AS price, initial AS full_price, discount, lowest, last_seen, "
                "final <= lowest AS at_lowest "
                "FROM games WHERE (discount > 0 OR ? = '0') AND (? = '' OR final <= CAST(? AS INTEGER)) "
                "AND discount >= ? AND lower(name) LIKE ? ESCAPE '\\' AND (final <= lowest OR ? = '0') "
                f"ORDER BY {sorts[sort]}",
                (on_sale, max_price, max_price or "0", int(min_discount), pattern, at_lowest))
            found = [with_target({**dict(r), "at_lowest": bool(r["at_lowest"])}, targets) for r in rows]
        finally:
            conn.close()
        if at_target == "1":
            found = [g for g in found if g["to_target"] == 0]
        return jsonify(games=found)

    # one game, for a link in the alert that opens just it: the same fields as /games plus
    # when it was first seen and the last prices
    @app.get("/games/<int:appid>")
    def game(appid):
        conn = store.connect(db_path)
        try:
            row = conn.execute(
                "SELECT appid, name, currency, final AS price, initial AS full_price, discount, lowest, "
                "first_seen, last_seen, final <= lowest AS at_lowest FROM games WHERE appid = ?", (appid,)).fetchone()
            if row is None:
                return {"error": "not watching this game"}, 404
            prices = store.history(conn, appid)
            return jsonify(game={**dict(row), "at_lowest": bool(row["at_lowest"])}, recent_prices=prices[-5:],
                           moves=store.price_moves(prices))
        finally:
            conn.close()

    # the numbers for a weekly message in n8n ("12 games, 3 on sale, R$ 140 off"), without
    # making the workflow add up the whole /games list itself
    @app.get("/summary")
    def summary():
        conn = store.connect(db_path)
        try:
            row = conn.execute(
                "SELECT COUNT(*) AS watching, COALESCE(SUM(discount > 0), 0) AS on_sale, "
                "COALESCE(SUM(final <= lowest), 0) AS at_lowest, "
                "COALESCE(SUM(CASE WHEN discount > 0 THEN initial - final ELSE 0 END), 0) AS saving, "
                "COALESCE(MAX(discount), 0) AS best_discount, MAX(last_seen) AS last_check, "
                "MIN(currency) AS currency FROM games").fetchone()
            best = conn.execute(
                "SELECT appid, name, discount FROM games WHERE discount > 0 "
                "ORDER BY discount DESC, name LIMIT 1").fetchone()
        finally:
            conn.close()
        result = dict(row)
        currency = result.pop("currency") or "BRL"
        result["saving_text"] = money(result["saving"], currency)
        result["best_deal"] = dict(best) if best else None
        return jsonify(result)

    # "I have R$ 100 for this sale": the games on sale that fit, biggest discount first
    @app.get("/budget")
    def budget():
        amount = request.args.get("amount", "")
        if not amount.isdigit() or int(amount) == 0:
            return {"error": "amount is required, a whole number of cents (10000 is R$ 100,00)"}, 400
        conn = store.connect(db_path)
        try:
            rows = conn.execute(
                "SELECT appid, name, currency, final AS price, initial AS full_price, discount, "
                "final <= lowest AS at_lowest FROM games WHERE discount > 0").fetchall()
        finally:
            conn.close()
        found = [{**dict(r), "at_lowest": bool(r["at_lowest"])} for r in rows]
        result = store.fit_budget(found, int(amount))
        currency = found[0]["currency"] if found else "BRL"
        result["total_text"] = money(result["total"], currency)
        result["left_text"] = money(result["left"], currency)
        if result["next"]:
            result["next"]["missing"] = result["next"]["price"] - result["left"]
        return jsonify(result)

    @app.get("/history")
    def history():
        appid = request.args.get("appid", "")
        if not appid.isdigit():
            # an empty list here looked like "never seen", which hid typos in the query
            return {"error": "appid is required"}, 400
        # a year of checks every 6 hours is 1400 points; ?days=30 is what a chart needs
        days = request.args.get("days", "")
        if days and (not days.isdigit() or not 1 <= int(days) <= 3650):
            return {"error": "days must be a whole number from 1 to 3650"}, 400
        since = ""
        if days:
            since = (datetime.now(timezone.utc) - timedelta(days=int(days))).isoformat(timespec="seconds")
        conn = store.connect(db_path)
        try:
            return jsonify(appid=int(appid), prices=store.history(conn, int(appid), since))
        finally:
            conn.close()

    return app


def with_target(game: dict, targets: dict[int, int | None]) -> dict:
    """Adds the watchlist target and how much the price still has to drop to reach it
    (0 once it's there). Both None for a game without a target, like the wishlist ones."""
    target = targets.get(game["appid"])
    game["target"] = target
    game["to_target"] = max(0, game["price"] - target) if target else None
    return game


def money(cents: int, currency: str) -> str:
    if currency == "BRL":
        return "R$ " + f"{cents / 100:,.2f}".replace(",", " ").replace(".", ",").replace(" ", ".")
    return f"{cents / 100:,.2f} {currency}"


def sparkline(prices: list[int], width: int = 260, height: int = 30) -> str:
    """A tiny svg line of the price history; flat when it never changed."""
    if len(prices) < 2:
        # one price is not a line yet
        return ""
    low, high = min(prices), max(prices)
    span = (high - low) or 1
    step = width / (len(prices) - 1)
    points = [(i * step, height - 3 - (p - low) / span * (height - 6)) if high != low else (i * step, height / 2)
              for i, p in enumerate(prices)]
    path = " ".join(f"{x:.1f},{y:.1f}" for x, y in points)
    x, y = points[-1]
    return (f'<svg width="{width}" height="{height}" viewBox="-3 0 {width + 6} {height}" aria-hidden="true">'
            f'<polyline points="{path}" fill="none" stroke="#66c0f4" stroke-width="2"/>'
            f'<circle cx="{x:.1f}" cy="{y:.1f}" r="3" fill="#66c0f4"/></svg>')


app = create_app()
