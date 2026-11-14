"""NPC profile pages (info box, properties, pictures) and the 'story so far' prompt background."""
import os
import unittest
from unittest import mock

from helpers import VaultTestCase, webapp


def npc_note(name, occupation="", nationality="", image="", aliases=(), extra_body=""):
    fm = ["type: npc", 'created_from: "[[Log 01 - A]]"']
    if aliases:
        fm += ["aliases:"] + [f'  - "{a}"' for a in aliases]
    fm += [f'occupation: "{occupation}"', f'nationality: "{nationality}"', f'image: "{image}"']
    return "---\n" + "\n".join(fm) + f"\n---\n# {name}\n\n## Notes\nHand notes.\n{extra_body}"


class TestPropertyHelpers(unittest.TestCase):
    def test_get_fm_scalar_reads_obsidian_styles(self):
        fm = 'a: "Quoted"\nb: Plain text\nc:\nd: ""\ne: \'single\'\nf: null'
        self.assertEqual(webapp.get_fm_scalar(fm, "a"), "Quoted")
        self.assertEqual(webapp.get_fm_scalar(fm, "b"), "Plain text")
        self.assertEqual(webapp.get_fm_scalar(fm, "c"), "")
        self.assertEqual(webapp.get_fm_scalar(fm, "d"), "")
        self.assertEqual(webapp.get_fm_scalar(fm, "e"), "single")
        self.assertEqual(webapp.get_fm_scalar(fm, "f"), "")
        self.assertEqual(webapp.get_fm_scalar(fm, "missing"), "")

    def test_set_fm_scalar_replaces_or_adds(self):
        fm = 'type: npc\noccupation: ""\nimage: x'
        fm = webapp.set_fm_scalar(fm, "occupation", "Batman")
        fm = webapp.set_fm_scalar(fm, "nationality", "Peruvian")
        self.assertEqual(fm, 'type: npc\noccupation: "Batman"\nimage: x\nnationality: "Peruvian"')

    def test_section_lines_and_unlink(self):
        note = "# X\n## Relationships\n- [[A|Al]]: friend\n\n### Sub\n- deeper\n## Log History\n*None noted yet.*\n"
        self.assertEqual(webapp.section_lines(note, "## Relationships"), ["- [[A|Al]]: friend", "### Sub", "- deeper"])
        self.assertEqual(webapp.section_lines(note, "## Log History"), [])
        self.assertEqual(webapp.unlink("[[A|Al]] met [[Bob]]"), "Al met Bob")

    def test_image_ref(self):
        self.assertEqual(webapp.image_ref("[[Luis.jpg]]"), "Luis.jpg")
        self.assertEqual(webapp.image_ref("![[Pics/Luis.jpg|200]]"), "Pics/Luis.jpg")
        self.assertEqual(webapp.image_ref("Luis.png"), "Luis.png")
        self.assertEqual(webapp.image_ref("https://x.test/a.png"), "https://x.test/a.png")
        self.assertEqual(webapp.image_ref(""), "")

    def test_detail_list(self):
        rows = [{"name": "Luis", "occupation": "Batman", "nationality": ""},
                {"name": "Larkin", "occupation": "", "nationality": ""},
                {"occupation": "x"}, "junk"]
        self.assertEqual(webapp.detail_list(rows), [{"name": "Luis", "occupation": "Batman", "nationality": ""}])


class TestInfobox(unittest.TestCase):
    def test_placeholder_when_no_picture(self):
        out = webapp.refresh_infobox(npc_note("Luis Mendoza", occupation="Batman"), "Luis Mendoza", {})
        self.assertIn("# Luis Mendoza\n\n> [!infobox] Luis Mendoza\n> *No picture yet", out)
        self.assertIn("> | **Occupation** | Batman |", out)
        self.assertIn("> | **Nationality** | *Unknown* |", out)
        self.assertIn("> | **First seen** | [[Log 01 - A]] |", out)
        self.assertIn("|\n\n## Notes\nHand notes.", out)

    def test_picture_named_after_alias_is_found_and_saved_to_property(self):
        note = npc_note("Jackson Elias", aliases=["Jessie Hughes"])
        out = webapp.refresh_infobox(note, "Jackson Elias", {"jessie hughes": "Jessie Hughes.png"})
        self.assertIn("> ![[Jessie Hughes.png|250]]", out)
        self.assertIn('image: "[[Jessie Hughes.png]]"', out)

    def test_picture_pasted_into_the_note_is_used(self):
        note = npc_note("Luis", extra_body="\n![[Pasted image 20261113165414.png]]\n")
        out = webapp.refresh_infobox(note, "Luis", {})
        self.assertIn("> ![[Pasted image 20261113165414.png|250]]", out)
        self.assertIn('image: "[[Pasted image 20261113165414.png]]"', out)
        self.assertIn("Hand notes.\n\n![[Pasted image 20261113165414.png]]", out)  # left where you put it

    def test_named_picture_beats_pasted_one(self):
        note = npc_note("Luis", extra_body="\n![[Pasted image 1.png]]\n")
        out = webapp.refresh_infobox(note, "Luis", {"luis": "Luis.jpg"})
        self.assertIn("> ![[Luis.jpg|250]]", out)

    def test_image_property_set_by_hand_wins(self):
        note = npc_note("Luis Mendoza", image="[[portrait-07.webp]]")
        out = webapp.refresh_infobox(note, "Luis Mendoza", {"luis mendoza": "Luis Mendoza.jpg"})
        self.assertIn("> ![[portrait-07.webp|250]]", out)
        self.assertNotIn("Luis Mendoza.jpg", out)

    def test_image_url(self):
        out = webapp.refresh_infobox(npc_note("Luis", image="https://x.test/luis.png"), "Luis", {})
        self.assertIn("> ![|250](https://x.test/luis.png)", out)

    def test_rebuild_replaces_old_box_and_is_stable(self):
        first = webapp.refresh_infobox(npc_note("Luis", occupation="Batman"), "Luis", {})
        edited = first.replace('occupation: "Batman"', "occupation: Valet")  # edited in Obsidian
        second = webapp.refresh_infobox(edited, "Luis", {})
        self.assertIn("> | **Occupation** | Valet |", second)
        self.assertEqual(second.count("[!infobox]"), 1)
        self.assertEqual(webapp.refresh_infobox(second, "Luis", {}), second)

    def test_heading_followed_directly_by_section(self):
        out = webapp.refresh_infobox("# Luis\n## Notes\nx\n", "Luis", {})
        self.assertTrue(out.startswith('---\noccupation: ""\nnationality: ""\nimage: ""\n---\n'
                                       "# Luis\n\n> [!infobox] Luis\n"))
        self.assertIn("|\n\n## Notes\nx", out)

    def test_old_note_gets_missing_property_fields(self):
        out = webapp.refresh_infobox('---\ntype: npc\noccupation: Valet\n---\n# Luis\n', "Luis", {})
        fm, _ = webapp.split_frontmatter(out)
        self.assertEqual(fm, 'type: npc\noccupation: Valet\nnationality: ""\nimage: ""')

    def test_pipes_in_values_do_not_break_the_table(self):
        out = webapp.refresh_infobox(npc_note("Luis", occupation="Valet | Guard"), "Luis", {})
        self.assertIn(r"> | **Occupation** | Valet \| Guard |", out)


class TestStorySoFar(VaultTestCase):
    def setUp(self):
        super().setUp()
        history = "".join(f"- [[Log 0{i} - S{i}]]: Event {i}.\n" for i in range(1, 5))
        self.write_note("npc", "Augustus Larkin", npc_note(
            "Augustus Larkin", occupation="Expedition leader", nationality="British",
            extra_body="\n## Relationships\n- [[Luis Mendoza]]: Luis Mendoza is Augustus Larkin's batman.\n"
                       f"\n## Log History\n{history}"))
        self.write_note("npc", "Jackson Elias", npc_note("Jackson Elias", aliases=["Jessie Hughes"]))
        self.write_note("npc", "Professor Sanchez", npc_note("Professor Sanchez"))
        self.write_note("location", "Hotel Mari", "# Hotel Mari\n\n## Log History\n- [[Log 01 - S1]]: Booked rooms.\n")

    def test_only_mentioned_notes_are_included_with_their_facts(self):
        text, mentioned = webapp.story_so_far("Jessie Hughes waved. Later Larkin coughed at the hotel mari.")
        self.assertEqual(mentioned["npc"], ["Jackson Elias", "Augustus Larkin"])
        self.assertEqual(mentioned["location"], ["Hotel Mari"])
        self.assertIn("- Augustus Larkin (NPC; occupation: Expedition leader; nationality: British)", text)
        self.assertIn("Relationships: Luis Mendoza: Luis Mendoza is Augustus Larkin's batman.", text)
        self.assertIn("Earlier: Log 02 - S2: Event 2. / Log 03 - S3: Event 3. / Log 04 - S4: Event 4.", text)
        self.assertNotIn("Event 1", text)
        self.assertIn("- Jackson Elias (NPC; also called Jessie Hughes)", text)
        self.assertIn("- Hotel Mari (Place). Earlier: Log 01 - S1: Booked rooms.", text)
        self.assertNotIn("Sanchez", text)

    def test_short_form_of_a_saved_alias_counts_as_a_mention(self):
        _, mentioned = webapp.story_so_far("Hughes nodded.")
        self.assertEqual(mentioned["npc"], ["Jackson Elias"])

    def test_background_has_no_doubled_full_stops(self):
        text, _ = webapp.story_so_far("Larkin coughed.")
        self.assertNotIn("..", text)

    def test_appears_in_notes(self):
        notes = "We went back to lake Titikaka and saw Jessie."
        self.assertTrue(webapp.appears_in_notes("Lake Titicaca", "location", notes))
        self.assertTrue(webapp.appears_in_notes("Jackson Elias", "npc", "Jessie Hughes waved."))
        self.assertFalse(webapp.appears_in_notes("Bar Cordano", "location", notes))
        self.assertFalse(webapp.appears_in_notes("Professor Sanchez", "npc", notes))  # honorific alone doesn't count

    def test_no_mentions_means_no_background_block(self):
        text, _ = webapp.story_so_far("Nothing familiar here.")
        self.assertEqual(text, "")
        self.assertNotIn("WHAT WE ALREADY KNOW", webapp.build_prompt("Nothing familiar here.", []))

    def test_prompt_includes_background_and_lists_mentioned_names_first(self):
        for i in range(160):
            self.write_note("npc", f"Aaron Filler{i:03d}", "# filler\n")
        prompt = webapp.build_prompt("Then Sanchez spoke.", [])
        self.assertIn("WHAT WE ALREADY KNOW FROM EARLIER SESSIONS", prompt)
        self.assertIn("NPCs: ['Professor Sanchez', 'Aaron Filler000'", prompt)

    def test_background_is_capped(self):
        long = "- [[Log 01 - S]]: " + "x" * 3000 + "\n"
        for i in range(5):
            self.write_note("npc", f"Big Talker{i}", npc_note(f"Big Talker{i}", extra_body=f"\n## Log History\n{long}"))
        text, _ = webapp.story_so_far(" ".join(f"Big Talker{i}" for i in range(5)))
        self.assertLessEqual(len(text), webapp.BACKGROUND_MAX_CHARS)
        self.assertIn("Big Talker0", text)


class TestProfilesOnSave(VaultTestCase):
    def save_npcs(self, title, notes, npcs, details=(), **extra):
        status, body = self.save(log_title=title, raw_notes=notes, pcs=[], npcs=list(npcs), locations=[],
                                 clues=[], npc_locations=[], clue_sources=[], aliases=extra.pop("aliases", []),
                                 npc_details=list(details), **extra)
        self.assertEqual(status, 200, body)

    def test_new_npc_gets_properties_and_info_box(self):
        self.save_npcs("Log 01 - A", "Luis bowed.", ["Luis Mendoza"],
                       [{"name": "Luis Mendoza", "occupation": "Batman", "nationality": ""}])
        note = self.read(self.note_path("npc", "Luis Mendoza"))
        fm, body = webapp.split_frontmatter(note)
        self.assertEqual(webapp.get_fm_scalar(fm, "occupation"), "Batman")
        self.assertIn('nationality: ""', fm)
        self.assertIn('image: ""', fm)
        self.assertTrue(body.startswith("# Luis Mendoza\n\n> [!infobox] Luis Mendoza\n"))
        self.assertIn("> | **First seen** | [[Log 01 - A]] |", body)

    def test_blank_detail_keeps_existing_value_and_new_value_replaces(self):
        self.save_npcs("Log 01 - A", "Luis bowed.", ["Luis Mendoza"],
                       [{"name": "Luis Mendoza", "occupation": "Batman", "nationality": "Peruvian"}])
        self.save_npcs("Log 02 - B", "Luis again.", ["Luis Mendoza"],
                       [{"name": "Luis Mendoza", "occupation": "", "nationality": "Spanish"}])
        fm, body = webapp.split_frontmatter(self.read(self.note_path("npc", "Luis Mendoza")))
        self.assertEqual(webapp.get_fm_scalar(fm, "occupation"), "Batman")
        self.assertEqual(webapp.get_fm_scalar(fm, "nationality"), "Spanish")
        self.assertEqual(body.count("[!infobox]"), 1)

    def test_picture_anywhere_in_vault_is_used(self):
        pics = os.path.join(self.vault, "Attachments", "NPCs")
        os.makedirs(pics)
        open(os.path.join(pics, "Luis Mendoza.JPG"), "wb").close()
        os.makedirs(os.path.join(self.vault, ".obsidian"))
        open(os.path.join(self.vault, ".obsidian", "Jackson Elias.png"), "wb").close()
        self.save_npcs("Log 01 - A", "Luis and Jackson Elias.", ["Luis Mendoza", "Jackson Elias"])
        self.assertIn("> ![[Luis Mendoza.JPG|250]]", self.read(self.note_path("npc", "Luis Mendoza")))
        self.assertIn("*No picture yet", self.read(self.note_path("npc", "Jackson Elias")))

    def test_hand_edits_outside_the_box_survive(self):
        self.save_npcs("Log 01 - A", "Luis bowed.", ["Luis Mendoza"])
        path = self.note_path("npc", "Luis Mendoza")
        self.write_note("npc", "Luis Mendoza", self.read(path).replace("*Manual observations and notes.*",
                                                                        "Never blinks."))
        self.save_npcs("Log 02 - B", "Luis again.", ["Luis Mendoza"])
        note = self.read(path)
        self.assertIn("Never blinks.", note)
        self.assertEqual(note.count("[!infobox]"), 1)

    def test_places_get_no_info_box(self):
        self.save(log_title="Log 01 - A", raw_notes="Barton at the Hotel Mari.", pcs=["Barton Pimberly"],
                  npcs=[], locations=["Hotel Mari"], clues=[], npc_locations=[], clue_sources=[], aliases=[])
        self.assertNotIn("[!infobox]", self.read(self.note_path("location", "Hotel Mari")))


class TestPCPages(VaultTestCase):
    def save_session(self, title, notes, pcs, summaries=()):
        status, body = self.save(log_title=title, raw_notes=notes, pcs=list(pcs), npcs=[], locations=[],
                                 clues=[], npc_locations=[], clue_sources=[], aliases=[],
                                 summaries=list(summaries))
        self.assertEqual(status, 200, body)

    def test_match_pc(self):
        self.assertEqual(webapp.match_pc("Barton Pimberly"), "Barton Pimberly")
        self.assertEqual(webapp.match_pc("barton"), "Barton Pimberly")
        self.assertEqual(webapp.match_pc("Pimberly"), "Barton Pimberly")
        self.assertEqual(webapp.match_pc("Jon"), "Abraham Chambers")
        self.assertEqual(webapp.match_pc("Augustus Larkin"), "")
        self.assertEqual(webapp.match_pc(""), "")

    def test_mentioned_pcs_and_prompt_hint(self):
        notes = "Jon picked the lock while Barton Pimberly and later Barton again kept watch."
        self.assertEqual(webapp.mentioned_pcs(notes), [("Abraham Chambers", "Jon"), ("Barton Pimberly", "Barton Pimberly")])
        prompt = webapp.build_prompt(notes, [])
        self.assertIn('INVESTIGATORS NAMED IN THESE NOTES', prompt)
        self.assertIn('- Abraham Chambers (written as "Jon")', prompt)
        self.assertNotIn("INVESTIGATORS NAMED", webapp.build_prompt("We all went home.", []))

    def test_pc_note_has_info_box_with_player(self):
        self.save_session("Log 01 - A", "Barton looked on.", ["Barton Pimberly"])
        note = self.read(self.note_path("pc", "Barton Pimberly"))
        fm, body = webapp.split_frontmatter(note)
        self.assertIn('player: "Charlie"', fm)
        self.assertIn('occupation: ""', fm)
        self.assertIn('image: ""', fm)
        self.assertTrue(body.startswith("# Barton Pimberly\n\n> [!infobox] Barton Pimberly\n"))
        self.assertIn("> | **Player** | Charlie |", body)
        self.assertIn("> | **Occupation** | *Unknown* |", body)
        self.assertIn("> | **First session** | [[Log 01 - A]] |", body)

    def test_pc_action_goes_to_their_log_history(self):
        self.save_session("Log 01 - A", "Barton recognised the artifacts.", ["Barton Pimberly", "Cole Todd"],
                          [{"name": "Barton Pimberly", "summary": "Recognised the artifacts' different origins."}])
        self.save_session("Log 02 - B", "Barton fell ill.", ["Barton Pimberly"],
                          [{"name": "Barton Pimberly", "summary": "Fell ill with fever."}])
        barton = self.read(self.note_path("pc", "Barton Pimberly"))
        self.assertIn("## Log History\n- [[Log 01 - A]]: Recognised the artifacts' different origins.\n"
                      "- [[Log 02 - B]]: Fell ill with fever.\n", barton)
        self.assertIn("## Log History\n- [[Log 01 - A]]\n", self.read(self.note_path("pc", "Cole Todd")))

    def test_pc_picture_and_refresh(self):
        self.save_session("Log 01 - A", "Cole waited.", ["Cole Todd"])
        open(os.path.join(self.vault, "Max.png"), "wb").close()  # named after the player: an alias
        body = self.client.post("/api/refresh-npcs", json={}).get_json()
        self.assertIn("1 NPC/PC page", body["message"])
        self.assertIn("> ![[Max.png|250]]", self.read(self.note_path("pc", "Cole Todd")))

    def test_analyze_maps_pc_actions_to_full_names(self):
        extracted = {"npcs": ["Augustus Larkin"], "locations": [], "clues": [], "npc_locations": [],
                     "clue_sources": [], "aliases": [], "summaries": [],
                     "pc_actions": [{"name": "Barton", "summary": "Recognised the artifacts."},
                                    {"name": "Jon", "summary": "Picked the lock."},
                                    {"name": "Augustus Larkin", "summary": "Not a PC."},
                                    {"name": "Nobody", "summary": "Unknown."}]}
        with mock.patch.object(webapp, "model_installed", return_value=True), \
             mock.patch.object(webapp, "extract_with_ollama", return_value=extracted):
            body = self.client.post("/analyze", json={"raw_notes": "Barton and Jon met Augustus Larkin."}).get_json()
        self.assertEqual(body["summaries"], [{"name": "Barton Pimberly", "summary": "Recognised the artifacts."},
                                             {"name": "Abraham Chambers", "summary": "Picked the lock."}])


class TestRefreshAndAnalyze(VaultTestCase):
    def test_refresh_picks_up_new_picture_and_hand_edited_property(self):
        self.save(log_title="Log 01 - A", raw_notes="Luis.", pcs=[], npcs=["Luis Mendoza"], locations=[],
                  clues=[], npc_locations=[], clue_sources=[], aliases=[])
        path = self.note_path("npc", "Luis Mendoza")
        self.write_note("npc", "Luis Mendoza", self.read(path).replace('occupation: ""', "occupation: Valet"))
        open(os.path.join(self.vault, "Luis Mendoza.png"), "wb").close()

        body = self.client.post("/api/refresh-npcs", json={}).get_json()
        self.assertEqual(body["status"], "ok")
        self.assertIn("1 NPC/PC page", body["message"])
        note = self.read(path)
        self.assertIn("> ![[Luis Mendoza.png|250]]", note)
        self.assertIn("> | **Occupation** | Valet |", note)
        self.assertIn("already up to date", self.client.post("/api/refresh-npcs", json={}).get_json()["message"])

    def test_analyze_drops_names_lifted_from_background(self):
        extracted = {"npcs": ["Augustus Larkin", "Luis Mendoza"], "locations": ["Cordano", "Lima"], "clues": [],
                     "npc_locations": [], "clue_sources": [], "aliases": []}
        with mock.patch.object(webapp, "model_installed", return_value=True), \
             mock.patch.object(webapp, "extract_with_ollama", return_value=extracted):
            body = self.client.post("/analyze", json={"raw_notes": "Larkin waited in Lima."}).get_json()
        self.assertEqual(body["npcs"], ["Augustus Larkin"])
        self.assertEqual(body["locations"], ["Lima"])
        self.assertIn("Left out (not in this session's notes): Luis Mendoza, Cordano", body["warnings"][0])

    def test_analyze_prefers_vault_values_and_fills_gaps_from_model(self):
        self.write_note("npc", "Augustus Larkin", npc_note("Augustus Larkin", occupation="Expedition leader"))
        extracted = {"npcs": ["Augustus Larkin", "Luis Mendoza"], "locations": [], "clues": [],
                     "npc_locations": [], "clue_sources": [], "aliases": [],
                     "npc_details": [{"name": "Larkin", "occupation": "Explorer", "nationality": "British"},
                                     {"name": "Luis", "occupation": "Batman", "nationality": ""}]}
        with mock.patch.object(webapp, "model_installed", return_value=True), \
             mock.patch.object(webapp, "extract_with_ollama", return_value=extracted):
            body = self.client.post("/analyze", json={"raw_notes": "Larkin and Luis."}).get_json()
        self.assertEqual(body["npc_details"], [
            {"name": "Augustus Larkin", "occupation": "Expedition leader", "nationality": "British"},
            {"name": "Luis Mendoza", "occupation": "Batman", "nationality": ""},
        ])
        self.assertEqual([f["key"] for f in body["npc_fields"]], ["occupation", "nationality"])


if __name__ == "__main__":
    unittest.main()
