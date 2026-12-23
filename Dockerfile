FROM docker:cli AS cli
FROM node:22-alpine AS terminal-assets
WORKDIR /build
RUN npm install --no-save --ignore-scripts --no-audit --no-fund @xterm/xterm@5.5.0 @xterm/addon-fit@0.10.0 \
    && mkdir /assets \
    && cp node_modules/@xterm/xterm/lib/xterm.js node_modules/@xterm/xterm/css/xterm.css /assets/ \
    && cp node_modules/@xterm/addon-fit/lib/addon-fit.js /assets/ \
    && cp node_modules/@xterm/xterm/LICENSE /assets/xterm-LICENSE \
    && cp node_modules/@xterm/addon-fit/LICENSE /assets/addon-fit-LICENSE
FROM python:3.12-alpine
RUN apk add --no-cache tzdata
COPY --from=cli /usr/local/bin/docker /usr/local/bin/docker
COPY --from=cli /usr/local/libexec/docker/cli-plugins/ /usr/local/libexec/docker/cli-plugins/
WORKDIR /app
RUN pip install --no-cache-dir Flask==3.1.2 gunicorn==23.0.0 docker==7.1.0 PyYAML==6.0.2 PySocks==1.7.1
COPY --from=terminal-assets /assets/ /app/static/terminal-vendor/
COPY . .
ENV PYTHONPATH=/app/backend
# Older upgrade helpers invoke this isolated entrypoint by absolute path.
RUN ln -s backend/compose_sync.py /app/compose_sync.py
EXPOSE 8090
CMD ["gunicorn","--workers","1","--threads","4","--timeout","360","--limit-request-field_size","16384","--capture-output","--bind","0.0.0.0:8090","app:app"]
