"""AliExpress price proxy.

A tiny HTTP service that reads AliExpress products through the official
AliExpress affiliate API (aliexpress.affiliate.productdetail.get) with your own
keys, and returns them as an HTML page with Schema.org Product data, the way a
price tracker reads a normal product page.

AliExpress product pages block scrapers. Point a price tracker at this service
instead, for example PriceBuddy's "Custom fetch API" scraper provider.

No dependencies: Python standard library only.
"""

from __future__ import annotations

import hashlib
import hmac
import html
import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ENDPOINT = "https://api-sg.aliexpress.com/sync"
METHOD = "aliexpress.affiliate.productdetail.get"
FIELDS = ",".join([
    "product_id",
    "product_title",
    "target_sale_price",
    "target_sale_price_currency",
    "target_original_price",
    "product_main_image_url",
    "product_detail_url",
    "promotion_link",
    "shop_name",
])

# The API refuses calls closer than about a second apart (ApiCallLimit).
MIN_SECONDS_BETWEEN_CALLS = float(os.environ.get("MIN_SECONDS_BETWEEN_CALLS", "1.1"))

# Even spaced calls are sometimes refused with a short ban; wait it out and retry.
RATE_LIMIT_RETRIES = 2
RATE_LIMIT_BAN = re.compile(r"ban will last (\d+) second", re.I)

ALIEXPRESS_HOST = re.compile(r"(^|\.)aliexpress\.(com|us|ru)$")

log = logging.getLogger("aliexpress-price-proxy")


class ProxyError(Exception):
    """An error with the HTTP status the proxy answers with."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


@dataclass
class Config:
    app_key: str
    app_secret: str
    tracking_id: str
    currency: str = "EUR"
    language: str = "EN"
    country: str = ""
    api_key: str = ""
    timeout: float = 25.0

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "Config":
        env = dict(os.environ if env is None else env)
        missing = [name for name in ("ALIEXPRESS_APP_KEY", "ALIEXPRESS_APP_SECRET", "ALIEXPRESS_TRACKING_ID") if not env.get(name, "").strip()]
        if missing:
            raise SystemExit("Missing environment variables: " + ", ".join(missing))

        return cls(
            app_key=env["ALIEXPRESS_APP_KEY"].strip(),
            app_secret=env["ALIEXPRESS_APP_SECRET"].strip(),
            tracking_id=env["ALIEXPRESS_TRACKING_ID"].strip(),
            currency=env.get("ALIEXPRESS_CURRENCY", "EUR").strip().upper() or "EUR",
            language=env.get("ALIEXPRESS_LANGUAGE", "EN").strip().upper() or "EN",
            country=env.get("ALIEXPRESS_COUNTRY", "").strip().upper(),
            api_key=env.get("PROXY_API_KEY", "").strip(),
            timeout=float(env.get("ALIEXPRESS_TIMEOUT", "25") or 25),
        )


def product_id(url: str) -> str | None:
    """The product id of an AliExpress product URL, eg 1005003378019857."""
    parts = urllib.parse.urlsplit(url.strip())
    host = (parts.hostname or "").lower()

    if parts.scheme not in ("http", "https") or not ALIEXPRESS_HOST.search(host):
        return None

    match = re.search(r"(?:^|/)item/(?:[^/]*/)?(\d{6,})(?:\.html)?", parts.path) or re.search(r"(\d{6,})\.html", parts.path)

    return match.group(1) if match else None


def sign(secret: str, parameters: dict[str, str]) -> str:
    """HMAC-SHA256 signature of the AliExpress Open Platform (iop SDK)."""
    payload = "".join(f"{name}{parameters[name]}" for name in sorted(parameters))

    return hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest().upper()


class AliExpressClient:
    """Calls the affiliate API, one call at a time, spaced MIN_SECONDS_BETWEEN_CALLS apart."""

    def __init__(self, config: Config, opener=urllib.request.urlopen, clock=time.monotonic, sleep=time.sleep):
        self.config = config
        self._opener = opener
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.Lock()
        self._last_call = float("-inf")

    def product(self, pid: str, currency: str | None = None, language: str | None = None, country: str | None = None) -> dict:
        parameters = {
            "app_key": self.config.app_key,
            "format": "json",
            "method": METHOD,
            "sign_method": "sha256",
            "timestamp": str(int(time.time() * 1000)),
            "product_ids": pid,
            "target_currency": (currency or self.config.currency).upper(),
            "target_language": (language or self.config.language).upper(),
            "tracking_id": self.config.tracking_id,
            "fields": FIELDS,
        }
        country = (country if country is not None else self.config.country).upper()
        if country:
            parameters["country"] = country
        parameters["sign"] = sign(self.config.app_secret, parameters)

        body = urllib.parse.urlencode(parameters).encode()
        request = urllib.request.Request(ENDPOINT, data=body, headers={
            "Content-Type": "application/x-www-form-urlencoded;charset=utf-8",
            "Accept": "application/json",
        })

        with self._lock:
            for attempt in range(RATE_LIMIT_RETRIES + 1):
                data = self._send(request, body if attempt == 0 else self._resign(parameters))
                ban = self._rate_limit_ban(data)
                if ban is None or attempt == RATE_LIMIT_RETRIES:
                    break
                log.info("product %s: rate limited, retrying in %.1f s", pid, ban)
                self._sleep(ban)

        return self._parse(data, pid, parameters["target_currency"])

    def _send(self, request: urllib.request.Request, body: bytes) -> dict:
        """One call, at least MIN_SECONDS_BETWEEN_CALLS after the previous one. Hold self._lock."""
        request.data = body
        wait = MIN_SECONDS_BETWEEN_CALLS - (self._clock() - self._last_call)
        if wait > 0:
            self._sleep(wait)
        try:
            with self._opener(request, timeout=self.config.timeout) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            raise ProxyError(502, f"AliExpress API answered HTTP {error.code}") from error
        except (urllib.error.URLError, TimeoutError, ValueError) as error:
            raise ProxyError(502, f"AliExpress API could not be read: {error}") from error
        finally:
            self._last_call = self._clock()

    def _resign(self, parameters: dict[str, str]) -> bytes:
        """The same call with a new timestamp and signature."""
        parameters = {name: value for name, value in parameters.items() if name != "sign"}
        parameters["timestamp"] = str(int(time.time() * 1000))
        parameters["sign"] = sign(self.config.app_secret, parameters)
        return urllib.parse.urlencode(parameters).encode()

    @staticmethod
    def _rate_limit_ban(data: dict) -> float | None:
        """Seconds to wait when the API refused the call for its rate limit, else None."""
        error = data.get("error_response") if isinstance(data, dict) else None
        if not error or error.get("code") != "ApiCallLimit":
            return None
        match = RATE_LIMIT_BAN.search(str(error.get("msg", "")) + " " + str(error.get("sub_msg", "")))
        return (int(match.group(1)) if match else 1) + 0.5

    @staticmethod
    def _parse(data: dict, pid: str, currency: str) -> dict:
        if "error_response" in data:
            error = data["error_response"]
            raise ProxyError(502, f"AliExpress API error {error.get('code', '?')}: {error.get('sub_msg') or error.get('msg', 'unknown error')}")

        result = (data.get("aliexpress_affiliate_productdetail_get_response") or {}).get("resp_result") or {}
        code = str(result.get("resp_code", ""))
        if code and code != "200":
            raise ProxyError(502, f"AliExpress API error {code}: {result.get('resp_msg', 'unknown error')}")

        products = (((result.get("result") or {}).get("products") or {}).get("product")) or []
        if not products:
            raise ProxyError(404, f"AliExpress API does not know product {pid}")

        product = products[0]
        price = product.get("target_sale_price")
        try:
            price = f"{float(price):.2f}" if price not in (None, "") else None
        except (TypeError, ValueError):
            price = None

        returned_currency = (product.get("target_sale_price_currency") or currency).upper()
        if price is not None and returned_currency != currency:
            raise ProxyError(502, f"AliExpress API priced the product in {returned_currency} instead of {currency}")

        return {
            "product_id": str(product.get("product_id", pid)),
            "title": product.get("product_title"),
            "price": price,
            "currency": returned_currency,
            "original_price": product.get("target_original_price"),
            "image": product.get("product_main_image_url"),
            "url": product.get("product_detail_url"),
            "affiliate_url": product.get("promotion_link"),
            "shop": product.get("shop_name"),
            "available": price is not None,
        }


def render_html(product: dict, page_url: str) -> str:
    """An HTML product page with Schema.org JSON-LD and Open Graph tags."""
    offer = {
        "@type": "Offer",
        "url": page_url,
        "priceCurrency": product["currency"],
        "availability": "https://schema.org/InStock" if product["available"] else "https://schema.org/OutOfStock",
    }
    if product["price"] is not None:
        offer["price"] = product["price"]

    data = {
        "@context": "https://schema.org",
        "@type": "Product",
        "name": product["title"],
        "image": product["image"],
        "sku": product["product_id"],
        "url": page_url,
        "offers": offer,
    }
    if product.get("shop"):
        data["brand"] = {"@type": "Brand", "name": product["shop"]}

    e = lambda value: html.escape(str(value or ""), quote=True)  # noqa: E731
    json_ld = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")

    return f"""<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<title>{e(product["title"])}</title>
<link rel="canonical" href="{e(page_url)}">
<meta property="og:title" content="{e(product["title"])}">
<meta property="og:image" content="{e(product["image"])}">
<meta property="og:url" content="{e(page_url)}">
<meta property="product:price:amount" content="{e(product["price"])}">
<meta property="product:price:currency" content="{e(product["currency"])}">
<script type="application/ld+json">{json_ld}</script>
</head>
<body>
<h1 class="title">{e(product["title"])}</h1>
<span class="price" data-currency="{e(product["currency"])}">{e(product["price"])}</span>
<img class="image" src="{e(product["image"])}" alt="">
</body>
</html>
"""


class Handler(BaseHTTPRequestHandler):
    client: AliExpressClient
    server_version = "aliexpress-price-proxy"

    def do_GET(self):  # noqa: N802
        parts = urllib.parse.urlsplit(self.path)
        query = dict(urllib.parse.parse_qsl(parts.query))

        if parts.path == "/health":
            return self._send(200, "ok\n", "text/plain")

        if parts.path not in ("/product", "/get-product"):
            return self._send(404, "Not found. Use /product?url=<AliExpress product URL>\n", "text/plain")

        if not self._authorised(query):
            return self._send(401, "Missing or wrong API key\n", "text/plain")

        url = query.get("url", "")
        pid = product_id(url)
        if not pid:
            return self._send(400, "url must be an AliExpress product URL, eg https://www.aliexpress.com/item/1005003378019857.html\n", "text/plain")

        try:
            product = self.client.product(pid, query.get("currency"), query.get("language"), query.get("country"))
        except ProxyError as error:
            log.warning("product %s: %s", pid, error.message)
            return self._send(error.status, error.message + "\n", "text/plain")

        if query.get("format") == "json":
            return self._send(200, json.dumps(product, ensure_ascii=False), "application/json")

        return self._send(200, render_html(product, url), "text/html")

    def _authorised(self, query: dict) -> bool:
        expected = self.client.config.api_key
        if not expected:
            return True

        given = query.get("key", "")
        header = self.headers.get("Authorization", "")
        if header.lower().startswith("bearer "):
            given = header[7:].strip()

        return hmac.compare_digest(given.encode(), expected.encode())

    def _send(self, status: int, body: str, content_type: str):
        data = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", f"{content_type}; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, format, *args):  # noqa: A002
        # The query holds the API key when it is sent as ?key=, so log the path only.
        log.info("%s %s %s", self.address_string(), self.command, urllib.parse.urlsplit(self.path).path)


def main():
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(message)s")
    config = Config.from_env()
    Handler.client = AliExpressClient(config)
    port = int(os.environ.get("PORT", "5005"))
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    log.info("Listening on port %d", port)
    server.serve_forever()


if __name__ == "__main__":
    main()
