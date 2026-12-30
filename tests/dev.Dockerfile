# The environment the tests and checks run in: docker build -f tests/dev.Dockerfile -t hostnap-dev .
ARG PYTHON=3.13
FROM python:${PYTHON}-slim
RUN apt-get update -qq && apt-get install -y -qq --no-install-recommends openssl openssh-client git >/dev/null \
 && rm -rf /var/lib/apt/lists/* \
 && pip install --quiet --no-cache-dir --root-user-action=ignore \
      ruff==0.17.8 mypy==2.5.0
ENV PYTHONPATH=/repo/src PYTHONDONTWRITEBYTECODE=1
WORKDIR /repo
