FROM andrius/asterisk:22

USER root

# Install core sound files (English)
COPY sounds-en-gsm.tar.gz /tmp/sounds-en-gsm.tar.gz
RUN mkdir -p /var/lib/asterisk/sounds/en && \
    cd /var/lib/asterisk/sounds/en && \
    tar xzf /tmp/sounds-en-gsm.tar.gz && \
    rm /tmp/sounds-en-gsm.tar.gz && \
    chown -R asterisk:asterisk /var/lib/asterisk/sounds

COPY pjsip.conf.template /etc/asterisk/pjsip.conf.template
COPY extensions.conf /etc/asterisk/extensions.conf
COPY modules.conf /etc/asterisk/modules.conf
COPY rtp.conf /etc/asterisk/rtp.conf
COPY logger.conf /etc/asterisk/logger.conf
COPY entrypoint.sh /entrypoint.sh

RUN chmod +x /entrypoint.sh && \
    chown asterisk:asterisk /etc/asterisk/pjsip.conf.template

USER asterisk

EXPOSE 5060/udp
EXPOSE 10000-10099/udp

ENTRYPOINT ["/entrypoint.sh"]
