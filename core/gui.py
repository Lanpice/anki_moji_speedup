#!/usr/bin/env python3
# -*- coding: UTF-8 -*-
# Created by yu.qi on 2021/06/25.
# Mail:qiyu.one@gmail.com
import threading
import time
import typing
from collections import deque
from concurrent.futures import Future
from typing import Dict, List, Optional, Set, Tuple

from aqt import mw
from aqt.qt import (
    QCheckBox,
    QCloseEvent,
    QComboBox,
    QCoreApplication,
    QDialog,
    QFormLayout,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QObject,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QRunnable,
    QThread,
    QThreadPool,
    QTimer,
    QVBoxLayout,
    pyqtSignal,
    pyqtSlot,
)

from . import anki, common, operations, storage
from .mojidict_server import MojiFolder, MojiServer, MojiWord, WordEnrichment
from .utils import MojiAuthError, MojiInterruptedError

INCREMENTAL_STOP_THRESHOLD = 30
ALL_UPDATE_FIELDS = {
    "spell",
    "accent",
    "pron",
    "excerpt",
    "sound",
    "note",
    "part_of_speech",
    "trans",
    "examples",
    "link",
}


class _LoginWorker(QThread):
    finished_signal = pyqtSignal(bool, str)

    def __init__(self, moji_server: MojiServer, username: str, password: str, parent=None):
        super().__init__(parent)
        self.moji_server = moji_server
        self.username = username
        self.password = password

    def run(self) -> None:
        try:
            self.moji_server.login(self.username, self.password)
            self.finished_signal.emit(True, "")
        except Exception as e:
            common.get_logger().exception("登录失败")
            self.finished_signal.emit(False, str(e))


class LoginWindow(QDialog):
    def __init__(self, moji_server: MojiServer, parent=None):
        super().__init__(parent)
        self.moji_server = moji_server
        self._login_worker: Optional[_LoginWorker] = None

        self.login_field = QLineEdit()
        self.pass_field = QLineEdit()
        self.login_button = QPushButton("登录")
        self.status_label = QLabel("")

        self.init_window()

    def init_window(self):
        self.setWindowTitle("登录 MOJi Web")
        login_label = QLabel("用户:")
        pass_label = QLabel("密码:")
        self.pass_field.setEchoMode(QLineEdit.EchoMode.Password)
        self.login_button.clicked.connect(self.login_button_clicked)
        self.pass_field.returnPressed.connect(self.login_button_clicked)

        config = anki.get_config()
        self.login_field.setText(config.get("username", ""))
        self.pass_field.setText(config.get("password", ""))
        self.login_field.setMinimumWidth(240)
        self.pass_field.setMinimumWidth(240)

        login_form = QFormLayout()
        login_form.addRow(login_label, self.login_field)
        login_form.addRow(pass_label, self.pass_field)

        login_buttons = QHBoxLayout()
        login_buttons.addWidget(self.login_button)

        main_layout = QVBoxLayout()
        main_layout.addLayout(login_form)
        main_layout.addWidget(self.status_label)
        main_layout.addLayout(login_buttons)
        self.setLayout(main_layout)

    def login_button_clicked(self):
        username = self.login_field.text().strip()
        password = self.pass_field.text()
        if not username or not password:
            QMessageBox.warning(self, "提示", "请输入用户名和密码")
            return

        anki.update_config({"username": username, "password": password})
        self.login_button.setDisabled(True)
        self.login_button.setText("登录中...")
        self.status_label.setText("正在连接 MOJi 服务器...")

        self._login_worker = _LoginWorker(self.moji_server, username, password, self)
        self._login_worker.finished_signal.connect(self._on_login_finished)
        self._login_worker.start()

    @pyqtSlot(bool, str)
    def _on_login_finished(self, ok: bool, err_msg: str):
        self.login_button.setDisabled(False)
        self.login_button.setText("登录")
        if ok:
            anki.update_config(self.moji_server.export_session())
            self.status_label.setText("登录成功")
            self.accept()
        else:
            self.status_label.setText("")
            QMessageBox.critical(self, "登录失败", err_msg or "请检查账号密码或网络连接")

    def closeEvent(self, a0: QCloseEvent) -> None:
        if self._login_worker and self._login_worker.isRunning():
            self._login_worker.wait(2000)
        super().closeEvent(a0)


class _FolderListWorker(QThread):
    loaded_signal = pyqtSignal(object, str)

    def __init__(self, moji_server: MojiServer, parent=None):
        super().__init__(parent)
        self.moji_server = moji_server

    def run(self) -> None:
        try:
            folders = self.moji_server.list_folders("")
            self.loaded_signal.emit(folders, "")
        except Exception as e:
            common.get_logger().warning(f"load folders failed: {e}")
            self.loaded_signal.emit([], str(e))


class ImportWindow(QDialog):
    busy_signal = pyqtSignal(bool)
    log_signal = pyqtSignal(str)
    question_signal = pyqtSignal(str, object)
    commit_batch_signal = pyqtSignal(object, object)
    progress_signal = pyqtSignal(int, int, str)
    auth_expired_signal = pyqtSignal(str)

    def __init__(self, moji_server: MojiServer, parent=None):
        super().__init__(parent)
        self.moji_server: MojiServer = moji_server

        self.import_button = QPushButton("开始同步")
        self.stop_button = QPushButton("停止")
        self.stop_button.setDisabled(True)
        self.relogin_button = QPushButton("重新登录")

        self.anki_box = QGroupBox("Anki 卡组设置")
        self.model_name_field = QLineEdit()
        self.deck_name_field = QLineEdit()

        self.moji_box = QGroupBox("Moji 收藏夹选择")
        self.folder_combo = QComboBox()
        self.folder_combo.setMinimumWidth(220)
        self.refresh_folders_button = QPushButton("刷新目录")
        self.dir_id_field = QLineEdit()
        self.dir_id_field.setMinimumWidth(220)
        self.dir_id_field.setPlaceholderText("留空对应收藏夹根目录")
        self.recursion_check_box = QCheckBox("同时导入子目录（支持多级递归）")
        self.subdeck_check_box = QCheckBox("按子目录创建子牌组（Deck::子目录）")

        self.sync_options_box = QGroupBox("同步加速与内容选项")
        self.incremental_check_box = QCheckBox("快速增量同步（遇到连续已存在词条时提前停止）")
        self.incremental_check_box.setToolTip(
            "MOJi 收藏夹默认按最新收藏排序，勾选后日常同步新词只需 1~3 秒；如需全量补漏请取消勾选"
        )
        self.sync_tts_check_box = QCheckBox("同步发音文件")
        self.sync_note_check_box = QCheckBox("同步用户笔记")

        self.update_box = QGroupBox("遇到已导入单词时，执行更新")
        self.update_spell_check_box = QCheckBox("更新拼写")
        self.update_spell_check_box.setToolTip("对应笔记模板里的 spell 字段")
        self.update_accent_check_box = QCheckBox("更新声调")
        self.update_accent_check_box.setToolTip("对应笔记模板里的 accent 字段")
        self.update_pron_check_box = QCheckBox("更新假名")
        self.update_pron_check_box.setToolTip("对应笔记模板里的 pron 字段")
        self.update_excerpt_check_box = QCheckBox("更新摘要")
        self.update_excerpt_check_box.setToolTip("对应笔记模板里的 excerpt 字段")
        self.update_sound_check_box = QCheckBox("更新发音")
        self.update_sound_check_box.setToolTip("对应笔记模板里的 sound 字段和发音文件")
        self.update_note_check_box = QCheckBox("更新笔记")
        self.update_note_check_box.setToolTip("对应笔记模板里的 note 字段")
        self.update_pos_check_box = QCheckBox("更新词性")
        self.update_pos_check_box.setToolTip("对应笔记模板里的 part_of_speech 字段")
        self.update_trans_check_box = QCheckBox("更新释义")
        self.update_trans_check_box.setToolTip("对应笔记模板里的 trans 字段")
        self.update_examples_check_box = QCheckBox("更新例句")
        self.update_examples_check_box.setToolTip("对应笔记模板里的 examples 字段")
        self.update_link_check_box = QCheckBox("更新链接")
        self.update_link_check_box.setToolTip("对应笔记模板里的 link 字段")

        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.status_label = QLabel("就绪")
        self.log_text = QPlainTextEdit()
        self.log_text.setMaximumBlockCount(2000)

        self.thread_pool = QThreadPool(self)
        self.thread_pool.setMaxThreadCount(1)
        self.word_loader: Optional[WordLoader] = None
        self._folder_worker: Optional[_FolderListWorker] = None
        self._active_model = None
        self._deck_id_cache: Dict[str, int] = {}
        self._existing_notes_map: Dict[str, List[int]] = {}
        self._pending_question_futures: List[Future] = []
        self._closing = False
        self._collection_dirty = False
        self._syncing_combo = False
        self._manual_folder_refresh = False

        self.busy_signal.connect(self.change_busy)
        self.log_signal.connect(self.add_log)
        self.question_signal.connect(self.show_question)
        self.commit_batch_signal.connect(self._commit_batch_on_main)
        self.progress_signal.connect(self._update_progress)
        self.auth_expired_signal.connect(self._on_auth_expired)

        self.init_window()

    def init_window(self):
        self.setWindowTitle("从 Moji 导入（高速优化版）")
        self.resize(560, 620)
        self.log_text.setReadOnly(True)
        self.log_text.setMinimumWidth(460)
        self.log_text.setMinimumHeight(150)

        self.import_button.clicked.connect(self.import_button_clicked)
        self.stop_button.clicked.connect(self.stop_button_clicked)
        self.relogin_button.clicked.connect(self.relogin_button_clicked)
        self.refresh_folders_button.clicked.connect(lambda: self.load_folders_clicked(manual=True))
        self.folder_combo.currentIndexChanged.connect(self._on_folder_combo_changed)
        self.update_box.toggled.connect(self._on_update_box_toggled)

        anki_layout = QFormLayout()
        anki_layout.addRow(QLabel("笔记模板名称（Note）:"), self.model_name_field)
        anki_layout.addRow(QLabel("牌组名称（Deck）:"), self.deck_name_field)
        self.anki_box.setLayout(anki_layout)

        folder_row = QHBoxLayout()
        folder_row.addWidget(self.folder_combo, 1)
        folder_row.addWidget(self.refresh_folders_button)

        moji_layout = QFormLayout()
        moji_layout.addRow(QLabel("快捷选择目录:"), folder_row)
        moji_layout.addRow(QLabel("目录 ID:"), self.dir_id_field)
        moji_layout.addRow(self.recursion_check_box)
        moji_layout.addRow(self.subdeck_check_box)
        self.moji_box.setLayout(moji_layout)

        sync_opt_layout = QGridLayout()
        sync_opt_layout.addWidget(self.incremental_check_box, 0, 0, 1, 2)
        sync_opt_layout.addWidget(self.sync_tts_check_box, 1, 0)
        sync_opt_layout.addWidget(self.sync_note_check_box, 1, 1)
        self.sync_options_box.setLayout(sync_opt_layout)

        update_layout = QGridLayout()
        update_layout.addWidget(self.update_spell_check_box, 0, 0)
        update_layout.addWidget(self.update_accent_check_box, 0, 1)
        update_layout.addWidget(self.update_pron_check_box, 0, 2)
        update_layout.addWidget(self.update_excerpt_check_box, 0, 3)
        update_layout.addWidget(self.update_sound_check_box, 0, 4)
        update_layout.addWidget(self.update_note_check_box, 1, 0)
        update_layout.addWidget(self.update_pos_check_box, 1, 1)
        update_layout.addWidget(self.update_trans_check_box, 1, 2)
        update_layout.addWidget(self.update_examples_check_box, 1, 3)
        update_layout.addWidget(self.update_link_check_box, 1, 4)
        self.update_box.setLayout(update_layout)

        config = anki.get_config()
        self.model_name_field.setText(config.get("model_name") or "Moji")
        self.deck_name_field.setText(config.get("deck_name") or "Moji")
        saved_dir_id = config.get("dir_id") or ""
        self.dir_id_field.setText(saved_dir_id)
        self.recursion_check_box.setChecked(bool(config.get("recursion", False)))
        self.subdeck_check_box.setChecked(bool(config.get("use_subdecks", False)))
        self.incremental_check_box.setChecked(bool(config.get("incremental_sync", True)))
        self.sync_tts_check_box.setChecked(bool(config.get("sync_tts", True)))
        self.sync_note_check_box.setChecked(bool(config.get("sync_note", True)))

        self.folder_combo.addItem("收藏夹根目录（留空）", "")

        self.update_box.setCheckable(True)
        self.update_box.setChecked(False)
        for cb in (
            self.update_spell_check_box,
            self.update_accent_check_box,
            self.update_pron_check_box,
            self.update_excerpt_check_box,
            self.update_sound_check_box,
            self.update_note_check_box,
            self.update_pos_check_box,
            self.update_trans_check_box,
            self.update_examples_check_box,
            self.update_link_check_box,
        ):
            cb.setChecked(False)

        action_bar = QHBoxLayout()
        action_bar.addWidget(self.import_button, 2)
        action_bar.addWidget(self.stop_button, 1)
        action_bar.addWidget(self.relogin_button, 1)

        main_layout = QVBoxLayout()
        main_layout.addWidget(self.anki_box)
        main_layout.addWidget(self.moji_box)
        main_layout.addWidget(self.sync_options_box)
        main_layout.addWidget(self.update_box)
        main_layout.addLayout(action_bar)
        main_layout.addWidget(self.progress_bar)
        main_layout.addWidget(self.status_label)
        main_layout.addWidget(self.log_text)
        self.setLayout(main_layout)

        # Auto-load folders asynchronously so the dropdown is ready immediately
        QTimer.singleShot(50, lambda: self.load_folders_clicked(manual=False))

    def _on_update_box_toggled(self, checked: bool):
        if checked:
            self.incremental_check_box.setEnabled(False)
        else:
            self.incremental_check_box.setEnabled(True)

    def _on_folder_combo_changed(self, idx: int):
        if self._syncing_combo or idx < 0:
            return
        fid = self.folder_combo.itemData(idx)
        if fid is not None:
            self.dir_id_field.setText(str(fid))

    def load_folders_clicked(self, manual: bool = True):
        if self._folder_worker and self._folder_worker.isRunning():
            return
        self._manual_folder_refresh = bool(manual)
        self.refresh_folders_button.setDisabled(True)
        self.refresh_folders_button.setText("加载中...")
        self._folder_worker = _FolderListWorker(self.moji_server, self)
        self._folder_worker.loaded_signal.connect(self._on_folders_loaded)
        self._folder_worker.start()

    @pyqtSlot(object, str)
    def _on_folders_loaded(self, folders: List[MojiFolder], err_msg: str):
        self.refresh_folders_button.setDisabled(False)
        self.refresh_folders_button.setText("刷新目录")
        if err_msg:
            if self._manual_folder_refresh:
                self.add_log(f"加载目录列表失败: {err_msg}")
            return
        current_dir_id = self.dir_id_field.text().strip()
        self._syncing_combo = True
        try:
            self.folder_combo.clear()
            self.folder_combo.addItem("收藏夹根目录（留空）", "")
            matched_idx = 0
            for idx, folder in enumerate(folders, start=1):
                self.folder_combo.addItem(f"{folder.title} ({folder.target_id})", folder.target_id)
                if folder.target_id == current_dir_id:
                    matched_idx = idx
            self.folder_combo.setCurrentIndex(matched_idx)
        finally:
            self._syncing_combo = False
        if self._manual_folder_refresh:
            self.add_log(f"已加载 {len(folders)} 个收藏夹目录")

    @pyqtSlot(bool)
    def change_busy(self, value: bool):
        self.import_button.setDisabled(value)
        self.stop_button.setDisabled(not value)
        self.relogin_button.setDisabled(value)
        self.refresh_folders_button.setDisabled(value)
        if not value:
            if self.progress_bar.maximum() == 0:
                self.progress_bar.setRange(0, 100)
                self.progress_bar.setValue(100)
            if self._collection_dirty:
                self._collection_dirty = False
                try:
                    mw.reset()
                except Exception:
                    common.get_logger().exception("mw.reset failed")
            # Persist refreshed session token if auto-relogin occurred
            if self.moji_server.session_valid():
                anki.update_config(self.moji_server.export_session())

    @pyqtSlot(str)
    def add_log(self, value: str):
        if value:
            self.log_text.appendPlainText(value)
        else:
            self.log_text.clear()

    @pyqtSlot(int, int, str)
    def _update_progress(self, current: int, total: int, status_text: str):
        if total <= 0:
            if self.progress_bar.maximum() != 0:
                self.progress_bar.setRange(0, 0)
        else:
            if self.progress_bar.maximum() != total:
                self.progress_bar.setRange(0, total)
            self.progress_bar.setValue(min(current, total))
        if status_text:
            self.status_label.setText(status_text)

    @pyqtSlot(str, object)
    def show_question(self, title: str, future: Future):
        if self._closing or future.done():
            if not future.done():
                future.set_result(False)
            return
        self._pending_question_futures.append(future)
        try:
            reply = QMessageBox.question(self, "同步提示", title)
            if not future.done():
                future.set_result(reply == QMessageBox.StandardButton.Yes)
        finally:
            if future in self._pending_question_futures:
                self._pending_question_futures.remove(future)

    @pyqtSlot(str)
    def _on_auth_expired(self, msg: str):
        QMessageBox.warning(self, "登录状态失效", msg)

    @pyqtSlot(object, object)
    def _commit_batch_on_main(self, payload: dict, future: Future):
        """
        Execute all Anki collection mutations strictly on the main Qt thread.
        """
        if future.done():
            return
        added = 0
        updated = 0
        failed = 0
        errors: List[str] = []
        try:
            target_deck_name: str = payload["deck_name"]
            new_enrichments: List[WordEnrichment] = payload["new_items"]
            update_enrichments: List[WordEnrichment] = payload["update_items"]
            update_keys: Set[str] = payload["update_keys"]

            deck_id = self._deck_id_cache.get(target_deck_name)
            if deck_id is None:
                deck_id = anki.get_or_create_deck_id(target_deck_name, mw.col)
                self._deck_id_cache[target_deck_name] = deck_id

            for enr in new_enrichments:
                word = enr.word
                # Re-check in case same target_id appeared twice across folders/pages
                if word.target_id in self._existing_notes_map:
                    continue
                try:
                    nid = anki.add_word_note(
                        mw.col,
                        self._active_model,
                        deck_id,
                        word,
                        user_note=enr.user_note,
                        has_sound=enr.has_sound,
                    )
                    self._existing_notes_map.setdefault(word.target_id, []).append(nid)
                    added += 1
                    self._collection_dirty = True
                except Exception as e:
                    failed += 1
                    errors.append(f"添加失败 {word.target_id} {word.title}: {e}")
                    common.get_logger().exception(f"add_word_note failed: {word.target_id}")

            for enr in update_enrichments:
                word = enr.word
                nids = list(self._existing_notes_map.get(word.target_id) or [])
                for nid in nids:
                    try:
                        note = mw.col.get_note(nid)
                        op_res = operations.apply_note_update(
                            mw.col, note, word, update_keys, enr
                        )
                        if op_res is not None:
                            self._collection_dirty = True
                        updated += 1
                    except Exception as e:
                        failed += 1
                        errors.append(f"更新失败 {word.target_id} {word.title}: {e}")
                        common.get_logger().exception(f"apply_note_update failed: {word.target_id}")

            future.set_result((added, updated, failed, errors))
        except Exception as e:
            if not future.done():
                future.set_exception(e)

    def relogin_button_clicked(self):
        self.moji_server.invalidate_session()
        anki.update_config({"session_token": "", "session_token_ts": 0})
        login_window = LoginWindow(self.moji_server, parent=self)
        login_window.exec()

    def stop_button_clicked(self):
        if self.word_loader:
            self.word_loader.interrupt()
            self.stop_button.setDisabled(True)
            self.status_label.setText("正在停止...")
            self.add_log("正在停止同步，等待当前请求结束...")

    def import_button_clicked(self):
        if not self.moji_server.session_valid():
            if not login_if_need(self.moji_server, parent=self):
                return

        model_name = self.model_name_field.text().strip()
        deck_name = self.deck_name_field.text().strip()
        dir_id = self.dir_id_field.text().strip()
        recursion = self.recursion_check_box.isChecked()
        use_subdecks = self.subdeck_check_box.isChecked()
        incremental_sync = self.incremental_check_box.isChecked()
        sync_tts = self.sync_tts_check_box.isChecked()
        sync_note = self.sync_note_check_box.isChecked()

        update_existing: Set[str] = set()
        if self.update_box.isChecked():
            mapping = [
                (self.update_spell_check_box, "spell"),
                (self.update_accent_check_box, "accent"),
                (self.update_pron_check_box, "pron"),
                (self.update_excerpt_check_box, "excerpt"),
                (self.update_sound_check_box, "sound"),
                (self.update_note_check_box, "note"),
                (self.update_pos_check_box, "part_of_speech"),
                (self.update_trans_check_box, "trans"),
                (self.update_examples_check_box, "examples"),
                (self.update_link_check_box, "link"),
            ]
            for cb, field in mapping:
                if cb.isChecked():
                    update_existing.add(field)

        if "\\" in deck_name or '"' in deck_name:
            QMessageBox.critical(self, "错误", 'Deck 名称中不能包含 " 和 \\')
            return
        if not model_name or not deck_name:
            QMessageBox.critical(self, "错误", "Deck 名称和 Note 名称必填")
            return

        anki.update_config(
            {
                "model_name": model_name,
                "deck_name": deck_name,
                "dir_id": dir_id,
                "recursion": recursion,
                "use_subdecks": use_subdecks,
                "incremental_sync": incremental_sync,
                "sync_tts": sync_tts,
                "sync_note": sync_note,
            }
        )

        model = anki.prepare_model(model_name, deck_name, mw.col)
        if anki.update_model_fields(model, mw.col):
            reply = QMessageBox.question(
                self, "升级提示", "插件将会在对应的笔记模板中增加字段，用来保存例句信息，是否继续？"
            )
            if reply == QMessageBox.StandardButton.Yes:
                anki.update_model_fields(model, mw.col, force=True)
            else:
                return

        if anki.update_template(model, mw.col):
            reply = QMessageBox.question(
                self,
                "升级提示",
                "插件将会自动更新对应的卡片模板，是否继续？（如果您曾手动修改过卡片模板或 css 样式表，"
                "您可能需要先将现有的卡片模板或 css 样式表复制到别处保存，然后再执行该操作）",
            )
            if reply == QMessageBox.StandardButton.Yes:
                anki.update_template(model, mw.col, force=True)
            else:
                return

            reply = QMessageBox.question(
                self,
                "升级提示",
                '为了利用新模板，建议更新本地已有单词的"笔记"、"词性"、"翻译"、"例句"、"链接"字段。'
                "现在是否更新目前选中的 moji 目录中的本地已有单词？",
            )
            if reply == QMessageBox.StandardButton.Yes:
                self.update_box.setChecked(True)
                for cb, key in (
                    (self.update_note_check_box, "note"),
                    (self.update_pos_check_box, "part_of_speech"),
                    (self.update_trans_check_box, "trans"),
                    (self.update_examples_check_box, "examples"),
                    (self.update_link_check_box, "link"),
                ):
                    cb.setChecked(True)
                    update_existing.add(key)

        # Preload existing notes & deck info once on main thread (O(1) lookup during sync)
        t0 = time.monotonic()
        self._active_model = model
        self._deck_id_cache = {deck_name: anki.get_or_create_deck_id(deck_name, mw.col)}
        self._existing_notes_map = anki.load_existing_notes_map(mw.col, deck_name)
        preload_ms = int((time.monotonic() - t0) * 1000)
        media_dir = storage.get_media_dir()

        self._collection_dirty = False
        self.progress_bar.setRange(0, 0)
        self.status_label.setText("正在连接 MOJi 并开始同步...")

        # Snapshot of existing IDs for background thread (read-only membership check)
        existing_ids_snapshot = set(self._existing_notes_map.keys())

        self.word_loader = WordLoader(
            moji_server=self.moji_server,
            busy_signal=self.busy_signal,
            log_signal=self.log_signal,
            question_signal=self.question_signal,
            commit_batch_signal=self.commit_batch_signal,
            progress_signal=self.progress_signal,
            auth_expired_signal=self.auth_expired_signal,
            deck_name=deck_name,
            dir_id=dir_id,
            recursion=recursion,
            use_subdecks=use_subdecks,
            incremental_sync=incremental_sync and not update_existing,
            sync_tts=sync_tts,
            sync_note=sync_note,
            update_existing=update_existing,
            existing_ids=existing_ids_snapshot,
            media_dir=media_dir,
            preload_ms=preload_ms,
        )
        self.thread_pool.start(self.word_loader)

    def closeEvent(self, a0: QCloseEvent) -> None:
        self._closing = True
        if self.word_loader:
            self.word_loader.interrupt()
        # Unblock any pending question dialog future so worker can exit without deadlocking
        for fut in list(self._pending_question_futures):
            if not fut.done():
                fut.set_result(False)
        # Pump Qt events while waiting for worker so queued commit_batch signals don't deadlock
        deadline = time.monotonic() + 5.0
        while not self.thread_pool.waitForDone(50):
            QCoreApplication.processEvents()
            if time.monotonic() > deadline:
                break
        if self._folder_worker and self._folder_worker.isRunning():
            self._folder_worker.wait(1000)
        super().closeEvent(a0)


class WordLoader(QRunnable):
    def __init__(
        self,
        moji_server: MojiServer,
        busy_signal,
        log_signal,
        question_signal,
        commit_batch_signal,
        progress_signal,
        auth_expired_signal,
        deck_name: str,
        dir_id: str,
        recursion: bool,
        use_subdecks: bool,
        incremental_sync: bool,
        sync_tts: bool,
        sync_note: bool,
        update_existing: Set[str],
        existing_ids: Set[str],
        media_dir: str,
        preload_ms: int = 0,
    ):
        super().__init__()
        self.moji_server = moji_server
        self.busy_signal = busy_signal
        self.log_signal = log_signal
        self.question_signal = question_signal
        self.commit_batch_signal = commit_batch_signal
        self.progress_signal = progress_signal
        self.auth_expired_signal = auth_expired_signal

        self.deck_name = deck_name
        self.dir_id = dir_id
        self.recursion = recursion
        self.use_subdecks = use_subdecks
        self.incremental_sync = incremental_sync
        self.sync_tts = sync_tts
        self.sync_note = sync_note
        self.update_existing = set(update_existing)
        self.existing_ids = set(existing_ids)
        self.media_dir = media_dir
        self.preload_ms = preload_ms

        self._interrupt_event = threading.Event()
        self._retry_lock = threading.Lock()
        self._user_declined_retry = False

    def interrupt(self) -> None:
        self._interrupt_event.set()

    def is_interrupted(self) -> bool:
        return self._interrupt_event.is_set()

    def run(self) -> None:
        self.busy_signal.emit(True)
        self.moji_server.should_retry = self._anki_should_retry
        self.moji_server.is_interrupted = self.is_interrupted
        try:
            self.save_words()
        finally:
            self.moji_server.should_retry = None
            self.moji_server.is_interrupted = None
            self.busy_signal.emit(False)

    def _anki_should_retry(self) -> bool:
        if self.is_interrupted():
            return False
        with self._retry_lock:
            if self.is_interrupted() or self._user_declined_retry:
                return False
            reply_future: Future = Future()
            self.question_signal.emit("出现网络或服务器异常，是否继续重试？", reply_future)
            approved = bool(reply_future.result())
            if not approved:
                self._user_declined_retry = True
            return approved

    def should_skip(self, target_id: str, target_type: int) -> bool:
        if target_type == 1000:
            return False
        return (not self.update_existing) and (target_id in self.existing_ids)

    def _sanitize_deck_segment(self, title: str) -> str:
        cleaned = (title or "未命名").replace("::", " ").replace('"', "").replace("\\", "").strip()
        return cleaned or "未命名"

    def _commit_to_anki(
        self,
        target_deck: str,
        new_enrichments: List[WordEnrichment],
        update_enrichments: List[WordEnrichment],
    ) -> Tuple[int, int, int, List[str]]:
        if not new_enrichments and not update_enrichments:
            return 0, 0, 0, []
        fut: Future = Future()
        self.commit_batch_signal.emit(
            {
                "deck_name": target_deck,
                "new_items": new_enrichments,
                "update_items": update_enrichments,
                "update_keys": self.update_existing,
            },
            fut,
        )
        return fut.result()

    def save_words(self) -> None:
        start_time = time.monotonic()
        self.log_signal.emit("")
        mode_desc = "快速增量同步" if self.incremental_sync else "全量同步"
        self.log_signal.emit(
            f"开始同步（{mode_desc}）| 本地已索引 {len(self.existing_ids)} 条词条（耗时 {self.preload_ms}ms）"
        )

        total_imported = 0
        total_updated = 0
        total_skipped = 0
        total_failed = 0
        total_scanned = 0

        # Queue entries: (dir_id, MojiFolder or None, target_deck_name)
        folder_queue: typing.Deque[Tuple[str, Optional[MojiFolder], str]] = deque()
        folder_queue.append((self.dir_id, None, self.deck_name))
        visited_folders: Set[str] = {self.dir_id}

        stop_threshold = INCREMENTAL_STOP_THRESHOLD if self.incremental_sync else 0

        try:
            while folder_queue:
                if self.is_interrupted():
                    self.log_signal.emit("同步已被用户停止。")
                    break

                cur_dir_id, cur_folder, target_deck = folder_queue.popleft()
                folder_label = cur_folder.title if cur_folder else (cur_dir_id or "收藏夹根目录")
                self.log_signal.emit(f"▶ 处理目录：{folder_label} -> 牌组：{target_deck}")

                for page_idx, total_page, items in self.moji_server.iter_folder_pages(
                    cur_dir_id,
                    self.should_skip,
                    moji_folder=cur_folder,
                    stop_after_consecutive_skips=stop_threshold,
                ):
                    if self.is_interrupted():
                        raise MojiInterruptedError("Sync interrupted")

                    page_new_words: List[MojiWord] = []
                    page_update_words: List[MojiWord] = []
                    page_skipped = 0
                    page_invalid = 0
                    seen_in_page: Set[str] = set()

                    for item in items:
                        r = item.result_value
                        if item.invalid:
                            page_invalid += 1
                            if item.error:
                                total_failed += 1
                                self.log_signal.emit(
                                    f"  [跳过异常] {item.target_id} {item.title}: {item.error}"
                                )
                            continue
                        if item.skipped:
                            page_skipped += 1
                            total_skipped += 1
                            total_scanned += 1
                            continue
                        if isinstance(r, MojiFolder):
                            if self.recursion and r.target_id not in visited_folders:
                                visited_folders.add(r.target_id)
                                next_deck = (
                                    f"{target_deck}::{self._sanitize_deck_segment(r.title)}"
                                    if self.use_subdecks
                                    else self.deck_name
                                )
                                folder_queue.append((r.target_id, r, next_deck))
                        elif isinstance(r, MojiWord):
                            total_scanned += 1
                            if r.target_id in seen_in_page:
                                continue
                            seen_in_page.add(r.target_id)
                            if r.target_id in self.existing_ids:
                                if self.update_existing:
                                    page_update_words.append(r)
                                else:
                                    page_skipped += 1
                                    total_skipped += 1
                            else:
                                page_new_words.append(r)

                    # Concurrently fetch TTS and user notes for this page's words
                    new_enrichments = self.moji_server.enrich_words_batch(
                        page_new_words,
                        media_dir=self.media_dir,
                        fetch_tts=self.sync_tts,
                        force_tts=False,
                        fetch_note=self.sync_note,
                    )
                    update_enrichments = self.moji_server.enrich_words_batch(
                        page_update_words,
                        media_dir=self.media_dir,
                        fetch_tts="sound" in self.update_existing,
                        force_tts="sound" in self.update_existing,
                        fetch_note="note" in self.update_existing,
                    )

                    if self.is_interrupted():
                        raise MojiInterruptedError("Sync interrupted")

                    # Commit batch to Anki on the main Qt thread
                    added, updated, failed, errs = self._commit_to_anki(
                        target_deck, new_enrichments, update_enrichments
                    )
                    for enr in new_enrichments:
                        self.existing_ids.add(enr.word.target_id)
                        if enr.tts_error:
                            self.log_signal.emit(
                                f"  [音频提示] {enr.word.title}: {enr.tts_error}（已保留词条）"
                            )
                    for err_line in errs:
                        self.log_signal.emit(f"  [写入异常] {err_line}")

                    total_imported += added
                    total_updated += updated
                    total_failed += failed

                    elapsed = time.monotonic() - start_time
                    page_desc = f"{page_idx}/{total_page}" if total_page > 0 else f"第{page_idx}页"
                    status = (
                        f"目录 {folder_label} ({page_desc}) | "
                        f"新增 {total_imported} | 更新 {total_updated} | "
                        f"跳过 {total_skipped} | 失败 {total_failed} | {elapsed:.1f}s"
                    )
                    self.progress_signal.emit(page_idx, total_page, status)

                    if added > 0 or updated > 0:
                        titles_preview = "、".join(
                            (e.word.title or e.word.spell)
                            for e in (new_enrichments[:5] + update_enrichments[:5])
                        )
                        more = " 等" if (len(new_enrichments) + len(update_enrichments)) > 5 else ""
                        self.log_signal.emit(
                            f"  [{page_desc}] 新增 {added}，更新 {updated}，跳过 {page_skipped}：{titles_preview}{more}"
                        )
                    else:
                        self.log_signal.emit(
                            f"  [{page_desc}] 跳过 {page_skipped} 条已存在词条"
                            + (f"（忽略 {page_invalid} 条无效）" if page_invalid else "")
                        )

        except MojiInterruptedError:
            self.log_signal.emit("同步已停止。")
        except MojiAuthError as e:
            self.log_signal.emit(f"认证失败：{e}")
            self.auth_expired_signal.emit(str(e))
        except Exception as e:
            self.log_signal.emit(f"同步出现错误：{e}")
            common.get_logger().exception("执行出现错误")

        elapsed = time.monotonic() - start_time
        summary = (
            f"同步结束（耗时 {elapsed:.1f}s）：共新增 {total_imported} 个，"
            f"更新 {total_updated} 个，跳过 {total_skipped} 个，失败 {total_failed} 个"
        )
        self.progress_signal.emit(100, 100, summary)
        self.log_signal.emit(summary)


def activate_import(moji_server: MojiServer):
    if not login_if_need(moji_server, parent=mw):
        return

    import_window = ImportWindow(moji_server, parent=mw)
    import_window.exec()


def login_if_need(moji_server: MojiServer, parent=None) -> bool:
    if moji_server.session_valid():
        return True

    # Try restoring cached session token from config.json first
    config = anki.get_config()
    moji_server.restore_session(
        session_token=config.get("session_token"),
        session_token_ts=config.get("session_token_ts"),
        username=config.get("username"),
        password=config.get("password"),
    )
    if moji_server.session_valid():
        return True

    login_window = LoginWindow(moji_server, parent=parent)
    login_window.exec()

    return moji_server.session_valid()


class UpdateWindow(QDialog):
    fetched_signal = pyqtSignal(object, object, str)
    display_signal = pyqtSignal(str)

    def __init__(self, parent, moji_server: MojiServer, note) -> None:
        super().__init__(parent)
        self.moji_server = moji_server
        self.note = note
        self._op_changes = None

        self.label_display = QLabel("准备更新...")
        main_layout = QVBoxLayout()
        main_layout.addWidget(self.label_display)
        self.setLayout(main_layout)
        self.setMinimumWidth(320)
        self.setMinimumHeight(70)
        self.setWindowTitle("更新词条")

        self.fetched_signal.connect(self._on_fetched)
        self.display_signal.connect(self.change_display)

        # Read note fields & media_dir strictly on main thread before spawning worker
        title = note["title"] if "title" in note else ""
        target_id = note["target_id"] if "target_id" in note else ""
        raw_type = note["target_type"] if "target_type" in note else ""
        media_dir = storage.get_media_dir()

        try:
            target_type = int(raw_type)
        except (ValueError, TypeError):
            self.label_display.setText(f"无法更新[{title}]：缺少有效的 target_type")
            self._update_thread = None
            QTimer.singleShot(1000, self.accept)
            return

        self._update_thread = UpdateThread(
            self,
            self.moji_server,
            title,
            target_id,
            target_type,
            media_dir,
            self.fetched_signal,
            self.display_signal,
        )
        self._update_thread.start()

    @pyqtSlot(str)
    def change_display(self, value: str):
        self.label_display.setText(value)

    @pyqtSlot(object, object, str)
    def _on_fetched(self, word: Optional[MojiWord], enrichment: Optional[WordEnrichment], err_msg: str):
        title = self.note["title"] if "title" in self.note else ""
        if err_msg or word is None:
            self.label_display.setText(err_msg or f"更新[{title}]失败")
        else:
            try:
                self._op_changes = operations.apply_note_update(
                    mw.col, self.note, word, ALL_UPDATE_FIELDS, enrichment
                )
                self.label_display.setText(f"更新[{title}]成功")
            except Exception as e:
                common.get_logger().exception("apply_note_update failed in UpdateWindow")
                self.label_display.setText(f"保存[{title}]失败: {e}")
        QTimer.singleShot(600, self.accept)

    @property
    def op_changes(self):
        return self._op_changes

    def closeEvent(self, a0: QCloseEvent) -> None:
        if self._update_thread and self._update_thread.isRunning():
            self._update_thread.wait(2000)
        super().closeEvent(a0)


class UpdateThread(QThread):
    def __init__(
        self,
        parent: QObject,
        moji_server: MojiServer,
        title: str,
        target_id: str,
        target_type: int,
        media_dir: str,
        fetched_signal,
        display_signal,
    ) -> None:
        super().__init__(parent)
        self.moji_server = moji_server
        self.title = title
        self.target_id = target_id
        self.target_type = target_type
        self.media_dir = media_dir
        self.fetched_signal = fetched_signal
        self.display_signal = display_signal

    def run(self) -> None:
        try:
            self.display_signal.emit(f"正在从 MOJi 获取[{self.title}]...")
            item = self.moji_server.get_one(self.title, self.target_id, self.target_type)
            if item.invalid or not isinstance(item.result_value, MojiWord):
                self.fetched_signal.emit(
                    None, None, f"更新[{self.title}]失败：{item.error or '未找到词条'}"
                )
                return
            word = item.result_value
            enrichment = operations.fetch_update_enrichment(
                self.moji_server, word, ALL_UPDATE_FIELDS, self.media_dir
            )
            self.fetched_signal.emit(word, enrichment, "")
        except Exception as e:
            common.get_logger().exception("更新失败")
            self.fetched_signal.emit(None, None, f"更新失败：{e}")
