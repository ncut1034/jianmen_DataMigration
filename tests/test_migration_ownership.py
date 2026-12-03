import unittest

from migration_ownership import ownership_plan


class ResourceOwnershipTests(unittest.TestCase):
    def test_final_marker_only_and_cross_owner_folder_access(self):
        rows = [
            {"collection": "apps", "id": "folder", "type": "folder", "name": "项目Auth.@1"},
            {"collection": "apps", "id": "app", "type": "advanced", "parent": "folder",
             "name": "搜索Auth.@2Auth.@00102"},
            {"collection": "datasets", "id": "unknown", "type": "dataset", "name": "资料Auth.@999"},
            {"collection": "datasets", "id": "literal", "type": "dataset", "name": "Auth.@102 样例"},
        ]
        folder, app, unknown, literal = ownership_plan(rows, {"102": "member"}, "root")
        self.assertEqual((app["name"], app["owner"]), ("搜索Auth.@2", "member"))
        self.assertTrue(app["independent"])
        self.assertEqual(folder["folderReaders"], ["member"])
        self.assertEqual((unknown["name"], unknown["owner"]), ("资料", "root"))
        self.assertEqual(literal["name"], "Auth.@102 样例")
