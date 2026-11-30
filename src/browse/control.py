import hashlib
import subprocess
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, as_completed

from PyQt6.QtCore import Qt, QSize, QUrl, QTimer
from PyQt6.QtGui import QDesktopServices, QIcon, QColor, QPalette
from PyQt6.QtNetwork import QNetworkAccessManager
from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
    QListWidget, QListWidgetItem, QFrame, QMessageBox, QMenu,
    QSizePolicy, QStyle, QStyledItemDelegate, QStyleOptionViewItem,
)

from core import theme
from core import translate
from core.paths import IS_WIN, IS_MAC
from core.worker import Worker, _leaked_threads
from integration import modrinth, net as http
from ui.helpers import (
    s_popup_menu, s_glass_list, s_glass_btn_neutral,
    glass_accent, glass_soft, glass_border,
)
from browse.common import IconLoader
from browse.utils import (
    ICON_SIZE_ROW, make_placeholder, square_icon, square_icon_pixmap,
)


KIND_FOLDER = {
    "mod":          "mods",
    "resourcepack": "resourcepacks",
    "shader":       "shaderpacks",
}

KIND_PROJECT_TYPE = {
    "mod":          "mod",
    "resourcepack": "resourcepack",
    "shader":       "shader",
}

DOWNLOAD_WORKERS = 12
LOOKUP_WORKERS = 3


def _verify_installed(path, mc_version, kind, loader):
    from instances.migrate import verify_one
    if not verify_one(path, mc_version, kind, loader):
        return False
    if kind == "mod":
        return _jar_mc_ok(path, mc_version)
    return True


import json as _json
import re as _vre
import zipfile as _zip


def _vkey(v):
    v = str(v).split("+", 1)[0].strip()
    pre = None
    if "-" in v:
        v, pre = v.split("-", 1)
    nums = []
    for part in v.split("."):
        m = _vre.match(r"\d+", part)
        nums.append(int(m.group()) if m else 0)
    while len(nums) < 4:
        nums.append(0)
    return (tuple(nums), 0 if pre is not None else 1, pre or "")


def _cmp_one(ver, comp):
    comp = comp.strip()
    if not comp or comp == "*":
        return True
    m = _vre.match(r"^(>=|<=|>|<|=|\^|~)?\s*(.+)$", comp)
    op, tgt = m.group(1) or "=", m.group(2).strip()
    low = tgt.endswith("-")
    tgt = tgt.rstrip("-")
    if _vre.search(r"[xX*]", tgt):
        base = [p for p in tgt.split(".") if p not in ("x", "X", "*")]
        vp = str(ver).split("+", 1)[0].split("-", 1)[0].split(".")
        return vp[:len(base)] == base
    k_ver = _vkey(ver)
    k_tgt = _vkey(tgt)
    if low:
        k_tgt = (k_tgt[0], 0, "")
    if op == ">=":
        return k_ver >= k_tgt
    if op == "<=":
        return k_ver <= k_tgt
    if op == ">":
        return k_ver > k_tgt
    if op == "<":
        return k_ver < k_tgt
    if op == "^":
        up = list(k_tgt[0])
        up = (up[0] + 1, 0, 0, 0)
        return k_ver >= k_tgt and k_ver[0] < up
    if op == "~":
        t = k_tgt[0]
        up = (t[0], t[1] + 1, 0, 0)
        return k_ver >= k_tgt and k_ver[0] < up
    return k_ver[0] == k_tgt[0]


def _pred_match(pred, ver):
    try:
        if pred is None:
            return True
        preds = pred if isinstance(pred, list) else [pred]
        for p in preds:
            if not isinstance(p, str):
                return True
            if all(_cmp_one(ver, c) for c in p.split()):
                return True
        return False
    except Exception:  # noqa: BLE001
        return True


def _read_mod_json(path):
    try:
        with _zip.ZipFile(path) as z:
            names = z.namelist()
            if "fabric.mod.json" in names:
                return "fabric", _json.loads(
                    z.read("fabric.mod.json").decode("utf-8", "replace"),
                    strict=False)
            if "quilt.mod.json" in names:
                return "quilt", _json.loads(
                    z.read("quilt.mod.json").decode("utf-8", "replace"),
                    strict=False)
    except Exception:  # noqa: BLE001
        pass
    return None, None


def _jar_mc_ok(path, mc_version):
    try:
        kind, d = _read_mod_json(path)
        if not d or not mc_version:
            return True
        if kind == "fabric":
            return _pred_match((d.get("depends") or {}).get("minecraft"),
                               mc_version)
        ql = d.get("quilt_loader") or {}
        for dep in ql.get("depends") or []:
            if isinstance(dep, dict) and dep.get("id") == "minecraft":
                return _pred_match(dep.get("versions"), mc_version)
        return True
    except Exception:  # noqa: BLE001
        return True


def _mod_info(mods_dir):
    info = {}
    for f in mods_dir.iterdir():
        if not (f.is_file() and f.suffix.lower() == ".jar"):
            continue
        kind, d = _read_mod_json(f)
        if kind != "fabric" or not d or not d.get("id"):
            continue
        info[d["id"]] = (str(d.get("version", "")), d.get("name") or d["id"],
                         d, f)
    return info


def _scan_conflicts(mods_dir):
    info = _mod_info(mods_dir)
    out = []
    for mid, (ver, name, d, path) in info.items():
        for dep, pred in (d.get("breaks") or {}).items():
            if dep in info and _pred_match(pred, info[dep][0]):
                out.append({"msg": f"{name} {ver} is incompatible with "
                                   f"{info[dep][1]} {info[dep][0]}",
                            "culprit": path})
        for dep, pred in (d.get("depends") or {}).items():
            if dep in ("minecraft", "fabricloader", "java"):
                continue
            if dep in info and not _pred_match(pred, info[dep][0]):
                out.append({"msg": f"{name} {ver} needs {dep} {pred}, "
                                   f"found {info[dep][0]}",
                            "culprit": path})
    return out


def _candidate_ok(new_d, own_id, info, mc_version):
    if not _pred_match((new_d.get("depends") or {}).get("minecraft"),
                       mc_version):
        return False
    new_ver = str(new_d.get("version", ""))
    for dep, pred in (new_d.get("breaks") or {}).items():
        if dep != own_id and dep in info and _pred_match(pred, info[dep][0]):
            return False
    for dep, pred in (new_d.get("depends") or {}).items():
        if dep in ("minecraft", "fabricloader", "java"):
            continue
        if dep != own_id and dep in info and not _pred_match(
                pred, info[dep][0]):
            return False
    for oid, (_v, _n, od, _p) in info.items():
        if oid == own_id:
            continue
        br = (od.get("breaks") or {}).get(own_id)
        if br is not None and _pred_match(br, new_ver):
            return False
        dp = (od.get("depends") or {}).get(own_id)
        if dp is not None and not _pred_match(dp, new_ver):
            return False
    return True


_ONLINE_CACHE = {"t": 0.0, "ok": False}


def _is_online(max_age=5.0):
    import time
    from core.paths import MODRINTH_API
    now = time.time()
    if now - _ONLINE_CACHE["t"] < max_age:
        return _ONLINE_CACHE["ok"]
    ok = False
    try:
        r = modrinth._s().get(f"{MODRINTH_API}/tag/loader", timeout=4)
        ok = r is not None and r.status_code < 500
    except Exception:  # noqa: BLE001
        ok = False
    _ONLINE_CACHE["t"] = now
    _ONLINE_CACHE["ok"] = ok
    return ok


def _kind_label(kind):
    return translate.t(f"kind.{kind}")


class _NoDimDelegate(QStyledItemDelegate):
    def paint(self, painter, option, index):
        option.state |= QStyle.StateFlag.State_Active
        option.state &= ~QStyle.StateFlag.State_HasFocus
        super().paint(painter, option, index)


class ControlTab(QWidget):
    ROW_HEIGHT = 64

    def __init__(self, parent, profile, log_fn, kind):
        super().__init__(parent)
        self.profile = profile
        self.log_fn = log_fn
        self.kind = kind
        self.folder = KIND_FOLDER[kind]
        self.label = _kind_label(kind)

        self._mods = {}
        self._sync_running = False
        self._active_workers = set()
        self._rows = {}
        self._pending_rerender = False
        self._deleted = False
        self._summary_lbl = None
        self._resolve_worker = None

        self._nam = QNetworkAccessManager(self)
        self.icon_loader = IconLoader(self, nam=self._nam)
        try:
            self.icon_loader.icon_ready.connect(self._on_icon_ready)
        except Exception:  # noqa: BLE001, S110
            pass

        self._build_ui()
        self._summary_lbl = self.summary
        self.rescan()

    def showEvent(self, event):
        super().showEvent(event)
        QTimer.singleShot(0, self._cull_visible)
        QTimer.singleShot(0, self._ensure_resolved)

    def refresh_from_disk(self):
        try:
            if self._deleted:
                return
            self.rescan()
            self._ensure_resolved()
        except RuntimeError:  # noqa: BLE001, S110
            pass

    def _ensure_resolved(self):
        try:
            if self._deleted:
                return
            if self._resolve_worker is not None:
                return
            unresolved = []
            for path, entry in self._mods.items():
                if entry.get("status") in ("", None, "unchecked"):
                    unresolved.append(path)
            if not unresolved:
                return

            for path in unresolved:
                entry = self._mods.get(path)
                if entry is not None:
                    entry["status"] = "checking"
            self._rerender()
            self._update_summary()

            paths = list(unresolved)
            mv = self.profile.version
            ld = (self.profile.loader or "vanilla").lower()
            kind = self.kind
            profile = self.profile

            def task(log, progress, progress_end):
                from integration import modrinth as _m
                result = _m.resolve_mods_parallel(
                    paths, mv, kind,
                    ld if kind == "mod" else None,
                    workers=LOOKUP_WORKERS)
                try:
                    m = getattr(profile, "mods_meta", {}) or {}
                    m.update(result)
                    profile.mods_meta = m
                    profile.save()
                except Exception:  # noqa: BLE001, S110
                    pass
                return result

            w = Worker(task)
            w.log.connect(self.log_fn,
                          Qt.ConnectionType.QueuedConnection)
            self._track(w, on_done=self._on_resolved)
            self._resolve_worker = w
            w.start()
        except RuntimeError:  # noqa: BLE001, S110
            pass

    def _on_resolved(self, result):
        try:
            if self._deleted:
                return
            self._resolve_worker = None
            if isinstance(result, dict):
                for entry in self._mods.values():
                    r = result.get(entry["filename"])
                    if not r:
                        continue
                    entry["project_id"] = (
                        r.get("project_id") or entry["project_id"])
                    entry["title"] = (
                        r.get("title") or entry["title"])
                    entry["author"] = (
                        r.get("author") or entry["author"])
                    entry["current_ver"] = (
                        r.get("version_number") or entry["current_ver"])
                    entry["latest_ver"] = (
                        r.get("latest_version") or entry["latest_ver"])
                    entry["url"] = (
                        r.get("latest_url") or entry["url"])
                    entry["target_name"] = (
                        r.get("latest_filename") or entry["target_name"])
                    entry["status"] = (
                        r.get("status") or entry["status"])
                    pid = entry.get("project_id")
                    if pid and entry.get("icon_pixmap") is None:
                        try:
                            self.icon_loader.request(pid)
                        except RuntimeError:  # noqa: BLE001, S110
                            pass
            if self.kind == "mod":
                for p_, e_ in self._mods.items():
                    if (e_.get("status") in ("up-to-date", "update-available")
                            and not _jar_mc_ok(Path(p_),
                                               self.profile.version)):
                        e_["status"] = "incompatible"
            self._rerender()
            self._update_summary()
            QTimer.singleShot(0, self._ensure_resolved)
        except RuntimeError:  # noqa: BLE001, S110
            pass

    def _build_ui(self):
        v = QVBoxLayout(self)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(6)

        top = QHBoxLayout()
        top.setSpacing(6)

        self.summary = QLabel("…")
        self.summary.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.summary.setAttribute(
            Qt.WidgetAttribute.WA_MacShowFocusRect, False)
        self.summary.setStyleSheet(
            f"color:{theme.GRAY};font-size:9pt;background:transparent;"
            f"outline:none;")
        self.summary.setSizePolicy(QSizePolicy.Policy.Expanding,
                                   QSizePolicy.Policy.Preferred)
        top.addWidget(self.summary, 1)

        self.sync_all_btn = QPushButton(translate.t("btn.sync_all"))
        self.sync_all_btn.setMinimumWidth(160)
        self.sync_all_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.sync_all_btn.setSizePolicy(QSizePolicy.Policy.Preferred,
                                        QSizePolicy.Policy.Fixed)
        self.sync_all_btn.setAutoDefault(False)
        self.sync_all_btn.setDefault(False)

        self.sync_all_btn.setStyleSheet(
            f"QPushButton{{background:{glass_accent(180)};"
            f"color:{theme.on_accent()};"
            f"padding:8px 20px;font-weight:bold;min-width:160px;"
            f"border:1px solid {glass_accent(220)};border-radius:0px;"
            f"outline:none;}}"
            f"QPushButton:focus{{outline:none;}}"
            f"QPushButton:hover{{background:{glass_accent(230)};}}"
            f"QPushButton:disabled{{background:{glass_soft(80)};"
            f"color:{theme.GRAY};border:1px solid {glass_border(30)};}}")
        self.sync_all_btn.clicked.connect(self.synchronize_all)
        top.addWidget(self.sync_all_btn)

        v.addLayout(top)

        self.list = QListWidget()
        self.list.setFrameShape(QFrame.Shape.NoFrame)
        self.list.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.list.viewport().setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.list.viewport().setAutoFillBackground(False)
        self.list.setAttribute(Qt.WidgetAttribute.WA_MacShowFocusRect, False)
        self.list.setSelectionMode(
            QListWidget.SelectionMode.ExtendedSelection)
        self.list.setVerticalScrollMode(
            QListWidget.ScrollMode.ScrollPerPixel)
        self.list.setIconSize(QSize(ICON_SIZE_ROW, ICON_SIZE_ROW))
        self.list.setContextMenuPolicy(
            Qt.ContextMenuPolicy.CustomContextMenu)
        self.list.customContextMenuRequested.connect(self._on_ctx)

        self.list.setStyleSheet(
            f"QListWidget{{background:transparent;color:{theme.FG};"
            f"padding:0;border:none;border-radius:0px;outline:0}}"
            f"QListWidget:focus{{outline:none;}}"
            f"QListWidget::item{{padding:0;outline:none;"
            f"border-radius:0px;}}"
            f"QListWidget::item:focus{{outline:none;"
            f"background:transparent;}}"
            f"QListWidget::item:selected{{background:{glass_accent(90)};"
            f"outline:none;}}"
            f"QListWidget::item:hover{{background:{glass_soft(140)};"
            f"outline:none;}}"
        )

        pal = self.list.palette()
        pal.setColor(QPalette.ColorGroup.Inactive,
                     QPalette.ColorRole.Highlight, QColor(theme.ACCENT))
        pal.setColor(QPalette.ColorGroup.Inactive,
                     QPalette.ColorRole.HighlightedText, QColor(theme.FG))
        self.list.setPalette(pal)
        self.list.setItemDelegate(_NoDimDelegate(self.list))

        self.list.verticalScrollBar().valueChanged.connect(
            self._cull_visible)
        v.addWidget(self.list, 1)

    def restyle(self):
        try:
            if self._deleted:
                return
            self.summary.setStyleSheet(
                f"color:{theme.GRAY};font-size:9pt;"
                f"background:transparent;outline:none;")
            self.sync_all_btn.setStyleSheet(
                f"QPushButton{{background:{glass_accent(180)};"
                f"color:{theme.on_accent()};"
                f"padding:8px 20px;font-weight:bold;min-width:160px;"
                f"border:1px solid {glass_accent(220)};border-radius:0px;"
                f"outline:none;}}"
                f"QPushButton:focus{{outline:none;}}"
                f"QPushButton:hover{{background:{glass_accent(230)};}}"
                f"QPushButton:disabled{{background:{glass_soft(80)};"
                f"color:{theme.GRAY};border:1px solid {glass_border(30)};}}")

            self.list.setStyleSheet(
                f"QListWidget{{background:transparent;color:{theme.FG};"
                f"padding:0;border:none;border-radius:0px;outline:0}}"
                f"QListWidget:focus{{outline:none;}}"
                f"QListWidget::item{{padding:0;outline:none;"
                f"border-radius:0px;}}"
                f"QListWidget::item:focus{{outline:none;"
                f"background:transparent;}}"
                f"QListWidget::item:selected{{background:{glass_accent(90)};"
                f"outline:none;}}"
                f"QListWidget::item:hover{{background:{glass_soft(140)};"
                f"outline:none;}}"
            )

            pal = self.list.palette()
            pal.setColor(QPalette.ColorGroup.Inactive,
                         QPalette.ColorRole.Highlight,
                         QColor(theme.ACCENT))
            pal.setColor(QPalette.ColorGroup.Inactive,
                         QPalette.ColorRole.HighlightedText,
                         QColor(theme.FG))
            self.list.setPalette(pal)

            self.list.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            self.list.viewport().setFocusPolicy(Qt.FocusPolicy.NoFocus)
            self.list.setAttribute(
                Qt.WidgetAttribute.WA_MacShowFocusRect, False)
            self._rerender()
        except RuntimeError:  # noqa: BLE001, S110
            pass

    def _track(self, w, on_done=None):
        try:
            self._active_workers.add(w)
            if on_done is not None:
                w.done.connect(on_done, Qt.ConnectionType.QueuedConnection)
            w.finished.connect(
                lambda: self._active_workers.discard(w))
        except RuntimeError:  # noqa: BLE001, S110
            pass

    def shutdown(self):
        try:
            if self._deleted:
                return
            self._deleted = True
            try:
                self.icon_loader.icon_ready.disconnect()
            except Exception:  # noqa: BLE001, S110
                pass
            try:
                self.icon_loader.setParent(None)
                self.icon_loader.deleteLater()
            except Exception:  # noqa: BLE001, S110
                pass
            self._pending_rerender = False
            for w in list(self._active_workers):
                try:
                    try:
                        w.log.disconnect()
                        w.done.disconnect()
                        w.progress.disconnect()
                        w.progress_end.disconnect()
                    except Exception:  # noqa: BLE001, S110
                        pass
                    w.quit()
                    if not w.wait(200):
                        _leaked_threads.append(w)
                except Exception:  # noqa: BLE001, S110
                    pass
            self._active_workers.clear()
            self._sync_running = False
        except RuntimeError:  # noqa: BLE001, S110
            pass

    def closeEvent(self, event):
        try:
            self.shutdown()
        except Exception:  # noqa: BLE001, S110
            pass
        super().closeEvent(event)

    def rescan(self):
        try:
            if self._deleted:
                return
            prev_icons = {
                p: e.get("icon_pixmap")
                for p, e in self._mods.items()
                if e.get("icon_pixmap") is not None
            }
            meta = getattr(self.profile, "mods_meta", {}) or {}
            self._mods = {}
            self._rows.clear()
            mods_dir = self.profile.dir / self.folder
            mods_dir.mkdir(parents=True, exist_ok=True)
            files = sorted(
                [f for f in mods_dir.iterdir()
                 if f.is_file() and f.suffix.lower() in (".jar", ".zip")],
                key=lambda f: f.name.lower())
            for f in files:
                key = str(f)
                m = meta.get(f.name, {}) or {}
                entry = {
                    "filename": f.name,
                    "project_id": m.get("project_id"),
                    "title": m.get("title") or f.stem,
                    "author": m.get("author", ""),
                    "current_ver": m.get("version_number", ""),
                    "latest_ver": m.get("latest_version", ""),
                    "url": m.get("latest_url", ""),
                    "target_name": m.get("latest_filename", f.name),
                    "status": m.get("status", "unchecked"),
                    "busy": False,
                    "icon_pixmap": prev_icons.get(key),
                }
                if (self.kind == "mod"
                        and entry["status"] in ("up-to-date",
                                                "update-available")
                        and not _jar_mc_ok(f, self.profile.version)):
                    entry["status"] = "incompatible"
                self._mods[key] = entry
            self._rerender()
            self._update_summary()
            for entry in self._mods.values():
                pid = entry.get("project_id")
                if pid and entry.get("icon_pixmap") is None:
                    try:
                        self.icon_loader.request(pid)
                    except RuntimeError:  # noqa: BLE001, S110
                        break
        except RuntimeError:  # noqa: BLE001, S110
            pass

    def synchronize_all(self):
        try:
            if self._deleted:
                return
            entries = [(p, m) for p, m in self._mods.items()
                       if not m["busy"]]
            if not entries:
                QMessageBox.information(
                    self, translate.t("control.nothing"),
                    translate.t("control.no_items", label=self.label))
                return
            if QMessageBox.question(
                self,
                translate.t("control.confirm_sync_title",
                            label=self.label),
                translate.t("control.confirm_sync",
                            n=len(entries), label=self.label,
                            version=self.profile.version),
            ) != QMessageBox.StandardButton.Yes:
                return

            self._sync_running = True
            try:
                self.log_fn("info", f"Synchronizing {len(entries)} "
                            f"{self.label} for {self.profile.version}...")
            except Exception:  # noqa: BLE001, S110
                pass
            for _, entry in entries:
                entry["busy"] = True
                if entry["status"] == "unchecked":
                    entry["status"] = "checking"
            self._rerender()
            self._update_summary()

            w = Worker(self._sync_all_task, entries)
            w.log.connect(self.log_fn,
                          Qt.ConnectionType.QueuedConnection)
            w.progress.connect(
                lambda *a: self._on_sync_progress(*a),
                Qt.ConnectionType.QueuedConnection)
            w.progress_end.connect(
                lambda: self.log_fn("progress_end", None),
                Qt.ConnectionType.QueuedConnection)
            self._track(w, on_done=self._sync_all_done)
            w.start()
        except RuntimeError:  # noqa: BLE001, S110
            pass

    def _on_sync_progress(self, label, cur, total, extra, speed):
        try:
            if self._deleted:
                return
            self.summary.setText(f"{label} {cur}/{total}")
            self.log_fn("progress", (label, cur, total, "", ""))
        except RuntimeError:  # noqa: BLE001, S110
            pass

    def _sync_all_task(self, entries, log, progress, progress_end):
        mods_dir = self.profile.dir / self.folder
        loader = (self.profile.loader or "vanilla").lower()
        mc_version = self.profile.version
        kind = self.kind

        if not _is_online(max_age=0):
            log("warn", "No connection to Modrinth - sync cancelled, "
                "nothing was changed or removed.")
            for _p, e in entries:
                e["busy"] = False
                if e.get("status") == "checking":
                    e["status"] = "unchecked"
            return None

        remaining = [(p, e) for p, e in entries if Path(p).exists()]

        need_resolve = list(remaining)

        if need_resolve:
            progress("resolving", 0, len(need_resolve), "", "")
            paths_only = [p for p, _ in need_resolve]
            try:
                from integration import modrinth as _m
                meta = _m.resolve_mods_parallel(
                    paths_only, mc_version, kind,
                    loader if kind == "mod" else None,
                    workers=LOOKUP_WORKERS,
                    progress=lambda d, t: progress(
                        "checking", d, t, "", ""))
                for path, entry in need_resolve:
                    r = meta.get(entry["filename"])
                    if not r:
                        entry["status"] = "error"
                        continue
                    entry["project_id"] = (
                        r.get("project_id") or entry["project_id"])
                    entry["title"] = (
                        r.get("title") or entry["title"])
                    entry["author"] = (
                        r.get("author") or entry["author"])
                    entry["current_ver"] = (
                        r.get("version_number") or entry["current_ver"])
                    entry["latest_ver"] = r.get("latest_version", "")
                    entry["url"] = r.get("latest_url", "")
                    entry["target_name"] = (
                        r.get("latest_filename") or entry["filename"])
                    entry["status"] = (
                        r.get("status") or entry["status"])
            except Exception as e:  # noqa: BLE001
                log("error", str(e))
            progress_end()

        to_download = []
        for path, entry in remaining:
            if not entry.get("url") or not entry.get("target_name"):
                entry["busy"] = False
                if entry.get("status") == "update-available":
                    entry["status"] = "no-update-available"
                continue
            if (entry["current_ver"] == entry["latest_ver"]
                    and entry["current_ver"]):
                if kind == "mod" and not _jar_mc_ok(Path(path), mc_version):
                    entry["status"] = "no-update-available"
                else:
                    entry["status"] = "up-to-date"
                entry["busy"] = False
                continue
            to_download.append((path, entry))

        total = len(to_download)
        if not total:
            progress_end()
            self._quarantine_leftovers(remaining, mc_version, kind,
                                       loader, log)
            self._report_conflicts(mods_dir, kind, log, mc_version, loader)
            return 0

        groups = {}
        for item in to_download:
            groups.setdefault(item[1]["target_name"].lower(), []).append(item)
        group_list = list(groups.values())
        total = len(group_list)

        progress("syncing", 0, total, "", "")
        synced = 0
        done_count = 0

        def one_download(group):
            import threading
            path, entry = group[0]
            target = mods_dir / entry["target_name"]
            tmp = target.with_name(
                f"{target.name}.{threading.get_ident()}.part")
            log("info", translate.t(
                "console.installing", title=entry["title"]))
            try:
                have = (target.exists()
                        and _verify_installed(target, mc_version, kind,
                                              loader))
                if not have:
                    with http.stream("GET", entry["url"]) as r:
                        r.raise_for_status()
                        with open(tmp, "wb") as f:
                            for chunk in r.iter_bytes(65536):
                                f.write(chunk)
                    if not _verify_installed(tmp, mc_version, kind, loader):
                        try:
                            tmp.unlink()
                        except Exception:  # noqa: BLE001, S110
                            pass
                        for _p, e in group:
                            e["status"] = "no-update-available"
                            e["busy"] = False
                        log("warn", translate.t(
                            "console.removed_incompat",
                            name=entry["target_name"], version=mc_version))
                        return False, entry
                    tmp.replace(target)
                for i, (old_path, e) in enumerate(group):
                    old = Path(old_path)
                    try:
                        if old.exists() and old.resolve() != target.resolve():
                            old.unlink()
                    except Exception as ex_:  # noqa: BLE001
                        log("warn", str(ex_))
                    e["busy"] = False
                    if i == 0:
                        e["status"] = "up-to-date"
                        e["current_ver"] = e["latest_ver"]
                        e["filename"] = target.name
                    else:
                        e["status"] = "removed"
                return True, entry
            except Exception as e:  # noqa: BLE001
                log("error", str(e))
                for _p, en in group:
                    en["status"] = "error"
                    en["busy"] = False
                try:
                    if tmp.exists():
                        tmp.unlink()
                except Exception:  # noqa: BLE001, S110
                    pass
                return False, entry

        with ThreadPoolExecutor(max_workers=DOWNLOAD_WORKERS) as ex:
            futures = [ex.submit(one_download, g) for g in group_list]
            for fut in as_completed(futures):
                ok, entry = fut.result()
                if ok:
                    synced += 1
                done_count += 1
                progress("syncing", done_count, total,
                         entry["filename"], "")

        progress_end()
        self._quarantine_leftovers(remaining, mc_version, kind, loader, log)
        self._report_conflicts(mods_dir, kind, log, mc_version, loader)
        return synced

    def _report_conflicts(self, mods_dir, kind, log, mc_version=None,
                          loader=None):
        if kind != "mod":
            return
        try:
            if mc_version and _is_online(max_age=0):
                self._auto_fix_conflicts(mods_dir, mc_version, loader, log)
            for c in _scan_conflicts(mods_dir):
                log("warn", "Conflict: " + c["msg"])
        except Exception:  # noqa: BLE001, S110
            pass

    def _auto_fix_conflicts(self, mods_dir, mc_version, loader, log):
        tried = set()
        for _round in range(4):
            conflicts = [c for c in _scan_conflicts(mods_dir)
                         if c["culprit"] not in tried]
            if not conflicts:
                return
            c = conflicts[0]
            tried.add(c["culprit"])
            if self._fix_conflict(c, mods_dir, mc_version, loader, log):
                tried.clear()

    def _fix_conflict(self, c, mods_dir, mc_version, loader, log):
        culprit = c["culprit"]
        entry = None
        for p_, e_ in self._mods.items():
            if Path(p_) == culprit or e_.get("filename") == culprit.name:
                entry = e_
                break
        pid = entry.get("project_id") if entry else None
        if not pid:
            try:
                import hashlib as _h
                sha1 = _h.sha1(culprit.read_bytes()).hexdigest()
                pi = modrinth.project_from_hash(sha1)
                pid = pi.get("project_id") if pi else None
            except Exception:  # noqa: BLE001
                pid = None
            if entry is None:
                entry = {}
        if not pid:
            log("warn", f"Cannot identify {culprit.name} on Modrinth.")
            return False
        log("info", f"Conflict: {c['msg']} - looking for a fitting version...")
        info = _mod_info(mods_dir)
        own_id = None
        for mid, v in info.items():
            if v[3] == culprit:
                own_id = mid
        if own_id is None:
            return False
        versions = modrinth.list_versions(pid)
        cands = [v for v in versions
                 if modrinth._version_compatible(v, mc_version, "mod",
                                                 loader)]
        checked = 0
        for v in cands:
            prim = modrinth._primary_file(v)
            if not prim or prim["filename"] == culprit.name:
                continue
            if checked >= 8:
                break
            checked += 1
            tmp = mods_dir / (prim["filename"] + ".fix.part")
            try:
                with http.stream("GET", prim["url"]) as r:
                    r.raise_for_status()
                    with open(tmp, "wb") as f:
                        for chunk in r.iter_bytes(65536):
                            f.write(chunk)
                _k, nd = _read_mod_json(tmp)
                if not nd or not _candidate_ok(nd, own_id, info, mc_version):
                    tmp.unlink()
                    continue
                target = mods_dir / prim["filename"]
                tmp.replace(target)
                if culprit.exists() and culprit != target:
                    culprit.unlink()
                entry["filename"] = target.name
                entry["current_ver"] = v.get("version_number", "")
                log("ok", f"Fixed: replaced {culprit.name} with "
                    f"{target.name}")
                return True
            except Exception as e:  # noqa: BLE001
                log("error", str(e))
                try:
                    if tmp.exists():
                        tmp.unlink()
                except Exception:  # noqa: BLE001, S110
                    pass
        log("warn", f"No fitting version of {culprit.name} found.")
        return False

    def _quarantine_leftovers(self, remaining, mc_version, kind, loader, log):
        import shutil
        qdir = self.profile.dir / f"{self.folder}_incompatible"
        for path, entry in remaining:
            p = Path(path)
            if not p.exists():
                continue
            if entry.get("status") not in ("no-update-available",
                                           "not-on-modrinth"):
                continue
            if _verify_installed(p, mc_version, kind, loader):
                continue
            if not _is_online(max_age=0):
                continue
            try:
                qdir.mkdir(parents=True, exist_ok=True)
                dest = qdir / p.name
                n = 1
                while dest.exists():
                    dest = qdir / f"{p.stem}.{n}{p.suffix}"
                    n += 1
                shutil.move(str(p), str(dest))
                entry["status"] = "removed"
                entry["busy"] = False
                log("warn", f"{entry['filename']}: no version for "
                    f"{mc_version} - moved to {qdir.name}/ (not deleted)")
            except Exception as e:  # noqa: BLE001
                log("error", str(e))

    def _sync_all_done(self, synced):
        try:
            if self._deleted:
                return
            self._sync_running = False
            self._rerender()
            if synced is not None:
                self.log_fn("ok", translate.t(
                    "console.sync_done", n=synced, label=self.label))
            for entry in self._mods.values():
                pid = entry.get("project_id")
                if pid and entry.get("icon_pixmap") is None:
                    try:
                        self.icon_loader.request(pid)
                    except RuntimeError:  # noqa: BLE001, S110
                        break
            self._persist_meta()
            self._update_summary()
        except RuntimeError:  # noqa: BLE001, S110
            pass

    def _persist_meta(self):
        try:
            meta = {}
            for entry in self._mods.values():
                if entry.get("status") == "removed":
                    continue
                meta[entry["filename"]] = {
                    "project_id": entry.get("project_id"),
                    "title": entry.get("title", ""),
                    "author": entry.get("author", ""),
                    "version_number": entry.get("current_ver", ""),
                    "latest_version": entry.get("latest_ver", ""),
                    "latest_filename": entry.get("target_name", ""),
                    "latest_url": entry.get("url", ""),
                    "status": entry.get("status", "unchecked"),
                }
            self.profile.mods_meta = meta
            self.profile.save()
        except Exception:  # noqa: BLE001, S110
            pass

    def _delete_selected(self):
        try:
            if self._deleted:
                return
            items = self.list.selectedItems()
            if not items:
                return
            paths = self._sorted_paths()
            targets = []
            for it in items:
                idx = self.list.row(it)
                if 0 <= idx < len(paths):
                    targets.append(paths[idx])
            if not targets:
                return
            if len(targets) == 1:
                entry = self._mods.get(targets[0])
                label = entry["title"] if entry else "?"
                msg = translate.t("control.confirm_delete_one",
                                  title=label)
            else:
                msg = translate.t("control.confirm_delete_many",
                                  n=len(targets), label=self.label)
            if QMessageBox.question(
                self,
                translate.t("control.confirm_delete_title",
                            label=self.label),
                msg,
            ) != QMessageBox.StandardButton.Yes:
                return
            for path in targets:
                entry = self._mods.get(path)
                try:
                    Path(path).unlink()
                    if entry:
                        self.log_fn("warn", translate.t(
                            "console.deleted", title=entry["title"]))
                except Exception as e:  # noqa: BLE001
                    self.log_fn("error", translate.t(
                        "console.delete_failed", err=e))
                    continue
                try:
                    if entry:
                        self.profile.mods_meta.pop(
                            entry["filename"], None)
                except Exception:  # noqa: BLE001, S110
                    pass
                del self._mods[path]
            try:
                self.profile.save()
            except Exception:  # noqa: BLE001, S110
                pass
            self._rerender()
            self._update_summary()
        except RuntimeError:  # noqa: BLE001, S110
            pass

    def _on_ctx(self, pos):
        try:
            if self._deleted:
                return
            item = self.list.itemAt(pos)
            if item is None:
                return
            if not item.isSelected():
                self.list.clearSelection()
                item.setSelected(True)
            self.list.setCurrentItem(item)

            paths = self._sorted_paths()
            row = self.list.row(item)
            primary_path = paths[row] if 0 <= row < len(paths) else None
            primary = self._mods.get(primary_path) if primary_path else None

            m = QMenu(self)
            m.setStyleSheet(s_popup_menu())

            if primary and primary.get("project_id"):
                pid = primary["project_id"]
                m.addAction(
                    translate.t("control.menu_open_modrinth"),
                    lambda pid=pid: QDesktopServices.openUrl(
                        QUrl(f"https://modrinth.com/"
                             f"{KIND_PROJECT_TYPE[self.kind]}/{pid}")))

            m.addSeparator()
            if primary_path:
                m.addAction(
                    translate.t("control.menu_reveal"),
                    lambda p=primary_path: self._reveal(p))

            m.addSeparator()
            sel_count = len(self.list.selectedItems())
            del_label = (translate.t("btn.delete") if sel_count == 1
                         else f"{translate.t('btn.delete')} "
                              f"({sel_count})")
            del_act = m.addAction(del_label)
            del_act.triggered.connect(
                lambda _=False: self._delete_selected())

            m.exec(self.list.mapToGlobal(pos))
        except RuntimeError:  # noqa: BLE001, S110
            pass

    def _reveal(self, path):
        try:
            if self._deleted:
                return
            p = Path(path)
            folder = p.parent
            if IS_WIN:
                subprocess.Popen(["explorer", "/select,", str(p)])
            elif IS_MAC:
                subprocess.Popen(["open", "-R", str(p)])
            else:
                subprocess.Popen(["xdg-open", str(folder)])
        except Exception as e:  # noqa: BLE001
            try:
                self.log_fn("error", translate.t(
                    "console.reveal_failed", err=e))
            except Exception:  # noqa: BLE001, S110
                pass

    def _on_icon_ready(self, project_id, icon):
        try:
            if self._deleted:
                return
            pm = square_icon(icon, ICON_SIZE_ROW)
            if pm is None:
                return
            for path, entry in self._mods.items():
                if entry.get("project_id") == project_id:
                    entry["icon_pixmap"] = pm
                    row = self._rows.get(path)
                    if row is not None and hasattr(row, "_icon"):
                        row._icon.setPixmap(pm)
        except RuntimeError:  # noqa: BLE001, S110
            pass

    def _update_summary(self):
        try:
            if self._deleted:
                return
            lbl = self._summary_lbl
            if lbl is None:
                return
            total = len(self._mods)
            if total == 0:
                lbl.setText(translate.t(
                    "control.summary_empty", label=self.label))
                return
            lbl.setText(translate.t(
                "control.summary_count",
                n=total, label=self.label))
        except RuntimeError:  # noqa: BLE001, S110
            pass

    def _sorted_paths(self):
        return sorted(self._mods.keys(),
                      key=lambda p: self._mods[p]["filename"].lower())

    def _queue_rerender(self):
        try:
            if self._deleted:
                return
            if self._pending_rerender:
                return
            self._pending_rerender = True
            QTimer.singleShot(0, self._do_rerender)
        except RuntimeError:  # noqa: BLE001, S110
            pass

    def _do_rerender(self):
        try:
            if self._deleted:
                return
            self._pending_rerender = False
            self._rerender()
        except RuntimeError:  # noqa: BLE001, S110
            pass

    def _rerender(self):
        try:
            if self._deleted:
                return
            self.list.clear()
            self._rows.clear()
            paths = self._sorted_paths()
            self.list.setUpdatesEnabled(False)
            try:
                for path in paths:
                    it = QListWidgetItem()
                    it.setSizeHint(QSize(0, self.ROW_HEIGHT))
                    it.setData(Qt.ItemDataRole.UserRole, path)
                    self.list.addItem(it)
            finally:
                self.list.setUpdatesEnabled(True)
            QTimer.singleShot(0, self._cull_visible)
        except RuntimeError:  # noqa: BLE001, S110
            pass

    def _cull_visible(self, *_):
        try:
            if self._deleted:
                return
            if not self.list.count():
                return
            vp = self.list.viewport().rect()
            if vp.height() <= 0:
                QTimer.singleShot(30, self._cull_visible)
                return
            first = self.list.indexAt(vp.topLeft()).row()
            last = self.list.indexAt(vp.bottomLeft()).row()
            if first < 0:
                first = 0
            if last < 0:
                last = self.list.count() - 1
            first = max(0, first - 1)
            last = min(self.list.count() - 1, last + 1)

            paths = self._sorted_paths()
            for path in list(self._rows.keys()):
                try:
                    idx = paths.index(path)
                except ValueError:
                    continue
                if idx < first or idx > last:
                    it = self.list.item(idx)
                    if it is not None:
                        self.list.removeItemWidget(it)
                    w = self._rows.pop(path, None)
                    if w is not None:
                        w.deleteLater()

            for idx in range(first, last + 1):
                path = paths[idx]
                if path in self._rows:
                    continue
                entry = self._mods[path]
                row = self._make_row(path, entry)
                for _lbl in row.findChildren(QLabel):
                    _lbl.setFocusPolicy(Qt.FocusPolicy.NoFocus)
                    _lbl.setAttribute(
                        Qt.WidgetAttribute.WA_MacShowFocusRect, False)
                it = self.list.item(idx)
                if it is not None:
                    self.list.setItemWidget(it, row)
                    self._rows[path] = row
        except RuntimeError:  # noqa: BLE001, S110
            pass

    def _make_row(self, path, entry):
        row = QWidget()
        row.setStyleSheet(
            f"QWidget{{background:transparent;"
            f"outline:none;"
            f"}}")
        h = QHBoxLayout(row)
        h.setContentsMargins(8, 4, 8, 4)
        h.setSpacing(10)

        ic = QLabel()
        ic.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        ic.setAttribute(
            Qt.WidgetAttribute.WA_MacShowFocusRect, False)
        ic.setFixedSize(ICON_SIZE_ROW, ICON_SIZE_ROW)
        ic.setAlignment(Qt.AlignmentFlag.AlignCenter)
        cached = entry.get("icon_pixmap")
        if cached is not None and not cached.isNull():
            ic.setPixmap(cached)
        else:
            ph = make_placeholder(ICON_SIZE_ROW).pixmap(
                ICON_SIZE_ROW, ICON_SIZE_ROW)
            ic.setPixmap(square_icon_pixmap(ph, ICON_SIZE_ROW))

        ic_host = QWidget()
        ic_host.setStyleSheet("background:transparent;")
        ic_host.setFixedWidth(ICON_SIZE_ROW)
        ic_col = QVBoxLayout(ic_host)
        ic_col.setContentsMargins(0, 0, 0, 0)
        ic_col.setSpacing(0)
        ic_col.addStretch(1)
        ic_col.addWidget(ic, 0, Qt.AlignmentFlag.AlignHCenter)
        ic_col.addStretch(1)
        h.addWidget(ic_host, 0)
        row._icon = ic

        col = QVBoxLayout()
        col.setSpacing(1)
        title = QLabel(entry["title"] or entry["filename"])
        title.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        title.setAttribute(
            Qt.WidgetAttribute.WA_MacShowFocusRect, False)
        title.setStyleSheet(
            f"color:{theme.FG};font-weight:bold;font-size:10pt;"
            f"background:transparent;outline:none;")
        col.addWidget(title)

        ver = entry["current_ver"] or ""
        fn = entry["filename"] or ""
        if ver:
            sub_text = translate.t("control.row_filename_ver",
                                   filename=fn, ver=ver)
        else:
            sub_text = translate.t("control.row_filename", filename=fn)
        sub = QLabel(sub_text)
        sub.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        sub.setAttribute(
            Qt.WidgetAttribute.WA_MacShowFocusRect, False)
        sub.setStyleSheet(
            f"color:{theme.GRAY};font-size:9pt;background:transparent;"
            f"outline:none;")
        col.addWidget(sub)
        h.addLayout(col, 1)

        badge_text, badge_color = self._badge_for_status(entry["status"])
        if badge_text:
            badge = QLabel(badge_text)
            badge.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            badge.setAttribute(
                Qt.WidgetAttribute.WA_MacShowFocusRect, False)
            badge.setStyleSheet(
                f"color:{badge_color};font-size:8pt;font-weight:bold;"
                f"background:transparent;outline:none;")
            h.addWidget(badge)

        return row

    def _badge_for_status(self, status):
        if status == "update-available":
            return translate.t("control.badge_update"), theme.YELLOW
        if status == "up-to-date":
            return translate.t("control.actual"), theme.ACCENT
        if status == "checking":
            return translate.t("control.badge_checking"), theme.GRAY
        if status == "no-update-available":
            return translate.t("control.not_actual"), theme.GRAY
        if status == "not-on-modrinth":
            return translate.t("control.badge_not_modrinth"), theme.GRAY
        if status == "incompatible":
            return "Incompatible", theme.RED
        if status == "removed":
            return translate.t("control.badge_removed"), theme.RED
        if status == "error":
            return translate.t("control.badge_error"), theme.RED
        return translate.t("control.badge_unchecked"), theme.GRAY
