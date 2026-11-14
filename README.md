# TTRPG Notes

Turn raw tabletop session notes into a linked Obsidian vault, using a local LLM.

Paste your notes from a session into the web page. A local [Ollama](https://ollama.com) model
proposes the NPCs, locations and clues it found. You review and correct them, and the app
writes a session log plus one note per entity into your vault, with `[[wikilinks]]` between them.
It was built for Call of Cthulhu but works for any campaign.

Along with the names, the model drafts three things you can edit on the review screen before
anything is saved:

- **What happened:** one line per NPC and location, and for each investigator the notes single out
  (by character name, first or last name, or player name), written beside that session in the note's
  Log History, so each note builds up a timeline (`- [[Log 03 - …]]: Met us at the airport; seemed anxious.`).
- **Relationships between NPCs:** written to a Relationships section on both NPCs' notes.
- **Open questions:** saved as checkboxes in the session log. Tick them off in Obsidian once answered;
  the dashboard lists the ones still open.
- **NPC details:** occupation and nationality, saved as note properties.

For NPCs and places the new notes mention, the model is also given what earlier sessions recorded
(details, relationships and their last few summaries), so it knows who people are. This stays a
fixed size however long the campaign runs.

### NPC and PC pages

Each NPC and investigator note opens with an info box: picture, name, occupation, nationality and
first appearance (investigators also show their player).
The fields are ordinary Obsidian properties, so you can also fill them in by hand in the Properties
panel. For the picture, the app uses, in order:

1. the `image` property, if you've set it (`[[file.jpg]]`, a file name, or a URL)
2. a picture anywhere in the vault named after the character or one of their aliases, e.g. `Luis Mendoza.jpg`
3. the first picture pasted into the note

The info box is rebuilt whenever the app saves that character. After adding pictures or editing
properties in Obsidian, use **Settings → Refresh NPC & PC pages** to update every info box at once. To track another
field, add it to `NPC_FIELDS` in `webapp.py`.

Everything runs on your machine; nothing is sent to an online service.

## Setup

1. Install [Ollama](https://ollama.com) and pull a model:

   ```bash
   ollama pull qwen2.5:14b
   ```

   `llama3.2` is the smaller default if you don't have the memory for a 14B model, but
   larger models extract names more reliably.

2. Install the Python dependency (Python 3.9+):

   ```bash
   pip install -r requirements.txt
   ```

3. Start the app and open http://localhost:5000:

   ```bash
   python3 webapp.py
   ```

4. Click the gear button to set your vault folder, model and party roster. Settings are saved to
   `coc_settings.json` next to the script (it's git-ignored; see `coc_settings.example.json`).
   `COC_VAULT_PATH`, `COC_MODEL` and `OLLAMA_URL` environment variables set first-run defaults.

No Obsidian plugins are required. The optional dashboard (Settings → "Create dashboard note") uses the
[Dataview](https://github.com/blacksmithgu/obsidian-dataview) plugin.

## Tests

The tests use only the standard library and run against a temporary vault, so they never touch
your real notes or settings. Ollama isn't needed; the model's output is mocked.

```bash
python3 -m unittest discover -s tests
```

## Vault layout

Folder names are configurable; the defaults are:

| Folder | Contents |
| --- | --- |
| `01 Logs` | One note per session (`Log 01 - <title>.md`), with real and in-game dates |
| `02 People/NPCs` | Non-player characters |
| `02 People/PCs` | Investigators, matched against the roster |
| `03 Locations` | Places |
| `04 Clues & Tomes` | Clues, artifacts and books |

Existing notes are updated rather than duplicated: names are matched by aliases and fuzzy
matching, and new mentions are appended to each note's section for the session. Overwritten
logs are backed up to `01 Logs/.backups/`.
