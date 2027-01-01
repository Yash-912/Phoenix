# The watcher: polls for incidents, runs the graph, and for Tier 3 clones, tests and
# opens pull requests. Build from the repository root (the stack's compose file does):
#   docker build -f phoenix/graph/Dockerfile -t phoenix-watcher .
#
# It needs git (worktrees, branches) and the GitHub CLI (pull requests). The phoenix
# package keeps its layout under /app/phoenix; the root .dockerignore keeps tests, the lab,
# the config and every .env out of the build context. The API, the Slack bridge and the
# actuator service have their own images and are not needed here.

FROM python:3.12-slim

WORKDIR /app

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=/app

RUN apt-get update \
    && apt-get install -y --no-install-recommends git gh \
    && rm -rf /var/lib/apt/lists/*

COPY phoenix/graph/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY phoenix/__init__.py phoenix/config.py phoenix/registry.py phoenix/actuator.py phoenix/builtin_driver.py phoenix/webhook_driver.py phoenix/keep_on_record.py ./phoenix/
COPY phoenix/graph ./phoenix/graph
COPY phoenix/tools ./phoenix/tools

# The clones are mounted from the host and owned by whoever made them, not by this user.
RUN git config --system --add safe.directory '*' \
    && useradd --create-home --shell /bin/false phoenix
USER phoenix

CMD ["python", "-m", "phoenix.graph.watcher"]
