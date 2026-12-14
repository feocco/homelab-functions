# Debian slim (glibc): aiortc's dependency set has no prebuilt wheels for every
# package on musl in the versions uv.lock pins, and the install below allows
# binary wheels only (--only-binary=:all:).
FROM python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7

WORKDIR /app

COPY pyproject.toml README.md requirements.txt requirements-build.txt /app/
COPY homelab /app/homelab

# Dependencies come from uv.lock through the committed requirements.txt
# (uv export --frozen --no-dev --no-emit-project --hashes), installed by hash.
RUN pip install --no-cache-dir --require-hashes --only-binary=:all: -r requirements.txt \
    && pip install --no-cache-dir --require-hashes --only-binary=:all: -r requirements-build.txt \
    && pip install --no-cache-dir --no-deps --no-build-isolation .

ENV SERVICE_HOST=0.0.0.0
ENV SERVICE_PORT=8091

EXPOSE 8091

CMD ["homelab-functions"]
