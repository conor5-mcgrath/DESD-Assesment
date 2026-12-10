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


class Job:
    def __init__(self, variables: dict[str, object]) -> None:
        self.variables = SimpleNamespace(to_dict=lambda: variables)
        self.log = logging.getLogger("test-delivery-workers")


class DeliveryWorkerTests(unittest.TestCase):
    def test_record_arrangement_returns_reference_and_keeps_collection_address_empty(
        self,
    ) -> None:
        job = Job(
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
        job = Job(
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
        job = Job(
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
        job = Job({"orderId": "ORDER-1", "refundAmount": 4.125})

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
                    Job({"orderId": "ORDER-1", "outcome": "PARTIAL"})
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


class DeliveryErrorHandlingTests(unittest.TestCase):
    ARRANGEMENT = {
        "orderId": "O1",
        "fulfilmentMethod": "DELIVERY",
        "arrangement": {"proposedDate": "2026-12-20"},
        "deliveryAddress": "1 Road",
    }

    def assert_rejected(self, worker, variables, message) -> None:
        """The worker must raise before it opens a database connection."""
        with patch("delivery_workers.connect") as connect:
            with self.assertRaisesRegex(ValueError, message):
                asyncio.run(worker(Job(variables)))
        connect.assert_not_called()

    def test_arrangement_validation(self) -> None:
        for change, message in (
            ({"orderId": ""}, "orderId"),
            ({"fulfilmentMethod": "DRONE"}, "DELIVERY or COLLECTION"),
            ({"arrangement": None}, "arrangement must be an object"),
            ({"arrangement": {}}, "proposedDate"),
            ({"deliveryAddress": " "}, "deliveryAddress is required"),
        ):
            with self.subTest(change=change):
                self.assert_rejected(
                    record_final_arrangements,
                    {**self.ARRANGEMENT, **change},
                    message,
                )

    def test_producer_status_validation(self) -> None:
        ready = {"producerId": "P1", "status": "READY"}
        for statuses, message in (
            (None, "non-empty list"),
            ([], "non-empty list"),
            (["x"], "must be an object"),
            ([{"status": "READY"}], "producerId"),
            ([ready, ready], "duplicate producer"),
            ([{"producerId": "P1", "status": "MAYBE"}], "READY or UNABLE"),
        ):
            with self.subTest(statuses=statuses):
                self.assert_rejected(
                    save_producer_statuses,
                    {"orderId": "O1", "producerStatuses": statuses},
                    message,
                )

    def test_refund_amount_validation(self) -> None:
        for amount in (None, True, "abc", -1, "Infinity"):
            with self.subTest(amount=amount):
                self.assert_rejected(
                    issue_refund,
                    {"orderId": "O1", "refundAmount": amount},
                    "refundAmount",
                )

    def test_notify_rejects_unknown_outcome(self) -> None:
        self.assert_rejected(
            notify_customer, {"orderId": "O1", "outcome": "LOST"}, "outcome"
        )

    def test_refund_cancels_order_when_no_producer_is_ready(self) -> None:
        cursor = FakeCursor(one_results=[(0,)])
        with patch("delivery_workers.connect", return_value=FakeConnection(cursor)):
            asyncio.run(issue_refund(Job({"orderId": "O1", "refundAmount": 5})))
        self.assertEqual(cursor.executed[2][1], ("CANCELLED", "O1"))

    def test_database_failure_is_raised_so_the_job_can_retry(self) -> None:
        cases = (
            (record_final_arrangements, self.ARRANGEMENT),
            (
                save_producer_statuses,
                {
                    "orderId": "O1",
                    "producerStatuses": [{"producerId": "P1", "status": "READY"}],
                },
            ),
            (issue_refund, {"orderId": "O1", "refundAmount": 1}),
            (notify_customer, {"orderId": "O1", "outcome": "READY"}),
        )
        for worker, variables in cases:
            with self.subTest(worker=worker.__name__), patch(
                "delivery_workers.connect", side_effect=ConnectionError("down")
            ):
                with self.assertRaises(ConnectionError):
                    asyncio.run(worker(Job(variables)))


if __name__ == "__main__":
    unittest.main()
