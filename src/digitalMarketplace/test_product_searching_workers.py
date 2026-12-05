import asyncio
import logging
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from camunda_orchestration_sdk import JobError
from product_searching_workers import (
    DEMO_BASKET,
    add_product_to_basket,
    load_products_by_category,
    register_workers,
    search_products,
    show_product_details,
)


class FakeJob:
    def __init__(self, variables: dict[str, object]) -> None:
        self.variables = SimpleNamespace(to_dict=lambda: variables)
        self.log = logging.getLogger("test-product-searching-workers")


class ProductSearchingWorkerTests(unittest.TestCase):
    def setUp(self) -> None:
        DEMO_BASKET.clear()

    def test_search_finds_products_case_insensitively(self) -> None:
        result = asyncio.run(search_products(FakeJob({"searchTerm": "BREAD"})))

        self.assertTrue(result["resultsFound"])
        self.assertEqual(
            [item["productName"] for item in result["products"]], ["Bread rolls"]
        )

    def test_search_without_matches_sets_results_found_false(self) -> None:
        result = asyncio.run(search_products(FakeJob({"searchTerm": "zzz"})))

        self.assertIs(result["resultsFound"], False)
        self.assertEqual(result["products"], [])

    def test_empty_search_term_uses_the_no_results_path(self) -> None:
        result = asyncio.run(search_products(FakeJob({"searchTerm": "  "})))

        self.assertEqual(result, {"products": [], "resultsFound": False})

    def test_category_load_returns_only_that_category(self) -> None:
        result = asyncio.run(load_products_by_category(FakeJob({"category": "dairy"})))

        self.assertTrue(result["resultsFound"])
        self.assertTrue(all(item["category"] == "dairy" for item in result["products"]))

    def test_unknown_category_returns_an_empty_list_not_an_error(self) -> None:
        result = asyncio.run(load_products_by_category(FakeJob({"category": "cars"})))

        self.assertEqual(result, {"products": [], "resultsFound": False})

    def test_backend_failure_in_search_throws_searchfailed(self) -> None:
        with patch(
            "product_searching_workers._query_products",
            side_effect=ConnectionError("db down"),
        ):
            with self.assertRaises(JobError) as context:
                asyncio.run(search_products(FakeJob({"searchTerm": "bread"})))

        self.assertEqual(context.exception.error_code, "SEARCH_FAILED")

    def test_backend_failure_in_category_load_throws_loadfailed(self) -> None:
        with patch(
            "product_searching_workers._query_products",
            side_effect=ConnectionError("db down"),
        ):
            with self.assertRaises(JobError) as context:
                asyncio.run(load_products_by_category(FakeJob({"category": "dairy"})))

        self.assertEqual(context.exception.error_code, "LOAD_FAILED")

    def test_adding_the_same_product_twice_increases_quantity(self) -> None:
        details = asyncio.run(
            show_product_details(FakeJob({"productName": "Sourdough loaf"}))
        )
        job_vars = {"selectedProduct": details["selectedProduct"]}

        asyncio.run(add_product_to_basket(FakeJob(job_vars)))
        result = asyncio.run(add_product_to_basket(FakeJob(job_vars)))

        self.assertEqual(len(result["basket"]), 1)
        self.assertEqual(result["basket"][0]["quantity"], 2)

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


if __name__ == "__main__":
    unittest.main()
