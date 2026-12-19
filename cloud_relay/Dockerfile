FROM python:3.12-alpine
WORKDIR /app
RUN pip install --no-cache-dir Flask==3.1.2 gunicorn==23.0.0 requests==2.32.3
COPY relay_server.py /app/relay_server.py
ENV RELAY_DATA_DIR=/data
EXPOSE 18095
CMD ["gunicorn", "--bind", "0.0.0.0:18095", "--workers", "2", "--threads", "16", "--timeout", "900", "--keep-alive", "15", "relay_server:app"]
