"""Shared test setup: point webapp at a throwaway vault so tests never touch real notes."""
import json
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import webapp  # noqa: E402

ROSTER = {
    "Abraham Chambers": "Jon",
    "Barton Pimberly": "Charlie",
    "Cole Todd": "Max",
}


class VaultTestCase(unittest.TestCase):
    """Each test gets an empty vault in a temp dir and a temp settings file path."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ttrpg-notes-test-")
        self.vault = os.path.join(self.tmp, "vault")
        os.makedirs(self.vault)
        self._orig_settings_file = webapp.SETTINGS_FILE
        webapp.SETTINGS_FILE = os.path.join(self.tmp, "coc_settings.json")
        s = json.loads(json.dumps(webapp.DEFAULT_SETTINGS))
        s["vault_path"] = self.vault
        s["roster"] = dict(ROSTER)
        webapp.apply_settings(s)
        self.client = webapp.app.test_client()

    def tearDown(self):
        webapp.SETTINGS_FILE = self._orig_settings_file
        shutil.rmtree(self.tmp, ignore_errors=True)

    # --- helpers -------------------------------------------------------------
    def note_path(self, etype, name):
        return os.path.join(webapp.ENTITY_FOLDERS[etype], name + ".md")

    def log_path(self, title):
        return os.path.join(webapp.LOGS_DIR, title + ".md")

    def read(self, path):
        with open(path, encoding="utf-8") as f:
            return f.read()

    def write_note(self, etype, name, content):
        path = self.note_path(etype, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)
        return path

    def save(self, **data):
        data.setdefault("real_date", "2026-11-06")
        data.setdefault("ingame_date", "1921-03-18")
        resp = self.client.post("/save", json=data)
        return resp.status_code, resp.get_json()
