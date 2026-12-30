# The gateway with everything it needs inside, for Fargate, where it can't
# share files with the other containers.
FROM kasmweb/chromium:1.18.0-rolling-weekly AS viewer
USER root
RUN mkdir /viewer && cd /usr/share/kasmvnc/www && cp -R app assets core *.html *.js package.json /viewer/ && chmod -R a+rX /viewer

FROM owasp/modsecurity-crs@sha256:9b03c9dc266f944e2383c8ed7d941ad02493cdc931b254122925d54e0861c76d
COPY --from=viewer /viewer /viewer
COPY gateway/default.conf.template /etc/nginx/templates/conf.d/default.conf.template
