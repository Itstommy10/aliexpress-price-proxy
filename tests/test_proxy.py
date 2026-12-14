import io
import json
import sys
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))

import proxy  # noqa: E402

PRODUCT_URL = "https://it.aliexpress.com/item/1005003378019857.html"


def api_body(price="108.69", currency="EUR"):
    return {"aliexpress_affiliate_productdetail_get_response": {"resp_result": {
        "resp_code": 200, "resp_msg": "Call succeeds",
        "result": {"current_record_count": 1, "products": {"product": [{
            "product_id": 1005003378019857,
            "product_title": "Mini PC <N100> & 16GB",
            "target_sale_price": price,
            "target_sale_price_currency": currency,
            "product_main_image_url": "https://ae01.alicdn.com/kf/mini-pc.jpg",
            "product_detail_url": PRODUCT_URL,
            "promotion_link": "https://s.click.aliexpress.com/e/_abc",
            "shop_name": "Mini PC Store",
        }]}},
    }}}


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


class FakeOpener:
    def __init__(self, body):
        self.body = body
        self.requests = []

    def __call__(self, request, timeout=None):
        self.requests.append(request)
        if isinstance(self.body, Exception):
            raise self.body
        return FakeResponse(json.dumps(self.body).encode())


class SequenceOpener(FakeOpener):
    def __init__(self, bodies):
        super().__init__(None)
        self.queue = list(bodies)
        self.bodies = []

    def __call__(self, request, timeout=None):
        self.requests.append(request)
        self.bodies.append(request.data.decode())
        return FakeResponse(json.dumps(self.queue.pop(0)).encode())


def config(**overrides):
    values = dict(app_key="12345", app_secret="secret", tracking_id="my-tracking", currency="EUR", language="IT", country="IT")
    values.update(overrides)
    return proxy.Config(**values)


class SignatureTest(unittest.TestCase):
    def test_matches_the_open_platform_sdk(self):
        parameters = {
            "app_key": "12345", "format": "json", "method": proxy.METHOD, "sign_method": "sha256",
            "timestamp": "1700000000000", "product_ids": "1005003378019857", "target_currency": "EUR",
            "target_language": "EN", "tracking_id": "default",
        }
        self.assertEqual(proxy.sign("secret", parameters), "3BFD60982E8568DBDB69989E0A58D25F69C4075F8ABB08783BEB4902212F87E9")


class ProductIdTest(unittest.TestCase):
    def test_product_urls(self):
        for url in (
            PRODUCT_URL,
            "https://www.aliexpress.com/item/1005003378019857.html?spm=a2g0o&gatewayAdapt=glo2ita",
            "https://de.aliexpress.com/item/1005003378019857",
            "https://m.aliexpress.us/item/1005003378019857.html",
        ):
            self.assertEqual(proxy.product_id(url), "1005003378019857", url)

    def test_other_urls(self):
        for url in (
            "https://it.aliexpress.com/store/1101234567",
            "https://example.com/item/1005003378019857.html",
            "https://aliexpress.com.example.com/item/1005003378019857.html",
            "file:///item/1005003378019857.html",
            "",
        ):
            self.assertIsNone(proxy.product_id(url), url)


class ClientTest(unittest.TestCase):
    def test_reads_the_product_with_a_signed_request(self):
        opener = FakeOpener(api_body())
        product = proxy.AliExpressClient(config(), opener=opener).product("1005003378019857")

        self.assertEqual(product["title"], "Mini PC <N100> & 16GB")
        self.assertEqual(product["price"], "108.69")
        self.assertEqual(product["currency"], "EUR")

        sent = dict(urllib.parse.parse_qsl(opener.requests[0].data.decode()))
        self.assertEqual(opener.requests[0].full_url, proxy.ENDPOINT)
        self.assertEqual(sent["product_ids"], "1005003378019857")
        self.assertEqual(sent["tracking_id"], "my-tracking")
        self.assertEqual(sent["country"], "IT")
        signature = sent.pop("sign")
        self.assertEqual(signature, proxy.sign("secret", sent))

    def test_the_request_currency_wins(self):
        opener = FakeOpener(api_body(currency="USD"))
        proxy.AliExpressClient(config(), opener=opener).product("1", currency="usd")

        sent = dict(urllib.parse.parse_qsl(opener.requests[0].data.decode()))
        self.assertEqual(sent["target_currency"], "USD")

    def test_another_currency_is_refused(self):
        with self.assertRaises(proxy.ProxyError) as caught:
            proxy.AliExpressClient(config(), opener=FakeOpener(api_body(currency="USD"))).product("1")
        self.assertEqual(caught.exception.status, 502)

    def test_api_error(self):
        body = {"error_response": {"code": "IncompleteSignature", "msg": "bad signature"}}
        with self.assertRaises(proxy.ProxyError) as caught:
            proxy.AliExpressClient(config(), opener=FakeOpener(body)).product("1")
        self.assertEqual(caught.exception.status, 502)
        self.assertIn("IncompleteSignature", caught.exception.message)

    def test_unknown_product(self):
        body = {"aliexpress_affiliate_productdetail_get_response": {"resp_result": {"resp_code": 200, "result": {"products": {}}}}}
        with self.assertRaises(proxy.ProxyError) as caught:
            proxy.AliExpressClient(config(), opener=FakeOpener(body)).product("1")
        self.assertEqual(caught.exception.status, 404)

    def test_network_error(self):
        with self.assertRaises(proxy.ProxyError) as caught:
            proxy.AliExpressClient(config(), opener=FakeOpener(urllib.error.URLError("down"))).product("1")
        self.assertEqual(caught.exception.status, 502)

    def test_a_rate_limit_ban_is_waited_out(self):
        limited = {"error_response": {"code": "ApiCallLimit", "msg": "Api access frequency exceeds the limit. this ban will last 1 seconds"}}
        opener = SequenceOpener([limited, api_body()])
        slept = []
        product = proxy.AliExpressClient(config(), opener=opener, sleep=slept.append).product("1")

        self.assertEqual(product["price"], "108.69")
        self.assertEqual(len(opener.requests), 2)
        self.assertIn(1.5, slept)
        first, second = (dict(urllib.parse.parse_qsl(r)) for r in opener.bodies)
        self.assertEqual(second["sign"], proxy.sign("secret", {k: v for k, v in second.items() if k != "sign"}))

    def test_a_rate_limit_that_lasts_fails(self):
        limited = {"error_response": {"code": "ApiCallLimit", "msg": "this ban will last 1 seconds"}}
        opener = SequenceOpener([limited] * 5)
        with self.assertRaises(proxy.ProxyError) as caught:
            proxy.AliExpressClient(config(), opener=opener, sleep=lambda s: None).product("1")
        self.assertIn("ApiCallLimit", caught.exception.message)
        self.assertEqual(len(opener.requests), proxy.RATE_LIMIT_RETRIES + 1)

    def test_calls_are_spaced(self):
        now = [100.0]
        slept = []
        client = proxy.AliExpressClient(config(), opener=FakeOpener(api_body()), clock=lambda: now[0], sleep=slept.append)

        client.product("1")
        client.product("1")

        self.assertEqual(len(slept), 1)
        self.assertAlmostEqual(slept[0], proxy.MIN_SECONDS_BETWEEN_CALLS)


class HtmlTest(unittest.TestCase):
    def test_schema_org_product(self):
        product = proxy.AliExpressClient._parse(api_body(), "1005003378019857", "EUR")
        page = proxy.render_html(product, PRODUCT_URL)

        json_ld = page.split('<script type="application/ld+json">')[1].split("</script>")[0]
        data = json.loads(json_ld)
        self.assertEqual(data["@type"], "Product")
        self.assertEqual(data["name"], "Mini PC <N100> & 16GB")
        self.assertEqual(data["offers"]["price"], "108.69")
        self.assertEqual(data["offers"]["priceCurrency"], "EUR")
        self.assertEqual(data["offers"]["availability"], "https://schema.org/InStock")
        self.assertIn("<title>Mini PC &lt;N100&gt; &amp; 16GB</title>", page)

    def test_a_product_without_a_price_is_out_of_stock(self):
        product = proxy.AliExpressClient._parse(api_body(price=""), "1", "EUR")
        data = json.loads(proxy.render_html(product, PRODUCT_URL).split('<script type="application/ld+json">')[1].split("</script>")[0])
        self.assertNotIn("price", data["offers"])
        self.assertEqual(data["offers"]["availability"], "https://schema.org/OutOfStock")


class ServerTest(unittest.TestCase):
    def start(self, opener, **overrides):
        class TestHandler(proxy.Handler):
            pass

        TestHandler.client = proxy.AliExpressClient(config(**overrides), opener=opener)
        server = ThreadingHTTPServer(("127.0.0.1", 0), TestHandler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_address[1]}"

    def get(self, url, headers=None):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=headers or {})) as response:
                return response.status, response.read().decode()
        except urllib.error.HTTPError as error:
            return error.code, error.read().decode()

    def test_product_page(self):
        base = self.start(FakeOpener(api_body()))
        status, body = self.get(base + "/product?url=" + urllib.parse.quote(PRODUCT_URL, safe=""))
        self.assertEqual(status, 200)
        self.assertIn('"price": "108.69"', body)

    def test_json_format(self):
        base = self.start(FakeOpener(api_body()))
        status, body = self.get(base + "/product?format=json&url=" + urllib.parse.quote(PRODUCT_URL, safe=""))
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["price"], "108.69")

    def test_not_an_aliexpress_url(self):
        base = self.start(FakeOpener(api_body()))
        status, _ = self.get(base + "/product?url=https://example.com/item/1.html")
        self.assertEqual(status, 400)

    def test_api_key(self):
        opener = FakeOpener(api_body())
        base = self.start(opener, api_key="s3cret")
        url = base + "/product?url=" + urllib.parse.quote(PRODUCT_URL, safe="")

        self.assertEqual(self.get(url)[0], 401)
        self.assertEqual(self.get(url + "&key=wrong")[0], 401)
        self.assertEqual(self.get(url + "&key=s3cret")[0], 200)
        self.assertEqual(self.get(url, {"Authorization": "Bearer s3cret"})[0], 200)
        self.assertEqual(len(opener.requests), 2)

    def test_health(self):
        base = self.start(FakeOpener(api_body()))
        self.assertEqual(self.get(base + "/health"), (200, "ok\n"))

    def test_unknown_product_is_a_404(self):
        body = {"aliexpress_affiliate_productdetail_get_response": {"resp_result": {"resp_code": 200, "result": {"products": {}}}}}
        base = self.start(FakeOpener(body))
        status, _ = self.get(base + "/product?url=" + urllib.parse.quote(PRODUCT_URL, safe=""))
        self.assertEqual(status, 404)


class ConfigTest(unittest.TestCase):
    def test_required_keys(self):
        with self.assertRaises(SystemExit):
            proxy.Config.from_env({"ALIEXPRESS_APP_KEY": "1"})

    def test_defaults(self):
        cfg = proxy.Config.from_env({"ALIEXPRESS_APP_KEY": "1", "ALIEXPRESS_APP_SECRET": "2", "ALIEXPRESS_TRACKING_ID": "3"})
        self.assertEqual((cfg.currency, cfg.language, cfg.country, cfg.api_key), ("EUR", "EN", "", ""))


if __name__ == "__main__":
    unittest.main()
