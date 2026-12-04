# Official ArXivLean September 2026 (MathArena/arxivlean-0926) Lean 4.34.1 + Mathlib + Comparator grader.
# Pins exact upstream toolchain, mathlib4 revision, leanprover/comparator, leanprover/lean4export,
# and Zouuup/landrun commits matching eth-sri/matharena configs/competitions/arxivlean/september.yaml
# and arxivmath/scripts/lean/setup_conjecture_runtime.py for 100% offline (--network none --read-only) grading.

FROM python@sha256:12316debbfb86890f6b2d825820612741ba527ad5a44e3902759141d572bfe8f AS landrun-builder

ARG LANDRUN_REV=811cfff51ceaf3d9843708aa6d22e9b84ccac8b4

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    git \
    golang-go \
    && rm -rf /var/lib/apt/lists/*

RUN git clone https://github.com/Zouuup/landrun.git /tmp/landrun \
    && git -C /tmp/landrun checkout --detach "${LANDRUN_REV}" \
    && cd /tmp/landrun \
    && CGO_ENABLED=0 go build -o /usr/local/bin/landrun ./cmd/landrun \
    && rm -rf /tmp/landrun

FROM python@sha256:12316debbfb86890f6b2d825820612741ba527ad5a44e3902759141d572bfe8f

ARG ELAN_VERSION=v4.1.2

ENV DEBIAN_FRONTEND=noninteractive
ENV PYTHONUNBUFFERED=1
ENV ELAN_HOME=/opt/lean-runtime/elan
ENV MATHARENA_LEAN_RUNTIME_ROOT=/opt/lean-runtime
ENV PATH=/opt/lean-runtime/elan/toolchains/leanprover--lean4---v4.34.1/bin:/opt/lean-runtime/elan/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin

RUN apt-get update && apt-get install -y --no-install-recommends \
    bash \
    binutils \
    ca-certificates \
    curl \
    git \
    xz-utils \
    zstd \
    && rm -rf /var/lib/apt/lists/*

RUN curl --fail --location --silent --show-error \
        "https://raw.githubusercontent.com/leanprover/elan/${ELAN_VERSION}/elan-init.sh" \
        -o /tmp/elan-init.sh \
    && sh /tmp/elan-init.sh -y --no-modify-path --default-toolchain none \
    && rm -f /tmp/elan-init.sh

COPY --from=landrun-builder /usr/local/bin/landrun /tmp/landrun-bin
COPY setup_runtime.py /tmp/setup_runtime.py

RUN python3 /tmp/setup_runtime.py /opt/lean-runtime /opt/lean-runtime/elan/bin/elan /tmp/landrun-bin \
    && rm -f /tmp/setup_runtime.py /tmp/landrun-bin \
    && chmod -R a+rX /opt/lean-runtime

COPY script_grader.py /opt/script_grader.py
COPY tool_server.py /opt/tool_server.py
ENTRYPOINT ["python", "/opt/script_grader.py"]
