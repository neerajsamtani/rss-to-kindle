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
        template.resource_count_is("AWS::Scheduler::Schedule", 2)
        template.all_resources_properties(
            "AWS::Scheduler::Schedule", {"ScheduleExpression": "rate(6 hours)", "State": "ENABLED"}
        )
        template.has_resource_properties("AWS::Lambda::EventSourceMapping", {"BatchSize": 1})
        template.has_resource_properties(
            "AWS::ApiGatewayV2::Api", {"CorsConfiguration": {"MaxAge": 3600}}
        )
        routes = [
            r["Properties"]
            for r in template.to_json()["Resources"].values()
            if r["Type"] == "AWS::ApiGatewayV2::Route"
        ]
        self.assertEqual(len(routes), 6)
        for route in routes:
            # Only the device routes, which check their own token, may skip Cognito.
            if route["RouteKey"] in ("GET /device/{proxy+}", "POST /device/{proxy+}"):
                self.assertEqual(route["AuthorizationType"], "NONE")
            else:
                self.assertEqual(route["AuthorizationType"], "JWT")
                self.assertEqual(route["AuthorizationScopes"], ["openid"])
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
                "Environment": {"Variables": Match.object_like({"DELIVERY": Match.absent()})},
            },
        )
        self.assertNotIn("ses:Send", str(template.to_json()))

    def test_devices_can_only_read_finished_guides(self):
        resources = self.synth().to_json()["Resources"]
        (policy,) = [
            r["Properties"]["PolicyDocument"]["Statement"]
            for key, r in resources.items()
            if r["Type"] == "AWS::IAM::Policy" and key.startswith("DeviceHandler")
        ]
        actions = set()
        for statement in policy:
            found = statement["Action"]
            actions.update([found] if isinstance(found, str) else found)
            if "s3:GetObject" in found:
                self.assertIn("/dictionaries/*/guide.mobi", str(statement["Resource"]))
        self.assertEqual(
            actions, {"dynamodb:GetItem", "dynamodb:Query", "dynamodb:UpdateItem", "s3:GetObject"}
        )

    def test_guides_outlive_the_book_retention(self):
        resources = self.synth().to_json()["Resources"]
        prefixes = [
            rule["Prefix"]
            for r in resources.values()
            if r["Type"] == "AWS::S3::Bucket"
            for rule in r["Properties"].get("LifecycleConfiguration", {}).get("Rules", [])
        ]
        self.assertCountEqual(prefixes, ["books/", "uploads/"])

    def test_alarm_email_is_optional_and_scoped_to_stack_alarms(self):
        doc = self.synth().to_json()
        resources = doc["Resources"]
        topic = doc["Outputs"]["AlarmTopicArn"]["Value"]
        self.assertTrue(doc["Parameters"]["AlarmEmail"]["NoEcho"])
        self.assertEqual(doc["Parameters"]["AlarmEmail"]["Default"], "")
        subscription = resources["AlarmEmailSubscription"]
        self.assertEqual(subscription["Condition"], "NotifyOperator")
        self.assertEqual(
            subscription["Properties"],
            {"TopicArn": topic, "Protocol": "email", "Endpoint": {"Ref": "AlarmEmail"}},
        )
        alarms = {
            key: item["Properties"]
            for key, item in resources.items()
            if item["Type"] == "AWS::CloudWatch::Alarm"
        }
        self.assertEqual(len(alarms), 7)
        for alarm in alarms.values():
            self.assertEqual(alarm["AlarmActions"], [topic])
            self.assertNotIn("OKActions", alarm)
        (policy,) = [
            r["Properties"]["PolicyDocument"]
            for r in resources.values()
            if r["Type"] == "AWS::SNS::TopicPolicy"
        ]
        (statement,) = policy["Statement"]
        self.assertEqual(statement["Action"], "sns:Publish")
        self.assertEqual(statement["Principal"], {"Service": "cloudwatch.amazonaws.com"})
        self.assertEqual(statement["Resource"], topic)
        self.assertEqual(
            statement["Condition"]["StringEquals"]["aws:SourceAccount"], {"Ref": "AWS::AccountId"}
        )
        self.assertCountEqual(
            statement["Condition"]["ArnEquals"]["aws:SourceArn"],
            [{"Fn::GetAtt": [key, "Arn"]} for key in alarms],
        )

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
                "SupportedIdentityProviders": [{"Ref": "Google"}],
                "ExplicitAuthFlows": ["ALLOW_REFRESH_TOKEN_AUTH"],
                "AllowedOAuthFlows": ["code"],
                "AccessTokenValidity": 60,
                "RefreshTokenValidity": 30 * 24 * 60,
                "TokenValidityUnits": {"AccessToken": "minutes", "RefreshToken": "minutes"},
                "EnableTokenRevocation": True,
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

    def test_custom_domain_is_optional_and_keeps_the_cloudfront_url(self):
        doc = self.synth().to_json()
        self.assertEqual(doc["Parameters"]["SiteDomain"]["Default"], "")
        self.assertEqual(doc["Parameters"]["SiteCertificateArn"]["Default"], "")
        (config,) = [
            r["Properties"]["DistributionConfig"]
            for r in doc["Resources"].values()
            if r["Type"] == "AWS::CloudFront::Distribution"
        ]
        self.assertEqual(
            config["Aliases"],
            {"Fn::If": ["UseSiteDomain", [{"Ref": "SiteDomain"}], {"Ref": "AWS::NoValue"}]},
        )
        certificate = config["ViewerCertificate"]["Fn::If"]
        self.assertEqual(certificate[0], "UseSiteDomain")
        self.assertEqual(
            certificate[1],
            {
                "AcmCertificateArn": {"Ref": "SiteCertificateArn"},
                "SslSupportMethod": "sni-only",
                "MinimumProtocolVersion": "TLSv1.2_2021",
            },
        )
        self.assertEqual(certificate[2], {"Ref": "AWS::NoValue"})

        (client,) = [
            r["Properties"]
            for r in doc["Resources"].values()
            if r["Type"] == "AWS::Cognito::UserPoolClient"
        ]
        (api,) = [
            r["Properties"]
            for r in doc["Resources"].values()
            if r["Type"] == "AWS::ApiGatewayV2::Api"
        ]
        for urls in (
            client["CallbackURLs"],
            client["LogoutURLs"],
            api["CorsConfiguration"]["AllowOrigins"],
        ):
            condition, with_domain, without = urls["Fn::If"]
            self.assertEqual(condition, "UseSiteDomain")
            self.assertEqual(len(with_domain), 2)
            self.assertEqual(with_domain[1], without[0])
            self.assertIn({"Ref": "SiteDomain"}, with_domain[0]["Fn::Join"][1])
            self.assertEqual(len(without), 1)

    def test_operations(self):
        from infra.operations import Operations

        directory = self.enterContext(tempfile.TemporaryDirectory())
        template = Template.from_stack(Operations(cdk.App(outdir=directory)))
        template.resource_count_is("AWS::Budgets::Budget", 0)
        template.resource_count_is("AWS::Lambda::Function", 0)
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
