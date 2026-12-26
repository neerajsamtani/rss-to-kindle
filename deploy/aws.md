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
./kindle-aws deploy
```

Replace `us-east-2` with your project's Region. For an IAM Identity Center profile, use
`aws sso login --profile "$AWS_PROFILE"` instead of `aws login`.
The helper bootstraps the region if needed, runs the pinned CDK CLI via npx, and prints
the CloudFront URL. Review the IAM changes at the CDK prompt. Bootstrap creates shared
deployment resources including an execution role with the default CDK administrator policy.
The Lambda ZIP uses Linux x86-64 dependencies built from the lockfile. Docker must
be running for the first build, which compiles the dictionary compiler for Lambda. Later builds
reuse it from `.aws-build/`.

### Sign in with Google

1. Run `./kindle-aws google you@example.com` with the operator AWS profile. The command prints the callback URI before asking for credentials.
2. In [Google Auth Platform](https://console.cloud.google.com/auth/clients/create), configure the app name and audience. For an external app in testing, add the owner as a test user.
3. Create a **Web application** client. Add the exact callback URI printed by the command under **Authorized redirect URIs**. This URL ends in `/oauth2/idpresponse`.
4. Enter the client ID and secret at the prompts. Use the primary email Google reports for the owner. The command updates the existing stack using masked CloudFormation parameters for the owner and secret. Keep these values out of Git and restrict administrative access to Cognito and Lambda.
5. Open the CloudFront URL and choose **Continue with Google**. Cognito redirects directly to Google. A Lambda checks the verified email before registration and token issuance. The configured owner administers invitations. Only the owner and invited Google accounts can sign in. Previously issued access tokens may remain valid until expiry.

The app uses authorization code flow with PKCE and keeps its tokens in local storage, so a browser
stays signed in for 30 days. It renews the one-hour access token with a refresh token, and each
renewal checks the invitation again. **Sign out** revokes the refresh token. Safari may delete the
tokens sooner after seven days of browser use without a visit.
Repeat the command to rotate the Google client credentials. Normal CDK deployments reuse
the existing stack parameters. No Google credentials are needed in GitHub Actions.

### Use your own domain

The library is served from its CloudFront URL by default. To use a subdomain whose DNS you
manage with another registrar, such as `kindle.example.com`, deploy the current stack and run:

```sh
./kindle-aws domain kindle.example.com
```

The command requests a free ACM certificate in `us-east-1`, the only Region CloudFront accepts
certificates from, and prints a validation CNAME. Add that record at your DNS provider and keep
it, because ACM uses it to renew the certificate. Once the certificate is issued, the command
attaches the hostname to CloudFront with SNI, at no extra cost, and adds it to the sign-in
redirect URLs and allowed API origins. Finally, create a CNAME from the subdomain to the
CloudFront domain the command prints. A registrar's URL redirect or forwarding record does not
work, because it cannot serve HTTPS for your hostname. The CloudFront URL keeps working, and the
Google client needs no change because Google redirects to Cognito.

The hostname and certificate are stack parameters, so later deployments, including GitHub
Actions, keep them and the hostname stays out of the repository. A root domain such as
`example.com` needs a DNS provider that supports CNAME flattening or ALIAS records.

### Invite readers

In **Settings → Invite readers**, enter a primary Google address and select **Add reader**.
Use **Copy app link** to share the URL yourself. No invitation email is sent. If Google
restricts your OAuth audience, also add the reader in Google Auth Platform's test users.
The first Google sign-in creates a Cognito profile. The app supports 50 active invitations.
Removing an address blocks sign-in, API access, queued deliveries and future feed checks.
In-flight sends may finish. Existing signed links work until expiration. Revocation retains
the reader’s data and credentials. Reinviting the same account restores access.

The Cognito subject identifies each reader. A new deployment accepts no sign-ins until
Google is configured. The deployment reuses Google settings on subsequent updates.
The scheduler checks every six hours. Readers start with downloads only and automatic
feed checks off. Running `./kindle-aws deploy` preserves those preferences.

## Library and iPhone Shortcuts

Library shows all requests. Filter the loaded history by available downloads, processing
or requests needing attention. Load older requests to extend the results. Saved EPUBs
can be downloaded or sent again without fetching the article. When you upload a file you can edit its
title, which is what the Kindle and any character guide show.

For an iPhone share sheet shortcut, accept URLs, URL-encode the shared link and use
**Open URLs** with `https://YOUR_CLOUDFRONT_HOST/?url=ENCODED_LINK`. The app fills in the
link after Google sign-in. Review the link and tap **Send to Kindle** or **Add to Library**.
The shared URL is part of the initial request, so avoid URLs containing private tokens.

## Character guides

A character guide is a Kindle dictionary for one book. Select a name while reading, open the
dictionary popup and switch to the guide to see who the character is.

1. Create an [OpenRouter API key](https://openrouter.ai/settings/keys) and save it in
   **Settings → Character guides**. Each reader uses their own key and pays for their own guides.
   Consider setting a spending limit on the key. The book's text is sent to OpenRouter, restricted
   to providers that say they don't collect user data.
2. Upload an EPUB without copy protection and leave **Also make a character guide** ticked. The
   guide is made once, alongside sending the book, and appears in **Guides**.
3. Download the guide and copy it to `documents/dictionaries` on any Kindle, or pair a jailbroken
   Kindle to receive guides over Wi-Fi.

Each entry describes a character as the book first introduces them. Names they are given later open
the same entry, which doesn't mention them. A surname shared by several characters lists all of
them, which can include someone you haven't met yet. A guide is kept until you remove it, unlike
library books.

### Pair a jailbroken Kindle

In **Guides → Kindles**, name the Kindle and choose **Add Kindle**. Start the SSH server in
KOReader, replace `KINDLE_IP` in the command shown and run it once on your computer. The command
contains the Kindle's token, which can only list and download that reader's guides and report
what is installed. Removing the Kindle in the app revokes it immediately.

The installer writes to `/mnt/us/extensions/character-guides` and adds one startup job,
`/etc/upstart/character-guides.conf`, for which it briefly makes the system partition writable.
The Kindle then syncs when Wi-Fi connects and every half hour while awake. It is never woken up.
**Sync Dictionaries** in KUAL syncs on demand. If the startup job cannot be installed, use KUAL.

- A Kindle software update removes the startup job. Remove the Kindle in the app, add it again
  and run the new command.
- Problems are recorded in `/mnt/us/extensions/character-guides/sync.log`.
- To uninstall, run `sh /mnt/us/extensions/character-guides/uninstall.sh` over SSH.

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

## Configure delivery, feeds and expiry reminders

1. In **Settings**, add your Send to Kindle address and a Gmail address. Approve that sender
   in Amazon’s personal document settings. Create a [Gmail app password](https://myaccount.google.com/apppasswords)
   and enable delivery. Google sign-in alone does not grant permission to send mail.
   Changing your sender address clears the saved password.
2. Add RSS or Atom URLs in **Feeds**. Check manually or enable automatic monitoring.
   Both check the last three days plus undated posts. Each reader gets one automatic
   job per URL in download mode and one in delivery mode. Enabling delivery can send
   recent entries you previously downloaded. The separate GitHub polling workflow has
   its own history, so overlapping subscriptions can send duplicates.
3. Run `uv run rss-to-kindle substack-login --from-browser chrome --print` locally.
   In **Settings → Substack access**, paste the JSON under `SUBSTACK_SESSION_COOKIE`
   into **Session cookie** and the JSON under `SUBSTACK_CONNECT_COOKIES` into
   **Publication cookies**. Review the detected domains and UTC dates, then save.
   The CLI can include previously saved publication cookies. Check for expired entries.
   Leave a field blank to keep it. A new publication list replaces the saved list.
   Keep credentials private and under 4 KiB combined. Only the API and worker read the
   per-reader SecureString. Old versions can remain in Parameter Store history.
4. Warnings start 14 days before a known expiry and continue after expiry.
   Opt into email reminders to receive a summary at your
   signed-in address through your configured Gmail account, at most once per 24 hours.
   This works independently of both automatic feeds and Kindle delivery. Renew the
   cookies by pasting fresh JSON, or remove them to clear reminders.

**Sent** means Gmail accepted the message. For an uncertain send, check the device
before retrying. Saving settings may require resubmitting queued work.

## Alarm emails

The CDK stack connects all seven CloudWatch alarms to one SNS topic. To subscribe
an operator, deploy with the optional `AlarmEmail` parameter using your deployment
profile in the project region. Leave it unset on a new stack to skip email.

```sh
npx --yes aws-cdk@2.1151.0 deploy RssToKindle --previous-parameters \
  --parameters AlarmEmail=operator@example.com
```

Click **Confirm subscription** in the AWS email. After confirmation, SNS emails the
operator when an alarm enters ALARM. There are no repeat or recovery emails.
This covers Lambda errors in the API, worker, poller, recovery, guide and device functions, plus
visible messages in the dead-letter queue. Individual failed articles that the
worker handles normally may only appear in Library.

Routine deployments reuse the saved parameter. CloudFormation masks it, but SNS
subscription administrators can see the address. Change it with the same command
and confirm again, or pass `--parameters AlarmEmail=` to remove the subscription.

## Operations and teardown

- Jobs enter DynamoDB before SQS. A recovery task runs every six hours. If queueing fails,
  a saved job can wait up to six hours for the next recovery pass. Normal dispatch is
  immediate and SQS retries run independently of this schedule.
  One worker invocation handles one book, with up to two concurrent invocations. The
  Lambda has 3,008 MiB RAM, 2 GiB temporary space and a ten-minute timeout. SQS visibility
  is one hour. Transient failures have up to three receives before dead-lettering.
- Check the CloudWatch alarms for errors and dead letters. See [Alarm emails](#alarm-emails)
  for notifications. Logs are retained for two weeks. Inspect the job state and
  confirm delivery before manually retrying anything from the dead-letter queue.
- S3 objects are private. Signed links last five minutes. Uploads are limited to
  50 MiB and expire after one day. Library EPUBs expire after 30 days. Character guides stay
  until their reader removes them. S3 expiration is asynchronous.
  Job history, including URLs, persists in DynamoDB with point-in-time recovery.
- This creates billable resources. Check AWS Billing for actual usage. To remove the
  running app, use `npx --yes aws-cdk@2.1151.0 destroy RssToKindle`. This deletes the
  Cognito pool and static site. The three DynamoDB tables, private book bucket, optional
  per-reader SSM parameters and shared CDK bootstrap resources remain. Review them separately before
  deleting any data. A new deployment creates fresh tables and a new bucket.

## Optional deployment role

Run `./kindle-aws operations --github-repo YOUR_OWNER/YOUR_REPO` as an administrator
with an authenticated GitHub CLI. This stack assumes there is no preexisting GitHub
OIDC provider. It trusts the current IAM user or managed operator role and the selected
repository's main-branch deployment workflow. Use `--operator IAM_USER` to select another
IAM user. The CDK CloudFormation execution role has broad permissions, so only trust
administrators and a protected repository. Configure the GitHub environment named
`aws` with `AWS_REGION` and `AWS_DEPLOY_ROLE_ARN`, restricted to main.

The application does not install spending controls. Monitor spend in AWS Billing.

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
AWS_PROFILE=kindle-deploy ./kindle-aws deploy
```

## GitHub Actions deployment

The **Deploy AWS library** workflow runs lint, tests and CDK synthesis on pull requests
to `main`. Each push to `main`, including a merge, reruns the checks. Once both jobs
pass, the deployment job uses GitHub OIDC to assume the deployment role and deploy
the application stack with its existing parameters. A manual run from `main` follows
the same checks. Deployments run one at a time and skip superseded commits.

Create the operations stack above and bootstrap the target region first. In GitHub,
restrict the `aws` environment to the `main` branch and set `AWS_REGION` and
`AWS_DEPLOY_ROLE_ARN` as environment variables. Use the operations stack's
`DeployRoleArn` output. Keep the workflow name and environment in sync with the
role's trust policy. Only the deployment job requests an OIDC token. Protect `main`
against unreviewed changes because a push can change infrastructure.

The deployment role can assume the regional CDK deployment, asset publishing and lookup
roles and describe the app and bootstrap stacks. Use the operator profile for Google setup
and smoke testing. The independent **Fetch & Send Articles** workflow can remain disabled.

Destroying the application stack
leaves the operations stack in place. To remove it, run
`npx --yes aws-cdk@2.1151.0 --app 'uv run --frozen --group aws python -m infra.operations' destroy RssToKindleOperations`.
Check for other consumers of the GitHub OIDC provider before deletion.
