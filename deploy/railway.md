# Railway deployment

This guide runs the one-off web service on Railway from the repository's Dockerfile, with a
Railway volume for the SQLite job store. The container joins your tailnet and serves the app
with Tailscale Serve, which supplies the `Tailscale-User-Login` header the app trusts. Gunicorn
listens only on loopback inside the container, so nothing is published on the public internet
and no domain is needed. Every device you submit from needs Tailscale.

The Hobby plan is enough. Leave Railway's Serverless (sleep) setting off: a slept service only
wakes for traffic through a Railway domain, so a tailnet-only service would stay unreachable.

## 1. Prepare the tailnet

In the Tailscale admin console, make sure MagicDNS and HTTPS certificates are enabled (under
**DNS**). Note your login name as the **Users** page shows it; it is the value Tailscale Serve
sends in `Tailscale-User-Login`, for example an email address or `name@github`.

## 2. Create the service

1. In Railway, create a project and choose **Deploy from GitHub repo** with this repository.
   Railway detects the `Dockerfile` and builds it. By default it redeploys on every push to
   `main`; enable **Wait for CI** in the service settings if you want CI to pass first.
2. Attach a volume to the service and mount it at `/data`. It holds the job history and the
   container's Tailscale identity, so the machine keeps the same tailnet name across deploys.

Do not set a healthcheck path or generate a Railway domain. Tailscale Serve is the only way in.

## 3. Set variables

Add these service variables. Keep credentials in Railway variables, not in the repository.

| Variable | Value |
| --- | --- |
| `KINDLE_EMAIL`, `SENDER_EMAIL`, `SENDER_PASSWORD` | Delivery settings, as in `.env.example` |
| `SMTP_HOST`, `SMTP_PORT` | Your SMTP server, for example `smtp.gmail.com` and `587` |
| `WEB_OWNER_LOGIN` | Your Tailscale login name; comma-separate several |
| `WEB_BASE_PATH` | `/` to serve the app at the root of its tailnet hostname |
| `WITH_TAILSCALE` | `1`. A build argument that adds Tailscale to the image |
| `TAILSCALE_SERVE` | `1`. Starts Tailscale and serves the app through it |
| `RAILWAY_RUN_UID` | `0` (see below) |
| `RAILWAY_DEPLOYMENT_DRAINING_SECONDS` | `240`, so an active job can finish on redeploy |
| `TS_HOSTNAME` | Optional machine name; defaults to `rss-to-kindle` |
| `TS_AUTHKEY` | Optional; see the next step |

`SUBSTACK_SESSION_COOKIE` and `SUBSTACK_CONNECT_COOKIES` are optional and only needed for paid
Substack content. `FEEDS` is not needed for the web service.

Railway mounts volumes owned by root. `RAILWAY_RUN_UID=0` starts the container as root so
`deploy/docker-entrypoint.sh` can give `/data` to UID 1000; the entrypoint then drops
privileges, so Gunicorn and Tailscale run as UID 1000.

## 4. Log the container in to your tailnet

Deploy, then open the deployment logs. Either:

- **Without an auth key:** the logs show a line like
  `AuthURL is https://login.tailscale.com/a/...`. Open it and approve the machine. The
  container waits at this step until you do.
- **With an auth key:** before deploying, generate a one-off auth key in the admin console
  (**Settings → Keys**) and set it as `TS_AUTHKEY`. The container logs in by itself.

Tailscale keeps the login in `/data/tailscale` on the volume, so this happens once. If you
used an auth key, delete `TS_AUTHKEY` from Railway afterwards.

In the admin console's **Machines** page, open the new `rss-to-kindle` machine and choose
**Disable key expiry**. Otherwise the node drops off the tailnet when its key expires, after
180 days by default.

## 5. Open the app

From any device on your tailnet, open `https://rss-to-kindle.<your-tailnet>.ts.net/`, using
your `TS_HOSTNAME` if you set one. The first request can take a few seconds while Tailscale
gets the HTTPS certificate.

If you are moving from a self-hosted Docker Compose deployment, stop it once the Railway one
works, and remove its Tailscale Serve path. Job history stays with each deployment's own
database.

## Operate

- Logs and redeploys are in the Railway dashboard. A redeploy with a volume attached has a
  short downtime, because Railway never mounts the volume in two deployments at once.
- Jobs running when the old deployment stops are recorded as interrupted, with a message saying
  whether delivery may already have happened.
- If Gunicorn or Tailscale exits, the container stops so Railway restarts it.
- To back up the job history, copy `/data` with `railway volume` commands or SSH, ideally while
  the service is stopped. The database is at `/data/.rss-to-kindle/web-jobs.sqlite3`.
