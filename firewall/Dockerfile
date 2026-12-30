FROM alpine:3.22
RUN apk add --no-cache iptables iptables-legacy
COPY run.sh /run.sh
HEALTHCHECK --interval=5s --timeout=3s --retries=6 CMD test -n "$(find /tmp/ok -mmin -2 2>/dev/null)"
CMD ["sh", "/run.sh"]
