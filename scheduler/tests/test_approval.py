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
            {"stage": "OWNER_DETAIL", "field": "samagra", "ownerId": "376", "blockchainValue": "", "tdrDatabaseValue": "121212121"},
            {"stage": "DRC", "field": "flg", "certificateNo": "DRC/Indore/2026/00098", "ownerId": "386", "blockchainValue": "FIRST_OWNER", "tdrDatabaseValue": "UTILIZATION_OWNER"},
        ])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["field"], "flg")
        blank_only, callbacks = open_case(None, {
            "status": "MISMATCH",
            "applicationId": "TDR-BLANK",
            "mismatches": [{"stage": "OWNER_DETAIL", "field": "samagra", "blockchainValue": None, "tdrDatabaseValue": "1"}],
        }, "2026-11-29T00:00:00Z")
        self.assertIsNone(blank_only)
        self.assertEqual(callbacks, [])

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

    def test_profile_fields_do_not_change_the_login(self):
        import base64
        import tempfile

        from schedulermp.approval import authenticate_directory, read_upload, save_upload, update_profile

        directory = {
            "operator": {"username": "admin", "password": "admin"},
            "superadmin": {"username": "superadmin", "password": "admin"},
            "admins": [{"username": f"admin{index}", "password": "admin"} for index in range(1, 6)],
        }
        updated, changes = update_profile(
            directory,
            "admin1",
            {"name": "Kuldeep", "department": "TDR", "contactNumber": "9876543210", "designation": "Officer", "email": "kuldeep@example.com"},
        )
        self.assertEqual(updated["admins"][0]["username"], "admin1")
        self.assertEqual(updated["admins"][0]["password"], "admin")
        self.assertEqual(updated["admins"][0]["name"], "Kuldeep")
        self.assertEqual(changes["email"]["to"], "kuldeep@example.com")
        self.assertEqual(authenticate_directory(updated, "admin1", "admin")["role"], "admin")
        with tempfile.TemporaryDirectory() as folder:
            meta = save_upload(folder, "profiles/admin1", "note.pdf", "application/pdf", base64.b64encode(b"%PDF-1.4").decode(), "superadmin", "2026-12-15T04:30:00Z")
            self.assertEqual(read_upload(folder, meta["storedName"]), b"%PDF-1.4")
        case, _rows = open_case(None, MISMATCH, "2026-12-15T04:30:00Z")
        case = decide(case, "admin1", "admin", "ACCEPT", "", "2026-12-15T04:31:00Z")
        case["votes"]["admin1"]["document"] = {"fileName": "note.pdf"}
        self.assertEqual(case["status"], "PENDING")
        self.assertEqual(case["votes"]["admin1"]["decision"], "ACCEPT")

    def test_admin_edit_history_shows_old_and_new_without_the_password(self):
        from schedulermp.approval import account_changes, history_entries, public_accounts, update_profile

        directory = {
            "operator": {"username": "admin", "password": "admin"},
            "superadmin": {"username": "superadmin", "password": "admin"},
            "admins": [{"username": f"admin{index}", "password": "admin"} for index in range(1, 6)] + ["not-a-row"],
        }
        shown = public_accounts(directory)
        self.assertEqual([row["username"] for row in shown if row["role"] == "admin"], [f"admin{index}" for index in range(1, 6)])
        self.assertTrue(all("password" not in row for row in shown))
        updated, changes = update_profile(directory, "admin2", {"name": "Nitin", "email": "nitin@example.com"})
        self.assertEqual(changes["name"], {"from": "", "to": "Nitin"})
        self.assertEqual(updated["admins"][1]["password"], "admin")
        with self.assertRaises(ValueError):
            update_profile(directory, "", {"name": "X"})
        with self.assertRaises(ValueError):
            update_profile(directory, "missing", {"name": "X"})
        with self.assertRaises(ValueError):
            update_profile(directory, "admin1", {"email": "not-an-email"})
        with self.assertRaises(ValueError):
            update_profile(directory, "admin1", {"contactNumber": "12"})
        login = account_changes(directory, "admin", "admin1", "kuldeep", "secret-value")
        self.assertEqual(login["username"], {"from": "admin1", "to": "kuldeep"})
        self.assertEqual(login["password"], {"from": "(hidden)", "to": "(updated)"})
        self.assertNotIn("secret-value", str(login))
        same = account_changes(directory, "admin", "admin1", "", "admin")
        self.assertEqual(same, {})
        history = history_entries([
            {"at": "2026-12-15T05:00:00Z", "actor": "superadmin", "action": "PROFILE_UPDATE", "target": "admin2", "changes": changes},
            {"at": "2026-12-15T05:01:00Z", "actor": "superadmin", "action": "ACCOUNT_UPDATE", "target": "admin1", "admin": "admin1", "changes": {"password": "secret-value", "username": login["username"]}},
            {"at": "2026-12-15T05:02:00Z", "actor": "superadmin", "action": "PROFILE_UPDATE", "target": "admin3", "changes": {"name": {"from": "A", "to": "B"}}},
        ], "admin1")
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["actor"], "superadmin")
        self.assertEqual(history[0]["admin"], "admin1")
        password = next(item for item in history[0]["details"] if item["field"] == "password")
        self.assertEqual(password["oldValue"], "(hidden)")
        self.assertEqual(password["newValue"], "(updated)")
        self.assertNotIn("secret-value", str(history))

    def test_a_changed_tdr_value_starts_a_new_version_and_keeps_the_old_votes(self):
        from schedulermp.approval import merge_detected, revalidate_before_commit

        first, _rows = open_case(None, _value("200", "100"), "2026-12-17T00:00:00Z")
        self.assertEqual(first["version"], 1)
        first = decide(first, "admin1", "admin", "ACCEPT", "", "2026-12-17T00:00:01Z")
        again, more = open_case(first, _value("200", "100"), "2026-12-17T00:00:02Z")
        self.assertIs(again, first)
        self.assertEqual(more, [])
        second, _rows = open_case(first, _value("300", "100"), "2026-12-17T00:00:03Z")
        self.assertEqual(second["version"], 2)
        self.assertEqual(second["votes"], {})
        self.assertEqual(second["status"], "PENDING")
        self.assertEqual(second["versions"][0]["status"], "SUPERSEDED")
        self.assertEqual(second["versions"][0]["votes"]["admin1"]["decision"], "ACCEPT")
        self.assertIn("300", second["message"])
        third, _rows = open_case(second, _value("400", "100"), "2026-12-17T00:00:04Z")
        self.assertEqual(third["version"], 3)
        self.assertEqual([item["version"] for item in third["versions"]], [1, 2])
        self.assertEqual(third["versions"][0]["mismatches"][0]["tdrDatabaseValue"], "200")
        matched, action, callbacks = revalidate_before_commit(third, _value("400", "100"), "2026-12-17T00:00:05Z")
        self.assertEqual(action, "commit")
        self.assertEqual(callbacks, [])
        self.assertEqual(matched["version"], 3)
        corrected, action, callbacks = revalidate_before_commit(first, {"status": "MATCH", "mismatches": []}, "2026-12-17T00:00:06Z")
        self.assertEqual(action, "superseded")
        self.assertEqual(callbacks, [])
        self.assertEqual(corrected["version"], 2)
        self.assertEqual(corrected["votes"], {})
        self.assertEqual(corrected["mismatches"][0]["tdrDatabaseValue"], "100")
        self.assertEqual(corrected["mismatches"][0]["previousTdrValue"], "200")
        self.assertEqual(corrected["versions"][0]["votes"]["admin1"]["decision"], "ACCEPT")
        blocked, action, _callbacks = revalidate_before_commit(third, {"status": "API_FAILURE"}, "2026-12-17T00:00:07Z")
        self.assertEqual(action, "blocked")
        self.assertEqual(blocked["version"], 3)
        unchanged = open_case(None, {"status": "MATCH", "applicationId": "TDR1", "mismatches": []}, "2026-12-17T00:00:08Z")
        self.assertEqual(unchanged, (None, []))
        resolved, clear_rows = open_case(third, {"status": "MATCH", "applicationId": "TDR1", "mismatches": []}, "2026-12-17T00:00:09Z")
        self.assertEqual(resolved["status"], "RESOLVED")
        self.assertEqual(resolved["history"][-1]["action"], "RESOLVED")
        self.assertTrue(clear_rows)
        self.assertFalse(clear_rows[0]["flag"])
        merged = merge_detected(third, _value("450", "100")["mismatches"])
        self.assertEqual(merged[0]["tdrDatabaseValue"], "450")
        self.assertIsNone(merge_detected(third, _value("400", "100")["mismatches"]))
        from schedulermp.approval import approval_audit

        trail = approval_audit(third)
        self.assertEqual(trail["activeVersion"], 3)
        self.assertEqual(trail["active"]["votes"], {})
        self.assertEqual(len(trail["audit"]), 2)
        self.assertEqual(trail["audit"][0]["status"], "SUPERSEDED")
        self.assertEqual(trail["audit"][0]["votes"]["admin1"]["decision"], "ACCEPT")

    def test_renamed_admin_keeps_the_same_account_votes_and_counts(self):
        from schedulermp.approval import (
            admin_actions,
            admin_counts,
            authenticate_directory,
            ensure_profiles,
            rekey_admin_cases,
            repair_admin_cases,
            update_login,
            votes_for_current_admins,
        )

        directory = ensure_profiles({
            "operator": {"username": "admin", "password": "admin"},
            "superadmin": {"username": "superadmin", "password": "admin"},
            "admins": [{"username": f"admin{index}", "password": "admin", "name": f"Admin {index}"} for index in range(1, 6)],
        })
        account_id = directory["admins"][0]["id"]
        case, _rows = open_case(None, MISMATCH, "2026-12-22T00:00:00Z")
        case = decide(case, "admin1", "admin", "ACCEPT", "", "2026-12-22T00:00:01Z")
        other, _rows = open_case(None, {**MISMATCH, "applicationId": "TDR2"}, "2026-12-22T00:00:02Z")
        cases = {"TDR1": case, "TDR2": other}
        before = admin_counts(cases, directory)[0]
        self.assertEqual(before["accepted"], 1)
        self.assertEqual(before["pending"], 1)
        updated = update_login(directory, "admin", "admin1", "F", "secret", "F")
        self.assertEqual(updated["admins"][0]["id"], account_id)
        self.assertEqual(updated["admins"][0]["username"], "F")
        self.assertEqual(updated["admins"][0]["name"], "F")
        self.assertEqual(updated["admins"][0]["previousUsernames"], ["admin1"])
        self.assertIsNone(authenticate_directory(updated, "admin1", "admin"))
        self.assertEqual(authenticate_directory(updated, "F", "secret")["role"], "admin")
        moved = rekey_admin_cases(cases, "admin1", "F")
        self.assertEqual(moved["TDR1"]["votes"]["F"]["decision"], "ACCEPT")
        self.assertEqual(moved["TDR1"]["votes"]["F"]["performedBy"], "admin1")
        accepted_event = next(item for item in moved["TDR1"]["history"] if item.get("action") == "ACCEPT")
        self.assertEqual(accepted_event["by"], "admin1")
        self.assertNotIn("admin1", moved["TDR1"]["votes"])
        with self.assertRaises(ValueError):
            decide(moved["TDR1"], "F", "admin", "ACCEPT", "", "2026-12-22T00:00:03Z", [row["username"] for row in updated["admins"]])
        moved["TDR2"] = decide(moved["TDR2"], "F", "admin", "ACCEPT", "", "2026-12-22T00:00:04Z", [row["username"] for row in updated["admins"]])
        after = admin_counts(moved, updated)[0]
        self.assertEqual(after["accepted"], 2)
        self.assertEqual(after["pending"], 0)
        accepted = admin_actions(moved, updated, "F", "accepted")
        self.assertEqual([row["performedBy"] for row in accepted], ["admin1", "F"])
        self.assertEqual(accepted[0]["originallyPerformedBy"], "admin1")
        self.assertEqual(accepted[0]["currentAdmin"], "F")
        self.assertEqual(accepted[0]["accountOwner"], "F")
        self.assertEqual(accepted[0]["applicationId"], "TDR1")
        self.assertEqual(accepted[0]["at"], "2026-12-22T00:00:01Z")
        history = accepted[0]["history"]
        self.assertEqual([(item["performedBy"], item["action"], item["currentOwner"]) for item in history], [("admin1", "ACCEPT", "F")])
        self.assertEqual(accepted[1]["originallyPerformedBy"], "F")
        self.assertEqual([(item["performedBy"], item["action"]) for item in accepted[1]["history"]], [("F", "ACCEPT")])
        pending_other = admin_actions({"TDR2": other}, directory, "admin1", "pending")
        self.assertEqual(pending_other[0]["applicationId"], "TDR2")
        self.assertEqual(pending_other[0]["currentAdmin"], "admin1")
        self.assertEqual(pending_other[0]["history"], [])
        rejected_case, _rows = open_case(None, {**MISMATCH, "applicationId": "TDR3"}, "2026-12-22T00:00:05Z")
        rejected_case = decide(rejected_case, "admin2", "admin", "ACCEPT", "", "2026-12-22T00:00:06Z")
        rejected_case = decide(rejected_case, "admin1", "admin", "REJECT", "wrong owner", "2026-12-22T00:00:07Z")
        moved_reject = rekey_admin_cases({"TDR3": rejected_case}, "admin1", "F")
        rejected = admin_actions(moved_reject, updated, "F", "rejected")
        self.assertEqual(rejected[0]["originallyPerformedBy"], "admin1")
        self.assertEqual(rejected[0]["accountOwner"], "F")
        self.assertEqual(
            [(item["performedBy"], item["action"], item["currentOwner"]) for item in rejected[0]["history"]],
            [("admin2", "ACCEPT", "admin2"), ("admin1", "REJECT", "F")],
        )
        kept = update_login(updated, "admin", "F", "F", "", "Admin F")
        self.assertEqual(kept["admins"][0]["password"], "secret")
        self.assertEqual(kept["admins"][0]["name"], "Admin F")
        self.assertEqual(kept["admins"][0]["id"], account_id)
        leftover = {"TDR1": case, "TDR2": other}
        repaired = repair_admin_cases(leftover, updated)
        self.assertEqual(repaired["TDR1"]["votes"]["F"]["performedBy"], "admin1")
        self.assertNotIn("admin1", repaired["TDR1"]["votes"])
        shown = votes_for_current_admins(case["votes"], updated)
        self.assertEqual(shown["F"]["decision"], "ACCEPT")
        self.assertEqual(shown["F"]["performedBy"], "admin1")
        doubled = dict(moved["TDR1"])
        doubled["history"] = list(moved["TDR1"]["history"]) + [{"at": "2026-12-22T00:00:09Z", "action": "ACCEPT", "by": "admin1", "cycle": 1}]
        self.assertEqual(len(admin_actions({"TDR1": doubled}, updated, "F", "accepted")), 1)

    def test_a_later_verify_adds_the_new_mismatch_and_keeps_the_old_one(self):
        first, _rows = open_case(None, _value("200", "100"), "2026-12-23T00:00:00Z")
        later = {
            "status": "MISMATCH",
            "applicationId": "TDR1",
            "message": "differs",
            "mismatches": [
                {"stage": "DRC_UPLOAD", "field": "actual_tdr", "ownerId": "405", "blockchainValue": "100", "tdrDatabaseValue": "200"},
                {"stage": "GENERATING_AREA", "field": "project_name", "blockchainValue": "Old", "tdrDatabaseValue": "New"},
            ],
        }
        second, callbacks = open_case(first, later, "2026-12-23T00:00:01Z")
        self.assertEqual(second["version"], 2)
        self.assertEqual(second["status"], "PENDING")
        self.assertEqual(second["votes"], {})
        fields = {row["field"] for row in second["mismatches"]}
        self.assertEqual(fields, {"actual_tdr", "project_name"})
        self.assertTrue(callbacks)
        rejected = decide(first, "admin1", "admin", "REJECT", "wrong", "2026-12-23T00:00:02Z")
        reopened, _rows = open_case(rejected, later, "2026-12-23T00:00:03Z")
        self.assertEqual(reopened["status"], "PENDING")
        self.assertEqual(reopened["version"], 2)
        self.assertEqual({row["field"] for row in reopened["mismatches"]}, {"actual_tdr", "project_name"})
        from schedulermp.approval import cumulative_mismatches

        kept = cumulative_mismatches(
            first,
            [{"stage": "GENERATING_AREA", "field": "project_name", "blockchainValue": "Old", "tdrDatabaseValue": "New"}],
            [{"stage": "GENERATING_AREA", "field": "project_name", "ownerId": "", "certificateNo": ""}],
        )
        self.assertEqual({row["field"] for row in kept}, {"actual_tdr", "project_name"})
        dropped = cumulative_mismatches(
            first,
            [{"stage": "GENERATING_AREA", "field": "project_name", "blockchainValue": "Old", "tdrDatabaseValue": "New"}],
            [
                {"stage": "DRC_UPLOAD", "field": "actual_tdr", "ownerId": "405", "certificateNo": ""},
                {"stage": "GENERATING_AREA", "field": "project_name", "ownerId": "", "certificateNo": ""},
            ],
        )
        self.assertEqual({row["field"] for row in dropped}, {"project_name"})


def _value(tdr: str, chain: str) -> dict:
    return {
        "status": "MISMATCH",
        "applicationId": "TDR1",
        "message": "differs",
        "mismatches": [
            {"stage": "DRC_UPLOAD", "field": "actual_tdr", "ownerId": "405", "blockchainValue": chain, "tdrDatabaseValue": tdr}
        ],
    }


if __name__ == "__main__":
    unittest.main()
