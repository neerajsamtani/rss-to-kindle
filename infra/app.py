"""CDK stack for private, per-reader libraries."""

import os
from pathlib import Path

import aws_cdk as cdk
from aws_cdk import aws_apigatewayv2 as gateway
from aws_cdk import aws_apigatewayv2_authorizers as auth
from aws_cdk import aws_apigatewayv2_integrations as integrations
from aws_cdk import aws_cloudfront as cloudfront
from aws_cdk import aws_cloudfront_origins as origins
from aws_cdk import aws_cloudwatch as cw
from aws_cdk import aws_cognito as cognito
from aws_cdk import aws_dynamodb as db
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as fn
from aws_cdk import aws_lambda_event_sources as sources
from aws_cdk import aws_logs as logs
from aws_cdk import aws_s3 as s3
from aws_cdk import aws_s3_deployment as deploy
from aws_cdk import aws_scheduler as scheduler
from aws_cdk import aws_scheduler_targets as targets
from aws_cdk import aws_sns as sns
from aws_cdk import aws_sqs as sqs

from .package import bundle

D = cdk.Duration


class KindleStack(cdk.Stack):
    def __init__(self, app, code_path: Path, **kwargs):
        super().__init__(app, "RssToKindle", **kwargs)
        site = s3.Bucket(
            self,
            "Website",
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            enforce_ssl=True,
            auto_delete_objects=True,
            removal_policy=cdk.RemovalPolicy.DESTROY,
        )
        distribution = cloudfront.Distribution(
            self,
            "CloudFront",
            default_root_object="index.html",
            default_behavior=cloudfront.BehaviorOptions(
                origin=origins.S3BucketOrigin.with_origin_access_control(site),
                viewer_protocol_policy=cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
                response_headers_policy=cloudfront.ResponseHeadersPolicy.SECURITY_HEADERS,
                cache_policy=cloudfront.CachePolicy.CACHING_DISABLED,
            ),
        )
        cloudfront_url = "https://" + distribution.distribution_domain_name

        # Optional custom hostname. The certificate lives in us-east-1 (a CloudFront requirement)
        # and is requested by `kindle-aws domain`, so deployments stay in one Region and the
        # hostname stays out of the repository.
        site_domain = cdk.CfnParameter(self, "SiteDomain", default="").value_as_string
        site_cert = cdk.CfnParameter(self, "SiteCertificateArn", default="").value_as_string
        custom = cdk.CfnCondition(
            self,
            "UseSiteDomain",
            expression=cdk.Fn.condition_and(
                cdk.Fn.condition_not(cdk.Fn.condition_equals(site_domain, "")),
                cdk.Fn.condition_not(cdk.Fn.condition_equals(site_cert, "")),
            ),
        )
        cfn_distribution = distribution.node.default_child
        cfn_distribution.add_property_override(
            "DistributionConfig.Aliases",
            cdk.Fn.condition_if(custom.logical_id, [site_domain], cdk.Aws.NO_VALUE),
        )
        cfn_distribution.add_property_override(
            "DistributionConfig.ViewerCertificate",
            cdk.Fn.condition_if(
                custom.logical_id,
                {
                    "AcmCertificateArn": site_cert,
                    "SslSupportMethod": "sni-only",
                    "MinimumProtocolVersion": "TLSv1.2_2021",
                },
                cdk.Aws.NO_VALUE,
            ),
        )
        custom_url = "https://" + site_domain
        origin = cdk.Fn.condition_if(custom.logical_id, custom_url, cloudfront_url).to_string()
        # The CloudFront URL keeps working alongside the custom hostname.
        allowed = cdk.Token.as_list(
            cdk.Fn.condition_if(custom.logical_id, [custom_url, cloudfront_url], [cloudfront_url])
        )
        redirects = cdk.Token.as_list(
            cdk.Fn.condition_if(
                custom.logical_id, [custom_url + "/", cloudfront_url + "/"], [cloudfront_url + "/"]
            )
        )

        google_id = cdk.CfnParameter(self, "GoogleClientId", default="").value_as_string
        secret = cdk.CfnParameter(self, "GoogleClientSecret", default="", no_echo=True)
        owner = cdk.CfnParameter(self, "GoogleOwner", default="", no_echo=True)
        google = cdk.CfnCondition(
            self,
            "UseGoogle",
            expression=cdk.Fn.condition_not(cdk.Fn.condition_equals(google_id, "")),
        )
        access = cdk.Fn.condition_if(google.logical_id, "invited", "setup").to_string()
        identity = fn.Function(
            self,
            "OwnerCheck",
            code=fn.Code.from_asset("infra/identity", exclude=["__pycache__", "*.pyc"]),
            runtime=fn.Runtime.PYTHON_3_12,
            handler="owner.authorize",
            environment={"GOOGLE_OWNER": owner.value_as_string, "ACCESS": access},
            log_group=logs.LogGroup(
                self,
                "IdentityLogs",
                retention=logs.RetentionDays.TWO_WEEKS,
                removal_policy=cdk.RemovalPolicy.DESTROY,
            ),
        )
        pool = cognito.UserPool(
            self,
            "Owner",
            self_sign_up_enabled=False,
            lambda_triggers=cognito.UserPoolTriggers(
                pre_sign_up=identity, pre_token_generation=identity
            ),
            sign_in_aliases=cognito.SignInAliases(email=True),
            account_recovery=cognito.AccountRecovery.NONE,
            removal_policy=cdk.RemovalPolicy.DESTROY,
        )
        domain = pool.add_domain(
            "SignIn",
            cognito_domain=cognito.CognitoDomainOptions(
                domain_prefix=f"rss-kindle-{self.account}-{self.region}"
            ),
        )
        provider = cognito.CfnUserPoolIdentityProvider(
            self,
            "Google",
            user_pool_id=pool.user_pool_id,
            provider_name="Google",
            provider_type="Google",
            provider_details={
                "client_id": google_id,
                "client_secret": secret.value_as_string,
                "authorize_scopes": "openid email profile",
            },
            attribute_mapping={"email": "email", "email_verified": "email_verified"},
        )
        provider.cfn_options.condition = google
        client = pool.add_client(
            "Web",
            generate_secret=False,
            prevent_user_existence_errors=True,
            # The browser renews its hourly access token until the refresh token expires.
            access_token_validity=D.hours(1),
            refresh_token_validity=D.days(30),
            enable_token_revocation=True,
            o_auth=cognito.OAuthSettings(
                flows=cognito.OAuthFlows(authorization_code_grant=True),
                scopes=[cognito.OAuthScope.OPENID],
                callback_urls=redirects,
                logout_urls=redirects,
            ),
        )

        # A first deployment exposes the callback URL, but no login until Google is set up.
        client.node.default_child.cfn_options.condition = google
        client.node.default_child.supported_identity_providers = [provider.ref]
        client.node.default_child.explicit_auth_flows = ["ALLOW_REFRESH_TOKEN_AUTH"]
        client_id = cdk.Fn.condition_if(
            google.logical_id, client.user_pool_client_id, "setup"
        ).to_string()
        audience = cognito.UserPoolClient.from_user_pool_client_id(self, "Audience", client_id)
        cdk.CfnOutput(self, "GoogleCallback", value=domain.base_url() + "/oauth2/idpresponse")

        books = s3.Bucket(
            self,
            "Books",
            removal_policy=cdk.RemovalPolicy.RETAIN_ON_UPDATE_OR_DELETE,
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            enforce_ssl=True,
            encryption=s3.BucketEncryption.S3_MANAGED,
            lifecycle_rules=[
                s3.LifecycleRule(prefix="books/", expiration=D.days(30)),
                s3.LifecycleRule(prefix="uploads/", expiration=D.days(1)),
            ],
            cors=[
                s3.CorsRule(
                    allowed_origins=allowed,
                    allowed_methods=[s3.HttpMethods.POST],
                    allowed_headers=["*"],
                )
            ],
        )

        def table(name):
            return db.Table(
                self,
                name,
                removal_policy=cdk.RemovalPolicy.RETAIN_ON_UPDATE_OR_DELETE,
                billing_mode=db.BillingMode.PAY_PER_REQUEST,
                partition_key=db.Attribute(name="id", type=db.AttributeType.STRING),
                point_in_time_recovery_specification=db.PointInTimeRecoverySpecification(
                    point_in_time_recovery_enabled=True
                ),
            )

        jobs, feeds, guides = table("Jobs"), table("Feeds"), table("Guides")
        guides.add_global_secondary_index(
            index_name="byOwner",
            partition_key=db.Attribute(name="owner", type=db.AttributeType.STRING),
            sort_key=db.Attribute(name="created", type=db.AttributeType.STRING),
        )
        identity.add_environment("JOBS", jobs.table_name)
        identity.add_to_role_policy(
            iam.PolicyStatement(
                actions=["dynamodb:GetItem", "dynamodb:PutItem"],
                resources=[jobs.table_arn],
                conditions={
                    "ForAllValues:StringLike": {"dynamodb:LeadingKeys": ["invitations", "member#*"]}
                },
            )
        )
        feeds.add_global_secondary_index(
            index_name="byOwner",
            partition_key=db.Attribute(name="owner", type=db.AttributeType.STRING),
        )
        jobs.add_global_secondary_index(
            index_name="history",
            partition_key=db.Attribute(name="history", type=db.AttributeType.STRING),
            sort_key=db.Attribute(name="created", type=db.AttributeType.STRING),
        )
        jobs.add_global_secondary_index(
            index_name="pending",
            partition_key=db.Attribute(name="pending", type=db.AttributeType.STRING),
            projection_type=db.ProjectionType.KEYS_ONLY,
        )
        dlq = sqs.Queue(self, "DeadLetters", retention_period=D.days(14), enforce_ssl=True)
        queue = sqs.Queue(
            self,
            "Queue",
            visibility_timeout=D.minutes(60),
            enforce_ssl=True,
            dead_letter_queue=sqs.DeadLetterQueue(queue=dlq, max_receive_count=3),
        )
        # Separate from the delivery queue: reading a novel takes minutes, and an article shouldn't
        # wait for it. The timeout outlasts the 15 minute worker so work is never done twice.
        guide_queue = sqs.Queue(
            self,
            "GuideQueue",
            visibility_timeout=D.minutes(20),
            enforce_ssl=True,
            dead_letter_queue=sqs.DeadLetterQueue(queue=dlq, max_receive_count=3),
        )
        param = "/rss-to-kindle/config"
        code = fn.Code.from_asset(str(code_path))

        def function(name, handler, seconds, memory, **env):
            group = logs.LogGroup(
                self,
                name + "Logs",
                retention=logs.RetentionDays.TWO_WEEKS,
                removal_policy=cdk.RemovalPolicy.DESTROY,
            )
            func = fn.Function(
                self,
                name,
                code=code,
                handler="rss_to_kindle.cloud." + handler,
                runtime=fn.Runtime.PYTHON_3_12,
                architecture=fn.Architecture.X86_64,
                timeout=D.seconds(seconds),
                memory_size=memory,
                log_group=group,
                ephemeral_storage_size=cdk.Size.gibibytes(2) if name == "Worker" else None,
                environment={
                    "JOBS": jobs.table_name,
                    "ACCESS": access,
                    **env,
                },
            )
            jobs.grant_read_write_data(func)
            return func

        worker = function(
            "Worker", "worker.worker", 600, 3008, BUCKET=books.bucket_name, CONFIG=param
        )
        worker.add_event_source(sources.SqsEventSource(queue, batch_size=1, max_concurrency=2))
        books.grant_read(worker)
        books.grant_put(worker, "books/*")
        read_secrets = iam.PolicyStatement(
            actions=["ssm:GetParameter"],
            resources=[self.format_arn(service="ssm", resource="parameter" + param + "/users/*")],
        )
        worker.add_to_role_policy(read_secrets)
        guide_worker = function(
            "GuideWorker",
            "guide_worker.worker",
            900,
            1024,
            BUCKET=books.bucket_name,
            CONFIG=param,
            GUIDES=guides.table_name,
            GUIDE_QUEUE=guide_queue.queue_url,
            KINDLING_CLI="/var/task/bin/kindling-cli",
        )
        guide_worker.add_event_source(
            sources.SqsEventSource(guide_queue, batch_size=1, max_concurrency=2)
        )
        guide_worker.add_to_role_policy(read_secrets)
        guides.grant(guide_worker, "dynamodb:GetItem", "dynamodb:UpdateItem")
        # Continues books that need more than one invocation.
        guide_queue.grant_send_messages(guide_worker)
        books.grant_read(guide_worker, "dictionaries/*")
        books.grant_read(guide_worker, "uploads/*")
        books.grant_put(guide_worker, "dictionaries/*")
        books.grant_delete(guide_worker, "dictionaries/*")
        poller = function(
            "Poller", "poller.poll", 600, 512, FEEDS_TABLE=feeds.table_name, QUEUE=queue.queue_url
        )
        recovery = function("Recovery", "store.recover", 120, 256, QUEUE=queue.queue_url)
        api_fn = function(
            "ApiHandler",
            "api.api",
            25,
            512,
            FEEDS_TABLE=feeds.table_name,
            QUEUE=queue.queue_url,
            BUCKET=books.bucket_name,
            POLLER=poller.function_name,
            CONFIG=param,
            GUIDES=guides.table_name,
            GUIDE_QUEUE=guide_queue.queue_url,
        )
        guides.grant_read_write_data(api_fn)
        guide_queue.grant_send_messages(api_fn)
        books.grant_read(api_fn, "uploads/*")
        books.grant_read(api_fn, "dictionaries/*")
        books.grant_delete(api_fn, "dictionaries/*")
        api_fn.add_to_role_policy(
            iam.PolicyStatement(
                actions=["ssm:GetParameter", "ssm:PutParameter"],
                resources=[
                    self.format_arn(service="ssm", resource="parameter" + param + "/users/*")
                ],
            )
        )
        for func in (api_fn, poller, recovery):
            queue.grant_send_messages(func)
        for func in (api_fn, poller):
            feeds.grant_read_write_data(func)
        books.grant_read(api_fn, "books/*")
        books.grant_put(api_fn, "uploads/*")
        poller.grant_invoke(api_fn)
        scheduler.Schedule(
            self,
            "PollFeeds",
            schedule=scheduler.ScheduleExpression.rate(D.hours(6)),
            target=targets.LambdaInvoke(poller),
            enabled=True,
        )
        scheduler.Schedule(
            self,
            "RecoverJobs",
            schedule=scheduler.ScheduleExpression.rate(D.hours(6)),
            target=targets.LambdaInvoke(recovery),
        )

        api = gateway.HttpApi(
            self,
            "Api",
            cors_preflight=gateway.CorsPreflightOptions(
                allow_origins=allowed,
                allow_headers=["Authorization", "Content-Type"],
                max_age=D.hours(1),
                allow_methods=[
                    gateway.CorsHttpMethod.GET,
                    gateway.CorsHttpMethod.POST,
                    gateway.CorsHttpMethod.PATCH,
                    gateway.CorsHttpMethod.DELETE,
                ],
            ),
            default_authorizer=auth.HttpUserPoolAuthorizer(
                "Access", pool, user_pool_clients=[audience]
            ),
            default_authorization_scopes=["openid"],
        )
        api.add_routes(
            path="/{proxy+}",
            # Let API Gateway answer OPTIONS without requiring a bearer token.
            methods=[
                gateway.HttpMethod.GET,
                gateway.HttpMethod.POST,
                gateway.HttpMethod.PATCH,
                gateway.HttpMethod.DELETE,
            ],
            integration=integrations.HttpLambdaIntegration("Handler", api_fn),
        )
        # A Kindle can't use Google sign-in. It has its own function, which checks a revocable
        # device token and can only read finished guides.
        device_fn = fn.Function(
            self,
            "DeviceHandler",
            code=code,
            handler="rss_to_kindle.cloud.devices.handler",
            runtime=fn.Runtime.PYTHON_3_12,
            architecture=fn.Architecture.X86_64,
            timeout=D.seconds(25),
            memory_size=512,
            log_group=logs.LogGroup(
                self,
                "DeviceHandlerLogs",
                retention=logs.RetentionDays.TWO_WEEKS,
                removal_policy=cdk.RemovalPolicy.DESTROY,
            ),
            environment={
                "JOBS": jobs.table_name,
                "GUIDES": guides.table_name,
                "BUCKET": books.bucket_name,
                "ACCESS": access,
                "API": api.api_endpoint,
            },
        )
        device_fn.add_to_role_policy(
            iam.PolicyStatement(
                actions=["dynamodb:GetItem"],
                resources=[jobs.table_arn],
                conditions={
                    "ForAllValues:StringLike": {"dynamodb:LeadingKeys": ["invitations", "member#*"]}
                },
            )
        )
        guides.grant(device_fn, "dynamodb:GetItem", "dynamodb:Query", "dynamodb:UpdateItem")
        device_fn.add_to_role_policy(
            iam.PolicyStatement(
                actions=["s3:GetObject"],
                resources=[books.arn_for_objects("dictionaries/*/guide.mobi")],
            )
        )
        api.add_routes(
            path="/device/{proxy+}",
            methods=[gateway.HttpMethod.GET, gateway.HttpMethod.POST],
            integration=integrations.HttpLambdaIntegration("Devices", device_fn),
            authorizer=gateway.HttpNoneAuthorizer(),
            authorization_scopes=[],
        )
        api.default_stage.node.default_child.default_route_settings = (
            gateway.CfnStage.RouteSettingsProperty(
                throttling_burst_limit=20, throttling_rate_limit=5
            )
        )
        deploy.BucketDeployment(
            self,
            "Publish",
            destination_bucket=site,
            sources=[
                deploy.Source.asset("infra/site"),
                deploy.Source.asset("rss_to_kindle/web_static", exclude=["app.js"]),
                deploy.Source.json_data(
                    "config.json",
                    {
                        "api": api.api_endpoint,
                        "client": client_id,
                        "login": domain.base_url(),
                        "provider": cdk.Fn.condition_if(
                            google.logical_id, "Google", "setup"
                        ).to_string(),
                    },
                ),
            ],
        )
        alarm_email = cdk.CfnParameter(
            self,
            "AlarmEmail",
            type="String",
            default="",
            no_echo=True,
            description="Optional operator email for CloudWatch alarm notifications.",
        )
        notify = cdk.CfnCondition(
            self,
            "NotifyOperator",
            expression=cdk.Fn.condition_not(
                cdk.Fn.condition_equals(alarm_email.value_as_string, "")
            ),
        )
        alerts = sns.Topic(self, "AlarmTopic", display_name="RSS to Kindle alarms")
        subscription = sns.CfnSubscription(
            self,
            "AlarmEmailSubscription",
            protocol="email",
            endpoint=alarm_email.value_as_string,
            topic_arn=alerts.topic_arn,
        )
        subscription.cfn_options.condition = notify
        alarm_arns = []
        for name, metric in [
            (
                "DeadLetterAlarm",
                dlq.metric_approximate_number_of_messages_visible(statistic="Maximum"),
            ),
            ("WorkerAlarm", worker.metric_errors()),
            ("PollAlarm", poller.metric_errors()),
            ("RecoveryAlarm", recovery.metric_errors()),
            ("ApiAlarm", api_fn.metric_errors()),
            ("GuideAlarm", guide_worker.metric_errors()),
            ("DeviceAlarm", device_fn.metric_errors()),
        ]:
            alarm = cw.Alarm(
                self,
                name,
                metric=metric,
                threshold=1,
                evaluation_periods=1,
                comparison_operator=cw.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
                treat_missing_data=cw.TreatMissingData.NOT_BREACHING,
            )
            alarm.node.default_child.alarm_actions = [alerts.topic_arn]
            alarm_arns.append(alarm.alarm_arn)
        alerts.add_to_resource_policy(
            iam.PolicyStatement(
                principals=[iam.ServicePrincipal("cloudwatch.amazonaws.com")],
                actions=["sns:Publish"],
                resources=[alerts.topic_arn],
                conditions={
                    "StringEquals": {"aws:SourceAccount": self.account},
                    "ArnEquals": {"aws:SourceArn": alarm_arns},
                },
            )
        )
        for key, value in dict(
            AlarmTopicArn=alerts.topic_arn,
            SiteUrl=origin,
            CloudFrontDomain=distribution.distribution_domain_name,
            ApiUrl=api.api_endpoint,
            UserPool=pool.user_pool_id,
            JobsTable=jobs.table_name,
            FeedsTable=feeds.table_name,
            ApiFunction=api_fn.function_name,
            BooksBucket=books.bucket_name,
            ConfigPath=param,
            AccessMode=access,
        ).items():
            cdk.CfnOutput(self, key, value=value)


if __name__ == "__main__":
    app = cdk.App()
    KindleStack(
        app,
        bundle(),
        env=cdk.Environment(
            account=os.getenv("CDK_DEFAULT_ACCOUNT"), region=os.getenv("CDK_DEFAULT_REGION")
        ),
    )
    app.synth()
