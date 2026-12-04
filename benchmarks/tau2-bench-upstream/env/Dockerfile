# tau2-bench Telecom solo-mode sandbox backed by Sierra's official tau2 package
# (sierra-research/tau2-bench@768f3d8fe8528b4f32a5096f9ed008ae50f48ead, MIT).
FROM python@sha256:12316debbfb86890f6b2d825820612741ba527ad5a44e3902759141d572bfe8f

ENV PIP_ROOT_USER_ACTION=ignore
ENV PYTHONUNBUFFERED=1
ENV TAU2_DATA_DIR=/opt/tau2_data

ARG TAU2_COMMIT=768f3d8fe8528b4f32a5096f9ed008ae50f48ead
ARG TAU2_TARBALL_SHA256=cd247f592114c9b9192a94f847987a69a07a62fa7520e593668f30d99189bf18

RUN pip install --no-cache-dir \
        "pydantic==2.12.5" \
        "toml==0.10.2" \
        "docstring-parser==0.16" \
        "loguru==0.7.3" \
        "deepdiff==8.4.2" \
        "addict==2.4.0" \
        "numpy==2.2.3" \
        "PyYAML==6.0.2" \
        "python-dotenv==1.0.1" \
        "tenacity==9.0.0" \
    && python -c "import hashlib, shutil, tarfile, urllib.request; from pathlib import Path; \
url = f'https://github.com/sierra-research/tau2-bench/archive/${TAU2_COMMIT}.tar.gz'; \
data = urllib.request.urlopen(url, timeout=180).read(); \
got = hashlib.sha256(data).hexdigest(); \
assert got == '${TAU2_TARBALL_SHA256}', f'tau2 tarball sha256 mismatch: {got}'; \
open('/tmp/tau2.tar.gz', 'wb').write(data); \
prefix = 'tau2-bench-${TAU2_COMMIT}'; \
keep_data = { \
    f'{prefix}/data/tau2/domains/telecom/db.toml', \
    f'{prefix}/data/tau2/domains/telecom/user_db.toml', \
    f'{prefix}/data/tau2/domains/telecom/main_policy_solo.md', \
    f'{prefix}/data/tau2/domains/telecom/tech_support_manual.md', \
    f'{prefix}/data/tau2/domains/telecom/main_policy.md', \
    f'{prefix}/data/tau2/domains/telecom/tech_support_workflow.md', \
    f'{prefix}/data/tau2/domains/telecom/tech_support_workflow_solo.md', \
}; \
tf = tarfile.open('/tmp/tau2.tar.gz', 'r:gz'); \
members = [m for m in tf.getmembers() if m.name.startswith(f'{prefix}/src/tau2/') or m.name in keep_data or m.name in {f'{prefix}/pyproject.toml', f'{prefix}/README.md'}]; \
tf.extractall('/tmp/tau2_src', members=members); \
tf.close(); \
src_root = Path(f'/tmp/tau2_src/{prefix}'); \
shutil.copytree(src_root / 'data', Path('/opt/tau2_data')); \
shutil.copytree(src_root / 'src' / 'tau2', Path('/usr/local/lib/python3.12/site-packages/tau2')); \
shutil.rmtree('/tmp/tau2_src'); \
Path('/tmp/tau2.tar.gz').unlink()" \
    && chmod -R a+rX /opt/tau2_data /usr/local/lib/python3.12/site-packages/tau2

COPY tool_server.py /opt/tool_server.py
ENTRYPOINT ["python", "/opt/tool_server.py"]
