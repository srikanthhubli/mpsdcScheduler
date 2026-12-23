import tempfile
import unittest

from schedulermp.compare import current_drc_rows, select_tdr_drc
from schedulermp.mapping import drc_body
from schedulermp.pipeline import SyncService
from schedulermp.store import StateStore
from schedulermp.verify import verify_application
from tests.test_sync import FakeChain, FakeTdr, TDR_DRC, settings


class BlankChain(FakeChain):
    def get(self, path, params=None):
        status, body = super().get(path, params)
        if path.endswith("/Agency/GetOwnerDetails"):
            body["data"]["owner"]["samagraID"] = ""
        if path.endswith("/Agency/GetApplicationDetails"):
            body["data"]["project_name"] = "Other project"
        return status, body


class VerifyTests(unittest.TestCase):
    def service(self, chain):
        folder = tempfile.mkdtemp()
        return SyncService(settings(folder + "/state.json"), FakeTdr(), chain, StateStore(folder + "/state.json"))

    def test_match_omits_the_mismatch_list(self):
        chain = FakeChain(drc=drc_body(TDR_DRC["data"][0]["certificate_details"][0]))
        result = verify_application(self.service(chain), "TDR202471184557197")
        self.assertTrue(result["verified"])
        self.assertEqual(result["status"], "MATCH")
        self.assertEqual(result["message"], "All blockchain-managed fields match.")
        self.assertNotIn("mismatches", result)

    def test_blank_blockchain_value_is_not_a_mismatch(self):
        chain = BlankChain(drc=drc_body(TDR_DRC["data"][0]["certificate_details"][0]))
        result = verify_application(self.service(chain), "TDR202471184557197")
        self.assertFalse(result["verified"])
        self.assertEqual(result["message"], "Blockchain data mismatch detected.")
        fields = [row["field"] for row in result["mismatches"]]
        self.assertIn("project_name", fields)
        self.assertNotIn("samagra", fields)
        self.assertTrue(all(row.get("blockchainValue") not in (None, "") for row in result["mismatches"]))
        project = next(row for row in result["mismatches"] if row["field"] == "project_name")
        self.assertEqual(project["tdrDatabaseValue"], "Mhow Naka to Tori Corner")
        self.assertEqual(project["blockchainValue"], "Other project")
        self.assertEqual(project["stage"], "GENERATING_AREA")
        self.assertNotIn("blockchainApi", project)

    def test_missing_application_is_not_a_match(self):
        class Missing(FakeChain):
            def get(self, path, params=None):
                if path.endswith("/Agency/GetApplicationDetails"):
                    return 404, {"error": "not found"}
                return super().get(path, params)

        tdr = FakeTdr()
        folder = tempfile.mkdtemp()
        service = SyncService(settings(folder + "/state.json"), tdr, Missing(), StateStore(folder + "/state.json"))
        result = verify_application(service, "TDR202471184557197")
        self.assertFalse(result["verified"])
        self.assertEqual(result["status"], "NOT_FOUND")
        self.assertNotIn("mismatches", result)
        self.assertFalse(any(call[0] == "drc" for call in tdr.calls))
        self.assertIsNone(service._index)

    def test_chain_certificate_numbers_are_read_from_the_application(self):
        from schedulermp.verify import _chain_certificates

        found = _chain_certificates({
            "data": {
                "owners": [
                    {"ownerID": "401", "drc_upload": [{"certificateNumber": "DRC/Indore/2026/00113"}]},
                    {"owner_id": "402", "certificate_no": "DRC/Indore/2026/00114"},
                ]
            }
        })
        self.assertEqual(found, ["DRC/Indore/2026/00113", "DRC/Indore/2026/00114"])

    def test_same_certificate_is_compared_by_flag(self):
        class Detail(FakeTdr):
            def application_detail(self, application_id):
                return {
                    "data": [
                        {
                            "owners": [
                                {
                                    "owner_id": 401,
                                    "ownernm": "Anand Gour",
                                    "drc_upload": [
                                        {
                                            "flg": "FIRST_OWNER",
                                            "owner_id": 401,
                                            "owner_from": 401,
                                            "owner_to": 401,
                                            "owner_samagra": "196094424",
                                            "drc_certificate_no": "DRC/Indore/2026/00113",
                                            "actual_value_tdr": 42000000,
                                            "trn_value_tdr": 0,
                                            "remaining_value_tdr": 42000000,
                                            "application_id": application_id,
                                        },
                                        {
                                            "flg": "UTILIZATION_OWNER",
                                            "owner_id": 401,
                                            "owner_from": 401,
                                            "owner_to": 401,
                                            "owner_samagra": "196094424",
                                            "drc_certificate_no": "DRC/Indore/2026/00113",
                                            "actual_value_tdr": 40000000,
                                            "trn_value_tdr": 100000,
                                            "remaining_value_tdr": 39900000,
                                            "application_id": application_id,
                                        },
                                    ],
                                },
                                {
                                    "owner_id": 402,
                                    "ownernm": "Nitin Patel",
                                    "drc_upload": [
                                        {
                                            "flg": "FIRST_OWNER",
                                            "owner_id": 402,
                                            "owner_from": 402,
                                            "owner_to": 402,
                                            "owner_samagra": "197156334",
                                            "drc_certificate_no": "DRC/Indore/2026/00114",
                                            "actual_value_tdr": 2000000,
                                            "trn_value_tdr": 0,
                                            "remaining_value_tdr": 2000000,
                                            "application_id": application_id,
                                        }
                                    ],
                                },
                            ]
                        }
                    ]
                }

        class Chain(FakeChain):
            def get(self, path, params=None):
                params = params or {}
                if path.endswith("/Agency/GetDRCDetails"):
                    number = params.get("certificateNumber")
                    if number == "DRC/Indore/2026/00113":
                        data = {
                            "certificate_no": number,
                            "owner_id": 401,
                            "flg": "UTILIZATION_OWNER",
                            "owner_samagra": "196094424",
                            "owner_from": 401,
                            "owner_to": 401,
                            "actual_value_tdr": 40000000,
                            "trn_value_tdr": 100000,
                            "remaining_value_tdr": 39900000,
                        }
                    else:
                        data = {
                            "certificate_no": number,
                            "owner_id": 402,
                            "flg": "TRANSFEREE_OWNER",
                            "owner_samagra": "196094424",
                            "owner_from": 401,
                            "owner_to": 402,
                            "actual_value_tdr": 2000000,
                            "trn_value_tdr": 0,
                            "remaining_value_tdr": 2000000,
                        }
                    return 200, {"success": True, "data": data}
                return super().get(path, params)

        folder = tempfile.mkdtemp()
        service = SyncService(settings(folder + "/state.json"), Detail(), Chain(), StateStore(folder + "/state.json"))
        result = verify_application(service, "TDR2026114171633778")
        drc_fields = [row["field"] for row in result.get("mismatches") or [] if row["stage"] == "DRC"]
        self.assertEqual(drc_fields, [])
        kept = current_drc_rows(service.load_bundle("TDR2026114171633778", [], [], True).drcs)
        flags = {(row["drc_certificate_no"], row["flg"]) for row in kept}
        self.assertEqual(flags, {("DRC/Indore/2026/00113", "UTILIZATION_OWNER"), ("DRC/Indore/2026/00114", "FIRST_OWNER")})
        chosen = select_tdr_drc(service.load_bundle("TDR2026114171633778", [], [], True).drcs, {"certificate_no": "DRC/Indore/2026/00113", "owner_id": 401, "flg": "UTILIZATION_OWNER"})
        self.assertEqual(chosen["flg"], "UTILIZATION_OWNER")


if __name__ == "__main__":
    unittest.main()
