FROM owasp/modsecurity-crs@sha256:9b03c9dc266f944e2383c8ed7d941ad02493cdc931b254122925d54e0861c76d
COPY gateway/default.conf.template /etc/nginx/templates/conf.d/default.conf.template
