import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.state_store import StateStore


class StateStoreMergeTests(unittest.TestCase):
    def test_loading_new_scan_scope_resets_existing_seen_ids(self):
        state = {
            "exhibition_no": "E20261225",
            "seen_ids": ["old-car"],
        }

        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.json"
            state_path.write_text(json.dumps(state), encoding="utf-8")
            store = StateStore(
                str(state_path),
                exhibition_no="E20261225",
                scope_id="electric-2026-2027-all-centers-v1",
            )

            self.assertEqual(store.load(), [])
            store.save([])
            saved = json.loads(state_path.read_text(encoding="utf-8"))

        self.assertEqual(
            saved["scan_scope_id"],
            "electric-2026-2027-all-centers-v1",
        )

    def test_merge_resets_seen_ids_when_exhibition_changes(self):
        remote_state = {
            "exhibition_no": "E20261158",
            "seen_ids": ["old-car"],
            "last_updated": "2026-11-30 11:55:28",
        }
        local_state = {
            "exhibition_no": "E20261225",
            "seen_ids": ["new-car"],
            "last_updated": "2026-12-02 09:00:00",
        }

        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.json"
            state_path.write_text(json.dumps(local_state), encoding="utf-8")
            with patch(
                "subprocess.check_output",
                return_value=json.dumps(remote_state),
            ):
                StateStore.merge_with_remote(str(state_path))

            merged = json.loads(state_path.read_text(encoding="utf-8"))

        self.assertEqual(merged["exhibition_no"], "E20261225")
        self.assertEqual(merged["seen_ids"], ["new-car"])

    def test_merge_unions_seen_ids_for_same_exhibition(self):
        remote_state = {
            "exhibition_no": "E20261225",
            "seen_ids": ["known-car"],
            "last_updated": "2026-12-02 09:00:00",
        }
        local_state = {
            "exhibition_no": "E20261225",
            "seen_ids": ["new-car", "known-car"],
            "last_updated": "2026-12-02 09:01:00",
        }

        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.json"
            state_path.write_text(json.dumps(local_state), encoding="utf-8")
            with patch(
                "subprocess.check_output",
                return_value=json.dumps(remote_state),
            ):
                StateStore.merge_with_remote(str(state_path))

            merged = json.loads(state_path.read_text(encoding="utf-8"))

        self.assertEqual(merged["seen_ids"], ["known-car", "new-car"])

    def test_merge_discards_ids_from_a_different_scan_scope(self):
        remote_state = {
            "exhibition_no": "E20261225",
            "seen_ids": ["old-scope-car"],
            "last_updated": "2026-12-02 09:00:00",
        }
        local_state = {
            "exhibition_no": "E20261225",
            "scan_scope_id": "electric-2026-2027-all-centers-v1",
            "seen_ids": ["current-scope-car"],
            "last_updated": "2026-12-02 09:01:00",
        }

        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.json"
            state_path.write_text(json.dumps(local_state), encoding="utf-8")
            with patch(
                "subprocess.check_output",
                return_value=json.dumps(remote_state),
            ):
                StateStore.merge_with_remote(str(state_path))

            merged = json.loads(state_path.read_text(encoding="utf-8"))

        self.assertEqual(merged["seen_ids"], ["current-scope-car"])
        self.assertEqual(
            merged["scan_scope_id"],
            "electric-2026-2027-all-centers-v1",
        )


if __name__ == "__main__":
    unittest.main()
