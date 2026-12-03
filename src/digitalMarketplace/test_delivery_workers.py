import asyncio
import logging
import unittest
from types import SimpleNamespace

from delivery_workers import (
    DELIVERY_ARRANGEMENTS,
    DELIVERY_REFUNDS,
    PRODUCER_FULFILMENTS,
    issue_refund,
    notify_customer,
    record_final_arrangements,
    register_workers,
    save_producer_statuses,
)


class FakeJob:
    def __init__(self, variables: dict[str, object]) -> None:
        self.variables = SimpleNamespace(to_dict=lambda: variables)
        self.log = logging.getLogger("test-delivery-workers")


class DeliveryWorkerTests(unittest.TestCase):
    def setUp(self) -> None:
        DELIVERY_ARRANGEMENTS.clear()
        DELIVERY_REFUNDS.clear()
        PRODUCER_FULFILMENTS.clear()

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

        result = asyncio.run(record_final_arrangements(job))

        self.assertTrue(result["confirmationReference"].startswith("DEMO-ARR-"))
        self.assertIsNone(DELIVERY_ARRANGEMENTS["ORDER-1"]["deliveryAddress"])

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

        result = asyncio.run(save_producer_statuses(job))

        self.assertTrue(result["producerStatusesSaved"])
        self.assertEqual(len(PRODUCER_FULFILMENTS["ORDER-1"]), 2)

    def test_refund_is_rounded_and_notification_includes_amount(self) -> None:
        job = FakeJob({"orderId": "ORDER-1", "refundAmount": 4.125})

        result = asyncio.run(issue_refund(job))
        message = asyncio.run(
            notify_customer(
                FakeJob({"orderId": "ORDER-1", "outcome": "PARTIAL"})
            )
        )

        self.assertEqual(result["refundAmount"], 4.13)
        self.assertIn("Refund: 4.13", message["statusMessage"])
        self.assertEqual(DELIVERY_REFUNDS["ORDER-1"]["refundAmount"], 4.13)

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
