import io
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import py7zr

PRICE_API_DIR = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "price_api")
)
if PRICE_API_DIR not in sys.path:
    sys.path.insert(0, PRICE_API_DIR)

from api import prices as price_api  # noqa: E402


def _make_7z_bytes(arcname: str, payload_dict: dict) -> bytes:
    """Build an in-memory .7z archive containing one JSON file."""
    with tempfile.TemporaryDirectory() as tmp:
        src_path = os.path.join(tmp, "prices")
        with open(src_path, "w", encoding="utf-8") as fh:
            json.dump(payload_dict, fh)
        out_path = os.path.join(tmp, "archive.7z")
        with py7zr.SevenZipFile(out_path, mode="w") as archive:
            archive.write(src_path, arcname=arcname)
        with open(out_path, "rb") as fh:
            return fh.read()


class TestPriceApi(unittest.TestCase):
    def test_cors_allowlist(self):
        self.assertTrue(price_api.is_allowed_origin("https://gauravagarwal003.github.io"))
        self.assertTrue(price_api.is_allowed_origin("http://127.0.0.1:8000"))
        self.assertTrue(price_api.is_allowed_origin("http://localhost:5001"))
        self.assertFalse(price_api.is_allowed_origin("https://evil.example"))
        self.assertFalse(price_api.is_allowed_origin(None))

    def test_verify_owner_bearer_token(self):
        ok, status, _ = price_api.verify_owner_bearer_token(None)
        self.assertFalse(ok)
        self.assertEqual(status, 401)

        with patch.object(
            price_api.google_id_token,
            "verify_firebase_token",
            return_value={"email": "other@example.com", "email_verified": True},
        ):
            ok, status, _ = price_api.verify_owner_bearer_token("Bearer fake-jwt")
            self.assertFalse(ok)
            self.assertEqual(status, 403)

        with patch.object(
            price_api.google_id_token,
            "verify_firebase_token",
            return_value={"email": "gagarwal003@gmail.com", "email_verified": False},
        ):
            ok, status, _ = price_api.verify_owner_bearer_token("Bearer fake-jwt")
            self.assertFalse(ok)
            self.assertEqual(status, 403)

        with patch.object(
            price_api.google_id_token,
            "verify_firebase_token",
            return_value={"email": "gagarwal003@gmail.com", "email_verified": True},
        ):
            ok, status, email = price_api.verify_owner_bearer_token("Bearer valid-jwt")
            self.assertTrue(ok)
            self.assertEqual(status, 200)
            self.assertEqual(email, "gagarwal003@gmail.com")

    def test_validation_rejects_bad_inputs(self):
        status, payload = price_api.resolve_price_requests([], today_str="2026-12-10")
        self.assertEqual(status, 400)
        self.assertFalse(payload["success"])

        status, _ = price_api.resolve_price_requests(
            [{"categoryId": 3, "group_id": "24722", "product_id": "704191", "start_date": "2026-12-11"}],
            today_str="2026-12-10",
        )
        self.assertEqual(status, 400)

        status, _ = price_api.resolve_price_requests(
            [{"categoryId": 3, "group_id": "24722", "product_id": "704191", "start_date": "2026-01-01", "end_date": "2026-12-10"}],
            today_str="2026-12-10",
        )
        self.assertEqual(status, 400)

    def test_resolve_price_requests_extracts_archive_fills_gaps_and_fetches_live(self):
        archive_bytes = _make_7z_bytes(
            "2026-12-08/3/24722/prices",
            {"results": [{"productId": 704191, "marketPrice": 309.54}]},
        )
        empty_archive_bytes = _make_7z_bytes(
            "2026-12-09/3/24722/prices",
            {"results": []},
        )

        def fake_get(url, timeout=30, headers=None):
            resp = MagicMock()
            if "prices-2026-12-08.ppmd.7z" in url:
                resp.status_code = 200
                resp.content = archive_bytes
            elif "prices-2026-12-09.ppmd.7z" in url:
                resp.status_code = 200
                resp.content = empty_archive_bytes
            elif url.endswith("/3/24722/prices"):
                resp.status_code = 200
                resp.json.return_value = {"results": [{"productId": 704191, "marketPrice": 318.28}]}
            else:
                resp.status_code = 404
                resp.content = b""
            return resp

        with patch.object(price_api.requests.Session, "get", side_effect=fake_get):
            status, payload = price_api.resolve_price_requests(
                [{
                    "categoryId": 3,
                    "group_id": "24722",
                    "product_id": "704191",
                    "start_date": "2026-12-08",
                    "end_date": "2026-12-10",
                }],
                today_str="2026-12-10",
            )

        self.assertEqual(status, 200)
        self.assertTrue(payload["success"])
        self.assertEqual(
            payload["prices"]["3|24722|704191"],
            {"2026-12-08": 309.54, "2026-12-09": 309.54, "2026-12-10": 318.28},
        )
        self.assertEqual(payload["gaps_filled"]["3|24722|704191"], ["2026-12-09"])

    def test_resolve_price_requests_fails_loudly_without_fallback(self):
        def fake_get(url, timeout=30, headers=None):
            resp = MagicMock()
            resp.status_code = 404
            resp.content = b""
            return resp

        with patch.object(price_api.requests.Session, "get", side_effect=fake_get):
            status, payload = price_api.resolve_price_requests(
                [{
                    "categoryId": 3,
                    "group_id": "24722",
                    "product_id": "99999999",
                    "start_date": "2026-12-09",
                    "end_date": "2026-12-10",
                }],
                today_str="2026-12-10",
            )

        self.assertEqual(status, 422)
        self.assertFalse(payload["success"])
        self.assertIn("without fail-safe fallback", payload["error"])


if __name__ == "__main__":
    unittest.main()
