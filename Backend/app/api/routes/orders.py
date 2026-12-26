from fastapi import APIRouter, Depends, Body, Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.rate_limit import limit_create_order
from app.core.rbac import require_roles
from app.core.security import get_current_user
from app.db.session import get_db
from app.models.order import Order, OrderStatus
from app.models.order_event import OrderEvent
from app.models.order_item import OrderItem
from app.models.product import Product
from app.models.user import User
from app.schemas.orders import OrderCreate, OrderOut, OrderEventOut, OrderItemOut
from app.core.roles import Roles
from app.services.orders_service import (
    get_order,
    reserve_order_flow,
    retry_reserve_order_flow,
    start_pick_flow,
    confirm_pick_flow,
    ship_order_flow,
    cancel_order_flow,
    write_order_audit_event,
)
from app.services.event_bus import publish

router = APIRouter(
    prefix="/orders",
    tags=["Orders"],
    dependencies=[Depends(require_roles(Roles.ADMIN, Roles.OPERATOR))],
)


def _request_id(request: Request) -> str | None:
    rid = getattr(request.state, "request_id", None)
    return rid or request.headers.get("X-Request-ID")

def _publish_order(order) -> None:
    publish({
        "type": "order_update",
        "order_id": order.id,
        "reference": order.reference,
        "status": str(order.status),
    })

@router.post(
    "",
    response_model=OrderOut,
    summary="Create order",
    dependencies=[Depends(limit_create_order)],
)
def create_order(
    request: Request,
    payload: OrderCreate = Body(
        ...,
        examples={
            "customer_id": 1,
            "reference": "NL-ORDER-001",
            "items": [
                {"product_id": 1, "qty": 2},
                {"product_id": 2, "qty": 1},
            ],
        },
    ),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    order = Order(
        customer_id=current_user.id,
        reference=payload.reference,
        status=OrderStatus.NEW,
    )

    db.add(order)
    db.flush()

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
            actor_user_id=current_user.id,
            actor_role=current_user.role,
            request_id=_request_id(request),
        )
    )

    write_order_audit_event(
        db, order.id, "ORDER_CREATED", None, OrderStatus.NEW, actor=current_user, request_id=_request_id(request),
    )

    db.commit()
    db.refresh(order)
    _publish_order(order)
    return order


@router.get("/products", summary="List products")
def list_products(db: Session = Depends(get_db)):
    products = db.execute(select(Product)).scalars().all()
    return products


def _visible_orders_filter(user: User):
    return (
        (Order.customer_id == user.id)
        | (Order.assigned_operator_id == user.id)
        # Orders created via integration (source_company set) are visible to
        # every operator until someone claims them by starting to pick.
        | ((Order.source_company.isnot(None)) & (Order.assigned_operator_id.is_(None)))
    )


def _display_name(user: User | None) -> str | None:
    if user is None:
        return None
    return " ".join(part for part in [user.first_name, user.last_name] if part) or user.email


@router.get("/status-counts", response_model=dict[str, int], summary="Order counts per status")
def order_status_counts(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    # Archived orders included: the dashboard counts every order, not only active ones.
    query = select(Order.status, func.count(Order.id)).group_by(Order.status)
    # Admins see the whole warehouse; /orders/my stays limited to their own orders.
    if current_user.role != Roles.ADMIN:
        query = query.where(_visible_orders_filter(current_user))
    rows = db.execute(query).all()
    counts = {status.value: 0 for status in OrderStatus}
    for status, count in rows:
        counts[OrderStatus(status).value] = count
    return counts


@router.get("/my", response_model=list[OrderOut], summary="My orders")
def my_orders(
    archived: bool = False,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    query = db.query(Order).filter(_visible_orders_filter(current_user))

    if archived:
        query = query.filter(Order.archived_at.isnot(None))
    else:
        query = query.filter(Order.archived_at.is_(None))

    orders = query.order_by(Order.id.desc()).all()
    if not orders:
        return []

    order_ids = [o.id for o in orders]

    # One query each for last events, users and items, so the count does not grow with orders.
    last_events = db.scalars(
        select(OrderEvent)
        .where(OrderEvent.order_id.in_(order_ids))
        .order_by(OrderEvent.order_id, OrderEvent.created_at.desc(), OrderEvent.id.desc())
        .distinct(OrderEvent.order_id)
    ).all()
    last_event_by_order = {e.order_id: e for e in last_events}

    user_ids = {o.assigned_operator_id for o in orders if o.assigned_operator_id}
    user_ids |= {e.actor_user_id for e in last_events if e.actor_user_id}
    users_by_id = (
        {u.id: u for u in db.scalars(select(User).where(User.id.in_(user_ids))).all()}
        if user_ids
        else {}
    )

    items_by_order: dict[int, list[OrderItemOut]] = {order_id: [] for order_id in order_ids}
    item_rows = db.execute(
        select(OrderItem.order_id, OrderItem.product_id, OrderItem.qty, Product.name)
        .outerjoin(Product, Product.id == OrderItem.product_id)
        .where(OrderItem.order_id.in_(order_ids))
        .order_by(OrderItem.order_id, OrderItem.id)
    ).all()
    for order_id, product_id, qty, product_name in item_rows:
        items_by_order[order_id].append(
            OrderItemOut(product_id=product_id, qty=qty, product_name=product_name)
        )

    result = []
    for order in orders:
        last_event = last_event_by_order.get(order.id)

        # Who actually performed the last action: a human operator (event has
        # actor_user_id) or the integration itself (no human actor -> attribute
        # to source_company, since only integration orders have one).
        if last_event and last_event.actor_user_id:
            last_actor_name = _display_name(users_by_id.get(last_event.actor_user_id))
        else:
            last_actor_name = order.source_company

        result.append(
            OrderOut(
                id=order.id,
                customer_id=order.customer_id,
                reference=order.reference,
                source_company=order.source_company,
                assigned_operator_id=order.assigned_operator_id,
                assigned_operator_name=_display_name(users_by_id.get(order.assigned_operator_id)),
                last_actor_name=last_actor_name,
                status=order.status,
                items=items_by_order[order.id],
                last_activity_at=last_event.created_at if last_event else None,
            )
        )

    return result


@router.get("/{order_id}", response_model=OrderOut, summary="Get order")
def read_order(
    order_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return get_order(db, order_id)


@router.get(
    "/{order_id}/events",
    response_model=list[OrderEventOut],
    summary="Get order events",
)
def get_order_events(
    order_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    events = (
        db.query(OrderEvent)
        .filter(OrderEvent.order_id == order_id)
        .order_by(OrderEvent.created_at.desc())
        .all()
    )

    actor_ids = {
        event.actor_user_id
        for event in events
        if event.actor_user_id is not None
    }

    users = (
        db.query(User)
        .filter(User.id.in_(actor_ids))
        .all()
        if actor_ids
        else []
    )

    users_by_id = {user.id: user for user in users}

    result = []

    for event in events:
        actor = users_by_id.get(event.actor_user_id)

        actor_display_name = None

        if actor:
            actor_display_name = (
                " ".join(
                    part
                    for part in [actor.first_name, actor.last_name]
                    if part
                )
                or actor.email
            )

        result.append(
            OrderEventOut(
                id=event.id,
                order_id=event.order_id,
                action=event.action,
                from_status=event.from_status,
                to_status=event.to_status,
                actor_user_id=event.actor_user_id,
                actor_display_name=actor_display_name,
                actor_role=event.actor_role,
                request_id=event.request_id,
                created_at=event.created_at,
            )
        )

    return result


@router.post("/{order_id}/reserve", response_model=OrderOut, summary="Reserve stock")
def reserve(
    order_id: int,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    order = reserve_order_flow(
        db=db,
        order_id=order_id,
        actor=current_user,
        request_id=_request_id(request),
    )
    _publish_order(order)
    return order


@router.post("/{order_id}/start-pick", response_model=OrderOut, summary="Start picking")
def start_pick(
    order_id: int,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    order = start_pick_flow(
        db=db,
        order_id=order_id,
        actor=current_user,
        request_id=_request_id(request),
    )
    _publish_order(order)
    return order


@router.post("/{order_id}/confirm-pick", response_model=OrderOut, summary="Confirm picked")
def confirm_pick(
    order_id: int,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    order = confirm_pick_flow(
        db=db,
        order_id=order_id,
        actor=current_user,
        request_id=_request_id(request),
    )
    _publish_order(order)
    return order


@router.post("/{order_id}/ship", response_model=OrderOut, summary="Ship order")
def ship(
    order_id: int,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    order = ship_order_flow(
        db=db,
        order_id=order_id,
        actor=current_user,
        request_id=_request_id(request),
    )
    _publish_order(order)
    return order


@router.post("/{order_id}/cancel", response_model=OrderOut, summary="Cancel order")
def cancel(
    order_id: int,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    order = cancel_order_flow(
        db=db,
        order_id=order_id,
        actor=current_user,
        request_id=_request_id(request),
    )
    _publish_order(order)
    return order

@router.post(
    "/{order_id}/retry-reserve",
    response_model=OrderOut,
    summary="Retry reserve stock",
)
def retry_reserve(
    order_id: int,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    order = retry_reserve_order_flow(
        db=db,
        order_id=order_id,
        actor=current_user,
        request_id=_request_id(request),
    )
    _publish_order(order)
    return order