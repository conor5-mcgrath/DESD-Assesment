"""Demo job workers for the delivery arrangement and fulfilment BPMN."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from uuid import uuid4

from camunda_orchestration_sdk import (
    CamundaAsyncClient,
    ConnectedJobContext,
    WorkerConfig,
)


DELIVERY_ARRANGEMENTS: dict[str, dict[str, object]] = {}
PRODUCER_FULFILMENTS: dict[str, list[dict[str, object]]] = {}
DELIVERY_REFUNDS: dict[str, dict[str, object]] = {}
DELIVERY_ORDER_STATUSES: dict[str, str] = {}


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
    if method == "DELIVERY" and (
        not isinstance(address, str) or not address.strip()
    ):
        raise ValueError("deliveryAddress is required for delivery")

    confirmation_reference = f"DEMO-ARR-{uuid4().hex[:12]}"
    DELIVERY_ARRANGEMENTS[order_id] = {
        "fulfilmentMethod": method,
        "confirmedDate": proposed_date,
        "deliveryAddress": address if method == "DELIVERY" else None,
        "deliveryInstructions": variables.get("deliveryInstructions"),
        "confirmationReference": confirmation_reference,
    }
    job.log.info(f"Demo delivery arrangement recorded for {order_id}")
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
        if status == "UNABLE" and (
            not isinstance(reason, str) or not reason.strip()
        ):
            raise ValueError(f"producerStatuses[{index}].reason is required when UNABLE")
        seen_producers.add(producer_id)
        saved_statuses.append(
            {"producerId": producer_id, "status": status, "reason": reason}
        )

    PRODUCER_FULFILMENTS[order_id] = saved_statuses
    job.log.info(f"Demo producer fulfilment statuses saved for {order_id}")
    return {"producerStatusesSaved": True}


async def issue_refund(job: ConnectedJobContext) -> dict[str, object]:
    variables = _variables(job)
    order_id = _required_string(variables, "orderId")
    refund_amount = _amount(variables.get("refundAmount"), "refundAmount")
    refund_reference = f"DEMO-REF-{uuid4().hex[:12]}"

    DELIVERY_REFUNDS[order_id] = {
        "refundAmount": float(refund_amount),
        "refundReference": refund_reference,
    }
    job.log.info(f"Demo refund of {refund_amount} recorded for {order_id}")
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
    refund = DELIVERY_REFUNDS.get(order_id)
    if refund is not None:
        message += f" Refund: {refund['refundAmount']:.2f}."

    DELIVERY_ORDER_STATUSES[order_id] = outcome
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
