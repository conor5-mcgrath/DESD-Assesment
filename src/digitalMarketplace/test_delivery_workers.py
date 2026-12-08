import asyncio
import logging
import unittest
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from delivery_workers import (
    issue_refund,
    notify_customer,
    record_final_arrangements,
    register_workers,
    save_producer_statuses,
)


class FakeCursor:
    def __init__(self, one_results: list[object] | None = None) -> None:
        self.one_results = one_results or []
        self.executed: list[tuple[str, object]] = []

    def execute(self, query: str, params: object = None) -> None:
        self.executed.append((query, params))

    def fetchone(self) -> object:
        return self.one_results.pop(0) if self.one_results else None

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
        self.log = logging.getLogger("test-delivery-workers")


class DeliveryWorkerTests(unittest.TestCase):
    def test_record_arrangement_returns_reference_and_keeps_collection_address_empty(
        self,
    ) -> None:
        job = FakeJob(
            {
                "orderId": "ORDER-1",
                "fulfilmentMethod": "COLLECTION",
                "arrangement": {"proposedDate": "2026-12-10"},
                "deliveryAddress": "",
            }
        )

        cursor = FakeCursor()
        with patch(
            "delivery_workers.connect", return_value=FakeConnection(cursor)
        ):
            result = asyncio.run(record_final_arrangements(job))

        self.assertTrue(result["confirmationReference"].startswith("ARR-"))
        self.assertIn("INSERT INTO delivery_arrangements", cursor.executed[0][0])
        self.assertIsNone(cursor.executed[0][1][3])

    def test_save_statuses_rejects_unable_without_a_reason(self) -> None:
        job = FakeJob(
            {
                "orderId": "ORDER-1",
                "producerStatuses": [
                    {"producerId": "PRODUCER-1", "status": "UNABLE", "reason": ""}
                ],
            }
        )

        with self.assertRaisesRegex(ValueError, "reason is required"):
            asyncio.run(save_producer_statuses(job))

    def test_save_statuses_records_each_producer(self) -> None:
        job = FakeJob(
            {
                "orderId": "ORDER-1",
                "producerStatuses": [
                    {"producerId": "PRODUCER-1", "status": "READY", "reason": None},
                    {
                        "producerId": "PRODUCER-2",
                        "status": "UNABLE",
                        "reason": "Out of stock",
                    },
                ],
            }
        )

        cursor = FakeCursor()
        with patch(
            "delivery_workers.connect", return_value=FakeConnection(cursor)
        ):
            result = asyncio.run(save_producer_statuses(job))

        self.assertTrue(result["producerStatusesSaved"])
        self.assertEqual(len(cursor.executed), 2)
        self.assertTrue(
            all("INSERT INTO producer_fulfilments" in query for query, _ in cursor.executed)
        )

    def test_refund_is_rounded_and_notification_includes_amount(self) -> None:
        job = FakeJob({"orderId": "ORDER-1", "refundAmount": 4.125})

        cursor = FakeCursor(
            one_results=[(1,), (Decimal("4.13"),)]
        )
        with patch(
            "delivery_workers.connect", return_value=FakeConnection(cursor)
        ):
            result = asyncio.run(issue_refund(job))
        with patch(
            "delivery_workers.connect", return_value=FakeConnection(cursor)
        ):
            message = asyncio.run(
                notify_customer(
                    FakeJob({"orderId": "ORDER-1", "outcome": "PARTIAL"})
                )
            )

        self.assertEqual(result["refundAmount"], 4.13)
        self.assertIn("Refund: 4.13", message["statusMessage"])
        self.assertIn("INSERT INTO refunds", cursor.executed[0][0])
        self.assertIn("UPDATE orders SET status", cursor.executed[2][0])
        self.assertEqual(cursor.executed[2][1], ("PARTIAL", "ORDER-1"))
        self.assertIn("INSERT INTO notifications", cursor.executed[4][0])

    def test_register_workers_matches_delivery_bpmn_job_types(self) -> None:
        registrations: list[dict[str, object]] = []
        client = SimpleNamespace(
            create_job_worker=lambda **kwargs: registrations.append(kwargs)
        )

        register_workers(client)

        self.assertEqual(
            {entry["config"].job_type for entry in registrations},
            {
                "record-final-arrangements",
                "save-producer-statuses",
                "issue-refund",
                "notify-customer",
            },
        )


if __name__ == "__main__":
    unittest.main()
