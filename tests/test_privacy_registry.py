"""The privacy registry: every numeric field a guest route returns is classified."""

import typing
from decimal import Decimal

import pytest
from fastapi.routing import APIRoute
from pydantic import BaseModel
from starlette.requests import Request

from app.identity import OWNER_VIEWER, PENDING_VIEWER, Viewer
from app.privacy import OPAQUE_REVIEWED, PRIVATE, PUBLIC, opaque_id, redact, viewer_of

GUEST = Viewer("g", "guest")
FAMILY = Viewer("f", "family")


def _position(**kw):
    from app.routes.portfolio import Position

    base = dict(
        symbol="AAPL",
        accountId="acct-1,acct-2",
        quantity=7.7777,
        averageBuyPrice=150.0,
        currentPrice=190.5,
        equity=1481.5,
        openPnl=315.0,
        openPnlPercent=27.0,
        dayChange=12.0,
        dayChangePercent=0.8,
        rawSymbol="AAPL",
        portfolioDiversity=4.2,
    )
    base.update(kw)
    return Position(**base)


def _summary():
    from app.routes.portfolio import PortfolioSummary

    return PortfolioSummary(
        totalValue=100000.0,
        totalEquity=90000.0,
        totalCost=80000.0,
        unrealizedPL=10000.0,
        unrealizedPLPercent=12.5,
        dayChange=500.0,
        dayChangePercent=0.5,
        cashBalance=10000.0,
        positionsCount=12,
        lastSync="2026-11-16T00:00:00Z",
        source="cache",
        buyingPower=5000.0,
        assetBreakdown={"equity": 80000.0, "crypto": 10000.0},
        cryptoValue=10000.0,
        cryptoPnl=1000.0,
    )


def test_owner_gets_the_same_object():
    pos = _position()
    assert redact(pos, OWNER_VIEWER) is pos


def test_private_fields_become_none_for_guest():
    out = redact(_position(), GUEST)
    assert out.quantity is None
    assert out.equity is None
    assert out.openPnl is None
    assert out.dayChange is None
    assert out.accountId is None
    assert out.currentPrice == 190.5
    assert out.averageBuyPrice == 150.0
    assert out.portfolioDiversity == 4.2
    assert out.openPnlPercent == 27.0


def test_redact_recurses_into_lists_and_nested_models():
    from app.routes.portfolio import PortfolioResponse

    resp = PortfolioResponse(summary=_summary(), positions=[_position(), _position(symbol="MSFT")])
    out = redact(resp, GUEST)
    assert out.summary.totalValue is None
    assert out.summary.assetBreakdown is None
    assert out.summary.unrealizedPLPercent == 12.5
    assert out.summary.positionsCount == 12
    assert [p.quantity for p in out.positions] == [None, None]
    assert [p.symbol for p in out.positions] == ["AAPL", "MSFT"]

    as_list = redact([_position(), _position()], GUEST)
    assert isinstance(as_list, list) and all(p.quantity is None for p in as_list)
    as_tuple = redact((_position(),), GUEST)
    assert isinstance(as_tuple, tuple) and as_tuple[0].quantity is None
    as_dict = redact({"a": _position(), "b": [_position()]}, GUEST)
    assert as_dict["a"].quantity is None and as_dict["b"][0].quantity is None
    assert redact(None, GUEST) is None


def test_redact_never_mutates_its_input():
    from app.routes.portfolio import PortfolioResponse

    resp = PortfolioResponse(summary=_summary(), positions=[_position()])
    items = [_position()]
    redact(resp, GUEST)
    redact(items, GUEST)
    assert resp.summary.totalValue == 100000.0
    assert resp.summary.assetBreakdown == {"equity": 80000.0, "crypto": 10000.0}
    assert resp.positions[0].quantity == 7.7777
    assert items[0].quantity == 7.7777


def test_family_is_treated_like_guest():
    assert redact(_position(), FAMILY).quantity is None


def test_pending_is_treated_like_guest():
    assert redact(_position(), PENDING_VIEWER).quantity is None


def test_viewer_of_reads_request_state():
    req = Request({"type": "http", "headers": []})
    assert viewer_of(req) is PENDING_VIEWER
    req.state.viewer = OWNER_VIEWER
    assert viewer_of(req) is OWNER_VIEWER


def test_opaque_id_is_stable_and_not_reversible(monkeypatch):
    monkeypatch.setenv("API_SECRET_KEY", "k1")
    a = opaque_id("order-123456")
    assert a == opaque_id("order-123456")
    assert a.startswith("x") and len(a) == 17
    assert "order-123456" not in a
    assert opaque_id("order-123457") != a
    monkeypatch.setenv("API_SECRET_KEY", "k2")
    assert opaque_id("order-123456") != a
    assert opaque_id(None) is None


def test_opaque_id_works_without_a_key(monkeypatch):
    monkeypatch.delenv("API_SECRET_KEY", raising=False)
    assert opaque_id("abc") == opaque_id("abc")


# --- walking the real app -------------------------------------------------------------

NUMERIC = (int, float, Decimal)


def _contains(annotation, wanted) -> bool:
    if annotation in wanted:
        return True
    return any(_contains(a, wanted) for a in typing.get_args(annotation))


def _models_in(annotation, out):
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        out.append(annotation)
        return
    for arg in typing.get_args(annotation):
        _models_in(arg, out)


def _accepts_none(annotation) -> bool:
    return annotation is type(None) or any(a is type(None) for a in typing.get_args(annotation))


def _guest_models() -> dict[str, type[BaseModel]]:
    """Every response model (and nested model) on a route a guest may call."""
    from app.access import required_role
    from app.main import app

    found: dict[str, type[BaseModel]] = {}

    def visit(model):
        key = f"{model.__module__}.{model.__name__}"
        if key in found:
            return
        found[key] = model
        for field in model.model_fields.values():
            nested: list[type[BaseModel]] = []
            _models_in(field.annotation, nested)
            for n in nested:
                visit(n)

    for route in app.routes:
        if not isinstance(route, APIRoute) or route.response_model is None:
            continue
        for method in route.methods:
            if required_role(method, route.path, {}) == "guest":
                top: list[type[BaseModel]] = []
                _models_in(route.response_model, top)
                for m in top:
                    visit(m)
    return found


def _registered(model, table) -> frozenset[str]:
    """Union of the qualified and bare entries, as `redact` reads them."""
    return table.get(f"{model.__module__}.{model.__name__}", frozenset()) | table.get(
        model.__name__, frozenset()
    )


def _untyped(annotation) -> bool:
    """True for Any, a bare dict/list/tuple/set, or a container holding one."""
    if annotation is typing.Any or annotation in (dict, list, tuple, set):
        return True
    return any(_untyped(a) for a in typing.get_args(annotation))


def test_every_numeric_field_of_every_guest_route_is_registered():
    missing = []
    for key, model in _guest_models().items():
        known = _registered(model, PRIVATE) | _registered(model, PUBLIC)
        for name, field in model.model_fields.items():
            if _contains(field.annotation, NUMERIC) and name not in known:
                missing.append(f"{key}.{name}")
    assert not missing, "numeric fields in neither PRIVATE nor PUBLIC: " + ", ".join(sorted(missing))


def test_every_untyped_field_of_every_guest_route_is_reviewed():
    unreviewed = []
    for key, model in _guest_models().items():
        reviewed = _registered(model, OPAQUE_REVIEWED)
        for name, field in model.model_fields.items():
            if _untyped(field.annotation) and name not in reviewed:
                unreviewed.append(f"{key}.{name}")
    assert not unreviewed, (
        "untyped fields (Any / bare dict / list) not in OPAQUE_REVIEWED: "
        + ", ".join(sorted(unreviewed))
    )


def test_opaque_reviewed_names_real_untyped_fields():
    models = _guest_models()
    by_name = {m.__name__: m for m in models.values()}
    bad = []
    for key, fields in OPAQUE_REVIEWED.items():
        model = models.get(key) or by_name.get(key)
        if model is None:
            bad.append(f"{key} (no such guest-route model)")
            continue
        bad.extend(
            f"{key}.{f}"
            for f in fields
            if f not in model.model_fields or not _untyped(model.model_fields[f].annotation)
        )
    assert not bad, "OPAQUE_REVIEWED entries that are not untyped fields: " + ", ".join(bad)


def test_subclass_inherits_private_fields():
    from app.routes.portfolio import Position

    class PositionOut(Position):
        pass

    out = redact(PositionOut(**_position().model_dump()), GUEST)
    assert out.quantity is None
    assert out.currentPrice == 190.5


def test_registry_names_real_models_and_fields():
    models = _guest_models()
    by_name = {m.__name__: m for m in models.values()}
    bad = []
    for table in (PRIVATE, PUBLIC):
        for key, fields in table.items():
            model = models.get(key) or by_name.get(key)
            if model is None:
                bad.append(f"{key} (no such guest-route model)")
                continue
            bad.extend(f"{key}.{f}" for f in fields if f not in model.model_fields)
    assert not bad, "registry entries that do not exist: " + ", ".join(bad)


def test_no_field_is_both_private_and_public():
    both = [
        f"{key}.{f}"
        for key in PRIVATE.keys() & PUBLIC.keys()
        for f in PRIVATE[key] & PUBLIC[key]
    ]
    assert not both, both


def test_private_fields_are_optional_in_their_models():
    models = _guest_models()
    by_name = {m.__name__: m for m in models.values()}
    not_optional = []
    for key, fields in PRIVATE.items():
        model = models.get(key) or by_name[key]
        for f in fields:
            if not _accepts_none(model.model_fields[f].annotation):
                not_optional.append(f"{key}.{f}")
    assert not not_optional, "private fields that cannot hold None: " + ", ".join(not_optional)


@pytest.mark.parametrize("table", [PRIVATE, PUBLIC])
def test_registry_values_are_frozensets(table):
    assert all(isinstance(v, frozenset) for v in table.values())
