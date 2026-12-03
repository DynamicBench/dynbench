# GAIA2 multi-app agent sandbox backed by Meta's official gaia2-cli & gaia2-core
# (facebookresearch/meta-agents-research-environments@a9fd2edccb4bc7e22fbf45c8482a5fef30a2a5a4, MIT)
# and the pinned public gaia2_filesystem backing store
# (meta-agents-research-environments/gaia2_filesystem@132e26376f5e963bb59f64bcccdd02188cb08dee).
FROM python@sha256:12316debbfb86890f6b2d825820612741ba527ad5a44e3902759141d572bfe8f

ENV PIP_ROOT_USER_ACTION=ignore
ENV PYTHONUNBUFFERED=1
ENV GAIA2_FS_BACKING_DIR=/opt/gaia2_filesystem

ARG ARE_COMMIT=a9fd2edccb4bc7e22fbf45c8482a5fef30a2a5a4
ARG ARE_TARBALL_SHA256=27c321b1507f6019625f2d18947120fd4484f8450c20d83b8fea1eeed591aca4
ARG FS_REVISION=132e26376f5e963bb59f64bcccdd02188cb08dee

RUN pip install --no-cache-dir \
        click==8.1.8 \
        jinja2==3.1.6 \
        pydantic==2.10.6 \
    && python -c "import hashlib, tarfile, urllib.request; \
url = f'https://github.com/facebookresearch/meta-agents-research-environments/archive/${ARE_COMMIT}.tar.gz'; \
data = urllib.request.urlopen(url, timeout=180).read(); \
got = hashlib.sha256(data).hexdigest(); \
assert got == '${ARE_TARBALL_SHA256}', f'ARE tarball sha256 mismatch: {got}'; \
open('/tmp/are.tar.gz', 'wb').write(data); \
tarfile.open('/tmp/are.tar.gz', 'r:gz').extractall('/tmp/are')" \
    && pip install --no-cache-dir --no-deps \
        "/tmp/are/meta-agents-research-environments-${ARE_COMMIT}/gaia2-cli/core" \
        "/tmp/are/meta-agents-research-environments-${ARE_COMMIT}/gaia2-cli/cli" \
    && rm -rf /tmp/are /tmp/are.tar.gz \
    && mkdir -p /workspace && ln -s /tmp/attachments /workspace/attachments

COPY download_fs.py /tmp/download_fs.py
RUN pip install --no-cache-dir huggingface-hub==0.33.4 \
    && python /tmp/download_fs.py "${FS_REVISION}" /opt/gaia2_filesystem \
    && chmod -R a+rX /opt/gaia2_filesystem \
    && pip uninstall -y huggingface-hub filelock fsspec tqdm hf-xet \
    && rm -rf /root/.cache/huggingface /tmp/download_fs.py /tmp/*

COPY tool_server.py /opt/tool_server.py
ENTRYPOINT ["python", "/opt/tool_server.py"]
