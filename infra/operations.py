"""Account-level resources kept separate from application deployments."""

import aws_cdk as cdk
from aws_cdk import aws_iam as iam


class Operations(cdk.Stack):
    def __init__(self, app, **kwargs):
        super().__init__(app, "RssToKindleOperations", **kwargs)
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
        cdk.CfnOutput(self, "DeployRoleArn", value=role.role_arn)


if __name__ == "__main__":
    app = cdk.App()
    operations = Operations(app)
    app.synth()
