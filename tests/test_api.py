import sqlite3

import pytest
import requests

from price_watch.api import create_app, load_watchlist
from price_watch import steam
from price_watch.steam import Game, Price

prices = {1174180: 29990}
calls = {"game": 0}


def fake_prices(appids):
    return [Price(a, "BRL", 29990, prices.get(a, 29990), 0 if prices.get(a, 29990) == 29990 else 75)
            for a in appids]


def fake_games(appids):
    calls["game"] += 1
    return {a: Game(a, f"Game {a}", "") for a in appids}


def client(tmp_path):
    return create_app(str(tmp_path / "test.db"), fetch_prices=fake_prices, fetch_games=fake_games,
                      watchlist=lambda: {1174180: None}).test_client()


def test_check_returns_deals_between_runs(tmp_path):
    c = client(tmp_path)
    prices[1174180] = 29990
    calls["game"] = 0
    assert c.post("/check", json={}).get_json() == {"checked": 1, "deals": [], "sales_ended": [], "warnings": []}

    prices[1174180] = 7497
    (deal,) = c.post("/check").get_json()["deals"]
    assert (deal["name"], deal["price"], deal["discount"]) == ("Game 1174180", 7497, 75)
    # the name is only looked up the first time
    assert calls["game"] == 1

    hist = c.get("/history", query_string={"appid": 1174180}).get_json()
    assert [p["price"] for p in hist["prices"]] == [29990, 7497]
    assert c.get("/games").get_json()["games"][0]["lowest"] == 7497

    # back to full price: no deal, but the sale is gone
    prices[1174180] = 29990
    body = c.post("/check").get_json()
    assert body["deals"] == []
    (ended,) = body["sales_ended"]
    assert (ended["name"], ended["price"], ended["sale_price"], ended["discount_was"]) == \
        ("Game 1174180", 29990, 7497, 75)
    assert c.post("/check").get_json()["sales_ended"] == []


def test_games_on_sale_only(tmp_path):
    c = client(tmp_path)
    prices[10] = 9990
    c.post("/check", json={"appids": [10, 20]})
    assert [g["appid"] for g in c.get("/games").get_json()["games"]] == [10, 20]
    assert [g["appid"] for g in c.get("/games?on_sale=1").get_json()["games"]] == [10]
    assert c.get("/games?on_sale=yes").status_code == 400


def test_games_cheaper_than_and_sorted(tmp_path):
    c = client(tmp_path)
    prices[10] = 9990
    prices[30] = 4990
    c.post("/check", json={"appids": [10, 20, 30]})
    games = c.get("/games?sort=price").get_json()["games"]
    assert [g["appid"] for g in games] == [30, 10, 20]
    # first check: today's price is the lowest seen
    assert all(g["at_lowest"] for g in games)
    assert [g["appid"] for g in c.get("/games?max_price=9990").get_json()["games"]] == [10, 30]
    assert [g["appid"] for g in c.get("/games?max_price=5000&on_sale=1").get_json()["games"]] == [30]
    assert c.get("/games?sort=price;drop").status_code == 400
    assert c.get("/games?max_price=50.5").status_code == 400
    # the fake store gives 75% off to whatever isn't at full price
    assert [g["appid"] for g in c.get("/games?min_discount=50&sort=price").get_json()["games"]] == [30, 10]
    assert c.get("/games?min_discount=80").get_json()["games"] == []
    assert c.get("/games?min_discount=150").status_code == 400
    assert c.get("/games?min_discount=-5").status_code == 400

    prices[30] = 29990
    c.post("/check", json={"appids": [30]})
    game = next(g for g in c.get("/games").get_json()["games"] if g["appid"] == 30)
    assert game["at_lowest"] is False and game["lowest"] == 4990
    # 30 went back up, so only the other two are worth buying today
    assert sorted(g["appid"] for g in c.get("/games?at_lowest=1").get_json()["games"]) == [10, 20]
    assert c.get("/games?at_lowest=yes").status_code == 400


def test_games_by_part_of_the_name(tmp_path):
    def named(appids):
        names = {1: "Hollow Knight", 2: "Hades", 3: "100% Orange Juice"}
        return {a: Game(a, names[a], "") for a in appids}

    c = create_app(str(tmp_path / "test.db"), fetch_prices=fake_prices, fetch_games=named,
                   watchlist=lambda: {}).test_client()
    c.post("/check", json={"appids": [1, 2, 3]})
    names = lambda q: [g["name"] for g in c.get("/games", query_string={"q": q, "sort": "name"}).get_json()["games"]]  # noqa: E731
    assert names("HOLLOW") == ["Hollow Knight"]
    assert names("h") == ["Hades", "Hollow Knight"]
    assert names("100%") == ["100% Orange Juice"]
    assert names("%") == ["100% Orange Juice"]
    assert c.get("/games", query_string={"q": "x" * 101}).status_code == 400


def test_check_takes_its_own_list(tmp_path):
    res = client(tmp_path).post("/check", json={"appids": [10, 20]})
    assert res.get_json()["checked"] == 2


def test_bad_appids(tmp_path):
    c = client(tmp_path)
    for bad in ("1174180", [], ["x"], [True], [-1], list(range(1, 200))):
        assert c.post("/check", json={"appids": bad}).status_code == 400, bad


def test_body_that_is_not_an_object(tmp_path):
    res = client(tmp_path).post("/check", json=[1, 2])
    assert res.status_code == 200
    assert res.get_json()["checked"] == 1


def test_history_needs_an_appid(tmp_path):
    c = client(tmp_path)
    assert c.get("/history").status_code == 400
    assert c.get("/history", query_string={"appid": "elden"}).status_code == 400


def test_history_of_the_last_days(tmp_path):
    c = client(tmp_path)
    c.post("/check", json={"appids": [40]})
    conn = sqlite3.connect(tmp_path / "test.db")
    # an old price, as if the watcher had been running for years
    conn.execute("INSERT INTO price_history VALUES (40, 19990, '2000-01-01T00:00:00+00:00')")
    conn.commit()
    conn.close()
    assert len(c.get("/history", query_string={"appid": 40}).get_json()["prices"]) == 2
    assert len(c.get("/history", query_string={"appid": 40, "days": 30}).get_json()["prices"]) == 1
    assert c.get("/history", query_string={"appid": 40, "days": 0}).status_code == 400
    assert c.get("/history", query_string={"appid": 40, "days": "week"}).status_code == 400


def test_the_watchlist_in_the_repo_loads():
    assert len(load_watchlist()) >= 10


def test_watchlist_targets_are_in_cents(tmp_path):
    path = tmp_path / "w.json"
    path.write_text('[{"appid": 1, "target": 39.9}, {"appid": 2}]')
    assert load_watchlist(path) == {1: 3990, 2: None}
    path.write_text('[{"appid": 1, "target": "cheap"}]')
    with pytest.raises(ValueError):
        load_watchlist(path)


def test_watchlist_mistakes_are_named(tmp_path):
    path = tmp_path / "w.json"
    path.write_text('[{"appid": 1, "target": 39.9}, {"appid": 1}]')
    with pytest.raises(ValueError, match="appid 1 is in w.json twice"):
        load_watchlist(path)
    path.write_text('[{"target": 10}]')
    with pytest.raises(ValueError, match="needs an appid"):
        load_watchlist(path)


def test_target_from_the_watchlist(tmp_path):
    app = create_app(str(tmp_path / "t.db"), fetch_prices=fake_prices, fetch_games=fake_games,
                     watchlist=lambda: {1174180: 30000})
    prices[1174180] = 29990
    (deal,) = app.test_client().post("/check").get_json()["deals"]
    assert deal["below_target"] is True


def test_games_say_how_far_the_target_is(tmp_path):
    c = create_app(str(tmp_path / "t.db"), fetch_prices=fake_prices, fetch_games=fake_games,
                   watchlist=lambda: {10: 10000, 20: 20000}).test_client()
    prices[10] = 9990
    prices[20] = 29990
    c.post("/check", json={"appids": [10, 20, 30]})
    games = {g["appid"]: g for g in c.get("/games?sort=name").get_json()["games"]}
    assert (games[10]["target"], games[10]["to_target"]) == (10000, 0)
    assert (games[20]["target"], games[20]["to_target"]) == (20000, 9990)
    # a game without a target, like one from the wishlist
    assert (games[30]["target"], games[30]["to_target"]) == (None, None)
    assert [g["appid"] for g in c.get("/games?at_target=1").get_json()["games"]] == [10]
    assert c.get("/games?at_target=yes").status_code == 400


def test_steam_down_is_a_502(tmp_path):
    def down(appids):
        raise requests.ConnectionError("no route to store.steampowered.com")

    app = create_app(str(tmp_path / "d.db"), fetch_prices=down, fetch_games=fake_games, watchlist=lambda: {1: None})
    res = app.test_client().post("/check")
    assert res.status_code == 502
    assert "Steam store didn't answer" in res.get_json()["error"]


def test_wishlist_games_are_checked_too(tmp_path):
    app = create_app(str(tmp_path / "w.db"), fetch_prices=fake_prices, fetch_games=fake_games,
                     watchlist=lambda: {1174180: None}, profile="vini",
                     fetch_wishlist=lambda profile: [1174180, 1030300])
    assert app.test_client().post("/check").get_json()["checked"] == 2


def test_private_wishlist_still_checks_the_file(tmp_path):
    def private(profile):
        raise steam.ProfileError("the wishlist is empty or private")

    app = create_app(str(tmp_path / "p.db"), fetch_prices=fake_prices, fetch_games=fake_games,
                     watchlist=lambda: {1174180: None}, profile="vini", fetch_wishlist=private)
    out = app.test_client().post("/check").get_json()
    assert out["checked"] == 1
    assert out["warnings"] == ["wishlist skipped: the wishlist is empty or private"]


def test_page_lists_the_games_with_their_history(tmp_path):
    c = client(tmp_path)
    prices[1174180] = 29990
    c.post("/check")
    prices[1174180] = 7497
    c.post("/check")
    html = c.get("/").get_data(as_text=True)
    assert "Game 1174180" in html
    assert "R$ 74,97" in html and "-75%" in html
    assert "<polyline" in html
    assert "1 game, 1 on sale" in html and "Last check: 20" in html


def test_page_before_the_first_check(tmp_path):
    assert "Nothing yet" in client(tmp_path).get("/").get_data(as_text=True)


def test_money_formats():
    from price_watch.api import money
    assert money(7497, "BRL") == "R$ 74,97"
    assert money(123456, "BRL") == "R$ 1.234,56"
    assert money(1999, "USD") == "19.99 USD"


def test_summary(tmp_path):
    c = client(tmp_path)
    empty = c.get("/summary").get_json()
    assert empty["watching"] == 0 and empty["best_deal"] is None and empty["saving_text"] == "R$ 0,00"
    prices.update({50: 29990, 51: 7497, 52: 14995})
    c.post("/check", json={"appids": [50, 51, 52]})
    body = c.get("/summary").get_json()
    assert (body["watching"], body["on_sale"], body["at_lowest"]) == (3, 2, 3)
    # 299,90 - 74,97 and 299,90 - 149,95
    assert body["saving"] == 22493 + 14995
    assert body["saving_text"] == "R$ 374,88"
    assert body["best_deal"] == {"appid": 51, "name": "Game 51", "discount": 75}
    assert body["last_check"]


def test_one_game(tmp_path):
    c = client(tmp_path)
    prices[40] = 29990
    c.post("/check", json={"appids": [40]})
    prices[40] = 9990
    c.post("/check", json={"appids": [40]})
    body = c.get("/games/40").get_json()
    assert body["game"]["name"] == "Game 40"
    assert body["game"]["price"] == 9990 and body["game"]["at_lowest"] is True
    assert [p["price"] for p in body["recent_prices"]] == [29990, 9990]
    assert body["moves"]["drops"] == 1
    assert (body["moves"]["last_drop"]["from"], body["moves"]["last_drop"]["to"]) == (29990, 9990)
    assert c.get("/games/41").status_code == 404
    assert c.get("/games/abc").status_code == 404


def test_budget(tmp_path):
    c = client(tmp_path)
    prices.update({60: 7497, 61: 4990, 62: 29990})
    c.post("/check", json={"appids": [60, 61, 62]})
    body = c.get("/budget?amount=10000").get_json()
    # both on sale at -75% here, cheaper first: 49,90 then 74,97 doesn't fit in what's left
    assert [g["appid"] for g in body["games"]] == [61]
    assert (body["total"], body["left"]) == (4990, 5010)
    assert body["total_text"] == "R$ 49,90" and body["left_text"] == "R$ 50,10"
    assert body["saving"] == 29990 - 4990
    assert body["next"]["appid"] == 60 and body["next"]["missing"] == 7497 - 5010
    # 62 isn't on sale, so it's never picked
    body = c.get("/budget?amount=100000").get_json()
    assert [g["appid"] for g in body["games"]] == [61, 60] and body["next"] is None
    for bad in ("", "?amount=0", "?amount=abc", "?amount=-5", "?amount=10.5"):
        assert c.get("/budget" + bad).status_code == 400
