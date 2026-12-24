FROM python:3.13-alpine3.24@sha256:9ef1a599f863231c3d91e941389bfdc4a2d6070557243d54df1a4e57015b960e
RUN apk add --no-cache openssl=3.5.10-r0 libcrypto3=3.5.10-r0 libssl3=3.5.10-r0 \
    curl=8.23.0-r0 libcurl=8.23.0-r0 nginx=1.30.8-r2 \
    && addgroup -S -g 10001 rendiconti \
    && adduser -S -D -H -u 10001 -G rendiconti rendiconti
WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir --require-hashes --only-binary=:all: -r requirements.txt
COPY bootstrap.py server.py xls_reader.py lan_https.py lan-nginx.conf index.html app.js style.css ponte-termico.js ./
EXPOSE 8099 8443
COPY mobile.py mobile_tls.py mobile-nginx.conf ./
CMD ["python3", "-I", "-B", "-u", "/app/bootstrap.py"]
