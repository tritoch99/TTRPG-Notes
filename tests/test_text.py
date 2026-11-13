"""Pure text helpers: names, frontmatter, sections, linking. No vault needed."""
import unittest

from helpers import webapp


class TestNames(unittest.TestCase):
    def test_sanitize_filename_strips_link_breaking_characters(self):
        self.assertEqual(webapp.sanitize_filename('The "Eye" Amulet #2 [silver]'), "The Eye Amulet 2 silver")
        self.assertEqual(webapp.sanitize_filename("  Bar   Cordano.  "), "Bar Cordano")
        self.assertEqual(webapp.sanitize_filename("a/b\\c|d"), "abcd")

    def test_norm_ignores_case_articles_and_punctuation(self):
        self.assertEqual(webapp.norm("The Black Lantern Tavern"), "black lantern tavern")
        self.assertEqual(webapp.norm("  St. Jude's  Chapel "), "st judes chapel")
        self.assertEqual(webapp.norm("An Amulet"), "amulet")

    def test_dedupe_keeps_first_spelling_and_honours_exclude(self):
        self.assertEqual(webapp.dedupe(["Larkin", "larkin", "LARKIN.", "Elias"]), ["Larkin", "Elias"])
        self.assertEqual(webapp.dedupe(["Augustus Larkin", "Larkin"], exclude="augustus larkin"), ["Larkin"])
        self.assertEqual(webapp.dedupe(["", "  ", "x"]), ["x"])

    def test_auto_aliases_for_people_skip_honorifics_and_short_tokens(self):
        self.assertEqual(webapp.auto_aliases("Augustus Larkin", "npc"), ["Augustus", "Larkin"])
        self.assertEqual(webapp.auto_aliases("Professor Sanchez", "npc"), ["Sanchez"])
        self.assertEqual(webapp.auto_aliases("Father Michael", "npc"), ["Michael"])
        self.assertEqual(webapp.auto_aliases("Al Capone", "npc"), ["Capone"])
        self.assertEqual(webapp.auto_aliases("Larkin", "npc"), [])

    def test_auto_aliases_for_places_drop_leading_article(self):
        self.assertEqual(webapp.auto_aliases("The Black Lantern Tavern", "location"), ["Black Lantern Tavern"])
        self.assertEqual(webapp.auto_aliases("Hotel Mari", "location"), [])

    def test_match_staged(self):
        staged = ["Augustus Larkin", "Luis Mendoza", "Hotel Mari"]
        self.assertEqual(webapp.match_staged("augustus larkin", staged), "Augustus Larkin")
        self.assertEqual(webapp.match_staged("Larkin", staged), "Augustus Larkin")
        self.assertEqual(webapp.match_staged("Luis Mendosa", staged), "Luis Mendoza")
        self.assertIsNone(webapp.match_staged("Jackson Elias", staged))
        self.assertIsNone(webapp.match_staged("", staged))

    def test_drop_partial_names(self):
        self.assertEqual(
            webapp.drop_partial_names(["Augustus Larkin", "Larkin", "Luis", "Jackson Elias"]),
            ["Augustus Larkin", "Luis", "Jackson Elias"],
        )


class TestDates(unittest.TestCase):
    def test_yaml_date(self):
        self.assertEqual(webapp.yaml_date("1921-03-18"), "1921-03-18")
        self.assertEqual(webapp.yaml_date("Spring 1921"), '"Spring 1921"')

    def test_parse_ingame_date_from_first_line(self):
        self.assertEqual(webapp.parse_ingame_date("March 18, 1921 - \nIt's hot."), "1921-03-18")
        self.assertEqual(webapp.parse_ingame_date("March 18th 1921:\nnotes"), "1921-03-18")
        self.assertEqual(webapp.parse_ingame_date("18 March 1921\nnotes"), "1921-03-18")
        self.assertEqual(webapp.parse_ingame_date("1921-03-18\nnotes"), "1921-03-18")
        self.assertEqual(webapp.parse_ingame_date("We arrived in Arkham.\nMarch 18, 1921"), "")


class TestLLMParsing(unittest.TestCase):
    def test_parse_llm_json_accepts_wrapped_json(self):
        self.assertEqual(webapp.parse_llm_json('{"npcs": ["A"]}'), {"npcs": ["A"]})
        self.assertEqual(webapp.parse_llm_json('Sure! Here it is:\n{"npcs": ["A"]}\nDone.'), {"npcs": ["A"]})

    def test_parse_llm_json_rejects_non_objects(self):
        with self.assertRaises(ValueError):
            webapp.parse_llm_json('["A"]')
        with self.assertRaises(ValueError):
            webapp.parse_llm_json("no json here")

    def test_relation_list_and_one_line(self):
        rows = [{"npc": " Luis ", "other": "Larkin", "description": "Luis is\nLarkin's batman."},
                {"npc": "Luis", "other": "Larkin"}, {"npc": "Luis", "other": 3}, {"npc": "Luis"}, "x"]
        self.assertEqual(webapp.relation_list(rows), [
            {"npc": "Luis", "other": "Larkin", "description": "Luis is Larkin's batman."},
            {"npc": "Luis", "other": "Larkin", "description": ""},
        ])
        self.assertEqual(webapp.relation_list(None), [])
        self.assertEqual(webapp.one_line("  a\n\n b "), "a b")
        self.assertEqual(webapp.one_line(None), "")

    def test_str_list_and_pair_list_drop_junk(self):
        self.assertEqual(webapp.str_list([" A ", "", 3, None, "B"]), ["A", "B"])
        self.assertEqual(webapp.str_list("A"), [])
        self.assertEqual(
            webapp.pair_list([{"npc": "A", "location": "B"}, {"npc": "A"}, {"npc": "", "location": "B"}, "x"],
                             "npc", "location"),
            [{"npc": "A", "location": "B"}],
        )


class TestFrontmatter(unittest.TestCase):
    def test_get_aliases_handles_all_yaml_list_styles(self):
        self.assertEqual(webapp.get_aliases('aliases:\n  - "Jesse"\n  - Jessie Hughes\ntype: npc'),
                         ["Jesse", "Jessie Hughes"])
        self.assertEqual(webapp.get_aliases("aliases: [Jesse, 'Jessie Hughes']"), ["Jesse", "Jessie Hughes"])
        self.assertEqual(webapp.get_aliases("aliases: Jesse"), ["Jesse"])
        self.assertEqual(webapp.get_aliases("type: npc"), [])

    def test_update_frontmatter_merges_aliases_without_duplicates(self):
        content = '---\ntype: npc\naliases:\n  - "Jesse"\n---\n# Jackson Elias\n'
        out = webapp.update_frontmatter(content, aliases=["jesse", "Jessie Hughes"])
        fm, body = webapp.split_frontmatter(out)
        self.assertEqual(webapp.get_aliases(fm), ["Jesse", "Jessie Hughes"])
        self.assertIn("type: npc", fm)
        self.assertEqual(body, "# Jackson Elias\n")

    def test_update_frontmatter_never_overwrites_existing_scalars(self):
        content = '---\ntype: pc\nplayer: "Jonathan"\n---\nbody'
        out = webapp.update_frontmatter(content, scalars={"player": "Jon"})
        self.assertIn('player: "Jonathan"', out)
        self.assertNotIn('"Jon"\n', out)

    def test_update_frontmatter_adds_block_to_note_without_one(self):
        out = webapp.update_frontmatter("# Hand-made note\n", aliases=["Mari"])
        self.assertTrue(out.startswith('---\naliases:\n  - "Mari"\n---\n# Hand-made note'))

    def test_update_frontmatter_with_nothing_to_add_is_a_no_op(self):
        self.assertEqual(webapp.update_frontmatter("# plain\n"), "# plain\n")


class TestSections(unittest.TestCase):
    NOTE = "# X\n\n## Log History\n*None noted yet.*\n\n## Other\nkeep me\n"

    def test_first_entry_replaces_placeholder(self):
        out = webapp.add_to_section(self.NOTE, "## Log History", "- [[Log 01 - A]]")
        self.assertIn("## Log History\n- [[Log 01 - A]]\n\n## Other\nkeep me", out)
        self.assertNotIn("None noted yet", out)

    def test_entries_are_appended_in_order_and_not_duplicated(self):
        out = webapp.add_to_section(self.NOTE, "## Log History", "- [[Log 01 - A]]")
        out = webapp.add_to_section(out, "## Log History", "- [[Log 02 - B]]")
        out = webapp.add_to_section(out, "## Log History", "- [[Log 01 - A]]")
        self.assertIn("## Log History\n- [[Log 01 - A]]\n- [[Log 02 - B]]\n\n## Other", out)

    def test_hand_written_lines_in_section_are_kept(self):
        note = "# X\n\n## Log History\nMet him twice.\n\n## Other\n"
        out = webapp.add_to_section(note, "## Log History", "- [[Log 03 - C]]")
        self.assertIn("## Log History\nMet him twice.\n- [[Log 03 - C]]\n\n## Other", out)

    def test_missing_section_is_created_at_end(self):
        out = webapp.add_to_section("# X\nbody\n", "## Log History", "- [[Log 01 - A]]")
        self.assertEqual(out, "# X\nbody\n\n## Log History\n- [[Log 01 - A]]\n")

    def test_subheadings_stay_inside_the_section(self):
        note = "# X\n\n## Notes\n### Sub\nline\n## Next\n"
        out = webapp.add_to_section(note, "## Notes", "- new")
        self.assertIn("### Sub\nline\n- new\n\n## Next", out)


class TestSectionOptions(unittest.TestCase):
    NOTE = "# X\n\n## Associated Locations\n- [[Bar]]\n\n## Log History\n- [[Log 01 - A]]\n"

    def test_replace_prefix_updates_a_sessions_line(self):
        out = webapp.add_to_section(self.NOTE, "## Log History", "- [[Log 01 - A]]: Seemed anxious.",
                                    replace_prefix="- [[Log 01 - A]]")
        self.assertIn("## Log History\n- [[Log 01 - A]]: Seemed anxious.\n", out)
        out = webapp.add_to_section(out, "## Log History", "- [[Log 01 - A]]: Seemed calm.",
                                    replace_prefix="- [[Log 01 - A]]")
        self.assertIn("## Log History\n- [[Log 01 - A]]: Seemed calm.\n", out)
        self.assertNotIn("anxious", out)

    def test_replace_prefix_does_not_touch_similar_titles(self):
        note = "# X\n\n## Log History\n- [[Log 01 - AB]]: other\n"
        out = webapp.add_to_section(note, "## Log History", "- [[Log 01 - A]]: new",
                                    replace_prefix="- [[Log 01 - A]]")
        self.assertIn("- [[Log 01 - AB]]: other\n- [[Log 01 - A]]: new", out)

    def test_before_places_a_new_section_above_another(self):
        out = webapp.add_to_section(self.NOTE, "## Relationships", "- [[Luis]]: his batman",
                                    before="## Log History")
        self.assertIn("- [[Bar]]\n\n## Relationships\n- [[Luis]]: his batman\n\n## Log History", out)

    def test_before_falls_back_to_end_when_header_missing(self):
        out = webapp.add_to_section("# X\n", "## Relationships", "- r", before="## Log History")
        self.assertEqual(out, "# X\n\n## Relationships\n- r\n")


class TestLinking(unittest.TestCase):
    def link(self, text, entities):
        return webapp.link_first_occurrences(text, entities)

    def test_only_first_mention_is_linked(self):
        out = self.link("Larkin coughs. Larkin sweats.", [("Augustus Larkin", ["Augustus Larkin", "Larkin"])])
        self.assertEqual(out, "[[Augustus Larkin|Larkin]] coughs. Larkin sweats.")

    def test_full_name_wins_over_alias_when_both_present(self):
        out = self.link("We meet Augustus Larkin. Larkin is ill.",
                        [("Augustus Larkin", ["Augustus Larkin", "Larkin"])])
        self.assertEqual(out, "We meet [[Augustus Larkin]]. Larkin is ill.")

    def test_display_text_keeps_original_casing(self):
        out = self.link("we head to lake titikaka", [("Lake Titikaka", ["Lake Titikaka"])])
        self.assertEqual(out, "we head to [[Lake Titikaka|lake titikaka]]")

    def test_no_partial_word_matches(self):
        out = self.link("Marian left the Hotel Mari.", [("Hotel Mari", ["Hotel Mari", "Mari"])])
        self.assertEqual(out, "Marian left the [[Hotel Mari]].")

    def test_existing_links_are_left_alone(self):
        text = "[[Augustus Larkin|Gus]] and Larkin"
        out = self.link(text, [("Augustus Larkin", ["Augustus Larkin", "Larkin"])])
        # Already-linked text is untouched; the plain mention is the first one the linker sees.
        self.assertTrue(out.startswith("[[Augustus Larkin|Gus]] and "))
        self.assertNotIn("[[[[", out)

    def test_another_entitys_full_name_beats_a_shared_alias(self):
        ents = [("Luis Mendoza", ["Luis Mendoza", "Luis"]), ("Luis", ["Luis"])]
        out = self.link("Luis arrived.", ents)
        self.assertEqual(out, "[[Luis]] arrived.")

    def test_longest_name_matches_first(self):
        ents = [("Bar Cordano", ["Bar Cordano"]), ("Cordano", ["Cordano"])]
        out = self.link("Back room of Bar Cordano. Cordano himself.", ents)
        self.assertEqual(out, "Back room of [[Bar Cordano]]. [[Cordano]] himself.")

    def test_regex_characters_in_names_are_escaped(self):
        out = self.link("The Book (Vol. 2) is here.", [("Book Vol 2", ["Book (Vol. 2)"])])
        self.assertEqual(out, "The [[Book Vol 2|Book (Vol. 2)]] is here.")


if __name__ == "__main__":
    unittest.main()
