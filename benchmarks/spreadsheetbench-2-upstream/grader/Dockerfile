# SpreadsheetBench-2 offline deterministic grader image
# (RUCKBReasoning/SpreadsheetBench-2@cc015911452a9940dc397432af34090d61f8013a, MIT).
# Shares identical base + LibreOffice 26.8.1.1 + openpyxl==3.1.5 layers with env/Dockerfile
# for instant cached rebuilds, and adds ONLY the pinned official evaluation/ module + script_grader.py.
FROM python@sha256:12316debbfb86890f6b2d825820612741ba527ad5a44e3902759141d572bfe8f

ARG DEBIAN_FRONTEND=noninteractive
ENV TZ=Etc/UTC
ENV PIP_ROOT_USER_ACTION=ignore
ENV PYTHONUNBUFFERED=1

# Identical LibreOffice runtime layer (BuildKit cache hit with env/Dockerfile).
RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates curl \
        libx11-6 libxinerama1 libxrender1 libxext6 libxrandr2 libxi6 libxcb1 \
        libcairo2 libcups2t64 libdbus-1-3 libglib2.0-0t64 libsm6 libice6 \
        libfreetype6 libfontconfig1 libgl1 libnss3 libnspr4 libxslt1.1 libxml2 \
        fonts-dejavu fonts-liberation \
    && rm -rf /var/lib/apt/lists/*

# Identical pinned LibreOffice 26.8.1.1 layer (BuildKit cache hit with env/Dockerfile).
ARG LO_VERSION=26.8.1
ARG LO_BUILD=26.8.1.1
ARG LO_SHA256_AMD64=30903df3b9f61360d9660cd707de48cd2831469114492a5008ed58a0ac77d044
ARG LO_SHA256_ARM64=1b069c20dd237f6decad3ea02cb02f39fdf458b03d09c2a9facb7b9b71e6a27a
RUN set -eu; \
    case "$(dpkg --print-architecture)" in \
        amd64) LO_DIR=x86_64;  LO_FILE=x86-64;  LO_SHA="${LO_SHA256_AMD64}" ;; \
        arm64) LO_DIR=aarch64; LO_FILE=aarch64; LO_SHA="${LO_SHA256_ARM64}" ;; \
        *) echo "unsupported architecture"; exit 1 ;; \
    esac; \
    NAME="LibreOffice_${LO_BUILD}_Linux_${LO_FILE}_deb.tar.gz"; \
    curl -fL -o /tmp/lo.tgz "https://downloadarchive.documentfoundation.org/libreoffice/old/${LO_BUILD}/deb/${LO_DIR}/${NAME}"; \
    echo "${LO_SHA}  /tmp/lo.tgz" | sha256sum -c -; \
    mkdir /tmp/lo && tar -xzf /tmp/lo.tgz -C /tmp/lo --strip-components=1; \
    dpkg -i /tmp/lo/DEBS/*.deb; \
    rm -rf /tmp/lo /tmp/lo.tgz; \
    LO_HOME="/opt/libreoffice${LO_VERSION%.*}"; \
    ln -s "$LO_HOME/program/soffice" /usr/local/bin/soffice; \
    ln -s "$LO_HOME/program/soffice" /usr/local/bin/libreoffice; \
    soffice --headless --version | grep -q "LibreOffice ${LO_BUILD} "; \
    "$LO_HOME/program/python" -c "import uno; print('pyuno OK')"

# Identical pinned Python spreadsheet stack (BuildKit cache hit with env/Dockerfile).
RUN pip install --no-cache-dir \
        "numpy==2.2.3" \
        "pandas==2.2.3" \
        "xlsxwriter==3.2.3" \
        "tqdm==4.67.1" \
    && pip install --no-cache-dir --upgrade --force-reinstall "openpyxl==3.1.5" "et_xmlfile==2.0.0" \
    && python3 -c "import openpyxl; assert openpyxl.__version__ == '3.1.5', openpyxl.__version__"

# Official SpreadsheetBench-2 evaluation scripts (pinned tarball + SHA-256).
ARG SSB2_COMMIT=cc015911452a9940dc397432af34090d61f8013a
ARG SSB2_TARBALL_SHA256=59dd50efb520ac3d938ea66de3a24bb9244586017e199f984afaa22186df2e8d
RUN python3 -c "import hashlib, tarfile, urllib.request; from pathlib import Path; \
url = 'https://github.com/RUCKBReasoning/SpreadsheetBench-2/archive/${SSB2_COMMIT}.tar.gz'; \
data = urllib.request.urlopen(url, timeout=180).read(); \
got = hashlib.sha256(data).hexdigest(); \
assert got == '${SSB2_TARBALL_SHA256}', f'ssb2 tarball sha256 mismatch: {got}'; \
open('/tmp/ssb2.tgz', 'wb').write(data); \
dest = Path('/opt/ssb2_eval'); dest.mkdir(parents=True, exist_ok=True); \
prefix = 'SpreadsheetBench-2-${SSB2_COMMIT}/evaluation/'; \
keep = ('evaluation.py', 'recalc.py', 'datatables.py', 'open_spreadsheet.py', 'root_failures.py'); \
tf = tarfile.open('/tmp/ssb2.tgz', 'r:gz'); \
[(dest / n).write_bytes(tf.extractfile(prefix + n).read().replace(b'\r\n', b'\n')) for n in keep]; \
tf.close(); \
Path('/tmp/ssb2.tgz').unlink()" \
    && chmod -R a+rX /opt/ssb2_eval

ENV SSB_RECALC_IN_IMAGE=1
ENV HOME=/tmp/lo_home
ENV XDG_CONFIG_HOME=/tmp/xdg_config
ENV XDG_CACHE_HOME=/tmp/xdg_cache
ENV TMPDIR=/tmp

COPY script_grader.py /opt/script_grader.py
ENTRYPOINT ["python", "/opt/script_grader.py"]
