# Android-x86 QEMU ランタイム
# Android-x86 ISO を QEMU/KVM で起動する。VNC操作は通常VMと同一。
# ISO 自体は容量のためイメージに含めず、docker-compose で volume マウントする。
FROM ubuntu:24.04

ARG PACKAGE_REFRESH=manual
RUN : "$PACKAGE_REFRESH" && apt-get update && apt-get upgrade -y --no-install-recommends \
    && apt-get install -y --no-install-recommends \
    qemu-system-x86 \
    qemu-utils \
    dosfstools \
    mtools \
    e2fsprogs \
    adb \
    netcat-openbsd \
    && rm -rf /var/lib/apt/lists/*

RUN mkdir -p /android

COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

ENV ANDROID_ISO=/android/boot.iso \
    ANDROID_MEMORY=2048 \
    ANDROID_CPUS=4 \
    ANDROID_VNC_PORT=5900

EXPOSE 5900
HEALTHCHECK --interval=10s --retries=3 --timeout=5s --start-period=10m \
    CMD ["/entrypoint.sh", "healthcheck"]

ENTRYPOINT ["/entrypoint.sh"]
