# Grader image for codedocs-bench: hidden tests run here, never on the host.
# Built by `cdb grader build` as cdbench-grader:py3.13.
FROM python:3.13-slim
RUN pip install --no-cache-dir "pytest==9.0.2" "pytest-timeout==2.4.0" \
    && python -c "import pytest, pytest_timeout"
ENV PYTHONDONTWRITEBYTECODE=1
WORKDIR /tmp
