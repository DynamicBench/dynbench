# DevRev Enterprise-Bench 2.0 offline MCP tool sandbox
# (devrev/enterprise-bench@b603237f91c19f3deb34f307551f322ea7b8fa43, Apache-2.0).
# Bundles runtime dependencies for all 6 official FastMCP servers (pm, crm,
# file-server, cs, mail-server, calendar-server) running in-memory over stdio
# inside a --network none container.
FROM python@sha256:12316debbfb86890f6b2d825820612741ba527ad5a44e3902759141d572bfe8f

ARG DEBIAN_FRONTEND=noninteractive
ENV TZ=Etc/UTC
ENV PIP_ROOT_USER_ACTION=ignore
ENV PYTHONUNBUFFERED=1

RUN pip install --no-cache-dir \
        "fastapi==0.115.12" \
        "uvicorn==0.34.2" \
        "fastmcp==2.12.0" \
        "PyMuPDF==1.26.5" \
        "tzdata==2025.2" \
        "PyYAML==6.0.2"

RUN useradd -u 52005 -M -s /bin/sh mcpuser

ENV HOME=/tmp/mcp_home
ENV TMPDIR=/tmp

COPY tool_server.py /opt/tool_server.py
COPY mcp_worker.py /opt/mcp_worker.py
ENTRYPOINT ["python", "/opt/tool_server.py"]
