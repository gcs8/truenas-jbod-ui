# CI-only fixture. Both targets build on the runner, never pushed.
ARG SUITE=noble
FROM ubuntu:26.04@sha256:a8417def3fc37c2d8cf513fe69ef871d415a45a27847779fae461c5047710edd AS jammy
FROM ubuntu:26.04@sha256:a8417def3fc37c2d8cf513fe69ef871d415a45a27847779fae461c5047710edd AS noble
FROM ${SUITE}
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        openssh-server python3 sudo passwd && rm -rf /var/lib/apt/lists/* && \
    rm -f /etc/ssh/ssh_host_* && mkdir -p /run/sshd
COPY appliance.sh /opt/fixture/
COPY midclt.py /opt/fixture/
COPY check_policy.py /opt/fixture/
RUN chmod 755 /opt/fixture/appliance.sh /opt/fixture/midclt.py && chmod 644 /opt/fixture/check_policy.py
ENTRYPOINT ["/opt/fixture/appliance.sh"]
