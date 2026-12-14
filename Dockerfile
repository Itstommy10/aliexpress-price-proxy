FROM python:3.13-alpine

LABEL org.opencontainers.image.title="aliexpress-price-proxy" \
      org.opencontainers.image.description="Reads AliExpress products through the official affiliate API and serves them as Schema.org product pages for price trackers" \
      org.opencontainers.image.licenses="MIT"

ENV PYTHONUNBUFFERED=1 PORT=5005
WORKDIR /app
COPY app/proxy.py /app/proxy.py
RUN adduser -D -H proxy
USER proxy
EXPOSE 5005
HEALTHCHECK --interval=60s --timeout=5s CMD wget -qO- "http://127.0.0.1:${PORT}/health" >/dev/null || exit 1
CMD ["python", "/app/proxy.py"]
