# TTRPG Notes

Turn raw tabletop session notes into a linked Obsidian vault, using a local LLM.

Paste your notes from a session into the web page. A local [Ollama](https://ollama.com) model
proposes the NPCs, locations and clues it found. You review and correct them, and the app
writes a session log plus one note per entity into your vault, with `[[wikilinks]]` between them.
It was built for Call of Cthulhu but works for any campaign.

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
