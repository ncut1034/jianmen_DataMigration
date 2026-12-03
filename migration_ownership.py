"""Build candidate ownership and minimal folder traversal permissions."""

import re


OWNER_SUFFIX = re.compile(r"Auth\.@([0-9]*)$")
FOLDER_TYPES = {"folder", "toolFolder"}


def ownership_plan(resources, members, root):
    rows = []
    for resource in resources:
        name = resource["name"]
        marker = OWNER_SUFFIX.search(name)
        legacy = (marker[1].lstrip("0") or "0") if marker and marker[1] else None
        owner = members.get(legacy, root)
        clean_name = name[:marker.start()] if marker else name
        reason = ("matched" if owner != root else "legacy_admin" if legacy == "1" else
                  "user_not_imported" if legacy is not None else "no_owner_id")
        rows.append({**resource, "name": clean_name if clean_name.strip() else name,
                     "oldName": name, "legacyUserId": legacy,
                     "owner": owner, "reason": reason, "folderReaders": [], "independent": False})
    by_id = {(row["collection"], row["id"]): row for row in rows}
    for row in rows:
        parent = row.get("parent")
        seen = {row["id"]}
        while parent:
            folder = by_id.get((row["collection"], parent))
            if not folder or folder["type"] not in FOLDER_TYPES or parent in seen:
                row["folderIssue"] = "invalid_parent_chain"
                break
            if folder["owner"] != row["owner"]:
                if parent == row["parent"]:
                    row["independent"] = True
                if row["owner"] != root and row["owner"] not in folder["folderReaders"]:
                    folder["folderReaders"].append(row["owner"])
            seen.add(parent)
            parent = folder.get("parent")
    return rows
