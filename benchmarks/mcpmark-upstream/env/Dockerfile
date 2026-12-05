# MCPMark offline sandbox image (eval-sys/mcpmark@cd45b7f57923b9b3985467f5139927575f83141c, Apache-2.0).
# Bundles the exact official MCP servers used by MCPMark for local/offline benchmarks:
# - @modelcontextprotocol/server-filesystem@2025.12.18 (Node.js)
# - postgres-mcp==0.3.0 + PostgreSQL 17 + pgvector (Python/PostgreSQL)
# Shared base + apt + npm + pip layers match grader/Dockerfile for instant BuildKit cache reuse.
FROM python@sha256:12316debbfb86890f6b2d825820612741ba527ad5a44e3902759141d572bfe8f

ARG DEBIAN_FRONTEND=noninteractive
ENV TZ=Etc/UTC
ENV PIP_ROOT_USER_ACTION=ignore
ENV PYTHONUNBUFFERED=1

RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates \
        nodejs \
        npm \
        postgresql \
        postgresql-17-pgvector \
        unzip \
    && rm -rf /var/lib/apt/lists/*

RUN npm install -g --no-audit --no-fund "@modelcontextprotocol/server-filesystem@2025.12.18" \
    && npm cache clean --force

RUN pip install --no-cache-dir \
        "attrs==25.3.0" \
        "humanize==4.12.3" \
        "instructor==1.7.9" \
        "pydantic==2.11.7" \
        "mcp[cli]==1.9.4" \
        "pglast==7.25" \
        "psycopg[binary]==3.2.6" \
        "psycopg-pool==3.2.6" \
        "psycopg2-binary==2.9.10" \
        "numpy==2.2.3" \
    && pip install --no-cache-dir --no-deps "postgres-mcp==0.3.0"

RUN useradd -u 52005 -M -s /bin/sh mcpuser \
    && useradd -u 52003 -M -s /bin/sh graderuser

ENV PATH="/usr/lib/postgresql/17/bin:/usr/local/bin:${PATH}"
ENV HOME=/tmp/mcp_home
ENV TMPDIR=/tmp

COPY tool_server.py /opt/tool_server.py
ENTRYPOINT ["python", "/opt/tool_server.py"]
