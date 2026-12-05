"""Demo job workers for the product searching BPMN."""

from __future__ import annotations

from collections.abc import Callable
from copy import deepcopy

from camunda_orchestration_sdk import (
    CamundaAsyncClient,
    ConnectedJobContext,
    JobError,
    WorkerConfig,
)

DEMO_PRODUCTS: list[dict[str, object]] = [
    {
        "productId": "P-100",
        "productName": "Heritage tomatoes",
        "producerId": "PROD-7",
        "category": "vegetables",
        "unitPrice": 2.5,
    },
    {
        "productId": "P-101",
        "productName": "Carrots",
        "producerId": "PROD-7",
        "category": "vegetables",
        "unitPrice": 1.2,
    },
    {
        "productId": "P-200",
        "productName": "Sourdough loaf",
        "producerId": "PROD-9",
        "category": "bakery",
        "unitPrice": 4.0,
    },
    {
        "productId": "P-201",
        "productName": "Bread rolls",
        "producerId": "PROD-9",
        "category": "bakery",
        "unitPrice": 2.2,
    },
    {
        "productId": "P-300",
        "productName": "Farm milk",
        "producerId": "PROD-4",
        "category": "dairy",
        "unitPrice": 1.6,
    },
    {
        "productId": "P-301",
        "productName": "Cheddar",
        "producerId": "PROD-4",
        "category": "dairy",
        "unitPrice": 5.5,
    },
    {
        "productId": "P-400",
        "productName": "Strawberry jam",
        "producerId": "PROD-2",
        "category": "preserves",
        "unitPrice": 3.8,
    },
    {
        "productId": "P-500",
        "productName": "Pumpkin",
        "producerId": "PROD-7",
        "category": "seasonal",
        "unitPrice": 3.0,
    },
]
DEMO_CATEGORIES = {"vegetables", "dairy", "bakery", "preserves", "seasonal"}
DEMO_BASKET: list[dict[str, object]] = []

# Error codes that the BPMN error boundary events listen for. They are only
# thrown for technical failures (e.g. the product backend is down), never for
# customer input such as an empty search term.
SEARCH_FAILED = "SEARCH_FAILED"
LOAD_FAILED = "LOAD_FAILED"


def _variables(job: ConnectedJobContext) -> dict[str, object]:
    return job.variables.to_dict()


def _required_string(variables: dict[str, object], name: str) -> str:
    value = variables.get(name)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value.strip()


def _find_product(name: str) -> dict[str, object] | None:
    wanted = name.casefold()
    for product in DEMO_PRODUCTS:
        if str(product["productName"]).casefold() == wanted:
            return product
    return None


def _query_products(
    matches: Callable[[dict[str, object]], bool],
) -> list[dict[str, object]]:
    """Stand-in for the product database query (replace with the real backend)."""
    return [deepcopy(product) for product in DEMO_PRODUCTS if matches(product)]


async def search_products(job: ConnectedJobContext) -> dict[str, object]:
    variables = _variables(job)
    term = str(variables.get("searchTerm") or "").strip().casefold()
    if not term:
        # Customer input problem, not a technical failure: use the "no results" path.
        return {"products": [], "resultsFound": False}

    try:
        products = _query_products(
            lambda product: term in str(product["productName"]).casefold()
            or term in str(product["category"]).casefold()
        )
    except Exception as error:
        raise JobError(SEARCH_FAILED, f"Product search is unavailable: {error}") from error

    job.log.info(f"Demo product search for '{term}': {len(products)} result(s)")
    return {"products": products, "resultsFound": len(products) > 0}


async def load_products_by_category(job: ConnectedJobContext) -> dict[str, object]:
    variables = _variables(job)
    category = str(variables.get("category") or "").strip().casefold()
    if category not in DEMO_CATEGORIES:
        # Customer input problem, not a technical failure: return an empty list.
        return {"products": [], "resultsFound": False}

    try:
        products = _query_products(lambda product: product["category"] == category)
    except Exception as error:
        raise JobError(LOAD_FAILED, f"Product loading is unavailable: {error}") from error

    job.log.info(f"Demo category load for '{category}': {len(products)} product(s)")
    return {"products": products, "resultsFound": len(products) > 0}


async def display_product_list(job: ConnectedJobContext) -> dict[str, object]:
    variables = _variables(job)
    products = variables.get("products")
    if not isinstance(products, list):
        raise ValueError("products must be a list")
    names = ", ".join(str(item.get("productName")) for item in products)
    job.log.info(f"Demo: displaying {len(products)} product(s): {names}")
    return {"productListDisplayed": True}


async def show_no_results_message(job: ConnectedJobContext) -> dict[str, object]:
    message = "No products matched your search. Try a different term or category."
    job.log.info(f"Demo: {message}")
    return {"noResultsMessage": message}


async def show_product_details(job: ConnectedJobContext) -> dict[str, object]:
    variables = _variables(job)
    product_name = _required_string(variables, "productName")
    product = _find_product(product_name)
    if product is None:
        raise ValueError(f"Product not found: {product_name}")
    job.log.info(f"Demo: showing details for {product_name}")
    return {"selectedProduct": deepcopy(product)}


async def add_product_to_basket(job: ConnectedJobContext) -> dict[str, object]:
    variables = _variables(job)
    product = variables.get("selectedProduct")
    if not isinstance(product, dict):
        name = _required_string(variables, "productName")
        product = _find_product(name)
        if product is None:
            raise ValueError(f"Product not found: {name}")

    for line in DEMO_BASKET:
        if line["productId"] == product["productId"]:
            line["quantity"] = int(str(line["quantity"])) + 1
            break
    else:
        DEMO_BASKET.append(
            {
                "productId": product["productId"],
                "productName": product["productName"],
                "producerId": product["producerId"],
                "quantity": 1,
                "unitPrice": product["unitPrice"],
            }
        )
    job.log.info(f"Demo: added {product['productName']} to the basket")
    return {"basket": deepcopy(DEMO_BASKET), "addedToBasket": True}


async def show_error_message(job: ConnectedJobContext) -> dict[str, object]:
    message = "Something went wrong while searching. Please try again later."
    job.log.info(f"Demo: {message}")
    return {"errorMessage": message}


def register_workers(client: CamundaAsyncClient) -> None:
    workers = (
        ("search-products", search_products),
        ("load-products-by-category", load_products_by_category),
        ("display-product-list", display_product_list),
        ("show-no-results-message", show_no_results_message),
        ("show-product-details", show_product_details),
        ("add-product-to-basket", add_product_to_basket),
        ("show-error-message", show_error_message),
    )
    for job_type, callback in workers:
        client.create_job_worker(
            config=WorkerConfig(
                job_type=job_type,
                job_timeout_milliseconds=30_000,
                max_concurrent_jobs=5,
                worker_name=f"product-searching-{job_type}",
            ),
            callback=callback,
            execution_strategy="async",
        )
