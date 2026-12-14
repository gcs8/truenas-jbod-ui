# CI-only fixture. Both targets build on the runner, never pushed.
ARG SUITE=noble
FROM ubuntu:22.04@sha256:b000e69a50ff940390233025e7a337fb8469b509e2334fa4d018ac30f3e18cdb AS jammy
FROM ubuntu:24.04@sha256:168a88cc61bdd95c8f871e3903d4e0a525e340c2b28a70dadd6d1503ecc7c391 AS noble
FROM ${SUITE}
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        openssh-server python3 sudo passwd && rm -rf /var/lib/apt/lists/* && \
    rm -f /etc/ssh/ssh_host_* && mkdir -p /run/sshd
COPY appliance.sh /opt/fixture/
COPY midclt.py /opt/fixture/
COPY check_policy.py /opt/fixture/
RUN chmod 755 /opt/fixture/appliance.sh /opt/fixture/midclt.py && chmod 644 /opt/fixture/check_policy.py
ENTRYPOINT ["/opt/fixture/appliance.sh"]
