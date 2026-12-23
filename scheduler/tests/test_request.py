import unittest

from schedulermp.compare import describe_diffs
from schedulermp.http_client import _ca_candidates, _fail_status, error_text, format_call_row, safe_url
from schedulermp.server import _id_list, _limit


class RequestShapeTests(unittest.TestCase):
    def test_limit_rejects_text_and_negative_numbers(self):
        self.assertEqual(_limit({}, {}), 0)
        self.assertEqual(_limit({"limit": "2"}, {}), 2)
        with self.assertRaises(ValueError):
            _limit({"limit": "many"}, {})
        with self.assertRaises(ValueError):
            _limit({"limit": -1}, {})

    def test_id_list_accepts_a_list_or_commas(self):
        self.assertEqual(_id_list([" 101 ", ""], "ownerIds"), ["101"])
        self.assertEqual(_id_list("101, 102", "ownerIds"), ["101", "102"])
        with self.assertRaises(ValueError):
            _id_list({"owner": 1}, "ownerIds")

    def test_log_url_hides_keys(self):
        url = safe_url("https://example.test/Agency/GetDRCDetails?certificateNumber=DRC/1&api_key=secret")
        self.assertIn("certificateNumber=DRC%2F1", url)
        self.assertIn("api_key=%2A%2A%2A", url)
        self.assertNotIn("secret", url)

    def test_ca_candidates_keep_existing_files_once(self):
        found = _ca_candidates()
        self.assertEqual(len(found), len(set(found)))
        for path in found:
            self.assertTrue(path.endswith(".crt") or path.endswith(".pem") or "ca-certificates" in path)

    def test_call_row_keeps_dns_and_gap_columns(self):
        row = format_call_row(
            "2026-12-22 14:43:01",
            "TDR",
            "GET",
            "gisuat.mp.gov.in",
            "/TDR/TDRService/api/DataSharing/GetApplicationList",
            1840,
            6200,
            12,
            "DNS",
            "Name or service not known",
        )
        self.assertIn("   1840", row)
        self.assertIn("   6200", row)
        self.assertIn("     12", row)
        self.assertIn("DNS", row)
        self.assertEqual(_fail_status(OSError(-2, "Name or service not known")), "DNS")
        self.assertEqual(_fail_status("timed out"), "TIMEOUT")

    def test_verify_row_keeps_time_and_elapsed_columns(self):
        from schedulermp.dailylog import VERIFY_HEADER, format_verify_row

        row = format_verify_row(
            "2026-12-23 10:49:01",
            "TDR202611412829445",
            "VERIFY",
            "",
            "MISMATCH",
            "",
            12000,
            18000,
            4,
            38370,
        )
        self.assertIn("time", VERIFY_HEADER)
        self.assertIn("tdr_ms", VERIFY_HEADER)
        self.assertIn("chain_ms", VERIFY_HEADER)
        self.assertIn("compare_ms", VERIFY_HEADER)
        self.assertIn("elapsed_ms", VERIFY_HEADER)
        self.assertTrue(row.startswith("2026-12-23 10:49:01"))
        self.assertIn("TDR202611412829445", row)
        self.assertIn("   12000", row)
        self.assertIn("   18000", row)
        self.assertIn("         4", row)
        self.assertIn("     38370", row)
        call = format_verify_row(
            "2026-12-23 10:49:01",
            "TDR202611412829445",
            "CALL",
            "TDR",
            "GET /GetGeneratingApplicationByApplicationID 200",
            6100,
        )
        self.assertIn("TDR", call)
        self.assertIn("    6100", call)

    def test_gateway_html_does_not_stay_in_the_error(self):
        text = error_text("<html><title>403 Forbidden</title><body>Forbidden</body></html>")
        self.assertNotIn("<html", text.lower())
        self.assertIn("Forbidden", text)

    def test_mismatch_names_the_field_and_both_values(self):
        text = describe_diffs([{"field": "samagra", "tdr": "121212121", "blockchain": ""}])
        self.assertIn("samagra", text)
        self.assertIn("121212121", text)
        self.assertIn("blank", text)

    def test_mismatch_names_the_blockchain_api(self):
        text = describe_diffs([
            {"field": "samagra", "tdr": "121212121", "blockchain": "", "blockchain_api": "GET /api/tdr/owners/{ownerId}"},
        ])
        self.assertIn("GET /api/tdr/owners/{ownerId}", text)

    def test_mismatch_keeps_the_values_each_api_returned(self):
        from schedulermp.compare import chain_owner_parts, diff_maps, owner_parts

        tdr = owner_parts({"owner_id": 376, "ownernm": "Dhaniya Bai", "owner_samagra": "121212121", "owner_mob": "9"})
        chain = chain_owner_parts({"data": {"owner": {"ownerID": 376, "name": "Dhaniya Bai", "samagraID": None, "mobile": "9"}}})
        diffs = diff_maps(tdr[0], chain[0], "GET /api/tdr/owners/{ownerId}", "GET /GetApplicationDetailByApplicationID", tdr[1], chain[1])
        self.assertFalse(any(item["field"] == "samagra" for item in diffs))
        from schedulermp.compare import is_blank

        self.assertTrue(is_blank(None))
        self.assertTrue(is_blank(""))
        self.assertTrue(is_blank("null"))
        self.assertFalse(is_blank(0))
        self.assertFalse(is_blank("0"))


if __name__ == "__main__":
    unittest.main()
