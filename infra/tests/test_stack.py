import tempfile
import unittest
from pathlib import Path

import aws_cdk as cdk
from aws_cdk.assertions import Match, Template

from infra.app import KindleStack


class StackTests(unittest.TestCase):
    def synth(self, **context):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        app = cdk.App(outdir=directory, context=context)
        return Template.from_stack(KindleStack(app, Path("rss_to_kindle")))

    def test_safe_defaults(self):
        template = self.synth()
        template.has_resource_properties(
            "AWS::Scheduler::Schedule", {"ScheduleExpression": "rate(6 hours)", "State": "DISABLED"}
        )
        template.has_resource_properties("AWS::Lambda::EventSourceMapping", {"BatchSize": 1})
        template.resource_count_is("AWS::ApiGatewayV2::Route", 4)
        template.all_resources_properties(
            "AWS::ApiGatewayV2::Route",
            {"AuthorizationType": "JWT", "AuthorizationScopes": ["openid"]},
        )
        template.has_resource_properties(
            "AWS::Cognito::UserPool", {"AdminCreateUserConfig": {"AllowAdminCreateUserOnly": True}}
        )
        template.all_resources_properties(
            "AWS::S3::Bucket",
            {
                "PublicAccessBlockConfiguration": {
                    "BlockPublicAcls": True,
                    "BlockPublicPolicy": True,
                    "IgnorePublicAcls": True,
                    "RestrictPublicBuckets": True,
                }
            },
        )
        template.has_resource_properties(
            "AWS::Lambda::Function",
            {
                "Handler": "rss_to_kindle.cloud.worker.worker",
                "Environment": {"Variables": Match.object_like({"DELIVERY": "preview"})},
            },
        )
        self.assertNotIn("ses:Send", str(template.to_json()))

    def test_google_provider_is_conditional_and_owner_checked(self):
        template = self.synth()
        doc = template.to_json()
        self.assertTrue(doc["Parameters"]["GoogleClientSecret"]["NoEcho"])
        self.assertTrue(doc["Parameters"]["GoogleOwner"]["NoEcho"])
        self.assertEqual(doc["Resources"]["Google"]["Condition"], "UseGoogle")
        template.has_resource_properties(
            "AWS::Cognito::UserPoolIdentityProvider",
            {
                "ProviderType": "Google",
                "AttributeMapping": {"email": "email", "email_verified": "email_verified"},
                "ProviderDetails": Match.object_like(
                    {"client_secret": {"Ref": "GoogleClientSecret"}}
                ),
            },
        )
        template.has_resource_properties(
            "AWS::Cognito::UserPoolClient",
            {
                "SupportedIdentityProviders": [
                    {"Fn::If": ["UseGoogle", {"Ref": "Google"}, "COGNITO"]}
                ],
                "AllowedOAuthFlows": ["code"],
            },
        )
        template.has_resource_properties(
            "AWS::Cognito::UserPool",
            {
                "LambdaConfig": Match.object_like(
                    {"PreSignUp": Match.any_value(), "PreTokenGeneration": Match.any_value()}
                )
            },
        )

    def test_live_opt_in(self):
        template = self.synth(schedule="yes", delivery="ses")
        template.has_resource_properties(
            "AWS::Scheduler::Schedule", {"ScheduleExpression": "rate(6 hours)", "State": "ENABLED"}
        )
        self.assertIn("ses:SendEmail", str(template.to_json()))

    def test_operations(self):
        from infra.operations import Operations

        directory = self.enterContext(tempfile.TemporaryDirectory())
        template = Template.from_stack(Operations(cdk.App(outdir=directory)))
        template.has_resource_properties(
            "AWS::Budgets::Budget",
            {
                "Budget": {
                    "BudgetLimit": {"Amount": 3, "Unit": "USD"},
                    "TimeUnit": "MONTHLY",
                    "FilterExpression": Match.absent(),
                    "CostFilters": Match.absent(),
                },
                "NotificationsWithSubscribers": Match.array_with(
                    [
                        Match.object_like({"Notification": Match.object_like({"Threshold": t})})
                        for t in (50, 75, 100)
                    ]
                ),
            },
        )
        template.has_resource_properties(
            "AWS::IAM::Role",
            {
                "RoleName": "RssToKindleDeployer",
                "AssumeRolePolicyDocument": {
                    "Statement": [
                        Match.object_like(
                            {
                                "Action": "sts:AssumeRole",
                                "Principal": {"AWS": {"Ref": "OperatorArn"}},
                            }
                        ),
                        Match.object_like(
                            {
                                "Action": "sts:AssumeRoleWithWebIdentity",
                                "Principal": {"Federated": {"Ref": "GitHub"}},
                                "Condition": {
                                    "StringEquals": {
                                        "token.actions.githubusercontent.com:ref": "refs/heads/main",
                                        "token.actions.githubusercontent.com:sub": {
                                            "Fn::Join": [
                                                "",
                                                [
                                                    "repo:",
                                                    {"Ref": "GitHubRepository"},
                                                    ":environment:aws",
                                                ],
                                            ]
                                        },
                                        "token.actions.githubusercontent.com:aud": "sts.amazonaws.com",
                                        "token.actions.githubusercontent.com:repository_id": {
                                            "Ref": "GitHubRepositoryId"
                                        },
                                    }
                                },
                            }
                        ),
                    ]
                },
            },
        )

        template.has_resource_properties(
            "AWS::Budgets::Budget",
            {
                "Budget": {
                    "BudgetLimit": {"Amount": 20, "Unit": "USD"},
                    "FilterExpression": Match.absent(),
                }
            },
        )
        template.has_resource_properties(
            "AWS::Events::Rule", {"ScheduleExpression": "rate(1 hour)"}
        )
        template.has_resource_properties("AWS::Lambda::Function", {"Handler": "pause.check"})
