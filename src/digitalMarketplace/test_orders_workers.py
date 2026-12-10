import asyncio
import logging
import unittest
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import psycopg
from camunda_orchestration_sdk.errors import (
    ConflictError,
    InternalServerErrorError,
    UnexpectedStatus,
)
from order_workers import (
    calculate_subtotal_per_producer,
    check_stock,
    check_stock_availability,
    escalate_order_failure,
    notify_customer_order_failed,
    notify_customer_out_of_stock,
    notify_customer_system_error,
    notify_producers,
    payment_request,
    register_workers,
    release_stock,
    remove_and_notify,
    reserve_stock,
    retrieve_basket,
    return_to_product_searching,
    send_order_confirmation,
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


class Job:
    def __init__(self, variables: dict[str, object]) -> None:
        self.variables = SimpleNamespace(to_dict=lambda: variables)
        self.log = logging.getLogger("test-workers")
        self.client = SimpleNamespace(
            publish_message=self._publish_message,
            create_process_instance=self._create_process_instance,
        )
        self.published_message = None
        self.published_messages: list[object] = []
        self.created_processes: list[object] = []
        self.job_key = "job-1"

    async def _publish_message(self, *, data: object) -> None:
        self.published_message = data
        self.published_messages.append(data)

    async def _create_process_instance(self, *, data: object) -> None:
        self.created_processes.append(data)


class WorkerTests(unittest.TestCase):
    def test_subtotal_rounds_money_to_two_decimal_places(self) -> None:
        job = Job(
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
        job = Job(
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
        job = Job({"customerId": "cust-001"})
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
        job = Job({"customerId": "cust-004"})
        with patch(
            "order_workers.connect",
            return_value=FakeConnection(FakeCursor()),
        ):
            result = asyncio.run(retrieve_basket(job))

        self.assertEqual(result["basketStatus"], "EMPTY")
        self.assertEqual(result["basket"], [])

    def test_retrieve_basket_returns_error_status_on_database_failure(self) -> None:
        job = Job({"customerId": "cust-001"})
        with self.assertLogs("test-workers", level="ERROR"):
            with patch(
                "order_workers.connect",
                side_effect=psycopg.OperationalError("database unavailable"),
            ):
                result = asyncio.run(retrieve_basket(job))

        self.assertEqual(result["basketStatus"], "ERROR")
        self.assertIsNone(result["basket"])

    def test_reserve_stock_persists_order_and_decrements_inventory(self) -> None:
        job = Job(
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
        job = Job(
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
        cursor = FakeCursor(one_results=[("ACTIVE", "PENDING")])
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
        job = Job({"orderId": "DEMO-ORD-1", "paymentAttempts": 0})

        asyncio.run(payment_request(job))

        self.assertEqual(
            [message.name for message in job.published_messages],
            ["SubmitPayment", "PaymentResponse"],
        )
        request, response = job.published_messages
        self.assertEqual(request.correlation_key, "DEMO-ORD-1")
        self.assertEqual(
            request.variables.additional_properties["sandbox"], True
        )
        self.assertEqual(response.correlation_key, "DEMO-ORD-1")
        self.assertEqual(
            response.variables.additional_properties["paymentStatus"],
            "APPROVED",
        )

    def test_out_of_stock_worker_publishes_customer_message(self) -> None:
        job = Job(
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

    def test_notify_producers_publishes_order_paid_for_delivery(self) -> None:
        job = Job({"orderId": "ORD-1"})
        cursor = FakeCursor(
            one_results=[
                ("cust-001", "Test", "t@example.com", Decimal("5.00"),
                 "COLLECTION", None)
            ],
            all_results=[[ ("Tomatoes", 2, Decimal("2.50"), "PROD-7") ]],
        )
        with patch("order_workers.connect", return_value=FakeConnection(cursor)):
            result = asyncio.run(notify_producers(job))

        self.assertTrue(result["producersNotified"])
        self.assertEqual(job.published_messages[0].name, "ProducerNotification")
        message = job.published_messages[-1]
        self.assertEqual(message.name, "OrderPaid")
        self.assertEqual(message.correlation_key, "ORD-1")
        variables = message.variables.additional_properties
        self.assertEqual(variables["orderId"], "ORD-1")
        self.assertEqual(variables["customerId"], "cust-001")
        self.assertEqual(variables["orderItems"][0]["price"], 2.5)
        self.assertIsNone(variables["deliveryAddress"])
        self.assertEqual(job.created_processes, [])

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


class OrderWorkerCase(unittest.TestCase):
    """Run a worker against a fake database and record what it publishes."""

    def run_worker(self, worker, variables, cursor=None):
        self.cursor = cursor or FakeCursor()
        self.job = Job(variables)
        with patch(
            "order_workers.connect", return_value=FakeConnection(self.cursor)
        ):
            return asyncio.run(worker(self.job))

    def queries(self) -> str:
        return " ".join(query for query, _ in self.cursor.executed)


class UntestedOrderWorkerTests(OrderWorkerCase):
    def test_stock_availability_returns_stock_and_season(self) -> None:
        result = self.run_worker(
            check_stock_availability,
            {"ItemID": "P-100"},
            FakeCursor(one_results=[(10, True)]),
        )
        self.assertEqual(result, {"itemStock": 10, "inSeason": True})

    def test_stock_availability_treats_unknown_product_as_unavailable(self) -> None:
        result = self.run_worker(check_stock_availability, {"ItemID": "NOPE"})
        self.assertEqual(result, {"itemStock": 0, "inSeason": False})

    def test_stock_availability_requires_item_id(self) -> None:
        with self.assertRaisesRegex(ValueError, "ItemID"):
            self.run_worker(check_stock_availability, {})
        self.assertEqual(self.cursor.executed, [])

    def test_remove_and_notify_removes_only_the_named_item(self) -> None:
        basket = [
            {"productId": "P-100", "quantity": 1},
            {"productId": "P-200", "quantity": 2},
        ]
        result = self.run_worker(
            remove_and_notify, {"Basket": basket, "ItemID": "P-100"}
        )
        self.assertEqual(result["basket"], [basket[1]])
        self.assertTrue(result["removed"])

    def test_remove_and_notify_groups_by_producer(self) -> None:
        result = self.run_worker(
            remove_and_notify,
            {
                "Producer": "PROD-7",
                "Basket": [
                    {"productId": "B", "quantity": 1, "producerId": "PROD-9"},
                    {"productId": "A", "quantity": 1, "producerId": "PROD-7"},
                ],
            },
        )
        self.assertEqual([line["productId"] for line in result["basket"]], ["A", "B"])

    def test_remove_and_notify_builds_basket_from_item_fields(self) -> None:
        result = self.run_worker(
            remove_and_notify,
            {
                "itemID": "P-100",
                "Producer": "PROD-7",
                "itemName": "Tomatoes",
                "itemPrice": 2.5,
                "SelectedQuantity": 3,
            },
        )
        self.assertEqual(result["basket"][0]["quantity"], 3)

    def test_invalid_baskets_are_rejected(self) -> None:
        cases = (
            ({}, "complete item fields"),
            ({"basket": "P-100"}, "must be a list"),
            ({"basket": ["P-100"]}, "must be an object"),
            ({"basket": [{"quantity": 1}]}, "productId"),
            ({"basket": [{"productId": "P-100", "quantity": 0}]}, "positive integer"),
            ({"basket": [{"productId": "P-100", "quantity": True}]}, "positive integer"),
        )
        for variables, message in cases:
            with self.subTest(variables=variables):
                with self.assertRaisesRegex(ValueError, message):
                    self.run_worker(check_stock, variables)

    def test_subtotal_rejects_invalid_prices(self) -> None:
        for price in (None, True, "abc", -1, "NaN"):
            with self.subTest(price=price):
                line = {"productId": "P-100", "quantity": 1, "unitPrice": price}
                with self.assertRaisesRegex(ValueError, "unitPrice"):
                    self.run_worker(
                        calculate_subtotal_per_producer, {"Basket": [line]}
                    )

    def test_return_to_searching_publishes_for_the_customer(self) -> None:
        result = self.run_worker(
            return_to_product_searching, {"customerId": "cust-001"}
        )
        self.assertTrue(result["returnedToSearch"])
        self.assertEqual(self.job.published_message.name, "ReturnToProductSearching")
        self.assertEqual(self.job.published_message.correlation_key, "cust-001")
        self.assertEqual(len(self.job.created_processes), 1)
        self.assertEqual(
            self.job.created_processes[0].process_definition_id,
            "Process_0db3gqk",
        )
        self.assertEqual(
            self.job.created_processes[0].variables, {"customerId": "cust-001"}
        )

    def test_notification_workers_publish_with_the_right_key(self) -> None:
        cases = (
            (notify_customer_order_failed, "OrderFailedNotice", "ORD-1"),
            (escalate_order_failure, "OrderStorageFailed", "ORD-1"),
            (notify_customer_system_error, "SystemErrorNotice", "cust-001"),
        )
        for worker, name, key in cases:
            with self.subTest(worker=worker.__name__):
                self.run_worker(
                    worker, {"orderId": "ORD-1", "customerId": "cust-001"}
                )
                self.assertEqual(self.job.published_message.name, name)
                self.assertEqual(self.job.published_message.correlation_key, key)

    def test_publishing_workers_require_their_correlation_value(self) -> None:
        for worker in (
            return_to_product_searching,
            notify_customer_out_of_stock,
            notify_customer_order_failed,
            escalate_order_failure,
            notify_customer_system_error,
            notify_producers,
            payment_request,
        ):
            with self.subTest(worker=worker.__name__):
                with self.assertRaisesRegex(ValueError, "must be a non-empty string"):
                    self.run_worker(worker, {})
                self.assertIsNone(self.job.published_message)

    def test_publish_failure_is_not_swallowed(self) -> None:
        job = Job({"customerId": "cust-001"})

        async def fail(*, data: object) -> None:
            raise ConnectionError("broker down")

        job.client = SimpleNamespace(publish_message=fail)
        with self.assertRaises(ConnectionError):
            asyncio.run(notify_customer_system_error(job))

    def test_order_confirmation_success_and_missing_email(self) -> None:
        sent = self.run_worker(
            send_order_confirmation, {"customerEmail": "t@example.com"}
        )
        missing = self.run_worker(send_order_confirmation, {})
        self.assertEqual(sent["emailStatus"], "SUCCESS")
        self.assertEqual(missing["emailStatus"], "ERROR")
        self.assertIn("customerEmail", missing["emailError"])


class OrderErrorHandlingTests(OrderWorkerCase):
    LINE = {"productId": "P-100", "quantity": 2}

    def test_reserve_rejects_empty_basket_without_touching_database(self) -> None:
        result = self.run_worker(reserve_stock, {"basket": []})
        self.assertEqual(result["reserveStatus"], "ERROR")
        self.assertEqual(self.cursor.executed, [])

    def test_reserve_writes_nothing_when_stock_is_short_or_unknown(self) -> None:
        for row in (None, ("PROD-7", "Tomatoes", Decimal("2.50"), 1)):
            with self.subTest(row=row):
                result = self.run_worker(
                    reserve_stock,
                    {"customerId": "cust-001", "basket": [self.LINE]},
                    FakeCursor(one_results=[row]),
                )
                self.assertEqual(result["reserveStatus"], "ERROR")
                self.assertIsNone(result["orderId"])
                self.assertNotIn("INSERT", self.queries())
                self.assertNotIn("UPDATE inventory", self.queries())

    def test_release_restores_stock_and_cancels_order(self) -> None:
        cursor = FakeCursor(all_results=[[("ORD-1", "P-100", 2)]])
        result = self.run_worker(release_stock, {"reservationId": "RES-1"}, cursor)
        self.assertEqual(result["releaseStatus"], "SUCCESS")
        self.assertEqual(cursor.executed[1][1], (2, "P-100"))
        self.assertIn("status = 'RELEASED'", cursor.executed[2][0])
        self.assertEqual(cursor.executed[3][1], (["ORD-1"],))

    def test_release_errors_change_nothing(self) -> None:
        for variables in ({}, {"reservationId": ""}, {"reservationId": "RES-X"}):
            with self.subTest(variables=variables):
                result = self.run_worker(release_stock, variables)
                self.assertEqual(result["releaseStatus"], "ERROR")
                self.assertTrue(result["releaseError"])
                self.assertNotIn("UPDATE inventory", self.queries())

    def test_store_order_reports_bad_input_before_writing(self) -> None:
        ids = {"orderId": "ORD-1", "reservationId": "RES-1"}
        cases = (
            {},
            {**ids, "commissionSummary": {"producerPayouts": "x"}},
            {**ids, "commissionSummary": {"producerPayouts": ["x"]}},
        )
        for variables in cases:
            with self.subTest(variables=variables):
                result = self.run_worker(store_order, variables)
                self.assertEqual(result["storeStatus"], "ERROR")
                self.assertEqual(self.cursor.executed, [])

    def test_store_order_raises_on_invalid_amount(self) -> None:
        with self.assertRaisesRegex(ValueError, "totalCommission"):
            self.run_worker(
                store_order,
                {
                    "orderId": "ORD-1",
                    "reservationId": "RES-1",
                    "commissionSummary": {"totalCommission": -1},
                },
            )
        self.assertEqual(self.cursor.executed, [])

    def test_store_order_stops_when_reservation_or_order_is_missing(self) -> None:
        for found, rowcount, message in (
            (None, 1, "reservation"),
            (("ACTIVE", "PENDING"), 0, "Order was not found"),
        ):
            with self.subTest(message=message):
                cursor = FakeCursor(one_results=[found])
                cursor.rowcount = rowcount
                result = self.run_worker(
                    store_order,
                    {"orderId": "ORD-1", "reservationId": "RES-1"},
                    cursor,
                )
                self.assertEqual(result["storeStatus"], "ERROR")
                self.assertIn(message, result["errorMessage"])
                self.assertNotIn("CONSUMED", self.queries())

    def test_order_paid_is_not_published_for_missing_order_or_items(self) -> None:
        order = ("cust-001", "T", "t@example.com", Decimal("5"), "COLLECTION", None)
        for row, message in ((None, "not found"), (order, "no items")):
            with self.subTest(message=message):
                with self.assertRaisesRegex(ValueError, message):
                    self.run_worker(
                        notify_producers,
                        {"orderId": "ORD-1"},
                        FakeCursor(one_results=[row]),
                    )
                self.assertEqual(
                    self.job.published_message.name, "ProducerNotification"
                )

    def test_duplicate_order_paid_message_is_ignored_on_conflict(self) -> None:
        job = Job({"orderId": "ORD-1"})
        cursor = FakeCursor(
            one_results=[
                ("cust-001", "Test", "t@example.com", Decimal("5.00"),
                 "COLLECTION", None)
            ],
            all_results=[[ ("Tomatoes", 2, Decimal("2.50"), "PROD-7") ]],
        )

        async def publish_with_duplicate(*, data: object) -> None:
            if data.name == "OrderPaid":
                raise UnexpectedStatus("duplicate message", status_code=409)
            job.published_messages.append(data)

        job.client.publish_message = publish_with_duplicate
        with patch("order_workers.connect", return_value=FakeConnection(cursor)):
            result = asyncio.run(notify_producers(job))
        self.assertTrue(result["producersNotified"])

    def test_order_paid_message_failure_reaches_camunda_for_retry(self) -> None:
        job = Job({"orderId": "ORD-1"})
        cursor = FakeCursor(
            one_results=[
                ("cust-001", "Test", "t@example.com", Decimal("5.00"),
                 "COLLECTION", None)
            ],
            all_results=[[ ("Tomatoes", 2, Decimal("2.50"), "PROD-7") ]],
        )

        async def fail_paid_message(*, data: object) -> None:
            if data.name == "OrderPaid":
                raise ConnectionError("Camunda unavailable")
            job.published_messages.append(data)

        job.client.publish_message = fail_paid_message
        with patch("order_workers.connect", return_value=FakeConnection(cursor)):
            with self.assertRaisesRegex(ConnectionError, "Camunda unavailable"):
                asyncio.run(notify_producers(job))
        self.assertEqual(job.published_messages[0].name, "ProducerNotification")

    def test_payment_request_does_not_publish_response_if_provider_request_fails(self) -> None:
        job = Job({"orderId": "ORD-1", "paymentAttempts": 1})

        async def fail(*, data: object) -> None:
            raise ConnectionError("payment provider unavailable")

        job.client.publish_message = fail
        with self.assertRaisesRegex(ConnectionError, "payment provider unavailable"):
            asyncio.run(payment_request(job))

    def test_store_order_rejects_reservations_in_unexpected_states(self) -> None:
        cursor = FakeCursor(one_results=[("RELEASED", "CANCELLED")])
        result = self.run_worker(
            store_order,
            {"orderId": "ORD-1", "reservationId": "RES-1"},
            cursor,
        )
        self.assertEqual(result["storeStatus"], "ERROR")
        self.assertIn("Active reservation", result["errorMessage"])
        self.assertEqual(len(cursor.executed), 1)

    def test_non_conflict_order_paid_message_errors_are_not_swallowed(self) -> None:
        job = Job({"orderId": "ORD-1"})
        cursor = FakeCursor(
            one_results=[
                ("cust-001", "Test", "t@example.com", Decimal("5.00"),
                 "COLLECTION", None)
            ],
            all_results=[[ ("Tomatoes", 2, Decimal("2.50"), "PROD-7") ]],
        )
        error = UnexpectedStatus("server error", status_code=503)

        async def fail_paid_message(*, data: object) -> None:
            if data.name == "OrderPaid":
                raise error
            job.published_messages.append(data)

        job.client.publish_message = fail_paid_message
        with patch("order_workers.connect", return_value=FakeConnection(cursor)):
            with self.assertRaises(UnexpectedStatus):
                asyncio.run(notify_producers(job))

    def test_duplicate_product_search_process_start_is_ignored_on_conflict(self) -> None:
        job = Job({"customerId": "C1"})

        async def duplicate_start(*, data: object) -> None:
            raise ConflictError("duplicate business id")

        job.client.create_process_instance = duplicate_start
        result = asyncio.run(return_to_product_searching(job))
        self.assertTrue(result["returnedToSearch"])

    def test_non_duplicate_product_search_start_conflicts_are_not_swallowed(self) -> None:
        job = Job({"customerId": "C1"})
        error = InternalServerErrorError("Camunda server error")

        async def fail_start(*, data: object) -> None:
            raise error

        job.client.create_process_instance = fail_start
        with self.assertRaises(InternalServerErrorError):
            asyncio.run(return_to_product_searching(job))

    def test_store_order_retry_is_successful_without_repeating_writes(self) -> None:
        cursor = FakeCursor(one_results=[("CONSUMED", "CONFIRMED")])
        result = self.run_worker(
            store_order,
            {"orderId": "ORD-1", "reservationId": "RES-1"},
            cursor,
        )
        self.assertEqual(result["storeStatus"], "SUCCESS")
        self.assertEqual(len(cursor.executed), 1)

    def test_release_stock_retry_is_successful_without_restoring_stock_twice(self) -> None:
        cursor = FakeCursor(one_results=[(1,)], all_results=[[]])
        result = self.run_worker(
            release_stock, {"reservationId": "RES-1"}, cursor
        )
        self.assertEqual(result["releaseStatus"], "SUCCESS")
        self.assertEqual(len(cursor.executed), 2)
        self.assertNotIn("UPDATE inventory", self.queries())

    def test_database_failures_reach_camunda_for_retrying_order_workers(self) -> None:
        for worker, variables in (
            (check_stock_availability, {"ItemID": "P-100"}),
            (check_stock, {"basket": [self.LINE]}),
            (reserve_stock, {"customerId": "cust-001", "basket": [self.LINE]}),
            (store_order, {"orderId": "ORD-1", "reservationId": "RES-1"}),
            (release_stock, {"reservationId": "RES-1"}),
        ):
            with self.subTest(worker=worker.__name__), patch(
                "order_workers.connect",
                side_effect=psycopg.OperationalError("database unavailable"),
            ):
                with self.assertRaises(psycopg.OperationalError):
                    asyncio.run(worker(Job(variables)))


    def test_all_message_workers_surface_broker_failures(self) -> None:
        workers = (
            (return_to_product_searching, {"customerId": "C1"}),
            (notify_customer_out_of_stock, {"customerId": "C1"}),
            (notify_customer_order_failed, {"orderId": "O1"}),
            (escalate_order_failure, {"orderId": "O1"}),
            (notify_customer_system_error, {"customerId": "C1"}),
            (notify_producers, {"orderId": "O1"}),
            (payment_request, {"orderId": "O1"}),
        )
        for worker, variables in workers:
            job = Job(variables)

            async def fail(*, data: object) -> None:
                raise ConnectionError("message broker unavailable")

            job.client.publish_message = fail
            with self.subTest(worker=worker.__name__):
                with self.assertRaisesRegex(ConnectionError, "message broker unavailable"):
                    asyncio.run(worker(job))


if __name__ == "__main__":
    unittest.main()
