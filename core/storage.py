#!/usr/bin/env python3
# -*- coding: UTF-8 -*-
# Created by yu.qi on 2021/03/17.
# Mail:qiyu.one@gmail.com
import os
import threading

from . import common


def get_media_dir() -> str:
    from aqt import mw
    return mw.col.media.dir()


def save_tts_file(file_path: str, content: bytes) -> str:
    if not content:
        raise ValueError(f"Empty TTS content for {file_path}")
    common.get_logger().debug(f"save file, path: {file_path} ({len(content)} bytes)")
    tmp_path = f"{file_path}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        with open(tmp_path, "wb") as f:
            f.write(content)
        os.replace(tmp_path, file_path)
    except Exception:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass
        raise
    return file_path


def has_file(file_path: str) -> bool:
    try:
        return os.path.isfile(file_path) and os.path.getsize(file_path) > 0
    except OSError:
        return False


def get_file_path(target_id: str, media_dir: str = None) -> str:
    destination_folder = media_dir if media_dir is not None else get_media_dir()
    return os.path.join(destination_folder, f"moji_{target_id}.mp3")
