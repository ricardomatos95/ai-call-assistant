# Asterisk 20 (Ubuntu 24.04 package) with AudioSocket, for callagent phase 3.
FROM ubuntu:24.04
RUN apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      asterisk asterisk-modules gettext-base ca-certificates \
 && rm -rf /var/lib/apt/lists/*
COPY conf/ /opt/callagent/conf/
COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh
EXPOSE 5060/udp 5038/tcp 10000-10049/udp
ENTRYPOINT ["/entrypoint.sh"]
