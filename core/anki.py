import json
import os
import shutil
import threading
from typing import Dict, List, Optional

from . import common, styles

_MEDIA_FILES_ICONFONT = "_iconfont.7a6f8a1.ttf"
_config_lock = threading.Lock()

ALL_FIELDS = [
    "title",
    "note",
    "target_id",
    "target_type",
    "spell",
    "accent",
    "pron",
    "excerpt",
    "sound",
    "link",
    "part_of_speech",
    "trans",
    "examples",
]

OLD_TEMPLATE_NAME = "AnkiToMoji v2.0.0"
TEMPLATE_NAME = "MojiToAnki 3"


def check_duplicate(deck_name, target_id):
    from aqt import mw

    note_dupes = mw.col.find_notes(f'deck:"{deck_name}" and target_id:"{target_id}"')
    return [mw.col.get_note(note_id) for note_id in note_dupes]


def get_or_create_deck_id(deck_name: str, collection) -> int:
    """Return deck ID for deck_name, creating it if needed (Anki 23.10+ / 26.11 safe)."""
    if hasattr(collection.decks, "id_for_name"):
        did = collection.decks.id_for_name(deck_name)
        if did is not None:
            return did
        if hasattr(collection.decks, "add_normal_deck_with_name"):
            res = collection.decks.add_normal_deck_with_name(deck_name)
            return res.id if hasattr(res, "id") else int(res)
    return collection.decks.id(deck_name)


def load_existing_notes_map(collection, deck_name: str) -> Dict[str, List[int]]:
    """
    Preload all target_id -> [note_id, ...] in deck_name in a single pass on the main thread.
    Eliminates per-word SQLite queries during sync.
    """
    nids = list(collection.find_notes(f'deck:"{deck_name}"'))
    if not nids:
        return {}

    mid_to_tid_ord: Dict[int, int] = {}
    for model in collection.models.all():
        mid = model.get("id")
        if mid is None:
            continue
        for idx, fld in enumerate(model.get("flds") or []):
            if fld.get("name") == "target_id":
                mid_to_tid_ord[int(mid)] = idx
                break

    mapping: Dict[str, List[int]] = {}
    try:
        chunk_size = 500
        for i in range(0, len(nids), chunk_size):
            chunk = nids[i : i + chunk_size]
            placeholders = ",".join("?" for _ in chunk)
            rows = collection.db.all(
                f"SELECT id, mid, flds FROM notes WHERE id IN ({placeholders})",
                *chunk,
            )
            for nid, mid, flds in rows:
                tid_ord = mid_to_tid_ord.get(int(mid))
                if tid_ord is None:
                    continue
                parts = flds.split("\x1f")
                if tid_ord < len(parts):
                    tid = parts[tid_ord].strip()
                    if tid:
                        mapping.setdefault(tid, []).append(int(nid))
    except Exception as e:
        common.get_logger().warning(
            f"Fast preload via SQL failed ({e}), falling back to get_note"
        )
        mapping.clear()
        for nid in nids:
            try:
                note = collection.get_note(nid)
                if "target_id" in note:
                    tid = note["target_id"].strip()
                    if tid:
                        mapping.setdefault(tid, []).append(int(nid))
            except Exception:
                continue

    return mapping


def add_word_note(
    collection,
    model,
    deck_id: int,
    word,
    user_note: str = "",
    has_sound: bool = True,
) -> int:
    """Create and add a new Anki note for a MojiWord. MUST run on the main thread."""
    if hasattr(collection, "new_note"):
        note = collection.new_note(model)
    else:
        from anki import notes

        note = notes.Note(collection, model)

    field_values = {
        "target_id": word.target_id,
        "target_type": str(word.target_type),
        "sound": f"[sound:moji_{word.target_id}.mp3]" if has_sound else "",
        "link": word.link,
        "spell": word.spell,
        "pron": word.pron,
        "excerpt": word.excerpt,
        "accent": word.accent,
        "title": word.title,
        "note": user_note or "",
        "part_of_speech": word.part_of_speech,
        "trans": word.trans,
        "examples": word.examples,
    }
    for field_name, val in field_values.items():
        if field_name in note:
            note[field_name] = val or ""

    if hasattr(collection, "add_note"):
        collection.add_note(note, deck_id)
    else:
        collection.addNote(note)
    return note.id


def prepare_model(model_name, deck_name, collection):
    """
    Returns a model for our future notes.
    Creates a deck to keep them.
    """
    if is_model_exist(model_name, collection, ALL_FIELDS):
        model = collection.models.by_name(model_name)
    else:
        model = create_new_model(model_name, collection)
    deck_id = get_or_create_deck_id(deck_name, collection)
    model["did"] = deck_id

    collection.models.set_current(model)
    collection.models.save(model)
    return model


def is_model_exist(model_name, collection, fields):
    all_names = [x.name for x in collection.models.all_names_and_ids()]
    return model_name in all_names


def _add_field(collection, model, field):
    if hasattr(collection.models, "add_field"):
        collection.models.add_field(model, field)
    else:
        collection.models.addField(model, field)


def _add_template(collection, model, template):
    if hasattr(collection.models, "add_template"):
        collection.models.add_template(model, template)
    else:
        collection.models.addTemplate(model, template)


def update_model_fields(model, collection, force=False) -> bool:
    names = [fld["name"] for fld in model["flds"]]

    changed = False
    for field_name in ALL_FIELDS:
        if field_name not in names:
            if not force:
                return True
            field = collection.models.new_field(field_name)
            _add_field(collection, model, field)
            changed = True
            common.get_logger().info(f"add field to noteType, field_name: {field_name}")

    if changed:
        collection.models.save(model)
    return False


def update_template(model, collection, force=False) -> bool:
    target = None
    if len(model["tmpls"]) == 1:
        target = model["tmpls"][0]
    else:
        for tmpl in model["tmpls"]:
            if tmpl["name"] == OLD_TEMPLATE_NAME:
                target = tmpl

    if target is not None and target["name"] != TEMPLATE_NAME:
        if not force:
            return True

        _prepare_media_files(_MEDIA_FILES_ICONFONT)
        target["name"] = TEMPLATE_NAME
        target["qfmt"] = styles.front_spell
        target["afmt"] = styles.detail
        model["css"] = styles.model_css_class

        collection.models.save(model)
        common.get_logger().info(f"update template, template_name: {TEMPLATE_NAME}")

    return False


def create_new_model(model_name, collection):
    _prepare_media_files(_MEDIA_FILES_ICONFONT)

    model = collection.models.new(model_name)
    model["css"] = styles.model_css_class
    for field_name in ALL_FIELDS:
        _add_field(collection, model, collection.models.new_field(field_name))

    template1 = collection.models.new_template(TEMPLATE_NAME)
    template1["qfmt"] = styles.front_spell
    template1["afmt"] = styles.detail
    _add_template(collection, model, template1)

    return model


def _prepare_media_files(file):
    from aqt import mw

    target_path = os.path.join(mw.col.media.dir(), file)
    if not os.path.lexists(target_path):
        source_path = os.path.join(get_addon_dir(), "assets", file)
        if os.path.exists(source_path):
            shutil.copyfile(source_path, target_path)
            common.get_logger().info(f"copy file: {file}")


def get_config() -> dict:
    config_file = os.path.join(get_addon_dir(), "config.json")
    with _config_lock:
        if not os.path.exists(config_file):
            return {}
        for enc in ("utf-8", "utf-8-sig", "gbk"):
            try:
                with open(config_file, "r", encoding=enc) as f:
                    config = json.load(f)
                return config if isinstance(config, dict) else {}
            except UnicodeDecodeError:
                continue
            except (IOError, ValueError) as e:
                common.get_logger().warning(f"read config.json failed: {e}")
                return {}
        return {}


def update_config(config: dict) -> None:
    config_file = os.path.join(get_addon_dir(), "config.json")
    with _config_lock:
        origin = {}
        if os.path.exists(config_file):
            for enc in ("utf-8", "utf-8-sig", "gbk"):
                try:
                    with open(config_file, "r", encoding=enc) as f:
                        loaded = json.load(f)
                    if isinstance(loaded, dict):
                        origin = loaded
                    break
                except UnicodeDecodeError:
                    continue
                except (IOError, ValueError):
                    break
        origin.update(config)
        tmp_file = f"{config_file}.{os.getpid()}.{threading.get_ident()}.tmp"
        try:
            with open(tmp_file, "w", encoding="utf-8") as f:
                json.dump(origin, f, ensure_ascii=False, sort_keys=True, indent=2)
            os.replace(tmp_file, config_file)
        except Exception:
            try:
                if os.path.exists(tmp_file):
                    os.remove(tmp_file)
            except OSError:
                pass
            raise


def get_addon_dir() -> str:
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
