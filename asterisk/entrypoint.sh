#!/bin/sh
set -e

# Substitute GOIP password into PJSIP config
sed "s|\${GOIP_SIP_PASSWORD}|${GOIP_SIP_PASSWORD}|g" \
    /etc/asterisk/pjsip.conf.template > /etc/asterisk/pjsip.conf

exec asterisk -fvvv
