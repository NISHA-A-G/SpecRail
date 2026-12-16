# Test image for the Orders API fixture.
# Contains only the interpreter and pytest. The project itself is NOT installed:
# SpecRail mounts a snapshot read-only at /workspace and imports from /workspace/src.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

RUN pip install "pytest>=9.2,<10" \
    && useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin specrail

USER 10001:10001
WORKDIR /workspace
