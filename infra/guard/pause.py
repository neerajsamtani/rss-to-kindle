"""Pause only the four application functions once the monthly budget is reached."""

import os
from decimal import Decimal

import boto3
from botocore.config import Config


def check(event, context):
    budget = boto3.client("budgets", region_name="us-east-1").describe_budget(
        AccountId=os.environ["ACCOUNT"], BudgetName=os.environ["BUDGET"]
    )["Budget"]
    if budget.get("HealthStatus", {}).get("Status") == "UNHEALTHY":
        raise RuntimeError("Application budget unhealthy")
    actual = budget["CalculatedSpend"]["ActualSpend"]
    limit = budget["BudgetLimit"]
    if actual["Unit"] != "USD" or limit["Unit"] != "USD":
        raise RuntimeError("Expected a USD cost budget")
    if Decimal(actual["Amount"]) < Decimal(limit["Amount"]):
        return "below limit"

    client = boto3.client(
        "lambda", config=Config(retries={"mode": "standard", "total_max_attempts": 4})
    )
    pause(client, os.environ["QUEUE_MAPPING"], os.environ["FUNCTIONS"].split(","))
    return "paused"


def pause(client, mapping: str, functions: list[str]) -> None:
    # Stop polling first so throttled invocations do not exhaust the SQS receive count.
    state = client.get_event_source_mapping(UUID=mapping)["State"]
    if state == "Enabled":
        client.update_event_source_mapping(UUID=mapping, Enabled=False)
    for name in functions:
        current = client.get_function_concurrency(FunctionName=name)
        if current.get("ReservedConcurrentExecutions") != 0:
            client.put_function_concurrency(FunctionName=name, ReservedConcurrentExecutions=0)
    if state not in ("Enabled", "Disabled", "Disabling"):
        raise RuntimeError("Retry after the event source mapping finishes updating")
