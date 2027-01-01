# The builtin actuator. Build from the repository root:
#   docker build -f phoenix/actuator_service/Dockerfile -t phoenix-actuator .
#
# The last stage is a distroless base: there is no /bin/sh in the image, so a bug in the
# service cannot be turned into a shell. It has no RUN step and starts in exec form.
# The docker CLI and compose plugin are static binaries copied from the official image.

FROM docker:27-cli AS docker

FROM python:3.11-slim AS deps
COPY phoenix/actuator_service/requirements.txt /requirements.txt
RUN pip install --no-cache-dir --target /deps -r /requirements.txt

FROM gcr.io/distroless/python3-debian12:nonroot
COPY --from=docker /usr/local/bin/docker /usr/local/bin/docker
COPY --from=docker /usr/local/libexec/docker/cli-plugins/docker-compose /usr/local/lib/docker/cli-plugins/docker-compose
COPY --from=deps /deps /deps
COPY phoenix/__init__.py /app/phoenix/__init__.py
COPY phoenix/actuator_service /app/phoenix/actuator_service

ENV PYTHONPATH=/deps:/app PYTHONDONTWRITEBYTECODE=1 PATH=/usr/local/bin:/usr/bin:/bin
USER nonroot
WORKDIR /app

ENTRYPOINT ["python3", "-m", "uvicorn", "--factory", "phoenix.actuator_service.app:create_app_from_env", "--host", "0.0.0.0", "--port", "8080"]
