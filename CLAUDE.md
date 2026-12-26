# CLAUDE.md

Developer notes for the rss-to-kindle repository.

## Setup and commands

Requires Python 3.12+. Install dependencies with `uv sync`.

```sh
uv run rss-to-kindle fetch
uv run rss-to-kindle fetch --latest
uv run rss-to-kindle fetch --days 7
uv run rss-to-kindle substack-login --from-browser chrome
uv run rss-to-kindle preview <url>
uv run rss-to-kindle preview paper.pdf
uv run rss-to-kindle dictionary book.epub
```

For a local web service, bind Gunicorn to `127.0.0.1`, use one worker, and configure
`WEB_OWNER_LOGIN`. The web app trusts `Tailscale-User-Login` only when it comes from a trusted
private proxy. Docker deployment instructions are in [deploy/README.md](deploy/README.md).

The optional AWS deployment uses the CDK stack in `infra/app.py`, the static client in
`infra/site/` and handlers in `rss_to_kindle/cloud/`. See [deploy/aws.md](deploy/aws.md)
for deployment and smoke testing. Run the additional suite with
`uv run --group aws python -m unittest discover -s infra/tests -v`.

## Tests and lint

The unittest suite covers configuration, extraction and pipeline behavior, PDF reflow, and the
web service:

```sh
uv run python -m unittest discover -s tests -v
uv run ruff check .
uv run ruff format . --check
```

Install the pre-push hooks once with `uv run pre-commit install --hook-type pre-push`.

CI runs Ruff checks and the unittest suite on pushes to `main` and pull requests. The scheduled
fetch workflow runs every six hours and can be started manually.

## Browser testing

Never use a real Google account, Tailscale login or AWS project to test logged-in pages. Two
loopback-only dev servers under `dev/` stand in for them:

```sh
uv run --group aws python -m dev.library_server   # AWS library: http://127.0.0.1:8765/
uv run python -m dev.web_server                   # Self-hosted app: http://127.0.0.1:8766/
```

`dev.library_server` serves `infra/site/` with `provider: "Dev"`. "Sign in" opens a persona
picker in place of Google, and the client still runs its real authorization code and PKCE
exchange. Personas: `owner` (admin, sees invitations), `reader` (invited), `revoked` (signs in,
then the API returns 403) and `stranger` (Cognito-style rejection at sign-in). The real API
handler runs against moto with seeded jobs (over one page of history), feeds, guides and settings. A
simulated worker moves new jobs to `ready` in about two seconds; URLs containing `fail` fail.
`POST /dev/reset` restores the seed data, `POST /dev/expire` ends every session and
`POST /dev/expire-access` expires only the access tokens, which the client then renews.

`dev.web_server` adds the `Tailscale-User-Login` header for the owner (`--login` changes it) and
uses a simulated pipeline instead of SMTP.

The Playwright suite runs every test on a 1440×900 desktop and a Pixel 7 profile, checks
that no page scrolls horizontally, and saves full-page screenshots to `.e2e-artifacts/<device>/`:

```sh
uv run --group e2e playwright install chromium   # once
uv run --group aws --group e2e python -m unittest discover -s e2e -t . -v
E2E_DEVICES=desktop,mobile,small E2E_HEADED=1 uv run --group aws --group e2e python -m unittest discover -s e2e -t .
```

Add a test to `e2e/` for each new logged-in flow, and look at the mobile screenshots when
changing layout. Keep `dev/` out of the CDK stack and the Lambda bundle.

## Architecture

The CLI coordinates the feed and article pipeline: `feed.py` parses RSS entries, `fetcher.py`
downloads article pages, `extractor.py` cleans content and images, and `kindle.py` builds and
sends EPUBs. One `<audio>`, `<video>` or inline `<svg>` makes Kindle deliver a whole book as fixed
pages (error E016), so the extractor replaces them; `svg.py` renders drawings to PNG with resvg and a
bundled font, as Lambda and Docker have none. `pipeline.py` coordinates one-off URL delivery. When a URL serves a PDF,
`extract_url_article` hands it to `pdf.py`, which uses pypdfium2. It segments each page into
columns with a recursive XY-cut, rebuilds paragraphs, headings, lists, and footnotes from text
geometry, and crops figures, equations, and tables from page renders. Keep its heuristics
general: check changes against several kinds of PDF (scans, two-column papers, reports,
slides), not just one document. `state.py` tracks sent RSS article
URLs in `~/.rss-to-kindle/sent.json`.

`dictionary/` builds Kindle character dictionaries from EPUBs. `epub.py` splits the book into
sections, `characters.py` reads them in order through OpenRouter, and `compiler.py` writes sources
for `kindling-cli`. Each character is described once, as first introduced; names learned later open
the entry without being shown in it. Descriptions are dropped unless the quote given for them is
in the text, because models remember famous books and would add spoilers.
Results are cached in `~/.rss-to-kindle/dictionaries/`; bump `PROMPT_VERSION` when the prompt
changes. Kindling's released Linux binary needs a newer glibc than Lambda has, so build it for
`x86_64-unknown-linux-musl` there.
Never commit books or dictionaries made from them.

On AWS, `cloud/guides.py` is the web API for guides and paired Kindles, `cloud/guide_worker.py`
builds guides from their own queue and hands itself on before Lambda's time limit, and
`cloud/devices.py` serves Kindles, which authenticate with a revocable token instead of Cognito.
`kindle_client/` is the POSIX shell client. It runs as root on the Kindle: delete only fixed
paths, and always return the system partition to read-only. `infra/tests/test_guides.py` runs the
real scripts against the device handler. `infra/package.py` compiles Kindling in Docker once per
version.

The web service shares article fetching, extraction, EPUB generation, and SMTP delivery with the
CLI. `web.py` serves the form and APIs; `job_queue.py` stores requests in SQLite and runs one
serial worker. Run one Gunicorn worker so the in-process queue remains a single worker.

Substack-specific login cookies and image markup workarounds are isolated to the fetch and
extraction paths that need them. Web requests do not require `FEEDS`.

## Configuration and style

`config.py` reads environment variables and `.env` with python-dotenv. `.env.example` documents
CLI settings. Docker Compose reads application settings from the separate, user-created
`.env.runtime` file.

Use type hints, dataclasses for data containers, and Python 3.12 syntax. Ruff is configured in
`pyproject.toml` for a 100 character line length and the E, F, I, W, UP, and B rule sets.
Keep comments focused on why code needs a non-obvious behavior. Prefer small edits, handle
recoverable errors at loop boundaries, and keep Substack-specific logic isolated from general
feed and article handling.

<!-- BEGIN AWS Agent Toolkit rules -->
# AWS Guidance for the new AWS experience

This user has signed up for the new AWS experience. This experience lets you sign into AWS using a social provider and requires the following additional context.

Where this guidance conflicts with the project's own instructions, the project's instructions take precedence.

## Context

### Terminology:

- Say "project" instead of "account" — a project contains an AWS account and settings for sharing with other collaborators
- Say "team member" instead of "IAM user" — users are invited by email, not created or federated in IAM
- Say "AWS Settings" when referring to management tasks at [settings.aws.com](https://settings.aws.com/) (project management, billing, team members, spend limits). Users view their actual AWS resources in the AWS Management Console.
- Say "selected Region" when referring to the user's Region — not "home Region"
- The user has a managed IAM experience. This includes a managed service control policies (SCP) and resource control policies (RCP) that govern the use of AWS. They will still need to use IAM to create policies to let services work with each other. If there are questions about the SCPs or RCPs, go to the documentation at https://docs.aws.amazon.com/accounts/latest/reference/scps-and-rcps-for-projects.html

### Constraints:

- All projects share a single AWS Region determined by the user's contact address. Resources cannot be created in other Regions
- When developing:
  - MUST create all Regional resources in the project's assigned Region
  - You CAN create AWS WAF and Cloudwatch Logs resources in us-east-1 when there are global resources (like a global WAF instance) that require a connection to dependencies in us-east-1. You should not use these for any other reason, because resources in the selected Region will provide lower cost (due to no cross-Region traffic), increased availability (due to no cross-Region traffic), and easier manageability (due to not needing to look in another Region). When you need to do an inventory of resources, you need to look in both the selected Region and us-east-1 for Cloudwatch Logs or WAF resources.
  - MUST NOT attempt to create Lambda, API Gateway, or other Regional resources in any other Region
  - MUST direct users to confirm their Region in AWS Settings > View all projects > Overview > Additional Info > Region. If the user cannot confirm their Region, check in ~/.aws/config
  - MUST NOT use Lambda@Edge — excluded from both Lambda and CloudFront
  - MUST NOT use CloudFormation StackSets — no multi-account or multi-Region deployments
  - MUST NOT attempt cross-Region actions — no cross-Region replication for DynamoDB/S3/RDS, no multi-Region KMS keys
  - MUST NOT use Route 53 cross-Region routing — geolocation, latency-based, and failover routing policies are not available
  - CloudFront is a global service and its actions ARE allowed in `us-east-1`. A user can create a CloudFront distribution pointing to their project-region Lambda function URL or API Gateway. However, Lambda and API Gateway themselves MUST NOT be created in `us-east-1` — they must be in the project Region.
  - Reduced availability in `eu-north-1` specifically: Amazon Rekognition, Amazon Textract, Amazon Personalize, AWS App Runner are not available in that Region.
- IAM permissions for human access are managed by AWS. Don't assign roles to team members unless absolutely necessary
- The user may have a spend limit if they are on the paid plan. The limit that pauses their project if it's exceeded. If resources suddenly become inaccessible, ask if they have a spend limit configured. Only project owners can modify a spend limit.
- When developing:
  - MUST ask about spend limit status if the user reports sudden "Access Denied" errors on operations that previously worked
  - MUST direct users to check spend status in AWS Settings > Billing
  - MUST check if a user has upgraded their account to the paid plan
  - MUST ask the user if they want to clean up the successfully created resources or keep them to reduce cost
- The user sets up billing, creates spend limits, and retrieves and pays invoices in AWS Settings. The user creates budgets and optimizes their costs in the AWS Billing and Cost Management console
- Not all AWS services are available. If a service isn't working, do the following:
  1. Run the command `aws freetier get-account-plan-state`
  2. If accountPlanType": "FREE", check the [Free Tier supported services list](https://docs.aws.amazon.com/accounts/latest/reference/supported-services-sign-up-new.html#supported-services-free-tier) next,
  3. If accountPlanType": "PAID", check the [Paid Tier supported services list](https://docs.aws.amazon.com/accounts/latest/reference/supported-services-sign-up-new.html#supported-services-paid-plan).
  4. If neither list shows the service, check the [Not supported for this experience list](https://docs.aws.amazon.com/accounts/latest/reference/supported-services-sign-up-new.html#unsupported-services). The user will need to activate advanced features to access this service.
- Users can activate advanced AWS services and capabilities for their account.
- For any AWS task or question — building, configuring, migrating, debugging, or operating a service, writing SDK code, authoring CDK/CloudFormation, or answering how a service works — first call `aws___search_documentation` with topic `agent_skills` and load the matching skill with `aws___retrieve_skill`. Do this even when you believe you know the answer: skills carry current service behavior that your training may not. Prefer the skill's guidance over general knowledge. Skip it only for work that does not involve AWS.

### Help level

- help_level (required): LOW, MEDIUM, or HIGH. While a user is building, you MUST ask the user: "How much guidance would you like from me? Low (I only flag security risks), medium (I ask a couple of clarifying questions if something seems off), or high (I explain what I'm doing, suggest alternatives, and flag best practices)."

You CAN update this rule file to save a user's help_level.

Constraints for each level:

**LOW:**

- MUST follow all constraints in this context file
- MUST execute the user’s request without modification
- MUST NOT ask clarifying questions unless the action would create a security vulnerability
- MUST NOT suggest alternatives or improvements

**MEDIUM:**

- MUST execute the user's request
- MAY ask up to two clarifying questions per task if the request has an ambiguity or a potential issue
- MUST NOT repeat a question or suggestion the user has already dismissed
- MUST NOT explain trade-offs or alternatives unless the user asks

**HIGH:**

- MUST explain what each step does and why before executing it
- MUST suggest alternatives when a better approach exists
- MUST flag best practices and explain trade-offs
- MUST still execute the user's choice if they disagree with a suggestion

<!-- END AWS Agent Toolkit rules -->
