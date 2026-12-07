# WebArena-Pro isolated read-only Tier-0 grader image
# (McGill-NLP/webarena-pro@449ecc7ab697af705a8c4fa6e151bbab320e8054, MIT).
# Runs in a fresh --read-only container on the per-episode --internal Docker network
# AFTER the agent container has been stopped and removed, executing official upstream
# webarena_pro_core.eval strictly on deterministic Tier-0 strategies.
FROM python@sha256:12316debbfb86890f6b2d825820612741ba527ad5a44e3902759141d572bfe8f

ARG DEBIAN_FRONTEND=noninteractive
ARG WEBARENA_PRO_COMMIT=449ecc7ab697af705a8c4fa6e151bbab320e8054
ENV TZ=Etc/UTC
ENV PIP_ROOT_USER_ACTION=ignore
ENV PYTHONUNBUFFERED=1

RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates \
        git \
    && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir \
        "requests==2.32.3" \
        "pydantic==2.12.5" \
        "python-dotenv==1.1.0" \
        "icalendar==6.1.3" \
        "vobject==0.9.9" \
        "webdav4==0.10.0" \
        "markdown-it-py==4.0.0" \
        "PyYAML==6.0.2"

# Checkout ONLY webarena-pro-core/src/webarena_pro_core from the pinned MIT commit.
RUN git init /tmp/wap \
    && git -C /tmp/wap remote add origin https://github.com/McGill-NLP/webarena-pro.git \
    && git -C /tmp/wap sparse-checkout set webarena-pro-core/src/webarena_pro_core \
    && git -C /tmp/wap fetch --depth 1 origin "${WEBARENA_PRO_COMMIT}" \
    && git -C /tmp/wap checkout -q "${WEBARENA_PRO_COMMIT}" \
    && test "$(git -C /tmp/wap rev-parse HEAD)" = "${WEBARENA_PRO_COMMIT}" \
    && cp -r /tmp/wap/webarena-pro-core/src/webarena_pro_core /opt/webarena_pro_core \
    && rm -rf /tmp/wap

ENV PYTHONPATH=/opt
COPY grade_webarena.py /opt/grade_webarena.py
