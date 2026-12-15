# AliExpress price proxy

A small self-hosted service that reads AliExpress products through the
**official AliExpress affiliate API**, with your own keys, and returns each one
as a plain HTML page with [Schema.org](https://schema.org/Product) product data.

AliExpress product pages block scrapers and price trackers. Point your price
tracker at this service instead: it gets the title, price, currency and image
from the API and serves them in a form any Schema.org reader understands.

- One small container, Python standard library only.
- Each install uses its own AliExpress keys. Nothing is shared.
- Calls are queued about a second apart, because the API refuses calls closer
  than that.
- Made for [PriceBuddy](https://github.com/jez500/pricebuddy)'s
  **Custom fetch API** scraper provider, but works with any tool that can read a
  URL and parse Schema.org JSON-LD.

## What you need

An app on the [AliExpress Open Platform](https://openservice.aliexpress.com/)
with the affiliate API, and from it:

| Value | Where to find it |
|---|---|
| App key | App overview on the Open Platform |
| App secret | App overview on the Open Platform |
| Tracking ID | [AliExpress Portals](https://portals.aliexpress.com/), Tracking ID page |

No access token or OAuth is needed: the affiliate product API only needs these
three values.

## Run it

```bash
cp .env.example .env    # then fill in your keys
docker compose up -d
```

Or with `docker run`:

```bash
docker run -d --name aliexpress-proxy -p 5005:5005 \
  -e ALIEXPRESS_APP_KEY=... -e ALIEXPRESS_APP_SECRET=... -e ALIEXPRESS_TRACKING_ID=... \
  ghcr.io/itstommy10/aliexpress-price-proxy:latest
```

Check it:

```bash
curl "http://localhost:5005/product?format=json&url=https://www.aliexpress.com/item/1005003378019857.html"
```

### Settings

| Variable | Default | What it does |
|---|---|---|
| `ALIEXPRESS_APP_KEY` | (required) | Your app key. |
| `ALIEXPRESS_APP_SECRET` | (required) | Your app secret. |
| `ALIEXPRESS_TRACKING_ID` | (required) | Your affiliate tracking ID. |
| `ALIEXPRESS_CURRENCY` | `EUR` | Currency of the prices, eg `USD`, `GBP`. |
| `ALIEXPRESS_LANGUAGE` | `EN` | Language of the titles, eg `IT`, `DE`. |
| `ALIEXPRESS_COUNTRY` | empty | Ship-to country (two letters, eg `IT`). Prices and availability can differ by country. |
| `PROXY_API_KEY` | empty | When set, every request must send it as `?key=...` or `Authorization: Bearer ...`. Set it if the port is reachable by others. |
| `ALIEXPRESS_TIMEOUT` | `25` | Seconds to wait for the API. |
| `PORT` | `5005` | Port the service listens on. |

## Endpoints

| Request | Answer |
|---|---|
| `GET /product?url=<AliExpress product URL>` | HTML page with Schema.org `Product` JSON-LD, Open Graph tags and plain `.title` / `.price` / `.image` elements. |
| `GET /product?url=...&format=json` | The same data as JSON. |
| `GET /health` | `ok` |

`/get-product` is an alias of `/product`. Optional query params `currency`,
`language` and `country` override the defaults for one request.

| Status | Meaning |
|---|---|
| 200 | Product read. A product with no price is marked `OutOfStock`. |
| 400 | The `url` is not an AliExpress product URL. |
| 401 | `PROXY_API_KEY` is set and the request did not send it. |
| 404 | The API does not know the product (removed, or not in the affiliate program). |
| 502 | The API refused the call or could not be reached. |

## Use it with PriceBuddy

PriceBuddy 1.1.3 and later can send a store's pages through a scraper provider.

1. In **Settings > Scraping > Scraper providers**, turn on **Custom fetch API**
   and set:

   | Setting | Value |
   |---|---|
   | Endpoint | `http://<host>:5005/product` |
   | Method | `GET` |
   | Request format | Query string |
   | URL param | `url` |
   | Authentication | `None`, or `Key in a query param` with key param `key` (or `Bearer token`) when you set `PROXY_API_KEY` |
   | Response format | Raw HTML |
   | Page status from | Response status |
   | Each request costs money | Off |

2. Edit your AliExpress store, pick **Custom fetch API** as the scraper service,
   and set the title, price, image and availability strategies to
   **Schema.org**.

PriceBuddy saves each price in the store currency without converting it, so
set `ALIEXPRESS_CURRENCY` to the currency of your AliExpress store, or add
`currency=USD` (with your store currency) to **Extra params**. If you change the
store currency instead, prices saved before are not converted.

PriceBuddy caches scraped pages (12 hours by default), and the container
currency is not part of its cache key. To change the currency later, do not
change `ALIEXPRESS_CURRENCY`: add `currency` to **Extra params**, or set it in
the store options with `currency` in **Allowed store options**. It is part of
the cache key. For AliExpress stores with
different currencies, add `currency` to **Allowed store options** and set
`currency=...` in the provider options of each store, not in **Extra params**.

Products keep their normal AliExpress URLs. If PriceBuddy and the proxy run in
the same Docker network, use the service name as the host, eg
`http://aliexpress-proxy:5005/product`.

## Develop

```bash
python -m unittest discover -s tests -v
```

## Licence

MIT
