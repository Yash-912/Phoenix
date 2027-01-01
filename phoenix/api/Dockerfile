# The API. Build from the repository root (the stack's compose file does):
#   docker build -f phoenix/api/Dockerfile -t phoenix-api .
#
# The flat modules sit in /app and import each other by bare name. The phoenix package
# keeps its layout under /app/phoenix, so `from phoenix.config import ...` is the same
# inside the image as on the host. Only what the API imports goes in (a test follows the
# imports and fails if a file is missing here). The graph's four modules are there because
# the webhook driver reads deployment markers through them; the rest of the graph stays out.

FROM python:3.12-slim

WORKDIR /app

ENV PYTHONPATH=/app PYTHONDONTWRITEBYTECODE=1

COPY phoenix/api/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY phoenix/api/main.py phoenix/api/db.py phoenix/api/schemas.py phoenix/api/incident_trace.py phoenix/api/intake.py phoenix/api/redact.py ./
COPY phoenix/api/dashboard ./dashboard
COPY phoenix/__init__.py phoenix/config.py phoenix/registry.py phoenix/actuator.py phoenix/builtin_driver.py phoenix/webhook_driver.py phoenix/keep_on_record.py ./phoenix/
COPY phoenix/graph/__init__.py phoenix/graph/marker_store.py phoenix/graph/persist.py phoenix/graph/schemas.py ./phoenix/graph/
COPY phoenix/tools/__init__.py phoenix/tools/docker_tool.py phoenix/tools/observer_config.py ./phoenix/tools/

RUN useradd --create-home --shell /bin/false phoenix
USER phoenix

EXPOSE 8000

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]
