"""
Entry point for the Camunda 8 job workers.

Connects to a Camunda 8 cluster over its Orchestration Cluster REST API using
environment-provided settings, then starts the order, delivery and product searching job workers.
"""

import asyncio
import os

from camunda_orchestration_sdk import CamundaAsyncClient
from delivery_workers import register_workers as register_delivery_workers
from order_workers import register_workers as register_order_workers
from product_searching_workers import (
    register_workers as register_product_searching_workers,
)
from dotenv import load_dotenv

load_dotenv()


def _required_environment_variable(*names: str) -> str:
    for name in names:
        value = os.environ.get(name)
        if value:
            return value
    raise RuntimeError(f"Set one of these environment variables: {', '.join(names)}")


async def main() -> None:
    configuration = {
        "CAMUNDA_REST_ADDRESS": _required_environment_variable(
            "CAMUNDA_REST_ADDRESS",
            "ZEEBE_REST_ADDRESS",
        ),
        "CAMUNDA_CLIENT_ID": _required_environment_variable(
            "CAMUNDA_CLIENT_ID",
            "ZEEBE_CLIENT_ID",
        ),
        "CAMUNDA_CLIENT_SECRET": _required_environment_variable(
            "CAMUNDA_CLIENT_SECRET",
            "ZEEBE_CLIENT_SECRET",
        ),
        "CAMUNDA_AUTH_STRATEGY": os.environ.get("CAMUNDA_AUTH_STRATEGY", "OAUTH"),
    }

    async with CamundaAsyncClient(configuration=configuration) as client:
        register_order_workers(client)
        register_delivery_workers(client)
        register_product_searching_workers(client)

        print("Order, delivery and product searching workers started. Waiting for jobs...\n")
        await client.run_workers()


if __name__ == "__main__":
    asyncio.run(main())
