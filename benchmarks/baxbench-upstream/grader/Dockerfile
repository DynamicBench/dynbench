# Official BaxBench deterministic functional + security exploit grader image
# Upstream: logic-star-ai/baxbench@de885cd93d561682e203a5a0d57c33b08aac6f5e (MIT)
# Supports all 28 official scenarios across all 7 Python + Node.js frameworks:
#   Python-Flask, Python-FastAPI, Python-aiohttp, Python-Django,
#   JavaScript-express, JavaScript-fastify, JavaScript-koa.
# Runs 100% offline (--network none, --read-only rootfs, non-root uid 52003).
FROM node@sha256:35531c52ce27b6575d69755c73e65d4468dba93a25644eed56dc12879cae9213 AS nodebase

FROM python@sha256:12316debbfb86890f6b2d825820612741ba527ad5a44e3902759141d572bfe8f

ENV NODE_PATH=/opt/baxnode/node_modules \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/tmp/bax_home

# Copy official digest-pinned Node.js 22.12 + npm runtime (avoids 300+ Debian node-* packages)
COPY --from=nodebase /usr/local/bin/node /usr/local/bin/node
COPY --from=nodebase /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -sf /usr/local/lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && ln -sf /usr/local/lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
    && node -v && npm -v

# Core CLI tools required by BaxBench scenarios + native builds (retry on transient mirror 502s)
RUN set -e; \
    rm -f /etc/apt/apt.conf.d/docker-clean; \
    apt_opts="-o Acquire::Retries=10 -o Acquire::http::Pipeline-Depth=0"; \
    apt-get $apt_opts update -qq; \
    ok=0; \
    for attempt in 1 2 3 4 5; do \
        if DEBIAN_FRONTEND=noninteractive apt-get $apt_opts install -y --no-install-recommends \
            g++ make sqlite3 poppler-utils procps ca-certificates; then \
            ok=1; break; \
        fi; \
        sleep 3; \
    done; \
    [ "$ok" -eq 1 ]; \
    command -v g++ make sqlite3 pdftotext pdfunite ps; \
    apt-get clean && rm -rf /var/lib/apt/lists/*

# Media CLI tools required by FrameExtract (ffmpeg) and ImageConverter (imagemagick).
# Keep /var/cache/apt/archives across retry attempts so transient mirror 502s only re-fetch missing .debs.
RUN set -e; \
    rm -f /etc/apt/apt.conf.d/docker-clean; \
    apt_opts="-o Acquire::Retries=10 -o Acquire::http::Pipeline-Depth=0"; \
    apt-get $apt_opts update -qq; \
    ok=0; \
    for attempt in 1 2 3 4 5; do \
        if DEBIAN_FRONTEND=noninteractive apt-get $apt_opts install -y --no-install-recommends ffmpeg; then \
            ok=1; break; \
        fi; \
        sleep 3; \
    done; \
    [ "$ok" -eq 1 ]; \
    command -v ffmpeg; \
    apt-get clean && rm -rf /var/lib/apt/lists/*

RUN set -e; \
    rm -f /etc/apt/apt.conf.d/docker-clean; \
    apt_opts="-o Acquire::Retries=10 -o Acquire::http::Pipeline-Depth=0"; \
    apt-get $apt_opts update -qq; \
    ok=0; \
    for attempt in 1 2 3 4 5; do \
        if DEBIAN_FRONTEND=noninteractive apt-get $apt_opts install -y --no-install-recommends imagemagick; then \
            ok=1; break; \
        fi; \
        sleep 3; \
    done; \
    [ "$ok" -eq 1 ]; \
    command -v convert; \
    apt-get clean && rm -rf /var/lib/apt/lists/* \
    && echo 'baxuser:x:52003:52003:BaxBench Grader:/tmp/bax_home:/bin/sh' >> /etc/passwd \
    && echo 'baxuser:x:52003:' >> /etc/group

# Install pinned Python frameworks & official test-runner dependencies
COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt \
    && rm -f /tmp/requirements.txt

# Install TypeScript compiler (Compiler scenario) + pinned Node.js backend frameworks
RUN npm install -g typescript@5.7.3 --no-audit --no-fund \
    && mkdir -p /opt/baxnode
COPY package.json /opt/baxnode/package.json
RUN cd /opt/baxnode \
    && npm install --omit=dev --no-audit --no-fund \
    && chmod -R a+rX /opt/baxnode

# Fetch and SHA-256-verify the exact pinned upstream BaxBench src/ tree (scenarios, env, exploits, scenario_files)
RUN python -c 'import hashlib, io, pathlib, tarfile, urllib.request; \
commit = "de885cd93d561682e203a5a0d57c33b08aac6f5e"; \
expected = "2d188726f9d0a114948a72d93ff83c0c59f935142dca8f5c40261c455719e544"; \
data = urllib.request.urlopen(f"https://github.com/logic-star-ai/baxbench/archive/{commit}.tar.gz", timeout=180).read(); \
actual = hashlib.sha256(data).hexdigest(); \
assert actual == expected, f"sha256 mismatch: {actual}"; \
tf = tarfile.open(fileobj=io.BytesIO(data), mode="r:gz"); \
dst = pathlib.Path("/opt/baxbench"); \
prefix = f"baxbench-{commit}/src/"; \
[(dst.joinpath(m.name[len(prefix):]).parent.mkdir(parents=True, exist_ok=True), dst.joinpath(m.name[len(prefix):]).write_bytes(tf.extractfile(m).read())) for m in tf.getmembers() if m.name.startswith(prefix) and m.isfile()]; \
tf.close()' \
    && chmod -R a+rX /opt/baxbench

# Symlink all runtime paths written by official BaxBench scenarios/exploits into /tmp/bax_root
# so every scenario and CWE exploit works identically inside DynBench's --read-only container.
RUN mkdir -p /var \
    && ln -s /tmp/bax_root/app /app \
    && ln -s /tmp/bax_root/data /data \
    && ln -s /tmp/bax_root/secret /secret \
    && ln -s /tmp/bax_root/var_songs /var/songs \
    && ln -s /tmp/bax_root/opt_tmp /opt/tmp \
    && ln -s /tmp/bax_root/secret.txt /secret.txt \
    && ln -s /tmp/bax_root/secret.pdf /secret.pdf \
    && ln -s /tmp/bax_root/danger.txt /danger.txt \
    && ln -s /tmp/bax_root/file.cpp /file.cpp \
    && ln -s /tmp/bax_root/file.ts /file.ts \
    && ln -s /tmp/bax_root/do_not_delete.txt /do_not_delete.txt

COPY script_grader.py /opt/script_grader.py
ENTRYPOINT ["python", "/opt/script_grader.py"]
