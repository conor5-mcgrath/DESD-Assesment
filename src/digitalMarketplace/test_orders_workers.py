import asyncio
import logging
import unittest
from types import SimpleNamespace

from order_workers import (
    calculate_subtotal_per_producer,
    check_stock,
    notify_customer_out_of_stock,
    payment_request,
    register_workers,
)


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

        result = asyncio.run(check_stock(job))

        self.assertFalse(result["allInStock"])
        self.assertEqual(result["stockResults"][0]["availableQty"], 5)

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
