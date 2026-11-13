"""Vault lookups and the full /analyze -> /save flow, run against a throwaway vault."""
import os
import unittest
from unittest import mock

from helpers import VaultTestCase, webapp

SESSION_1 = """March 18, 1921 -
It's hot and humid. We meet Augustus Larkin at the Bar Cordano.
Jessie Hughes shows us to the back room. Larkin introduces Luis Mendoza.
Barton recognizes the artifacts. We have rooms at the Hotel Mari.
Jesse tells us his name is actually Jackson Elias."""

SESSION_2 = """March 19, 1921 -
Larkin looks worse. Luis guards the door of the Hotel Mari.
Elias and Jon go to see Professor Sanchez."""


def session_1_payload(**extra):
    data = {
        "log_title": "Log 01 - The Meeting at Bar Cordano",
        "raw_notes": SESSION_1,
        "pcs": ["Barton Pimberly", "Abraham Chambers"],
        "npcs": ["Augustus Larkin", "Luis Mendoza", "Jackson Elias"],
        "locations": ["Bar Cordano", "Hotel Mari"],
        "clues": ["artifacts"],
        "npc_locations": [{"npc": "Augustus Larkin", "location": "Bar Cordano"},
                          {"npc": "Luis Mendoza", "location": "Bar Cordano"}],
        "clue_sources": [{"clue": "artifacts", "source": "Larkin"}],
        "aliases": [{"name": "Jackson Elias", "alias": "Jessie Hughes"}],
    }
    data.update(extra)
    return data


class TestFindExisting(VaultTestCase):
    def setUp(self):
        super().setUp()
        self.write_note("npc", "Augustus Larkin", "---\ntype: npc\n---\n# Augustus Larkin\n")
        self.write_note("npc", "Jackson Elias", '---\ntype: npc\naliases:\n  - "Jessie Hughes"\n---\n')
        self.write_note("npc", "Luis Mendoza", "# Luis Mendoza\n")
        self.write_note("npc", "Luis Alvarez", "# Luis Alvarez\n")

    def test_exact_match_ignores_case(self):
        self.assertEqual(webapp.find_existing("augustus larkin", "npc"), "Augustus Larkin")

    def test_saved_alias_matches(self):
        self.assertEqual(webapp.find_existing("Jessie Hughes", "npc"), "Jackson Elias")
        self.assertEqual(webapp.find_existing("Jessie Hughes", "npc", fuzzy=False), "Jackson Elias")

    def test_unique_single_word_matches_only_when_fuzzy(self):
        self.assertEqual(webapp.find_existing("Larkin", "npc"), "Augustus Larkin")
        self.assertIsNone(webapp.find_existing("Larkin", "npc", fuzzy=False))

    def test_ambiguous_single_word_does_not_match(self):
        self.assertIsNone(webapp.find_existing("Luis", "npc"))

    def test_close_spelling_matches(self):
        self.assertEqual(webapp.find_existing("Augustus Larkins", "npc"), "Augustus Larkin")
        self.assertIsNone(webapp.find_existing("Augustine Lark", "npc"))

    def test_lookup_is_per_type(self):
        self.assertIsNone(webapp.find_existing("Augustus Larkin", "location"))


class TestNextLogInfo(VaultTestCase):
    def test_empty_vault_starts_at_log_01(self):
        self.assertEqual(webapp.get_next_log_info(), ("Log 01 - ", ""))

    def test_uses_highest_numbered_log_and_its_date(self):
        os.makedirs(webapp.LOGS_DIR)
        for name, date in (("Log 02 - B", "1921-03-19"), ("Log 10 - J", "1921-04-02"), ("Log 9 - I", "1921-04-01")):
            with open(self.log_path(name), "w") as f:
                f.write(f"---\ntype: log\nin_game_date: {date}\n---\n")
        self.assertEqual(webapp.get_next_log_info(), ("Log 11 - ", "1921-04-02"))


class TestSaveFirstSession(VaultTestCase):
    def setUp(self):
        super().setUp()
        self.status, self.body = self.save(**session_1_payload())

    def test_save_succeeds_and_counts_notes(self):
        self.assertEqual(self.status, 200, self.body)
        self.assertEqual(self.body["next_log_title"], "Log 02 - ")
        self.assertEqual(self.body["created"], 8)  # 2 PCs, 3 NPCs, 2 locations, 1 clue

    def test_log_frontmatter_and_entity_lists(self):
        log = self.read(self.log_path("Log 01 - The Meeting at Bar Cordano"))
        self.assertTrue(log.startswith("---\ntype: log\nlog_number: 1\nreal_date: 2026-11-06\n"
                                       "in_game_date: 1921-03-18\n---\n"))
        self.assertIn("- **NPCs Encountered:** [[Augustus Larkin]], [[Luis Mendoza]], [[Jackson Elias]]", log)
        self.assertIn("- **Clues & Artifacts:** [[artifacts]]", log)

    def test_log_body_keeps_notes_verbatim_apart_from_links(self):
        log = self.read(self.log_path("Log 01 - The Meeting at Bar Cordano"))
        body = log.split("## Summary & Notes\n", 1)[1].split("\n\n## Tracked Entities", 1)[0]
        unlinked = webapp.re.sub(r"\[\[([^|\]]+\|)?([^\]]+)\]\]", r"\2", body)
        self.assertEqual(unlinked, SESSION_1)

    def test_log_links_first_mentions_including_aliases(self):
        log = self.read(self.log_path("Log 01 - The Meeting at Bar Cordano"))
        self.assertIn("We meet [[Augustus Larkin]] at the [[Bar Cordano]].", log)
        self.assertIn("[[Jackson Elias|Jessie Hughes]] shows us", log)
        self.assertIn("[[Barton Pimberly|Barton]] recognizes the [[artifacts]]", log)
        self.assertEqual(log.count("[[Augustus Larkin"), 2)  # once in the body, once in the entity list

    def test_npc_note_has_location_and_log_history(self):
        note = self.read(self.note_path("npc", "Augustus Larkin"))
        self.assertIn('created_from: "[[Log 01 - The Meeting at Bar Cordano]]"', note)
        self.assertIn("## Associated Locations\n- [[Bar Cordano]]\n", note)
        self.assertIn("## Log History\n- [[Log 01 - The Meeting at Bar Cordano]]\n", note)

    def test_location_note_lists_people_met_there(self):
        note = self.read(self.note_path("location", "Bar Cordano"))
        self.assertIn("## Associated People\n- [[Augustus Larkin]]\n- [[Luis Mendoza]]\n", note)

    def test_alias_is_saved_to_frontmatter(self):
        fm, _ = webapp.split_frontmatter(self.read(self.note_path("npc", "Jackson Elias")))
        self.assertEqual(webapp.get_aliases(fm), ["Jessie Hughes"])

    def test_pc_note_gets_player_and_name_aliases(self):
        fm, _ = webapp.split_frontmatter(self.read(self.note_path("pc", "Barton Pimberly")))
        self.assertIn('player: "Charlie"', fm)
        self.assertEqual(webapp.get_aliases(fm), ["Barton", "Pimberly", "Charlie"])

    def test_clue_source_resolves_short_name_to_npc_link(self):
        note = self.read(self.note_path("clue", "artifacts"))
        self.assertIn("## Discovery & Origin\n- Discovered via: [[Augustus Larkin]]\n", note)


class TestSaveSecondSession(VaultTestCase):
    """The important part: a later session must update existing notes, not duplicate them."""

    def setUp(self):
        super().setUp()
        status, body = self.save(**session_1_payload())
        self.assertEqual(status, 200, body)
        # User hand-edits a note between sessions.
        path = self.note_path("npc", "Augustus Larkin")
        self.write_note("npc", "Augustus Larkin",
                        self.read(path).replace("*Manual observations and notes.*", "Has malaria (claims)."))
        self.status, self.body = self.save(
            log_title="Log 02 - The Hotel",
            raw_notes=SESSION_2,
            ingame_date="1921-03-19",
            pcs=["Abraham Chambers"],
            npcs=["Augustus Larkin", "Luis Mendoza", "Jackson Elias", "Professor Sanchez"],
            locations=["hotel mari"],
            clues=[],
            npc_locations=[{"npc": "Luis", "location": "Hotel Mari"}],
            clue_sources=[],
            aliases=[],
        )

    def test_second_save_updates_instead_of_creating(self):
        self.assertEqual(self.status, 200, self.body)
        self.assertEqual(self.body["created"], 1)  # only Professor Sanchez is new
        self.assertEqual(sorted(webapp.list_notes(webapp.NPCS_DIR)),
                         ["Augustus Larkin", "Jackson Elias", "Luis Mendoza", "Professor Sanchez"])
        self.assertEqual(webapp.list_notes(webapp.LOCATIONS_DIR), ["Bar Cordano", "Hotel Mari"])

    def test_log_history_is_chronological(self):
        note = self.read(self.note_path("npc", "Augustus Larkin"))
        self.assertIn("## Log History\n- [[Log 01 - The Meeting at Bar Cordano]]\n- [[Log 02 - The Hotel]]\n", note)

    def test_hand_edits_survive(self):
        self.assertIn("Has malaria (claims).", self.read(self.note_path("npc", "Augustus Larkin")))

    def test_associations_accumulate(self):
        note = self.read(self.note_path("npc", "Luis Mendoza"))
        self.assertIn("## Associated Locations\n- [[Bar Cordano]]\n- [[Hotel Mari]]\n", note)

    def test_saved_alias_and_player_name_link_in_later_session(self):
        log = self.read(self.log_path("Log 02 - The Hotel"))
        self.assertIn("[[Augustus Larkin|Larkin]] looks worse", log)
        self.assertIn("[[Luis Mendoza|Luis]] guards", log)
        self.assertIn("[[Jackson Elias|Elias]] and [[Abraham Chambers|Jon]] go", log)
        self.assertIn("[[Professor Sanchez]]", log)

    def test_existing_location_keeps_its_spelling(self):
        log = self.read(self.log_path("Log 02 - The Hotel"))
        self.assertIn("- **Locations Visited:** [[Hotel Mari]]", log)


class TestLeadingArticle(VaultTestCase):
    """A place saved as 'The Black Lantern Tavern' must still link when a later session drops 'The'."""

    def save_session(self, title, notes, locations):
        status, body = self.save(log_title=title, raw_notes=notes, pcs=[], npcs=[], locations=locations,
                                 clues=[], npc_locations=[], clue_sources=[], aliases=[])
        self.assertEqual(status, 200, body)
        return self.read(self.log_path(title))

    def test_short_form_links_in_same_and_later_sessions(self):
        log1 = self.save_session("Log 01 - Docks", "We found Vance at The Black Lantern Tavern.",
                                 ["The Black Lantern Tavern"])
        self.assertIn("[[The Black Lantern Tavern]]", log1)

        log2 = self.save_session("Log 02 - Back Again", "We went back to Black Lantern Tavern at dusk.",
                                 ["Black Lantern Tavern"])
        self.assertIn("[[The Black Lantern Tavern|Black Lantern Tavern]] at dusk", log2)
        self.assertEqual(webapp.list_notes(webapp.LOCATIONS_DIR), ["The Black Lantern Tavern"])

    def test_short_form_is_not_saved_as_an_alias(self):
        self.save_session("Log 01 - Docks", "At The Black Lantern Tavern.", ["The Black Lantern Tavern"])
        fm, _ = webapp.split_frontmatter(self.read(self.note_path("location", "The Black Lantern Tavern")))
        self.assertEqual(webapp.get_aliases(fm), [])


class TestSummariesRelationshipsQuestions(VaultTestCase):
    def setUp(self):
        super().setUp()
        self.status, self.body = self.save(**session_1_payload(
            summaries=[{"name": "Larkin", "summary": "Hired us;\nlooked unwell, blamed malaria."},
                       {"name": "Hotel Mari", "summary": "Where our rooms are booked."},
                       {"name": "Nobody", "summary": "Dropped."}],
            relationships=[{"npc": "Luis Mendoza", "other": "Augustus Larkin",
                            "description": "Luis Mendoza is Augustus Larkin's batman."},
                           {"npc": "Luis Mendoza", "other": "Luis Mendoza", "description": "self"}],
            open_questions=["Why won't the locals go near Luis?", " ", "why won't the locals go near Luis?"],
        ))
        self.assertEqual(self.status, 200, self.body)

    def test_summary_is_written_beside_the_session(self):
        note = self.read(self.note_path("npc", "Augustus Larkin"))
        self.assertIn("## Log History\n- [[Log 01 - The Meeting at Bar Cordano]]: "
                      "Hired us; looked unwell, blamed malaria.\n", note)
        self.assertIn("- [[Log 01 - The Meeting at Bar Cordano]]: Where our rooms are booked.",
                      self.read(self.note_path("location", "Hotel Mari")))

    def test_entities_without_summary_keep_plain_history_line(self):
        note = self.read(self.note_path("npc", "Jackson Elias"))
        self.assertIn("## Log History\n- [[Log 01 - The Meeting at Bar Cordano]]\n", note)

    def test_relationship_is_written_to_both_notes_above_log_history(self):
        luis = self.read(self.note_path("npc", "Luis Mendoza"))
        larkin = self.read(self.note_path("npc", "Augustus Larkin"))
        self.assertIn("## Relationships\n- [[Augustus Larkin]]: Luis Mendoza is Augustus Larkin's batman.\n\n"
                      "## Log History", luis)
        self.assertIn("## Relationships\n- [[Luis Mendoza]]: Luis Mendoza is Augustus Larkin's batman.\n", larkin)
        self.assertNotIn("self", luis)

    def test_open_questions_become_checkboxes_in_the_log(self):
        log = self.read(self.log_path("Log 01 - The Meeting at Bar Cordano"))
        self.assertIn("\n## Open Questions\n- [ ] Why won't the locals go near Luis?\n\n## Tracked Entities", log)
        self.assertEqual(log.count("- [ ]"), 1)

    def test_resaving_with_edited_summary_replaces_it(self):
        status, body = self.save(**session_1_payload(
            overwrite=True,
            summaries=[{"name": "Augustus Larkin", "summary": "Hired us."}],
            relationships=[{"npc": "Augustus Larkin", "other": "Luis Mendoza",
                            "description": "Luis Mendoza is Augustus Larkin's batman."}],
        ))
        self.assertEqual(status, 200, body)
        note = self.read(self.note_path("npc", "Augustus Larkin"))
        self.assertIn("- [[Log 01 - The Meeting at Bar Cordano]]: Hired us.\n", note)
        self.assertNotIn("malaria", note)
        self.assertEqual(note.count("- [[Log 01 - The Meeting at Bar Cordano]]"), 1)
        self.assertEqual(note.count("- [[Luis Mendoza]]: "), 1)

    def test_later_session_appends_new_summary(self):
        self.save(log_title="Log 02 - Airport", raw_notes="We met Larkin at the airport.",
                  pcs=[], npcs=["Augustus Larkin"], locations=[], clues=[], npc_locations=[],
                  clue_sources=[], aliases=[],
                  summaries=[{"name": "Augustus Larkin", "summary": "Met us at the airport; seemed anxious."}])
        note = self.read(self.note_path("npc", "Augustus Larkin"))
        self.assertIn("- [[Log 01 - The Meeting at Bar Cordano]]: Hired us; looked unwell, blamed malaria.\n"
                      "- [[Log 02 - Airport]]: Met us at the airport; seemed anxious.\n", note)

    def test_dashboard_lists_open_questions(self):
        self.assertIn('TASK\nFROM "01 Logs"\nWHERE !completed', webapp.dashboard_content())


class TestSaveSafety(VaultTestCase):
    def test_existing_log_needs_overwrite_and_is_backed_up(self):
        self.save(**session_1_payload())
        status, body = self.save(**session_1_payload(raw_notes="Rewritten notes."))
        self.assertEqual(status, 409)
        self.assertEqual(body["status"], "exists")

        status, body = self.save(**session_1_payload(raw_notes="Rewritten notes.", overwrite=True))
        self.assertEqual(status, 200, body)
        backups = os.listdir(webapp.BACKUP_DIR)
        self.assertEqual(len(backups), 1)
        self.assertIn("It's hot and humid", self.read(os.path.join(webapp.BACKUP_DIR, backups[0])))
        self.assertIn("Rewritten notes.", self.read(self.log_path("Log 01 - The Meeting at Bar Cordano")))

    def test_resaving_a_session_does_not_duplicate_history_lines(self):
        self.save(**session_1_payload())
        self.save(**session_1_payload(overwrite=True))
        note = self.read(self.note_path("npc", "Augustus Larkin"))
        self.assertEqual(note.count("- [[Log 01 - The Meeting at Bar Cordano]]"), 1)
        self.assertEqual(note.count("- [[Bar Cordano]]"), 1)

    def test_bad_titles_are_rejected(self):
        self.assertEqual(self.save(**session_1_payload(log_title="Log 03 -"))[0], 400)
        self.assertEqual(self.save(**session_1_payload(log_title=""))[0], 400)
        self.assertEqual(self.save(**session_1_payload(raw_notes="  "))[0], 400)

    def test_failed_write_rolls_back_everything(self):
        self.save(**session_1_payload())
        larkin = self.read(self.note_path("npc", "Augustus Larkin"))
        real_replace, calls = os.replace, []

        def flaky_replace(src, dst):
            calls.append(dst)
            if len(calls) == 3:
                raise OSError("disk full")
            return real_replace(src, dst)

        with mock.patch.object(webapp.os, "replace", side_effect=flaky_replace), \
             mock.patch.object(webapp.app.logger, "exception"):
            status, body = self.save(**session_1_payload(log_title="Log 02 - Doomed", npcs=["Augustus Larkin",
                                                                                          "New Person"]))
        self.assertEqual(status, 500)
        self.assertIn("rolled back", body["message"])
        self.assertEqual(self.read(self.note_path("npc", "Augustus Larkin")), larkin)
        self.assertFalse(os.path.exists(self.note_path("npc", "New Person")))
        self.assertFalse(os.path.exists(self.log_path("Log 02 - Doomed")))

    def test_name_clash_across_types_gets_suffix(self):
        status, body = self.save(**session_1_payload(npcs=["Cordano"], locations=["Cordano"],
                                                     npc_locations=[], clue_sources=[], aliases=[]))
        self.assertEqual(status, 200, body)
        self.assertTrue(os.path.exists(self.note_path("npc", "Cordano")))
        self.assertTrue(os.path.exists(self.note_path("location", "Cordano (Location)")))

    def test_missing_vault_refuses_to_save(self):
        webapp.apply_settings({**webapp.SETTINGS, "vault_path": os.path.join(self.tmp, "nope")})
        status, body = self.save(**session_1_payload())
        self.assertEqual(status, 500)
        self.assertIn("Vault folder not found", body["message"])


class TestAnalyze(VaultTestCase):
    """The model is mocked; this checks the clean-up applied to whatever it returns."""

    def analyze(self, extracted, notes=SESSION_1, clues=""):
        with mock.patch.object(webapp, "model_installed", return_value=True), \
             mock.patch.object(webapp, "extract_with_ollama", return_value=extracted):
            resp = self.client.post("/analyze", json={"raw_notes": notes, "clues": clues})
        return resp.status_code, resp.get_json()

    def extracted(self, **kw):
        base = {"npcs": [], "locations": [], "clues": [], "npc_locations": [], "clue_sources": [], "aliases": []}
        base.update(kw)
        return base

    def test_pcs_and_players_are_never_npcs(self):
        _, body = self.analyze(self.extracted(npcs=["Barton", "Jon", "Abraham Chambers", "Augustus Larkin"]))
        self.assertEqual(body["npcs"], ["Augustus Larkin"])

    def test_partial_names_and_duplicates_collapse(self):
        _, body = self.analyze(self.extracted(npcs=["Augustus Larkin", "Larkin", "augustus larkin"]))
        self.assertEqual(body["npcs"], ["Augustus Larkin"])

    def test_names_snap_to_existing_notes(self):
        self.write_note("npc", "Augustus Larkin", "# Augustus Larkin\n")
        self.write_note("location", "Hotel Mari", "# Hotel Mari\n")
        _, body = self.analyze(self.extracted(npcs=["Augustus Larkins"], locations=["the hotel mari"]))
        self.assertEqual(body["npcs"], ["Augustus Larkin"])
        self.assertEqual(body["locations"], ["Hotel Mari"])
        self.assertEqual(body["existing"], {"npcs": ["Augustus Larkin"], "locations": ["Hotel Mari"], "clues": []})

    def test_alias_listed_as_separate_npc_is_merged(self):
        _, body = self.analyze(self.extracted(
            npcs=["Jessie Hughes", "Jackson Elias"],
            aliases=[{"name": "Jackson Elias", "alias": "Jessie Hughes"}],
            npc_locations=[{"npc": "Jessie Hughes", "location": "Bar Cordano"}],
            locations=["Bar Cordano"],
        ))
        self.assertEqual(body["npcs"], ["Jackson Elias"])
        self.assertEqual(body["aliases"], [{"name": "Jackson Elias", "alias": "Jessie Hughes"}])
        self.assertEqual(body["npc_locations"], [{"npc": "Jackson Elias", "location": "Bar Cordano"}])

    def test_connections_to_unknown_names_are_dropped(self):
        _, body = self.analyze(self.extracted(
            npcs=["Augustus Larkin"], locations=["Bar Cordano"],
            npc_locations=[{"npc": "Larkin", "location": "Bar Cordano"},
                           {"npc": "Nobody", "location": "Bar Cordano"}],
        ))
        self.assertEqual(body["npc_locations"], [{"npc": "Augustus Larkin", "location": "Bar Cordano"}])

    def test_flagged_clues_are_included_and_date_is_read(self):
        _, body = self.analyze(self.extracted(clues=["Silver Amulet"]), clues="silver amulet, Corbitt Diary")
        self.assertEqual(body["clues"], ["Corbitt Diary", "silver amulet"])
        self.assertEqual(body["ingame_date"], "1921-03-18")

    def test_summaries_relationships_and_questions_are_cleaned(self):
        _, body = self.analyze(self.extracted(
            npcs=["Augustus Larkin", "Luis Mendoza", "Jessie Hughes", "Jackson Elias", "Barton"],
            locations=["Hotel Mari"],
            aliases=[{"name": "Jackson Elias", "alias": "Jessie Hughes"}],
            summaries=[{"name": "Larkin", "summary": "Looked\nunwell."},
                       {"name": "Jessie Hughes", "summary": "Showed us in."},
                       {"name": "Barton", "summary": "A PC, not an NPC."},
                       {"name": "Hotel Mari", "summary": "Rooms booked."},
                       {"name": "Augustus Larkin", "summary": "Duplicate."}],
            relationships=[{"npc": "Luis", "other": "Larkin", "description": "Batman."},
                           {"npc": "Augustus Larkin", "other": "Luis Mendoza", "description": "Same pair."},
                           {"npc": "Larkin", "other": "Barton", "description": "Involves a PC."},
                           {"npc": "Larkin", "other": "Larkin", "description": "Self."}],
            open_questions=["Why won't the locals go near Luis?", "why won't the locals go near Luis?"]
                           + [f"Q{i}?" for i in range(10)],
        ))
        self.assertEqual(body["summaries"], [
            {"name": "Augustus Larkin", "summary": "Looked unwell."},
            {"name": "Jackson Elias", "summary": "Showed us in."},
            {"name": "Hotel Mari", "summary": "Rooms booked."},
        ])
        self.assertEqual(body["relationships"],
                         [{"npc": "Luis Mendoza", "other": "Augustus Larkin", "description": "Batman."}])
        self.assertEqual(len(body["open_questions"]), 8)
        self.assertEqual(body["open_questions"][:2], ["Why won't the locals go near Luis?", "Q0?"])

    def test_model_failure_becomes_a_warning_not_an_error(self):
        with mock.patch.object(webapp, "model_installed", return_value=False):
            resp = self.client.post("/analyze", json={"raw_notes": SESSION_1})
        body = resp.get_json()
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(body["npcs"], [])
        self.assertIn("isn't installed", body["warnings"][0])


if __name__ == "__main__":
    unittest.main()
