"""
Offline tests of current user market queries (sell listings, buy orders, history)
served by `Modern Market` actions endpoint.

Fixtures in ``tests/data`` are trimmed real responses with ids replaced.
"""

import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from aiosteampy.client.components.market import (
    MarketComponent,
    MarketHistoryEventType,
    UserListingsCategory,
)
from aiosteampy.client.components.market.market import user_query_page_size
from aiosteampy.client.components.market.urls import MARKET_ACTIONS_URL
from aiosteampy.client.constants import Currency
from aiosteampy.constants import EResult
from aiosteampy.exceptions import EResultError, SteamError
from aiosteampy.id import SteamID

DATA_DIR = Path(__file__).parent / "data"
STEAM_ID = SteamID(76561197960287930)


def load(name: str) -> dict:
    return json.loads((DATA_DIR / name).read_text())


def page(data: dict, **data_overrides) -> dict:
    """Copy of fixture ``data`` with ``data`` object fields overridden."""
    return {"data": {**data["data"], **data_overrides}}


class FakeTransport:
    """Transport stub: returns queued responses in order and records requests."""

    def __init__(self, *responses: dict):
        self.responses = list(responses)
        self.requests: list[dict] = []

    async def request(self, method, url, *, params=None, headers=None, response_mode="json", **kwargs):
        self.requests.append({"method": method, "url": url, "params": params, "headers": headers})
        return SimpleNamespace(content=self.responses.pop(0))

    # modern market opt-out cookie handling of component init
    def add_cookie(self, *args, **kwargs): ...

    def remove_cookie(self, *args, **kwargs): ...

    def has_cookie(self, *args, **kwargs):
        return False

    def qps(self) -> list[list]:
        return [json.loads(r["params"]["qp"]) for r in self.requests]


def create_market(*responses: dict) -> tuple[MarketComponent, FakeTransport]:
    transport = FakeTransport(*responses)
    session = SimpleNamespace(transport=transport, steam_id=STEAM_ID)
    return MarketComponent(session, SimpleNamespace(currency=Currency.USD)), transport  # type: ignore


def test_page_size_rule():
    assert user_query_page_size(0) == 50
    assert user_query_page_size(50) == 25
    assert user_query_page_size(75) == 25


class TestSellListings:
    @pytest.mark.asyncio
    async def test_get_page(self):
        market, transport = create_market(load("my_listings.json"))

        result = await market.get_user_sell_listings()

        request = transport.requests[0]
        assert request["method"] == "GET"
        assert request["url"] == MARKET_ACTIONS_URL
        assert request["params"]["q"] == "QueryMyListings"
        assert transport.qps() == [[0, 50, {"bGetAllData": True, "category": "active"}]]
        assert request["headers"]["x-valve-request-type"] == "queryAction"
        assert request["headers"]["Referer"].endswith("/market/activelistings")

        assert result.more is True
        assert result.total == 52
        assert len(result.listings) == 2

        listing = result.listings[0]
        assert listing.id == 1000
        assert listing.lister == STEAM_ID
        assert listing.active is True
        assert listing.created_at == datetime.fromtimestamp(1795989676, UTC)
        assert listing.item.market_id == 1000
        assert listing.item.asset_id == 1001
        assert listing.item.description.market_hash_name == "Sealed Graffiti | Hop (Bazooka Pink)"
        assert listing.original.currency is Currency.USD
        assert listing.original.price == 71
        assert listing.original.fee == 10
        assert listing.original.total_cost == 81

    @pytest.mark.asyncio
    async def test_category(self):
        market, transport = create_market(page(load("my_listings.json"), rgListings=[], bMore=False, cTotalListings=0))

        result = await market.get_user_sell_listings(UserListingsCategory.TO_CONFIRM, start=25)

        assert transport.qps() == [[25, 25, {"bGetAllData": True, "category": "pendingconfirmation"}]]
        assert result.listings == []
        assert result.more is False
        assert result.total == 0

    @pytest.mark.asyncio
    async def test_iterate_pages(self):
        data = load("my_listings.json")
        market, transport = create_market(data, data, page(data, bMore=False))

        pages = [listings async for listings in market.user_sell_listings()]

        assert len(pages) == 3
        assert [qp[:2] for qp in transport.qps()] == [[0, 50], [50, 25], [75, 25]]

    @pytest.mark.asyncio
    async def test_iterate_stops_on_empty_page(self):
        data = load("my_listings.json")
        market, transport = create_market(data, page(data, rgListings=[]))

        pages = [listings async for listings in market.user_sell_listings()]

        assert [len(p) for p in pages] == [2, 0]
        assert len(transport.requests) == 2

    @pytest.mark.asyncio
    async def test_skip_listing_without_description(self):
        data = load("my_listings.json")
        entries = data["data"]["rgListings"]
        market, _ = create_market(page(data, rgListings=[{"listing": entries[0]["listing"]}, entries[1]]))

        result = await market.get_user_sell_listings()

        assert [listing.id for listing in result.listings] == [1002]

    @pytest.mark.asyncio
    async def test_iterate_from_start(self):
        data = load("my_listings.json")
        market, transport = create_market(page(data, bMore=False))

        pages = [listings async for listings in market.user_sell_listings(UserListingsCategory.ON_HOLD, start=50)]

        assert len(pages) == 1
        assert transport.qps() == [[50, 25, {"bGetAllData": True, "category": "onhold"}]]

    @pytest.mark.asyncio
    async def test_get_user_listing_stops_on_match(self):
        market, transport = create_market(load("my_listings.json"))

        listing = await market.get_user_listing(1002)

        assert listing is not None and listing.id == 1002
        assert len(transport.requests) == 1

    @pytest.mark.asyncio
    async def test_get_user_listing_to_confirm(self):
        data = load("my_listings.json")
        market, transport = create_market(page(data, bMore=False))

        listing = await market.get_user_listing(need_confirmation=True)

        assert listing is not None
        assert transport.qps()[0][2]["category"] == "pendingconfirmation"


class TestBuyOrders:
    @pytest.mark.asyncio
    async def test_get_page(self):
        market, transport = create_market(load("my_buy_orders.json"))

        result = await market.get_user_buy_orders()

        request = transport.requests[0]
        assert request["params"]["q"] == "QueryMyBuyOrders"
        assert transport.qps() == [[0, 50, True]]
        assert request["headers"]["Referer"].endswith("/market/buyorders")

        assert result.more is True
        assert result.total == 52
        assert len(result.orders) == 2

        order = result.orders[0]
        assert order.id == 1004
        assert order.price == 44
        assert order.quantity == 1
        assert order.quantity_remaining == 1
        assert order.created_at == datetime.fromtimestamp(1796295365, UTC)
        assert order.item_description.market_hash_name == "Sticker | zont1x (Holo) | Austin 2025"

    @pytest.mark.asyncio
    async def test_skip_order_without_description(self):
        data = load("my_buy_orders.json")
        entries = data["data"]["rgBuyOrders"]
        market, _ = create_market(page(data, rgBuyOrders=[{"order": entries[0]["order"]}, entries[1]]))

        result = await market.get_user_buy_orders()

        assert [o.id for o in result.orders] == [1005]

    @pytest.mark.asyncio
    async def test_iterate_pages(self):
        data = load("my_buy_orders.json")
        market, transport = create_market(data, page(data, bMore=False))

        orders = [order async for orders in market.user_buy_orders() for order in orders]

        assert len(orders) == 4
        assert transport.qps() == [[0, 50, True], [50, 25, True]]

    @pytest.mark.asyncio
    async def test_iterate_stops_on_empty_page(self):
        data = load("my_buy_orders.json")
        market, transport = create_market(data, page(data, rgBuyOrders=[]))  # `bMore` stays true

        pages = [orders async for orders in market.user_buy_orders()]

        assert [len(p) for p in pages] == [2, 0]
        assert len(transport.requests) == 2

    @pytest.mark.asyncio
    async def test_page_without_descriptions_does_not_stop_iteration(self):
        data = load("my_buy_orders.json")
        no_descriptions = [{"order": e["order"]} for e in data["data"]["rgBuyOrders"]]
        market, transport = create_market(page(data, rgBuyOrders=no_descriptions), page(data, bMore=False))

        pages = [orders async for orders in market.user_buy_orders()]

        assert [len(p) for p in pages] == [0, 2]
        assert len(transport.requests) == 2

    @pytest.mark.asyncio
    async def test_get_user_buy_order_stops_on_match(self):
        data = load("my_buy_orders.json")
        market, transport = create_market(data, page(data, bMore=False))

        order = await market.get_user_buy_order(1005)

        assert order is not None and order.id == 1005
        assert len(transport.requests) == 1

    @pytest.mark.asyncio
    async def test_get_user_buy_order_not_found(self):
        data = load("my_buy_orders.json")
        market, transport = create_market(data, page(data, bMore=False))

        assert await market.get_user_buy_order(1) is None
        assert len(transport.requests) == 2


class TestMarketHistory:
    @pytest.mark.asyncio
    async def test_get_page(self):
        market, transport = create_market(load("my_history.json"))

        history = await market.get_user_market_history()

        request = transport.requests[0]
        assert request["params"]["q"] == "QueryMyHistory"
        assert transport.qps() == [[0, 50]]
        assert request["headers"]["Referer"].endswith("/market/history")
        assert history.more is True

        sold, purchased = history.events

        assert sold.type is MarketHistoryEventType.SOLD
        assert sold.time == datetime.fromtimestamp(1796400343.817, UTC)
        assert sold.listing.id == 1006
        assert sold.listing.listed_at == datetime.fromtimestamp(1796320848, UTC)
        assert sold.listing.time_sold == sold.time
        assert sold.listing.received_amount == 58
        assert sold.listing.received_currency is Currency.USD
        assert sold.listing.values.price == 58
        assert sold.listing.paid_amount is None
        assert sold.listing.item.asset_id == 1007
        assert sold.listing.item.unowned_context_id == 16
        assert sold.listing.item.description.market_hash_name == "Sticker | doc (Foil, Ranked) | Cologne 2026"

        assert purchased.type is MarketHistoryEventType.PURCHASED
        assert purchased.listing.item.asset_id == 1009
        assert purchased.listing.item.unowned_id == 1010
        assert purchased.listing.paid_amount == 6
        assert purchased.listing.paid_fee == 2
        assert purchased.listing.added_tax == 0
        assert purchased.listing.values.currency is Currency.USD
        assert purchased.listing.values.total_cost == 8
        assert purchased.listing.received_amount is None
        assert purchased.listing.time_sold == purchased.time
        assert purchased.listing.item.description.market_hash_name == "Golden Tree"

    @pytest.mark.asyncio
    async def test_iterate_pages(self):
        data = load("my_history.json")
        market, transport = create_market(data, data, page(data, bMore=False))

        events = [event async for events in market.user_market_history() for event in events]

        assert len(events) == 6
        assert transport.qps() == [[0, 50], [50, 25], [75, 25]]

    @pytest.mark.asyncio
    async def test_page_without_descriptions_does_not_stop_iteration(self):
        data = load("my_history.json")
        no_descriptions = [{k: v for k, v in e.items() if k != "description"} for e in data["data"]["rgEvents"]]
        market, transport = create_market(page(data, rgEvents=no_descriptions), page(data, bMore=False))

        pages = [events async for events in market.user_market_history()]

        assert [len(p) for p in pages] == [0, 2]
        assert len(transport.requests) == 2

    @pytest.mark.asyncio
    async def test_stop_on_empty_page(self):
        data = load("my_history.json")
        market, transport = create_market(data, page(data, rgEvents=[]))  # `bMore` stays true

        pages = [events async for events in market.user_market_history(start=25)]

        assert [len(p) for p in pages] == [2, 0]
        assert transport.qps() == [[25, 25], [50, 25]]

    @pytest.mark.asyncio
    async def test_skip_unknown_event_type(self):
        data = load("my_history.json")
        sold, purchased = data["data"]["rgEvents"]
        market, _ = create_market(page(data, rgEvents=[{**sold, "event_type": 2, "purchase": {}}, purchased]))

        history = await market.get_user_market_history(count=100)  # ignored

        assert [e.type for e in history.events] == [MarketHistoryEventType.PURCHASED]


class TestModernMarketOptOut:
    @pytest.mark.asyncio
    async def test_queries_work_with_opt_out_cookie(self):
        """`Steam` serves these queries with opt-out cookie too, which library sets by default."""

        market, transport = create_market(
            page(load("my_listings.json"), bMore=False),
            page(load("my_buy_orders.json"), bMore=False),
            page(load("my_history.json"), bMore=False),
        )
        transport.has_cookie = lambda *args, **kwargs: True

        assert len((await market.get_user_sell_listings()).listings) == 2
        assert len((await market.get_user_buy_orders()).orders) == 2
        assert len((await market.get_user_market_history()).events) == 2


class TestErrors:
    @pytest.mark.asyncio
    async def test_eresult_error(self):
        market, _ = create_market({"data": {"eResult": 21}})

        with pytest.raises(EResultError) as exc_info:
            await market.get_user_buy_orders()

        assert exc_info.value.result is EResult.NOT_LOGGED_ON

    @pytest.mark.asyncio
    @pytest.mark.parametrize("response", [{}, {"data": None}, None])
    async def test_empty_response(self, response):
        market, _ = create_market(response)

        with pytest.raises(SteamError):
            await market.get_user_market_history()


class TestDeprecatedUserListings:
    @pytest.mark.asyncio
    async def test_compose_all_queries(self):
        listings = load("my_listings.json")
        buy_orders = load("my_buy_orders.json")
        market, transport = create_market(
            listings,  # active, first page
            page(listings, bMore=False),  # active, last page
            page(listings, bMore=False),  # to confirm, single page
            page(buy_orders, bMore=False),  # buy orders, single page
        )

        with pytest.warns(DeprecationWarning):
            active, to_confirm, orders, total = await market.get_user_listings()

        assert [r["params"]["q"] for r in transport.requests] == [
            "QueryMyListings",
            "QueryMyListings",
            "QueryMyListings",
            "QueryMyBuyOrders",
        ]
        assert [qp[:2] for qp in transport.qps()[:2]] == [[0, 50], [50, 25]]
        assert transport.qps()[2][2]["category"] == "pendingconfirmation"
        assert len(active) == 4
        assert len(to_confirm) == 2
        assert len(orders) == 2
        assert total == 52

    @pytest.mark.asyncio
    async def test_collect_count_of_active_listings(self):
        listings = load("my_listings.json")
        market, transport = create_market(
            listings,  # active, 2 listings, more
            listings,  # active, 2 listings, more - enough for count
            page(listings, bMore=False),  # to confirm
            page(load("my_buy_orders.json"), bMore=False),  # buy orders
        )

        with pytest.warns(DeprecationWarning):
            active, *_ = await market.get_user_listings(start=25, count=3)

        assert len(active) == 3
        assert [qp[:2] for qp in transport.qps()[:2]] == [[25, 25], [50, 25]]
