# OSWorld's Ubuntu guest as a container: no VM, native architecture, any Docker host.
# Each step follows desktop_env/server/README.md of OSWorld at the commit pinned in the catalog
# (section names in comments). Differences from the official VM image are listed in README.md and
# checked by the OSWorld controls (negative and oracle) before the backend is used for scores.
ARG UBUNTU=ubuntu:22.04
FROM ${UBUNTU}
ARG OSWORLD_COMMIT=044bc33901cb893808e3f91ebc9a17ed8e54b44c
ARG APT_MIRROR=
# Only the GitHub clone needs a proxy on restricted networks; apt and pip go direct.
ARG GIT_PROXY=
ARG PIP_INDEX_URL=https://pypi.org/simple
ENV DEBIAN_FRONTEND=noninteractive TZ=Etc/UTC LANG=en_US.UTF-8 \
    PIP_INDEX_URL=${PIP_INDEX_URL} PIP_RETRIES=10 PIP_DEFAULT_TIMEOUT=120

RUN if [ -n "$APT_MIRROR" ]; then sed -i -e "s#http://ports.ubuntu.com/ubuntu-ports#$APT_MIRROR/ubuntu-ports#g" \
      -e "s#http://archive.ubuntu.com/ubuntu#$APT_MIRROR/ubuntu#g" /etc/apt/sources.list; fi

# Slow or flaky networks: retry and wait instead of skipping indexes ("Ign").
RUN printf 'Acquire::Retries "10";\nAcquire::http::Timeout "120";\nAcquire::https::Timeout "120";\n' > /etc/apt/apt.conf.d/80retries

# "How to install Ubuntu Desktop": GNOME on Xorg. systemd is PID 1 so gsettings/timedatectl/pactl behave as in the VM.
RUN apt-get update && apt-get install -y --no-install-recommends \
      systemd systemd-sysv dbus dbus-x11 dbus-user-session sudo locales tzdata ca-certificates curl wget git \
      xdg-user-dirs yaru-theme-icon yaru-theme-gtk yaru-theme-sound ubuntu-settings ubuntu-wallpapers bc \
      gnome-shell gnome-session ubuntu-session yaru-theme-gnome-shell gnome-control-center gnome-terminal nautilus \
      gnome-settings-daemon gsettings-desktop-schemas fonts-ubuntu \
      gnome-shell-extension-ubuntu-dock gnome-shell-extension-desktop-icons-ng policykit-1 \
      xserver-xorg-core xserver-xorg-video-dummy xserver-xorg-input-libinput x11-xserver-utils \
      x11vnc pulseaudio pulseaudio-utils dconf-cli \
      python3 python3-pip python3-tk python3-dev python-is-python3 \
      gnome-screenshot wmctrl ffmpeg socat xclip xdotool \
      at-spi2-core python3-pyatspi python3-evdev build-essential \
      thunderbird \
    && locale-gen en_US.UTF-8 \
    && rm -rf /var/lib/apt/lists/*
# "System Service Management": no automatic updates (absent packages are fine; install failures above are not).
RUN apt-get purge -y unattended-upgrades update-notifier 2>/dev/null; true

# "Account Credentials": user/password with sudo.
RUN useradd -m -u 1000 -s /bin/bash user && echo 'user:password' | chpasswd && usermod -aG sudo,audio,video user \
    && mkdir -p /var/lib/systemd/linger && touch /var/lib/systemd/linger/user \
    && su user -c 'xdg-user-dirs-update --force' \
    && su user -c 'mkdir -p ~/Desktop ~/Documents ~/Downloads ~/Music ~/Pictures ~/Public ~/Templates ~/Videos'
# Lingering starts systemd's per-user manager at boot, which owns the real session bus at /run/user/1000/bus
# (dbus-user-session), as on the official VM; gsettings/dconf writes persist through it.

# "Display Configuration" / "Screen Resolution": dummy Xorg driver at 1920x1080 on :0.
COPY rootfs/ /

# "Set up the OSWorld server service in VM": the same main.py, pyxcursor.py, screen_recording.py.
RUN git ${GIT_PROXY:+-c http.proxy=$GIT_PROXY} clone --filter=blob:none https://github.com/xlang-ai/OSWorld /tmp/osworld \
    && git -C /tmp/osworld checkout -q ${OSWORLD_COMMIT} \
    && mkdir -p /home/user/server && cp /tmp/osworld/desktop_env/server/main.py /tmp/osworld/desktop_env/server/pyxcursor.py \
       /tmp/osworld/desktop_env/server/screen_recording.py /tmp/osworld/desktop_env/server/requirements.txt /home/user/server/ \
    && rm -rf /tmp/osworld && chown -R user:user /home/user/server
# pywinauto is Windows-only and pynput's Apple-Silicon PR branch is not needed on Linux; the rest as pinned upstream.
RUN grep -vE '^(pywinauto|git\+)' /home/user/server/requirements.txt > /tmp/req.txt \
    && python3 -m pip install --no-cache-dir -r /tmp/req.txt pynput pyastpi2 || python3 -m pip install --no-cache-dir -r /tmp/req.txt pynput

# "Software Configuration": keyring stub so apps do not prompt.
RUN mkdir -p /home/user/.local/share/keyrings && touch /home/user/.local/share/keyrings/login.keyring \
    && chown -R user:user /home/user/.local

RUN systemctl enable xorg-dummy.service osworld-session.service osworld_server.service x11vnc.service \
    && systemctl mask getty@tty1.service
# gnome-shell needs systemd-logind (it runs in this privileged container); the session is created by pam_systemd.

EXPOSE 5000 5900
STOPSIGNAL SIGRTMIN+3
CMD ["/sbin/init"]
