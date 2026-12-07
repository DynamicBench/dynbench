# MLE-Bench offline ML engineering sandbox (openai/mle-bench@507f92e1138bb6e40dac5c6ee7a6758e6424bf97, MIT).
# Zero-leak agent image: pinned Python ML stack + validate_submission helper.
# NEVER contains held-out private test labels or grading scripts.
FROM python@sha256:12316debbfb86890f6b2d825820612741ba527ad5a44e3902759141d572bfe8f

ARG DEBIAN_FRONTEND=noninteractive
ENV TZ=Etc/UTC
ENV PIP_ROOT_USER_ACTION=ignore
ENV PYTHONUNBUFFERED=1
ENV OPENBLAS_NUM_THREADS=2
ENV OMP_NUM_THREADS=2

RUN apt-get update && apt-get install -y --no-install-recommends \
        libgomp1 \
    && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir \
        "numpy==2.2.3" \
        "pandas==2.2.3" \
        "scipy==1.15.2" \
        "scikit-learn==1.6.1" \
        "lightgbm==4.6.0" \
        "xgboost==2.1.4" \
    && python3 -c "import numpy, pandas, scipy, sklearn, lightgbm, xgboost; print('MLE stack OK')"

COPY validate_submission /usr/local/bin/validate_submission
RUN chmod 755 /usr/local/bin/validate_submission

WORKDIR /workspace
