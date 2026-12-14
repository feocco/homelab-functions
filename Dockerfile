# glibc base: aiortc and PyAV ship manylinux wheels, not musllinux ones.
FROM python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7

WORKDIR /app

COPY pyproject.toml README.md /app/
COPY homelab /app/homelab

RUN pip install --no-cache-dir .

ENV SERVICE_HOST=0.0.0.0
ENV SERVICE_PORT=8091

EXPOSE 8091

CMD ["homelab-functions"]
