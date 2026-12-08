"""Demo job workers for the delivery arrangement and fulfilment BPMN."""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from uuid import uuid4

from camunda_orchestration_sdk import (
    CamundaAsyncClient,
    ConnectedJobContext,
    WorkerConfig,
)

from database import connect


def _variables(job: ConnectedJobContext) -> dict[str, object]:
    return job.variables.to_dict()


def _required_string(variables: dict[str, object], name: str) -> str:
    value = variables.get(name)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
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
    return amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


async def record_final_arrangements(
    job: ConnectedJobContext,
) -> dict[str, object]:
    variables = _variables(job)
    order_id = _required_string(variables, "orderId")
    method = _required_string(variables, "fulfilmentMethod")
    if method not in {"DELIVERY", "COLLECTION"}:
        raise ValueError("fulfilmentMethod must be DELIVERY or COLLECTION")

    arrangement = variables.get("arrangement")
    if not isinstance(arrangement, dict):
        raise ValueError("arrangement must be an object")
    proposed_date = _required_string(arrangement, "proposedDate")
    address = variables.get("deliveryAddress")
    if method == "DELIVERY" and (not isinstance(address, str) or not address.strip()):
        raise ValueError("deliveryAddress is required for delivery")

    confirmation_reference = f"ARR-{uuid4().hex[:12]}"
    with connect() as connection, connection.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO delivery_arrangements
                (order_id, method, confirmed_date, address, instructions,
                 confirmation_reference)
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT (order_id) DO UPDATE
               SET method = EXCLUDED.method,
                   confirmed_date = EXCLUDED.confirmed_date,
                   address = EXCLUDED.address,
                   instructions = EXCLUDED.instructions,
                   confirmation_reference = EXCLUDED.confirmation_reference
            """,
            (
                order_id,
                method,
                proposed_date,
                address if method == "DELIVERY" else None,
                variables.get("deliveryInstructions"),
                confirmation_reference,
            ),
        )
    job.log.info(f"Delivery arrangement recorded for {order_id}")
    return {"confirmationReference": confirmation_reference}


async def save_producer_statuses(
    job: ConnectedJobContext,
) -> dict[str, object]:
    variables = _variables(job)
    order_id = _required_string(variables, "orderId")
    statuses = variables.get("producerStatuses")
    if not isinstance(statuses, list) or not statuses:
        raise ValueError("producerStatuses must be a non-empty list")

    saved_statuses: list[dict[str, object]] = []
    seen_producers: set[str] = set()
    for index, value in enumerate(statuses):
        if not isinstance(value, dict):
            raise ValueError(f"producerStatuses[{index}] must be an object")
        producer_id = _required_string(value, "producerId")
        status = _required_string(value, "status")
        if producer_id in seen_producers:
            raise ValueError(
                f"producerStatuses contains duplicate producer {producer_id}"
            )
        if status not in {"READY", "UNABLE"}:
            raise ValueError(
                f"producerStatuses[{index}].status must be READY or UNABLE"
            )
        reason = value.get("reason")
        if status == "UNABLE" and (not isinstance(reason, str) or not reason.strip()):
            raise ValueError(
                f"producerStatuses[{index}].reason is required when UNABLE"
            )
        seen_producers.add(producer_id)
        saved_statuses.append(
            {"producerId": producer_id, "status": status, "reason": reason}
        )

    with connect() as connection, connection.cursor() as cursor:
        for status in saved_statuses:
            cursor.execute(
                """
                INSERT INTO producer_fulfilments
                    (order_id, producer_id, status, reason)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (order_id, producer_id) DO UPDATE
                   SET status = EXCLUDED.status,
                       reason = EXCLUDED.reason,
                       updated_at = now()
                """,
                (order_id, status["producerId"], status["status"], status["reason"]),
            )
    job.log.info(f"Producer fulfilment statuses saved for {order_id}")
    return {"producerStatusesSaved": True}


async def issue_refund(job: ConnectedJobContext) -> dict[str, object]:
    variables = _variables(job)
    order_id = _required_string(variables, "orderId")
    refund_amount = _amount(variables.get("refundAmount"), "refundAmount")
    refund_reference = f"REF-{uuid4().hex[:12]}"
    with connect() as connection, connection.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO refunds (order_id, amount, refund_reference)
            VALUES (%s, %s, %s)
            ON CONFLICT (order_id) DO UPDATE
               SET amount = EXCLUDED.amount,
                   refund_reference = EXCLUDED.refund_reference
            """,
            (order_id, refund_amount, refund_reference),
        )
        cursor.execute(
            """
            SELECT COUNT(*) FILTER (WHERE status = 'READY')
              FROM producer_fulfilments
             WHERE order_id = %s
            """,
            (order_id,),
        )
        ready_producers = cursor.fetchone()[0]
        outcome = "PARTIAL" if ready_producers else "CANCELLED"
        cursor.execute(
            "UPDATE orders SET status = %s WHERE order_id = %s",
            (outcome, order_id),
        )
    job.log.info(f"Refund of {refund_amount} recorded for {order_id}")
    return {
        "refundAmount": float(refund_amount),
        "refundReference": refund_reference,
    }


async def notify_customer(job: ConnectedJobContext) -> dict[str, object]:
    variables = _variables(job)
    order_id = _required_string(variables, "orderId")
    outcome = _required_string(variables, "outcome")
    if outcome not in {"READY", "PARTIAL", "CANCELLED"}:
        raise ValueError("outcome must be READY, PARTIAL, or CANCELLED")

    message = f"Order {order_id} delivery outcome: {outcome}."
    with connect() as connection, connection.cursor() as cursor:
        cursor.execute(
            "SELECT amount FROM refunds WHERE order_id = %s",
            (order_id,),
        )
        refund = cursor.fetchone()
        if refund is not None:
            message += f" Refund: {refund[0]:.2f}."
        cursor.execute(
            """
            INSERT INTO notifications (order_id, outcome, message)
            VALUES (%s, %s, %s)
            ON CONFLICT (order_id, outcome) DO UPDATE
               SET message = EXCLUDED.message, sent_at = now()
            """,
            (order_id, outcome, message),
        )
        cursor.execute(
            "UPDATE orders SET status = %s WHERE order_id = %s",
            (outcome, order_id),
        )
    job.log.info(f"Demo customer notification: {message}")
    return {"statusMessage": message}


def register_workers(client: CamundaAsyncClient) -> None:
    workers = (
        ("record-final-arrangements", record_final_arrangements),
        ("save-producer-statuses", save_producer_statuses),
        ("issue-refund", issue_refund),
        ("notify-customer", notify_customer),
    )
    for job_type, callback in workers:
        client.create_job_worker(
            config=WorkerConfig(
                job_type=job_type,
                job_timeout_milliseconds=30_000,
                max_concurrent_jobs=5,
                worker_name=f"delivery-{job_type}",
            ),
            callback=callback,
            execution_strategy="async",
        )
