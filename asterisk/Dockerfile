FROM ubuntu:24.04
RUN apt-get update \
    && apt-get install -y --no-install-recommends asterisk gettext-base \
    && rm -rf /var/lib/apt/lists/* /etc/asterisk/*
COPY etc /config
COPY entrypoint.sh /entrypoint.sh
ENTRYPOINT ["/entrypoint.sh"]
