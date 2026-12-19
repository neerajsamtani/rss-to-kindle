# Deploy RSS to Kindle with AWS CDK

CloudFront serves the public sign-in page. Cognito authenticates invited Google accounts.
Each reader has a private library, feeds, upload paths, settings and delivery credentials.
The administrator can manage invitations. AWS operators with infrastructure permissions
can still access the underlying data. Keep the existing Tailscale deployment if you need a network-private endpoint.

## First deployment

Use Python 3.12, uv, Node 22 with npm, and AWS CLI v2. From the repository root, select a named
AWS profile with a configured region and permission to bootstrap and deploy CDK. Prefer a
non-root IAM role. For example, with a console sign-in profile for an AWS project:

```sh
export AWS_PROFILE=kindle
export AWS_DEFAULT_REGION=us-east-2
aws login --profile "$AWS_PROFILE"
aws sts get-caller-identity
./kindle-aws deploy --delivery smtp --schedule
```

Replace `us-east-2` with your project's Region. For an IAM Identity Center profile, use
`aws sso login --profile "$AWS_PROFILE"` instead of `aws login`.
The helper bootstraps the region if needed, runs the pinned CDK CLI via npx, and prints
the CloudFront URL. Review the IAM changes at the CDK prompt. Bootstrap creates shared
deployment resources including an execution role with the default CDK administrator policy.
The Lambda ZIP uses Linux x86-64 dependencies built from the lockfile. Docker is optional.

### Sign in with Google

1. Run `./kindle-aws google you@example.com` with the operator AWS profile. The command prints the callback URI before asking for credentials.
2. In [Google Auth Platform](https://console.cloud.google.com/auth/clients/create), configure the app name and audience. For an external app in testing, add the owner as a test user.
3. Create a **Web application** client. Add the exact callback URI printed by the command under **Authorized redirect URIs**. This URL ends in `/oauth2/idpresponse`.
4. Enter the client ID and secret at the prompts. Use the primary email Google reports for the owner. The command updates the existing stack using masked CloudFormation parameters for the owner and secret. Keep these values out of Git and restrict administrative access to Cognito and Lambda.
5. Open the CloudFront URL and choose **Continue with Google**. Cognito redirects directly to Google. A Lambda checks the verified email before registration and token issuance. The configured owner administers invitations. Only the owner and invited Google accounts can sign in. Previously issued access tokens may remain valid until expiry.

The app uses authorization code flow with PKCE and holds its access token in session storage.
Repeat the command to rotate the Google client credentials. Normal CDK deployments reuse
the existing stack parameters. No Google credentials are needed in GitHub Actions.

### Invite readers

In **Settings → Invite readers**, enter a primary Google address and select **Add reader**.
Use **Copy app link** to share the URL yourself. No invitation email is sent. If Google
restricts your OAuth audience, also add the reader in Google Auth Platform's test users.
The first Google sign-in creates a Cognito profile. The app supports 50 active invitations.
Removing an address blocks sign-in, API access, queued deliveries and future feed checks.
In-flight sends may finish. Existing signed links work until expiration. Revocation retains
the reader’s data and credentials. Reinviting the same account restores access.

The Cognito subject identifies each reader. The API ignores client-supplied identity,
and the queue worker derives the reader from the stored job. Jobs without an owner and
legacy global configuration are never assigned to a reader automatically. When upgrading,
sign in again to initialize membership. Previously shared entries remain outside the new
libraries. Use the import command below to bring in a local history for a specific person.

### Password sign-in without Google

If Google has not been configured, send the owner a Cognito invitation and use the
temporary password to choose a new one. Skip this step when using Google.

```sh
./kindle-aws invite you@example.com
```

The console's CloudFormation **RssToKindle → Outputs** tab lists the site URL, API,
user pool, table names and current mode. The command above enables SMTP and the six-hour scheduler at the
stack level. Readers start with both options off. Omitting the flags deploys download-only
mode with scheduling disabled. Manual feed checks work in either mode.

## Test before enabling mail

```sh
./kindle-aws smoke
```

The smoke test creates a temporary, download-only test profile. It checks CloudFront configuration and rejection of
anonymous API requests. It uses IAM to invoke the API Lambda directly with a synthetic reader
event, uploads a generated PDF through a signed form, waits for the queue worker and checks the
downloaded EPUB ZIP. Its sample remains isolated from real readers. Test interactive Cognito sign-in separately.
Never put presigned URLs, private feed URLs or tokens in logs or support tickets.

For local verification without AWS credentials:

```sh
uv run --frozen --group aws python -m unittest discover -s tests -q
uv run --frozen --group aws python -m unittest discover -s infra/tests -q
node --check infra/site/library.js
npx --yes aws-cdk@2.1151.0 synth --quiet
```

## Configure delivery and feeds in the app

1. In **Settings**, enter the Send to Kindle address. Approve your sender address in
   Amazon's personal document settings. Choose your outgoing mail provider and enter
   the sender address and a provider-issued app password. SMTP uses STARTTLS on port
   587. Gmail, Yahoo, iCloud and Fastmail are supported.
2. Enable **Send new books to my Kindle** and save. Leave this off to download only.
   Changing the sender or server clears the previous password. Blank secret fields
   keep saved values unless you use the removal checkboxes.
3. Add subscriptions in **Feeds**. Enable six-hour monitoring in **Settings** if desired.
   The lookback is 1–30 days. Manual checks use the same lookback. Undated posts are
   included. A first delivery can send multiple books.
4. Optional Substack access accepts a session cookie value and a JSON object mapping
   custom publication domains to connect cookie values. New values replace saved values.
   Keep total credentials under 4 KiB. Renew expired cookies in Settings.

Only the API and worker need Parameter Store access to the per-reader SecureStrings.
The settings API returns presence indicators and publication domains, never secret values.
Parameter Store keeps version history. Clearing a field stops the app using that credential.
Revoke credentials at the provider when retiring them.

Send a single article to test. **Sent** means the mail server accepted it.
Check the device before retrying an **uncertain** result. Changing settings while work
is queued can require resubmission. Manual retries can use the existing EPUB.

For an optional operator import, run `./kindle-aws configure COGNITO_SUB --smtp` using
a local ignored `.env` after deploying SMTP. SES remains an operator-managed alternative
requiring SES identities, a deployment with `--delivery ses` and the import without
`--smtp`. The web app cannot select arbitrary SES identities.

## Migrate and schedule feeds

Disable the GitHub Actions **Fetch & Send Articles** workflow and stop any existing poller
before enabling live checks. Wait for active jobs to finish. Export the latest
`~/.rss-to-kindle/sent.json` from the correct runner or cache and take a consistent backup
of the web SQLite database. The CLI on your laptop may have a different history.
Each migration flag is optional and reruns skip existing records.

```sh
./kindle-aws migrate COGNITO_SUB \
  --sent /path/to/sent.json --sqlite /path/to/jobs.sqlite3 --feeds-from .env
./kindle-aws deploy --delivery smtp --schedule
```

Alternatively, manage feeds in the web app. **Check now** and scheduled checks include
the configured lookback and undated entries. A first live poll without imported history may
send many books. Preview jobs never suppress live RSS delivery. Imported jobs never run.
The job table also holds the per-URL RSS deduplication records. Failed jobs can be
resubmitted manually. Changing modes with queued jobs marks mismatched jobs failed.

**Specify the desired delivery and schedule on every deployment.** Omitting both returns
to preview with scheduled polling off. An optional GitHub Actions workflow supports manual
deployments from main after local bootstrap. Configure the protected `aws` environment
with `AWS_REGION` and `AWS_DEPLOY_ROLE_ARN` variables and an OIDC role restricted to this
repository and environment. CI does not read mail secrets.

## Operations and teardown

- Jobs enter DynamoDB before SQS. A five-minute recovery task republishes pending jobs.
  One worker invocation handles one book, with up to two concurrent invocations. The
  Lambda has 3,008 MiB RAM, 2 GiB temporary space and a ten-minute timeout. SQS visibility
  is one hour. Transient failures have up to three receives before dead-lettering.
- Check the CloudWatch alarms for errors and dead letters. They have no notification
  subscriptions by default. Logs are retained for two weeks. Inspect the job state and
  confirm delivery before manually retrying anything from the dead-letter queue.
- S3 objects are private. Signed links last five minutes. Uploaded PDFs are limited to
  50 MiB and expire after one day. EPUBs expire after 30 days. S3 expiration is asynchronous.
  Job history, including URLs, persists in DynamoDB with point-in-time recovery.
- This creates billable resources. Check AWS Billing for actual usage. To remove the
  running app, use `npx --yes aws-cdk@2.1151.0 destroy RssToKindle`. This deletes the
  Cognito pool and static site. The two DynamoDB tables, private book bucket, optional
  per-reader SSM parameters and shared CDK bootstrap resources remain. Review them separately before
  deleting any data. A new deployment creates fresh tables and a new bucket.

## Optional deployment role, alerts and Lambda pause

The separate `RssToKindleOperations` stack provisions an operator role, two monthly
budgets and an hourly Lambda check. Deploy it after the application with an administrator
in the same account and region. Repeat when the app's physical function names or queue
mapping change. This setup expects no existing GitHub OIDC provider and an authenticated GitHub CLI.
Only select a repository whose main branch you trust with deployment access. Use the project's own region and profile. Cognito pools, roles and CDK bootstrap
resources do not transfer between accounts. Pass the email that should receive alerts.

The deployment role trusts the principal you are signed in as: in an AWS project, the
project's managed access role; in a standalone account, your IAM user. Pass
`--operator <IAM user name>` to trust a different IAM user. Root sessions are refused. The
default CDK bootstrap execution role has administrator access through CloudFormation, so
only trust a principal already authorized to administer this account.

```sh
./kindle-aws operations --email you@example.com --github-repo YOUR_OWNER/YOUR_REPO
```

The $3 budget tracks unblended cost across the entire AWS project, including other services.
AWS sends email when reported actual cost exceeds 50%, 75% and 100%. Billing data can lag.
At $3 or more of reported project spend, the hourly check disables SQS consumption
and sets reserved concurrency to zero for the API, poller, recovery and worker Lambdas.
In-flight work may finish. The static site, queues, storage and monitoring still incur
costs. Messages can expire while paused. After the budget resets, an operator can run
`./kindle-aws resume` to restore unreserved concurrency and re-enable the mapping.
There is no automatic restart.

The separate $20 account-wide budget sends alerts at 75% and 100%. It does not stop
resources. Neither budget guarantees a hard cap. [AWS project spend limits](https://docs.aws.amazon.com/accounts/latest/reference/create-spend-limit.html)
require a qualifying paid project and a minimum of at least $20. On a paid project, set one
in AWS Settings, under Billing, as the hard stop; the budgets above remain early warnings.

For subsequent local deployments, set up a named role profile once. Source sessions
are temporary. Avoid using root or copying keys into the project.

```sh
role=$(aws cloudformation describe-stacks --stack-name RssToKindleOperations \
  --query "Stacks[0].Outputs[?OutputKey=='DeployRoleArn'].OutputValue" --output text)
aws configure set role_arn "$role" --profile kindle-deploy
aws configure set source_profile kindle --profile kindle-deploy
aws configure set region us-east-2 --profile kindle-deploy
```

For each session, sign in as the trusted operator.

```sh
aws login --profile kindle
aws sts get-caller-identity --profile kindle-deploy
AWS_PROFILE=kindle-deploy ./kindle-aws deploy --delivery smtp --schedule
```

The deployment role can assume the regional CDK deployment, asset publishing and lookup
roles, describe the app and bootstrap stacks, and read the encrypted delivery configuration
for preflight checks. Use the operator profile for the separate Cognito invitation, smoke test,
configuration, resume and migration commands. The same role trusts the GitHub Actions
`Deploy AWS library` workflow in the selected repository, on main in the `aws` environment.
Restrict that environment to main and set its two variables for the target account.
The workflow must be published before GitHub can run it. Destroying the application stack
leaves the operations stack in place. To remove it, run
`npx --yes aws-cdk@2.1151.0 --app 'uv run --frozen --group aws python -m infra.operations' destroy RssToKindleOperations`.
Check for other consumers of the GitHub OIDC provider before deletion.
