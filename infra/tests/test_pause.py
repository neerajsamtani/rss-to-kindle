import os
import unittest
from unittest.mock import Mock, call, patch

from infra.guard import pause


class PauseTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(
            patch.dict(
                os.environ,
                dict(
                    ACCOUNT="test",
                    BUDGET="app",
                    QUEUE_MAPPING="mapping",
                    FUNCTIONS="api,poller,recovery,worker",
                ),
            )
        )
        self.budget = Mock()
        self.client = Mock()
        self.enterContext(
            patch.object(
                pause.boto3,
                "client",
                side_effect=lambda service, **kw: {"lambda": self.client, "budgets": self.budget}[
                    service
                ],
            )
        )

    def run_check(self, amount):
        self.budget.describe_budget.return_value = {
            "Budget": {
                "BudgetLimit": {"Amount": "3", "Unit": "USD"},
                "CalculatedSpend": {"ActualSpend": {"Amount": amount, "Unit": "USD"}},
            }
        }
        return pause.check({}, None)

    def test_below(self):
        self.assertEqual(self.run_check("2.999"), "below limit")
        self.assertEqual(self.client.mock_calls, [])

    def test_at_limit(self):
        self.client.get_event_source_mapping.return_value = {"State": "Enabled"}
        self.client.get_function_concurrency.return_value = {}
        self.assertEqual(self.run_check("3.0"), "paused")
        self.client.update_event_source_mapping.assert_called_once_with(
            UUID="mapping", Enabled=False
        )
        self.assertEqual(
            self.client.put_function_concurrency.call_args_list,
            [
                call(FunctionName=name, ReservedConcurrentExecutions=0)
                for name in ("api", "poller", "recovery", "worker")
            ],
        )

    def test_already_paused(self):
        self.client.get_event_source_mapping.return_value = {"State": "Disabled"}
        self.client.get_function_concurrency.return_value = {"ReservedConcurrentExecutions": 0}
        self.assertEqual(self.run_check("3.50"), "paused")
        self.client.put_function_concurrency.assert_not_called()
        self.client.update_event_source_mapping.assert_not_called()
