# CI-only fixture. Both targets build on the runner, never pushed.
ARG SUITE=noble
FROM ubuntu:22.04@sha256:f8094bc50f643efc04935a4bc01e4050c7e117cfaefc6653c8215aa876f7762f AS jammy
FROM ubuntu:24.04@sha256:541f4bc68ba6724c7bbf055e3f8e9fd1be134f690a5521a22e7904249ed82f09 AS noble
FROM ${SUITE}
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        openssh-server python3 sudo passwd && rm -rf /var/lib/apt/lists/* && \
    rm -f /etc/ssh/ssh_host_* && mkdir -p /run/sshd
COPY appliance.sh /opt/fixture/
COPY midclt.py /opt/fixture/
COPY check_policy.py /opt/fixture/
RUN chmod 755 /opt/fixture/appliance.sh /opt/fixture/midclt.py && chmod 644 /opt/fixture/check_policy.py
ENTRYPOINT ["/opt/fixture/appliance.sh"]
