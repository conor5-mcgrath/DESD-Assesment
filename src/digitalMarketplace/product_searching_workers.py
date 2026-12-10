"""Demo job workers for the product searching BPMN."""

from __future__ import annotations

from collections.abc import Callable

from camunda_orchestration_sdk import (
    CamundaAsyncClient,
    ConnectedJobContext,
    JobError,
    MessagePublicationRequest,
    MessagePublicationRequestVariables,
    WorkerConfig,
)

from database import connect

# Starts the order process (message start event "Product added to basket").
PRODUCT_ADDED_MESSAGE = "ProductAddedToBasket"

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


def _catalogue() -> list[dict[str, object]]:
    """Read the catalogue from the same inventory table that checkout uses."""
    with connect() as connection, connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT product_id, product_name, producer_id, category, unit_price
              FROM inventory
             ORDER BY product_id
            """
        )
        return [
            {
                "productId": product_id,
                "productName": product_name,
                "producerId": producer_id,
                "category": category.casefold(),
                "unitPrice": float(unit_price),
            }
            for product_id, product_name, producer_id, category, unit_price
            in cursor.fetchall()
        ]


def _find_product(name: str) -> dict[str, object] | None:
    wanted = name.casefold()
    for product in _catalogue():
        if str(product["productName"]).casefold() == wanted:
            return product
    return None


def _query_products(
    matches: Callable[[dict[str, object]], bool],
) -> list[dict[str, object]]:
    return [product for product in _catalogue() if matches(product)]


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
    if not category:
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
    if any(not isinstance(item, dict) for item in products):
        raise ValueError("products entries must be objects")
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
    return {"selectedProduct": product}


def _save_to_basket(
    cursor: object, customer_id: str, product_id: object, quantity: int
) -> int:
    """Add to the customer's active basket and return the line's new quantity."""
    cursor.execute(
        """
        INSERT INTO baskets (customer_id) VALUES (%s)
        ON CONFLICT (customer_id) WHERE status = 'ACTIVE'
        DO UPDATE SET customer_id = EXCLUDED.customer_id
        RETURNING basket_id
        """,
        (customer_id,),
    )
    basket_id = cursor.fetchone()[0]
    cursor.execute(
        """
        INSERT INTO basket_items (basket_id, product_id, quantity)
        VALUES (%s, %s, %s)
        ON CONFLICT (basket_id, product_id)
        DO UPDATE SET quantity = basket_items.quantity + EXCLUDED.quantity
        RETURNING quantity
        """,
        (basket_id, product_id, quantity),
    )
    return cursor.fetchone()[0]


async def add_product_to_basket(job: ConnectedJobContext) -> dict[str, object]:
    variables = _variables(job)
    customer_id = _required_string(variables, "customerId")
    selected = variables.get("selectedProduct")
    if isinstance(selected, dict):
        name = _required_string(selected, "productName")
    else:
        name = _required_string(variables, "productName")
    # Always re-read, so price and producer are never taken from process data.
    product = _find_product(name)
    if product is None:
        raise ValueError(f"Product not found: {name}")
    quantity = variables.get("quantity")
    if quantity is None:
        quantity = 1
    if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity < 1:
        raise ValueError("quantity must be a positive integer")

    # A failed publish raises inside the transaction, which rolls the basket back.
    with connect() as connection, connection.cursor() as cursor:
        cursor.execute(
            "SELECT email FROM customers WHERE customer_id = %s", (customer_id,)
        )
        customer = cursor.fetchone()
        if customer is None:
            raise ValueError(f"Customer not found: {customer_id}")
        line_quantity = _save_to_basket(
            cursor, customer_id, product["productId"], quantity
        )
        message_variables = {
            "customerId": customer_id,
            "customerEmail": customer[0],
            "currency": variables.get("currency") or "GBP",
            "itemID": product["productId"],
            "itemName": product["productName"],
            "itemPrice": product["unitPrice"],
            "itemProducer": product["producerId"],
            "quantity": line_quantity,
            # The order process's stock gateway compares against this name.
            "SelectedQuantity": line_quantity,
        }
        await job.client.publish_message(
            data=MessagePublicationRequest(
                name=PRODUCT_ADDED_MESSAGE,
                correlation_key=customer_id,
                message_id=f"{PRODUCT_ADDED_MESSAGE}:{job.job_key}",
                time_to_live=60_000,
                variables=MessagePublicationRequestVariables.from_dict(
                    message_variables
                ),
            )
        )
    job.log.info(f"Added {quantity} x {product['productName']} for {customer_id}")
    return {"addedToBasket": True}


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
