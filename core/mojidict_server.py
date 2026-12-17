#!/usr/bin/env python3
# -*- coding: UTF-8 -*-
# Created by yu.qi on 2021/03/16.
# Mail:qiyu.one@gmail.com
from __future__ import annotations

import datetime
import json
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from typing import Callable, Dict, Iterable, List, Optional, Tuple, Union

import requests
from requests.adapters import HTTPAdapter

from . import common, storage, utils
from .utils import MojiAuthError, MojiInterruptedError, MojiTransientError

URL_COLLECTION = "https://api.mojidict.com/parse/functions/folder-fetchContentWithRelatives"
URL_WORD_DETAIL = "https://api.mojidict.com/parse/functions/nlt-fetchManyLatestWords"
URL_EXAMPLE = "https://api.mojidict.com/parse/functions/nlt-fetchExample"
URL_SENTENCES = "https://api.mojidict.com/parse/functions/nlt-fetchManySentences"
URL_TTS = "https://api.mojidict.com/parse/functions/tts-fetch"
URL_LOGIN = "https://api.mojidict.com/parse/login"
URL_USER_NOTE = "https://api.mojidict.com/parse/functions/getNote"

CLIENT_VERSION = "js3.4.1"
APPLICATION_ID = "E62VyFVLMiW7kvbtVq3p"
INSTALLATION_ID = "5a06ea1a-8ce4-4943-9c59-dcac449812a9"
HEADERS = {
    "user-agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/128.0.0.0 Safari/537.36"
    )
}

PAGE_SIZE = 50
BATCH_CHUNK_SIZE = 50
DEFAULT_TIMEOUT = (10, 30)
DEFAULT_MAX_WORKERS = 6
SESSION_TTL_HOURS = 12


@dataclass
class MojiWord:
    title: str
    target_id: str
    target_type: int
    excerpt: str
    spell: str
    accent: str
    pron: str
    part_of_speech: str
    trans: str
    examples: str
    parent: Optional[MojiFolder]

    @property
    def link(self) -> str:
        if self.target_type == 102:
            return "https://www.mojidict.com/details/" + self.target_id
        elif self.target_type == 103:
            return "https://www.mojidict.com/example/" + self.target_id
        elif self.target_type == 120:
            return "https://www.mojidict.com/sentence/" + self.target_id
        else:
            return ""


@dataclass
class MojiFolder:
    title: str
    target_id: str
    target_type: int
    parent: Optional[MojiFolder]

    @property
    def link(self) -> str:
        return "https://www.mojidict.com/collection/" + self.target_id


@dataclass
class WordEnrichment:
    word: MojiWord
    user_note: str = ""
    has_sound: bool = False
    tts_error: Optional[str] = None
    note_error: Optional[str] = None


class MojiCollectionItem:
    def __init__(
        self,
        title: str,
        target_id: str,
        target_type: int,
        skipped: bool = False,
    ):
        """
        :param title: Display title
        :param target_id: MOJi object ID
        :param target_type: 102=word, 103=example, 120=sentence, 1000=folder
        :param skipped: True if already exists and no update is needed
        """
        self.title = title
        self.target_id = target_id
        self.target_type = target_type
        self.skipped = skipped
        self.invalid: bool = False
        self.error: Optional[str] = None
        self.result_value: Optional[Union[MojiWord, MojiFolder]] = None


class MojiServer:
    def __init__(self, max_workers: int = DEFAULT_MAX_WORKERS):
        self.session_token: Optional[str] = None
        self.session_token_datetime: Optional[datetime.datetime] = None
        self._username: Optional[str] = None
        self._password: Optional[str] = None
        self._auth_lock = threading.Lock()
        self._local = threading.local()
        self.max_workers = max(1, min(12, max_workers))
        self.should_retry: Optional[Callable[[], bool]] = None
        self.is_interrupted: Optional[Callable[[], bool]] = None

    def _get_session(self) -> requests.Session:
        sess = getattr(self._local, "session", None)
        if sess is None:
            sess = requests.Session()
            sess.headers.update(HEADERS)
            adapter = HTTPAdapter(pool_connections=16, pool_maxsize=16)
            sess.mount("https://", adapter)
            sess.mount("http://", adapter)
            self._local.session = sess
        return sess

    def _check_interrupted(self) -> None:
        if self.is_interrupted and self.is_interrupted():
            raise MojiInterruptedError("Sync interrupted by user")

    def restore_session(
        self,
        session_token: Optional[str],
        session_token_ts: Optional[float],
        username: Optional[str] = None,
        password: Optional[str] = None,
    ) -> None:
        with self._auth_lock:
            self._username = username
            self._password = password
            if session_token and session_token_ts:
                try:
                    dt = datetime.datetime.fromtimestamp(float(session_token_ts))
                    if datetime.datetime.now() - dt < datetime.timedelta(hours=SESSION_TTL_HOURS):
                        self.session_token = session_token
                        self.session_token_datetime = dt
                except (ValueError, TypeError, OSError):
                    pass

    def export_session(self) -> Dict[str, object]:
        with self._auth_lock:
            ts = self.session_token_datetime.timestamp() if self.session_token_datetime else None
            return {
                "session_token": self.session_token or "",
                "session_token_ts": ts or 0,
            }

    def set_credentials(self, username: str, password: str) -> None:
        with self._auth_lock:
            self._username = username
            self._password = password

    def invalidate_session(self) -> None:
        with self._auth_lock:
            self.session_token = None
            self.session_token_datetime = None

    def _try_relogin(self, failed_token: Optional[str]) -> bool:
        with self._auth_lock:
            # Another thread may have already refreshed the token.
            if self.session_token and self.session_token != failed_token:
                return True
            if not self._username or not self._password:
                return False
            username = self._username
            password = self._password
        try:
            common.get_logger().info("Session token expired, attempting automatic re-login")
            self.login(username, password)
            return True
        except Exception as e:
            common.get_logger().warning(f"Automatic re-login failed: {e}")
            return False

    def _post_parse(
        self,
        url: str,
        payload: dict,
        require_auth: bool = True,
        allow_relogin: bool = True,
    ) -> dict:
        self._check_interrupted()
        used_token = self.session_token
        body = {
            "_ApplicationId": APPLICATION_ID,
            "_InstallationId": INSTALLATION_ID,
            "_ClientVersion": CLIENT_VERSION,
            **payload,
        }
        if require_auth:
            if not used_token:
                raise MojiAuthError("未登录或登录状态已失效，请重新登录")
            body["_SessionToken"] = used_token

        sess = self._get_session()
        resp = sess.post(url, json=body, timeout=DEFAULT_TIMEOUT)

        # Parse JSON if possible for better diagnostics
        data = None
        try:
            data = resp.json()
        except ValueError:
            data = None

        if resp.status_code == 429 or resp.status_code >= 500:
            raise MojiTransientError(f"MOJi服务器暂时不可用 (HTTP {resp.status_code})")

        if resp.status_code != 200:
            parse_code = data.get("code") if isinstance(data, dict) else None
            parse_err = data.get("error") if isinstance(data, dict) else resp.text[:200]
            if parse_code == 209 and require_auth and allow_relogin:
                if self._try_relogin(used_token):
                    return self._post_parse(url, payload, require_auth=require_auth, allow_relogin=False)
                self.invalidate_session()
                raise MojiAuthError("登录状态已过期，请重新登录")
            if parse_code in (101, 200, 201, 209):
                raise MojiAuthError(f"认证失败 ({parse_code}): {parse_err}")
            raise MojiTransientError(f"请求失败 (HTTP {resp.status_code}): {parse_err}")

        if not isinstance(data, dict):
            raise MojiTransientError("MOJi返回了非JSON响应")

        # Check application-level auth errors embedded in 200 response
        result_code = utils.get(data, "result.code")
        if result_code in (401, 209) and require_auth and allow_relogin:
            if self._try_relogin(used_token):
                return self._post_parse(url, payload, require_auth=require_auth, allow_relogin=False)
            self.invalidate_session()
            raise MojiAuthError("登录状态已过期，请重新登录")

        return data

    @utils.retry(times=3, interval=0.6, check_should_retry=True)
    def fetch_from_server(
        self, dir_id: str, page_index: int, count: int = PAGE_SIZE
    ) -> Tuple[int, List[dict]]:
        data = self._post_parse(
            URL_COLLECTION,
            {
                "fid": dir_id,
                "pageIndex": page_index,
                "count": count,
                "sortType": 0,
            },
        )
        rows = utils.get(data, "result.result")
        total_page = utils.get(data, "result.totalPage", 0) or 0
        if not isinstance(rows, list):
            return int(total_page), []
        return int(total_page), rows

    def list_folders(self, dir_id: str = "") -> List[MojiFolder]:
        """Quickly fetch subfolders in the given directory (folders are listed first)."""
        folders: List[MojiFolder] = []
        seen_ids = set()
        page_index = 1
        while page_index <= 10:
            self._check_interrupted()
            total_page, rows = self.fetch_from_server(dir_id, page_index, count=PAGE_SIZE)
            if not rows:
                break
            found_folder_on_page = False
            for row in rows:
                if not isinstance(row, dict):
                    continue
                if row.get("targetType") == 1000 and row.get("target") is not None:
                    tid = row.get("targetId")
                    if tid and tid not in seen_ids:
                        seen_ids.add(tid)
                        folders.append(
                            MojiFolder(
                                title=row.get("title") or tid,
                                target_id=tid,
                                target_type=1000,
                                parent=None,
                            )
                        )
                        found_folder_on_page = True
            # MOJi lists folders before words; stop once a page has no folders.
            if not found_folder_on_page:
                break
            page_index += 1
            if total_page > 0 and page_index > total_page:
                break
        return folders

    def parse_rows(self, rows: List[MojiCollectionItem], parent_moji_folder=None) -> None:
        self._check_interrupted()
        word_ids: List[str] = []
        sentence_ids: List[str] = []
        example_ids: List[str] = []

        for row in rows:
            if row.skipped or row.invalid:
                continue
            if row.target_type == 102:
                word_ids.append(row.target_id)
            elif row.target_type == 120:
                sentence_ids.append(row.target_id)
            elif row.target_type == 103:
                example_ids.append(row.target_id)

        # Deduplicate while preserving order
        word_ids = list(dict.fromkeys(word_ids))
        sentence_ids = list(dict.fromkeys(sentence_ids))
        example_ids = list(dict.fromkeys(example_ids))

        # Fetch word details, sentences, and individual examples concurrently
        word_details: Dict[str, dict] = {}
        sentences: Dict[str, dict] = {}
        examples_map: Dict[str, Optional[dict]] = {}
        example_errors: Dict[str, str] = {}

        with ThreadPoolExecutor(max_workers=self.max_workers) as executor:
            futures = {}
            if word_ids:
                futures[executor.submit(self.get_word_details, word_ids)] = ("words", None)
            if sentence_ids:
                futures[executor.submit(self.get_sentences, sentence_ids)] = ("sentences", None)
            for eid in example_ids:
                futures[executor.submit(self.get_example, eid)] = ("example", eid)

            for fut in as_completed(futures):
                kind, key = futures[fut]
                if kind == "words":
                    word_details = fut.result()
                elif kind == "sentences":
                    sentences = fut.result()
                elif kind == "example":
                    try:
                        examples_map[key] = fut.result()
                    except (MojiInterruptedError, MojiAuthError):
                        raise
                    except Exception as e:
                        common.get_logger().warning(f"fetch example {key} failed: {e}")
                        examples_map[key] = None
                        example_errors[key] = str(e)

        for row in rows:
            if row.skipped or row.invalid:
                continue
            target_id = row.target_id
            target_type = row.target_type
            try:
                if target_type == 102:
                    detail = word_details.get(target_id)
                    if detail is None:
                        row.invalid = True
                        row.error = "未获取到单词详情"
                        continue
                    row.result_value = MojiWord(
                        title=row.title or detail["spell"],
                        target_id=target_id,
                        target_type=target_type,
                        excerpt=detail["excerpt"],
                        spell=detail["spell"],
                        accent=detail["accent"],
                        pron=detail["pron"],
                        part_of_speech=detail["part_of_speech"] or "",
                        trans=detail["trans"] or "",
                        examples=detail["examples"] or "",
                        parent=parent_moji_folder,
                    )
                elif target_type == 103:
                    example = examples_map.get(target_id)
                    if not isinstance(example, dict):
                        row.invalid = True
                        row.error = example_errors.get(target_id) or "未获取到例句详情"
                        continue
                    spell_html = example.get("notationTitle") or example.get("title") or row.title
                    row.result_value = MojiWord(
                        title=row.title or example.get("title") or "",
                        target_id=target_id,
                        target_type=target_type,
                        excerpt="",
                        spell=spell_html,
                        accent="",
                        pron="",
                        part_of_speech="",
                        trans=example.get("trans") or "",
                        examples="",
                        parent=parent_moji_folder,
                    )
                elif target_type == 120:
                    sentence = sentences.get(target_id)
                    if not isinstance(sentence, dict):
                        row.invalid = True
                        row.error = "未获取到句子详情"
                        continue
                    spell_html = sentence.get("notationTitle") or sentence.get("title") or row.title
                    row.result_value = MojiWord(
                        title=sentence.get("title") or row.title or "",
                        target_id=target_id,
                        target_type=target_type,
                        excerpt="",
                        spell=spell_html,
                        accent="",
                        pron="",
                        part_of_speech="",
                        trans=sentence.get("trans") or "",
                        examples="",
                        parent=parent_moji_folder,
                    )
                elif target_type == 1000:
                    row.result_value = MojiFolder(
                        title=row.title,
                        target_id=target_id,
                        target_type=target_type,
                        parent=parent_moji_folder,
                    )
                else:
                    row.invalid = True
            except (MojiInterruptedError, MojiAuthError):
                raise
            except Exception as e:
                common.get_logger().warning(
                    f"process row failed ({target_id}-{target_type}): {e}"
                )
                row.invalid = True
                row.error = str(e)

    @utils.retry(times=3, interval=0.6, check_should_retry=True)
    def _get_words_data_chunk(self, target_ids: List[str]) -> List[dict]:
        items = [{"objectId": tid} for tid in target_ids]
        data = self._post_parse(
            URL_WORD_DETAIL,
            {
                "g_os": "PCWeb",
                "itemsJson": items,
                "skipAccessories": False,
            },
        )
        res = utils.get(data, "result.result")
        return res if isinstance(res, list) else []

    def get_words_data(self, target_ids: List[str]) -> List[dict]:
        if not target_ids:
            return []
        if len(target_ids) <= BATCH_CHUNK_SIZE:
            return self._get_words_data_chunk(target_ids)
        chunks = [
            target_ids[i : i + BATCH_CHUNK_SIZE]
            for i in range(0, len(target_ids), BATCH_CHUNK_SIZE)
        ]
        results: List[dict] = []
        with ThreadPoolExecutor(max_workers=min(len(chunks), self.max_workers)) as executor:
            for chunk_res in executor.map(self._get_words_data_chunk, chunks):
                results.extend(chunk_res)
        return results

    def get_word_details(self, target_ids: List[str]) -> Dict[str, dict]:
        if not target_ids:
            return {}
        words_data = self.get_words_data(target_ids)
        details: Dict[str, dict] = {}
        for word_data in words_data or []:
            if not isinstance(word_data, dict):
                continue
            word_obj = word_data.get("word")
            if not isinstance(word_obj, dict) or not word_obj.get("objectId"):
                continue

            parts_of_speech: Dict[str, str] = {}
            trans: Dict[str, dict] = {}

            for detail in word_data.get("details") or []:
                if not isinstance(detail, dict):
                    continue
                oid = detail.get("objectId")
                title = detail.get("title") or ""
                if oid:
                    parts_of_speech[oid] = title.replace("#", "・")

            trans_items = []
            for subdetail in word_data.get("subdetails") or []:
                if not isinstance(subdetail, dict):
                    continue
                sub_id = subdetail.get("objectId")
                sub_title = subdetail.get("title") or ""
                trans_items.append(f"<li>{sub_title}</li>")
                if sub_id:
                    details_id = subdetail.get("detailsId")
                    if details_id in parts_of_speech:
                        full_title = f"[{parts_of_speech[details_id]}]{sub_title}"
                    else:
                        full_title = sub_title
                    trans[sub_id] = {"title": full_title, "examples": []}
            trans_html = f"<ol>{''.join(trans_items)}</ol>" if trans_items else ""

            for example in word_data.get("examples") or []:
                if not isinstance(example, dict):
                    continue
                sub_id = example.get("subdetailsId")
                if sub_id in trans:
                    ex_title = example.get("notationTitle") or example.get("title") or ""
                    ex_trans = example.get("trans") or ""
                    trans[sub_id]["examples"].append((ex_title, ex_trans))

            example_blocks = []
            for trans_id, t in trans.items():
                block = [
                    f'<div class="word-trans" onclick="changeDisplay(`{trans_id}`)">{t["title"]}</div>',
                    f'<div id="trans-{trans_id}">',
                ]
                for ex_title, ex_trans in t["examples"]:
                    block.append(f'<div class="example-title">{ex_title}</div>')
                    block.append(f'<div class="example-trans">{ex_trans}</div>')
                block.append("</div>")
                example_blocks.append("".join(block))
            examples_html = "".join(example_blocks)

            details[word_obj["objectId"]] = {
                "part_of_speech": " ".join(parts_of_speech.values()),
                "trans": trans_html,
                "examples": examples_html,
                "excerpt": word_obj.get("excerpt") or "",
                "spell": word_obj.get("spell") or "",
                "accent": word_obj.get("accent") or "",
                "pron": word_obj.get("pron") or "",
            }
        return details

    @utils.retry(times=3, interval=0.5, check_should_retry=False)
    def get_example(self, target_id: str) -> Optional[dict]:
        data = self._post_parse(
            URL_EXAMPLE,
            {
                "g_os": "PCWeb",
                "id": target_id,
            },
        )
        res = utils.get(data, "result.result")
        return res if isinstance(res, dict) else None

    @utils.retry(times=3, interval=0.6, check_should_retry=True)
    def _get_sentences_chunk(self, target_ids: List[str]) -> Dict[str, dict]:
        data = self._post_parse(
            URL_SENTENCES,
            {
                "g_os": "PCWeb",
                "ids": target_ids,
                "withExtra": True,
            },
        )
        sentences: Dict[str, dict] = {}
        data_list = utils.get(data, "result.result")
        if isinstance(data_list, list):
            for item in data_list:
                if isinstance(item, dict) and item.get("objectId"):
                    sentences[item["objectId"]] = item
        return sentences

    def get_sentences(self, target_ids: List[str]) -> Dict[str, dict]:
        if not target_ids:
            return {}
        if len(target_ids) <= BATCH_CHUNK_SIZE:
            return self._get_sentences_chunk(target_ids)
        chunks = [
            target_ids[i : i + BATCH_CHUNK_SIZE]
            for i in range(0, len(target_ids), BATCH_CHUNK_SIZE)
        ]
        merged: Dict[str, dict] = {}
        with ThreadPoolExecutor(max_workers=min(len(chunks), self.max_workers)) as executor:
            for part in executor.map(self._get_sentences_chunk, chunks):
                merged.update(part)
        return merged

    @utils.retry(times=2, interval=0.4, check_should_retry=False)
    def get_user_note(self, word: MojiWord) -> str:
        data = self._post_parse(
            URL_USER_NOTE,
            {
                "g_os": "PCWeb",
                "tarId": word.target_id,
                "tarType": word.target_type,
            },
        )
        # code 100000001 means no user note exists for this item
        if utils.get(data, "result.code") == 100000001:
            return ""
        note = utils.get(data, "result.result.content")
        return note if isinstance(note, str) else ""

    @utils.retry(times=2, interval=0.4, check_should_retry=False)
    def get_tts_url(self, word: MojiWord) -> Optional[str]:
        data = self._post_parse(
            URL_TTS,
            {
                "g_os": "PCWeb",
                "tarId": word.target_id,
                "tarType": word.target_type,
                "voiceId": "f000",
            },
        )
        url = utils.get(data, "result.result.url")
        return url if isinstance(url, str) and url.startswith(("http://", "https://")) else None

    @utils.retry(times=2, interval=0.4, check_should_retry=False)
    def get_file(self, url: str) -> bytes:
        self._check_interrupted()
        if not url:
            raise ValueError("Empty TTS URL")
        sess = self._get_session()
        res = sess.get(url, timeout=DEFAULT_TIMEOUT)
        if res.status_code == 429 or res.status_code >= 500:
            raise MojiTransientError(f"下载音频暂时失败 (HTTP {res.status_code})")
        if res.status_code != 200:
            raise MojiTransientError(f"下载音频失败 (HTTP {res.status_code})")
        return res.content

    def get_tts_url_and_download(self, word: MojiWord) -> Optional[bytes]:
        url = self.get_tts_url(word)
        if not url:
            return None
        return self.get_file(url)

    def enrich_word(
        self,
        word: MojiWord,
        media_dir: str,
        fetch_tts: bool = True,
        force_tts: bool = False,
        fetch_note: bool = True,
    ) -> WordEnrichment:
        """Fetch TTS audio (saved to media_dir) and user note for a single word."""
        self._check_interrupted()
        result = WordEnrichment(word=word)

        if fetch_tts:
            file_path = storage.get_file_path(word.target_id, media_dir=media_dir)
            if not force_tts and storage.has_file(file_path):
                result.has_sound = True
            else:
                try:
                    content = self.get_tts_url_and_download(word)
                    if content:
                        storage.save_tts_file(file_path, content)
                        result.has_sound = True
                    else:
                        result.tts_error = "该词条暂无发音"
                except (MojiInterruptedError, MojiAuthError):
                    raise
                except Exception as e:
                    common.get_logger().warning(
                        f"get tts failed for {word.target_id}-{word.target_type}: {e}"
                    )
                    result.tts_error = str(e)
                    # Keep existing sound if file already exists
                    if storage.has_file(file_path):
                        result.has_sound = True

        if fetch_note:
            try:
                result.user_note = self.get_user_note(word)
            except (MojiInterruptedError, MojiAuthError):
                raise
            except Exception as e:
                common.get_logger().warning(
                    f"get user note failed for {word.target_id}-{word.target_type}: {e}"
                )
                result.note_error = str(e)

        return result

    def enrich_words_batch(
        self,
        words: List[MojiWord],
        media_dir: str,
        fetch_tts: bool = True,
        force_tts: bool = False,
        fetch_note: bool = True,
    ) -> List[WordEnrichment]:
        """Concurrently fetch TTS audio and user notes for a batch of words, preserving order."""
        if not words:
            return []
        if not fetch_tts and not fetch_note:
            return [WordEnrichment(word=w) for w in words]

        results: List[Optional[WordEnrichment]] = [None] * len(words)
        workers = min(len(words), self.max_workers)
        with ThreadPoolExecutor(max_workers=workers) as executor:
            future_to_idx = {
                executor.submit(
                    self.enrich_word, w, media_dir, fetch_tts, force_tts, fetch_note
                ): idx
                for idx, w in enumerate(words)
            }
            for fut in as_completed(future_to_idx):
                idx = future_to_idx[fut]
                results[idx] = fut.result()

        return [r for r in results if r is not None]

    def login(self, username: str, password: str) -> None:
        self._check_interrupted()
        data = self._post_parse(
            URL_LOGIN,
            {
                "username": username,
                "password": password,
            },
            require_auth=False,
            allow_relogin=False,
        )
        token = utils.get(data, "sessionToken")
        if not token:
            err = data.get("error") if isinstance(data, dict) else "未知错误"
            raise MojiAuthError(f"登录失败: {err}")
        with self._auth_lock:
            self.session_token = token
            self.session_token_datetime = datetime.datetime.now()
            self._username = username
            self._password = password

    def session_valid(self) -> bool:
        with self._auth_lock:
            return (
                bool(self.session_token)
                and self.session_token_datetime is not None
                and (
                    datetime.datetime.now() - self.session_token_datetime
                    < datetime.timedelta(hours=SESSION_TTL_HOURS)
                )
            )

    def _rows_to_items(
        self, rows: List[dict], should_skip: Callable[[str, int], bool]
    ) -> List[MojiCollectionItem]:
        items: List[MojiCollectionItem] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            target_id = row.get("targetId")
            target_type = row.get("targetType")
            title = row.get("title") or ""
            if not target_id or target_type is None:
                continue
            skipped = bool(should_skip(target_id, target_type))
            item = MojiCollectionItem(title, target_id, target_type, skipped)
            if row.get("target") is None:
                item.invalid = True
            items.append(item)
        return items

    def iter_folder_pages(
        self,
        dir_id: str,
        should_skip: Callable[[str, int], bool],
        moji_folder: Optional[MojiFolder] = None,
        stop_after_consecutive_skips: int = 0,
    ) -> Iterable[Tuple[int, int, List[MojiCollectionItem]]]:
        """
        Yield (page_index, total_page, parsed_items) per page.
        Supports concurrent page prefetching when totalPage > 1 and optional
        early stopping for incremental sync.
        """
        consecutive_skips = 0
        page_index = 1

        # Fetch page 1 first to discover total_page
        total_page, first_rows = self.fetch_from_server(dir_id, page_index, count=PAGE_SIZE)
        if not first_rows:
            return

        def process_page(p_idx: int, raw_rows: List[dict]) -> Tuple[int, List[MojiCollectionItem], bool]:
            nonlocal consecutive_skips
            items = self._rows_to_items(raw_rows, should_skip)
            stop_now = False
            if stop_after_consecutive_skips > 0:
                for it in items:
                    if it.invalid or it.target_type == 1000:
                        continue
                    if it.skipped:
                        consecutive_skips += 1
                    else:
                        consecutive_skips = 0
                if consecutive_skips >= stop_after_consecutive_skips:
                    stop_now = True

            # Only call parse_rows if there is anything non-skipped & valid
            if any((not it.skipped and not it.invalid) for it in items):
                self.parse_rows(items, moji_folder)
            return p_idx, items, stop_now

        _, items, stop_now = process_page(page_index, first_rows)
        yield page_index, total_page, items
        if stop_now:
            return

        if total_page > 1:
            # Known total_page: prefetch pages in parallel windows of up to 4
            window_size = min(4, self.max_workers)
            next_page = 2
            while next_page <= total_page:
                self._check_interrupted()
                end_page = min(total_page, next_page + window_size - 1)
                page_nums = list(range(next_page, end_page + 1))
                with ThreadPoolExecutor(max_workers=len(page_nums)) as executor:
                    page_results = list(
                        executor.map(
                            lambda p: self.fetch_from_server(dir_id, p, count=PAGE_SIZE),
                            page_nums,
                        )
                    )
                for p_num, (_, raw_rows) in zip(page_nums, page_results):
                    if not raw_rows:
                        return
                    _, page_items, stop_now = process_page(p_num, raw_rows)
                    yield p_num, total_page, page_items
                    if stop_now:
                        return
                next_page = end_page + 1
        elif total_page == 0:
            # Root folder (totalPage == 0): continue sequentially until empty page or early stop
            page_index = 2
            while True:
                self._check_interrupted()
                _, raw_rows = self.fetch_from_server(dir_id, page_index, count=PAGE_SIZE)
                if not raw_rows:
                    break
                _, page_items, stop_now = process_page(page_index, raw_rows)
                yield page_index, total_page, page_items
                if stop_now:
                    break
                page_index += 1

    def fetch_all_from_server(
        self,
        dir_id: str,
        should_skip: Callable[[str, int], bool],
        moji_folder: Optional[MojiFolder] = None,
        stop_after_consecutive_skips: int = 0,
    ) -> Iterable[MojiCollectionItem]:
        for _, _, items in self.iter_folder_pages(
            dir_id,
            should_skip,
            moji_folder=moji_folder,
            stop_after_consecutive_skips=stop_after_consecutive_skips,
        ):
            for item in items:
                yield item

    def get_one(self, title: str, target_id: str, target_type: int) -> MojiCollectionItem:
        item = MojiCollectionItem(title, target_id, target_type)
        self.parse_rows([item])
        return item
