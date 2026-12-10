import asyncio
import logging
import unittest
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from camunda_orchestration_sdk import JobError
from product_searching_workers import (
    _catalogue,
    add_product_to_basket,
    display_product_list,
    load_products_by_category,
    register_workers,
    search_products,
    show_error_message,
    show_no_results_message,
    show_product_details,
)


CATALOGUE = [
    {"productId": pid, "productName": name, "producerId": producer,
     "category": category, "unitPrice": price}
    for pid, name, producer, category, price in (
        ("P-200", "Sourdough loaf", "PROD-9", "bakery", 4.0),
        ("P-201", "Bread rolls", "PROD-9", "bakery", 2.2),
        ("P-300", "Cheddar", "PROD-11", "dairy", 5.25),
    )
]


class Job:
    def __init__(self, variables: dict[str, object]) -> None:
        self.variables = SimpleNamespace(to_dict=lambda: variables)
        self.log = logging.getLogger("test-product-searching-workers")
        self.client = SimpleNamespace(publish_message=self._publish_message)
        self.published_message = None
        self.job_key = "job-1"

    async def _publish_message(self, *, data: object) -> None:
        self.published_message = data


class ProductSearchingWorkerTests(unittest.TestCase):
    def setUp(self) -> None:
        catalogue = patch(
            "product_searching_workers._catalogue", return_value=CATALOGUE
        )
        catalogue.start()
        self.addCleanup(catalogue.stop)

    def test_search_finds_products_case_insensitively(self) -> None:
        result = asyncio.run(search_products(Job({"searchTerm": "BREAD"})))

        self.assertTrue(result["resultsFound"])
        self.assertEqual(
            [item["productName"] for item in result["products"]], ["Bread rolls"]
        )

    def test_search_without_matches_sets_results_found_false(self) -> None:
        result = asyncio.run(search_products(Job({"searchTerm": "zzz"})))

        self.assertIs(result["resultsFound"], False)
        self.assertEqual(result["products"], [])

    def test_empty_search_term_uses_the_no_results_path(self) -> None:
        result = asyncio.run(search_products(Job({"searchTerm": "  "})))

        self.assertEqual(result, {"products": [], "resultsFound": False})

    def test_empty_category_uses_no_results_path(self) -> None:
        result = asyncio.run(load_products_by_category(Job({"category": "  "})))
        self.assertEqual(result, {"products": [], "resultsFound": False})

    def test_product_details_returns_catalogue_record(self) -> None:
        result = asyncio.run(
            show_product_details(Job({"productName": "Sourdough loaf"}))
        )
        self.assertEqual(result["selectedProduct"]["productId"], "P-200")

    def test_category_load_returns_only_that_category(self) -> None:
        result = asyncio.run(load_products_by_category(Job({"category": "dairy"})))

        self.assertTrue(result["resultsFound"])
        self.assertTrue(all(item["category"] == "dairy" for item in result["products"]))

    def test_unknown_category_returns_an_empty_list_not_an_error(self) -> None:
        result = asyncio.run(load_products_by_category(Job({"category": "cars"})))

        self.assertEqual(result, {"products": [], "resultsFound": False})

    def test_backend_failure_in_search_throws_searchfailed(self) -> None:
        with patch(
            "product_searching_workers._query_products",
            side_effect=ConnectionError("db down"),
        ):
            with self.assertRaises(JobError) as context:
                asyncio.run(search_products(Job({"searchTerm": "bread"})))

        self.assertEqual(context.exception.error_code, "SEARCH_FAILED")

    def test_backend_failure_in_category_load_throws_loadfailed(self) -> None:
        with patch(
            "product_searching_workers._query_products",
            side_effect=ConnectionError("db down"),
        ):
            with self.assertRaises(JobError) as context:
                asyncio.run(load_products_by_category(Job({"category": "dairy"})))

        self.assertEqual(context.exception.error_code, "LOAD_FAILED")

    def test_adding_a_product_saves_it_and_starts_the_order_process(self) -> None:
        job = Job({"customerId": "cust-001", "productName": "Sourdough loaf"})
        with patch("product_searching_workers.connect") as connect:
            cursor = connect.return_value.__enter__.return_value.cursor.return_value
            cursor = cursor.__enter__.return_value
            # customer email, basket id, new line quantity
            cursor.fetchone.side_effect = [("test@example.com",), (1,), (2,)]
            result = asyncio.run(add_product_to_basket(job))

        self.assertTrue(result["addedToBasket"])
        message = job.published_message
        self.assertEqual(message.name, "ProductAddedToBasket")
        self.assertEqual(message.correlation_key, "cust-001")
        variables = message.variables.additional_properties
        self.assertEqual(variables["itemID"], "P-200")
        self.assertEqual(variables["quantity"], 2)
        self.assertEqual(variables["SelectedQuantity"], 2)

    def test_adding_uses_selected_product_name_and_reloads_catalogue_record(self) -> None:
        job = Job(
            {
                "customerId": "cust-001",
                "selectedProduct": {"productName": "Sourdough loaf", "unitPrice": -99},
            }
        )
        with patch("product_searching_workers.connect") as connect:
            cursor = connect.return_value.__enter__.return_value.cursor.return_value
            cursor = cursor.__enter__.return_value
            cursor.fetchone.side_effect = [("test@example.com",), (1,), (2,)]
            result = asyncio.run(add_product_to_basket(job))
        self.assertTrue(result["addedToBasket"])
        sent = job.published_message.variables.additional_properties
        self.assertEqual(sent["itemID"], "P-200")
        self.assertEqual(sent["itemPrice"], 4.0)

    def test_adding_requires_a_customer(self) -> None:
        job = Job({"productName": "Sourdough loaf"})
        with self.assertRaisesRegex(ValueError, "customerId"):
            asyncio.run(add_product_to_basket(job))
        self.assertIsNone(job.published_message)

    def test_register_workers_matches_product_searching_bpmn_job_types(self) -> None:
        registrations: list[dict[str, object]] = []
        client = SimpleNamespace(
            create_job_worker=lambda **kwargs: registrations.append(kwargs)
        )

        register_workers(client)

        self.assertEqual(
            {entry["config"].job_type for entry in registrations},
            {
                "search-products",
                "load-products-by-category",
                "display-product-list",
                "show-no-results-message",
                "show-product-details",
                "add-product-to-basket",
                "show-error-message",
            },
        )


class ProductWorkerErrorTests(unittest.TestCase):
    def setUp(self) -> None:
        catalogue = patch(
            "product_searching_workers._catalogue", return_value=CATALOGUE
        )
        self.catalogue = catalogue.start()
        self.addCleanup(catalogue.stop)

    def add_to_basket(self, variables, rows, publish_error=None):
        job = Job(variables)
        if publish_error:

            async def fail(*, data: object) -> None:
                raise publish_error

            job.client = SimpleNamespace(publish_message=fail)
        with patch("product_searching_workers.connect") as connect:
            self.connection = connect.return_value
            cursor = self.connection.__enter__.return_value.cursor.return_value
            cursor.__enter__.return_value.fetchone.side_effect = rows
            self.job = job
            return asyncio.run(add_product_to_basket(job))

    def test_display_product_list(self) -> None:
        result = asyncio.run(display_product_list(Job({"products": CATALOGUE})))
        self.assertTrue(result["productListDisplayed"])

    def test_display_product_list_rejects_a_missing_list(self) -> None:
        with self.assertRaisesRegex(ValueError, "products must be a list"):
            asyncio.run(display_product_list(Job({})))

    def test_message_workers(self) -> None:
        empty = asyncio.run(show_no_results_message(Job({})))
        error = asyncio.run(show_error_message(Job({})))
        self.assertIn("No products matched", empty["noResultsMessage"])
        self.assertIn("Something went wrong", error["errorMessage"])

    def test_product_details_rejects_missing_and_unknown_names(self) -> None:
        for variables, message in (
            ({}, "productName"),
            ({"productName": "Nothing"}, "not found"),
        ):
            with self.subTest(variables=variables):
                with self.assertRaisesRegex(ValueError, message):
                    asyncio.run(show_product_details(Job(variables)))

    def test_add_rejects_unknown_product_and_bad_quantity(self) -> None:
        for extra, message in (
            ({"productName": "Nothing"}, "not found"),
            ({"quantity": 0}, "positive integer"),
            ({"quantity": "2"}, "positive integer"),
        ):
            variables = {"customerId": "c", "productName": "Cheddar", **extra}
            with self.subTest(extra=extra):
                with self.assertRaisesRegex(ValueError, message):
                    self.add_to_basket(variables, [])
                self.assertIsNone(self.job.published_message)

    def test_add_rejects_unknown_customer(self) -> None:
        with self.assertRaisesRegex(ValueError, "Customer not found"):
            self.add_to_basket({"customerId": "x", "productName": "Cheddar"}, [None])
        self.assertIsNone(self.job.published_message)

    def test_add_lets_publish_failure_reach_the_transaction(self) -> None:
        with self.assertRaises(ConnectionError):
            self.add_to_basket(
                {"customerId": "c", "productName": "Cheddar"},
                [("t@example.com",), (1,), (1,)],
                publish_error=ConnectionError("broker down"),
            )
        # psycopg rolls back when the context manager receives the exception.
        self.assertIs(self.connection.__exit__.call_args[0][0], ConnectionError)


class CatalogueTests(unittest.TestCase):
    def test_catalogue_maps_database_rows(self) -> None:
        with patch("product_searching_workers.connect") as connect:
            cursor = connect.return_value.__enter__.return_value.cursor.return_value
            cursor.__enter__.return_value.fetchall.return_value = [
                ("P-100", "Tomatoes", "PROD-7", "Vegetables", Decimal("2.50"))
            ]
            products = _catalogue()
        self.assertEqual(products[0]["category"], "vegetables")
        self.assertEqual(products[0]["unitPrice"], 2.5)

    def test_database_failure_becomes_the_bpmn_error_code(self) -> None:
        for worker, variables, code in (
            (search_products, {"searchTerm": "bread"}, "SEARCH_FAILED"),
            (load_products_by_category, {"category": "dairy"}, "LOAD_FAILED"),
        ):
            with self.subTest(code=code), patch(
                "product_searching_workers.connect",
                side_effect=RuntimeError("no database"),
            ):
                with self.assertRaises(JobError) as context:
                    asyncio.run(worker(Job(variables)))
                self.assertEqual(context.exception.error_code, code)


    def test_display_product_list_rejects_non_object_entries(self) -> None:
        with self.assertRaisesRegex(ValueError, "products entries must be objects"):
            asyncio.run(display_product_list(Job({"products": ["not-a-product"]})))

    def test_product_lookup_workers_propagate_catalogue_failures(self) -> None:
        for worker, variables in (
            (show_product_details, {"productName": "Cheddar"}),
            (add_product_to_basket, {"customerId": "c", "productName": "Cheddar"}),
        ):
            with self.subTest(worker=worker.__name__), patch(
                "product_searching_workers._catalogue",
                side_effect=ConnectionError("catalogue unavailable"),
            ):
                with self.assertRaisesRegex(ConnectionError, "catalogue unavailable"):
                    asyncio.run(worker(Job(variables)))

    def test_add_to_basket_database_failure_reaches_camunda_for_retry(self) -> None:
        with patch(
            "product_searching_workers.connect",
            side_effect=ConnectionError("database unavailable"),
        ):
            with self.assertRaisesRegex(ConnectionError, "database unavailable"):
                asyncio.run(
                    add_product_to_basket(
                        Job({"customerId": "cust-001", "productName": "Cheddar"})
                    )
                )


if __name__ == "__main__":
    unittest.main()
