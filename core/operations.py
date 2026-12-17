#!/usr/bin/env python3
# -*- coding: UTF-8 -*-
# Created by yu.qi on 2023/01/20.
# Mail:qiyu.one@gmail.com
from typing import Optional, Set

from . import storage
from .mojidict_server import MojiServer, MojiWord, WordEnrichment


def fetch_update_enrichment(
    moji_server: MojiServer,
    word: MojiWord,
    update_keys: Set[str],
    media_dir: str,
) -> WordEnrichment:
    """
    Fetch external update data (user note / TTS audio) in a background thread.
    Does NOT touch mw.col.
    """
    return moji_server.enrich_word(
        word,
        media_dir=media_dir,
        fetch_tts="sound" in update_keys,
        force_tts="sound" in update_keys,
        fetch_note="note" in update_keys,
    )


def apply_note_update(
    collection,
    note,
    word: MojiWord,
    update_keys: Set[str],
    enrichment: Optional[WordEnrichment] = None,
):
    """
    Apply fetched word updates to an Anki Note. MUST run on the main Qt thread.
    """
    changed = False
    for key in update_keys:
        if key not in note:
            continue
        if key == "note":
            user_note = enrichment.user_note if enrichment else ""
            # 避免清空用户手动填入的内容
            if user_note and note[key] != user_note:
                note[key] = user_note
                changed = True
        elif key == "sound":
            if enrichment is None or enrichment.has_sound:
                new_sound = f"[sound:moji_{word.target_id}.mp3]"
                if note[key] != new_sound:
                    note[key] = new_sound
                    changed = True
        else:
            value = getattr(word, key, "")
            # 避免清空用户手动填入的内容，比如有些单词没有翻译
            if value and note[key] != value:
                note[key] = value
                changed = True

    if changed:
        return collection.update_note(note)
    return None


def update_note(moji_server: MojiServer, note, word: MojiWord, update_keys: Set[str]):
    """Backward-compatible helper (runs network + DB update)."""
    from aqt import mw

    media_dir = storage.get_media_dir()
    enrichment = fetch_update_enrichment(moji_server, word, update_keys, media_dir)
    return apply_note_update(mw.col, note, word, update_keys, enrichment)
