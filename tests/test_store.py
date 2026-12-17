from datetime import datetime, timezone

from price_watch import store
from price_watch.steam import Game, Price

GAMES = {1: Game(1, "Terraria", "https://img/1.jpg"), 2: Game(2, "Hades II", "https://img/2.jpg")}


def price(appid, final, initial=None, discount=0):
    return Price(appid=appid, currency="BRL", initial=initial or final, final=final, discount=discount)


def test_first_sight_only_reports_games_already_on_sale():
    conn = store.connect(":memory:")
    deals = store.record(conn, [price(1, 1649, 3299, 50), price(2, 8899)], GAMES)
    assert [d["name"] for d in deals] == ["Terraria"]
    assert deals[0]["old_price"] == 3299
    assert deals[0]["lowest"] is False


def test_a_sale_that_goes_on_is_not_news_again():
    conn = store.connect(":memory:")
    store.record(conn, [price(1, 1649, 3299, 50)], GAMES)
    assert store.record(conn, [price(1, 1649, 3299, 50)], {}) == []


def test_cheaper_than_last_time_is_a_deal_and_a_new_low():
    conn = store.connect(":memory:")
    store.record(conn, [price(2, 8899)], GAMES)
    (deal,) = store.record(conn, [price(2, 6229, 8899, 30)], {})
    assert (deal["price"], deal["old_price"], deal["discount"], deal["lowest"]) == (6229, 8899, 30, True)
    assert deal["url"] == "https://store.steampowered.com/app/2/"


def test_dropping_back_to_an_old_low_is_not_a_new_low():
    conn = store.connect(":memory:")
    store.record(conn, [price(2, 6229, 8899, 30)], GAMES)
    store.record(conn, [price(2, 8899)], {})
    (deal,) = store.record(conn, [price(2, 6229, 8899, 30)], {})
    assert deal["lowest"] is False


def test_biggest_discount_first():
    conn = store.connect(":memory:")
    deals = store.record(conn, [price(2, 6229, 8899, 30), price(1, 1649, 3299, 50)], GAMES)
    assert [d["discount"] for d in deals] == [50, 30]


def test_game_without_a_name_is_skipped_until_it_has_one():
    conn = store.connect(":memory:")
    assert store.record(conn, [price(3, 1000)], GAMES) == []
    assert not store.known(conn, 3)


def test_price_moves():
    now = datetime(2026, 12, 6, tzinfo=timezone.utc)
    prices = [
        {"price": 9990, "seen_at": "2026-09-01T00:00:00+00:00"},
        {"price": 4995, "seen_at": "2026-11-01T00:00:00+00:00"},  # a sale for a week
        {"price": 9990, "seen_at": "2026-11-08T00:00:00+00:00"},
        {"price": 2997, "seen_at": "2026-12-04T00:00:00+00:00"},
    ]
    moves = store.price_moves(prices, now)
    assert moves["drops"] == 2
    assert moves["last_drop"] == {"from": 9990, "to": 2997, "seen_at": "2026-12-04T00:00:00+00:00"}
    # 9990 held from September to November and again most of November
    assert moves["usual_price"] == 9990
    assert store.price_moves([], now) == {"drops": 0, "last_drop": None, "usual_price": None}
    # seen once: that price is the usual one, with nothing to compare
    one = store.price_moves(prices[:1], now)
    assert (one["drops"], one["usual_price"]) == (0, 9990)


def test_history_only_grows_when_the_price_changes():
    conn = store.connect(":memory:")
    for final in (8899, 8899, 6229, 6229, 8899):
        store.record(conn, [price(2, final)], GAMES)
    assert [h["price"] for h in store.history(conn, 2)] == [8899, 6229, 8899]


def test_demo_makes_the_next_check_find_deals():
    from price_watch.demo import make_changes
    conn = store.connect(":memory:")
    store.record(conn, [price(1, 3299), price(2, 8899)], GAMES)
    make_changes(conn, 2, seed=1)
    deals = store.record(conn, [price(1, 3299), price(2, 8899)], {})
    assert sorted((d["name"], d["old_price"], d["lowest"]) for d in deals) == [
        ("Hades II", 10678, True), ("Terraria", 3958, True)]
    assert [h["price"] for h in store.history(conn, 2)] == [10678, 8899]


def test_under_target_on_first_sight_is_a_deal_even_without_a_sale():
    conn = store.connect(":memory:")
    (deal,) = store.record(conn, [price(2, 8899)], GAMES, targets={2: 9000})
    assert (deal["below_target"], deal["target"], deal["discount"]) == (True, 9000, 0)


def test_over_target_without_a_sale_is_quiet():
    conn = store.connect(":memory:")
    assert store.record(conn, [price(2, 8899)], GAMES, targets={2: 5000}) == []


def test_a_drop_says_whether_it_is_under_target():
    conn = store.connect(":memory:")
    store.record(conn, [price(2, 8899)], GAMES, targets={2: 5000})
    (deal,) = store.record(conn, [price(2, 6229, 8899, 30)], {}, targets={2: 5000})
    assert deal["below_target"] is False
    (deal,) = store.record(conn, [price(2, 4449, 8899, 50)], {}, targets={2: 5000})
    assert deal["below_target"] is True


def test_a_database_from_the_book_version_gets_the_new_tables(tmp_path):
    import sqlite3
    path = str(tmp_path / "old.db")
    old = sqlite3.connect(path)
    old.executescript("CREATE TABLE books (url TEXT PRIMARY KEY, price REAL);"
                      "CREATE TABLE price_history (url TEXT, price REAL, seen_at TEXT);"
                      "INSERT INTO price_history VALUES ('https://books.toscrape.com/x', 10.0, 'then');")
    old.close()
    conn = store.connect(path)
    store.record(conn, [price(2, 8899)], GAMES)
    assert [h["price"] for h in store.history(conn, 2)] == [8899]


def test_sale_ended_when_the_price_goes_back_up():
    conn = store.connect(":memory:")
    store.record(conn, [price(1, 1649, 3299, 50), price(2, 8899)], GAMES)
    # Terraria back to full price, Hades II up without ever being on sale (not a sale ending)
    later = [price(1, 3299), price(2, 9499)]
    (ended,) = store.sales_ended(conn, later)
    assert (ended["name"], ended["sale_price"], ended["price"], ended["discount_was"], ended["discount"]) == \
        ("Terraria", 1649, 3299, 50, 0)


def test_a_smaller_sale_also_counts_and_a_bigger_one_does_not():
    conn = store.connect(":memory:")
    store.record(conn, [price(1, 1649, 3299, 50)], GAMES)
    assert store.sales_ended(conn, [price(1, 989, 3299, 70)]) == []
    (ended,) = store.sales_ended(conn, [price(1, 2474, 3299, 25)])
    assert ended["discount"] == 25
    # a game never seen before has nothing to end
    assert store.sales_ended(conn, [price(9, 100)]) == []


def test_fit_budget_takes_the_biggest_discounts_that_fit():
    def g(appid, price, discount):
        return {"appid": appid, "name": f"G{appid}", "price": price, "full_price": price * 2, "discount": discount}
    games = [g(1, 3000, 10), g(2, 6000, 80), g(3, 5000, 50), g(4, 2000, 50), g(5, 1000, 0)]
    result = store.fit_budget(games, 9000)
    # 80% first, then the cheaper of the two 50%; the 50% for 50 no longer fits, the 10% does not either
    assert [x["appid"] for x in result["games"]] == [2, 4]
    assert (result["total"], result["left"], result["saving"]) == (8000, 1000, 8000)
    assert result["next"]["appid"] == 1
    # a game not on sale is never a pick, even when the money is there
    assert 5 not in [x["appid"] for x in store.fit_budget(games, 100000)["games"]]
    assert store.fit_budget([], 5000) == {"games": [], "total": 0, "left": 5000, "saving": 0, "next": None}
