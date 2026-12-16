FROM public.ecr.aws/docker/library/python:3.15-slim

WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1

COPY pyproject.toml .
COPY sitewatch/ sitewatch/
RUN pip install --no-cache-dir -e ".[web]"

# The local fallback path (sitewatch.web.local_ops, used only when GitHub
# Actions can't be reached -- see sweep_ops.py) needs its own Chromium.
# `--with-deps` installs the apt packages Chromium needs; running it here
# as root during build means the non-root runtime user never needs to.
#
# libatomic1 has to come first, and `--with-deps` cannot supply it: that flag
# installs what *Chromium* needs, but the failure is earlier than Chromium --
# Playwright's own bundled node binary is dynamically linked against
# libatomic.so.1, which python:3.12-slim does not ship. Without it the command
# dies at exit 127 before it can install anything, which is what broke every
# image build here between 2026-09-22 and 2026-12-08.
# Browsers go somewhere the non-root runtime user can actually read. Setting
# this BEFORE the install is the point: with it unset, the root install lands
# in /root/.cache/ms-playwright, and /root is mode 700, so `app` cannot
# traverse into it and Playwright reports "please run playwright install" at
# runtime despite the browsers being present in the image.
ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

RUN apt-get update \
    && apt-get install -y --no-install-recommends libatomic1 \
    && rm -rf /var/lib/apt/lists/* \
    && playwright install --with-deps chromium \
    && chmod -R a+rX /ms-playwright

COPY sites.toml .

RUN mkdir -p /data \
    && adduser --system --group --no-create-home app \
    && chown -R app:app /data
VOLUME ["/data"]

EXPOSE 8000
USER app
CMD ["uvicorn", "sitewatch.web.app:app", "--host", "0.0.0.0", "--port", "8000"]
