"""Demo job workers for the Digital Marketplace order BPMN."""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

import psycopg
from camunda_orchestration_sdk import (
    CamundaAsyncClient,
    ConnectedJobContext,
    MessagePublicationRequest,
    MessagePublicationRequestVariables,
    ProcessCreationById,
    WorkerConfig,
)

from camunda_orchestration_sdk.errors import ConflictError, UnexpectedStatus

from database import connect

# The Delivery BPMN starts when the OrderPaid message is published.
ORDER_PAID_MESSAGE = "OrderPaid"
PRODUCT_SEARCHING_PROCESS_ID = "Process_0db3gqk"


def _variables(job: ConnectedJobContext) -> dict[str, object]:
    return job.variables.to_dict()


async def _publish_demo_message(
    job: ConnectedJobContext,
    name: str,
    correlation_variable: str,
    payload: dict[str, object],
) -> None:
    variables = _variables(job)
    correlation_key = _required_string(variables, correlation_variable)
    message_variables = {
        key: value for key, value in payload.items() if value is not None
    }
    await job.client.publish_message(
        data=MessagePublicationRequest(
            name=name,
            correlation_key=correlation_key,
            message_id=f"demo:{name}:{job.job_key}",
            time_to_live=60_000,
            variables=MessagePublicationRequestVariables.from_dict(message_variables),
        )
    )


def _load_paid_order(order_id: str) -> dict[str, object]:
    """Build the delivery process start variables from the stored order."""
    with connect() as connection, connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT o.customer_id, c.name, c.email, o.order_total,
                   o.fulfilment_choice, o.delivery_address
              FROM orders AS o
              JOIN customers AS c ON c.customer_id = o.customer_id
             WHERE o.order_id = %s AND o.status = 'CONFIRMED'
            """,
            (order_id,),
        )
        order = cursor.fetchone()
        if order is None:
            raise ValueError(f"Confirmed order not found: {order_id}")
        cursor.execute(
            """
            SELECT product_name, quantity, unit_price, producer_id
              FROM order_items
             WHERE order_id = %s
             ORDER BY producer_id, product_id
            """,
            (order_id,),
        )
        items = [
            {
                "name": name,
                "quantity": quantity,
                "price": float(price),
                "producerId": producer_id,
            }
            for name, quantity, price, producer_id in cursor.fetchall()
        ]
    if not items:
        raise ValueError(f"Order has no items: {order_id}")

    customer_id, name, email, total, method, address = order
    return {
        "orderId": order_id,
        "customerId": customer_id,
        "customerName": name,
        "customerEmail": email,
        "orderTotal": float(total),
        "orderItems": items,
        "fulfilmentMethod": method,
        "deliveryAddress": address,
    }


async def _publish_order_paid(job: ConnectedJobContext, order_id: str) -> None:
    """Publish the confirmed order to Delivery's OrderPaid message start event."""
    message = MessagePublicationRequest(
        name=ORDER_PAID_MESSAGE,
        correlation_key=order_id,
        message_id=f"{ORDER_PAID_MESSAGE}:{order_id}",
        time_to_live=3_600_000,
        variables=MessagePublicationRequestVariables.from_dict(
            _load_paid_order(order_id)
        ),
    )
    try:
        await job.client.publish_message(data=message)
    except UnexpectedStatus as error:
        # A duplicate publication is an idempotent retry; other failures must
        # propagate so Camunda retries the job rather than losing the handoff.
        if error.status_code != 409:
            raise
        job.log.info(f"{ORDER_PAID_MESSAGE} already published for {order_id}")


def _required_string(variables: dict[str, object], name: str) -> str:
    value = variables.get(name)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value


def _quantity(value: object, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{field} must be a positive integer")
    return value


def _amount(value: object, field: str) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (int, float, str, Decimal)):
        raise ValueError(f"{field} must be numeric")
    try:
        amount = Decimal(str(value))
    except InvalidOperation as error:
        raise ValueError(f"{field} must be numeric") from error
    if not amount.is_finite() or amount < 0:
        raise ValueError(f"{field} must be a non-negative finite amount")
    return amount


def _basket(
    variables: dict[str, object], name: str = "basket"
) -> list[dict[str, object]]:
    value = variables.get(name)
    if value is None:
        value = variables.get(name.lower())
    if value is None:
        value = variables.get(name.capitalize())
    if value is None:
        item_id = variables.get("ItemID", variables.get("itemID"))
        producer = variables.get("Producer", variables.get("itemProducer"))
        item_name = variables.get("ItemName", variables.get("itemName"))
        unit_price = variables.get("ItemPrice", variables.get("itemPrice"))
        quantity = variables.get(
            "SelectedQuantity",
            variables.get("Quantity", variables.get("quantity")),
        )
        if all(
            item is not None
            for item in (item_id, producer, item_name, unit_price, quantity)
        ):
            value = [
                {
                    "productId": item_id,
                    "productName": item_name,
                    "producerId": producer,
                    "quantity": quantity,
                    "unitPrice": unit_price,
                }
            ]
        else:
            raise ValueError(f"{name} or complete item fields are required")
    if not isinstance(value, list):
        raise ValueError(f"{name} must be a list")

    lines: list[dict[str, object]] = []
    for index, line in enumerate(value):
        if not isinstance(line, dict):
            raise ValueError(f"{name}[{index}] must be an object")
        _required_string(line, "productId")
        _quantity(line.get("quantity"), f"{name}[{index}].quantity")
        lines.append(dict(line))
    return lines


async def check_stock_availability(job: ConnectedJobContext) -> dict[str, object]:
    variables = _variables(job)
    item_id = _required_string(variables, "ItemID")
    with connect() as connection, connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT quantity_on_hand,
                   CASE
                     WHEN season_start <= season_end
                       THEN EXTRACT(MONTH FROM CURRENT_DATE)
                            BETWEEN season_start AND season_end
                     ELSE EXTRACT(MONTH FROM CURRENT_DATE) >= season_start
                       OR EXTRACT(MONTH FROM CURRENT_DATE) <= season_end
                   END
              FROM inventory
             WHERE product_id = %s
            """,
            (item_id,),
        )
        result = cursor.fetchone()
    stock, in_season = result if result is not None else (0, False)
    job.log.info(f"Stock check for {item_id}: {stock}")
    return {"itemStock": stock, "inSeason": in_season}


async def remove_and_notify(job: ConnectedJobContext) -> dict[str, object]:
    variables = _variables(job)
    basket = _basket(variables, "Basket")

    producer = variables.get("Producer")
    if isinstance(producer, str) and producer:
        basket.sort(key=lambda line: str(line.get("producerId", "")))
        return {"basket": basket}

    item_id = _required_string(variables, "ItemID")
    remaining = [line for line in basket if line.get("productId") != item_id]
    removed = len(remaining) != len(basket)
    job.log.info(f"Demo: simulated customer notification for removed item {item_id}")
    return {
        "basket": remaining,
        "removed": removed,
        "customerNotified": True,
    }


async def calculate_subtotal_per_producer(
    job: ConnectedJobContext,
) -> dict[str, object]:
    variables = _variables(job)
    basket = _basket(variables, "Basket")
    producer = variables.get("Producer")

    subtotal = sum(
        (
            _amount(line.get("unitPrice"), "unitPrice")
            * _quantity(line.get("quantity"), "quantity")
            for line in basket
            if producer is None or line.get("producerId") == producer
        ),
        Decimal("0"),
    ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    return {"basket": basket, "basketSubtotal": float(subtotal)}


async def return_to_product_searching(job: ConnectedJobContext) -> dict[str, object]:
    variables = _variables(job)
    customer_id = _required_string(variables, "customerId")
    # Keep the BPMN message contract intact for any deployed message consumer.
    await _publish_demo_message(
        job,
        "ReturnToProductSearching",
        "customerId",
        {"customerId": customer_id},
    )
    # The supplied product-searching BPMN declares this message but has no
    # message start/catch event. Start its executable process explicitly.
    try:
        await job.client.create_process_instance(
            data=ProcessCreationById(
                process_definition_id=PRODUCT_SEARCHING_PROCESS_ID,
                variables={"customerId": customer_id},
                business_id=f"return-to-search:{job.job_key}",
            )
        )
    except ConflictError:
        job.log.info(f"Product-searching process already started for {customer_id}")
    job.log.info("Returned to product searching")
    return {"returnedToSearch": True}


async def retrieve_basket(job: ConnectedJobContext) -> dict[str, object]:
    variables = _variables(job)
    customer_id = _required_string(variables, "customerId")
    try:
        with connect() as connection, connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT i.product_id, i.product_name, i.producer_id,
                       bi.quantity, i.unit_price
                  FROM baskets AS b
                  JOIN basket_items AS bi ON bi.basket_id = b.basket_id
                  JOIN inventory AS i ON i.product_id = bi.product_id
                 WHERE b.customer_id = %s AND b.status = 'ACTIVE'
                 ORDER BY i.producer_id, i.product_id
                """,
                (customer_id,),
            )
            basket = [
                {
                    "productId": product_id,
                    "productName": product_name,
                    "producerId": producer_id,
                    "quantity": quantity,
                    "unitPrice": float(unit_price),
                }
                for product_id, product_name, producer_id, quantity, unit_price
                in cursor.fetchall()
            ]
    except (psycopg.Error, RuntimeError):
        job.log.exception(f"Database error retrieving basket for {customer_id}")
        return {
            "basket": None,
            "basketStatus": "ERROR",
            "errorMessage": "Unable to retrieve basket from the database",
        }
    job.log.info(f"Retrieved {len(basket)} basket lines for {customer_id}")
    return {
        "basket": basket,
        "basketStatus": "SUCCESS" if basket else "EMPTY",
        "errorMessage": None,
    }


async def check_stock(job: ConnectedJobContext) -> dict[str, object]:
    variables = _variables(job)
    basket = _basket(variables)
    stock_results: list[dict[str, object]] = []

    with connect() as connection, connection.cursor() as cursor:
        for line in basket:
            product_id = _required_string(line, "productId")
            requested = _quantity(line.get("quantity"), "quantity")
            cursor.execute(
                "SELECT quantity_on_hand FROM inventory WHERE product_id = %s",
                (product_id,),
            )
            result = cursor.fetchone()
            available = result[0] if result is not None else 0
            stock_results.append(
                {
                    "productId": product_id,
                    "requestedQty": requested,
                    "availableQty": available,
                    "available": available >= requested,
                }
            )

    all_in_stock = all(item["available"] for item in stock_results)
    return {
        "stockStatus": "SUCCESS",
        "allInStock": all_in_stock,
        "stockResults": stock_results,
        "errorMessage": None,
    }


async def notify_customer_out_of_stock(
    job: ConnectedJobContext,
) -> dict[str, object]:
    variables = _variables(job)
    customer_id = _required_string(variables, "customerId")
    await _publish_demo_message(
        job,
        "OutOfStockNotice",
        "customerId",
        {
            "customerId": customer_id,
            "customerEmail": variables.get("customerEmail"),
            "unavailableItems": variables.get("unavailableItems"),
        },
    )
    job.log.info("Demo: recorded the out-of-stock notification")
    return {"notificationSent": True}


async def reserve_stock(job: ConnectedJobContext) -> dict[str, object]:
    variables = _variables(job)
    basket = _basket(variables)
    if not basket:
        return {
            "reservationId": None,
            "orderId": None,
            "reserveStatus": "ERROR",
            "errorMessage": "Cannot reserve stock for an empty basket",
        }
    customer_id = _required_string(variables, "customerId")
    reserved_lines: list[tuple[str, int, str, str, Decimal]] = []
    with connect() as connection, connection.cursor() as cursor:
        for line in basket:
            product_id = _required_string(line, "productId")
            requested = _quantity(line.get("quantity"), "quantity")
            cursor.execute(
                """
                SELECT producer_id, product_name, unit_price, quantity_on_hand
                  FROM inventory
                 WHERE product_id = %s
                 FOR UPDATE
                """,
                (product_id,),
            )
            product = cursor.fetchone()
            available = product[3] if product is not None else 0
            if product is None or available < requested:
                return {
                    "reservationId": None,
                    "orderId": None,
                    "reserveStatus": "ERROR",
                    "errorMessage": f"Insufficient stock for {product_id}",
                }
            producer_id, product_name, unit_price, _ = product
            reserved_lines.append(
                (product_id, requested, producer_id, product_name, unit_price)
            )

        cursor.execute(
            "INSERT INTO orders (customer_id) VALUES (%s) RETURNING order_id",
            (customer_id,),
        )
        order_id = cursor.fetchone()[0]
        cursor.execute("SELECT 'RES-' || nextval('reservation_seq')")
        reservation_id = cursor.fetchone()[0]
        for product_id, requested, producer_id, product_name, unit_price in reserved_lines:
            cursor.execute(
                """
                UPDATE inventory
                   SET quantity_on_hand = quantity_on_hand - %s
                 WHERE product_id = %s
                """,
                (requested, product_id),
            )
            cursor.execute(
                """
                INSERT INTO order_items
                    (order_id, product_id, producer_id, product_name, quantity, unit_price)
                VALUES (%s, %s, %s, %s, %s, %s)
                """,
                (order_id, product_id, producer_id, product_name, requested, unit_price),
            )
            cursor.execute(
                """
                INSERT INTO stock_reservations
                    (reservation_id, order_id, product_id, quantity)
                VALUES (%s, %s, %s, %s)
                """,
                (reservation_id, order_id, product_id, requested),
            )
    job.log.info(f"Stock reservation created for {order_id}")
    return {
        "reservationId": reservation_id,
        "orderId": order_id,
        "reserveStatus": "SUCCESS",
        "errorMessage": None,
    }


async def release_stock(job: ConnectedJobContext) -> dict[str, object]:
    variables = _variables(job)
    reservation_id = variables.get("reservationId")
    if not isinstance(reservation_id, str) or not reservation_id:
        return {
            "releaseStatus": "ERROR",
            "releaseError": "reservationId is required",
        }

    with connect() as connection, connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT order_id, product_id, quantity
              FROM stock_reservations
             WHERE reservation_id = %s AND status = 'ACTIVE'
             FOR UPDATE
            """,
            (reservation_id,),
        )
        reservations = cursor.fetchall()
        if not reservations:
            cursor.execute(
                "SELECT 1 FROM stock_reservations WHERE reservation_id = %s AND status = 'RELEASED'",
                (reservation_id,),
            )
            if cursor.fetchone() is not None:
                job.log.info(f"Stock reservation {reservation_id} was already released")
                return {"releaseStatus": "SUCCESS", "releaseError": None}
            return {
                "releaseStatus": "ERROR",
                "releaseError": "Active reservation was not found",
            }
        for _, product_id, quantity in reservations:
            cursor.execute(
                """
                UPDATE inventory
                   SET quantity_on_hand = quantity_on_hand + %s
                 WHERE product_id = %s
                """,
                (quantity, product_id),
            )
        order_ids = {order_id for order_id, _, _ in reservations}
        cursor.execute(
            """
            UPDATE stock_reservations
               SET status = 'RELEASED'
             WHERE reservation_id = %s AND status = 'ACTIVE'
            """,
            (reservation_id,),
        )
        cursor.execute(
            "UPDATE orders SET status = 'CANCELLED' WHERE order_id = ANY(%s)",
            (list(order_ids),),
        )
    job.log.info(f"Stock reservation {reservation_id} released")
    return {"releaseStatus": "SUCCESS", "releaseError": None}


async def notify_customer_order_failed(
    job: ConnectedJobContext,
) -> dict[str, object]:
    variables = _variables(job)
    order_id = _required_string(variables, "orderId")
    await _publish_demo_message(
        job,
        "OrderFailedNotice",
        "orderId",
        {
            "orderId": order_id,
            "customerId": variables.get("customerId"),
            "customerEmail": variables.get("customerEmail"),
            "failureReason": variables.get("failureReason"),
            "declineReason": variables.get("declineReason"),
            "releaseStatus": variables.get("releaseStatus"),
        },
    )
    job.log.info("Demo: recorded the order-failed notification")
    return {"notificationSent": True}


async def store_order(job: ConnectedJobContext) -> dict[str, object]:
    variables = _variables(job)
    order_id = variables.get("orderId")
    reservation_id = variables.get("reservationId")
    if not isinstance(order_id, str) or not isinstance(reservation_id, str):
        return {
            "storeStatus": "ERROR",
            "errorMessage": "orderId and reservationId are required",
        }

    commission_summary = variables.get("commissionSummary")
    if not isinstance(commission_summary, dict):
        commission_summary = {}
    producer_payouts = commission_summary.get("producerPayouts", [])
    if not isinstance(producer_payouts, list):
        return {
            "storeStatus": "ERROR",
            "errorMessage": "commissionSummary.producerPayouts must be a list",
        }
    validated_payouts: list[tuple[str, Decimal, Decimal, Decimal]] = []
    for payout in producer_payouts:
        if not isinstance(payout, dict):
            return {
                "storeStatus": "ERROR",
                "errorMessage": "Producer payout entries must be objects",
            }
        validated_payouts.append(
            (
                _required_string(payout, "producerId"),
                _amount(payout.get("grossAmount"), "grossAmount"),
                _amount(payout.get("commission"), "commission"),
                _amount(payout.get("payoutAmount"), "payoutAmount"),
            )
        )
    commission_total = _amount(
        commission_summary.get("totalCommission", 0), "totalCommission"
    )
    order_total = (
        _amount(commission_summary.get("orderTotal"), "orderTotal")
        if commission_summary.get("orderTotal") is not None
        else None
    )

    with connect() as connection, connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT sr.status, o.status
              FROM stock_reservations AS sr
              JOIN orders AS o ON o.order_id = sr.order_id
             WHERE sr.reservation_id = %s AND sr.order_id = %s
             LIMIT 1
             FOR UPDATE OF sr, o
            """,
            (reservation_id, order_id),
        )
        reservation = cursor.fetchone()
        if reservation is None:
            return {
                "storeStatus": "ERROR",
                "errorMessage": "Active reservation or order was not found",
            }
        reservation_status, order_status = reservation
        if reservation_status == "CONSUMED" and order_status == "CONFIRMED":
            job.log.info(f"Order {order_id} was already stored")
            return {"storeStatus": "SUCCESS", "errorMessage": None}
        if reservation_status != "ACTIVE":
            return {
                "storeStatus": "ERROR",
                "errorMessage": "Active reservation was not found for this order",
            }
        cursor.execute(
            """
            UPDATE orders
               SET status = 'CONFIRMED',
                   transaction_id = %s,
                   fulfilment_choice = %s,
                   delivery_address = %s,
                   commission_total = %s,
                   order_total = COALESCE(
                       %s,
                       (SELECT SUM(quantity * unit_price)
                          FROM order_items WHERE order_id = %s),
                       0
                   )
             WHERE order_id = %s
            """,
            (
                variables.get("transactionId"),
                (
                    variables.get("fulfilmentChoice").upper()
                    if isinstance(variables.get("fulfilmentChoice"), str)
                    else None
                ),
                variables.get("deliveryAddress"),
                commission_total,
                order_total,
                order_id,
                order_id,
            ),
        )
        if cursor.rowcount == 0:
            return {
                "storeStatus": "ERROR",
                "errorMessage": "Order was not found",
            }
        for producer_id, gross_amount, commission, payout_amount in validated_payouts:
            cursor.execute(
                """
                INSERT INTO producer_orders
                    (order_id, producer_id, gross_amount, commission, payout_amount)
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (order_id, producer_id) DO UPDATE
                   SET gross_amount = EXCLUDED.gross_amount,
                       commission = EXCLUDED.commission,
                       payout_amount = EXCLUDED.payout_amount
                """,
                (
                    order_id,
                    producer_id,
                    gross_amount,
                    commission,
                    payout_amount,
                ),
            )
        cursor.execute(
            """
            UPDATE stock_reservations
               SET status = 'CONSUMED'
             WHERE reservation_id = %s AND order_id = %s AND status = 'ACTIVE'
            """,
            (reservation_id, order_id),
        )
        cursor.execute(
            "UPDATE baskets SET status = 'CHECKED_OUT' WHERE customer_id = %s AND status = 'ACTIVE'",
            (variables.get("customerId"),),
        )
    job.log.info(f"Order {order_id} stored in PostgreSQL")
    return {"storeStatus": "SUCCESS", "errorMessage": None}


async def escalate_order_failure(job: ConnectedJobContext) -> dict[str, object]:
    variables = _variables(job)
    order_id = _required_string(variables, "orderId")
    await _publish_demo_message(
        job,
        "OrderStorageFailed",
        "orderId",
        {
            "orderId": order_id,
            "transactionId": variables.get("transactionId"),
            "customerId": variables.get("customerId"),
            "errorMessage": variables.get("errorMessage"),
        },
    )
    job.log.info("Demo: recorded the order-storage escalation")
    return {"escalated": True}


async def send_order_confirmation(
    job: ConnectedJobContext,
) -> dict[str, object]:
    variables = _variables(job)
    if not isinstance(variables.get("customerEmail"), str):
        return {
            "emailStatus": "ERROR",
            "emailError": "customerEmail is required for the demo confirmation",
        }
    job.log.info(f"Demo: simulated order confirmation for {variables.get('orderId')}")
    return {"emailStatus": "SUCCESS", "emailError": None}


async def notify_producers(job: ConnectedJobContext) -> dict[str, object]:
    variables = _variables(job)
    order_id = _required_string(variables, "orderId")
    await _publish_demo_message(
        job,
        "ProducerNotification",
        "orderId",
        {
            "orderId": order_id,
            "basket": variables.get("basket"),
            "producerPayouts": variables.get("producerPayouts"),
            "fulfilmentChoice": variables.get("fulfilmentChoice"),
        },
    )
    job.log.info(f"Demo: recorded producer notification for {order_id}")
    await _publish_order_paid(job, order_id)
    return {"producersNotified": True}


async def notify_customer_system_error(
    job: ConnectedJobContext,
) -> dict[str, object]:
    variables = _variables(job)
    customer_id = _required_string(variables, "customerId")
    await _publish_demo_message(
        job,
        "SystemErrorNotice",
        "customerId",
        {
            "customerId": customer_id,
            "customerEmail": variables.get("customerEmail"),
            "errorMessage": variables.get("errorMessage"),
        },
    )
    job.log.info("Demo: recorded the system-error notification")
    return {"notificationSent": True}


async def payment_request(job: ConnectedJobContext) -> dict[str, object]:
    variables = _variables(job)
    order_id = _required_string(variables, "orderId")
    attempts_value = variables.get("paymentAttempts", 0)
    attempts = _quantity(attempts_value, "paymentAttempts") if attempts_value else 1
    transaction_id = f"DEMO-{order_id}-{attempts}"

    commission_summary = variables.get("commissionSummary")
    splits = (
        commission_summary.get("producerPayouts")
        if isinstance(commission_summary, dict)
        else None
    )
    await _publish_demo_message(
        job,
        "SubmitPayment",
        "orderId",
        {
            "orderId": order_id,
            "amount": variables.get("orderTotal"),
            "currency": variables.get("currency") or "GBP",
            "sandbox": True,
            "splits": splits,
            "card": variables.get("paymentCard"),
        },
    )
    # This worker is the local demo payment adapter: the payment-provider
    # diagram is non-executable, so publish its response to the order catch event.
    await _publish_demo_message(
        job,
        "PaymentResponse",
        "orderId",
        {
            "orderId": order_id,
            "paymentStatus": "APPROVED",
            "transactionId": transaction_id,
            "declineReason": None,
        },
    )
    job.log.info(f"Demo payment request and response published for {order_id}")
    return {"paymentRequestSent": True}


def register_workers(client: CamundaAsyncClient) -> None:
    workers = (
        ("check-stock-availability", check_stock_availability),
        ("remove-and-notify", remove_and_notify),
        ("calculate-subtotal-per-producer", calculate_subtotal_per_producer),
        ("ReturnToProductSearching", return_to_product_searching),
        ("retrieve-basket", retrieve_basket),
        ("check-stock", check_stock),
        ("notify-customer-out-of-stock", notify_customer_out_of_stock),
        ("reserve-stock", reserve_stock),
        ("release-stock", release_stock),
        ("notify-customer-order-failed", notify_customer_order_failed),
        ("store-order", store_order),
        ("escalate-order-failure", escalate_order_failure),
        ("send-order-confirmation", send_order_confirmation),
        ("notify-producers", notify_producers),
        ("notify-customer-system-error", notify_customer_system_error),
        ("payment request", payment_request),
    )

    for job_type, callback in workers:
        worker_name = f"marketplace-{job_type.replace(' ', '-').lower()}"
        client.create_job_worker(
            config=WorkerConfig(
                job_type=job_type,
                job_timeout_milliseconds=30_000,
                max_concurrent_jobs=5,
                worker_name=worker_name,
            ),
            callback=callback,
            execution_strategy="async",
        )
