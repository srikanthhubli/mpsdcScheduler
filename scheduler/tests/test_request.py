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
        self.assertIn("1840", row)
        self.assertIn("1.840", row)
        self.assertIn("6200", row)
        self.assertIn("6.200", row)
        self.assertIn("12", row)
        self.assertIn("0.012", row)
        self.assertIn("DNS", row)
        self.assertTrue(row.startswith("|"))
        self.assertIn("|", row[1:])
        self.assertEqual(_fail_status(OSError(-2, "Name or service not known")), "DNS")
        self.assertEqual(_fail_status("timed out"), "TIMEOUT")

    def test_verify_row_keeps_time_and_elapsed_columns(self):
        from schedulermp.dailylog import format_verify_table

        table = format_verify_table(
            "2026-12-23 10:49:01",
            "TDR202611412829445",
            "MISMATCH",
            38370,
            {
                "tdr_ms": 12000,
                "chain_ms": 18000,
                "compare_ms": 4,
                "calls": [
                    {
                        "service": "TDR",
                        "method": "GET",
                        "path": "/GetGeneratingApplicationByApplicationID",
                        "status": "200",
                        "dns_ms": 12,
                        "call_ms": 6100,
                        "started": 1.0,
                    }
                ],
            },
        )
        self.assertIn("VERIFY  2026-12-23 10:49:01  TDR202611412829445  MISMATCH", table)
        self.assertIn("elapsed 38370 ms (38.370 s)", table)
        self.assertIn("TDR wall 12000 ms (12.000 s)", table)
        self.assertIn("Blockchain wall 18000 ms (18.000 s)", table)
        self.assertIn("compare 4 ms (0.004 s)", table)
        self.assertIn("6100", table)
        self.assertIn("6.100", table)
        self.assertIn("dns_s", table)
        self.assertIn("call_s", table)
        self.assertIn("+-", table)
        self.assertTrue(table.endswith("\n\n\n"))
        self.assertIn("delay: slowest call 6100 ms (6.100 s)", table)

    def test_dns_probe_does_not_block_a_finished_http_call(self):
        import time
        from schedulermp.http_client import _DnsProbe

        probe = _DnsProbe("http://127.0.0.1/")
        started = time.monotonic()
        dns_ms, error = probe.result()
        waited = time.monotonic() - started
        self.assertLess(waited, 0.2)
        self.assertGreaterEqual(dns_ms, 0)
        self.assertEqual(error, "")

    def test_keep_alive_reuses_one_connection(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from schedulermp.http_client import HttpClient

        hits = {"n": 0, "connections": 0}

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                hits["n"] += 1
                body = b'{"ok": true}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format, *args):
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        original = server.get_request

        def counted():
            hits["connections"] += 1
            return original()

        server.get_request = counted
        thread = __import__("threading").Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            client = HttpClient(f"http://127.0.0.1:{server.server_address[1]}", 5, name="TEST")
            self.assertEqual(client.request("GET", "/one", retries=0)[0], 200)
            self.assertEqual(client.request("GET", "/two", retries=0)[0], 200)
            client._pool.close()
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(hits["n"], 2)
        self.assertEqual(hits["connections"], 1)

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
