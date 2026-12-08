import json
import re
from collections.abc import AsyncGenerator, Awaitable
from contextlib import suppress
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Callable, overload
from urllib.parse import unquote

from ....constants import EResult, SteamURL
from ....exceptions import (
    EmailConfirmationRequired,
    EResultError,
    MobileConfirmationRequired,
    SteamError,
)
from ....session import SteamSession
from ....transport import TransportResponse, TransportResponseError
from ...app import App, AppContext
from ...constants import Currency
from ...econ import EconItem, ItemDescription, ItemDescriptionsMap, create_ident_code
from ...state import SteamState, WalletInfo

if TYPE_CHECKING:  # decouple components from guard
    from ....guard import SteamConfirmations

from .exceptions import InsufficientBalance, ListingRemoved, AlreadyPurchased, InventoryFull
from .models import (
    BuyOrder,
    BuyOrderStatus,
    Listing,
    ListingValues,
    MarketAvailability,
    MarketEligibility,
    MarketHistoryEvent,
    MarketHistoryEventType,
    MarketHistoryListing,
    MarketHistoryListingItem,
    MarketListing,
    MarketListingItem,
    MarketListingStatus,
    PriceHistoryEntry,
    UserBuyOrders,
    UserListings,
    UserListingsCategory,
    UserMarketHistory,
    UserSellListings,
    UserMarketListing,
)
from .public import MARKET_URL, MarketPublicComponent
from .urls import MARKET_ACTIONS_URL
from .utils import buyer_pays_to_receive, calc_market_listing_fee

PRICE_ENTRY_TIME_FORMAT = "%b %d %Y %H: %z"
TRADE_ELIGIBILITY_COOKIE = "webTradeEligibility"

# Steam current page size of user market queries (listings, buy orders, history),
# any other window is rejected with 400 Bad Request
USER_QUERY_PAGE_SIZE = 50


def user_query_page_size(start: int) -> int:
    """Page size `Steam` accepts for a user market query page starting at ``start`` index."""
    return USER_QUERY_PAGE_SIZE


def user_query_page(
    data: dict,
    start: int,
    legacy_key: str,
    legacy_total_key: str | None = None,
) -> tuple[list[dict], bool, int]:
    """
    Unpack a page of user market query: entries, whether there are more pages after it, total count.

    `Steam` serves entries in ``rgItems`` with ``cTotal`` total count, there is no "more" flag.
    Former layout (entries in ``legacy_key``, ``bMore``, total in ``legacy_total_key``) is still read.
    Same as `Steam` web page, an empty page stops pagination even if `Steam` claims more.
    """

    if "rgItems" in data or "cTotal" in data:
        entries: list[dict] = data.get("rgItems") or []
        total = int(data.get("cTotal") or 0)
        more = start + len(entries) < total
    else:
        entries = data.get(legacy_key) or []
        total = int(data.get(legacy_total_key) or 0) if legacy_total_key else 0
        more = bool(data.get("bMore"))

    return entries, more and bool(entries), total


class MarketComponent(MarketPublicComponent):
    """Component for working with `Steam Market`. Requires authentication."""

    __slots__ = ("_session", "_conf")

    _state: SteamState

    def __init__(self, session: SteamSession, state: SteamState, confirmation: "SteamConfirmations | None" = None):
        super().__init__(session.transport, state)

        self._session = session
        self._conf = confirmation

    @property
    def confirmations(self) -> "SteamConfirmations | None":
        """`Steam` mobile confirmations manager."""
        return self._conf

    def _user_query_descriptions(self, entries: list[dict], item_descriptions_map: ItemDescriptionsMap):
        """Extract item descriptions of ``entries`` of user market queries to ``item_descriptions_map`` dict."""

        for entry in entries:
            descr_data = entry.get("description")
            if not descr_data:  # ignore entries with invalid outdated descriptions
                continue

            key = create_ident_code(descr_data["instanceid"], descr_data["classid"], descr_data["appid"])
            if key not in item_descriptions_map:
                item_descriptions_map[key] = self._create_item_descr(descr_data)

    async def _query_user_market(self, query: str, referer: str, start: int, *args) -> dict:
        """
        Request a page of current user market data (listings, buy orders, history)
        from `Modern Market` actions endpoint.

        :param query: name of the query action.
        :param referer: path of the market page which performs the query.
        :param start: start index of the page.
        :param args: extra query parameters after the window (``start``, ``count``).
        :return: ``data`` object of the response.
        :raises EResultError: ordinary reasons.
        :raises TransportError: ordinary reasons.
        :raises SteamError: empty/malformed response.
        """

        qp = [start, user_query_page_size(start), *args]
        params = {"q": query, "qp": json.dumps(qp, separators=(",", ":"))}
        headers = {"Referer": str(MARKET_URL / referer), "x-valve-request-type": "queryAction"}

        r = await self._transport.request(
            "GET",
            MARKET_ACTIONS_URL,
            params=params,
            headers=headers,
            response_mode="json",
        )

        rj: dict = r.content  # type: ignore
        data = rj.get("data") if isinstance(rj, dict) else None
        if not data:
            raise SteamError("Empty response")

        if (res := EResult(data.get("eResult", 0))) is not EResult.OK:
            raise EResultError(res, None, rj)

        return data

    def _parse_my_listings(
        self,
        listings: list[dict],
        item_descriptions_map: ItemDescriptionsMap,
    ) -> list[UserMarketListing]:
        return [
            UserMarketListing(
                id=int(l_data["listingid"]),
                lister=self._session.steam_id,  # no need to parse data again
                created_at=datetime.fromtimestamp(l_data["time_created"], UTC),
                item=MarketListingItem(
                    context_id=int(l_data["asset"]["contextid"]),
                    asset_id=int(l_data["asset"]["id"]),
                    unowned_id=int(l_data["asset"]["unowned_id"]) if "unowned_id" in l_data["asset"] else None,
                    # owner=self._session.steam_id,
                    market_id=int(l_data["listingid"]),
                    unowned_context_id=(
                        int(l_data["asset"]["unowned_contextid"]) if "unowned_contextid" in l_data["asset"] else None
                    ),
                    amount=int(l_data["asset"]["amount"]),
                    description=item_descriptions_map[
                        create_ident_code(
                            l_data["asset"]["instanceid"],
                            l_data["asset"]["classid"],
                            l_data["asset"]["appid"],
                        )
                    ],
                    properties=self._parse_asset_properties(l_data["asset"]),
                ),
                status=MarketListingStatus(l_data["status"]),
                active=bool(l_data["active"]),
                original=ListingValues(
                    currency=Currency(int(l_data["currencyid"]) - 2000),
                    price=int(l_data["price"]),
                    fee=int(l_data["fee"]),
                    steam_fee=int(l_data.get("steam_fee", 0)),
                    publisher_fee=int(l_data.get("publisher_fee", 0)),
                ),
                converted=ListingValues(
                    currency=Currency(int(l_data["converted_currencyid"]) - 2000),
                    price=int(l_data.get("converted_price", 0)),
                    fee=int(l_data.get("converted_fee", 0)),
                    steam_fee=int(l_data.get("converted_steam_fee", 0)),
                    publisher_fee=int(l_data.get("converted_publisher_fee", 0)),
                ),
            )
            for l_data in listings
        ]

    @staticmethod
    def _parse_buy_orders(entries: list[dict], item_descriptions_map: ItemDescriptionsMap) -> list[BuyOrder]:
        buy_orders = []
        for entry in entries:
            descr_data = entry.get("description")
            if not descr_data:  # ignore orders with invalid outdated descriptions
                continue

            o_data = entry["order"]
            buy_orders.append(
                BuyOrder(
                    id=int(o_data["buy_orderid"]),
                    price=int(o_data["price"]),
                    item_description=item_descriptions_map[
                        create_ident_code(
                            descr_data["instanceid"],
                            descr_data["classid"],
                            descr_data["appid"],
                        )
                    ],
                    quantity=int(o_data["quantity"]),
                    quantity_remaining=int(o_data["quantity_remaining"]),
                    created_at=(
                        datetime.fromtimestamp(o_data["time_created"], UTC) if "time_created" in o_data else None
                    ),
                )
            )

        return buy_orders

    async def get_user_sell_listings(
        self,
        category: UserListingsCategory = UserListingsCategory.ACTIVE,
        *,
        start: int = 0,
        # share mapping with iterator method
        _item_descriptions_map: ItemDescriptionsMap | None = None,
    ) -> UserSellListings:
        """
        Get a page of current user sell listings.

        .. note::
            * Pagination can be achieved by passing ``start`` arg.
            * Page size is dictated by `Steam`: every page holds 50 listings.

        :param category: category of listings.
        :param start: start index.
        :return: listings of the page, whether there are more listings, total count of listings.
        :raises EResultError: ordinary reasons.
        :raises TransportError: ordinary reasons.
        :raises SteamError: empty/malformed response.
        """

        data = await self._query_user_market(
            "QueryMyListings",
            "activelistings",
            start,
            {"bGetAllData": True, "category": category.value},
        )

        entries, more, total = user_query_page(data, start, "rgListings", "cTotalListings")

        _item_descriptions_map = {} if _item_descriptions_map is None else _item_descriptions_map
        self._user_query_descriptions(entries, _item_descriptions_map)

        return UserSellListings(
            # ignore listings with invalid outdated descriptions
            self._parse_my_listings([e["listing"] for e in entries if e.get("description")], _item_descriptions_map),
            more,
            total,
        )

    async def user_sell_listings(
        self,
        category: UserListingsCategory = UserListingsCategory.ACTIVE,
        *,
        start: int = 0,
    ) -> AsyncGenerator[list[UserMarketListing], None]:
        """
        Get current user sell listings as async generator to paginate over.

        :param category: category of listings.
        :param start: start index.
        :return: ``AsyncGenerator`` that yields list of listings.
        :raises EResultError: ordinary reasons.
        :raises TransportError: ordinary reasons.
        :raises SteamError: empty/malformed response.
        """

        _item_descriptions_map = {}

        more_listings = True
        while more_listings:
            page = await self.get_user_sell_listings(
                category,
                start=start,
                _item_descriptions_map=_item_descriptions_map,
            )
            start += user_query_page_size(start)
            more_listings = page.more

            yield page.listings

    async def get_user_buy_orders(
        self,
        *,
        start: int = 0,
        # share mapping with iterator method
        _item_descriptions_map: ItemDescriptionsMap | None = None,
    ) -> UserBuyOrders:
        """
        Get a page of current user buy orders.

        .. note::
            * Pagination can be achieved by passing ``start`` arg.
            * Page size is dictated by `Steam`: every page holds 50 orders.

        :param start: start index.
        :return: buy orders of the page, whether there are more orders, total count of orders.
        :raises EResultError: ordinary reasons.
        :raises TransportError: ordinary reasons.
        :raises SteamError: empty/malformed response.
        """

        # trailing `true` - include item descriptions, `Steam` returns only total count otherwise
        data = await self._query_user_market("QueryMyBuyOrders", "buyorders", start, True)

        entries, more, total = user_query_page(data, start, "rgBuyOrders", "cTotalBuyOrders")

        _item_descriptions_map = {} if _item_descriptions_map is None else _item_descriptions_map
        self._user_query_descriptions(entries, _item_descriptions_map)

        return UserBuyOrders(self._parse_buy_orders(entries, _item_descriptions_map), more, total)

    async def user_buy_orders(self, *, start: int = 0) -> AsyncGenerator[list[BuyOrder], None]:
        """
        Get current user buy orders as async generator to paginate over.

        :param start: start index.
        :return: ``AsyncGenerator`` that yields list of buy orders.
        :raises EResultError: ordinary reasons.
        :raises TransportError: ordinary reasons.
        :raises SteamError: empty/malformed response.
        """

        _item_descriptions_map = {}

        more_orders = True
        while more_orders:
            page = await self.get_user_buy_orders(start=start, _item_descriptions_map=_item_descriptions_map)
            start += user_query_page_size(start)
            more_orders = page.more

            yield page.orders

    async def get_user_listings(self, *, start: int = 0, count: int = 100) -> UserListings:
        """
        Get current user market listings.

        .. deprecated::
            `Steam` has split this data into separate queries,
            so this method makes several requests (all listings to confirm and all buy orders pages).
            Use ``get_user_sell_listings`` and ``get_user_buy_orders`` instead.

        :param start: start index of *active listings*.
        :param count: count of *active listings* to collect, requested in pages dictated by `Steam`.
        :return: active listings, listings to confirm, buy orders, total count of active listings.
        :raises EResultError: ordinary reasons.
        :raises TransportError: ordinary reasons.
        :raises SteamError: empty/malformed response.
        """

        import warnings

        warnings.warn(
            "get_user_listings is deprecated, use get_user_sell_listings and get_user_buy_orders instead",
            DeprecationWarning,
            stacklevel=2,
        )

        active = []
        total = 0
        _item_descriptions_map = {}
        while len(active) < count:
            page = await self.get_user_sell_listings(start=start, _item_descriptions_map=_item_descriptions_map)
            active.extend(page.listings)
            total = page.total
            start += user_query_page_size(start)
            if not page.more:
                break

        to_confirm = []
        async for listings in self.user_sell_listings(UserListingsCategory.TO_CONFIRM):
            to_confirm.extend(listings)

        buy_orders = []
        async for orders in self.user_buy_orders():
            buy_orders.extend(orders)

        return UserListings(active[:count], to_confirm, buy_orders, total)

    async def user_listings(
        self,
        *,
        start: int = 0,
        count: int | None = None,
    ) -> AsyncGenerator[list[UserMarketListing], None]:
        """
        Get current user *active* market listings as async generator to paginate over.

        .. seealso:: ``user_sell_listings``.

        :param start: start index.
        :param count: ignored, page size is dictated by `Steam`.
        :return: ``AsyncGenerator`` that yields list of active listings.
        :raises EResultError: ordinary reasons.
        :raises TransportError: ordinary reasons.
        :raises SteamError: empty/malformed response.
        """

        async for listings in self.user_sell_listings(start=start):
            yield listings

    @overload
    async def get_user_listing(
        self,
        obj: int = ...,
        *,
        need_confirmation: bool = ...,
        asset_id: int = ...,
        ident_code: str = ...,
    ) -> UserMarketListing | None: ...
    @overload
    async def get_user_listing(self, obj: Callable[[UserMarketListing], bool]) -> UserMarketListing | None: ...
    async def get_user_listing(
        self,
        obj: int | Callable[[UserMarketListing], bool] | None = None,
        *,
        need_confirmation: bool = False,
        asset_id: int | None = None,
        ident_code: str | None = None,
    ) -> UserMarketListing | None:
        """
        Iterate over current user sell listings pages
        until find *first one* that satisfies passed arguments.

        :param obj: `listing id` or `predicate` function.
        :param need_confirmation: get listing from `to_confirm` list.
        :param asset_id: asset id of listing item.
        :param ident_code: ident code of listing item.
        :return: ``UserMarketListing`` or ``None``.
        :raises EResultError: ordinary reasons.
        :raises TransportError: ordinary reasons.
        :raises ValueError: required arguments not provided.
        """

        if not sum(map(bool, (obj, need_confirmation, asset_id, ident_code))):
            raise ValueError("At least one of arguments must be provided")

        if callable(obj):
            predicate = obj
        else:

            def predicate(listing: UserMarketListing):
                if obj is not None and listing.id != obj:
                    return False
                if asset_id is not None and listing.item.asset_id != asset_id:
                    return False
                if ident_code is not None and listing.item.id != ident_code:
                    return False

                return True

        category = UserListingsCategory.TO_CONFIRM if need_confirmation else UserListingsCategory.ACTIVE
        async for listings in self.user_sell_listings(category):
            with suppress(StopIteration):  # iterate until find first one that satisfies predicate
                return next(filter(predicate, listings))

    async def get_user_buy_order(self, obj: int | Callable[[BuyOrder], bool]) -> BuyOrder | None:
        """
        Iterate over current user buy orders pages
        until find *first one* that satisfies passed arguments.

        :param obj: `order id` or predicate function.
        :return: ``BuyOrder`` or ``None``.
        :raises EResultError: ordinary reasons.
        :raises TransportError: ordinary reasons.
        """

        if callable(obj):
            predicate = obj
        else:

            def predicate(order: BuyOrder):
                return order.id == obj

        async for orders in self.user_buy_orders():
            with suppress(StopIteration):
                return next(filter(predicate, orders))

    @overload
    async def place_sell_listing(
        self,
        obj: EconItem,
        *,
        price: int,
    ) -> int | None: ...

    @overload
    async def place_sell_listing(
        self,
        obj: EconItem,
        *,
        to_receive: int,
    ) -> int | None: ...
    @overload
    async def place_sell_listing(
        self,
        obj: int,
        app_ctx: AppContext,
        *,
        price: int,
    ) -> int | None: ...
    @overload
    async def place_sell_listing(
        self,
        obj: int,
        app_ctx: AppContext,
        *,
        to_receive: int,
    ) -> int | None: ...
    async def place_sell_listing(
        self,
        obj: EconItem | int,
        app_ctx: AppContext | None = None,
        *,
        price: int | None = None,
        to_receive: int | None = None,
    ) -> int | None:
        """
        Create and place sell listing.

        .. note::
            * Money should be only and **only in account wallet currency**.
            * ``price`` or ``to_receive`` is integers equal to cents.

        :param obj: ``EconItem`` to list on market or it's `asset id`.
        :param app_ctx: ``AppContext`` of item.
        :param price: money that *buyer must pay*, including fees.
        :param to_receive: money that listener will *receive*.
        :return: `listing id` or ``None``.
        :raises EResultError: ordinary reasons.
        :raises TransportError: ordinary reasons.
        :raises MobileConfirmationRequired: action requires mobile app confirmation.
        :raises EmailConfirmationRequired: action requires email confirmation.
        """

        # flow: place sell listing -> listing created but not active -> allow confirmation -> listing activated

        if isinstance(obj, EconItem):
            asset_id = obj.asset_id
            app_ctx = obj.app_context

            if not obj.description.marketable:
                raise ValueError("Item is not marketable")

        else:
            asset_id = obj

        # prevent user from mistake and potentially money loss
        if to_receive and price:
            raise ValueError("The `price` and `to_receive` arguments are mutually exclusive")
        elif type(price) is float or type(to_receive) is float:
            raise ValueError("The `price` and `to_receive` arguments should be integers")

        if not to_receive:
            to_receive = buyer_pays_to_receive(
                price,
                publisher_fee=self._state.publisher_fee,
                steam_fee=self._state.steam_fee,
                wallet_fee_min=self._state.wallet_fee_min,
                wallet_fee_base=self._state.wallet_fee_base,
            )[2]

        data = {
            "assetid": asset_id,
            "sessionid": self._session.session_id,
            "contextid": app_ctx.context_id,
            "appid": app_ctx.app.id,
            "amount": 1,
            "price": to_receive,
        }
        r = await self._transport.request(
            "POST",
            MARKET_URL / "sellitem/",
            data=data,
            # there must be profile alias, but who cares
            headers={"Referer": str(SteamURL.COMMUNITY / f"profiles/{self._session.steam_id}/inventory")},
            response_mode="json",
        )
        rj: dict = r.content

        if rj.get("needs_mobile_confirmation"):
            if self._conf is None:
                conf_key = create_ident_code(asset_id, app_ctx.context_id, app_ctx.app.id)
                raise MobileConfirmationRequired(conf_key)

            conf = await self._conf.confirm_sell_listing(asset_id, app_ctx)
            return conf.creator_id  # listing id

        elif rj.get("needs_email_confirmation"):
            raise EmailConfirmationRequired

        EResultError.check_data(rj)

    def cancel_sell_listing(self, obj: UserMarketListing | int) -> Awaitable[TransportResponse]:
        """
        Cancel current user active sell listing.

        :param obj: ``UserMarketListing`` or `listing id`.
        """

        listing_id = obj.id if isinstance(obj, UserMarketListing) else obj
        return self._transport.request(
            "POST",
            MARKET_URL / f"removelisting/{listing_id}",
            data={"sessionid": self._session.session_id},
            headers={"Referer": str(MARKET_URL)},
            response_mode="meta",
        )

    @overload
    async def place_buy_order(
        self,
        obj: ItemDescription,
        *,
        price: int,
        quantity: int = ...,
        confirmation_id: int = ...,
    ) -> int: ...
    @overload
    async def place_buy_order(
        self,
        obj: str,
        app: App,
        *,
        price: int,
        quantity: int = ...,
        confirmation_id: int = ...,
    ) -> int: ...
    async def place_buy_order(
        self,
        obj: str | ItemDescription,
        app: App | None = None,
        *,
        price: int,
        quantity: int = 1,
        confirmation_id: int = 0,
    ) -> int:
        """
        Place buy order.

        :param obj: ``ItemDescription`` or `market hash name` of item that needs to be bought.
        :param app: `Steam` app.
        :param price: how much will be paid for single item.
        :param quantity: how many items need to be bought.
        :param confirmation_id: `confirmation id` of order.
        :return: `buy order id` or ``BuyOrder``.
        :raises EResultError: ordinary reasons.
        :raises TransportError: ordinary reasons.
        :raises MobileConfirmationRequired: action requires mobile app confirmation.
        """

        # flow:
        # place buy order
        # -> get "need_confirmation" data with conf id
        # (browser repeat create buy order request with conf id every few seconds)
        # -> allow confirmation
        # -> placing buy order return success
        # -> browser get order status

        if isinstance(obj, ItemDescription):
            name = obj.market_hash_name
            app = obj.app
        else:
            name = obj

        data = {
            "sessionid": self._session.session_id,
            "currency": self._state.currency,
            "appid": app.id,
            "market_hash_name": name,
            "price_total": price * quantity,
            "quantity": quantity,
            "confirmation": confirmation_id,
        }

        try:
            r = await self._transport.request(
                "POST",
                MARKET_URL / "createbuyorder/",
                data=data,
                headers={"Referer": str(MARKET_URL / f"listings/{app.id}/{name}")},
                response_mode="json",
            )
        except TransportResponseError as e:
            if e.status == 406:  # need confirmation
                assert type(e.content) is bytes
                rj: dict = json.loads(e.content.decode())
            else:
                raise e
        else:
            rj: dict = r.content  # type: ignore

        if rj.get("need_confirmation"):
            confirmation_id = int(rj["confirmation"]["confirmation_id"])

            if self._conf is None:
                raise MobileConfirmationRequired(confirmation_id)

            conf = await self._conf.get(confirmation_id)
            await self._conf.accept(conf)

            return await self.place_buy_order(
                obj,
                app,
                price=price,
                quantity=quantity,
                confirmation_id=confirmation_id,
            )

        EResultError.check_data(rj)

        return int(rj["buy_orderid"])

    async def get_buy_order_status(self, obj: BuyOrder | int) -> BuyOrderStatus:
        """
        Get buy order status.

        :param obj: ``BuyOrder`` or `buy order id`.
        :return: ``BuyOrderStatus``.
        :raises EResultError: ordinary reasons.
        :raises TransportError: ordinary reasons.
        """

        if isinstance(obj, BuyOrder):
            buy_order_id = obj.id
            headers = {"Referer": str(obj.item_description.market_url)}  # at least there
        else:
            buy_order_id = obj
            headers = None

        try:
            r = await self._transport.request(
                "GET",
                MARKET_URL / "getbuyorderstatus/",
                params={"sessionid": self._session.session_id, "buy_orderid": buy_order_id},
                headers=headers,
                response_mode="json",
            )
        except TransportResponseError as e:
            if e.status == 406:  # also need confirmation
                assert type(e.content) is bytes
                rj: dict = json.loads(e.content.decode())
            else:
                raise e
        else:
            rj: dict = r.content  # type: ignore

        if rj.get("need_confirmation"):
            return BuyOrderStatus(need_confirmation=True)

        EResultError.check_data(rj)

        return BuyOrderStatus(
            active=bool(rj["active"]),
            purchased=bool(rj["purchased"]),
            quantity=int(rj["quantity"]),
            quantity_remaining=int(rj["quantity_remaining"]),
        )

    def cancel_buy_order(self, order: int | BuyOrder) -> Awaitable[TransportResponse]:
        """
        Cancel current user active buy order.

        :param order: ``BuyOrder`` or `buy order id`.
        :raises TransportError: ordinary reasons.
        """

        if isinstance(order, BuyOrder):
            order_id = order.id
        else:
            order_id = order

        return self._transport.request(
            "POST",
            MARKET_URL / "cancelbuyorder/",
            data={"sessionid": self._session.session_id, "buy_orderid": order_id},
            headers={"Referer": str(MARKET_URL)},
            response_mode="meta",
        )

    @overload
    async def buy_listing(self, obj: MarketListing | Listing, *, confirmation_id: int = ...) -> WalletInfo: ...
    @overload
    async def buy_listing(
        self,
        obj: int,
        price: int,
        market_hash_name: str,
        app: App,
        *,
        fee: int = ...,
        confirmation_id: int = ...,
    ) -> WalletInfo: ...
    async def buy_listing(
        self,
        obj: int | MarketListing | Listing,
        price: int | None = None,
        market_hash_name: str | None = None,
        app: App | None = None,
        *,
        fee: int | None = None,
        confirmation_id: int = 0,
    ) -> WalletInfo:
        """
        Buy `item listing` from `Steam Market`.

        .. note::
            ``MarketListing`` converted values or ``price`` must be in
            the **same currency as current user wallet**.

        :param obj: `listing id` (aka `market id`) or ``MarketListing``.
        :param price: price of `listing` in *converted currency*.
        :param market_hash_name: `market hash name` of item.
        :param app: `Steam` app.
        :param fee: fee in *converted currency* (will be calculated automatically).
        :param confirmation_id: `confirmation id` of `buy listing` request.
        :return: ``WalletInfo`` after `listing` has been purchased.
        :raises EResultError: ordinary reasons.
        :raises TransportError: ordinary reasons.
        :raises InsufficientBalance: not enough money in `wallet` to make purchase.
        :raises ListingRemoved: `listing` has been removed from market.
        :raises MobileConfirmationRequired: action requires confirmation.
        """

        # flow: same as in creating buy order

        if isinstance(obj, MarketListing):
            if obj.sold:
                raise ValueError("Listing is already sold")

            if obj.converted.currency is not self._state.currency:
                raise ValueError(
                    f"Currency of listing ({obj.converted.currency!r}) is "
                    f"different from wallet ({self._state.currency!r}) one"
                )

            listing_id = obj.id
            price = obj.converted.price
            fee = obj.converted.fee
            market_hash_name = obj.item.description.market_hash_name
            app = obj.item.description.app

        elif isinstance(obj, Listing):  # modern listing
            if obj.currency is not self._state.currency:
                raise ValueError(
                    f"Currency of listing ({obj.currency!r}) is different from wallet ({self._state.currency!r}) one"
                )

            listing_id = obj.id
            price = obj.pricing.price
            fee = obj.pricing.fee
            market_hash_name = obj.item.description.market_hash_name
            app = obj.item.description.app

        else:
            listing_id = obj

            if not all([app, market_hash_name, price]):
                raise ValueError("`app`, `market_hash_name` and `price` arguments must be provided")

        if fee is None:
            fee = calc_market_listing_fee(
                price,
                steam_fee=self._state.steam_fee,
                publisher_fee=self._state.publisher_fee,
                wallet_fee_min=self._state.wallet_fee_min,
            )

        data = {
            "sessionid": self._session.session_id,
            "currency": self._state.currency,
            "subtotal": price,
            "fee": fee,
            "total": price + fee,
            "quantity": 1,
            "confirmation": confirmation_id,
        }

        try:
            r = await self._transport.request(
                "POST",
                MARKET_URL / f"buylisting/{listing_id}",
                multipart=data,
                headers={"Referer": str(MARKET_URL / f"listings/{app.id}/{market_hash_name}")},  # mandatory
                response_mode="json",
            )
        except TransportResponseError as e:
            assert type(e.content) is bytes
            if e.status == 406:  # need confirmation
                rj: dict = json.loads(e.content.decode())
            elif e.status == 502:
                if e.content:
                    error_data: dict = json.loads(e.content.decode())
                    if "somebody else has already purchased it" in error_data["message"]:
                        raise ListingRemoved from e
                    elif "You've already purchased this item" in error_data["message"]:
                        raise AlreadyPurchased from e
                    elif "Your inventory may be full" in error_data["message"]:
                        raise InventoryFull from e
                    else:
                        raise InsufficientBalance from e
                else:
                    raise e
            else:
                raise e
        else:
            rj: dict = r.content  # type: ignore

        if rj.get("need_confirmation"):
            confirmation_id = int(rj["confirmation"]["confirmation_id"])

            if self._conf is None:
                raise MobileConfirmationRequired(confirmation_id)  # are we get only mobile confirmation?

            conf = await self._conf.get(confirmation_id)
            await self._conf.accept(conf)

            return await self.buy_listing(
                obj,
                price,
                market_hash_name,
                app,
                fee=fee,
                confirmation_id=confirmation_id,
            )

        rj: dict = rj["wallet_info"]

        EResultError.check_data(rj)

        return WalletInfo.from_data(rj)

    def _parse_history_events(
        self,
        entries: list[dict],
        item_descriptions_map: ItemDescriptionsMap,
    ) -> list[MarketHistoryEvent]:
        events = []
        for entry in entries:
            descr_data = entry.get("description")
            if not descr_data:  # ignore events with invalid outdated descriptions
                continue

            l_data = entry["listing"]
            a_data = l_data["asset"]
            p_data = entry.get("purchase") or {}
            if entry["event_type"] not in (MarketHistoryEventType.SOLD, MarketHistoryEventType.PURCHASED):
                continue  # `Steam` returns only completed transactions, ignore anything else
            event_type = MarketHistoryEventType(entry["event_type"])

            item = MarketHistoryListingItem(
                context_id=int(a_data["contextid"]),
                asset_id=int(a_data["id"]),
                unowned_id=int(a_data.get("unowned_id", a_data["id"])),
                unowned_context_id=int(a_data.get("unowned_contextid", a_data["contextid"])),
                description=item_descriptions_map[
                    create_ident_code(descr_data["instanceid"], descr_data["classid"], descr_data["appid"])
                ],
                properties=self._parse_asset_properties(a_data),
            )

            if event_type is MarketHistoryEventType.PURCHASED:
                currency = Currency(int(p_data["currencyid"]) - 2000)
                listing = MarketHistoryListing(
                    id=int(l_data["listingid"]),
                    item=item,
                    # paid amount is what lister receives, so listing values are known
                    values=ListingValues(
                        currency=currency,
                        price=int(p_data["paid_amount"]),
                        fee=int(p_data["paid_fee"]),
                        steam_fee=0,
                        publisher_fee=0,
                    ),
                    paid_amount=int(p_data["paid_amount"]),
                    paid_fee=int(p_data["paid_fee"]),
                    added_tax=int(p_data["added_tax"]) if "added_tax" in p_data else None,
                )
            else:  # sold, there is no data about listing fee, only what current user received
                currency = Currency(int(p_data["received_currencyid"]) - 2000)
                received_amount = int(p_data["received_amount"])
                listing = MarketHistoryListing(
                    id=int(l_data["listingid"]),
                    item=item,
                    values=ListingValues(
                        currency=currency,
                        price=received_amount,
                        fee=0,
                        steam_fee=0,
                        publisher_fee=0,
                    ),
                    received_amount=received_amount,
                    received_currency=currency,
                )

            time_event = datetime.fromtimestamp(entry["time_event"] / 1000, UTC)  # milliseconds
            listing.listed_at = (
                datetime.fromtimestamp(entry["time_listing"] / 1000, UTC) if entry.get("time_listing") else None
            )
            listing.time_sold = time_event

            events.append(MarketHistoryEvent(type=event_type, time=time_event, listing=listing))

        return events

    async def get_user_market_history(
        self,
        *,
        start: int = 0,
        count: int | None = None,
        # share mapping with iterator method
        _item_descriptions_map: ItemDescriptionsMap | None = None,
    ) -> UserMarketHistory:
        """
        Get a page of market history of current user.

        .. note::
            * Pagination can be achieved by passing ``start`` arg.
            * Page size is dictated by `Steam`: every page holds 50 events.
            * `Steam` returns only completed transactions: ``SOLD`` and ``PURCHASED`` events.

        :param start: start index.
        :param count: ignored, page size is dictated by `Steam`.
        :return: list of ``MarketHistoryEvent``, whether there are more events.
        :raises EResultError: ordinary reasons.
        :raises TransportError: ordinary reasons.
        :raises SteamError: empty/malformed response.
        """

        data = await self._query_user_market("QueryMyHistory", "history", start)

        entries, more, _ = user_query_page(data, start, "rgEvents")

        _item_descriptions_map = {} if _item_descriptions_map is None else _item_descriptions_map
        self._user_query_descriptions(entries, _item_descriptions_map)

        return UserMarketHistory(self._parse_history_events(entries, _item_descriptions_map), more)

    async def user_market_history(
        self,
        *,
        start: int = 0,
        count: int | None = None,
    ) -> AsyncGenerator[list[MarketHistoryEvent], None]:
        """
        Get market history of current user.
        Return async generator to paginate over history event pages.

        :param start: start index.
        :param count: ignored, page size is dictated by `Steam`.
        :return: `AsyncGenerator` that yields list of ``MarketHistoryEvent``.
        :raises EResultError: ordinary reasons.
        :raises TransportError: ordinary reasons.
        :raises SteamError: empty/malformed response.
        """

        _item_descriptions_map = {}

        more_events = True
        while more_events:
            history = await self.get_user_market_history(start=start, _item_descriptions_map=_item_descriptions_map)
            start += user_query_page_size(start)
            more_events = history.more

            yield history.events

    @overload
    async def get_price_history(self, obj: ItemDescription) -> list[PriceHistoryEntry]: ...
    @overload
    async def get_price_history(self, obj: str, app: App) -> list[PriceHistoryEntry]: ...
    async def get_price_history(self, obj: str | ItemDescription, app: App | None = None) -> list[PriceHistoryEntry]:
        """
        Get price history of item.
        Prices will be the *same currency as a wallet*.

        .. note:: This request is rate limited by `Steam`.

        .. seealso:: https://github.com/Revadike/InternalSteamWebAPI/wiki/Get-Market-Price-History.

        :param obj: ``ItemDescription`` or `market hash name`.
        :param app: `Steam` app.
        :return: list of ``PriceHistoryEntry``.
        :raises EResultError: ordinary reasons.
        :raises TransportError: ordinary reasons.
        :raises TooManyRequests: rate limit has been hit.
        """

        if isinstance(obj, ItemDescription):
            name = obj.market_hash_name
            app = obj.app
        else:  # str
            name = obj

        r = await self._transport.request(
            "GET",
            MARKET_URL / "pricehistory",
            params={"appid": app.id, "market_hash_name": name},
            response_mode="json",
        )

        rj: dict = r.content

        EResultError.check_data(rj)

        return [
            PriceHistoryEntry(
                price=round(e_data[1] * 100),  # as in Steam chart
                price_raw=e_data[1],
                date=datetime.strptime(e_data[0].replace("+0", "+0000"), PRICE_ENTRY_TIME_FORMAT),
                daily_volume=int(e_data[2]),
            )
            for e_data in rj["prices"]
        ]

    async def get_trade_eligibility(self) -> MarketEligibility:
        """
        Get `Steam Market` trade eligibility info from received cookie.

        :raises EResultError: ordinary reasons.
        :raises TransportError: ordinary reasons.
        :raises SteamError: trade eligibility cookie was not found.
        """

        await self._transport.request(
            "GET",
            MARKET_URL / "eligibilitycheck/",
            params={"goto": "/market/"},
            headers={"Referer": f"{MARKET_URL}/"},
            redirects=False,
            response_mode="meta",
        )

        if value := self._transport.get_cookie_value(SteamURL.COMMUNITY, TRADE_ELIGIBILITY_COOKIE):
            data = json.loads(unquote(value))
            data["allowed"] = allowed = bool(data["allowed"])
            data["time_checked"] = datetime.fromtimestamp(data["time_checked"], UTC)
            if not allowed:
                data["allowed_at_time"] = datetime.fromtimestamp(data["allowed_at_time"], UTC)
                data["expiration"] = datetime.fromtimestamp(data["expiration"], UTC)
            else:
                data["allowed_at_time"] = None

            return MarketEligibility(**data)

        else:
            raise SteamError("Trade Eligibility cookie was not found")

    async def get_availability(self) -> MarketAvailability:
        """
        Return market availability info that contains status, tips, and possibly date.

        .. note::
            If only boolean status of whether `Steam Market` is available is needed
            ``get_trade_eligibility`` method is preferred as more lightweight.

        .. seealso:: https://help.steampowered.com/en/faqs/view/451E-96B3-D194-50FC.
        """

        r = await self._transport.request(
            "GET",
            MARKET_URL,
            headers={"Referer": str(SteamURL.STORE)},
            redirects=True,  # handle eligibility check
            response_mode="text",
        )
        rt = r.content

        available = True
        when: datetime | None = None
        tips: list[str] = []

        if 'id="market_tip_noaccess"' in rt:  # language safe
            available = False

            # no need to precompile as they are rarely used
            tips_section = (
                re.search(r"id=\"market_tip_noaccess\"([\s\S]+)var elTooltip", rt)
                .group(1)
                .replace("\n", "")
                .replace("\t", "")
            )
            tips = re.findall(r"<div id=\"market_tip_[^\"]*\">(.*?)</div>", tips_section)

            if "dateCanUseMarket" in rt:
                when = datetime.strptime(
                    re.search(r"var dateCanUseMarket = new Date\(\"(.+)\"\);", rt).group(1),
                    "%a, %d %b %Y %H:%M:%S %z",
                )

        # https://steamcommunity.com/market/eligibilitycheck/?goto=%2Fmarket%2F

        # in theory we can retrieve purchase history from https://store.steampowered.com/account/history/
        # and evaluate estimate market block time that must depends on last wallet deposit or app purchase
        # as at time of writing: last app purchase older than a year and market still available

        return MarketAvailability(available, tips, when)
