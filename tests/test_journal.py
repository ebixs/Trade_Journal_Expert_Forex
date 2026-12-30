import json
import time
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from app import analytics, db
from app.ingest import AccountIn, DealIn, PositionIn, SyncIn, apply_sync
from app.main import create_app

UTC = ZoneInfo("UTC")
ACC = AccountIn(login="1", server="S", currency="USD", gmt_offset=7200, platform="MT5")
AID = "S:1"
RULES = db.DEFAULT_SETTINGS["rules"]


def deal(i, pos, kind, entry, vol, price, t, **kw):
    return DealIn(id=str(i), position=str(pos), symbol="XAUUSD", type=kind, entry=entry,
                  volume=vol, price=price, time=t, **kw)


def trades_of(conn):
    deals = [dict(r) for r in conn.execute("SELECT * FROM deals")]
    events = [dict(r) for r in conn.execute("SELECT * FROM events")]
    return analytics.build_trades(deals, events, RULES, UTC)


@pytest.fixture
def conn(tmp_path):
    return db.connect(tmp_path / "t.db")


def test_broker_time_is_converted_to_utc(conn):
    apply_sync(conn, SyncIn(account=ACC, deals=[deal(1, 1, "buy", "in", 1, 100, 10_000)]))
    assert conn.execute("SELECT time_utc FROM deals").fetchone()[0] == 2800


def test_resending_a_deal_changes_nothing_but_adds_mfe(conn):
    d = deal(2, 1, "sell", "out", 1, 110, 10_000, profit=1000)
    apply_sync(conn, SyncIn(account=ACC, deals=[d, d]))
    apply_sync(conn, SyncIn(account=ACC, deals=[d.model_copy(update={"mfe": 120.0})]))
    rows = conn.execute("SELECT * FROM deals").fetchall()
    assert len(rows) == 1 and rows[0]["mfe_price"] == 120 and rows[0]["profit"] == 1000


def test_long_trade_with_partial_exit_uses_weighted_prices_and_all_costs(conn):
    apply_sync(conn, SyncIn(account=ACC, deals=[
        deal(1, 7, "buy", "in", 1.0, 100, 1000, sl=90, commission=-5),
        deal(2, 7, "sell", "out", 0.5, 110, 2000, profit=500, commission=-2),
        deal(3, 7, "sell", "out", 0.5, 120, 3000, profit=1000, commission=-2, swap=-1, mfe=130),
    ]))
    t = trades_of(conn)[0]
    assert t["closed"] and t["side"] == "buy"
    assert t["exit_price"] == pytest.approx(115)
    assert t["net"] == 1490 and t["costs"] == -10
    assert t["risk_money"] == pytest.approx(1000)
    assert t["r_multiple"] == pytest.approx(1.49)
    assert t["capture"] == pytest.approx(0.5)


def test_partly_closed_trade_is_not_counted_as_closed(conn):
    apply_sync(conn, SyncIn(account=ACC, deals=[
        deal(1, 7, "buy", "in", 1, 100, 1000), deal(2, 7, "sell", "out", 0.4, 110, 2000, profit=400)]))
    t = trades_of(conn)[0]
    assert not t["closed"]
    assert analytics.build_overview([t], UTC, "USD")["summary"]["count"] == 0


def test_short_trade_sl_above_entry_gives_negative_r(conn):
    apply_sync(conn, SyncIn(account=ACC, deals=[
        deal(1, 8, "sell", "in", 1, 100, 1000, sl=110),
        deal(2, 8, "buy", "out", 1, 110, 2000, profit=-1000)]))
    t = trades_of(conn)[0]
    assert t["side"] == "sell" and t["r_multiple"] == -1


def test_balance_operations_are_not_trades(conn):
    apply_sync(conn, SyncIn(account=ACC, deals=[
        DealIn(id="9", position="9", type="balance", entry="in", profit=5000, time=1000)]))
    assert trades_of(conn) == []


def test_mt4_partial_close_joins_the_parent_trade(conn):
    apply_sync(conn, SyncIn(account=ACC, deals=[
        deal("100-in", 100, "buy", "in", 0.5, 100, 1000), deal("100-out", 100, "sell", "out", 0.5, 110, 2000, profit=500),
        deal("101-in", 101, "buy", "in", 0.5, 100, 1000, comment="from #100"),
        deal("101-out", 101, "sell", "out", 0.5, 120, 3000, profit=1000, comment="from #100")]))
    rows = trades_of(conn)
    assert len(rows) == 1 and rows[0]["volume"] == 1 and rows[0]["net"] == 1500


def test_stop_moves_are_logged_and_widening_is_flagged(conn):
    pos = lambda sl: PositionIn(id="5", symbol="XAUUSD", side="buy", volume=1, price=100, time=1000, sl=sl)
    apply_sync(conn, SyncIn(account=ACC, positions=[pos(90)]), 100)
    apply_sync(conn, SyncIn(account=ACC, positions=[pos(90)]), 110)
    apply_sync(conn, SyncIn(account=ACC, positions=[pos(80)]), 120)
    apply_sync(conn, SyncIn(account=ACC, deals=[
        deal(1, 5, "buy", "in", 1, 100, 1000), deal(2, 5, "sell", "out", 1, 80, 2000, profit=-2000)]), 130)
    kinds = [r["kind"] for r in conn.execute("SELECT kind FROM events ORDER BY id")]
    assert kinds == ["first_sl", "first_tp", "sl_change"]
    assert conn.execute("SELECT COUNT(*) FROM open_positions").fetchone()[0] == 0
    t = trades_of(conn)[0]
    assert t["sl_initial"] == 90 and "sl_widened" in t["flags"]


def test_moving_stop_to_profit_is_not_flagged(conn):
    pos = lambda sl: PositionIn(id="5", symbol="XAUUSD", side="buy", volume=1, price=100, time=1000, sl=sl)
    apply_sync(conn, SyncIn(account=ACC, positions=[pos(90)]), 100)
    apply_sync(conn, SyncIn(account=ACC, positions=[pos(105)]), 110)
    apply_sync(conn, SyncIn(account=ACC, deals=[
        deal(1, 5, "buy", "in", 1, 100, 1000), deal(2, 5, "sell", "out", 1, 105, 2000, profit=500)]), 130)
    assert "sl_widened" not in trades_of(conn)[0]["flags"]


def test_revenge_and_size_up_after_a_loss(conn):
    apply_sync(conn, SyncIn(account=ACC, deals=[
        deal(1, 1, "buy", "in", 0.1, 100, 10000, sl=90), deal(2, 1, "sell", "out", 0.1, 95, 11000, profit=-50),
        deal(3, 2, "buy", "in", 0.2, 96, 11120, sl=90), deal(4, 2, "sell", "out", 0.2, 100, 12000, profit=80)]))
    second = next(t for t in trades_of(conn) if t["position_id"] == "2")
    assert {"revenge", "size_up"} <= set(second["flags"])


def test_jalali_conversion():
    assert analytics.to_jalali(2026, 11, 3) == (1405, 8, 12)
    assert analytics.to_jalali(2025, 3, 21) == (1404, 1, 1)


def test_alerts_for_daily_limit_streak_cooldown_and_missing_stop(conn):
    now = int(time.time())
    base = now - 600 + 7200
    legs = []
    for i in range(3):
        legs += [deal(10 * i + 1, i + 1, "buy", "in", 1, 100, base - 300 + i, sl=90),
                 deal(10 * i + 2, i + 1, "sell", "out", 1, 95, base + i, profit=-100)]
    p = PositionIn(id="9", symbol="US30", side="buy", volume=1, price=1, time=base)
    apply_sync(conn, SyncIn(account=ACC, deals=legs, positions=[p]))
    rules = {**RULES, "daily_loss_limit": 250, "max_trades_per_day": 3}
    positions = conn.execute("SELECT * FROM open_positions").fetchall()
    tz = ZoneInfo("Asia/Tehran")
    ids = [a[0].split("-2")[0] for a in analytics.build_alerts(trades_of(conn), positions, rules, tz, now)]
    assert {"daily-loss", "max-trades", "loss-streak", "no-sl-9"} <= set(ids)
    assert any(i.startswith("cooldown") for i in ids)


@pytest.fixture
def client(tmp_path):
    return TestClient(create_app(tmp_path / "a.db"))


def body(**kw):
    return {"account": {"login": "1", "server": "S", "currency": "USD", "gmt_offset": 0}, **kw}


def test_expert_needs_the_token(client):
    assert client.post("/api/ea/sync", json=body()).status_code == 401
    token = client.get("/api/settings").json()["token"]
    res = client.post("/api/ea/sync", json=body(), headers={"X-Journal-Token": token})
    assert res.status_code == 200 and res.text.startswith("OK\nCURSOR|0")


def test_foreign_host_is_rejected(client):
    assert client.get("/api/status", headers={"Host": "evil.example"}).status_code == 400


def test_settings_reject_non_json_and_bad_input(client):
    assert client.put("/api/settings", content="{}", headers={"content-type": "text/plain"}).status_code == 415
    assert client.put("/api/settings", json={"theme": {"accent": "red"}}).status_code == 422
    assert client.put("/api/settings", json={"timezone": "Mars/Base"}).status_code == 422
    assert client.put("/api/settings", json={"theme": {"preset": "shab", "accent": "#112233"}}).status_code == 200
    assert client.get("/api/settings").json()["theme"]["accent"] == "#112233"


def test_full_flow_through_the_api(client):
    token = client.get("/api/settings").json()["token"]
    deals = [{"id": "1", "position": "7", "symbol": "XAUUSD", "type": "buy", "entry": "in", "volume": 1, "price": 100, "sl": 90, "time": 1000},
             {"id": "2", "position": "7", "symbol": "XAUUSD", "type": "sell", "entry": "out", "volume": 1, "price": 110, "profit": 1000, "time": 2000}]
    client.post("/api/ea/sync", json=body(deals=deals), headers={"X-Journal-Token": token})
    assert client.get("/api/overview").json()["summary"]["net"] == 1000
    detail = client.get("/api/trades/S:1/7").json()
    assert "XAUUSD" in detail["story"] and len(detail["timeline"]) == 2
    assert client.put("/api/notes/S:1/7", json={"note": "خوب", "rating": 5}).status_code == 200
    assert client.get("/api/trades/S:1/7").json()["note"]["rating"] == 5
    assert "XAUUSD" in client.get("/api/export.csv").text


# --- news and fundamentals -------------------------------------------------
from app import ai, feeds, markets  # noqa: E402

FF = b'[{"title":"CPI m/m","country":"USD","date":"2026-11-10T08:30:00-05:00","impact":"High","forecast":"0.3%","previous":"0.2%"},' \
     b'{"title":"Bank Holiday","country":"JPY","date":"2026-11-10T00:00:00-05:00","impact":"Holiday","forecast":"","previous":""},' \
     b'{"title":"Bad","country":"?","date":"2026-11-10T00:00:00-05:00","impact":"Low"}]'
RSS = b"""<?xml version="1.0"?><rss><channel>
<item><title> Gold rises as dollar slips </title><link> https://x.test/a </link><pubDate>Tue, 03 Nov 2026 10:00:00 GMT</pubDate></item>
<item><title>Bad link</title><link>javascript:alert(1)</link></item>
<item><title>Dow Jones closes higher</title><link>https://x.test/b</link></item>
</channel></rss>"""
NOW = 1793700000


def test_forex_factory_rows_are_normalised():
    rows = feeds.parse_forex_factory(FF)
    assert len(rows) == 2
    assert rows[0]["impact"] == "high" and rows[0]["currency"] == "USD"
    assert rows[1]["forecast"] is None


def test_rss_keeps_only_web_links_and_tags_markets(conn):
    rows = feeds.parse_rss(RSS, NOW)
    assert [r["link"] for r in rows] == ["https://x.test/a", "https://x.test/b"]
    feeds.store_news(conn, "t", rows, NOW)
    tags = dict(conn.execute("SELECT title, markets FROM news_items").fetchall())
    assert "XAUUSD" in tags["Gold rises as dollar slips"]
    assert "US30" in tags["Dow Jones closes higher"]


def test_rss_with_entity_declaration_is_refused():
    with pytest.raises(ValueError):
        feeds.parse_rss(b'<!DOCTYPE x [<!ENTITY a "b">]><rss/>', NOW)


def test_one_broken_source_does_not_stop_the_others(conn):
    def fetcher(url, proxy):
        if "federalreserve" in url:
            raise OSError("blocked")
        return RSS
    feeds.refresh_news(conn, fetcher, NOW)
    status = {r["name"]: r for r in conn.execute("SELECT * FROM source_status")}
    assert status["فدرال رزرو"]["error"] == "blocked" and status["فدرال رزرو"]["last_ok"] is None
    assert status["طلا"]["last_ok"] == NOW
    assert conn.execute("SELECT COUNT(*) FROM news_items").fetchone()[0] == 2


@pytest.mark.parametrize("text,value", [("0.3%", 0.3), ("175K", 175000), ("1.2B", 1.2e9), ("-0.1%", -0.1), ("1,250", 1250), ("", None), ("n/a", None), (None, None)])
def test_parse_figure(text, value):
    assert markets.parse_figure(text) == value


def event(title, actual, forecast="0.3%", currency="USD"):
    return {"title": title, "actual": actual, "forecast": forecast, "currency": currency, "code": ""}


def test_hot_inflation_is_usually_bad_for_gold_and_dow():
    e = event("CPI m/m", "0.5%")
    assert markets.event_effect(e, "XAUUSD") == "down" and markets.event_effect(e, "US30") == "down"
    assert markets.event_effect(e, "EURUSD") == "down"


def test_soft_inflation_flips_and_inline_has_no_direction():
    assert markets.event_effect(event("CPI m/m", "0.1%"), "XAUUSD") == "up"
    assert markets.event_effect(event("CPI m/m", "0.3%"), "XAUUSD") is None


def test_higher_unemployment_supports_gold():
    assert markets.event_effect(event("Unemployment Rate", "4.4%", "4.2%"), "XAUUSD") == "up"


def test_unreleased_event_has_no_direction():
    assert markets.event_effect(event("CPI m/m", None), "XAUUSD") is None


def test_symbol_names_map_to_currencies():
    assert markets.currencies_for_symbol("XAUUSD.m") == ["USD"]
    assert markets.currencies_for_symbol("GOLD") == ["USD"]
    assert markets.currencies_for_symbol("US30Cash") == ["USD"]
    assert markets.currencies_for_symbol("EURJPY") == ["EUR", "JPY"]


def test_mt5_calendar_replaces_the_feed_for_the_same_span_and_fills_actual(conn):
    feeds.store_calendar(conn, [{"id": "ff:1", "time_utc": 100000 - 7200, "currency": "USD", "title": "CPI m/m", "impact": "high", "forecast": "0.3%", "previous": None}], NOW)
    msg = SyncIn(account=ACC, calendar=[{"id": "5", "time": 100000, "currency": "USD", "title": "CPI", "code": "cpi-mm", "impact": "high", "forecast": 0.3, "actual": 0.5}])
    apply_sync(conn, msg, NOW)
    rows = markets.load_events(conn, 0, 10**7)
    assert len(rows) == 1 and rows[0]["source"] == "mt5" and rows[0]["actual"] == "0.5"


def test_trade_near_high_impact_news_is_flagged():
    trades = [{"symbol": "XAUUSD", "open_time": 1000, "flags": []}, {"symbol": "XAUUSD", "open_time": 9000, "flags": []}]
    markets.flag_news_trades(trades, [{"impact": "high", "currency": "USD", "time_utc": 1300}])
    assert trades[0]["flags"] == ["news_trade"] and trades[1]["flags"] == []


def test_chart_alert_before_high_impact_news(conn):
    feeds.store_calendar(conn, [{"id": "ff:2", "time_utc": NOW + 600, "currency": "USD", "title": "CPI m/m", "impact": "high", "forecast": None, "previous": None}], NOW)
    found = markets.news_alerts(conn, {"news_alert_minutes": 30}, ["XAUUSD"], NOW)
    assert found and "10 min" in found[0][2]
    assert markets.news_alerts(conn, {"news_alert_minutes": 30}, ["XAUUSD"], NOW + 3600) == []
    assert markets.news_alerts(conn, {"news_alert_minutes": 0}, ["XAUUSD"], NOW) == []


class FakeOpener:
    def __init__(self, reply):
        self.reply, self.request = reply, None

    def open(self, request, timeout=0):
        import io
        self.request = request
        return io.BytesIO(self.reply)


AI = {"format": "openai", "base_url": "https://ai.test/v1", "model": "m", "api_key": "k", "auto_every": 0}


def test_openai_style_call():
    op = FakeOpener(b'{"choices":[{"message":{"content":" hi "}}]}')
    assert ai.call_model(AI, "s", "u", opener=op) == "hi"
    assert op.request.full_url == "https://ai.test/v1/chat/completions"
    assert op.request.get_header("Authorization") == "Bearer k"


def test_anthropic_style_call():
    op = FakeOpener(b'{"content":[{"type":"text","text":"sa"},{"type":"text","text":"lam"}]}')
    cfg = {**AI, "format": "anthropic", "base_url": "https://api.anthropic.com"}
    assert ai.call_model(cfg, "s", "u", opener=op) == "salam"
    assert op.request.full_url == "https://api.anthropic.com/v1/messages"


def test_unexpected_ai_reply_is_a_clear_error():
    with pytest.raises(ai.AiError):
        ai.call_model(AI, "s", "u", opener=FakeOpener(b'{"foo":1}'))


def test_coach_sends_no_account_identity_and_uses_previous_report(conn):
    db.put_setting(conn, "ai", AI)
    legs = []
    for i in range(12):
        legs += [deal(100 + 2 * i, i, "buy", "in", 1, 100, 10000 + 9000 * i, sl=90),
                 deal(101 + 2 * i, i, "sell", "out", 1, 110, 12000 + 9000 * i, profit=100)]
    secret = AccountIn(login="SECRET-LOGIN", server="SECRET-SERVER", name="SECRET-NAME", currency="USD", gmt_offset=0)
    apply_sync(conn, SyncIn(account=secret, deals=legs))
    trades = trades_of(conn)
    overview = analytics.build_overview(trades, UTC, "USD")
    op = FakeOpener(b'{"choices":[{"message":{"content":"## first"}}]}')
    ai.run_coach(conn, overview, trades, {}, opener=op)
    sent = op.request.data.decode()
    assert "SECRET" not in sent
    ai.run_coach(conn, overview, trades, {}, opener=op)
    assert "## first" in json.loads(op.request.data)["messages"][1]["content"]
    assert len(ai.latest(conn, "coach", limit=5)) == 2


def test_coach_needs_enough_trades(conn):
    db.put_setting(conn, "ai", AI)
    with pytest.raises(ai.AiError):
        ai.run_coach(conn, analytics.build_overview([], UTC, ""), [], {}, opener=FakeOpener(b"{}"))


def test_api_key_never_leaves_the_server_and_survives_a_partial_save(client):
    assert client.put("/api/settings", json={"ai": {"format": "openai", "base_url": "https://a.test/v1", "model": "m", "api_key": "topsecret"}}).status_code == 200
    data = client.get("/api/settings")
    assert "topsecret" not in data.text and data.json()["ai"]["has_key"] is True
    client.put("/api/settings", json={"ai": {"format": "openai", "base_url": "https://b.test/v1", "model": "m"}})
    assert client.get("/api/settings").json()["ai"]["has_key"] is True


def test_news_page_works_without_ai_or_data(client):
    data = client.get("/api/news/XAUUSD").json()
    assert data["ai_ready"] is False and data["lean"] == "هنوز داده کافی نیست"
    assert client.get("/api/news/NOPE").status_code == 404
    assert client.post("/api/coach", json={}).status_code == 409


def test_fetch_builds_an_https_opener_with_and_without_proxy():
    assert feeds.build_opener() is not None
    assert feeds.build_opener("http://127.0.0.1:10809") is not None


def test_platform_is_reported_for_the_connect_page(client):
    assert client.get("/api/settings").json()["platform"]


def test_simultaneous_requests_never_fail(client):
    import threading
    token = client.get("/api/settings").json()["token"]
    failures = []

    def hit(path, method="get", **kw):
        for _ in range(40):
            res = getattr(client, method)(path, **kw)
            if res.status_code != 200:
                failures.append((path, res.status_code))

    jobs = [threading.Thread(target=hit, args=("/api/overview",)), threading.Thread(target=hit, args=("/api/status",)),
            threading.Thread(target=hit, args=("/api/ea/sync", "post"), kwargs={"json": body(), "headers": {"X-Journal-Token": token}})]
    [j.start() for j in jobs]
    [j.join() for j in jobs]
    assert failures == []


# --- desktop shortcut ------------------------------------------------------
import launcher  # noqa: E402


@pytest.fixture
def steps(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(launcher, "LOG", tmp_path / "data" / "launcher.log")
    monkeypatch.setattr(launcher, "update", lambda: calls.append("update"))
    monkeypatch.setattr(launcher, "ensure_environment", lambda: calls.append("env"))
    monkeypatch.setattr(launcher, "stop_server", lambda: calls.append("stop"))
    monkeypatch.setattr(launcher, "start_server", lambda: calls.append("start"))
    monkeypatch.setattr(launcher, "wait_until_ready", lambda: True)
    monkeypatch.setattr(launcher, "current_commit", lambda: "new")
    monkeypatch.setattr(launcher.webbrowser, "open", lambda url: calls.append(url))
    return calls


def test_starts_server_when_none_is_running(steps, monkeypatch):
    monkeypatch.setattr(launcher, "server_state", lambda: None)
    assert launcher.main() == 0
    assert steps == ["update", "env", "start", launcher.URL]


def test_up_to_date_server_is_left_running(steps, monkeypatch):
    monkeypatch.setattr(launcher, "server_state", lambda: {"commit": "new"})
    launcher.main()
    assert steps == ["update", "env", launcher.URL]


def test_old_server_restarts_after_an_update(steps, monkeypatch):
    monkeypatch.setattr(launcher, "server_state", lambda: {"commit": "old"})
    launcher.main()
    assert steps == ["update", "env", "stop", "start", launcher.URL]


def test_failed_update_still_opens_the_journal(monkeypatch, tmp_path):
    monkeypatch.setattr(launcher, "LOG", tmp_path / "data" / "launcher.log")
    monkeypatch.setattr(launcher, "git", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("offline")))
    launcher.update()
    assert "offline" in launcher.LOG.read_text() or "skipped" in launcher.LOG.read_text()


def test_shutdown_needs_the_token(client):
    assert client.post("/api/shutdown", json={}).status_code == 401
    assert "commit" in client.get("/api/version").json()


def test_server_with_unknown_commit_is_restarted_after_update(steps, monkeypatch):
    monkeypatch.setattr(launcher, "server_state", lambda: {"commit": ""})
    launcher.main()
    assert "stop" in steps and "start" in steps


def test_git_runs_natively_on_apple_silicon(monkeypatch):
    from app import gitinfo
    monkeypatch.setattr(gitinfo.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(gitinfo.subprocess, "run", lambda *a, **k: type("R", (), {"stdout": "1\n"})())
    assert gitinfo.git_command() == ["/usr/bin/arch", "-arm64", "git"]
    monkeypatch.setattr(gitinfo.subprocess, "run", lambda *a, **k: type("R", (), {"stdout": "\n"})())
    assert gitinfo.git_command() == ["git"]


def test_head_commit_reads_loose_packed_and_detached(tmp_path):
    from app import gitinfo
    git_dir = tmp_path / ".git"
    (git_dir / "refs/heads").mkdir(parents=True)
    (git_dir / "HEAD").write_text("ref: refs/heads/main\n")
    (git_dir / "packed-refs").write_text("# pack\nabc123 refs/heads/main\n")
    assert gitinfo.head_commit(tmp_path) == "abc123"
    (git_dir / "refs/heads/main").write_text("def456\n")
    assert gitinfo.head_commit(tmp_path) == "def456"
    (git_dir / "HEAD").write_text("fff999\n")
    assert gitinfo.head_commit(tmp_path) == "fff999"
    assert gitinfo.head_commit(tmp_path / "missing") == ""


def test_static_files_are_revalidated_after_updates(client):
    assert client.get("/static/app.js").headers["cache-control"] == "no-cache"


# --- backup ----------------------------------------------------------------
from app import backup  # noqa: E402


def test_backup_keeps_trades_and_drops_the_api_key(conn, tmp_path):
    import sqlite3
    db.put_setting(conn, "ai", {**AI, "api_key": "very-secret"})
    apply_sync(conn, SyncIn(account=ACC, deals=[deal(1, 1, "buy", "in", 1, 100, 1000)]))
    path = backup.create(conn, {"backup_dir": str(tmp_path / "b")}, NOW)
    copy = sqlite3.connect(path)
    assert copy.execute("SELECT COUNT(*) FROM deals").fetchone()[0] == 1
    assert b"very-secret" not in path.read_bytes()


def test_backup_runs_once_a_day_and_keeps_thirty(conn, tmp_path):
    settings = {"backup_dir": str(tmp_path / "b")}
    day = 86400
    for i in range(35):
        backup.create(conn, settings, NOW + i * day)
    assert len(backup.copies(tmp_path / "b")) == 30
    assert backup.run_if_due(conn, settings) is False
    assert backup.status(settings)["count"] == 30


def test_background_start_does_not_open_a_browser(steps, monkeypatch):
    monkeypatch.setattr(launcher, "server_state", lambda: {"commit": "new"})
    launcher.main(open_browser=False)
    assert launcher.URL not in steps


def test_ai_test_needs_a_configured_service(client):
    assert client.post("/api/ai/test", json={}).status_code == 409


# --- Claude subscription -----------------------------------------------------
class Done:
    def __init__(self, out, code=0, err=""):
        self.stdout, self.returncode, self.stderr = out, code, err


def test_claude_code_runs_without_tools_or_api_key(monkeypatch):
    seen = {}
    monkeypatch.setattr(ai, "find_claude", lambda: "/bin/claude")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "must-not-pass")

    def runner(command, **kw):
        seen.update(command=command, **kw)
        return Done('{"is_error":false,"result":" salam "}')

    assert ai.call_claude_code({"model": "sonnet"}, "sys", "payload", runner) == "salam"
    command = seen["command"]
    assert command[command.index("--tools") + 1] == "" and "--bare" not in command
    assert "--safe-mode" in command and command[command.index("--model") + 1] == "sonnet"
    assert seen["input"] == "payload" and "ANTHROPIC_API_KEY" not in seen["env"]


def test_claude_code_failures_are_clear(monkeypatch):
    monkeypatch.setattr(ai, "find_claude", lambda: None)
    with pytest.raises(ai.AiError, match="پیدا نشد"):
        ai.call_claude_code({}, "s", "u")
    monkeypatch.setattr(ai, "find_claude", lambda: "/bin/claude")
    with pytest.raises(ai.AiError, match="Not logged in"):
        ai.call_claude_code({}, "s", "u", lambda *a, **k: Done('{"is_error":true,"result":"Not logged in"}'))
    with pytest.raises(ai.AiError):
        ai.call_claude_code({}, "s", "u", lambda *a, **k: Done("not json", 1))


def test_subscription_mode_counts_as_configured(conn):
    db.put_setting(conn, "ai", {"format": "claude_cli", "base_url": "", "model": "", "api_key": "", "auto_every": 0})
    assert ai.configured(conn) is True


def test_manual_prompt_and_pasted_report(client):
    assert client.get("/api/prompt/coach").status_code == 409
    report = {"kind": "coach", "body": "## گزارش\nاین گزارش از چت Claude پیست شده است."}
    assert client.post("/api/reports", json=report).status_code == 200
    assert client.get("/api/coach").json()["reports"][0]["model"] == "چت Claude"
    assert client.post("/api/reports", json={"kind": "brief", "scope": "NOPE", "body": "x" * 30}).status_code == 422


def test_brief_prompt_has_market_data(client):
    assert client.get("/api/prompt/brief/XAUUSD").status_code == 409


def test_rights_are_reserved():
    from pathlib import Path
    assert "All rights reserved" in (Path(__file__).parent.parent / "LICENSE").read_text()


def test_finds_claude_code_inside_the_desktop_app(tmp_path):
    for version in ("2.1.9", "2.1.309"):
        folder = tmp_path / version / "claude.app" / "Contents" / "MacOS"
        folder.mkdir(parents=True)
        (folder / "claude").write_text("#!/bin/sh\n")
        (folder / "claude").chmod(0o755)
    (tmp_path / "2.1.309" / "claude.json").write_text("{}")
    found = ai.desktop_claude([tmp_path])
    assert "2.1.309" in found and found.endswith("claude")
    assert ai.desktop_claude([tmp_path / "missing"]) is None


# --- Profit withdrawal rule ---------------------------------------------------
from app import growth  # noqa: E402

RULE = db.DEFAULT_SETTINGS["withdrawal"]
DAY = 86400


def money(i, amount, t):
    return {"deal_id": f"m{i}", "type": "balance", "profit": amount, "commission": 0, "swap": 0, "fee": 0, "time_utc": t}


def pnl(i, amount, t):
    return {"deal_id": f"t{i}", "type": "sell", "profit": amount, "commission": -1, "swap": 0, "fee": 0, "time_utc": t}


def test_goal_is_30_percent_over_the_base_and_a_third_of_profit_is_withdrawn():
    deals = [money(1, 1000, 0), pnl(1, 301, DAY)]  # +300 net after commission
    p = growth.plan(deals, 1300, RULE, 30 * DAY)
    assert p["base"] == 1000 and p["goal"] == 1300 and p["reached"] is True
    assert p["growth_pct"] == 30 and p["suggested"] == 100 and p["keep"] == 200 and p["next_base"] == 1200


def test_withdrawal_resets_the_base_and_deposits_are_not_growth():
    deals = [money(1, 1000, 0), pnl(1, 401, DAY), money(2, -130, 2 * DAY), money(3, 500, 3 * DAY), pnl(2, 101, 4 * DAY)]
    p = growth.plan(deals, 1870, RULE, 40 * DAY)
    assert p["history"][0] == {"time": 2 * DAY, "amount": 130, "balance_before": 1400, "base": 1000,
                               "growth_pct": 40.0, "by_rule": True, "suggested": 133.33}
    assert p["base"] == 1770 and p["profit"] == 100 and p["reached"] is False
    assert p["totals"] == {"withdrawn": 130, "by_rule": 130, "outside_rule": 0, "rule_count": 1, "deposits": 1500}


def test_withdrawal_before_the_goal_is_outside_the_rule():
    deals = [money(1, 1000, 0), pnl(1, 101, DAY), money(2, -50, 2 * DAY)]
    p = growth.plan(deals, 1050, RULE, 3 * DAY)
    assert p["history"][0]["by_rule"] is False and p["totals"]["outside_rule"] == 50 and p["base"] == 1050


def test_missing_history_starts_from_the_derived_balance_and_pace_is_estimated():
    p = growth.plan([pnl(1, 101, 0)], 1100, RULE, 30 * DAY)  # no deposit deal in the synced history
    assert p["known_start"] is True and p["base"] == 1000 and p["growth_pct"] == 10
    assert p["monthly_pct"] == 10.0 and p["eta_days"] == 53  # 1.1 a month reaches 1.3 after ~83 days
    assert growth.plan([], 0, RULE, 0)["ready"] is False


def test_growth_api_settings_and_chart_alert(client):
    token = client.get("/api/settings").json()["token"]
    headers = {"X-Journal-Token": token}
    deals = [{"id": "1", "position": "1", "type": "balance", "profit": 1000, "time": 1},
             {"id": "2", "position": "2", "symbol": "XAUUSD", "type": "sell", "entry": "out", "profit": 400, "time": 2}]
    acc = {"login": "1", "server": "S", "currency": "USD", "gmt_offset": 0, "balance": 1400}
    reply = client.post("/api/ea/sync", json={"account": acc, "deals": deals}, headers=headers).text
    assert "|warn|Account is up 40.0%. Your rule says withdraw 133.33 now." in reply
    data = client.get("/api/growth").json()
    assert data["accounts"][0]["reached"] is True and data["accounts"][0]["suggested"] == 133.33
    assert client.put("/api/settings", json={"withdrawal": {"enabled": True, "target_pct": 10, "withdraw_pct": 20}}).status_code == 422
    assert client.put("/api/settings", json={"withdrawal": {"enabled": False, "target_pct": 50, "withdraw_pct": 20}}).status_code == 200
    assert "Account is up" not in client.post("/api/ea/sync", json={"account": acc}, headers=headers).text
    assert client.get("/api/kronos").status_code in (404, 405)


def test_event_titles_get_persian_names():
    assert markets.title_fa("Core CPI m/m") == "تورم مصرف‌کننده هسته (CPI هسته) ماهانه"
    assert markets.title_fa("10-Year Note Auction") == "حراج اوراق ۱۰ ساله خزانه"
    assert markets.title_fa("EIA Cushing Crude Oil Stocks Change") == "تغییر ذخایر نفت کاشینگ"
    assert markets.title_fa("FOMC Press Conference") == "کنفرانس خبری رئیس فدرال رزرو"
    assert markets.title_fa("Something Unknown") == ""


def test_event_guide_before_and_after_release():
    upcoming = markets.event_guide({"title": "CPI m/m", "currency": "USD", "actual": None, "forecast": "0.3%"})
    assert upcoming["when"].startswith("اگر بالاتر")
    assert dict(upcoming["moves"]) == {"دلار": "up", "طلا": "down", "داوجونز": "down"}
    below = markets.event_guide({"title": "CPI m/m", "currency": "USD", "actual": "0.1%", "forecast": "0.3%"})
    assert dict(below["moves"])["طلا"] == "up"
    oil = markets.event_guide({"title": "EIA Crude Oil Stocks Change", "currency": "USD"})
    assert oil["moves"] == [["نفت", "down"]]
    fed = markets.event_guide({"title": "FOMC Statement", "currency": "USD"})
    assert "سخت‌گیرانه" in fed["when"]
    assert markets.event_guide({"title": "CPI m/m", "currency": "EUR"}) == {}


def test_daily_results_use_close_day_in_journal_zone():
    tz = ZoneInfo("Asia/Tehran")
    # 21:00 UTC is 00:30 next day in Tehran, so these two trades land on different days.
    late = {"closed": True, "close_time": 1765227600, "net": -10.0}   # 2025-12-08 21:00 UTC
    early = {"closed": True, "close_time": 1765224000, "net": 25.5}   # 2025-12-08 20:00 UTC
    still_open = {"closed": False, "close_time": None, "net": 0.0}
    rows = analytics.daily_results([late, early, still_open], tz)
    assert rows == [{"date": "2025-12-08", "net": 25.5, "count": 1, "wins": 1},
                    {"date": "2025-12-09", "net": -10.0, "count": 1, "wins": 0}]


# --- Setups and master scores --------------------------------------------------
from app import masters, setups  # noqa: E402


def m15(closes, start=1_790_000_000, spread=1.0):
    return [{"time_utc": start + i * 900, "open": c, "high": c + spread, "low": c - spread, "close": c}
            for i, c in enumerate(closes)]


def test_setups_are_guessed_from_trend_and_range():
    rising = setups.context(m15([100 + i for i in range(40)]))
    assert rising["trend"] == "up" and rising["high"] == 140
    assert setups.classify("buy", 140.0, rising)[0] == "breakout"
    assert setups.classify("buy", 133.0, rising)[0] == "pullback"
    assert setups.classify("sell", 135.0, rising)[0] == "reversal"
    flat = setups.context(m15([100 + (i % 2) * 6 for i in range(40)]))
    assert flat["trend"] == "range"
    assert setups.classify("buy", 100.0, flat)[0] == "range_fade"
    assert setups.classify("sell", 103.0, flat)[0] == "other"
    assert setups.context(m15([1] * 10)) is None


def test_manual_setup_wins_and_only_earlier_bars_are_used():
    bars = m15([100 + i for i in range(40)])
    trade = {"account_id": "A", "position_id": "1", "symbol": "XAUUSD", "side": "buy",
             "entry_price": 140.0, "open_time": bars[-1]["time_utc"] + 900}
    later = {**trade, "position_id": "2", "open_time": bars[10]["time_utc"]}
    rows = [trade, dict(trade, position_id="3"), later]
    setups.attach(rows, {"XAUUSD": bars}, {("A", "3"): {"setup": "second_entry"}})
    assert rows[0]["setup"] == "breakout" and rows[0]["setup_source"] == "auto"
    assert rows[1]["setup"] == "second_entry" and rows[1]["setup_label"] == "ورود دوم"
    assert rows[2]["setup"] is None and rows[2]["setup_label"] == "نامعلوم"  # too few earlier bars


def test_candles_are_requested_for_traded_symbols(conn):
    apply_sync(conn, SyncIn(account=ACC, deals=[deal(1, 1, "buy", "in", 1, 100, NOW)]), NOW)
    assert setups.candle_requests(conn, NOW) == ["CANDLES|XAUUSD|M15|0|5000"]
    bars = [[NOW + i * 900, 100, 101, 99, 100.5, 3] for i in range(3)]
    apply_sync(conn, SyncIn(account=ACC, candles=[{"symbol": "XAUUSD", "tf": "M15", "bars": bars}]), NOW)
    assert setups.candle_requests(conn, NOW) == [f"CANDLES|XAUUSD|M15|{NOW + 1800}|5000"]
    assert conn.execute("SELECT MIN(time_utc) FROM candles").fetchone()[0] == NOW - 7200


def fake_trades(rs, setup="pullback", session_hour=13):
    day = 1_790_000_000 - 1_790_000_000 % 86400
    return [{"closed": True, "r_multiple": r, "net": r * 10, "close_time": day + i * 86400 + 3600,
             "open_time": day + i * 86400 + session_hour * 3600, "setup": setup,
             "setup_label": setups.SETUPS.get(setup, setup), "symbol": "XAUUSD", "side": "buy"}
            for i, r in enumerate(rs)]


def test_sqn_and_monte_carlo():
    rs = [2, -1, 2, -1, 1.5, -1] * 5
    q = masters.sqn(rs)
    assert q["n"] == 30 and q["expectancy_r"] == 0.417 and 1.0 < q["value"] < 2.0
    mc = masters.monte_carlo(rs, risk_pct=1, horizon=100)
    assert mc["median_return"] > 0 and mc["p5_return"] < mc["median_return"] < mc["p95_return"]
    assert 0 < mc["dd_median"] <= mc["dd_p95"] and len(mc["fan"]) == 51 and mc["fan"][-1]["step"] == 100
    assert masters.monte_carlo(rs, risk_pct=1, horizon=100) == mc  # seeded, so repeatable
    assert masters.monte_carlo(rs[:5]) is None


def test_trader_equation_per_setup_and_circle_of_competence():
    trades = fake_trades([2, -1] * 10, "pullback") + fake_trades([-1, -1, 1] * 6, "breakout", session_hour=3)
    b = masters.brooks(trades)
    rows = {r["setup"]: r for r in b["setups"]}
    assert rows["pullback"]["equation_r"] == 0.5 and rows["pullback"]["needed_win_rate"] == 33.3
    assert rows["breakout"]["equation_r"] < 0 and rows["breakout"]["reliable"]
    c = masters.buffett(trades)
    verdicts = {(x["setup"], x["session"]): x["verdict"] for x in c["combos"]}
    assert verdicts[("پول‌بک در جهت روند", "هم‌پوشانی لندن و نیویورک")] == "inside"
    assert verdicts[("شکست سقف یا کف", "آسیا")] == "outside"
    assert c["outside_count"] == 18 and c["outside_net"] == -60


def test_masters_api(client):
    data = client.get("/api/masters?risk=1&horizon=50").json()
    assert data["tharp"]["sqn"] is None and data["brooks"]["setups"] == [] and data["buffett"]["score"] is None
    assert client.get("/api/masters?risk=50").status_code == 422
