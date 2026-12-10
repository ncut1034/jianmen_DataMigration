import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from migration_preflight import PreflightError
from migration_runtime import Stage, build_account_plan


def user(user_id, login):
    return {"kind": "user", "id": user_id, "login": login, "name": "",
            "dept": None, "status": "0"}


class AccountPlanTests(unittest.TestCase):
    def test_numeric_usernames_keep_their_digits_and_leading_zeros(self):
        rows = [user("2", "001234"), user("3", "u001234"), user("4", "1234")]
        accounts, _ = build_account_plan(rows)
        self.assertEqual([account["username"] for account in accounts], ["001234", "u001234", "1234"])
        self.assertEqual(accounts[0]["legacy"]["userId"], "2")
        self.assertEqual(accounts[0]["legacy"]["loginName"], "001234")

    def test_real_duplicate_requires_an_explicit_mapping(self):
        rows = [user("2", "001234"), user("3", " 001234 ")]
        with self.assertRaisesRegex(PreflightError, "目标账号重名.*2、3"):
            build_account_plan(rows)
        accounts, _ = build_account_plan(rows, {"3": "009876"})
        self.assertEqual([account["username"] for account in accounts], ["001234", "009876"])

    def test_resume_uses_committed_username_from_previous_script(self):
        with TemporaryDirectory() as directory:
            path = Path(directory)
            (path / "source-resources.json").write_text("{}", encoding="utf-8")
            stage = Stage(path, config={"mysql": "ry", "new_mongo": "glowlink"})
            stage.wait = Mock()
            stage.exec = Mock(return_value=json.dumps(user("2", "001234")))
            stage.mongo = Mock(return_value=[["2", "u001234"]])
            stage.install_accounts = Mock()
            migration = Mock(state={"phase": "accounts_pending", "account_overrides": {}},
                             account_map_file=None)

            stage.finish(migration, "TestPassword1")

            args, kwargs = stage.install_accounts.call_args
            accounts = args[0]
            self.assertEqual(accounts[0]["username"], "u001234")
            self.assertTrue(kwargs["already_committed"])
            migration.update.assert_called_once_with(phase="candidate_ready")


if __name__ == "__main__":
    unittest.main()
