# Headless KVM Android API 33 (Pixel 6) emulator runtime for AndroidWorld.
# Layers Android SDK commandlinetools, platform-tools, emulator, and
# system-images;android-33;google_apis;x86_64 onto DynBench's digest-pinned
# ghcr.io/dynamicbench/base-android-emulator skeleton image.
FROM ghcr.io/dynamicbench/base-android-emulator@sha256:13c1d9a657b15b3d08136555c5873866a44ff5efb6a05fdde4c231de7bde9f37

ENV DEBIAN_FRONTEND=noninteractive
ENV ANDROID_HOME=/opt/android-sdk
ENV ANDROID_SDK_ROOT=/opt/android-sdk
ENV ANDROID_AVD_HOME=/opt/android-avd
ENV AVD_NAME=Pixel_6_API_33
ENV PATH=/opt/android-sdk/cmdline-tools/latest/bin:/opt/android-sdk/platform-tools:/opt/android-sdk/emulator:${PATH}

# Pinned Android SDK Command-Line Tools (Linux, rev 11076708).
ARG CMDLINE_TOOLS_ZIP=commandlinetools-linux-11076708_latest.zip
ARG CMDLINE_TOOLS_URL=https://dl.google.com/android/repository/${CMDLINE_TOOLS_ZIP}
ARG CMDLINE_TOOLS_SHA256=2d2d50857e4eb553af5a6dc3ad507a17adf43d115264b1afc116f95c92e5e258

RUN apt-get update && apt-get install -y --no-install-recommends \
    socat \
    libfontconfig1 \
    libfreetype6 \
    libx11-6 \
    libxcb-cursor0 \
    libxcomposite1 \
    libxdamage1 \
    libxext6 \
    libxfixes3 \
    libxi6 \
    libxkbcommon0 \
    libxrender1 \
    libxtst6 \
    && rm -rf /var/lib/apt/lists/*

RUN mkdir -p /opt/android-sdk/cmdline-tools /opt/android-avd /var/cache/dynbench/avd \
    && curl --fail --location --silent --show-error "${CMDLINE_TOOLS_URL}" -o /tmp/cmdline-tools.zip \
    && echo "${CMDLINE_TOOLS_SHA256}  /tmp/cmdline-tools.zip" | sha256sum -c - \
    && unzip -q /tmp/cmdline-tools.zip -d /tmp/cmdline-tools \
    && mv /tmp/cmdline-tools/cmdline-tools /opt/android-sdk/cmdline-tools/latest \
    && rm -rf /tmp/cmdline-tools /tmp/cmdline-tools.zip

RUN yes | sdkmanager --sdk_root="${ANDROID_SDK_ROOT}" --licenses >/dev/null \
    && sdkmanager --sdk_root="${ANDROID_SDK_ROOT}" --install \
        "platform-tools" \
        "emulator" \
        "platforms;android-33" \
        "system-images;android-33;google_apis;x86_64" \
    && echo "no" | avdmanager create avd \
        --force \
        --name "${AVD_NAME}" \
        --package "system-images;android-33;google_apis;x86_64" \
        --device "pixel_6" \
    && printf '\nhw.lcd.width=1080\nhw.lcd.height=2400\nhw.lcd.density=420\nhw.ramSize=4096\nhw.keyboard=yes\ndisk.dataPartition.size=8192M\n' \
        >> "/opt/android-avd/${AVD_NAME}.avd/config.ini"

COPY entrypoint.sh /usr/local/bin/androidworld-avd-entrypoint.sh
RUN chmod +x /usr/local/bin/androidworld-avd-entrypoint.sh

EXPOSE 5554 5555 8554
ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/androidworld-avd-entrypoint.sh"]
