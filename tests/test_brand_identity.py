"""Checks that the Probatum brand assets are wired into the browser app."""
from pathlib import Path
import xml.etree.ElementTree as ET
import unittest
import tempfile

from fastapi.testclient import TestClient
from probatum.api import create_app
from tests.fakes import Producer, Evaluator

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "probatum" / "api" / "static"
BRAND = STATIC / "brand"


class BrandIdentityAssets(unittest.TestCase):
    def test_app_shell_uses_light_and_dark_wordmarks(self):
        html = (STATIC / "index.html").read_text(encoding="utf-8")
        self.assertIn('/static/brand/probatum-lockup.svg', html)
        self.assertIn('/static/brand/probatum-lockup-dark.svg', html)
        self.assertIn('/static/brand/probatum-lockup-monochrome.svg', html)
        self.assertIn('media="(prefers-color-scheme: dark)"', html)
        self.assertIn('media="print"', html)
        self.assertIn('/static/brand/favicon.svg', html)
        self.assertIn('/static/brand/apple-touch-icon.png', html)
        self.assertIn('fetchpriority="high"', html)

    def test_all_production_svg_assets_are_well_formed(self):
        names = (
            "probatum-symbol.svg", "probatum-symbol-dark.svg",
            "probatum-lockup.svg", "probatum-lockup-dark.svg",
            "probatum-lockup-monochrome.svg", "probatum-app-icon-light.svg",
            "probatum-app-icon-dark.svg", "favicon.svg",
        )
        for name in names:
            with self.subTest(asset=name):
                path = BRAND / name
                self.assertTrue(path.is_file())
                root = ET.parse(path).getroot()
                self.assertEqual(root.tag, "{http://www.w3.org/2000/svg}svg")

    def test_app_icons_include_expected_raster_asset(self):
        for name in ("apple-touch-icon.png", "probatum-app-icon-512.png"):
            with self.subTest(asset=name):
                path = BRAND / name
                self.assertTrue(path.is_file())
                self.assertGreater(path.stat().st_size, 1000)


    def test_site_csp_allows_same_origin_brand_images(self):
        app = create_app(
            model=Producer(), evaluator=Evaluator(),
            db=tempfile.mkdtemp() + "/brand-csp.db", token="brand-test-token-123456",
            inline_jobs=True,
        )
        with TestClient(app) as client:
            page = client.get("/")
            self.assertEqual(page.status_code, 200)
            policy = page.headers.get("content-security-policy", "")
            self.assertIn("default-src 'none'", policy)
            self.assertIn("img-src 'self'", policy)
            self.assertIn("script-src 'self'", policy)
            for asset_path in (
                "/static/brand/probatum-lockup.svg",
                "/static/brand/probatum-lockup-dark.svg",
                "/static/brand/probatum-lockup-monochrome.svg",
                "/static/brand/favicon.svg",
                "/static/brand/apple-touch-icon.png",
            ):
                with self.subTest(asset=asset_path):
                    asset = client.get(asset_path)
                    self.assertEqual(asset.status_code, 200)
                    self.assertGreater(len(asset.content), 100)

    def test_legacy_placeholder_badge_is_removed(self):
        css = (STATIC / "style.css").read_text(encoding="utf-8")
        self.assertNotIn('header h1::before', css)
        self.assertIn('.brand-lockup', css)
