"""Demo job workers for the Digital Marketplace checkout BPMN."""

from __future__ import annotations

from copy import deepcopy
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from uuid import uuid4

from camunda_orchestration_sdk import (
    CamundaAsyncClient,
    ConnectedJobContext,
    MessagePublicationRequest,
    MessagePublicationRequestVariables,
    WorkerConfig,
)


DEMO_INVENTORY = {"P-100": 10, "P-200": 5}
DEMO_BASKET: list[dict[str, object]] = [
    {
        "productId": "P-100",
        "productName": "Heritage tomatoes",
        "producerId": "PROD-7",
        "quantity": 3,
        "unitPrice": 2.5,
    },
    {
        "productId": "P-200",
        "productName": "Sourdough loaf",
        "producerId": "PROD-9",
        "quantity": 1,
        "unitPrice": 4.0,
    },
]
DEMO_RESERVATIONS: dict[str, dict[str, object]] = {}
DEMO_ORDERS: dict[str, dict[str, object]] = {}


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
            variables=MessagePublicationRequestVariables.from_dict(
                message_variables
            ),
        )
    )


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


def _basket(variables: dict[str, object], name: str = "basket") -> list[dict[str, object]]:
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
    stock = DEMO_INVENTORY.get(item_id, 0)
    job.log.info(f"Demo stock check for {item_id}: {stock}")
    return {"itemStock": stock, "inSeason": True}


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
    await _publish_demo_message(
        job,
        "ReturnToProductSearching",
        "customerId",
        {"customerId": customer_id},
    )
    job.log.info("Demo: returned to product searching")
    return {"returnedToSearch": True}


async def retrieve_basket(job: ConnectedJobContext) -> dict[str, object]:
    job.log.info("Demo: returned the seeded basket instead of querying SQL")
    return {
        "basket": deepcopy(DEMO_BASKET),
        "basketStatus": "SUCCESS",
        "errorMessage": None,
    }


async def check_stock(job: ConnectedJobContext) -> dict[str, object]:
    variables = _variables(job)
    basket = _basket(variables)
    stock_results: list[dict[str, object]] = []

    for line in basket:
        product_id = _required_string(line, "productId")
        requested = _quantity(line.get("quantity"), "quantity")
        available = DEMO_INVENTORY.get(product_id, 0)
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
    for line in basket:
        product_id = _required_string(line, "productId")
        requested = _quantity(line.get("quantity"), "quantity")
        if DEMO_INVENTORY.get(product_id, 0) < requested:
            return {
                "reservationId": None,
                "orderId": None,
                "reserveStatus": "ERROR",
                "errorMessage": f"Insufficient demo stock for {product_id}",
            }

    reservation_id = f"DEMO-RES-{uuid4().hex[:12]}"
    order_id = f"DEMO-ORD-{uuid4().hex[:12]}"
    DEMO_RESERVATIONS[reservation_id] = {
        "orderId": order_id,
        "basket": basket,
        "status": "HELD",
    }
    job.log.info(f"Demo stock reservation created for {order_id}")
    return {
        "reservationId": reservation_id,
        "orderId": order_id,
        "reserveStatus": "SUCCESS",
        "errorMessage": None,
    }


async def release_stock(job: ConnectedJobContext) -> dict[str, object]:
    variables = _variables(job)
    reservation_id = variables.get("reservationId")
    reservation = (
        DEMO_RESERVATIONS.get(reservation_id)
        if isinstance(reservation_id, str)
        else None
    )
    if reservation is None:
        return {
            "releaseStatus": "ERROR",
            "releaseError": "Demo reservation was not found in this worker process",
        }

    reservation["status"] = "RELEASED"
    job.log.info(f"Demo reservation {reservation_id} released")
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

    reservation = DEMO_RESERVATIONS.get(reservation_id)
    if reservation is None or reservation.get("orderId") != order_id:
        return {
            "storeStatus": "ERROR",
            "errorMessage": "Demo reservation was not found for this order",
        }

    DEMO_ORDERS[order_id] = {
        "basket": _basket(variables),
        "commissionSummary": variables.get("commissionSummary"),
        "fulfilmentChoice": variables.get("fulfilmentChoice"),
        "deliveryAddress": variables.get("deliveryAddress"),
        "transactionId": variables.get("transactionId"),
        "cardLast4": variables.get("cardLast4"),
    }
    reservation["status"] = "CONSUMED"
    job.log.info(f"Demo order {order_id} stored in worker memory")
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
    job.log.info(f"Demo payment response published for {order_id}")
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
