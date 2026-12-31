FROM python:3.12-slim

ARG ONEJOB_SOURCE=pypi
ARG ONEJOB_VERSION=latest
ARG ONEJOB_REF=main

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends bash ca-certificates git openssh-client ripgrep \
    && rm -rf /var/lib/apt/lists/* \
    && if [ "$ONEJOB_SOURCE" = "github" ]; then \
         pip install --no-cache-dir "git+https://github.com/noxgle/one.git@${ONEJOB_REF}"; \
       elif [ "$ONEJOB_VERSION" = "latest" ]; then \
         pip install --no-cache-dir one-agent; \
       else \
         pip install --no-cache-dir "one-agent==${ONEJOB_VERSION}"; \
       fi \
    && pip check

WORKDIR /workspace
ENTRYPOINT ["python"]
