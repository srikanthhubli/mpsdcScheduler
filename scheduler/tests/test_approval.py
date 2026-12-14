import unittest

from schedulermp.approval import callback_rows, decide, open_case, review


MISMATCH = {
    "status": "MISMATCH",
    "applicationId": "TDR1",
    "message": "differs",
    "mismatches": [
        {"stage": "OWNER_DETAIL", "ownerId": "376", "field": "name", "blockchainValue": "A", "tdrDatabaseValue": "B"}
    ],
}


class ApprovalTests(unittest.TestCase):
    def test_five_accepts_become_ready_and_superadmin_cannot_vote(self):
        case, rows = open_case(None, MISMATCH, "2026-11-29T00:00:00Z")
        self.assertEqual(case["status"], "PENDING")
        self.assertEqual(rows[0]["flag"], True)
        self.assertEqual(rows[0]["owner_id"], 376)
        generating = callback_rows("TDR1", [{"stage": "GENERATING_AREA", "field": "project_name"}], True)
        self.assertEqual(generating[0]["owner_id"], 0)
        self.assertFalse(generating[0]["flag"])
        self.assertEqual(rows[0]["misMatchStage"], "OWNER_DETAIL")
        self.assertEqual(rows[0]["application_id"], "TDR1")
        for name in ("admin1", "admin2", "admin3", "admin4"):
            case = decide(case, name, "admin", "ACCEPT", "", "2026-11-29T00:00:01Z")
            self.assertEqual(case["status"], "PENDING")
        with self.assertRaises(PermissionError):
            decide(case, "superadmin", "superadmin", "ACCEPT", "", "2026-11-29T00:00:02Z")
        case = decide(case, "admin5", "admin", "ACCEPT", "", "2026-11-29T00:00:03Z")
        self.assertEqual(case["status"], "READY")
        committed = callback_rows("TDR1", case["mismatches"], True)
        self.assertFalse(committed[0]["flag"])

    def test_superadmin_can_replace_a_user_id_and_password(self):
        from schedulermp.approval import authenticate_directory, update_login

        directory = {
            "operator": {"username": "admin", "password": "admin"},
            "superadmin": {"username": "superadmin", "password": "admin"},
            "admins": [{"username": f"admin{index}", "password": "admin"} for index in range(1, 6)],
        }
        updated = update_login(directory, "admin", "admin1", "dept1", "secret")
        self.assertIsNone(authenticate_directory(updated, "admin1", "admin"))
        self.assertEqual(authenticate_directory(updated, "dept1", "secret")["role"], "admin")
        self.assertEqual(len(updated["admins"]), 5)

    def test_a_certificate_not_sent_to_the_chain_is_not_a_mismatch(self):
        from schedulermp.approval import reported_mismatches

        rows = reported_mismatches([
            {"stage": "DRC", "field": "certificate_no", "certificateNo": "DRC/Indore/2026/00100", "blockchainValue": None, "tdrDatabaseValue": "DRC/Indore/2026/00100"},
            {"stage": "DRC", "field": "flg", "certificateNo": "DRC/Indore/2026/00098", "ownerId": "386", "blockchainValue": "FIRST_OWNER", "tdrDatabaseValue": "UTILIZATION_OWNER"},
        ])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["field"], "flg")

    def test_one_rejection_stops_the_commit(self):
        case, _rows = open_case(None, MISMATCH, "2026-11-29T00:00:00Z")
        case = decide(case, "admin1", "admin", "REJECT", "wrong owner", "2026-11-29T00:00:01Z")
        self.assertEqual(case["status"], "REJECTED")
        reopened = review(case, "superadmin", "superadmin", "REOPEN", "accidental", "2026-11-29T00:00:02Z")
        self.assertEqual(reopened["status"], "PENDING")
        self.assertEqual(reopened["votes"], {})
        self.assertEqual(reopened["cycle"], 2)

    def test_same_mismatch_is_not_opened_twice(self):
        case, rows = open_case(None, MISMATCH, "2026-11-29T00:00:00Z")
        again, more = open_case(case, MISMATCH, "2026-11-29T01:00:00Z")
        self.assertIs(again, case)
        self.assertEqual(more, [])
        self.assertEqual(len(rows), 1)


if __name__ == "__main__":
    unittest.main()
