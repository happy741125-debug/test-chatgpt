import unittest
from unittest.mock import MagicMock, patch

from scripts.secretary_handoff import build_payload, submit


class SecretaryHandoffTest(unittest.TestCase):
    def setUp(self):
        self.value = {
            "proposal_key": "synthetic-source-1",
            "source_type": "LINE",
            "title": "示範工作",
            "context": "合成資料",
            "source_label": "驗收用來源",
        }

    def test_stable_key_and_no_approval_fields(self):
        payload = build_payload(self.value)
        self.assertEqual(payload, build_payload(self.value))
        self.assertNotIn("proposal_key", payload)
        self.assertEqual(len(payload["source_key"]), 64)
        self.assertNotEqual(payload["source_key"], build_payload(self.value | {"source_type": "GMAIL"})["source_key"])
        with self.assertRaises(ValueError):
            build_payload(self.value | {"status": "OPEN"})

    def test_write_only_request_returns_link_without_credential(self):
        response = MagicMock()
        response.__enter__.return_value.read.return_value = (
            b'{"id":"daafe633-ccc4-4aed-be5c-fba84b66ad86","already_exists":false}'
        )
        with patch("scripts.secretary_handoff.urllib.request.build_opener") as opener:
            opener.return_value.open.return_value = response
            credential = "a" * 64
            result = submit(build_payload(self.value), credential)
            request = opener.return_value.open.call_args.args[0]
            self.assertEqual(request.get_method(), "POST")
            self.assertTrue(request.full_url.endswith("/intake"))
            self.assertTrue(result["url"].endswith("?workbench=daafe633-ccc4-4aed-be5c-fba84b66ad86"))
            self.assertNotIn(credential, str(result))


if __name__ == "__main__":
    unittest.main()
