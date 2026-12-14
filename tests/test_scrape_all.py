import importlib.util
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("scrape_all", ROOT / "scripts" / "scrape_all.py")
scraper = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(scraper)


class ScraperUnitTests(unittest.TestCase):
    def test_parse_price(self):
        self.assertEqual(scraper.parse_price("$1,299.99", "https://www.amazon.com/dp/ABC"), 1299.99)
        self.assertEqual(scraper.parse_price("1.299,99 €", "https://www.amazon.de/dp/ABC"), 1299.99)
        self.assertIsNone(scraper.parse_price("Price unavailable"))

    def test_parse_currency(self):
        self.assertEqual(scraper.parse_currency("$19.99", "https://www.amazon.com/dp/ABC"), "USD")
        self.assertEqual(scraper.parse_currency("MX$199.00", "https://www.amazon.com.mx/dp/ABC"), "MXN")
        self.assertEqual(scraper.parse_currency("€19,99", "https://www.amazon.de/dp/ABC"), "EUR")

    def test_parse_int(self):
        self.assertEqual(scraper.parse_int("1,234 ratings"), 1234)
        self.assertIsNone(scraper.parse_int("no reviews"))

    def test_detect_challenge(self):
        self.assertTrue(scraper.is_challenge_page("<title>Robot Check</title>"))
        self.assertFalse(scraper.is_challenge_page("<html><title>Best Sellers</title></html>"))

    def test_parse_amazon_product_card(self):
        html = """<html><body><div id='gridItemRoot'>
        <span class='zg-bdg-text'>#1</span>
        <a href='/dp/B012345678'><span class='p13n-sc-truncate'>Dog Toy</span></a>
        <span class='p13n-sc-price'>$12.99</span>
        <span class='a-icon-alt'>4.5 out of 5 stars</span>
        <a href='/product-reviews/B012345678'><span>1,234</span></a>
        </div></body></html>"""
        items = scraper.parse_amazon_page(html, "https://www.amazon.com/gp/bestsellers/pet-supplies/")
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["asin"], "B012345678")
        self.assertEqual(items[0]["price"], 12.99)
        self.assertEqual(items[0]["currency"], "USD")
        self.assertEqual(items[0]["rating"], 4.5)


if __name__ == "__main__":
    unittest.main()
