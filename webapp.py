#!/usr/bin/env python3
"""
Call of Cthulhu - Log Ingest

Paste raw session notes -> a local Ollama model proposes NPCs / locations / clues
-> you review and correct them -> linked notes are written into your Obsidian vault.

Everything configurable (vault location, folder names, Ollama, party roster) lives in the
Settings screen (the gear button) and is saved to coc_settings.json next to this script.
COC_VAULT_PATH, COC_MODEL and OLLAMA_URL are only used as first-run defaults.
"""
import os
import re
import json
import glob
import functools
import difflib
import tempfile
import urllib.request
import urllib.error
from datetime import date, datetime
from flask import Flask, render_template_string, request, jsonify

app = Flask(__name__)

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
SETTINGS_FILE = os.path.join(SCRIPT_DIR, "coc_settings.json")
FOLDER_KEYS = ("logs", "npcs", "pcs", "locations", "clues")

DEFAULT_SETTINGS = {
    "vault_path": os.environ.get("COC_VAULT_PATH", os.path.join(SCRIPT_DIR, "vault")),
    "folders": {
        "logs": "01 Logs",
        "npcs": "02 People/NPCs",
        "pcs": "02 People/PCs",
        "locations": "03 Locations",
        "clues": "04 Clues & Tomes",
    },
    "ollama_url": os.environ.get("OLLAMA_URL", "http://localhost:11434"),
    "model": os.environ.get("COC_MODEL", "llama3.2"),
    "timeout": 300,
    "num_ctx": 8192,
    # Character -> player. Characters are linked by full name, first/last name, and player name.
    "roster": {
        "Abraham Chambers": "Jon",
        "Cole Todd": "Max",
        "James Sullivan": "Brian",
        "Barton Pimberly": "Charlie",
        "Julian Vance": "Alex",
    },
}

# Live values - filled in by apply_settings() at startup and whenever settings are saved.
SETTINGS = {}
VAULT_PATH = LOGS_DIR = BACKUP_DIR = NPCS_DIR = PCS_DIR = LOCATIONS_DIR = CLUES_DIR = ""
OLLAMA_BASE = MODEL_NAME = ""
OLLAMA_TIMEOUT = 300  # seconds
OLLAMA_NUM_CTX = 8192
ENTITY_FOLDERS = {}
ROSTER = {}


class SettingsError(ValueError):
    pass


class MissingVault(SettingsError):
    pass


def load_settings() -> dict:
    s = json.loads(json.dumps(DEFAULT_SETTINGS))
    try:
        with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
            saved = json.load(f)
    except (OSError, ValueError):
        return s
    if not isinstance(saved, dict):
        return s
    for key in ("vault_path", "ollama_url", "model", "timeout", "num_ctx"):
        if key in saved:
            s[key] = saved[key]
    if isinstance(saved.get("folders"), dict):
        s["folders"].update({k: v for k, v in saved["folders"].items() if k in FOLDER_KEYS})
    if isinstance(saved.get("roster"), dict):
        s["roster"] = saved["roster"]
    return s


def apply_settings(s: dict) -> None:
    global SETTINGS, VAULT_PATH, LOGS_DIR, BACKUP_DIR, NPCS_DIR, PCS_DIR, LOCATIONS_DIR, CLUES_DIR
    global OLLAMA_BASE, MODEL_NAME, OLLAMA_TIMEOUT, OLLAMA_NUM_CTX
    SETTINGS = s
    VAULT_PATH = s["vault_path"]

    def folder(key):
        return os.path.join(VAULT_PATH, *s["folders"][key].split("/"))

    LOGS_DIR, NPCS_DIR, PCS_DIR = folder("logs"), folder("npcs"), folder("pcs")
    LOCATIONS_DIR, CLUES_DIR = folder("locations"), folder("clues")
    BACKUP_DIR = os.path.join(LOGS_DIR, ".backups")  # dot-folder: Obsidian ignores it
    ENTITY_FOLDERS.clear()
    ENTITY_FOLDERS.update({"pc": PCS_DIR, "npc": NPCS_DIR, "location": LOCATIONS_DIR, "clue": CLUES_DIR})
    OLLAMA_BASE = s["ollama_url"]
    MODEL_NAME = s["model"]
    OLLAMA_TIMEOUT = int(s["timeout"])
    OLLAMA_NUM_CTX = int(s["num_ctx"])
    ROSTER.clear()
    ROSTER.update(s["roster"])


def clean_rel_folder(value, label: str) -> str:
    value = str(value or "").strip().replace("\\", "/").strip("/")
    parts = [p.strip() for p in value.split("/") if p.strip()]
    if not parts or any(p in (".", "..") or p.startswith(".") or re.search(r'[:*?"<>|]', p) for p in parts):
        raise SettingsError(f"The {label} folder must be a plain relative path like '01 Logs' or '02 People/NPCs'.")
    return "/".join(parts)


def validate_settings(data: dict, create_vault: bool = False) -> dict:
    s = json.loads(json.dumps(DEFAULT_SETTINGS))

    raw_vault = str(data.get("vault_path", "")).strip()
    if not raw_vault:
        raise SettingsError("Pick a vault folder.")
    vault = os.path.abspath(os.path.expanduser(raw_vault))
    if not os.path.isdir(vault):
        if not create_vault:
            raise MissingVault(
                f"The folder '{vault}' doesn't exist. Create it now?\n\n"
                "(Usually it's better to create the vault in Obsidian first, so Obsidian sets it up properly.)")
        os.makedirs(vault, exist_ok=True)
    s["vault_path"] = vault

    folders = data.get("folders") or {}
    labels = {"logs": "Logs", "npcs": "NPCs", "pcs": "PCs", "locations": "Locations", "clues": "Clues"}
    s["folders"] = {k: clean_rel_folder(folders.get(k, DEFAULT_SETTINGS["folders"][k]), labels[k]) for k in FOLDER_KEYS}
    if len({v.lower() for v in s["folders"].values()}) < len(FOLDER_KEYS):
        raise SettingsError("Each folder needs a different name.")

    url = str(data.get("ollama_url", "")).strip().rstrip("/")
    if not re.match(r"^https?://", url):
        raise SettingsError("The Ollama URL should start with http:// or https://")
    s["ollama_url"] = url

    model = str(data.get("model", "")).strip()
    if not model:
        raise SettingsError("Enter a model name (for example llama3.2 or qwen2.5:14b).")
    s["model"] = model

    for key, low, high in (("timeout", 10, 3600), ("num_ctx", 2048, 131072)):
        try:
            value = int(str(data.get(key, DEFAULT_SETTINGS[key])).strip())
        except ValueError:
            raise SettingsError(f"'{key}' must be a whole number.")
        s[key] = max(low, min(high, value))

    roster = {}
    for character, player in (data.get("roster") or {}).items():
        name = sanitize_filename(character)
        if name:
            roster[name] = str(player).strip()
    s["roster"] = roster
    return s


def write_settings_file(s: dict) -> None:
    if not os.path.isdir(SCRIPT_DIR):
        raise OSError(
            f"The folder this script was started from no longer exists ({SCRIPT_DIR}). "
            "It was probably moved or renamed while the app was running. "
            "Close the app and start webapp.py again from its current location.")
    fd, tmp = tempfile.mkstemp(dir=SCRIPT_DIR, prefix=".coc-settings-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(s, f, indent=2, ensure_ascii=False)
        os.replace(tmp, SETTINGS_FILE)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


apply_settings(load_settings())


# NPC profile fields: stored as note properties (editable in Obsidian's Properties panel) and shown in
# the info box at the top of each NPC note. Add a (key, label) pair here to track another field.
NPC_FIELDS = (("occupation", "Occupation"), ("nationality", "Nationality"))
IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".gif")

HONORIFICS = {
    "mr", "mrs", "ms", "miss", "dr", "doctor", "professor", "prof", "father", "sir",
    "lady", "lord", "captain", "capt", "sergeant", "sgt", "detective", "officer",
    "reverend", "rev", "inspector", "colonel", "general", "major", "madame", "mme",
}


# --------------------------------------------------------------------------
# Small text helpers
# --------------------------------------------------------------------------
def sanitize_filename(name: str) -> str:
    """Make a name safe as a note filename AND safe inside an Obsidian [[link]]."""
    name = re.sub(r'[\\/*?:"<>|#^\[\]]', "", str(name))
    name = re.sub(r"\s+", " ", name).strip().strip(".").strip()
    return name


def yaml_date(value: str) -> str:
    """Plain YYYY-MM-DD becomes a real Obsidian/Dataview date; anything else stays a quoted string."""
    return value if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value) else json.dumps(value, ensure_ascii=False)


def norm(s: str) -> str:
    """Loose comparison key: lowercase, no leading article, no punctuation."""
    s = re.sub(r"^(the|a|an)\s+", "", str(s).strip().lower())
    s = re.sub(r"[^\w\s]", "", s)
    return re.sub(r"\s+", " ", s).strip()


def link_key(s: str) -> str:
    """Comparison key for link text: case and spacing only. Unlike norm(), 'The X' and 'X' differ,
    because the linker matches the words literally."""
    return re.sub(r"\s+", " ", str(s).strip().lower())


def dedupe(items, exclude=(), key=norm):
    if isinstance(exclude, str):
        exclude = [exclude]
    seen = {key(e) for e in exclude}
    out = []
    for item in items:
        item = str(item).strip()
        k = key(item)
        if item and k and k not in seen:
            seen.add(k)
            out.append(item)
    return out


def wikilink(filename: str, display: str = None) -> str:
    if display is None or display == filename:
        return f"[[{filename}]]"
    return f"[[{filename}|{display}]]"


def auto_aliases(name: str, entity_type: str) -> list:
    """Short forms used for LINKING only (not saved into the note), e.g. 'Larkin' for 'Augustus Larkin'."""
    out = []
    tokens = name.split()
    if entity_type in ("npc", "pc") and len(tokens) >= 2:
        core = [t for t in tokens if t.lower().strip(".") not in HONORIFICS]
        out += [t for t in core if len(t) >= 3]
    elif entity_type in ("location", "clue"):
        stripped = re.sub(r"^(the|a|an)\s+", "", name, flags=re.I)
        if stripped != name:
            out.append(stripped)
    return dedupe(out, exclude=name, key=link_key)


# --------------------------------------------------------------------------
# Frontmatter + section editing (so existing notes are updated, never clobbered)
# --------------------------------------------------------------------------
FM_RE = re.compile(r"\A---\n(.*?)\n---\n?", re.S)


def split_frontmatter(content: str):
    m = FM_RE.match(content)
    if not m:
        return None, content
    return m.group(1), content[m.end():]


def get_aliases(fm_text: str) -> list:
    lines = fm_text.split("\n")
    vals = []
    for i, line in enumerate(lines):
        if re.match(r"^aliases\s*:", line):
            rest = line.split(":", 1)[1].strip()
            if rest.startswith("["):
                vals = [v.strip().strip("\"'") for v in rest.strip("[]").split(",") if v.strip()]
            elif rest:
                vals = [rest.strip("\"'")]
            else:
                j = i + 1
                while j < len(lines) and re.match(r"^\s*-\s+", lines[j]):
                    vals.append(re.sub(r"^\s*-\s+", "", lines[j]).strip().strip("\"'"))
                    j += 1
            break
    return vals


def set_fm_list(fm_text: str, key: str, values: list) -> str:
    lines = fm_text.split("\n") if fm_text else []
    block = [f"{key}:"] + [f"  - {json.dumps(v, ensure_ascii=False)}" for v in values]
    out, i, replaced = [], 0, False
    while i < len(lines):
        if re.match(rf"^{key}\s*:", lines[i]):
            i += 1
            while i < len(lines) and re.match(r"^\s*-\s+", lines[i]):
                i += 1
            out.extend(block)
            replaced = True
        else:
            out.append(lines[i])
            i += 1
    if not replaced:
        out.extend(block)
    return "\n".join(out)


def update_frontmatter(content: str, aliases=None, scalars=None) -> str:
    fm, body = split_frontmatter(content)
    if fm is None:
        fm, body = "", content
    if aliases:
        existing = get_aliases(fm)
        known = {a.lower() for a in existing}
        merged = existing + [a for a in aliases if a.lower() not in known]
        if merged != existing:
            fm = set_fm_list(fm, "aliases", merged)
    for key, value in (scalars or {}).items():
        if not re.search(rf"^{key}\s*:", fm, re.M):
            fm = (fm + "\n" if fm else "") + f"{key}: {json.dumps(value, ensure_ascii=False)}"
    if not fm.strip():
        return content
    return f"---\n{fm}\n---\n{body}"


def get_fm_scalar(fm_text: str, key: str) -> str:
    """Read a one-line property the way Obsidian writes it: quoted, unquoted, or empty."""
    m = re.search(rf"^{re.escape(key)}\s*:[ \t]*(.*)$", fm_text or "", re.M)
    if not m:
        return ""
    raw = m.group(1).strip()
    if raw in ("", "null", "~", '""', "''"):
        return ""
    if raw.startswith('"'):
        try:
            return str(json.loads(raw)).strip()
        except ValueError:
            pass
    return raw.strip("\"'").strip()


def set_fm_scalar(fm_text: str, key: str, value: str) -> str:
    """Set (or add) a one-line property, replacing any existing value."""
    line = f"{key}: {json.dumps(value, ensure_ascii=False)}"
    pattern = re.compile(rf"^{re.escape(key)}\s*:.*$", re.M)
    if pattern.search(fm_text or ""):
        return pattern.sub(lambda _: line, fm_text, count=1)
    return (fm_text + "\n" if fm_text else "") + line


def set_fm_scalars(content: str, values: dict) -> str:
    fm, body = split_frontmatter(content)
    if fm is None:
        fm, body = "", content
    for key, value in values.items():
        fm = set_fm_scalar(fm, key, value)
    return f"---\n{fm}\n---\n{body}"


def section_lines(content: str, header: str) -> list:
    """Non-empty lines under a '## Header', up to the next heading of the same or higher level."""
    lines = content.split("\n")
    level = len(header) - len(header.lstrip("#"))
    start = next((i for i, l in enumerate(lines) if l.strip() == header), None)
    if start is None:
        return []
    out = []
    for l in lines[start + 1:]:
        m = re.match(r"^(#+)\s", l)
        if m and len(m.group(1)) <= level:
            break
        if l.strip() and not l.strip().startswith("*None noted"):
            out.append(l.strip())
    return out


def unlink(text: str) -> str:
    """[[File|Shown]] -> Shown, [[File]] -> File (for compact prompt text)."""
    return re.sub(r"\[\[([^\]|]+\|)?([^\]]+)\]\]", r"\2", text)


def add_to_section(content: str, header: str, new_line: str, replace_prefix: str = None,
                   before: str = None) -> str:
    """Add a bullet at the END of a section (chronological), skipping duplicates within that section.
    replace_prefix: a line in the section that is exactly this, or this followed by ':', is replaced
    instead (so re-saving a session updates its entry). before: if the section doesn't exist yet,
    create it just above this header (when present) instead of at the end of the note."""
    lines = content.split("\n")
    level = len(header) - len(header.lstrip("#"))
    start = next((i for i, l in enumerate(lines) if l.strip() == header), None)
    if start is None:
        at = next((i for i, l in enumerate(lines) if l.strip() == before), None) if before else None
        if at is None:
            return content.rstrip() + f"\n\n{header}\n{new_line}\n"
        lines[at:at] = [header, new_line, ""]
        return "\n".join(lines)

    end = len(lines)
    for j in range(start + 1, len(lines)):
        m = re.match(r"^(#+)\s", lines[j])
        if m and len(m.group(1)) <= level:
            end = j
            break

    section = lines[start + 1:end]
    if any(l.strip() == new_line.strip() for l in section):
        return content
    if replace_prefix:
        for j in range(start + 1, end):
            stripped = lines[j].strip()
            if stripped == replace_prefix or stripped.startswith(replace_prefix + ":"):
                lines[j] = new_line
                return "\n".join(lines)

    keep = [l for l in section if l.strip() != "*None noted yet.*"]
    k = len(keep)
    while k > 0 and keep[k - 1].strip() == "":
        k -= 1
    body, trailing = keep[:k], keep[k:]
    body.append(new_line)
    if not trailing and end < len(lines):
        trailing = [""]
    lines[start + 1:end] = body + trailing
    return "\n".join(lines)


# --------------------------------------------------------------------------
# All-or-nothing vault writes
# --------------------------------------------------------------------------
class VaultWriter:
    """Stage every file change in memory, then write them together. If anything fails
    part-way, every file already touched is restored to what it was."""

    def __init__(self):
        self.staged = {}

    @staticmethod
    def read_disk(path):
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                return f.read().replace("\r\n", "\n")
        return None

    def read(self, path):
        return self.staged[path] if path in self.staged else self.read_disk(path)

    def write(self, path, content):
        self.staged[path] = content

    def commit(self):
        originals = {}
        try:
            for path, content in self.staged.items():
                originals[path] = self.read_disk(path)
                directory = os.path.dirname(path)
                os.makedirs(directory, exist_ok=True)
                fd, tmp = tempfile.mkstemp(dir=directory, prefix=".coc-", suffix=".tmp")
                try:
                    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
                        f.write(content)
                    os.replace(tmp, path)
                finally:
                    if os.path.exists(tmp):
                        os.remove(tmp)
        except Exception:
            for path, original in originals.items():
                try:
                    if original is None:
                        if os.path.exists(path):
                            os.remove(path)
                    else:
                        with open(path, "w", encoding="utf-8", newline="\n") as f:
                            f.write(original)
                except OSError:
                    pass
            raise


# --------------------------------------------------------------------------
# Vault lookups
# --------------------------------------------------------------------------
def vault_ok() -> bool:
    return os.path.isdir(VAULT_PATH)


def list_notes(folder: str) -> list:
    if not os.path.isdir(folder):
        return []
    return sorted(
        os.path.splitext(f)[0]
        for f in os.listdir(folder)
        if f.endswith(".md") and not f.startswith(".")
    )


def read_aliases_from_disk(folder: str, note_name: str) -> list:
    try:
        with open(os.path.join(folder, note_name + ".md"), "r", encoding="utf-8") as f:
            fm, _ = split_frontmatter(f.read().replace("\r\n", "\n"))
        return get_aliases(fm) if fm else []
    except OSError:
        return []


def find_existing(name: str, entity_type: str, fuzzy: bool = True):
    """Find a note of this type that `name` refers to: exact (case-insensitive), saved alias,
    and - only when fuzzy - a unique single-word match or a very close spelling."""
    folder = ENTITY_FOLDERS[entity_type]
    notes = list_notes(folder)
    key = norm(name)
    if not key or not notes:
        return None
    lookup = {norm(n): n for n in notes}
    if key in lookup:
        return lookup[key]
    for n in notes:
        if any(norm(a) == key for a in read_aliases_from_disk(folder, n)):
            return n
    if not fuzzy:
        return None
    if " " not in key:
        hits = [n for n in notes if key in norm(n).split()]
        if len(hits) == 1:
            return hits[0]
    close = difflib.get_close_matches(key, list(lookup), n=1, cutoff=0.9)
    return lookup[close[0]] if close else None


def other_type_note_exists(filename: str, entity_type: str) -> bool:
    return any(
        os.path.exists(os.path.join(folder, filename + ".md"))
        for t, folder in ENTITY_FOLDERS.items()
        if t != entity_type
    )


def all_pc_names() -> list:
    names = list(ROSTER)
    names += [n for n in list_notes(PCS_DIR) if n not in ROSTER]
    return names


def pc_aliases(pc: str) -> list:
    aliases = [t for t in pc.split() if len(t) >= 3]
    if pc in ROSTER:
        aliases.append(ROSTER[pc])
    aliases += read_aliases_from_disk(PCS_DIR, pc)
    return dedupe(aliases, exclude=pc)


def pc_name_keys() -> set:
    keys = set()
    for pc in all_pc_names():
        keys.add(norm(pc))
        keys.update(norm(a) for a in pc_aliases(pc))
    return keys


def match_pc(name: str) -> str:
    """Full PC name for a character name, first/last name, saved alias or player name; '' if none."""
    key = norm(name)
    if not key:
        return ""
    for pc in all_pc_names():
        if key == norm(pc) or key in {norm(a) for a in pc_aliases(pc)}:
            return pc
    return ""


def mentioned_pcs(raw_notes: str) -> list:
    """[(pc, the word the notes used)] for investigators named in the notes, in order of first mention."""
    hits = []
    for pc in all_pc_names():
        best = None
        for n in [pc] + pc_aliases(pc):
            m = re.search(rf"(?<!\w){re.escape(n)}(?!\w)", raw_notes, re.I)
            if m and (best is None or m.start() < best[0]):
                best = (m.start(), m.group(0))
        if best:
            hits.append((best[0], pc, best[1]))
    return [(pc, used) for _, pc, used in sorted(hits)]


def get_next_log_info():
    """Next log number comes from the highest 'Log NN' file; the previous in-game date
    comes from that same log (not from whichever file was edited most recently)."""
    best_num, best_file = 0, None
    for f in glob.glob(os.path.join(LOGS_DIR, "*.md")):
        m = re.search(r"Log\s*0*(\d+)", os.path.basename(f), re.IGNORECASE)
        if m and int(m.group(1)) > best_num:
            best_num, best_file = int(m.group(1)), f

    last_date = ""
    if best_file:
        try:
            with open(best_file, "r", encoding="utf-8") as fh:
                dm = re.search(r'in_game_date:\s*["\']?([^"\'\n]*)["\']?', fh.read())
                if dm and dm.group(1).strip():
                    last_date = dm.group(1).strip()
        except OSError:
            pass
    return f"Log {best_num + 1:02d} - ", last_date


def parse_ingame_date(text: str) -> str:
    """If the notes open with a date line like 'March 18, 2021 -', return it as YYYY-MM-DD."""
    head = text.strip().split("\n", 1)[0][:80]
    cleaned = re.sub(r"(\d)(st|nd|rd|th)\b", r"\1", head)
    cleaned = re.sub(r"[\s\-–—:]+$", "", cleaned).strip().strip(",")
    for fmt in ("%B %d, %Y", "%B %d %Y", "%b %d, %Y", "%b %d %Y", "%b. %d, %Y",
                "%d %B %Y", "%d %b %Y", "%Y-%m-%d", "%m/%d/%Y"):
        try:
            return datetime.strptime(cleaned, fmt).date().isoformat()
        except ValueError:
            continue
    return ""


# --------------------------------------------------------------------------
# Ollama
# --------------------------------------------------------------------------
class ExtractionError(Exception):
    pass


def ollama_request(path: str, payload=None, timeout: int = 10, base: str = None) -> dict:
    base = base or OLLAMA_BASE
    url = base.rstrip("/") + path
    if payload is None:
        req = urllib.request.Request(url)
    else:
        req = urllib.request.Request(
            url, data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:300]
        raise ExtractionError(f"Ollama returned HTTP {e.code}: {detail}")
    except urllib.error.URLError as e:
        raise ExtractionError(f"Can't reach Ollama at {base} ({e.reason}). Is it running?")
    except (TimeoutError, OSError):
        raise ExtractionError(f"Ollama didn't answer within {timeout} seconds.")
    except json.JSONDecodeError:
        raise ExtractionError("Ollama sent back something that wasn't JSON.")


def model_installed() -> bool:
    tags = ollama_request("/api/tags", timeout=5)
    names = [m.get("name", "") for m in tags.get("models", [])]
    wanted = MODEL_NAME if ":" in MODEL_NAME else MODEL_NAME + ":latest"
    return wanted in names


def parse_llm_json(text: str) -> dict:
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", text, re.S)
        if not m:
            raise
        data = json.loads(m.group(0))
    if not isinstance(data, dict):
        raise ValueError("expected a JSON object")
    return data


def str_list(v) -> list:
    if not isinstance(v, list):
        return []
    return [x.strip() for x in v if isinstance(x, str) and x.strip()]


def pair_list(v, a: str, b: str) -> list:
    out = []
    if isinstance(v, list):
        for item in v:
            if isinstance(item, dict):
                x, y = item.get(a), item.get(b)
                if isinstance(x, str) and isinstance(y, str) and x.strip() and y.strip():
                    out.append({a: x.strip(), b: y.strip()})
    return out


def one_line(v) -> str:
    """Collapse whitespace/newlines so model or user text fits on one Markdown bullet."""
    return re.sub(r"\s+", " ", v).strip() if isinstance(v, str) else ""


def relation_list(v) -> list:
    """[{npc, other, description}]; rows without both names are dropped, description may be empty."""
    out = []
    for item in v if isinstance(v, list) else []:
        if isinstance(item, dict):
            npc, other = one_line(item.get("npc")), one_line(item.get("other"))
            if npc and other:
                out.append({"npc": npc, "other": other, "description": one_line(item.get("description"))})
    return out


def detail_list(v) -> list:
    """[{name, occupation, nationality}] with a name and at least one field."""
    out = []
    for item in v if isinstance(v, list) else []:
        if isinstance(item, dict) and one_line(item.get("name")):
            row = {"name": one_line(item.get("name"))}
            row.update({key: one_line(item.get(key))[:80] for key, _ in NPC_FIELDS})
            if any(row[key] for key, _ in NPC_FIELDS):
                out.append(row)
    return out


JSON_SHAPE = """{
  "npcs": ["Full Name"],
  "locations": ["Place"],
  "clues": ["Item"],
  "npc_locations": [{"npc": "Name", "location": "Place"}],
  "clue_sources": [{"clue": "Item", "source": "Person or place it came from"}],
  "aliases": [{"name": "Name used first", "also_known_as": "Other name for the same person or place"}],
  "summaries": [{"name": "NPC or location", "summary": "One short sentence: what they did or what happened there"}],
  "relationships": [{"npc": "Name", "other": "Another NPC's name", "description": "Short sentence naming both"}],
  "open_questions": ["Unanswered question the investigators have"],
  "npc_details": [{"name": "NPC", "occupation": "Job or role, or empty", "nationality": "Nationality, or empty"}],
  "pc_actions": [{"pc": "Player character's full name", "summary": "What that investigator did this session"}]
}"""


BACKGROUND_MAX_CHARS = 6000   # ~1500 tokens: keeps the prompt well inside an 8k context
BACKGROUND_MAX_ENTITIES = 25
BACKGROUND_SESSIONS = 3       # most recent summaries per NPC/place


NAME_STOPWORDS = {"the", "a", "an", "of", "and", "de", "la", "el", "del", "von", "van"} | HONORIFICS


def appears_in_notes(name: str, entity_type: str, raw_notes: str) -> bool:
    """True if any distinctive word of the name (or of the matching vault note's name/aliases) is in
    the notes. Loose on purpose, so the model's spelling fixes ('Titicaca' for 'Titikaka') survive
    as long as one word lines up."""
    names = [name]
    existing = find_existing(name, entity_type)
    if existing:
        names += [existing] + read_aliases_from_disk(ENTITY_FOLDERS[entity_type], existing)
    words = {w for n in names for w in norm(n).split() if len(w) >= 3 and w not in NAME_STOPWORDS}
    if not words:
        return True
    text = norm(raw_notes)
    return any(re.search(rf"(?<!\w){re.escape(w)}(?!\w)", text) for w in words)


def mentioned_notes(raw_notes: str, entity_type: str) -> list:
    """Existing notes of this type whose name, saved alias, or short form appears in the notes,
    ordered by first mention."""
    folder = ENTITY_FOLDERS[entity_type]
    hits = []
    for note in list_notes(folder):
        saved = read_aliases_from_disk(folder, note)
        names = dedupe([note] + saved + [a for n in [note] + saved for a in auto_aliases(n, entity_type)],
                       key=link_key)
        positions = [m.start() for n in names
                     for m in [re.search(rf"(?<!\w){re.escape(n)}(?!\w)", raw_notes, re.I)] if m]
        if positions:
            hits.append((min(positions), note))
    return [note for _, note in sorted(hits)]


def story_so_far(raw_notes: str) -> tuple:
    """(background text, mentioned names by type) for NPCs and places this session's notes mention."""
    entries, mentioned = [], {}
    for etype, label in (("npc", "NPC"), ("location", "Place")):
        mentioned[etype] = mentioned_notes(raw_notes, etype)
        for note in mentioned[etype]:
            try:
                with open(os.path.join(ENTITY_FOLDERS[etype], note + ".md"), encoding="utf-8") as f:
                    content = f.read().replace("\r\n", "\n")
            except OSError:
                continue
            fm, _ = split_frontmatter(content)
            facts = []
            aliases = get_aliases(fm or "")
            if aliases:
                facts.append("also called " + ", ".join(aliases))
            if etype == "npc":
                facts += [f"{key}: {v}" for key, _ in NPC_FIELDS for v in [get_fm_scalar(fm, key)] if v]
            parts = [f"- {note} ({label}" + (f"; {'; '.join(facts)}" if facts else "") + ")"]
            rels = [unlink(l.lstrip("- ")) for l in section_lines(content, "## Relationships")]
            if rels:
                parts.append("Relationships: " + " / ".join(rels))
            history = [unlink(l.lstrip("- ")) for l in section_lines(content, "## Log History") if "]]:" in l]
            if history:
                parts.append("Earlier: " + " / ".join(history[-BACKGROUND_SESSIONS:]))
            entries.append(". ".join(p.rstrip(". ") for p in parts) + ".")
    text = ""
    for entry in entries[:BACKGROUND_MAX_ENTITIES]:
        if len(text) + len(entry) > BACKGROUND_MAX_CHARS:
            break
        text += entry + "\n"
    return text.strip(), mentioned


def build_prompt(raw_notes: str, explicit_clues: list) -> str:
    pc_lines = "\n".join(
        f"- {pc} (also written as: {', '.join(pc_aliases(pc)) or 'n/a'})" for pc in all_pc_names()
    )
    background, mentioned = story_so_far(raw_notes)
    named = mentioned_pcs(raw_notes)
    named_block = (
        "INVESTIGATORS NAMED IN THESE NOTES (give each one a pc_actions entry if the notes say what they did):\n"
        + "\n".join(f'- {pc} (written as "{used}")' for pc, used in named) + "\n\n" if named else ""
    )

    def known_names(etype, folder):
        # Names this session mentions first, so a big campaign never pushes them past the cap.
        first = mentioned.get(etype, [])
        return (first + [n for n in list_notes(folder) if n not in first])[:150]

    known = (
        f"NPCs: {known_names('npc', NPCS_DIR)}\n"
        f"Locations: {known_names('location', LOCATIONS_DIR)}\n"
        f"Clues: {known_names('clue', CLUES_DIR)}"
    )
    background_block = (
        "WHAT WE ALREADY KNOW FROM EARLIER SESSIONS (use this to understand who is who; extract only what\n"
        f"THIS session's notes say):\n{background}\n\n" if background else ""
    )
    return f"""You are helping a player keep notes for a Call of Cthulhu tabletop RPG campaign.
The notes were written by one of the players, in first person plural ("we").

PLAYER CHARACTERS (never list these characters, or the real people playing them, as NPCs):
{pc_lines}

ALREADY IN THE CAMPAIGN VAULT (when the notes refer to one of these, reuse the exact spelling below):
{known}

{background_block}{named_block}CLUES THE PLAYER ALREADY FLAGGED: {explicit_clues}

SESSION NOTES:
\"\"\"{raw_notes}\"\"\"

Rules:
- npcs: named non-player characters only. If one person is called by two names, list the first name used
  and record the other name in "aliases". Fix obvious spelling inconsistencies.
- locations: specific named places (countries, cities, lakes, buildings, bars, hotels). Not generic phrases like "the mountains".
- clues: physical items, documents, tomes, artifacts and samples that were found, shown, or discussed. Never people or places.
- npc_locations: where each NPC was met, seen, or stays. Use names exactly as in your npcs/locations lists.
- clue_sources: where or from whom a clue came. Use names exactly as in your lists.
- summaries: for each NPC and location you listed, one short past-tense sentence (under 25 words) on what that
  NPC did, said, or seemed like this session, or what happened at that place. Include behaviour and mood
  (e.g. "Met us at the airport and seemed anxious."). Use only what the notes say about that exact NPC or
  place; never move an event to a different place. Skip any that are only mentioned in passing.
- relationships: connections between two NPCs that the notes state (employer, servant, family, rival, ally,
  alias of...). Both must be in your npcs list. The description names both people, e.g.
  "Luis Mendoza is Augustus Larkin's batman." Never include player characters.
- open_questions: up to 6 mysteries or unanswered questions raised this session, written as questions
  (e.g. "Why won't the locals go near Luis?"). Each must be about something specific in the notes, and no two
  may ask about the same thing. No generic questions such as "What dangers lie ahead?".
- pc_actions: for each player character the notes single out by name (character name, first or last name,
  or the player's name), one short past-tense sentence (under 25 words) on what they personally did or
  experienced, e.g. "Recognised that the artifacts came from different periods and cultures." Use the full
  character name from the PLAYER CHARACTERS list. When one sentence names two investigators, give each of
  them their own entry describing their own part. Skip things the whole group ("we") did.
- npc_details: for each NPC you listed, their occupation or role (e.g. "expedition leader", "batman",
  "cult investigator and author") and nationality, only if this session's notes state or clearly imply it.
  Leave a field as an empty string when unknown. Never guess a nationality from a name.
- Only include things actually stated in the notes. Do not invent anything.

Return ONLY valid JSON in exactly this shape:
{JSON_SHAPE}
"""


def extract_with_ollama(raw_notes: str, explicit_clues: list) -> dict:
    payload = {
        "model": MODEL_NAME,
        "system": "You are a careful note-taking assistant for a tabletop RPG. You reply with strict JSON only.",
        "prompt": build_prompt(raw_notes, explicit_clues),
        "format": "json",
        "stream": False,
        "options": {"temperature": 0.1, "num_ctx": OLLAMA_NUM_CTX},
    }
    for attempt in range(2):
        body = ollama_request("/api/generate", payload, OLLAMA_TIMEOUT)
        try:
            data = parse_llm_json(body.get("response", ""))
            return {
                "npcs": str_list(data.get("npcs")),
                "locations": str_list(data.get("locations")),
                "clues": str_list(data.get("clues")),
                "npc_locations": pair_list(data.get("npc_locations"), "npc", "location"),
                "clue_sources": pair_list(data.get("clue_sources"), "clue", "source"),
                "aliases": [
                    {"name": r["name"], "alias": r["also_known_as"]}
                    for r in pair_list(data.get("aliases"), "name", "also_known_as")
                ],
                "summaries": pair_list(data.get("summaries"), "name", "summary"),
                "relationships": relation_list(data.get("relationships")),
                "open_questions": str_list(data.get("open_questions")),
                "npc_details": detail_list(data.get("npc_details")),
                "pc_actions": [{"name": r["pc"], "summary": r["summary"]}
                               for r in pair_list(data.get("pc_actions"), "pc", "summary")],
            }
        except ValueError:
            payload["options"]["temperature"] = 0.4  # nudge the retry
    raise ExtractionError("The model didn't return valid JSON (tried twice). You can still add entities by hand below.")


# --------------------------------------------------------------------------
# Analysis post-processing
# --------------------------------------------------------------------------
def canonicalize(names: list, entity_type: str):
    """Collapse duplicates and snap names onto notes that already exist in the vault."""
    out, existing, seen = [], [], set()
    for raw in names:
        name = re.sub(r"\s+", " ", raw).strip()
        if not name or len(name) > 80:
            continue
        found = find_existing(name, entity_type)
        canon = found or name
        key = norm(canon)
        if key in seen:
            continue
        seen.add(key)
        out.append(canon)
        if found:
            existing.append(canon)
    return out, existing


def drop_partial_names(names: list) -> list:
    """'Larkin' is dropped when 'Augustus Larkin' is also in the list."""
    multi_tokens = {t for n in names if " " in norm(n) for t in norm(n).split()}
    return [n for n in names if " " in norm(n) or norm(n) not in multi_tokens]


def match_staged(name: str, staged: list):
    key = norm(name)
    if not key or not staged:
        return None
    by_norm = {norm(s): s for s in staged}
    if key in by_norm:
        return by_norm[key]
    for s in staged:
        s_tokens = norm(s).split()
        if key in s_tokens or (len(s_tokens) == 1 and s_tokens[0] in key.split()):
            return s
    close = difflib.get_close_matches(key, list(by_norm), n=1, cutoff=0.8)
    return by_norm[close[0]] if close else None


# --------------------------------------------------------------------------
# Linking the narrative
# --------------------------------------------------------------------------
def link_first_occurrences(text: str, entities: list) -> str:
    """entities: [(filename, [primary name, alias, ...]), ...]
    One pass, case-insensitive, first mention of each entity only. Never touches existing [[links]]
    and never nests a link inside another."""
    alias_map = {}
    for filename, names in entities:  # full names get priority over short aliases
        if names:
            alias_map.setdefault(names[0].lower(), filename)
    for filename, names in entities:
        for alias in names[1:]:
            alias_map.setdefault(alias.lower(), filename)
    if not alias_map:
        return text

    ordered = sorted(alias_map, key=len, reverse=True)
    pattern = re.compile(r"(?<![\w\[])(" + "|".join(re.escape(a) for a in ordered) + r")(?![\w\]])", re.IGNORECASE)
    linked = set()

    def repl(m):
        filename = alias_map[m.group(1).lower()]
        if filename in linked:
            return m.group(0)
        linked.add(filename)
        return wikilink(filename, m.group(1))

    parts = re.split(r"(\[\[.*?\]\])", text)
    return "".join(p if p.startswith("[[") else pattern.sub(repl, p) for p in parts)


# --------------------------------------------------------------------------
# Note creation / updating
# --------------------------------------------------------------------------
PERSON_OR_PLACE_TEMPLATE = """---
type: {type}
created_from: "[[{log}]]"
---
# {name}

## Notes
*Manual observations and notes.*

{assoc_header}
*None noted yet.*

## Log History
*None noted yet.*
"""

CLUE_TEMPLATE = """---
type: clue
status: In Possession
first_recorded: "[[{log}]]"
---
# {name}

## Details & Description
*Physical condition, inscriptions, or translation details.*

## Discovery & Origin
*None noted yet.*

## Relevant Logs
*None noted yet.*
"""


def image_index() -> dict:
    """norm(file stem) -> file name, for every picture in the vault (dot-folders like .obsidian skipped)."""
    index = {}
    for root, dirs, files in os.walk(VAULT_PATH):
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        for f in sorted(files):
            stem, ext = os.path.splitext(f)
            if ext.lower() in IMAGE_EXTS:
                index.setdefault(norm(stem), f)
    return index


def image_ref(value: str) -> str:
    """The picture an `image` property points at: '[[a.jpg]]', '![[a.jpg|200]]', 'a.jpg' or a URL."""
    value = (value or "").strip()
    m = re.search(r"\[\[([^\]|]+)", value)
    if m:
        return m.group(1).strip()
    return value.lstrip("!").strip()


EMBED_RE = re.compile(r"!\[\[([^\]|]+\.(?:png|jpe?g|webp|gif))(?:\|[^\]]*)?\]\]", re.I)


def npc_image(fm: str, names: list, images: dict, body: str = "") -> str:
    """The `image` property if set; else a picture named after the NPC or an alias; else the first
    picture pasted into the note itself (outside the info box)."""
    chosen = image_ref(get_fm_scalar(fm, "image"))
    if chosen:
        return chosen
    named = next((images[norm(n)] for n in names if norm(n) in images), "")
    if named:
        return named
    outside_box = "\n".join(l for l in body.split("\n") if not l.startswith(">"))
    m = EMBED_RE.search(outside_box)
    return m.group(1).strip() if m else ""


def table_cell(text: str) -> str:
    return text.replace("|", "\\|") if text else "*Unknown*"


PC_FIELDS = (("player", "Player"),) + NPC_FIELDS
PROFILE_FIELDS = {"npc": NPC_FIELDS, "pc": PC_FIELDS}
FIRST_LABEL = {"npc": "First seen", "pc": "First session"}


def build_infobox(name: str, fm: str, image: str, kind: str = "npc") -> list:
    box = [f"> [!infobox] {name}"]
    if image.startswith(("http://", "https://")):
        box.append(f"> ![|250]({image})")
    elif image:
        box.append(f"> ![[{image}|250]]")
    else:
        box.append(f'> *No picture yet: save one as "{sanitize_filename(name)}.jpg" (or .png) anywhere in the vault.*')
    box += [">", f"> | **Name** | {table_cell(name)} |", "> | --- | --- |"]
    for key, label in PROFILE_FIELDS[kind]:
        box.append(f"> | **{label}** | {table_cell(get_fm_scalar(fm, key))} |")
    first = get_fm_scalar(fm, "created_from")
    if first:
        box.append(f"> | **{FIRST_LABEL[kind]}** | {table_cell(first)} |")
    return box


def refresh_infobox(content: str, name: str, images: dict, kind: str = "npc") -> str:
    """Rebuild the NPC/PC info box from the note's properties; fill the `image` property from a picture
    named after the character (or one of their aliases) when it is still empty."""
    fm, body = split_frontmatter(content)
    fm = fm or ""
    for key in [k for k, _ in PROFILE_FIELDS[kind]] + ["image"]:  # empty fields to fill in Obsidian's Properties panel
        if not re.search(rf"^{key}\s*:", fm, re.M):
            fm = set_fm_scalar(fm, key, "")
    image = npc_image(fm, [name] + get_aliases(fm), images, body)
    if image and not get_fm_scalar(fm, "image"):
        fm = set_fm_scalar(fm, "image", image if image.startswith("http") else f"[[{image}]]")

    lines = body.split("\n")
    start = next((i for i, l in enumerate(lines) if l.startswith("> [!infobox]")), None)
    if start is not None:
        end = start
        while end < len(lines) and lines[end].startswith(">"):
            end += 1
        if end < len(lines) and not lines[end].strip():
            end += 1
        del lines[start:end]
    heading = next((i for i, l in enumerate(lines) if l.startswith("# ")), None)
    box = build_infobox(name, fm, image, kind)
    if heading is None:
        lines[0:0] = box + [""]
    else:
        lines[heading + 1:heading + 1] = [""] + box
        if heading + 1 + len(box) + 1 < len(lines) and lines[heading + 2 + len(box)].strip():
            lines.insert(heading + 2 + len(box), "")
    return f"---\n{fm}\n---\n" + "\n".join(lines)


def upsert_entity(writer: VaultWriter, ent: dict, log_title: str, images: dict = None) -> str:
    folder = ENTITY_FOLDERS[ent["type"]]
    path = os.path.join(folder, ent["filename"] + ".md")
    session_line = f"- [[{log_title}]]"
    existing = writer.read(path)
    created = existing is None

    if ent["type"] == "clue":
        content = existing if existing is not None else CLUE_TEMPLATE.format(log=log_title, name=ent["name"])
        if ent["source"]:
            content = add_to_section(content, "## Discovery & Origin", f"- Discovered via: {ent['source']}")
        content = add_to_section(content, "## Relevant Logs", session_line)
    else:
        assoc_header = "## Associated Locations" if ent["type"] in ("npc", "pc") else "## Associated People"
        content = existing if existing is not None else PERSON_OR_PLACE_TEMPLATE.format(
            type=ent["type"], log=log_title, name=ent["name"], assoc_header=assoc_header)
        for link in ent["assoc"]:
            content = add_to_section(content, assoc_header, f"- {link}")
        for line in ent.get("relations", []):
            content = add_to_section(content, "## Relationships", line, before="## Log History")
        summary = one_line(ent.get("summary"))
        content = add_to_section(content, "## Log History",
                                 f"{session_line}: {summary}" if summary else session_line,
                                 replace_prefix=session_line)

    persist = list(ent["explicit"])
    if ent["filename"] != ent["name"]:
        persist.append(ent["name"])
    scalars = {"player": ROSTER[ent["name"]]} if ent["type"] == "pc" and ent["name"] in ROSTER else {}
    if ent["type"] in PROFILE_FIELDS:
        scalars.update({key: "" for key, _ in PROFILE_FIELDS[ent["type"]] if key not in scalars})
        scalars["image"] = ""
    content = update_frontmatter(content, dedupe(persist, exclude=ent["filename"]), scalars)
    if ent["type"] in PROFILE_FIELDS:
        details = {k: v for k, v in (ent.get("details") or {}).items() if v}
        if details:
            content = set_fm_scalars(content, details)
        content = refresh_infobox(content, ent["filename"], image_index() if images is None else images,
                                  ent["type"])

    writer.write(path, content)
    return "created" if created else "updated"


# --------------------------------------------------------------------------
# HTML
# --------------------------------------------------------------------------
HTML_TEMPLATE = r"""
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <title>Call of Cthulhu - Log Ingest</title>
{% raw %}
    <style>
        body { font-family: 'Segoe UI', Tahoma, sans-serif; background: #0d1117; color: #c9d1d9; max-width: 880px; margin: 30px auto; padding: 20px; }
        h2 { color: #58a6ff; border-bottom: 1px solid #21262d; padding-bottom: 8px; margin-top: 0; }
        label { display: block; font-weight: bold; margin-top: 14px; margin-bottom: 4px; color: #8b949e; font-size: 13px; text-transform: uppercase; letter-spacing: 0.5px; }
        input[type="text"], input[type="date"], textarea, select { width: 100%; box-sizing: border-box; background: #161b22; border: 1px solid #30363d; color: #c9d1d9; border-radius: 6px; padding: 10px; font-size: 14px; }
        input[type="date"]::-webkit-calendar-picker-indicator { filter: invert(0.8); cursor: pointer; }
        input:focus, textarea:focus, select:focus { border-color: #58a6ff; outline: none; }
        .row { display: flex; gap: 15px; }
        .col { flex: 1; }
        .pc-container { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 5px; }
        .pc-pill { background: #21262d; border: 1px solid #30363d; padding: 6px 12px; border-radius: 20px; cursor: pointer; user-select: none; font-size: 13px; }
        .pc-pill.active { background: #238636; border-color: #2ea043; color: white; }
        .btn-main { background: #1f6feb; color: white; border: none; padding: 12px 24px; font-size: 15px; font-weight: bold; border-radius: 6px; cursor: pointer; margin-top: 18px; width: 100%; }
        .btn-main:hover { background: #388bfd; }
        .btn-commit { background: #238636; color: white; border: none; padding: 12px 24px; font-size: 15px; font-weight: bold; border-radius: 6px; cursor: pointer; margin-top: 15px; width: 100%; }
        .btn-commit:hover { background: #2ea043; }
        button:disabled { opacity: 0.5; cursor: not-allowed; }
        .btn-small { background: #21262d; color: #c9d1d9; border: 1px solid #30363d; padding: 5px 12px; border-radius: 6px; cursor: pointer; font-size: 12px; }
        .btn-small:hover:not(:disabled) { border-color: #58a6ff; }
        #review-panel { display: none; background: #161b22; border: 1px solid #30363d; border-radius: 8px; padding: 16px; margin-top: 20px; }
        .tag-group { margin-bottom: 14px; }
        .tag-group h4 { margin: 0 0 6px 0; color: #8b949e; font-size: 13px; text-transform: uppercase; }
        .tag-list { display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 6px; }
        .tag { background: #21262d; border: 1px solid #30363d; padding: 4px 10px; border-radius: 14px; font-size: 13px; display: flex; align-items: center; gap: 6px; }
        .tag.existing { border-color: #2ea043; }
        .tag-del { cursor: pointer; color: #f85149; font-weight: bold; }
        .tag-add-input { width: 220px !important; padding: 4px 8px !important; font-size: 12px !important; display: inline-block; }
        .rel-row { display: flex; gap: 8px; align-items: center; margin-bottom: 6px; }
        .rel-row select, .rel-row input { padding: 6px 8px; font-size: 13px; }
        .rel-row select { flex: 0 1 190px; min-width: 140px; }
        .rel-row input[type="text"] { flex: 1 1 auto; min-width: 0; }
        .rel-label { color: #8b949e; font-size: 12px; white-space: nowrap; }
        .sum-name { flex: 0 0 170px; font-size: 13px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
        .sum-kind { color: #8b949e; font-size: 11px; }
        .legend { font-size: 12px; color: #8b949e; margin: 0 0 12px 0; }
        #status { margin-top: 15px; font-weight: bold; padding: 10px; border-radius: 6px; display: none; white-space: pre-wrap; }
        #vault-error { background: #f8514922; border: 1px solid #f85149; color: #f85149; padding: 10px; border-radius: 6px; margin-bottom: 12px; }
        .success { background: #1f6feb22; border: 1px solid #1f6feb; color: #58a6ff; }
        .error { background: #f8514922; border: 1px solid #f85149; color: #f85149; }
        #settings-overlay { display: none; position: fixed; inset: 0; background: rgba(1,4,9,0.82); overflow-y: auto; z-index: 10; }
        .modal { background: #0d1117; border: 1px solid #30363d; border-radius: 8px; max-width: 760px; margin: 30px auto; padding: 20px; }
        .modal h3 { margin-top: 0; color: #58a6ff; }
        .sub { color: #8b949e; font-size: 12px; margin: 8px 0 3px; }
        .dir-item { padding: 5px 8px; cursor: pointer; border-radius: 4px; font-size: 13px; }
        .dir-item:hover { background: #21262d; }
        #s_browser { display: none; background: #161b22; border: 1px solid #30363d; border-radius: 6px; padding: 8px; margin-top: 6px; max-height: 240px; overflow-y: auto; }
        #s_msg { display: none; margin-top: 12px; padding: 8px 10px; border-radius: 6px; font-weight: bold; white-space: pre-wrap; }
        .btn-row { display: flex; gap: 10px; margin-top: 16px; }
        .btn-row button { flex: 1; }
    </style>
{% endraw %}
</head>
<body>
    <h2>Call of Cthulhu: Log Ingest <button class="btn-small" id="open-settings" style="float:right">⚙ Settings</button></h2>

    {% if vault_error %}<div id="vault-error">{{ vault_error }}</div>{% endif %}

    <div class="row">
        <div class="col" style="flex: 2;">
            <label>Log Title</label>
            <input type="text" id="log_title" value="{{ next_log_title }}" data-server="{{ next_log_title }}" autocomplete="off">
        </div>
        <div class="col">
            <label>Real Session Date</label>
            <input type="date" id="real_date" value="{{ today_date }}">
        </div>
        <div class="col">
            <label>In-Game Date</label>
            <input type="date" id="ingame_date" value="{{ last_ingame_date }}" autocomplete="off">
        </div>
    </div>

    <label>Active Party Members (Click to toggle)</label>
    <div class="pc-container" id="pc-container">
        {% for pc in pcs %}
            <div class="pc-pill{% if pc.active %} active{% endif %}" data-name="{{ pc.name }}" title="{{ pc.player }}">{{ pc.name }}</div>
        {% endfor %}
    </div>
    <div style="margin-top: 8px;">
        <input type="text" id="new_pc_input" placeholder="+ Add new investigator &amp; hit Enter..." style="width: 280px; padding: 6px 10px; font-size: 13px;">
    </div>

    <label>Explicit Clues / Items Discovered (comma-separated)</label>
    <input type="text" id="explicit_clues" placeholder="e.g. Tarnished Silver Amulet, Corbitt's Ledger">

    <label>Sanity Loss / Injuries / Mental Trauma</label>
    <input type="text" id="sanity_notes" placeholder="e.g. Julian -4 SAN (ghoul sighting), Cole gained phobia of water, Barton concussed">

    <label>Raw Session Notes (a first line like "March 18, 2021 -" sets the in-game date)</label>
    <textarea id="raw_notes" rows="10" placeholder="Paste your raw notes here..."></textarea>

    <button class="btn-main" id="analyze-btn">Analyze &amp; Review Entities</button>

    <div id="review-panel">
        <h3 style="margin-top:0; color: #58a6ff;">Investigation Review</h3>
        <p class="legend">Click ✖ to purge false positives, or type to add missed entities. Green-outlined tags already exist in your vault and will be updated rather than duplicated.</p>

        <div class="tag-group">
            <h4>NPCs Detected</h4>
            <div class="tag-list" id="review-npcs"></div>
            <input type="text" class="tag-add-input" data-cat="npcs" placeholder="+ Add NPC & Enter">
        </div>

        <div class="tag-group">
            <h4>Locations Detected</h4>
            <div class="tag-list" id="review-locations"></div>
            <input type="text" class="tag-add-input" data-cat="locations" placeholder="+ Add Location & Enter">
        </div>

        <div class="tag-group">
            <h4>Clues &amp; Artifacts Detected</h4>
            <div class="tag-list" id="review-clues"></div>
            <input type="text" class="tag-add-input" data-cat="clues" placeholder="+ Add Clue & Enter">
        </div>

        <div class="tag-group">
            <h4>Who Was Where (NPC &rarr; Location)</h4>
            <div id="rel-npc-loc"></div>
            <button class="btn-small" id="add-npc-loc">+ Link an NPC to a location</button>
        </div>

        <div class="tag-group">
            <h4>Where Clues Came From</h4>
            <div id="rel-clue-src"></div>
            <button class="btn-small" id="add-clue-src">+ Add a clue source</button>
        </div>

        <div class="tag-group">
            <h4>Also Known As (same person or place, different name)</h4>
            <div id="rel-alias"></div>
            <button class="btn-small" id="add-alias">+ Add an alias</button>
        </div>

        <div class="tag-group">
            <h4>What Happened This Session</h4>
            <p class="legend">One line per active investigator, NPC and location, saved beside this session in that note's Log History. Leave a line blank to skip it.</p>
            <div id="rel-summaries"></div>
        </div>

        <div class="tag-group">
            <h4>NPC Details</h4>
            <p class="legend">Saved as properties on each NPC note and shown in its info box. Values already in your vault are filled in; leave a box blank to keep what's there.</p>
            <div id="rel-details"></div>
        </div>

        <div class="tag-group">
            <h4>Relationships Between NPCs</h4>
            <p class="legend">Written to the Relationships section of both NPCs' notes.</p>
            <div id="rel-relationships"></div>
            <button class="btn-small" id="add-relationship">+ Add a relationship</button>
        </div>

        <div class="tag-group">
            <h4>Open Questions</h4>
            <p class="legend">Saved as checkboxes in this session's log. Tick them in Obsidian once answered; the dashboard lists the open ones.</p>
            <div id="rel-questions"></div>
            <button class="btn-small" id="add-question">+ Add a question</button>
        </div>

        <button class="btn-commit" id="commit-btn">Confirm &amp; Commit to Vault</button>
    </div>

    <div id="settings-overlay">
        <div class="modal">
            <h3>Settings</h3>

            <label>Vault folder</label>
            <div class="row">
                <input type="text" id="s_vault" style="flex:1">
                <button class="btn-small" id="s_browse">Browse&hellip;</button>
            </div>
            <p class="legend" id="s_vault_status" style="margin-top:6px;"></p>
            <p class="legend">Tip: create the vault in Obsidian first (or open an existing folder as a vault), then point this app at it. The app creates the sub-folders below by itself the first time it saves.</p>
            <div id="s_browser"></div>

            <label>Folders inside the vault</label>
            <div class="row">
                <div class="col"><div class="sub">Logs</div><input type="text" id="s_f_logs"></div>
                <div class="col"><div class="sub">NPCs</div><input type="text" id="s_f_npcs"></div>
                <div class="col"><div class="sub">PCs</div><input type="text" id="s_f_pcs"></div>
            </div>
            <div class="row">
                <div class="col"><div class="sub">Locations</div><input type="text" id="s_f_locations"></div>
                <div class="col"><div class="sub">Clues &amp; Tomes</div><input type="text" id="s_f_clues"></div>
                <div class="col"></div>
            </div>

            <label>Ollama (the local AI)</label>
            <div class="row">
                <div class="col" style="flex:2;"><div class="sub">Address</div><input type="text" id="s_ollama"></div>
                <div class="col" style="flex:2;"><div class="sub">Model</div><select id="s_model_select"></select><input type="text" id="s_model" placeholder="model name, e.g. qwen2.5:14b" style="display:none; margin-top:6px;"></div>
            </div>
            <div class="row">
                <div class="col"><div class="sub">Timeout (seconds)</div><input type="text" id="s_timeout"></div>
                <div class="col"><div class="sub">Context size (tokens)</div><input type="text" id="s_ctx"></div>
                <div class="col" style="display:flex; align-items:flex-end;"><button class="btn-small" id="s_test" style="width:100%; padding:10px;">Test connection</button></div>
            </div>
            <p class="legend" id="s_ollama_status" style="margin-top:6px;"></p>

            <label>Party roster (character &rarr; player)</label>
            <div id="s_roster"></div>
            <button class="btn-small" id="s_add_pc">+ Add a character</button>

            <label>Dataview dashboard, NPC &amp; PC pages, tidy-up</label>
            <p class="legend">These use your saved settings, so press Save first if you just changed the vault.</p>
            <div class="row">
                <button class="btn-small" id="s_dashboard" style="padding:8px 14px;">Create dashboard note</button>
                <button class="btn-small" id="s_tidy" style="padding:8px 14px;">Convert old log dates for Dataview</button>
                <button class="btn-small" id="s_refresh_npcs" style="padding:8px 14px;" title="Picks up new pictures and properties you edited in Obsidian">Refresh NPC &amp; PC pages</button>
            </div>

            <div id="s_msg"></div>
            <div class="btn-row">
                <button class="btn-commit" id="s_save" style="margin-top:0;">Save settings</button>
                <button class="btn-main" id="s_close" style="margin-top:0; background:#30363d;">Close</button>
            </div>
        </div>
    </div>

    <div id="status"></div>

{% raw %}
    <script>
        const $ = (id) => document.getElementById(id);
        const FIELDS = ["log_title", "real_date", "ingame_date", "sanity_notes", "raw_notes", "explicit_clues"];
        const emptyStaged = () => ({
            npcs: [], locations: [], clues: [],
            existing: { npcs: [], locations: [], clues: [] },
            npc_locations: [], clue_sources: [], aliases: [],
            summaries: {}, relationships: [], open_questions: [],
            npc_details: {}, npc_fields: [{ key: "occupation", label: "Occupation" }, { key: "nationality", label: "Nationality" }]
        });
        let staged = emptyStaged();
        let busy = false;

        // ---------- helpers ----------
        function setStatus(msg, kind) {
            const s = $("status");
            s.style.display = "block";
            s.className = kind;
            s.textContent = msg;
        }

        function el(tag, props, ...kids) {
            const node = document.createElement(tag);
            Object.entries(props || {}).forEach(([k, v]) => {
                if (k === "class") node.className = v;
                else if (k === "text") node.textContent = v;
                else node.setAttribute(k, v);
            });
            kids.forEach(k => { if (k) node.appendChild(k); });
            return node;
        }

        function makeSelect(options, selected, onChange) {
            const sel = document.createElement("select");
            options.forEach(o => {
                const opt = document.createElement("option");
                opt.value = o;
                opt.textContent = o;
                sel.appendChild(opt);
            });
            if (options.includes(selected)) sel.value = selected;
            sel.addEventListener("change", () => onChange(sel.value));
            return sel;
        }

        function delBtn(onClick) {
            const b = el("span", { class: "tag-del", text: "✖", title: "Remove" });
            b.addEventListener("click", onClick);
            return b;
        }

        // ---------- party pills ----------
        function wirePill(pill) {
            pill.addEventListener("click", () => {
                pill.classList.toggle("active");
                saveDraft();
                if ($("review-panel").style.display === "block") renderRelations();  // PC lines follow the party
            });
        }

        function addPC() {
            const input = $("new_pc_input");
            const val = input.value.trim();
            if (!val) return;
            const exists = Array.from(document.querySelectorAll(".pc-pill")).find(p => p.dataset.name.toLowerCase() === val.toLowerCase());
            if (exists) {
                exists.classList.add("active");
            } else {
                const pill = el("div", { class: "pc-pill active", "data-name": val, text: val });
                wirePill(pill);
                $("pc-container").appendChild(pill);
            }
            input.value = "";
            saveDraft();
        }

        function getActivePCs() {
            return Array.from(document.querySelectorAll(".pc-pill.active")).map(p => p.dataset.name);
        }

        // ---------- draft autosave (survives a reload or a failed save) ----------
        function saveDraft() {
            try {
                const d = {};
                FIELDS.forEach(f => d[f] = $(f).value);
                d.pcs = getActivePCs();
                localStorage.setItem("coc_draft", JSON.stringify(d));
            } catch (e) { /* storage unavailable: ignore */ }
        }

        function clearDraft() {
            try { localStorage.removeItem("coc_draft"); } catch (e) {}
        }

        function loadDraft() {
            try {
                const d = JSON.parse(localStorage.getItem("coc_draft") || "null");
                if (!d || !d.raw_notes || !d.raw_notes.trim()) return;
                FIELDS.forEach(f => { if (typeof d[f] === "string") $(f).value = d[f]; });
                if (Array.isArray(d.pcs)) {
                    document.querySelectorAll(".pc-pill").forEach(p => p.classList.toggle("active", d.pcs.includes(p.dataset.name)));
                    d.pcs.forEach(name => {
                        const has = Array.from(document.querySelectorAll(".pc-pill")).some(p => p.dataset.name === name);
                        if (!has) {
                            const pill = el("div", { class: "pc-pill active", "data-name": name, text: name });
                            wirePill(pill);
                            $("pc-container").appendChild(pill);
                        }
                    });
                }
                setStatus("Restored your unsaved draft from this browser.", "success");
            } catch (e) {}
        }

        // ---------- review panel ----------
        function renderReview() {
            ["npcs", "locations", "clues"].forEach(category => {
                const container = $("review-" + category);
                container.replaceChildren();
                staged[category].forEach((item, index) => {
                    const isExisting = staged.existing[category].includes(item);
                    const tag = el("div", { class: "tag" + (isExisting ? " existing" : ""), title: isExisting ? "Already in your vault" : "" });
                    tag.appendChild(el("span", { text: item }));
                    tag.appendChild(delBtn(() => removeTag(category, index)));
                    container.appendChild(tag);
                });
            });
            renderRelations();
        }

        function removeTag(category, index) {
            const removed = staged[category].splice(index, 1)[0];
            staged.existing[category] = staged.existing[category].filter(n => n !== removed);
            staged.npc_locations = staged.npc_locations.filter(r => r.npc !== removed && r.location !== removed);
            staged.clue_sources = staged.clue_sources.filter(r => r.clue !== removed && r.source !== removed);
            staged.aliases = staged.aliases.filter(r => r.name !== removed);
            staged.relationships = staged.relationships.filter(r => r.npc !== removed && r.other !== removed);
            delete staged.summaries[removed];
            delete staged.npc_details[removed];
            renderReview();
        }

        function addTag(category, input) {
            const val = input.value.trim();
            if (!val) return;
            if (!staged[category].some(x => x.toLowerCase() === val.toLowerCase())) staged[category].push(val);
            input.value = "";
            renderReview();
        }

        function renderRelations() {
            const sources = staged.npcs.concat(staged.locations);
            const everything = staged.npcs.concat(staged.locations, staged.clues);

            const nl = $("rel-npc-loc");
            nl.replaceChildren();
            staged.npc_locations.forEach((row, i) => {
                nl.appendChild(el("div", { class: "rel-row" },
                    makeSelect(staged.npcs, row.npc, v => { row.npc = v; }),
                    el("span", { class: "rel-label", text: "was at / is at" }),
                    makeSelect(staged.locations, row.location, v => { row.location = v; }),
                    delBtn(() => { staged.npc_locations.splice(i, 1); renderRelations(); })));
            });
            $("add-npc-loc").disabled = !(staged.npcs.length && staged.locations.length);

            const cs = $("rel-clue-src");
            cs.replaceChildren();
            staged.clue_sources.forEach((row, i) => {
                cs.appendChild(el("div", { class: "rel-row" },
                    makeSelect(staged.clues, row.clue, v => { row.clue = v; }),
                    el("span", { class: "rel-label", text: "came from" }),
                    makeSelect(sources, row.source, v => { row.source = v; }),
                    delBtn(() => { staged.clue_sources.splice(i, 1); renderRelations(); })));
            });
            $("add-clue-src").disabled = !(staged.clues.length && sources.length);

            const al = $("rel-alias");
            al.replaceChildren();
            staged.aliases.forEach((row, i) => {
                const input = el("input", { type: "text", placeholder: "other name, e.g. Jackson Elias" });
                input.value = row.alias || "";
                input.addEventListener("input", () => { row.alias = input.value; });
                al.appendChild(el("div", { class: "rel-row" },
                    makeSelect(everything, row.name, v => { row.name = v; }),
                    el("span", { class: "rel-label", text: "also known as" }),
                    input,
                    delBtn(() => { staged.aliases.splice(i, 1); renderRelations(); })));
            });
            $("add-alias").disabled = !everything.length;

            const sm = $("rel-summaries");
            sm.replaceChildren();
            const summarised = getActivePCs().map(n => [n, "PC"])
                .concat(staged.npcs.map(n => [n, "NPC"]), staged.locations.map(n => [n, "Location"]));
            summarised.forEach(([name, kind]) => {
                const input = el("input", { type: "text", placeholder: kind === "PC"
                    ? "e.g. Picked the lock on the warehouse door." : "e.g. Met us at the airport and seemed anxious." });
                input.value = staged.summaries[name] || "";
                input.addEventListener("input", () => { staged.summaries[name] = input.value; });
                const label = el("span", { class: "sum-name", title: name, text: name + " " });
                label.appendChild(el("span", { class: "sum-kind", text: kind }));
                sm.appendChild(el("div", { class: "rel-row" }, label, input));
            });
            if (!summarised.length) sm.appendChild(el("p", { class: "legend", text: "Add an NPC or location above first." }));

            const dt = $("rel-details");
            dt.replaceChildren();
            staged.npcs.forEach(name => {
                const row = staged.npc_details[name] || (staged.npc_details[name] = {});
                const inputs = staged.npc_fields.map(f => {
                    const input = el("input", { type: "text", placeholder: f.label });
                    input.value = row[f.key] || "";
                    input.addEventListener("input", () => { row[f.key] = input.value; });
                    return input;
                });
                dt.appendChild(el("div", { class: "rel-row" }, el("span", { class: "sum-name", title: name, text: name }), ...inputs));
            });
            if (!staged.npcs.length) dt.appendChild(el("p", { class: "legend", text: "Add an NPC above first." }));

            const rl = $("rel-relationships");
            rl.replaceChildren();
            staged.relationships.forEach((row, i) => {
                const input = el("input", { type: "text", placeholder: "e.g. Luis Mendoza is Augustus Larkin's batman." });
                input.value = row.description || "";
                input.addEventListener("input", () => { row.description = input.value; });
                rl.appendChild(el("div", { class: "rel-row" },
                    makeSelect(staged.npcs, row.npc, v => { row.npc = v; }),
                    el("span", { class: "rel-label", text: "and" }),
                    makeSelect(staged.npcs, row.other, v => { row.other = v; }),
                    input,
                    delBtn(() => { staged.relationships.splice(i, 1); renderRelations(); })));
            });
            $("add-relationship").disabled = staged.npcs.length < 2;

            const qs = $("rel-questions");
            qs.replaceChildren();
            staged.open_questions.forEach((q, i) => {
                const input = el("input", { type: "text", placeholder: "e.g. Why won't the locals go near Luis?" });
                input.value = q;
                input.addEventListener("input", () => { staged.open_questions[i] = input.value; });
                qs.appendChild(el("div", { class: "rel-row" }, input,
                    delBtn(() => { staged.open_questions.splice(i, 1); renderRelations(); })));
            });
        }

        // ---------- analyze ----------
        async function analyzeSession() {
            if (busy) return;
            const rawNotes = $("raw_notes").value.trim();
            if (!rawNotes || !$("log_title").value.trim()) {
                alert("Please provide both a Log Title and Raw Notes.");
                return;
            }
            busy = true;
            $("analyze-btn").disabled = true;
            setStatus("Analyzing with Ollama (people, places, clues, relationships and open questions)...", "success");

            try {
                const res = await fetch("/analyze", {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({ raw_notes: rawNotes, clues: $("explicit_clues").value })
                });
                const data = await res.json();
                if (!res.ok) throw new Error(data.message || ("HTTP " + res.status));

                staged = Object.assign(emptyStaged(), data);
                staged.existing = Object.assign({ npcs: [], locations: [], clues: [] }, data.existing || {});
                staged.summaries = {};
                (data.summaries || []).forEach(r => { staged.summaries[r.name] = r.summary; });
                staged.npc_details = {};
                (data.npc_details || []).forEach(r => { staged.npc_details[r.name] = Object.assign({}, r); });
                if (data.npc_fields) staged.npc_fields = data.npc_fields;
                if (data.ingame_date) $("ingame_date").value = data.ingame_date;
                renderReview();
                $("review-panel").style.display = "block";

                const notes = [];
                if (data.ingame_date) notes.push("In-game date set from the first line of your notes.");
                (data.warnings || []).forEach(w => notes.push(w));
                if (data.warnings && data.warnings.length) setStatus(notes.join("\n"), "error");
                else if (notes.length) setStatus(notes.join("\n"), "success");
                else $("status").style.display = "none";
                saveDraft();
            } catch (err) {
                setStatus("Analysis error: " + err.message, "error");
            } finally {
                busy = false;
                $("analyze-btn").disabled = false;
            }
        }

        // ---------- commit ----------
        async function commitToVault(overwrite) {
            if (busy) return;
            busy = true;
            $("commit-btn").disabled = true;
            setStatus("Writing entities and log to your Obsidian vault...", "success");
            let retryWithOverwrite = false;

            const payload = {
                log_title: $("log_title").value.trim(),
                real_date: $("real_date").value.trim(),
                ingame_date: $("ingame_date").value.trim(),
                sanity_notes: $("sanity_notes").value.trim(),
                raw_notes: $("raw_notes").value.trim(),
                overwrite: !!overwrite,
                pcs: getActivePCs(),
                npcs: staged.npcs,
                locations: staged.locations,
                clues: staged.clues,
                npc_locations: staged.npc_locations,
                clue_sources: staged.clue_sources,
                aliases: staged.aliases.filter(a => a.alias && a.alias.trim()),
                summaries: getActivePCs().concat(staged.npcs, staged.locations)
                    .filter(n => (staged.summaries[n] || "").trim())
                    .map(n => ({ name: n, summary: staged.summaries[n].trim() })),
                relationships: staged.relationships.filter(r => r.npc && r.other && r.npc !== r.other),
                open_questions: staged.open_questions.map(q => q.trim()).filter(q => q),
                npc_details: staged.npcs.map(n => {
                    const row = { name: n };
                    staged.npc_fields.forEach(f => { row[f.key] = ((staged.npc_details[n] || {})[f.key] || "").trim(); });
                    return row;
                })
            };

            try {
                const res = await fetch("/save", {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify(payload)
                });
                const result = await res.json();

                if (result.status === "ok") {
                    setStatus("Saved! Created " + result.created + " new note(s), updated " + result.updated + " existing note(s).", "success");
                    $("raw_notes").value = "";
                    $("explicit_clues").value = "";
                    $("sanity_notes").value = "";
                    $("review-panel").style.display = "none";
                    staged = emptyStaged();
                    clearDraft();
                    if (result.next_log_title) $("log_title").value = result.next_log_title;
                } else if (result.status === "exists") {
                    if (confirm(result.message + "\n\nOverwrite it? A backup copy of the old version will be kept in 01 Logs/.backups")) {
                        retryWithOverwrite = true;
                    } else {
                        setStatus("Not saved. Change the log title and commit again (your notes are still here).", "error");
                    }
                } else {
                    setStatus("Error saving: " + result.message + "\n(Your notes are still here.)", "error");
                }
            } catch (err) {
                setStatus("Commit failed: " + err.message + "\n(Your notes are still here.)", "error");
            } finally {
                busy = false;
                $("commit-btn").disabled = false;
            }
            if (retryWithOverwrite) return commitToVault(true);
        }

        // ---------- wiring ----------
        document.querySelectorAll(".pc-pill").forEach(wirePill);
        $("new_pc_input").addEventListener("keydown", e => { if (e.key === "Enter") addPC(); });
        document.querySelectorAll(".tag-add-input").forEach(input => {
            input.addEventListener("keydown", e => { if (e.key === "Enter") addTag(input.dataset.cat, input); });
        });
        $("analyze-btn").addEventListener("click", analyzeSession);
        $("commit-btn").addEventListener("click", () => commitToVault(false));
        $("add-npc-loc").addEventListener("click", () => {
            staged.npc_locations.push({ npc: staged.npcs[0], location: staged.locations[0] });
            renderRelations();
        });
        $("add-clue-src").addEventListener("click", () => {
            const sources = staged.npcs.concat(staged.locations);
            staged.clue_sources.push({ clue: staged.clues[0], source: sources[0] });
            renderRelations();
        });
        $("add-alias").addEventListener("click", () => {
            staged.aliases.push({ name: staged.npcs.concat(staged.locations, staged.clues)[0], alias: "" });
            renderRelations();
        });
        $("add-relationship").addEventListener("click", () => {
            staged.relationships.push({ npc: staged.npcs[0], other: staged.npcs[1], description: "" });
            renderRelations();
        });
        $("add-question").addEventListener("click", () => {
            staged.open_questions.push("");
            renderRelations();
            const inputs = $("rel-questions").querySelectorAll("input");
            if (inputs.length) inputs[inputs.length - 1].focus();
        });
        FIELDS.forEach(f => $(f).addEventListener("input", saveDraft));

        // ---------- settings ----------
        let cfg = null;
        let rosterRows = [];
        const FOLDER_KEYS = ["logs", "npcs", "pcs", "locations", "clues"];
        const JSON_HEADERS = { "Content-Type": "application/json" };

        function setMsg(msg, kind) {
            const m = $("s_msg");
            m.style.display = msg ? "block" : "none";
            m.className = kind || "success";
            m.textContent = msg || "";
        }

        async function openSettings() {
            setMsg("");
            try {
                const res = await fetch("/api/settings");
                const data = await res.json();
                cfg = data.settings;
                fillSettings(data.status);
                $("settings-overlay").style.display = "block";
            } catch (err) {
                setStatus("Couldn't load settings: " + err.message, "error");
            }
        }

        function closeSettings() {
            $("settings-overlay").style.display = "none";
            $("s_browser").style.display = "none";
        }

        function showVaultStatus(exists, obsidian) {
            let text;
            if (!exists) text = "\u2716 That folder doesn't exist yet.";
            else if (obsidian) text = "\u2714 Folder found, and Obsidian has opened it as a vault.";
            else text = "\u2714 Folder found, but Obsidian hasn't opened it as a vault yet (in Obsidian: Open another vault \u2192 Open folder as vault).";
            $("s_vault_status").textContent = text;
        }

        async function checkVaultPath() {
            try {
                const res = await fetch("/api/path-status?path=" + encodeURIComponent($("s_vault").value));
                const data = await res.json();
                showVaultStatus(data.exists, data.obsidian);
            } catch (err) { /* leave the old message */ }
        }

        function fillSettings(status) {
            $("s_vault").value = cfg.vault_path;
            FOLDER_KEYS.forEach(k => { $("s_f_" + k).value = cfg.folders[k]; });
            $("s_ollama").value = cfg.ollama_url;
            $("s_timeout").value = cfg.timeout;
            $("s_ctx").value = cfg.num_ctx;
            rosterRows = Object.entries(cfg.roster).map(([character, player]) => ({ character: character, player: player }));
            renderRoster();

            showVaultStatus(status.vault_exists, status.obsidian_vault);

            fillModels(status.models || [], cfg.model);
            $("s_ollama_status").textContent = status.ollama_ok
                ? ("\u2714 Ollama reachable. " + (status.model_installed ? "Model installed." : "Model NOT installed. Run: ollama pull " + cfg.model))
                : ("\u2716 " + (status.ollama_message || "Ollama not reachable."));
        }

        const CUSTOM_MODEL = "__custom__";

        function currentModelValue() {
            const sel = $("s_model_select");
            return sel.value === CUSTOM_MODEL ? $("s_model").value.trim() : sel.value;
        }

        function syncCustomModel() {
            const custom = $("s_model_select").value === CUSTOM_MODEL;
            $("s_model").style.display = custom ? "block" : "none";
            if (custom) $("s_model").focus();
        }

        function fillModels(models, wanted) {
            const sel = $("s_model_select");
            const list = models.filter(m => !/embed/i.test(m)).sort((a, b) => a.localeCompare(b));
            sel.replaceChildren();
            list.forEach(m => sel.appendChild(el("option", { value: m, text: m })));
            const match = list.find(m => m === wanted || m === wanted + ":latest");
            if (wanted && !match) sel.appendChild(el("option", { value: wanted, text: wanted + "  (not installed)" }));
            sel.appendChild(el("option", { value: CUSTOM_MODEL, text: "Other (type a name)..." }));
            sel.value = match || wanted || (list[0] || CUSTOM_MODEL);
            $("s_model").style.display = sel.value === CUSTOM_MODEL ? "block" : "none";
        }

        function renderRoster() {
            const box = $("s_roster");
            box.replaceChildren();
            rosterRows.forEach((row, i) => {
                const c = el("input", { type: "text", placeholder: "Character name" });
                c.value = row.character;
                c.addEventListener("input", () => { row.character = c.value; });
                const p = el("input", { type: "text", placeholder: "Player" });
                p.value = row.player;
                p.addEventListener("input", () => { row.player = p.value; });
                box.appendChild(el("div", { class: "rel-row" }, c, p,
                    delBtn(() => { rosterRows.splice(i, 1); renderRoster(); })));
            });
        }

        function collectSettings() {
            const folders = {};
            FOLDER_KEYS.forEach(k => { folders[k] = $("s_f_" + k).value; });
            const roster = {};
            rosterRows.forEach(r => { if (r.character.trim()) roster[r.character.trim()] = r.player.trim(); });
            return {
                vault_path: $("s_vault").value, folders: folders,
                ollama_url: $("s_ollama").value, model: currentModelValue(),
                timeout: $("s_timeout").value, num_ctx: $("s_ctx").value, roster: roster
            };
        }

        async function saveSettings(createVault) {
            if (!createVault && $("review-panel").style.display === "block") {
                if (!confirm("Saving settings reloads the page, which clears the current review panel (your notes and draft are kept). Continue?")) return;
            }
            setMsg("Saving...", "success");
            try {
                const res = await fetch("/api/settings", {
                    method: "POST", headers: JSON_HEADERS,
                    body: JSON.stringify({ settings: collectSettings(), create_vault: !!createVault })
                });
                const data = await res.json();
                if (res.status === 409 && data.status === "missing") {
                    if (confirm(data.message)) return saveSettings(true);
                    setMsg("Not saved.", "error");
                    return;
                }
                if (!res.ok) throw new Error(data.message || ("HTTP " + res.status));
                try { sessionStorage.setItem("coc_flash", "Settings saved."); } catch (e) {}
                location.reload();
            } catch (err) {
                setMsg("Couldn't save: " + err.message, "error");
            }
        }

        async function browseTo(path) {
            const box = $("s_browser");
            try {
                const res = await fetch("/api/browse?path=" + encodeURIComponent(path || ""));
                const data = await res.json();
                box.replaceChildren();
                box.style.display = "block";
                box.appendChild(el("div", { class: "legend", text: data.path }));
                if (data.parent) {
                    const up = el("div", { class: "dir-item", text: "\u2B06 .. (up one level)" });
                    up.addEventListener("click", () => browseTo(data.parent));
                    box.appendChild(up);
                }
                data.dirs.forEach(d => {
                    const item = el("div", { class: "dir-item", text: "\uD83D\uDCC1 " + d.name + (d.vault ? "   (Obsidian vault)" : "") });
                    item.addEventListener("click", () => browseTo(d.path));
                    box.appendChild(item);
                });
                const use = el("button", { class: "btn-small", text: "Use this folder" });
                use.addEventListener("click", () => { $("s_vault").value = data.path; box.style.display = "none"; checkVaultPath(); });
                box.appendChild(use);
            } catch (err) {
                setMsg("Couldn't browse: " + err.message, "error");
            }
        }

        async function testOllama() {
            $("s_ollama_status").textContent = "Checking...";
            try {
                const res = await fetch("/api/ollama-check", {
                    method: "POST", headers: JSON_HEADERS,
                    body: JSON.stringify({ url: $("s_ollama").value, model: currentModelValue() })
                });
                const data = await res.json();
                fillModels(data.models || [], currentModelValue());
                $("s_ollama_status").textContent = data.ok ? data.message : ("\u2716 " + data.message);
            } catch (err) {
                $("s_ollama_status").textContent = "\u2716 " + err.message;
            }
        }

        async function makeDashboard(overwrite) {
            try {
                const res = await fetch("/api/dashboard", { method: "POST", headers: JSON_HEADERS, body: JSON.stringify({ overwrite: !!overwrite }) });
                const data = await res.json();
                if (data.status === "exists") {
                    if (confirm(data.message + " Replace it? (Anything you edited in it will be lost.)")) return makeDashboard(true);
                    return;
                }
                setMsg(data.message, res.ok ? "success" : "error");
            } catch (err) {
                setMsg("Failed: " + err.message, "error");
            }
        }

        async function refreshNpcs() {
            try {
                const res = await fetch("/api/refresh-npcs", { method: "POST", headers: JSON_HEADERS, body: "{}" });
                const data = await res.json();
                setMsg(data.message, res.ok ? "success" : "error");
            } catch (err) {
                setMsg("Failed: " + err.message, "error");
            }
        }

        async function tidyDates() {
            try {
                const res = await fetch("/api/tidy-log-dates", { method: "POST", headers: JSON_HEADERS, body: "{}" });
                const data = await res.json();
                setMsg(data.message, res.ok ? "success" : "error");
            } catch (err) {
                setMsg("Failed: " + err.message, "error");
            }
        }

        $("open-settings").addEventListener("click", openSettings);
        $("s_close").addEventListener("click", closeSettings);
        $("s_save").addEventListener("click", () => saveSettings(false));
        $("s_browse").addEventListener("click", () => browseTo($("s_vault").value));
        $("s_vault").addEventListener("change", checkVaultPath);
        $("s_test").addEventListener("click", testOllama);
        $("s_model_select").addEventListener("change", syncCustomModel);
        $("s_add_pc").addEventListener("click", () => { rosterRows.push({ character: "", player: "" }); renderRoster(); });
        $("s_dashboard").addEventListener("click", () => makeDashboard(false));
        $("s_tidy").addEventListener("click", tidyDates);
        $("s_refresh_npcs").addEventListener("click", refreshNpcs);

        loadDraft();
        // A bare "Log NN - " left over from an earlier save, or restored by the browser on reload,
        // can be out of date (e.g. after switching vaults). Trust the number the server just worked out.
        (function syncLogNumber() {
            const t = $("log_title"), server = t.dataset.server;
            if (server && /^\s*Log\s*\d+\s*-?\s*$/i.test(t.value) && t.value.trim() !== server.trim()) t.value = server;
        })();
        try {
            const flash = sessionStorage.getItem("coc_flash");
            if (flash) { sessionStorage.removeItem("coc_flash"); setStatus(flash, "success"); }
        } catch (e) {}
    </script>
{% endraw %}
</body>
</html>
"""


# --------------------------------------------------------------------------
# Settings helpers
# --------------------------------------------------------------------------
def json_errors(fn):
    """Turn any unexpected exception into a JSON error so the page can show it."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except Exception as e:
            app.logger.exception("request failed")
            return jsonify({"status": "error", "message": str(e)}), 500
    return wrapper


def settings_status() -> dict:
    st = {
        "vault_exists": vault_ok(),
        "obsidian_vault": os.path.isdir(os.path.join(VAULT_PATH, ".obsidian")),
        "folders": {k: os.path.isdir(ENTITY_FOLDERS.get(e, "")) for k, e in
                    (("npcs", "npc"), ("pcs", "pc"), ("locations", "location"), ("clues", "clue"))},
        "ollama_ok": False, "models": [], "model_installed": False, "ollama_message": "",
    }
    try:
        tags = ollama_request("/api/tags", timeout=5)
        st["models"] = [m.get("name", "") for m in tags.get("models", [])]
        wanted = MODEL_NAME if ":" in MODEL_NAME else MODEL_NAME + ":latest"
        st["ollama_ok"] = True
        st["model_installed"] = wanted in st["models"]
    except ExtractionError as e:
        st["ollama_message"] = str(e)
    return st


def dashboard_content() -> str:
    f = SETTINGS["folders"]
    return f"""---
type: dashboard
---
# Campaign Dashboard

> [!info] Needs the **Dataview** community plugin
> Obsidian Settings -> Community plugins -> Browse -> search "Dataview" -> Install -> Enable.
> This note is rebuilt live from your other notes; you can edit or add queries freely.

## Session Timeline
```dataview
TABLE WITHOUT ID file.link AS Log, in_game_date AS "In-Game Date", real_date AS "Played"
FROM "{f['logs']}"
WHERE type = "log"
SORT file.name ASC
```

## Open Questions
Tick a question's checkbox in its session log once it's answered and it drops off this list.
```dataview
TASK
FROM "{f['logs']}"
WHERE !completed
GROUP BY file.link
```

## Investigators
```dataview
TABLE WITHOUT ID file.link AS Investigator, player AS Player, occupation AS Occupation
FROM "{f['pcs']}"
SORT file.name ASC
```

## NPC Directory
```dataview
TABLE WITHOUT ID file.link AS NPC, occupation AS Occupation, nationality AS Nationality, aliases AS "Also known as", created_from AS "First seen", length(file.inlinks) AS Mentions
FROM "{f['npcs']}"
SORT file.name ASC
```

## Locations
```dataview
TABLE WITHOUT ID file.link AS Location, created_from AS "First visited", length(file.inlinks) AS Mentions
FROM "{f['locations']}"
SORT file.name ASC
```

## Clues & Artifacts
```dataview
TABLE WITHOUT ID file.link AS Clue, status AS Status, first_recorded AS "First recorded"
FROM "{f['clues']}"
SORT status ASC, file.name ASC
```

## Clues We No Longer Have
```dataview
LIST
FROM "{f['clues']}"
WHERE status != "In Possession"
SORT file.name ASC
```
"""


DATE_LINE = re.compile(r"""^(real_date|in_game_date):[ \t]*["'](\d{4}-\d{2}-\d{2})["'][ \t]*$""", re.M)


def tidy_log_dates() -> int:
    """Turn quoted ISO dates in old logs' frontmatter into real dates (only those two keys)."""
    writer, changed = VaultWriter(), 0
    for path in glob.glob(os.path.join(LOGS_DIR, "*.md")):
        text = writer.read_disk(path)
        fm, body = split_frontmatter(text) if text else (None, "")
        if fm is None:
            continue
        new_fm, n = DATE_LINE.subn(r"\1: \2", fm)
        if n:
            writer.write(path, f"---\n{new_fm}\n---\n{body}")
            changed += 1
    writer.commit()
    return changed


# --------------------------------------------------------------------------
# Routes
# --------------------------------------------------------------------------
@app.route("/")
def index():
    next_log_title, last_ingame_date = get_next_log_info()
    pcs = [{"name": n, "player": ROSTER.get(n, ""), "active": n in ROSTER} for n in all_pc_names()]
    vault_error = None
    if not vault_ok():
        vault_error = (f"Vault folder not found: {VAULT_PATH}. Nothing will be saved until this exists "
                       f"(open the \u2699 Settings button to pick the right folder).")
    return render_template_string(
        HTML_TEMPLATE,
        next_log_title=next_log_title,
        last_ingame_date=last_ingame_date,
        today_date=date.today().isoformat(),
        pcs=pcs,
        vault_error=vault_error,
    )


@app.route("/analyze", methods=["POST"])
@json_errors
def analyze():
    data = request.get_json(silent=True) or {}
    raw_notes = (data.get("raw_notes") or "").strip()
    explicit_clues = [c.strip() for c in (data.get("clues") or "").split(",") if c.strip()]
    if not raw_notes:
        return jsonify({"status": "error", "message": "No notes to analyze."}), 400

    warnings = []
    extracted = {"npcs": [], "locations": [], "clues": [], "npc_locations": [], "clue_sources": [], "aliases": []}
    try:
        if not model_installed():
            raise ExtractionError(f"Model '{MODEL_NAME}' isn't installed in Ollama. Run: ollama pull {MODEL_NAME}")
        extracted = extract_with_ollama(raw_notes, explicit_clues)
    except ExtractionError as e:
        warnings.append(str(e))
    if len(raw_notes) > 14000:
        warnings.append("These notes are long; the model may miss things near the end. Double-check the lists.")

    pc_keys = pc_name_keys()
    # The prompt now carries background from earlier sessions; don't let the model lift names out of it.
    dropped = []
    for field, etype in (("npcs", "npc"), ("locations", "location"), ("clues", "clue")):
        kept = [n for n in extracted[field] if appears_in_notes(n, etype, raw_notes)]
        dropped += [n for n in extracted[field] if n not in kept]
        extracted[field] = kept
    if dropped:
        warnings.append("Left out (not in this session's notes): " + ", ".join(dedupe(dropped)) +
                        ". Add any back by hand if they belong.")
    npc_candidates = [n for n in extracted["npcs"] if norm(n) not in pc_keys]
    npcs, ex_npcs = canonicalize(drop_partial_names(npc_candidates), "npc")
    locations, ex_locs = canonicalize(extracted["locations"], "location")
    clues, ex_clues = canonicalize(explicit_clues + extracted["clues"], "clue")

    # Alias rows first: if the model listed both names of one person as separate entries, keep one.
    aliases, redirect = [], {}
    for r in extracted["aliases"]:
        name = match_staged(r["name"], npcs) or match_staged(r["name"], locations) or match_staged(r["name"], clues)
        if name and norm(r["alias"]) != norm(name):
            row = {"name": name, "alias": r["alias"]}
            if row not in aliases:
                aliases.append(row)
                redirect[norm(r["alias"])] = name
    for key in list(redirect):
        npcs = [n for n in npcs if norm(n) != key]
        locations = [n for n in locations if norm(n) != key]
        clues = [n for n in clues if norm(n) != key]
    aliases = [a for a in aliases if a["name"] in npcs + locations + clues]

    def resolve(name):
        return redirect.get(norm(name), name)

    npc_locations, clue_sources = [], []
    for r in extracted["npc_locations"]:
        n, l = match_staged(resolve(r["npc"]), npcs), match_staged(resolve(r["location"]), locations)
        pair = {"npc": n, "location": l}
        if n and l and pair not in npc_locations:
            npc_locations.append(pair)
    for r in extracted["clue_sources"]:
        c = match_staged(resolve(r["clue"]), clues)
        src = resolve(r["source"])
        s = match_staged(src, npcs) or match_staged(src, locations)
        pair = {"clue": c, "source": s}
        if c and s and pair not in clue_sources:
            clue_sources.append(pair)

    summaries = []
    for r in extracted.get("summaries", []):
        name = resolve(r["name"])
        name = match_staged(name, npcs) or match_staged(name, locations)
        text = one_line(r["summary"])
        if name and text and all(x["name"] != name for x in summaries):
            summaries.append({"name": name, "summary": text})
    for r in extracted.get("pc_actions", []):
        name, text = match_pc(r["name"]), one_line(r["summary"])
        if name and text and all(x["name"] != name for x in summaries):
            summaries.append({"name": name, "summary": text})

    relationships, seen_pairs = [], set()
    for r in extracted.get("relationships", []):
        a, b = match_staged(resolve(r["npc"]), npcs), match_staged(resolve(r["other"]), npcs)
        if a and b and a != b and frozenset((a, b)) not in seen_pairs:
            seen_pairs.add(frozenset((a, b)))
            relationships.append({"npc": a, "other": b, "description": one_line(r.get("description"))})

    open_questions = dedupe([one_line(q) for q in extracted.get("open_questions", [])])[:8]

    # NPC profile fields: what the vault already has wins; the model only fills the gaps.
    suggested = {}
    for r in extracted.get("npc_details", []):
        name = match_staged(resolve(r["name"]), npcs)
        if name and name not in suggested:
            suggested[name] = r
    npc_details = []
    for name in npcs:
        try:
            with open(os.path.join(NPCS_DIR, name + ".md"), encoding="utf-8") as f:
                fm, _ = split_frontmatter(f.read().replace("\r\n", "\n"))
        except OSError:
            fm = None
        row = {"name": name}
        for key, _ in NPC_FIELDS:
            row[key] = get_fm_scalar(fm or "", key) or suggested.get(name, {}).get(key, "")
        if any(row[key] for key, _ in NPC_FIELDS):
            npc_details.append(row)

    return jsonify({
        "npcs": sorted(npcs, key=str.lower),
        "locations": sorted(locations, key=str.lower),
        "clues": sorted(clues, key=str.lower),
        "existing": {"npcs": ex_npcs, "locations": ex_locs, "clues": ex_clues},
        "npc_locations": npc_locations,
        "clue_sources": clue_sources,
        "aliases": aliases,
        "summaries": summaries,
        "relationships": relationships,
        "open_questions": open_questions,
        "npc_details": npc_details,
        "npc_fields": [{"key": k, "label": l} for k, l in NPC_FIELDS],
        "ingame_date": parse_ingame_date(raw_notes),
        "warnings": warnings,
    })


@app.route("/save", methods=["POST"])
def save():
    try:
        return _save(request.get_json(silent=True) or {})
    except Exception as e:  # the VaultWriter has already rolled back any partial writes
        app.logger.exception("save failed")
        return jsonify({"status": "error", "message": f"Save failed and was rolled back: {e}"}), 500


def _save(data: dict):
    if not vault_ok():
        return jsonify({"status": "error", "message": f"Vault folder not found: {VAULT_PATH}"}), 500

    log_title = sanitize_filename(data.get("log_title", ""))
    real_date_val = str(data.get("real_date", "")).strip()
    ingame_date_val = str(data.get("ingame_date", "")).strip()
    sanity_notes = str(data.get("sanity_notes", "")).strip()
    raw_notes = str(data.get("raw_notes", "")).strip()
    overwrite = bool(data.get("overwrite"))

    if not log_title or not raw_notes:
        return jsonify({"status": "error", "message": "Log title and notes are required."}), 400
    if re.fullmatch(r"Log\s*\d+\s*-?", log_title, re.IGNORECASE):
        return jsonify({"status": "error", "message": "Add a short title after the log number (e.g. 'Log 03 - The Larkin Expedition')."}), 400

    writer = VaultWriter()
    log_file = os.path.join(LOGS_DIR, f"{log_title}.md")
    old_log = writer.read(log_file)
    if old_log is not None and not overwrite:
        return jsonify({"status": "exists", "message": f"'{log_title}' already exists in your vault."}), 409
    if old_log is not None:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        writer.write(os.path.join(BACKUP_DIR, f"{log_title} {stamp}.md"), old_log)

    # ---- Build the entity plan -------------------------------------------------
    ents = {}      # (type, norm(name)) -> entity dict
    taken = {}     # norm(filename) -> type, so two entity types can't share a filename

    def add_entity(raw, etype):
        name = re.sub(r"\s+", " ", str(raw)).strip()
        if not sanitize_filename(name):
            return None
        name = find_existing(name, etype, fuzzy=False) or name
        key = (etype, norm(name))
        if key in ents:
            return ents[key]
        filename = sanitize_filename(name)
        clash = taken.get(norm(filename)) not in (None, etype) or other_type_note_exists(filename, etype)
        if clash:
            filename = f"{filename} ({etype.capitalize()})"
        taken[norm(filename)] = etype
        folder = ENTITY_FOLDERS[etype]
        if etype == "pc":
            explicit, auto = pc_aliases(name), []
        else:
            explicit, auto = read_aliases_from_disk(folder, filename), auto_aliases(name, etype)
        ents[key] = {"type": etype, "name": name, "filename": filename, "explicit": list(explicit),
                     "auto": list(auto), "assoc": [], "source": "",
                     "summary": "", "relations": [], "details": {}}
        return ents[key]

    for etype, field in (("pc", "pcs"), ("npc", "npcs"), ("location", "locations"), ("clue", "clues")):
        for raw in data.get(field, []):
            add_entity(raw, etype)

    def names_of(etype):
        return [e["name"] for e in ents.values() if e["type"] == etype]

    def find_ent(name, *types):
        for t in types:
            m = match_staged(name, names_of(t))
            if m:
                return ents[(t, norm(m))]
        return None

    for conn in data.get("npc_locations", []):
        npc, loc = find_ent(str(conn.get("npc", "")), "npc"), find_ent(str(conn.get("location", "")), "location")
        if npc and loc:
            for target, other in ((npc, loc), (loc, npc)):
                link = wikilink(other["filename"], other["name"])
                if link not in target["assoc"]:
                    target["assoc"].append(link)

    for conn in data.get("clue_sources", []):
        clue = find_ent(str(conn.get("clue", "")), "clue")
        raw_source = str(conn.get("source", "")).strip()
        if clue and raw_source:
            src = find_ent(raw_source, "npc", "location")
            clue["source"] = wikilink(src["filename"], src["name"]) if src else raw_source

    for row in data.get("summaries", []):
        ent = find_ent(str(row.get("name", "")), "pc", "npc", "location")
        if ent:
            ent["summary"] = one_line(row.get("summary"))

    for row in data.get("relationships", []):
        a, b = find_ent(str(row.get("npc", "")), "npc"), find_ent(str(row.get("other", "")), "npc")
        if not a or not b or a is b:
            continue
        desc = one_line(row.get("description"))
        for target, other in ((a, b), (b, a)):
            line = f"- {wikilink(other['filename'], other['name'])}" + (f": {desc}" if desc else "")
            if line not in target["relations"]:
                target["relations"].append(line)

    open_questions = dedupe([one_line(q) for q in data.get("open_questions", []) if isinstance(q, str)])

    for row in data.get("npc_details", []):
        ent = find_ent(str(row.get("name", "")), "npc")
        if ent:
            ent["details"] = {key: one_line(row.get(key))[:80] for key, _ in NPC_FIELDS}

    for row in data.get("aliases", []):
        ent = find_ent(str(row.get("name", "")), "npc", "location", "clue", "pc")
        alias = re.sub(r"\s+", " ", str(row.get("alias", ""))).strip()
        if not ent or not alias or norm(alias) == norm(ent["name"]):
            continue
        if any(norm(alias) == norm(o["name"]) for o in ents.values() if o is not ent):
            continue  # that's another note's name; don't steal it
        ent["explicit"].append(alias)
        ent["auto"] += auto_aliases(alias, ent["type"])

    # ---- Stage every write ------------------------------------------------------
    created = updated = 0
    images = image_index()
    for ent in ents.values():
        if upsert_entity(writer, ent, log_title, images) == "created":
            created += 1
        else:
            updated += 1

    link_targets = [
        (e["filename"], dedupe([e["name"]] + e["explicit"] + e["auto"], key=link_key))
        for e in ents.values()
    ]
    linked_text = link_first_occurrences(raw_notes, link_targets)

    def links_for(etype):
        items = [wikilink(e["filename"], e["name"]) for e in ents.values() if e["type"] == etype]
        return ", ".join(items) or "None"

    questions_block = ""
    if open_questions:
        questions_block = "\n## Open Questions\n" + "\n".join(f"- [ ] {q}" for q in open_questions) + "\n"

    sanity_block = ""
    if sanity_notes:
        sanity_block = "\n> [!danger] Sanity & Trauma\n> " + sanity_notes.replace("\n", "\n> ") + "\n"

    fm_lines = ["type: log"]
    lm = re.search(r"Log\s*0*(\d+)", log_title, re.IGNORECASE)
    if lm:
        fm_lines.append(f"log_number: {int(lm.group(1))}")
    if real_date_val:
        fm_lines.append(f"real_date: {yaml_date(real_date_val)}")
    if ingame_date_val:
        fm_lines.append(f"in_game_date: {yaml_date(ingame_date_val)}")
    frontmatter = "\n".join(fm_lines)

    log_content = f"""---
{frontmatter}
---
# {log_title}
{sanity_block}
## Summary & Notes
{linked_text}
{questions_block}
## Tracked Entities
- **Active Investigators:** {links_for("pc")}
- **NPCs Encountered:** {links_for("npc")}
- **Locations Visited:** {links_for("location")}
- **Clues & Artifacts:** {links_for("clue")}
"""
    writer.write(log_file, log_content)
    writer.commit()  # all-or-nothing

    m = re.search(r"Log\s*0*(\d+)", log_title, re.IGNORECASE)
    next_log_title = f"Log {int(m.group(1)) + 1:02d} - " if m else ""
    return jsonify({"status": "ok", "next_log_title": next_log_title, "created": created, "updated": updated})


@app.route("/api/settings", methods=["GET"])
@json_errors
def get_settings():
    return jsonify({"settings": SETTINGS, "status": settings_status()})


@app.route("/api/settings", methods=["POST"])
@json_errors
def post_settings():
    body = request.get_json(silent=True) or {}
    try:
        new = validate_settings(body.get("settings") or {}, create_vault=bool(body.get("create_vault")))
    except MissingVault as e:
        return jsonify({"status": "missing", "message": str(e)}), 409
    except SettingsError as e:
        return jsonify({"status": "error", "message": str(e)}), 400
    try:
        write_settings_file(new)
    except OSError as e:
        return jsonify({"status": "error", "message": f"Settings were NOT saved. {e}"}), 500
    apply_settings(new)
    return jsonify({"status": "ok", "settings": SETTINGS, "info": settings_status()})


@app.route("/api/ollama-check", methods=["POST"])
@json_errors
def ollama_check():
    body = request.get_json(silent=True) or {}
    url = str(body.get("url") or OLLAMA_BASE).strip().rstrip("/")
    model = str(body.get("model") or MODEL_NAME).strip()
    try:
        tags = ollama_request("/api/tags", timeout=5, base=url)
    except ExtractionError as e:
        return jsonify({"ok": False, "message": str(e), "models": []})
    models = [m.get("name", "") for m in tags.get("models", [])]
    installed = (model if ":" in model else model + ":latest") in models
    msg = "\u2714 Ollama reachable. " + ("Model installed." if installed else f"Model NOT installed. Run: ollama pull {model}")
    return jsonify({"ok": True, "message": msg, "models": models, "model_installed": installed})


@app.route("/api/browse")
@json_errors
def browse():
    """Lists sub-folders so you can pick the vault without typing a path.
    Safe because the app only listens on this computer (127.0.0.1)."""
    raw = request.args.get("path") or ""
    path = os.path.abspath(os.path.expanduser(raw)) if raw else os.path.expanduser("~")
    while not os.path.isdir(path):
        parent = os.path.dirname(path)
        if parent == path:
            break
        path = parent
    dirs = []
    try:
        for name in sorted(os.listdir(path), key=str.lower):
            full = os.path.join(path, name)
            if not name.startswith(".") and os.path.isdir(full):
                dirs.append({"name": name, "path": full, "vault": os.path.isdir(os.path.join(full, ".obsidian"))})
    except OSError:
        pass
    parent = os.path.dirname(path)
    return jsonify({"path": path, "parent": parent if parent != path else None, "dirs": dirs})


@app.route("/api/path-status")
@json_errors
def path_status():
    raw = (request.args.get("path") or "").strip()
    if not raw:
        return jsonify({"exists": False, "obsidian": False})
    path = os.path.abspath(os.path.expanduser(raw))
    return jsonify({"exists": os.path.isdir(path), "obsidian": os.path.isdir(os.path.join(path, ".obsidian"))})


@app.route("/api/dashboard", methods=["POST"])
@json_errors
def make_dashboard():
    if not vault_ok():
        return jsonify({"status": "error", "message": f"Vault folder not found: {VAULT_PATH}"}), 500
    overwrite = bool((request.get_json(silent=True) or {}).get("overwrite"))
    path = os.path.join(VAULT_PATH, "00 Dashboard.md")
    if os.path.exists(path) and not overwrite:
        return jsonify({"status": "exists", "message": "'00 Dashboard.md' already exists in your vault."}), 409
    writer = VaultWriter()
    writer.write(path, dashboard_content())
    writer.commit()
    return jsonify({"status": "ok", "message": "Created '00 Dashboard.md' in your vault. Install and enable the Dataview plugin in Obsidian, then open it."})


def refresh_npc_pages() -> int:
    """Rebuild every NPC and PC info box (picks up new pictures and hand-edited properties)."""
    writer, changed, images = VaultWriter(), 0, image_index()
    for kind, folder in (("npc", NPCS_DIR), ("pc", PCS_DIR)):
        for note in list_notes(folder):
            path = os.path.join(folder, note + ".md")
            content = writer.read(path)
            new = refresh_infobox(content, note, images, kind)
            if new != content:
                writer.write(path, new)
                changed += 1
    writer.commit()
    return changed


@app.route("/api/refresh-npcs", methods=["POST"])
@json_errors
def refresh_npcs_route():
    if not vault_ok():
        return jsonify({"status": "error", "message": f"Vault folder not found: {VAULT_PATH}"}), 500
    n = refresh_npc_pages()
    msg = f"Updated the info box on {n} NPC/PC page(s)." if n else "All NPC and PC pages are already up to date."
    return jsonify({"status": "ok", "message": msg})


@app.route("/api/tidy-log-dates", methods=["POST"])
@json_errors
def tidy_dates_route():
    if not vault_ok():
        return jsonify({"status": "error", "message": f"Vault folder not found: {VAULT_PATH}"}), 500
    n = tidy_log_dates()
    msg = f"Converted dates in {n} log(s)." if n else "Nothing to convert; your logs already use plain dates."
    return jsonify({"status": "ok", "message": msg})


if __name__ == "__main__":
    print(f"Vault:  {VAULT_PATH}  ({'found' if vault_ok() else 'NOT FOUND - open Settings in the web page to fix it'})")
    try:
        print(f"Model:  {MODEL_NAME}  ({'installed' if model_installed() else 'NOT installed - run: ollama pull ' + MODEL_NAME})")
    except ExtractionError as e:
        print(f"Ollama: {e}")
    print("Serving Log Ingest UI on http://localhost:5000 ...")
    app.run(port=5000, debug=False)
