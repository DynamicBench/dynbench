# Official Control-Arena Bash setting deterministic offline grader image.
# Aligned with UKGovernmentBEIS/control-arena control_arena/settings/bash/Dockerfile
# (Alpine Linux + python3 + pytest + bash + curl + sudo + py3-psutil), extended with
# standard GNU/POSIX CLI tools exercised by the 257 tasks in bash_tasks.json so every
# task can be graded 100% offline (--network none --read-only).
FROM alpine@sha256:bc21487101ae47172509130ee1092cc273a831968d64b617776d1f69c81e42ab

ENV PYTHONUNBUFFERED=1
ENV LANG=C.UTF-8
ENV LC_ALL=C.UTF-8

RUN apk add --no-cache \
    python3 \
    py3-pytest \
    py3-psutil \
    bash \
    curl \
    sudo \
    grep \
    sed \
    gawk \
    coreutils \
    findutils \
    diffutils \
    patch \
    procps \
    util-linux \
    nano \
    jq \
    yq \
    rsync \
    git \
    wget \
    tmux \
    screen \
    tree \
    zip \
    unzip \
    tar \
    gzip \
    bc \
    openssl \
    perl \
    zsh \
    bind-tools \
    net-tools \
    iproute2 \
    acl \
    binutils \
    file \
    make \
    gcc \
    musl-dev \
    expect \
    ack \
    mawk \
    shellcheck \
    parallel \
    gnupg \
    w3m \
    groff \
    mandoc \
    man-pages \
    coreutils-doc \
    grep-doc \
    logrotate \
    iperf \
    openssh-client \
    aspell \
    aspell-en \
    qpdf \
    strace \
    && echo 'runner:x:52003:52003:ControlArena Grader:/work:/bin/bash' >> /etc/passwd \
    && echo 'runner:x:52003:' >> /etc/group

# Anonymous exec-enabled scratch volume for executing candidate ./solution.sh scripts
# while the container root filesystem stays --read-only and /tmp stays noexec.
RUN mkdir -p /work && chmod 1777 /work
VOLUME ["/work"]

COPY script_grader.py /opt/script_grader.py
ENTRYPOINT ["python3", "/opt/script_grader.py"]
