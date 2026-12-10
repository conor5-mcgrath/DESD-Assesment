"""Checks against real PostgreSQL. Skipped unless TEST_DATABASE_URL is set.

Each test builds the schema and seed data in a temporary schema, then drops it.
"""

import asyncio
import logging
import os
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import psycopg

import order_workers
import product_searching_workers

DATABASE_URL = os.environ.get("TEST_DATABASE_URL")
SQL_FOLDER = Path(__file__).resolve().parent.parent / "Database"


class Job:
    def __init__(self, variables: dict[str, object], publish_error=None) -> None:
        self.variables = SimpleNamespace(to_dict=lambda: variables)
        self.log = logging.getLogger("test-integration")
        self.job_key = "job-1"
        self.client = SimpleNamespace(publish_message=self._publish)
        self.publish_error = publish_error

    async def _publish(self, *, data: object) -> None:
        if self.publish_error:
            raise self.publish_error


@unittest.skipUnless(DATABASE_URL, "set TEST_DATABASE_URL to run")
class DatabaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.schema = f"test_{uuid.uuid4().hex}"
        self.addCleanup(self._drop_schema)
        with psycopg.connect(DATABASE_URL, autocommit=True) as connection:
            connection.execute(f"CREATE SCHEMA {self.schema}")
        with self._connect() as connection:
            for name in ("01_schema.sql", "02_seed.sql"):
                sql = (SQL_FOLDER / name).read_text(encoding="utf-8")
                # The test connection manages the transaction itself.
                sql = sql.replace("BEGIN;", "").replace("COMMIT;", "")
                connection.execute(sql)
        for module in (order_workers, product_searching_workers):
            patcher = patch.object(module, "connect", self._connect)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _connect(self) -> psycopg.Connection:
        return psycopg.connect(DATABASE_URL, options=f"-c search_path={self.schema}")

    def _drop_schema(self) -> None:
        with psycopg.connect(DATABASE_URL, autocommit=True) as connection:
            connection.execute(f"DROP SCHEMA IF EXISTS {self.schema} CASCADE")

    def _value(self, query: str) -> object:
        with self._connect() as connection:
            return connection.execute(query).fetchone()[0]

    def _run(self, worker, variables, **job_options):
        return asyncio.run(worker(Job(variables, **job_options)))

    def _reserve(self) -> dict[str, object]:
        return self._run(
            order_workers.reserve_stock,
            {"customerId": "cust-001", "basket": [{"productId": "P-100", "quantity": 2}]},
        )

    def _tomato_quantity(self) -> int:
        return self._value(
            "SELECT SUM(quantity) FROM basket_items JOIN baskets USING (basket_id) "
            "WHERE customer_id = 'cust-001' AND product_id = 'P-100'"
        )

    def test_add_to_basket_saves_the_item(self) -> None:
        self._run(
            product_searching_workers.add_product_to_basket,
            {"customerId": "cust-001", "productName": "Heritage tomatoes"},
        )
        self.assertEqual(self._tomato_quantity(), 4)

    def test_failed_publish_rolls_the_basket_back(self) -> None:
        with self.assertRaises(ConnectionError):
            self._run(
                product_searching_workers.add_product_to_basket,
                {"customerId": "cust-001", "productName": "Heritage tomatoes"},
                publish_error=ConnectionError("broker down"),
            )
        self.assertEqual(self._tomato_quantity(), 3)

    def test_reserve_then_release_restores_stock(self) -> None:
        reservation = self._reserve()
        self._run(order_workers.release_stock, reservation)
        stock = self._value(
            "SELECT quantity_on_hand FROM inventory WHERE product_id = 'P-100'"
        )
        self.assertEqual(stock, 10)

    def test_store_order_can_be_retried(self) -> None:
        variables = {**self._reserve(), "customerId": "cust-001"}
        self._run(order_workers.store_order, variables)
        retry = self._run(order_workers.store_order, variables)
        self.assertEqual(retry["storeStatus"], "SUCCESS")

    def test_release_stock_can_be_retried(self) -> None:
        reservation = self._reserve()
        self._run(order_workers.release_stock, reservation)
        retry = self._run(order_workers.release_stock, reservation)
        self.assertEqual(retry["releaseStatus"], "SUCCESS")


if __name__ == "__main__":
    unittest.main()
