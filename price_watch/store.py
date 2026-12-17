"""Keeps the last seen price of each game in SQLite and finds what's worth a message."""

import sqlite3
from datetime import datetime, timezone

from price_watch.steam import Game, Price, store_page

SCHEMA = """
CREATE TABLE IF NOT EXISTS games (
    appid      INTEGER PRIMARY KEY,
    name       TEXT NOT NULL,
    image      TEXT NOT NULL,
    currency   TEXT NOT NULL,
    initial    INTEGER NOT NULL,
    final      INTEGER NOT NULL,
    discount   INTEGER NOT NULL,
    lowest     INTEGER NOT NULL,
    first_seen TEXT NOT NULL,
    last_seen  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS price_history (
    appid   INTEGER NOT NULL,
    final   INTEGER NOT NULL,
    seen_at TEXT NOT NULL
);
"""


def connect(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    # a database from the book version has a price_history keyed by url: nothing in it
    # means anything for games, and CREATE IF NOT EXISTS would keep it as it is
    columns = [r["name"] for r in conn.execute("PRAGMA table_info(price_history)")]
    if columns and "appid" not in columns:
        conn.executescript("DROP TABLE price_history; DROP TABLE IF EXISTS books;")
    conn.executescript(SCHEMA)
    return conn


def known(conn: sqlite3.Connection, appid: int) -> bool:
    return conn.execute("SELECT 1 FROM games WHERE appid = ?", (appid,)).fetchone() is not None


def record(conn: sqlite3.Connection, prices: list[Price], games: dict[int, Game],
           targets: dict[int, int] | None = None) -> list[dict]:
    """Saves the prices and returns the deals worth telling someone about.

    A deal is a game that got cheaper since the last check, or one already on sale
    (or already under its target price) the first time it's seen. A sale that just
    goes on is not news again the next day, otherwise the same Terraria message
    would show up for two weeks.
    `games` has the name and banner of games seen for the first time, `targets`
    the price (in cents) under which a game is worth a mention even without a sale.
    """
    targets = targets or {}
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    deals = []
    with conn:
        for price in prices:
            old = conn.execute("SELECT * FROM games WHERE appid = ?", (price.appid,)).fetchone()
            if old is None:
                game = games.get(price.appid)
                if game is None:
                    continue
                conn.execute(
                    "INSERT INTO games VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (price.appid, game.name, game.image, price.currency, price.initial,
                     price.final, price.discount, price.final, now, now))
                conn.execute("INSERT INTO price_history VALUES (?, ?, ?)", (price.appid, price.final, now))
                target = targets.get(price.appid)
                if price.discount > 0 or (target and price.final <= target):
                    deals.append(deal(game.name, game.image, price, old_final=price.initial,
                                      lowest=False, target=target))
                continue

            if price.final < old["final"]:
                # "lowest" means lowest since this started watching, not ever on Steam
                deals.append(deal(old["name"], old["image"], price, old_final=old["final"],
                                  lowest=price.final < old["lowest"], target=targets.get(price.appid)))
            if price.final != old["final"]:
                conn.execute("INSERT INTO price_history VALUES (?, ?, ?)", (price.appid, price.final, now))
            conn.execute(
                "UPDATE games SET currency = ?, initial = ?, final = ?, discount = ?, "
                "lowest = MIN(lowest, ?), last_seen = ? WHERE appid = ?",
                (price.currency, price.initial, price.final, price.discount, price.final, now, price.appid))
    # biggest discounts first, that's what the message should open with
    return sorted(deals, key=lambda d: (-d["discount"], d["name"]))


def sales_ended(conn: sqlite3.Connection, prices: list[Price]) -> list[dict]:
    """Games that were on sale at the last check and cost more now: the sale is over (or
    got smaller). Called before record(), which overwrites the old price. Worth a line in
    the message when you were still thinking about buying it."""
    ended = []
    for price in prices:
        old = conn.execute("SELECT name, final, discount FROM games WHERE appid = ?", (price.appid,)).fetchone()
        if old is None or old["discount"] == 0 or price.final <= old["final"]:
            continue
        ended.append({
            "appid": price.appid,
            "name": old["name"],
            "url": store_page(price.appid),
            "currency": price.currency,
            "price": price.final,
            "sale_price": old["final"],
            "discount_was": old["discount"],
            "discount": price.discount,
        })
    return sorted(ended, key=lambda e: e["name"])


def deal(name: str, image: str, price: Price, old_final: int, lowest: bool,
         target: int | None = None) -> dict:
    return {
        "appid": price.appid,
        "name": name,
        "url": store_page(price.appid),
        "image": image,
        "currency": price.currency,
        "price": price.final,
        "old_price": old_final,
        "full_price": price.initial,
        "discount": price.discount,
        "lowest": lowest,
        "target": target,
        "below_target": bool(target) and price.final <= target,
    }


def price_moves(prices: list[dict], now: datetime | None = None) -> dict:
    """How the price behaved, from history() (oldest first): how many times it went down,
    the last drop, and the usual price, the one it stayed at the longest. A row is only
    added when the price changes, so each price lasts until the next row (the last one
    until now). The usual price is what says if a "sale" is really a sale."""
    now = now or datetime.now(timezone.utc)
    held: dict[int, float] = {}
    drops, last_drop = 0, None
    for i, row in enumerate(prices):
        start = datetime.fromisoformat(row["seen_at"])
        end = datetime.fromisoformat(prices[i + 1]["seen_at"]) if i + 1 < len(prices) else now
        held[row["price"]] = held.get(row["price"], 0) + max((end - start).total_seconds(), 0)
        if i and row["price"] < prices[i - 1]["price"]:
            drops += 1
            last_drop = {"from": prices[i - 1]["price"], "to": row["price"], "seen_at": row["seen_at"]}
    # a tie goes to the higher price, so a short sale doesn't become "usual" on day one
    usual = max(held, key=lambda p: (held[p], p)) if held else None
    return {"drops": drops, "last_drop": last_drop, "usual_price": usual}


def fit_budget(games: list[dict], amount: int) -> dict:
    """What to buy in a sale with a set amount (in cents): the games on sale, biggest
    discount first (the cheaper one when two tie), each one taken if it still fits.
    Not the most games possible, on purpose: a -75% that fits is worth more than two -10%."""
    picked, total, skipped = [], 0, []
    for game in sorted((g for g in games if g["discount"] > 0), key=lambda g: (-g["discount"], g["price"], g["name"])):
        if total + game["price"] <= amount:
            picked.append(game)
            total += game["price"]
        else:
            skipped.append(game)
    return {
        "games": picked,
        "total": total,
        "left": amount - total,
        "saving": sum(g["full_price"] - g["price"] for g in picked),
        # the cheapest one that didn't fit, to say "R$ 12 more and X fits too"
        "next": min(skipped, key=lambda g: (g["price"], g["name"])) if skipped else None,
    }


def history(conn: sqlite3.Connection, appid: int, since: str = "") -> list[dict]:
    """Every price seen, oldest first; `since` (an ISO time) keeps only the recent ones."""
    rows = conn.execute(
        "SELECT final AS price, seen_at FROM price_history WHERE appid = ? AND seen_at >= ? "
        "ORDER BY seen_at, rowid", (appid, since))
    return [dict(r) for r in rows]
