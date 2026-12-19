FROM tailscale/tailscale:v1.104.7 AS tailscale

FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    HOME=/data

WORKDIR /build

RUN groupadd --gid 1000 app \
    && useradd --uid 1000 --gid 1000 --home-dir /home/app --create-home app

COPY pyproject.toml README.md ./
COPY rss_to_kindle ./rss_to_kindle
COPY tests ./tests

RUN python -m pip install --no-cache-dir .
RUN cd / && python -c "from importlib.resources import files; package = files('rss_to_kindle'); required = ('web_templates/index.html', 'web_templates/job.html', 'web_static/app.js', 'web_static/style.css'); missing = [path for path in required if not (package / path).is_file()]; assert not missing, f'wheel is missing web assets: {missing}'"

ARG RUN_TESTS=0
RUN if [ "$RUN_TESTS" = "1" ]; then \
      python -m unittest discover -s tests -v; \
    fi
RUN rm -rf /build

# Hosts without a trusted private proxy, such as Railway, can serve the app on a tailnet.
ARG WITH_TAILSCALE=0
RUN --mount=type=bind,from=tailscale,source=/usr/local/bin,target=/tailscale \
    if [ "$WITH_TAILSCALE" = "1" ]; then \
      cp /tailscale/tailscale /tailscale/tailscaled /usr/local/bin/; \
    fi

COPY deploy/gunicorn.conf.py /app/gunicorn.conf.py
COPY deploy/docker-entrypoint.sh deploy/tailscale-serve.sh /usr/local/bin/
RUN chmod 755 /usr/local/bin/docker-entrypoint.sh /usr/local/bin/tailscale-serve.sh

WORKDIR /app

USER 1000:1000

EXPOSE 8000

ENTRYPOINT ["docker-entrypoint.sh"]
CMD ["gunicorn", "--config", "/app/gunicorn.conf.py", "rss_to_kindle.web:create_app()"]
