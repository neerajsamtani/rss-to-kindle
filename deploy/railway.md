# Railway deployment

This guide runs the one-off web service on Railway from the repository's Dockerfile, with a
Railway volume for the SQLite job store and Cloudflare Access in front for login. Railway
publishes the service on the public internet, so the app runs with
`WEB_AUTH_MODE=cloudflare-access` and verifies Cloudflare's signed JWT on every request. It
never trusts `Tailscale-User-Login` in this mode.

You need a Railway account (the Hobby plan is enough) and a domain whose DNS is managed by
Cloudflare. Cloudflare's free plan and the free Zero Trust tier cover this setup.

## 1. Create the service

1. In Railway, create a project and choose **Deploy from GitHub repo** with this repository.
   Railway detects the `Dockerfile` and builds it. By default it redeploys on every push to
   `main`; enable **Wait for CI** in the service settings if you want CI to pass first.
2. Attach a volume to the service and mount it at `/data`.
3. In the service settings, set the healthcheck path to `/api/health`.

## 2. Set variables

Add these service variables. Keep the credentials in Railway variables, not in the repository.

| Variable | Value |
| --- | --- |
| `KINDLE_EMAIL`, `SENDER_EMAIL`, `SENDER_PASSWORD` | Delivery settings, as in `.env.example` |
| `SMTP_HOST`, `SMTP_PORT` | Your SMTP server, for example `smtp.gmail.com` and `587` |
| `WEB_AUTH_MODE` | `cloudflare-access` |
| `WEB_OWNER_LOGIN` | Your Cloudflare Access login email; comma-separate several |
| `CF_ACCESS_TEAM_DOMAIN` | Your Zero Trust team domain, such as `yourteam.cloudflareaccess.com` |
| `CF_ACCESS_AUD` | The Access application's audience (AUD) tag, from step 4 |
| `WEB_BASE_PATH` | `/` to serve the app at the domain root |
| `RAILWAY_RUN_UID` | `0` (see below) |
| `RAILWAY_DEPLOYMENT_DRAINING_SECONDS` | `240`, so an active job can finish on redeploy |
| `PORT` | `8000`, the port Gunicorn listens on |

`SUBSTACK_SESSION_COOKIE` and `SUBSTACK_CONNECT_COOKIES` are optional and only needed for paid
Substack content. `FEEDS` is not needed for the web service.

Railway mounts volumes owned by root. `RAILWAY_RUN_UID=0` starts the container as root so
`deploy/docker-entrypoint.sh` can give `/data` to UID 1000; the entrypoint then drops
privileges before starting Gunicorn, so the application itself still runs as UID 1000.

Until `CF_ACCESS_TEAM_DOMAIN` and `CF_ACCESS_AUD` are set, every page except the health check
returns 503. That is expected during the first deploy.

## 3. Add the custom domain

1. In the service's networking settings, add a custom domain such as `kindle.example.com`,
   targeting port `8000`. Railway shows a CNAME target.
2. In Cloudflare DNS, add that CNAME record with the proxy enabled (orange cloud). Set the
   zone's SSL/TLS mode to **Full**; **Flexible** causes redirect loops.
3. Do not generate a `*.up.railway.app` domain, or remove it if Railway created one. The app
   rejects requests without a valid Access token either way, but there is no reason to expose a
   second hostname.

## 4. Protect the domain with Cloudflare Access

1. In Cloudflare Zero Trust, note your team domain under the settings for custom pages or
   authentication. It looks like `yourteam.cloudflareaccess.com`.
2. Add a **self-hosted** Access application for `kindle.example.com`, covering the whole
   domain.
3. Add an **Allow** policy that includes only your email address. Use the one-time PIN login
   method, or connect Google or GitHub as an identity provider.
4. Copy the application's **Application Audience (AUD) tag** into `CF_ACCESS_AUD` in Railway,
   and the team domain into `CF_ACCESS_TEAM_DOMAIN`. Railway redeploys when variables change.

Open `https://kindle.example.com`. Cloudflare asks you to log in, then the form loads. Railway's
healthcheck reaches the container directly, so it is not blocked by Access.

## Optional: submit from an iOS Shortcut

A Shortcut cannot complete a browser login, so give it an Access service token:

1. In Zero Trust, create a service token and save its client ID and secret.
2. Add a policy to the Access application with the **Service Auth** action that includes the
   token.
3. Append the token's client ID to `WEB_OWNER_LOGIN`, for example
   `you@example.com,abc123.access`.
4. In the Shortcut, POST JSON `{"url": "..."}` to `https://kindle.example.com/api/jobs` with
   these headers: `CF-Access-Client-Id`, `CF-Access-Client-Secret`,
   `Origin: https://kindle.example.com`, `Content-Type: application/json`, and an
   `Idempotency-Key` of 16 to 128 letters, digits, `.`, `_`, `:` or `-`, such as a fresh UUID.
   Resending the same key is safe and returns the existing job.

## Operate

- Logs and redeploys are in the Railway dashboard. A redeploy with a volume attached has a
  short downtime, because Railway never mounts the volume in two deployments at once.
- Jobs running when the old deployment stops are recorded as interrupted, with a message saying
  whether delivery may already have happened.
- To back up the job history, copy `/data` with `railway volume` commands or SSH, ideally while
  the service is stopped. The database is at `/data/.rss-to-kindle/web-jobs.sqlite3`.
