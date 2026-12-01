import tempfile
import unittest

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

        result = verify_application(self.service(Missing()), "TDR202471184557197")
        self.assertFalse(result["verified"])
        self.assertEqual(result["status"], "NOT_FOUND")
        self.assertNotIn("mismatches", result)


if __name__ == "__main__":
    unittest.main()
