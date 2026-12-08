import asyncio
import logging
import unittest
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import psycopg
from order_workers import (
    calculate_subtotal_per_producer,
    check_stock,
    notify_customer_out_of_stock,
    payment_request,
    register_workers,
    reserve_stock,
    retrieve_basket,
    store_order,
)


class FakeCursor:
    def __init__(
        self,
        one_results: list[object] | None = None,
        all_results: list[list[object]] | None = None,
    ) -> None:
        self.one_results = one_results or []
        self.all_results = all_results or []
        self.executed: list[tuple[str, object]] = []
        self.rowcount = 1

    def execute(self, query: str, params: object = None) -> None:
        self.executed.append((query, params))

    def fetchone(self) -> object:
        return self.one_results.pop(0) if self.one_results else None

    def fetchall(self) -> list[object]:
        return self.all_results.pop(0) if self.all_results else []

    def __enter__(self) -> "FakeCursor":
        return self

    def __exit__(self, *args: object) -> None:
        return None


class FakeConnection:
    def __init__(self, cursor: FakeCursor) -> None:
        self.fake_cursor = cursor

    def cursor(self) -> FakeCursor:
        return self.fake_cursor

    def __enter__(self) -> "FakeConnection":
        return self

    def __exit__(self, *args: object) -> None:
        return None


class FakeJob:
    def __init__(self, variables: dict[str, object]) -> None:
        self.variables = SimpleNamespace(to_dict=lambda: variables)
        self.log = logging.getLogger("test-workers")
        self.client = SimpleNamespace(publish_message=self._publish_message)
        self.published_message = None
        self.job_key = "job-1"

    async def _publish_message(self, *, data: object) -> None:
        self.published_message = data


class WorkerTests(unittest.TestCase):
    def test_subtotal_rounds_money_to_two_decimal_places(self) -> None:
        job = FakeJob(
            {
                "Basket": [
                    {
                        "productId": "P-100",
                        "producerId": "PROD-7",
                        "quantity": 3,
                        "unitPrice": 0.1,
                    },
                    {
                        "productId": "P-200",
                        "producerId": "PROD-9",
                        "quantity": 1,
                        "unitPrice": 4.0,
                    },
                ],
                "Producer": "PROD-7",
            }
        )

        result = asyncio.run(calculate_subtotal_per_producer(job))

        self.assertEqual(result["basketSubtotal"], 0.3)

    def test_stock_check_reports_shortage_per_basket_line(self) -> None:
        job = FakeJob(
            {
                "basket": [
                    {
                        "productId": "P-200",
                        "quantity": 6,
                        "unitPrice": 4.0,
                    }
                ]
            }
        )

        connection = FakeConnection(FakeCursor(one_results=[(5,)]))
        with patch("order_workers.connect", return_value=connection):
            result = asyncio.run(check_stock(job))

        self.assertFalse(result["allInStock"])
        self.assertEqual(result["stockResults"][0]["availableQty"], 5)

    def test_retrieve_basket_reads_customer_items_from_database(self) -> None:
        job = FakeJob({"customerId": "cust-001"})
        cursor = FakeCursor(
            all_results=[
                [("P-100", "Tomatoes", "PROD-7", 2, Decimal("2.50"))]
            ]
        )
        with patch(
            "order_workers.connect", return_value=FakeConnection(cursor)
        ):
            result = asyncio.run(retrieve_basket(job))

        self.assertEqual(
            result["basket"],
            [
                {
                    "productId": "P-100",
                    "productName": "Tomatoes",
                    "producerId": "PROD-7",
                    "quantity": 2,
                    "unitPrice": 2.5,
                }
            ],
        )
        self.assertIn("b.customer_id = %s", cursor.executed[0][0])

    def test_retrieve_basket_marks_empty_customer_basket(self) -> None:
        job = FakeJob({"customerId": "cust-004"})
        with patch(
            "order_workers.connect",
            return_value=FakeConnection(FakeCursor()),
        ):
            result = asyncio.run(retrieve_basket(job))

        self.assertEqual(result["basketStatus"], "EMPTY")
        self.assertEqual(result["basket"], [])

    def test_retrieve_basket_returns_error_status_on_database_failure(self) -> None:
        job = FakeJob({"customerId": "cust-001"})
        with self.assertLogs("test-workers", level="ERROR"):
            with patch(
                "order_workers.connect",
                side_effect=psycopg.OperationalError("database unavailable"),
            ):
                result = asyncio.run(retrieve_basket(job))

        self.assertEqual(result["basketStatus"], "ERROR")
        self.assertIsNone(result["basket"])

    def test_reserve_stock_persists_order_and_decrements_inventory(self) -> None:
        job = FakeJob(
            {
                "customerId": "cust-001",
                "basket": [{"productId": "P-100", "quantity": 2}],
            }
        )
        cursor = FakeCursor(
            one_results=[
                ("PROD-7", "Tomatoes", Decimal("2.50"), 10),
                ("ORD-2001",),
                ("RES-6001",),
            ]
        )
        with patch(
            "order_workers.connect", return_value=FakeConnection(cursor)
        ):
            result = asyncio.run(reserve_stock(job))

        self.assertEqual(result["reserveStatus"], "SUCCESS")
        self.assertEqual(result["orderId"], "ORD-2001")
        self.assertIn(
            "quantity_on_hand = quantity_on_hand - %s",
            cursor.executed[3][0],
        )
        self.assertTrue(any("INSERT INTO stock_reservations" in q for q, _ in cursor.executed))

    def test_store_order_confirms_order_and_consumes_reservation(self) -> None:
        job = FakeJob(
            {
                "orderId": "ORD-2001",
                "reservationId": "RES-6001",
                "transactionId": "TX-1",
                "fulfilmentChoice": "COLLECTION",
                "customerId": "cust-001",
                "commissionSummary": {
                    "totalCommission": 0.25,
                    "orderTotal": 5.0,
                    "producerPayouts": [
                        {
                            "producerId": "PROD-7",
                            "grossAmount": 5.0,
                            "commission": 0.25,
                            "payoutAmount": 4.75,
                        }
                    ],
                },
            }
        )
        cursor = FakeCursor(one_results=[(1,)])
        with patch(
            "order_workers.connect", return_value=FakeConnection(cursor)
        ):
            result = asyncio.run(store_order(job))

        self.assertEqual(result["storeStatus"], "SUCCESS")
        self.assertIn("status = 'CONFIRMED'", cursor.executed[1][0])
        self.assertIn("INSERT INTO producer_orders", cursor.executed[2][0])
        self.assertIn("status = 'CONSUMED'", cursor.executed[3][0])
        self.assertIn("status = 'CHECKED_OUT'", cursor.executed[4][0])

    def test_payment_worker_publishes_correlated_demo_response(self) -> None:
        job = FakeJob({"orderId": "DEMO-ORD-1", "paymentAttempts": 0})

        asyncio.run(payment_request(job))

        message = job.published_message
        self.assertEqual(message.name, "PaymentResponse")
        self.assertEqual(message.correlation_key, "DEMO-ORD-1")
        self.assertEqual(
            message.variables.additional_properties["paymentStatus"],
            "APPROVED",
        )

    def test_out_of_stock_worker_publishes_customer_message(self) -> None:
        job = FakeJob(
            {
                "customerId": "cust-001",
                "customerEmail": "test@example.com",
                "unavailableItems": [{"productId": "P-200"}],
            }
        )

        asyncio.run(notify_customer_out_of_stock(job))

        message = job.published_message
        self.assertEqual(message.name, "OutOfStockNotice")
        self.assertEqual(message.correlation_key, "cust-001")
        self.assertIn(
            "unavailableItems",
            message.variables.additional_properties,
        )

    def test_register_workers_uses_bpmn_job_types(self) -> None:
        client = SimpleNamespace(
            create_job_worker=lambda **kwargs: registrations.append(kwargs)
        )
        registrations: list[dict[str, object]] = []

        register_workers(client)

        self.assertEqual(
            {entry["config"].job_type for entry in registrations},
            {
                "check-stock-availability",
                "remove-and-notify",
                "calculate-subtotal-per-producer",
                "ReturnToProductSearching",
                "retrieve-basket",
                "check-stock",
                "notify-customer-out-of-stock",
                "reserve-stock",
                "release-stock",
                "notify-customer-order-failed",
                "store-order",
                "escalate-order-failure",
                "send-order-confirmation",
                "notify-producers",
                "notify-customer-system-error",
                "payment request",
            },
        )


if __name__ == "__main__":
    unittest.main()
