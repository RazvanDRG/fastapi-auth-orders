from __future__ import annotations
import json
from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Session
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from fastapi import HTTPException

from app.models.order_item import OrderItem
from app.models.outbox_event import OutboxEvent
from app.models.product import Product
from app.models.order import Order, OrderStatus
from app.models.order_event import OrderEvent
from app.models.user import User
from app.schemas.orders import ServiceOrderCreate
from app.services.event_bus import publish


def _publish_stock_updates(products_map: dict[int, Product]) -> None:
    """
    Notify the frontend (Inventory page + Create Order catalog) that stock
    levels changed as a side effect of an order transition (reserve/release/
    cancel), not just from a manual edit in the Inventory page.
    """
    for product in products_map.values():
        publish({
            "type": "inventory_update",
            "product_id": product.id,
            "sku": product.sku,
            "name": product.name,
            "stock_qty": product.stock_qty,
        })


def write_outbox_event(
    db: Session,
    order_id: int,
    event_type: str,
    payload: dict,
    request_id: str | None = None,
) -> None:
    """
    Transactional outbox: written in the same db transaction as the order
    state change it describes, so the event row and the business change
    commit or roll back together. services/outbox_service.py polls rows
    with published=False and hands them to Kafka after this commits.
    """
    db.add(
        OutboxEvent(
            order_id=order_id,
            event_type=event_type,
            request_id=request_id,
            payload=json.dumps(payload),
        )
    )


def write_order_audit_event(
    db: Session,
    order_id: int,
    action: str,
    from_status,
    to_status,
    actor=None,
    request_id: str | None = None,
) -> None:
    """
    Mirrors an OrderEvent row onto wms.order.audit (System2_Architecture_Plan
    Sect. 7.4): same 4 fields, written in the same transaction as the
    OrderEvent it shadows, for every status transition - not just create.
    """
    write_outbox_event(
        db, order_id, "wms.order.audit",
        {
            "action": action,
            "from_status": str(from_status) if from_status is not None else None,
            "to_status": str(to_status) if to_status is not None else None,
            "actor_role": getattr(actor, "role", None),
        },
        request_id=request_id,
    )


def _stock_event_lines(products_map: dict[int, Product]) -> list[dict]:
    return [
        {
            "product_id": p.id,
            "sku": p.sku,
            "name": p.name,
            "stock_qty": p.stock_qty,
        }
        for p in products_map.values()
    ]


def reserve_stock_for_order(db: Session, order_id: int) -> dict[int, Product]:
    """
    Lock products rows (FOR UPDATE), validate stock, decrement stock_qty.
    Caller owns the transaction + commit/rollback, and should publish stock
    updates only after a successful commit (see _publish_stock_updates).
    """
    items = db.query(OrderItem).filter(OrderItem.order_id == order_id).all()
    if not items:
        raise HTTPException(status_code=400, detail="Order has no items")

    product_ids = sorted({it.product_id for it in items})

    # LOCK products to avoid race conditions
    products = (
        db.execute(select(Product).where(Product.id.in_(product_ids)).order_by(Product.id).with_for_update())
        .scalars()
        .all()
    )
    products_map = {p.id: p for p in products}

    # Validate: products exist + sufficient stock
    for it in items:
        p = products_map.get(it.product_id)
        if not p:
            raise HTTPException(status_code=400, detail=f"Product {it.product_id} not found")
        if p.stock_qty < it.qty:
            raise HTTPException(
                status_code=409,
                detail=f"Insufficient stock for product {p.id}: have {p.stock_qty}, need {it.qty}",
            )

    # Decrement stock (persisted on commit)
    for it in items:
        products_map[it.product_id].stock_qty -= it.qty

    return products_map


def restock_for_order(db: Session, order_id: int) -> dict[int, Product]:
    """
    Lock products rows (FOR UPDATE), increment stock_qty based on order items.
    Caller owns the transaction + commit/rollback, and should publish stock
    updates only after a successful commit (see _publish_stock_updates).
    """
    items = db.query(OrderItem).filter(OrderItem.order_id == order_id).all()
    if not items:
        return {}

    product_ids = sorted({it.product_id for it in items})

    products = (
        db.execute(select(Product).where(Product.id.in_(product_ids)).order_by(Product.id).with_for_update())
        .scalars()
        .all()
    )
    products_map = {p.id: p for p in products}

    for it in items:
        p = products_map.get(it.product_id)
        if not p:
            raise HTTPException(status_code=400, detail=f"Product {it.product_id} not found")
        p.stock_qty += it.qty

    return products_map


def get_order(db: Session, order_id: int) -> Order:
    return _load_order(db, order_id, lock=False)


def get_order_for_update(db: Session, order_id: int) -> Order:
    """
    Same as get_order, but locks the order row (FOR UPDATE) until the caller
    commits or rolls back, so two requests can't both pass the same status
    check. Lock order is always: order row first, then product rows by id.
    """
    return _load_order(db, order_id, lock=True)


def _load_order(db: Session, order_id: int, lock: bool) -> Order:
    query = db.query(Order).filter(Order.id == order_id)
    if lock:
        query = query.with_for_update()
    order = query.first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")

    items = db.query(OrderItem).filter(OrderItem.order_id == order.id).all()

    for it in items:
        product = db.query(Product).filter(Product.id == it.product_id).first()
        it.product_name = product.name if product else None

    order.items = items

    return order

def schedule_order_archive(order: Order) -> None:
    """
    Final orders are archived 5 minutes after reaching
    SHIPPED or CANCELLED state.
    """
    order.archive_due_at = datetime.now(timezone.utc) + timedelta(minutes=5)
    order.archived_at = None

def transition(
    db: Session,
    order: Order,
    to_status: OrderStatus,
    actor=None,
    request_id: str | None = None,
) -> None:
    """
    Validates status machine transitions, updates order.status,
    and writes an OrderEvent audit row (same transaction).
    """
    allowed = {
        OrderStatus.NEW: {OrderStatus.RESERVED, OrderStatus.CANCELLED, OrderStatus.FAILED_RESERVATION},
        OrderStatus.RESERVED: {OrderStatus.PICKING, OrderStatus.CANCELLED},
        OrderStatus.PICKING: {OrderStatus.PICKED, OrderStatus.CANCELLED},
        OrderStatus.PICKED: {OrderStatus.SHIPPED},
        OrderStatus.SHIPPED: set(),
        OrderStatus.CANCELLED: set(),
        OrderStatus.FAILED_RESERVATION: {OrderStatus.RESERVED, OrderStatus.CANCELLED},
    }

    if to_status not in allowed[order.status]:
        raise HTTPException(
            status_code=409,
            detail=f"Invalid transition {order.status} -> {to_status}",
        )

    old = order.status
    order.status = to_status

    db.add(
        OrderEvent(
            order_id=order.id,
            action="STATUS_CHANGE",
            from_status=str(old),
            to_status=str(to_status),
            actor_user_id=getattr(actor, "id", None),
            actor_role=getattr(actor, "role", None),
            request_id=request_id,
        )
    )

    write_order_audit_event(
        db, order.id, "STATUS_CHANGE", old, to_status, actor=actor, request_id=request_id,
    )


def reserve_order_flow(db: Session, order_id: int, actor=None, request_id: str | None = None):
    order = get_order_for_update(db, order_id)

    if order.status == OrderStatus.RESERVED:
        return order

    if order.status == OrderStatus.FAILED_RESERVATION:
        raise HTTPException(status_code=409, detail="Order previously failed reservation")

    try:
        products_map = reserve_stock_for_order(db, order_id)
        transition(db, order, OrderStatus.RESERVED, actor=actor, request_id=request_id)
        write_outbox_event(
            db, order_id, "wms.stock.reserved",
            {"order_id": order_id, "products": _stock_event_lines(products_map)},
            request_id=request_id,
        )
        db.commit()
        db.refresh(order)
        _publish_stock_updates(products_map)
        return order

    except HTTPException as e:
        db.rollback()

        if e.status_code == 409:
            order = get_order_for_update(db, order_id)
            # Only a NEW order can fail reservation; otherwise another request already
            # marked it, or the order moved on, and the original 409 is the real reason.
            if order.status == OrderStatus.NEW:
                transition(db, order, OrderStatus.FAILED_RESERVATION, actor=actor, request_id=request_id)
                db.commit()
                db.refresh(order)

        raise

    except Exception:
        db.rollback()
        raise


def retry_reserve_order_flow(db: Session, order_id: int, actor=None, request_id: str | None = None):
    order = get_order_for_update(db, order_id)

    if order.status == OrderStatus.RESERVED:
        return order

    if order.status != OrderStatus.FAILED_RESERVATION:
        raise HTTPException(
            status_code=409,
            detail=f"Retry reserve allowed only for FAILED_RESERVATION. Current: {order.status}",
        )

    try:
        products_map = reserve_stock_for_order(db, order_id)
        transition(db, order, OrderStatus.RESERVED, actor=actor, request_id=request_id)
        write_outbox_event(
            db, order_id, "wms.stock.reserved",
            {"order_id": order_id, "products": _stock_event_lines(products_map)},
            request_id=request_id,
        )
        db.commit()
        db.refresh(order)
        _publish_stock_updates(products_map)
        return order

    except HTTPException as e:
        db.rollback()

        # Already FAILED_RESERVATION: re-raise the stock 409 instead of an invalid self-transition
        if e.status_code == 409:
            order = get_order_for_update(db, order_id)
            if order.status != OrderStatus.FAILED_RESERVATION:
                transition(db, order, OrderStatus.FAILED_RESERVATION, actor=actor, request_id=request_id)
                db.commit()
                db.refresh(order)

        raise

    except Exception:
        db.rollback()
        raise


def start_pick_flow(db: Session, order_id: int, actor=None, request_id: str | None = None):
    order = get_order_for_update(db, order_id)

    if order.status == OrderStatus.PICKING:
        return order

    if order.status != OrderStatus.RESERVED:
        raise HTTPException(
            status_code=409,
            detail=f"Cannot start picking from {order.status}. Expected {OrderStatus.RESERVED}.",
        )

    # First operator to act on the order claims it: from this point on it
    # only shows up in that operator's "my orders" list, not in the shared pool.
    if order.assigned_operator_id is None and actor is not None:
        order.assigned_operator_id = actor.id

    transition(db, order, OrderStatus.PICKING, actor=actor, request_id=request_id)
    db.commit()
    db.refresh(order)
    return order


def confirm_pick_flow(db: Session, order_id: int, actor=None, request_id: str | None = None):
    order = get_order_for_update(db, order_id)

    if order.status == OrderStatus.PICKED:
        return order

    if order.status != OrderStatus.PICKING:
        raise HTTPException(
            status_code=409,
            detail=f"Cannot confirm pick from {order.status}. Expected {OrderStatus.PICKING}.",
        )

    transition(db, order, OrderStatus.PICKED, actor=actor, request_id=request_id)

    write_outbox_event(
        db, order_id, "wms.pick.completed",
        {
            "order_id": order_id,
            "items": [{"product_id": it.product_id, "qty": it.qty} for it in order.items],
        },
        request_id=request_id,
    )

    db.commit()
    db.refresh(order)
    return order


def ship_order_flow(db: Session, order_id: int, actor=None, request_id: str | None = None):
    order = get_order_for_update(db, order_id)

    if order.status == OrderStatus.SHIPPED:
        return order

    if order.status != OrderStatus.PICKED:
        raise HTTPException(
            status_code=409,
            detail=f"Cannot ship from {order.status}. Expected {OrderStatus.PICKED}.",
        )

    transition(db, order, OrderStatus.SHIPPED, actor=actor, request_id=request_id)

    schedule_order_archive(order)

    db.commit()
    db.refresh(order)
    return order


def cancel_order_flow(db: Session, order_id: int, actor=None, request_id: str | None = None):
    order = get_order_for_update(db, order_id)

    if order.status == OrderStatus.CANCELLED:
        return order

    if order.status == OrderStatus.SHIPPED:
        raise HTTPException(status_code=409, detail="Cannot cancel a shipped order")

    try:
        products_map = {}
        if order.status in (OrderStatus.RESERVED, OrderStatus.PICKING, OrderStatus.PICKED):
            products_map = restock_for_order(db, order_id)

        transition(db, order, OrderStatus.CANCELLED, actor=actor, request_id=request_id)

        schedule_order_archive(order)

        if products_map:
            write_outbox_event(
                db, order_id, "wms.stock.released",
                {"order_id": order_id, "products": _stock_event_lines(products_map)},
                request_id=request_id,
            )

        db.commit()
        db.refresh(order)
        if products_map:
            _publish_stock_updates(products_map)
        return order

    except Exception:
        db.rollback()
        raise

def create_service_order(
    db: Session,
    payload: ServiceOrderCreate,
    service_user: User,
    request_id: str | None = None,
) -> tuple[Order, bool]:
    """
    Variant of create_order for service-to-service calls (System 2).
    customer_id stays the 'service' account's id, since System 1 has no
    concept of an end customer - the order belongs to the integration.
    reference holds System 2's SalesOrder id, for traceability.

    Idempotent on (source_company, reference): a retry with the same items
    returns the existing order, different items raise 409.
    Returns (order, created).
    """
    existing = _find_service_order(db, payload)
    if existing is not None:
        return _match_existing_service_order(db, existing, payload), False

    order = Order(
        customer_id=service_user.id,
        reference=payload.reference,
        source_company=payload.source_company,
        status=OrderStatus.NEW,
    )
    db.add(order)
    try:
        # The unique constraint fires here, before any item or event is written.
        db.flush()
    except IntegrityError:
        # A concurrent request with the same key won the insert.
        db.rollback()
        existing = _find_service_order(db, payload)
        if existing is None:
            raise
        return _match_existing_service_order(db, existing, payload), False

    for it in payload.items:
        db.add(
            OrderItem(
                order_id=order.id,
                product_id=it.product_id,
                qty=it.qty,
            )
        )

    db.add(
        OrderEvent(
            order_id=order.id,
            action="ORDER_CREATED",
            from_status=None,
            to_status=str(OrderStatus.NEW),
            actor_user_id=service_user.id,
            actor_role=service_user.role,
            request_id=request_id,
        )
    )

    write_order_audit_event(
        db, order.id, "ORDER_CREATED", None, OrderStatus.NEW, actor=service_user, request_id=request_id,
    )

    db.commit()
    db.refresh(order)
    return order, True


def _find_service_order(db: Session, payload: ServiceOrderCreate) -> Order | None:
    return db.scalars(
        select(Order).where(
            Order.source_company == payload.source_company,
            Order.reference == payload.reference,
        )
    ).first()


def _match_existing_service_order(db: Session, order: Order, payload: ServiceOrderCreate) -> Order:
    stored = sorted(
        (it.product_id, it.qty)
        for it in db.scalars(select(OrderItem).where(OrderItem.order_id == order.id))
    )
    requested = sorted((it.product_id, it.qty) for it in payload.items)
    if stored != requested:
        raise HTTPException(
            status_code=409,
            detail="Order with this source_company and reference already exists with different items",
        )
    return order


def integration_reserve_flow(db: Session, order_id: int, request_id: str | None = None):
    order = get_order_for_update(db, order_id)

    if order.status == OrderStatus.RESERVED:
        return {"status": "RESERVED"}

    try:
        products_map = reserve_stock_for_order(db, order_id)
        transition(db, order, OrderStatus.RESERVED, actor=None, request_id=request_id)
        write_outbox_event(
            db, order_id, "wms.stock.reserved",
            {"order_id": order_id, "products": _stock_event_lines(products_map)},
            request_id=request_id,
        )
        db.commit()
        _publish_stock_updates(products_map)
        return {"status": "RESERVED"}
    except HTTPException as e:
        db.rollback()

        # Same compensation as reserve_order_flow: persist the failure so the
        # caller can see it and release the order instead of leaving it NEW.
        if e.status_code == 409:
            order = get_order_for_update(db, order_id)
            if order.status != OrderStatus.FAILED_RESERVATION:
                transition(db, order, OrderStatus.FAILED_RESERVATION, actor=None, request_id=request_id)
                db.commit()

        raise
    except Exception:
        db.rollback()
        raise


def integration_release_flow(db: Session, order_id: int, request_id: str | None = None):
    order = get_order_for_update(db, order_id)

    if order.status == OrderStatus.CANCELLED:
        return {"status": "CANCELLED"}

    if order.status not in (
        OrderStatus.NEW,
        OrderStatus.RESERVED,
        OrderStatus.PICKING,
        OrderStatus.PICKED,
        OrderStatus.FAILED_RESERVATION,
    ):
        raise HTTPException(status_code=409, detail=f"Cannot release from {order.status}")

    try:
        products_map = {}
        if order.status in (OrderStatus.RESERVED, OrderStatus.PICKING, OrderStatus.PICKED):
            products_map = restock_for_order(db, order_id)

        transition(db, order, OrderStatus.CANCELLED, actor=None, request_id=request_id)

        schedule_order_archive(order)

        if products_map:
            write_outbox_event(
                db, order_id, "wms.stock.released",
                {"order_id": order_id, "products": _stock_event_lines(products_map)},
                request_id=request_id,
            )

        db.commit()
        if products_map:
            _publish_stock_updates(products_map)
        return {"status": "CANCELLED"}
    except Exception:
        db.rollback()
        raise