from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import IntEnum, StrEnum
from typing import NamedTuple

from ....id import SteamID
from ...app import App, AppContext
from ...constants import Currency
from ...econ import AssetProperty, EconItem, ItemDescription
from .urls import LISTINGS_URL


class SellOrderTableEntry(NamedTuple):
    price: int
    price_with_fee: int
    quantity: int


class BuyOrderTableEntry(NamedTuple):
    price: int
    quantity: int


class OrderGraphEntry(NamedTuple):
    price: int
    quantity: int
    repr: str


@dataclass(slots=True)
class CachedResponse:
    last_modified: datetime
    """When `data` was last modified (value of ``Last-Modified`` header)."""


@dataclass(slots=True)
class ItemOrdersHistogram(CachedResponse):
    sell_order_count: int
    sell_order_price: int | None
    sell_order_table: tuple[SellOrderTableEntry, ...]
    buy_order_count: int
    buy_order_price: int | None
    buy_order_table: tuple[BuyOrderTableEntry, ...]
    highest_buy_order: int | None
    lowest_sell_order: int | None

    buy_order_graph: tuple[OrderGraphEntry, ...]
    sell_order_graph: tuple[OrderGraphEntry, ...]

    graph_max_y: int
    graph_min_x: int  # in cents
    graph_max_x: int  # in cents
    # price_prefix: str | None
    # price_suffix: str | None


class ActivityType(StrEnum):
    BUY_ORDER = "BuyOrder"
    BUY_ORDER_MULTI = "BuyOrderMulti"
    SELL_ORDER = "SellOrder"
    SELL_ORDER_CANCEL = "SellOrderCancel"
    BUY_ORDER_CANCEL = "BuyOrderCancel"


class ActivityEntry(NamedTuple):
    type: ActivityType
    quantity: int
    price: int
    time: datetime
    avatar_buyer: str | None
    avatar_medium_buyer: str | None
    persona_buyer: str | None
    avatar_seller: str | None
    avatar_medium_seller: str | None
    persona_seller: str | None


@dataclass(slots=True)
class ItemOrdersActivity(CachedResponse):
    activity: tuple[ActivityEntry, ...]
    time: datetime


@dataclass(slots=True)
class PriceOverview(CachedResponse):
    lowest_price: int
    volume: int
    median_price: int


class MarketListingStatus(IntEnum):
    NEED_CONFIRMATION = 17
    ACTIVE = 1


@dataclass(slots=True, kw_only=True)
class MarketListingItem(EconItem):
    """Representation of ``EconItem`` with additional fields for market listings and orders."""

    market_id: int  # listing id

    unowned_id: int
    unowned_context_id: int

    amount: int = 1  # listing item always have amount eq 1
    # always 0 for listings from market, we can set user id for user listings, but let it be None
    owner: None = None
    accessories: None = None  # no data

    @property
    def unowned_app_context(self) -> AppContext:
        return self.description.app.with_context(self.unowned_context_id)


@dataclass(slots=True, kw_only=True)
class BaseOrder:
    id: int
    """Order id. Can be either `listing id` or `buy/sell order id`."""

    def __hash__(self):
        return self.id

    def __eq__(self, other):
        return isinstance(other, BaseOrder) and self.id == other.id


@dataclass(slots=True)
class BaseValues:
    currency: Currency
    """Values currency."""

    steam_fee: int
    """`Steam` part of combined ``fee``."""
    publisher_fee: int
    """`Publisher` part of combined ``fee``."""


@dataclass(slots=True)
class ListingValues(BaseValues):
    """Representation of market listing values, like a price, fee, etc."""

    price: int
    """Price of listing without fee. This is what lister will receive when someone buys listing."""
    fee: int
    """Combined final fee of listing."""

    # absent in market listing data
    # price_per_unit: int | None = None
    # fee_per_unit: int | None = None
    # steam_fee_per_unit: int | None = None
    # publisher_fee_per_unit: int | None = None

    @property
    def total_cost(self) -> int:
        """Full cost of current listing for buyer."""
        return self.price + self.fee


@dataclass(slots=True, kw_only=True)
class BaseMarketListing(BaseOrder):
    """Base class for market listings."""

    item: MarketListingItem

    original: ListingValues
    """Values of current listing in **original** currency."""
    converted: ListingValues
    """Values of current listing in **converted** to requested currency."""

    def __post_init__(self):
        if not self.item.market_id:
            self.item.market_id = self.id


@dataclass(slots=True, kw_only=True)
class MarketListing(BaseMarketListing):
    """Representation of listing entity (`lot` of the item for sale) at `Steam Market`."""

    # converted values missed in data if listing has been sold
    converted: ListingValues | None = None

    @property
    def sold(self) -> bool:
        """If current listing has been *sold* and unavailable for purchase."""
        return self.converted is None


@dataclass(slots=True)
class MarketListings(CachedResponse):
    """Container for `market listings` data."""

    listings: list[MarketListing]
    """List of `market listings`."""
    total: int
    """Total count of `market listings`."""


@dataclass(slots=True)
class NewlyListedItems(CachedResponse):
    """Container for newly listed items data."""

    listings: list[MarketListing]
    """List of newly listed items."""


class MarketSearchItem(NamedTuple):
    """Entry from `Steam Market` search result list."""

    sell_listings: int
    sell_price: int
    sell_price_text: str
    sale_price_text: str

    description: ItemDescription


class MarketSearchResult(NamedTuple):
    """Container for `market search result` data."""

    items: list[MarketSearchItem]
    total: int
    """Total count of `search results`."""


@dataclass(slots=True, kw_only=True)
class UserMarketListing(BaseMarketListing):
    """Representation of listing created by current user at `Steam Market`."""

    lister: SteamID  # there is "steamid_lister" in data so let it be
    """``SteamID`` of `lister`."""

    created_at: datetime
    """When `listing` was created."""

    status: MarketListingStatus
    """Current status of the `listing`."""
    active: bool
    """If `listing` is still active."""

    # fields that can be useful
    # item_expired: int
    # cancel_reason: int
    # time_finish_hold: int


@dataclass(slots=True, kw_only=True)
class BuyOrder(BaseOrder):
    """Representation of buy order entity placed by current user at `Steam Market`."""

    price: int
    """How much current user will pay per item."""

    item_description: ItemDescription

    quantity: int
    """Quantity of items current user want to buy."""
    quantity_remaining: int
    """Quantity of items left to fulfill order."""

    created_at: datetime | None = None
    """When `buy order` was placed."""


class UserListingsCategory(StrEnum):
    """Category of current user sell listings."""

    ACTIVE = "active"
    """Standing listings."""
    ON_HOLD = "onhold"
    """Listings of items on hold."""
    TO_CONFIRM = "pendingconfirmation"
    """Listings awaiting for confirmation."""


class UserSellListings(NamedTuple):
    """Page of current user sell listings."""

    listings: list[UserMarketListing]
    """Sell listings of the requested category."""
    more: bool
    """Whether there are more listings after this page."""
    total: int
    """Total count of listings of the requested category."""


class UserBuyOrders(NamedTuple):
    """Page of current user buy orders."""

    orders: list[BuyOrder]
    """Standing buy orders placed by current user."""
    more: bool
    """Whether there are more orders after this page."""
    total: int
    """Total count of standing buy orders."""


class UserListings(NamedTuple):
    """User market listings container."""

    active: list[UserMarketListing]
    """Active (standing) listings."""
    to_confirm: list[UserMarketListing]
    """Listings awaiting for confirmation."""
    buy_orders: list[BuyOrder]
    """Standing buy orders placed by current user."""
    total: int
    """Total count of `active listings`."""


class BuyOrderStatus(NamedTuple):
    # from pending
    need_confirmation: bool = False

    # from confirmed
    active: bool = False
    purchased: bool = False
    # purchases: list[...]  # ?
    quantity: int = 0
    quantity_remaining: int = 0


@dataclass(slots=True, kw_only=True)
class MarketHistoryListingItem(MarketListingItem):
    market_id: None = None

    # purchase fields
    new_asset_id: int | None = None
    new_context_id: int | None = None

    rollback_new_asset_id: int | None = None
    rollback_new_context_id: int | None = None

    @property
    def new_app_context(self) -> AppContext | None:
        if self.new_context_id is not None:
            return self.description.app.with_context(self.new_context_id)

    @property
    def rollback_new_app_context(self) -> AppContext | None:
        if self.rollback_new_context_id is not None:
            return self.description.app.with_context(self.rollback_new_context_id)


@dataclass(slots=True, kw_only=True)
class MarketHistoryListing(BaseOrder):
    item: MarketHistoryListingItem

    values: ListingValues

    # purchase fields
    purchase_id: int | None = None
    steamid_purchaser: int | None = None
    received_amount: int | None = None
    received_currency: Currency | None = None
    time_sold: datetime | None = None
    paid_amount: int | None = None
    paid_fee: int | None = None

    # unknown fields
    # failed
    # needs_rollback
    # funds_held
    # time_funds_held_until
    # funds_revoked
    # funds_returned

    # listing fields
    # price: int | None = None
    # fee: int | None = None
    original_price: int | None = None
    cancel_reason: str | None = None

    listed_at: datetime | None = None
    """When `listing` was created."""
    added_tax: int | None = None
    """Tax added to the price of a purchase."""


class MarketHistoryEventType(IntEnum):
    CREATED = 1
    CANCELED = 2
    SOLD = 3
    PURCHASED = 4


class MarketHistoryEvent(NamedTuple):
    """
    Event entity in market history. Represents event linked with related listing.
    Snapshot of listing and asset data (state) at event time,
    `asset id`, `context id` of asset may change since..
    """

    type: MarketHistoryEventType
    time: datetime
    listing: MarketHistoryListing


class UserMarketHistory(NamedTuple):
    """Page of current user market history."""

    events: list[MarketHistoryEvent]
    """List of market history events."""
    more: bool
    """Whether there are more events after this page."""


class PriceHistoryEntry(NamedTuple):
    price: int
    """Parsed ``int`` price in cents."""
    price_raw: float
    """Raw ``float`` price."""

    date: datetime
    daily_volume: int


@dataclass(slots=True)
class PurchaseInfoValues(BaseValues):
    paid_amount: int
    """How much buyer paid for listing without fees."""
    paid_fee: int
    """Combined paid final fee of listing."""

    @property
    def total_paid(self) -> int:
        """Full amount of money paid for listing."""
        return self.paid_amount + self.paid_fee


@dataclass(slots=True)
class PurchaseInfo(BaseOrder):
    listing_id: int  # listing is empty so no need to store it
    item: MarketListingItem  # MarketListingItem has "sold" property which must be always True here, but who cares

    original: PurchaseInfoValues


class MarketSearchSuggestion(NamedTuple):
    app: App
    listing_count: int
    market_name: str
    market_hash_name: str
    market_type: str
    search_score: int


class MarketEligibility(NamedTuple):
    allowed: bool
    time_checked: datetime
    new_device_cooldown_days: int
    steamguard_required_days: int
    allowed_at_time: datetime | None = None
    expiration: datetime | None = None
    reason: int | None = None


class MarketAvailability(NamedTuple):
    available: bool
    tips: list[str]
    """List of tips for current user."""
    when: datetime | None
    """When market will be available if applicable."""


@dataclass(slots=True)
class ModernSearchItem:
    """Modern(beta) `Steam Market` search result entry."""

    description: ItemDescription
    """Asset description."""

    buy_orders: int
    """Total number of `buy orders`."""
    sell_orders: int
    """Total number of `sell orders/listings`."""
    # market_hash_name: str  # strHash, useless here
    currency: Currency
    """``Currency`` of ``min_price`` value."""
    min_price: int  # strMinSellSubtotal
    """Starting `price from`."""

    publisher_fee: int  # ?
    steam_fee: int  # ?


class ModernSearchResults(NamedTuple):
    """Modern(beta) `Steam Market` search results container."""

    # facets: list
    items: Sequence[ModernSearchItem] = ()
    """Search result entries."""
    listings: Sequence["Listing"] = ()
    """Optional parsed `listings` models if search include `descriptions`."""
    # grouping: int
    # start: int
    total_count: int = 0
    """Total count of `search results` across all `pages`."""
    total_pages: int = 0
    """Total number of `pages`."""
    more_pages: bool = False
    """Whether there is still more `pages` that can be fetched."""


class OrderBook(NamedTuple):
    """Dedicated `bucket id` orders information container."""

    currency: Currency
    """``Currency`` of `order` values."""
    max_buy_order: int
    """Maximal price across all `buy orders`."""
    min_sell_order: int
    """Minimal price across all `sell orders/listings`."""
    total_buy_orders: int
    """Total number of `buy orders`."""
    total_sell_orders: int
    """Total number of `sell orders/listings`."""

    buy_orders_raw: Sequence[int]
    """Raw data list with `buy orders` pairs."""
    sell_orders_raw: Sequence[int]
    """Raw data list with `sell orders` pairs."""
    buy_orders: Iterable[tuple[int, int]]
    """Buy orders in `price/amount` pairs."""
    sell_orders: Iterable[tuple[int, int]]
    """Sell orders in `price/amount` pairs."""

    etag: str | None
    """`ETag` header value of response if present."""


class ListingPricing(NamedTuple):
    """Listing pricing container."""

    price: int
    """Price excluding `fees`."""
    fee: int
    """Final `fee`."""

    fee_steam: int
    """`Steam` part of final `fee`."""
    fee_publisher: int
    """`Publisher` part of final `fee`."""

    @property
    def total(self) -> int:  # subtotal :)
        """Final price (total cost for buyer)."""
        return self.price + self.fee


# When/if inventory/tradeoffer responses will return description for accessory,
# this needs to replace econ.AssetAccessory
class ListingItemAccessory(NamedTuple):
    """
    ``EconItem`` accessory with attached ``ItemDescription``.
    Available only for modern beta market.
    """

    description: ItemDescription
    parent_relationship_properties: Sequence[AssetProperty]
    standalone_properties: Sequence[AssetProperty]

    # nested: ...  # nested accessories, I don't think that this works now so will wait

    @property
    def class_id(self) -> int:
        """Class ID shorthand: backward compatibility."""
        return self.description.class_id


@dataclass(slots=True, kw_only=True)
class ListingItem(EconItem):
    """Represents `Steam Market` listing item."""

    owner: None = None
    accessories: Sequence[ListingItemAccessory] = ()


@dataclass(slots=True)
class Listing:
    """Modern(beta) `Steam Market` listing representation."""

    id: int
    """Unique market `listing ID`."""

    item: ListingItem

    currency: Currency
    """``Currency`` of `prices & fees` values."""
    pricing: ListingPricing
    """Listing `prices & fees`."""
    per_unit_pricing: ListingPricing | None
    """Listing per unit `prices & fees`."""
    appearances: Sequence[str]
    """Enhanced appearance(detailed screenshot of particular `item`) URLs."""

    @property
    def url(self) -> str:
        """Detail view market URL."""
        return str(
            LISTINGS_URL
            / f"{self.item.description.app.id}/{self.item.description.market_bucket_group.id}"
            % {"detail": self.id}
        )


class FacetListingTag(NamedTuple):
    category: str
    internal_name: str
    localized_category_name: str
    localized_tag_name: str


class FacetListingPair(NamedTuple):
    """Facet listing pair."""

    listings: int
    """Number of available listings for ``tag``."""
    tag: FacetListingTag
    """Listings facet `tag(category)`."""


class Listings(NamedTuple):
    """Modern(beta) `Steam Market` listings container."""

    facets: Iterable[FacetListingPair] = ()  # lazy
    """Listings `facet-to-available` pars."""
    listings: Sequence[Listing] = ()
    """Parsed `listings` models."""
    more: bool = False
    """Whether there are more `listings` that can be fetched."""
    total_count: int = 0
    """Total count of `listings` across all `pages`."""


class Bucket(NamedTuple):
    """Market item `bucket` data container."""

    id: str
    """`Bucket` id."""
    class_id: int
    """Item description id."""
    filters: Iterable[tuple[str, str]]
    """Market query filters for current bucket in format `(category/facet, tag)`."""
    # localized_name: str
    # localized_name_inside_group: str
    min_price: int
    """Min. price of `listing` available for current bucket."""


Buckets = Mapping[str, Bucket]


class BucketChartEntry(NamedTuple):
    """Dedicated `bucket` chart (`Median Sale Prices` data) entry data container."""

    time: datetime
    """What `time` current entry reflect."""
    price: float
    """Median price for the current entry ``time``."""
    purchases: int
    """Purchases count for the current entry ``time``."""


BucketGroupChart = Mapping[str, Iterable[BucketChartEntry]]


class BucketGroup(NamedTuple):
    """Bucket group data retrieved from web page."""

    buckets: Buckets
    chart: BucketGroupChart

    bucket_id: str
    """Id of `bucket` to whom ``listings`` and ``orderbook`` belongs. Old `market_hash_name`."""
    listings: Listings
    orderbook: OrderBook
