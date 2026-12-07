# WebArena-Pro agent container image (McGill-NLP/webarena-pro, MIT).
# Runs on an isolated per-episode --internal Docker network (zero internet egress)
# alongside the task's live webarenapro/<site>@sha256:... containers.
FROM python@sha256:12316debbfb86890f6b2d825820612741ba527ad5a44e3902759141d572bfe8f

ARG DEBIAN_FRONTEND=noninteractive
ENV TZ=Etc/UTC
ENV PIP_ROOT_USER_ACTION=ignore
ENV PYTHONUNBUFFERED=1

RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates \
        curl \
        jq \
    && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir \
        "requests==2.32.3" \
        "httpx==0.28.1" \
        "beautifulsoup4==4.13.4" \
        "lxml==5.3.2"

RUN mkdir -p /workspace && chmod 0777 /workspace
WORKDIR /workspace
