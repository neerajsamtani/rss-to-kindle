"""Account-level resources kept separate from application deployments."""

import aws_cdk as cdk
from aws_cdk import aws_events as events
from aws_cdk import aws_events_targets as targets
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as fn
from aws_cdk import aws_logs as logs
from aws_cdk.aws_budgets import CfnBudget as Budget


class Operations(cdk.Stack):
    def __init__(self, app, **kwargs):
        super().__init__(app, "RssToKindleOperations", **kwargs)
        email = cdk.CfnParameter(self, "NotifyEmail", type="String", no_echo=True)
        budget = Budget(
            self,
            "MonthlyCost",
            budget=Budget.BudgetDataProperty(
                budget_name="RssToKindle-monthly",
                budget_type="COST",
                time_unit="MONTHLY",
                budget_limit=Budget.SpendProperty(amount=3, unit="USD"),
                metrics=["UnblendedCost"],
            ),
            notifications_with_subscribers=[
                Budget.NotificationWithSubscribersProperty(
                    notification=Budget.NotificationProperty(
                        comparison_operator="GREATER_THAN",
                        notification_type="ACTUAL",
                        threshold=threshold,
                        threshold_type="PERCENTAGE",
                    ),
                    subscribers=[
                        Budget.SubscriberProperty(
                            subscription_type="EMAIL", address=email.value_as_string
                        )
                    ],
                )
                for threshold in (50, 75, 100)
            ],
        )
        cdk.CfnOutput(self, "MonthlyBudget", value=budget.ref)

        Budget(
            self,
            "AccountAlert",
            budget=Budget.BudgetDataProperty(
                budget_name="Account-monthly-20",
                budget_type="COST",
                time_unit="MONTHLY",
                budget_limit=Budget.SpendProperty(amount=20, unit="USD"),
                metrics=["UnblendedCost"],
            ),
            notifications_with_subscribers=[
                Budget.NotificationWithSubscribersProperty(
                    notification=Budget.NotificationProperty(
                        comparison_operator="GREATER_THAN",
                        notification_type="ACTUAL",
                        threshold=t,
                        threshold_type="PERCENTAGE",
                    ),
                    subscribers=[
                        Budget.SubscriberProperty(
                            subscription_type="EMAIL", address=email.value_as_string
                        )
                    ],
                )
                for t in (75, 100)
            ],
        )
        self.add_pause(budget)
        operator = cdk.CfnParameter(
            self,
            "OperatorArn",
            type="String",
            allowed_pattern=r"arn:aws:iam::[0-9]{12}:(user|role)/[a-zA-Z0-9+=,.@_/-]+",
        )
        role = iam.Role(
            self,
            "Deployer",
            role_name="RssToKindleDeployer",
            assumed_by=iam.ArnPrincipal(operator.value_as_string),
            description="Publish CDK assets and deploy from an authorized operator session.",
        )
        repo = cdk.CfnParameter(
            self,
            "GitHubRepository",
            type="String",
            allowed_pattern=r"[a-zA-Z0-9-]+/[a-zA-Z0-9_.-]+",
        ).value_as_string
        repo_id = cdk.CfnParameter(
            self, "GitHubRepositoryId", type="String", allowed_pattern="[0-9]+"
        ).value_as_string
        github = "token.actions.githubusercontent.com"
        provider = iam.CfnOIDCProvider(
            self, "GitHub", url="https://" + github, client_id_list=["sts.amazonaws.com"]
        )
        role.assume_role_policy.add_statements(
            iam.PolicyStatement(
                actions=["sts:AssumeRoleWithWebIdentity"],
                principals=[
                    iam.FederatedPrincipal(provider.ref, {}, "sts:AssumeRoleWithWebIdentity")
                ],
                conditions={
                    "StringEquals": {
                        github + ":aud": "sts.amazonaws.com",
                        github + ":sub": f"repo:{repo}:environment:aws",
                        github + ":repository_id": repo_id,
                        github + ":ref": "refs/heads/main",
                        github + ":workflow": "Deploy AWS library",
                    }
                },
            )
        )
        # CDK's bootstrap roles perform the deployment using CloudFormation.
        role.add_to_policy(
            iam.PolicyStatement(
                actions=["sts:AssumeRole", "sts:TagSession"],
                resources=[
                    f"arn:{self.partition}:iam::{self.account}:role/cdk-hnb659fds-{name}-role-{self.account}-{self.region}"
                    for name in ("deploy", "file-publishing", "lookup")
                ],
            )
        )
        role.add_to_policy(
            iam.PolicyStatement(
                actions=["cloudformation:DescribeStacks"],
                resources=[
                    f"arn:{self.partition}:cloudformation:{self.region}:{self.account}:stack/{stack}/*"
                    for stack in ("CDKToolkit", "RssToKindle")
                ],
            )
        )
        role.add_to_policy(
            iam.PolicyStatement(
                actions=["ssm:GetParameter"],
                resources=[
                    f"arn:{self.partition}:ssm:{self.region}:{self.account}:parameter/rss-to-kindle/config"
                ],
            )
        )
        cdk.CfnOutput(self, "DeployRoleArn", value=role.role_arn)

    def add_pause(self, budget):
        # Bind exact physical names from the deployed stack. Exclude CDK custom resources.
        names = [
            cdk.CfnParameter(
                self,
                name + "Function",
                type="String",
                allowed_pattern=f"RssToKindle-{name}[A-F0-9]{{8}}-[A-Za-z0-9]+",
            ).value_as_string
            for name in ("ApiHandler", "Poller", "Recovery", "Worker")
        ]
        mapping = cdk.CfnParameter(
            self, "QueueMapping", type="String", allowed_pattern="[a-f0-9-]{36}"
        ).value_as_string
        function = fn.Function(
            self,
            "CostGuard",
            code=fn.Code.from_asset("infra/guard", exclude=["__pycache__", "*.pyc"]),
            handler="pause.check",
            runtime=fn.Runtime.PYTHON_3_12,
            timeout=cdk.Duration.seconds(60),
            memory_size=256,
            log_group=logs.LogGroup(
                self,
                "GuardLog",
                retention=logs.RetentionDays.TWO_WEEKS,
                removal_policy=cdk.RemovalPolicy.DESTROY,
            ),
            environment={
                "BUDGET": budget.ref,
                "ACCOUNT": self.account,
                "FUNCTIONS": cdk.Fn.join(",", names),
                "QUEUE_MAPPING": mapping,
            },
        )
        function.add_to_role_policy(
            iam.PolicyStatement(
                actions=["budgets:ViewBudget"],
                resources=[f"arn:{self.partition}:budgets::{self.account}:budget/{budget.ref}"],
            )
        )
        base = f"arn:{self.partition}:lambda:{self.region}:{self.account}:"
        function.add_to_role_policy(
            iam.PolicyStatement(
                actions=["lambda:GetFunctionConcurrency", "lambda:PutFunctionConcurrency"],
                resources=[base + "function:" + name for name in names],
            )
        )
        function.add_to_role_policy(
            iam.PolicyStatement(
                actions=["lambda:GetEventSourceMapping", "lambda:UpdateEventSourceMapping"],
                resources=[base + "event-source-mapping:" + mapping],
            )
        )
        events.Rule(
            self,
            "HourlyCheck",
            schedule=events.Schedule.rate(cdk.Duration.hours(1)),
            targets=[targets.LambdaFunction(function)],
        )
        cdk.CfnOutput(self, "GuardName", value=function.function_name)


if __name__ == "__main__":
    app = cdk.App()
    operations = Operations(app)
    app.synth()
