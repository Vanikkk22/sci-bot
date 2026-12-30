#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
SCI Bot — загрузка научной статьи на sci.ru (форма «Загрузка статьи: шаг 2»).
Автообновление через GitHub Releases.
"""

import json
import os
import re
import subprocess
import sys
import threading
import time
import tkinter as tk
import urllib.request
from pathlib import Path
from tkinter import filedialog, messagebox, scrolledtext

import pdfplumber
from selenium.webdriver.chrome.options import Options as ChromeOptions
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.chrome.webdriver import WebDriver as ChromeWebDriver
from selenium.common.exceptions import (
    NoSuchElementException,
    StaleElementReferenceException,
)
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support.ui import Select, WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from webdriver_manager.chrome import ChromeDriverManager

import llm_extract


# ============================================================
# ВЕРСИЯ И АВТООБНОВЛЕНИЕ
# ============================================================
APP_VERSION = "1.2.0"
GITHUB_REPO = "Vanikkk22/sci-bot"
UPDATE_ASSET_NAME = "SCI_Bot.exe"

SETTINGS_FILE = Path.home() / ".sci_bot_settings.json"
PROFILE_DIR = Path.home() / ".sci_bot_chrome_profile"


def _version_tuple(v: str):
    parts = re.findall(r"\d+", (v or "").lstrip("vV"))
    return tuple(int(x) for x in parts) if parts else (0,)


def get_current_exe_path():
    if getattr(sys, "frozen", False):
        try:
            return Path(sys.executable).resolve()
        except Exception:
            return None
    return None


def fetch_latest_release():
    url = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": f"SCI-Bot/{APP_VERSION}",
            "Accept": "application/vnd.github+json",
        },
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    tag = (data.get("tag_name") or "").strip()
    body = data.get("body") or ""
    asset_url = None
    for a in data.get("assets") or []:
        if (a.get("name") or "") == UPDATE_ASSET_NAME:
            asset_url = a.get("browser_download_url")
            break
    if not asset_url:
        for a in data.get("assets") or []:
            if (a.get("name") or "").lower().endswith(".exe"):
                asset_url = a.get("browser_download_url")
                break
    return tag, asset_url, body


def download_file(url: str, dest: Path):
    req = urllib.request.Request(
        url, headers={"User-Agent": f"SCI-Bot/{APP_VERSION}"}
    )
    try:
        with urllib.request.urlopen(req, timeout=180) as r, open(dest, "wb") as f:
            while True:
                chunk = r.read(64 * 1024)
                if not chunk:
                    break
                f.write(chunk)
    except Exception:
        try:
            if dest.exists():
                dest.unlink()
        except Exception:
            pass
        raise


def perform_self_update(new_exe: Path, current_exe: Path, log_cb) -> bool:
    old_exe = current_exe.with_name(current_exe.stem + "_old" + current_exe.suffix)
    try:
        if old_exe.exists():
            try:
                old_exe.unlink()
            except Exception:
                pass
        os.replace(current_exe, old_exe)     # переименовать работающий exe можно
        os.replace(new_exe, current_exe)     # на его место — новый файл
        subprocess.Popen([str(current_exe)], cwd=str(current_exe.parent))
        return True
    except Exception as e:
        log_cb(f"⚠ Не удалось заменить exe: {e}")
        try:
            if not current_exe.exists() and old_exe.exists():
                os.replace(old_exe, current_exe)
        except Exception:
            pass
        return False


def cleanup_old_exe():
    exe = get_current_exe_path()
    if not exe:
        return
    old = exe.with_name(exe.stem + "_old" + exe.suffix)
    if old.exists():
        try:
            time.sleep(0.3)
            old.unlink()
        except Exception:
            pass


# ============================================================
# НАСТРОЙКИ
# ============================================================
def _read_settings() -> dict:
    if SETTINGS_FILE.exists():
        try:
            return json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}


def load_settings() -> dict:
    s = _read_settings()
    return {"form_url": s.get("form_url", "")}


def save_settings(data: dict):
    try:
        existing = _read_settings()
        existing.update(data)
        SETTINGS_FILE.write_text(
            json.dumps(existing, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except Exception:
        pass


def load_llm_settings() -> dict:
    s = _read_settings()
    return {
        "llm_enabled": s.get("llm_enabled", False),
        "llm_model": s.get("llm_model", "GigaChat-4-37B-A4B"),
        "llm_base_url": s.get("llm_base_url", "https://api.aistudio.giga.chat/v1"),
        "llm_api_key": s.get("llm_api_key", ""),
        "llm_use_cache": s.get("llm_use_cache", True),
    }


def save_llm_settings(d: dict):
    try:
        existing = _read_settings()
        existing.update(d)
        SETTINGS_FILE.write_text(
            json.dumps(existing, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except Exception:
        pass


# ============================================================
# ПАРСИНГ PDF (regex, fallback)
# ============================================================
def _clean(s: str) -> str:
    return re.sub(r"\s+", " ", s or "").strip()


def parse_pdf(pdf_path: str) -> dict:
    with pdfplumber.open(pdf_path) as pdf:
        pages = pdf.pages
        first_text = "\n".join(
            (pages[i].extract_text() or "") for i in range(min(2, len(pages)))
        )
        last_text = "\n".join(
            (pages[i].extract_text() or "")
            for i in range(max(0, len(pages) - 3), len(pages))
        )
        full_text = "\n".join((p.extract_text() or "") for p in pages)

    text = re.sub(r"-\s*\n\s*", "", first_text)
    data = {}

    m = re.search(r"УДК\s*([0-9][0-9\.\+]*)", text)
    udk_raw = m.group(1).strip() if m else ""
    data["udc_raw"] = udk_raw
    data["udk_list"] = [x.strip() for x in re.split(r"[+,;\s]+", udk_raw) if x.strip()]

    m = re.search(r"DOI\s*([^\s]+)", text)
    data["doi"] = m.group(1).strip() if m else ""
    if data["doi"]:
        parts = data["doi"].split("/")
        if len(parts) >= 2:
            data["doi_prefix"] = f"{parts[0]}/" + "-".join(parts[1].split("-")[:2])
        else:
            data["doi_prefix"] = data["doi"]
    else:
        data["doi_prefix"] = ""

    m = re.search(
        r"Для цитирования:\s*(.+?)\s*//\s*(.+?)\.\s*(\d{4})\.\s*№\s*(\d+)\.\s*С\.\s*([0-9\-–]+)",
        text,
        re.DOTALL,
    )
    if m:
        authors_title = _clean(m.group(1))
        data["journal"] = _clean(m.group(2))
        data["year"] = m.group(3).strip()
        data["issue"] = m.group(4).strip()
        data["pages"] = m.group(5).strip()
        data["biblio"] = (
            f"{authors_title} // {data['journal']}. {data['year']}. "
            f"№ {data['issue']}. С. {data['pages']}."
        )
        m2 = re.match(r"^([А-ЯЁ][а-яё]+\s+[А-ЯЁ]\.\s*[А-ЯЁ]\.)\s*(.+)$", authors_title)
        if m2:
            data["author_short"] = m2.group(1).strip()
            data["title"] = m2.group(2).strip()
        else:
            data["title"] = authors_title
    else:
        data["biblio"] = ""

    head = text.split("ORCID", 1)[0]
    matches = re.findall(
        r"\n([А-ЯЁ][а-яё]+\s+[А-ЯЁ][а-яё]+\s+[А-ЯЁ][а-яё]+)\s*\n", head
    )
    if matches:
        data["author_full"] = matches[-1].strip()

    abstract = ""
    m = re.search(
        r"Аннотация\s*\n(.+?)(?:\n\s*Ключевые слова|\n\s*Keywords|\Z)",
        text,
        re.DOTALL | re.IGNORECASE,
    )
    if m:
        abstract = _clean(m.group(1))
    data["abstract"] = abstract

    keywords = []
    m = re.search(
        r"Ключевые слова\s*\n(.+?)(?:\n\s*Для цитирования|\n\s*©|\Z)",
        text,
        re.DOTALL | re.IGNORECASE,
    )
    if m:
        kw_raw = _clean(m.group(1))
        keywords = [w.strip() for w in re.split(r"\s*,\s*", kw_raw) if w.strip()]
    data["keywords"] = keywords

    lit_text = ""
    m = re.search(
        r"(?:Список литературы|Литература|References)\s*\n(.+)",
        last_text,
        re.DOTALL | re.IGNORECASE,
    )
    if not m:
        m = re.search(
            r"(?:Список литературы|Литература|References)\s*\n(.+)",
            full_text,
            re.DOTALL | re.IGNORECASE,
        )
    if m:
        lit_text = m.group(1)
        lit_text = re.split(r"\s+(?:©|Статья доступна|CC BY)", lit_text, maxsplit=1)[0]
        lit_text = lit_text.strip()
    data["lit"] = lit_text

    snippet = ""
    if len(pages) >= 2:
        p2 = pages[1].extract_text() or ""
        p2 = re.sub(r"-\s*\n\s*", "", p2)
        snippet = p2.strip()[:1500]
    if not snippet:
        snippet = text[:1500]
    data["content"] = snippet

    data["language"] = "русский" if "Аннотация" in text else "английский"
    if not data.get("year"):
        m = re.search(r"\b(19|20)\d{2}\b", text)
        data["year"] = m.group(0) if m else ""
    data["sci_value"] = "35"
    return data


# ============================================================
# JS / SELENIUM ПОМОЩНИКИ
# ============================================================
def js_set_value(driver, selector: str, value: str) -> bool:
    script = r"""
    return (function(sel, val) {
        const el = document.querySelector(sel);
        if (!el) return false;
        try { el.value = val; } catch(e) {}
        el.dispatchEvent(new Event('input', {bubbles: true}));
        el.dispatchEvent(new Event('change', {bubbles: true}));
        el.dispatchEvent(new Event('blur', {bubbles: true}));
        if (window.jQuery) { try { jQuery(el).trigger('change'); } catch(e) {} }
        return true;
    })(arguments[0], arguments[1])
    """
    return bool(driver.execute_script(script, selector, value))


def fill_toastui(driver, textarea_id: str, value: str) -> str:
    res = driver.execute_script(r"""
    return (function(taId, val) {
        const ta = document.getElementById(taId);
        if (!ta) return {method: 'textarea-not-found'};

        const wys = document.getElementById(taId + '-wysiwyg');
        const group = ta.closest('.form-item') || ta.parentElement;
        const ui = (wys ? wys.querySelector('.toastui-editor-defaultUI') : null) ||
                   (group ? group.querySelector('.toastui-editor-defaultUI') : null);

        let inst = null;
        const candidates = [wys, ui, ta].filter(Boolean);

        if (window.toastui && toastui.Editor && typeof toastui.Editor.getInstance === 'function') {
            for (const c of candidates) {
                try {
                    const x = toastui.Editor.getInstance(c);
                    if (x && (typeof x.setHTML === 'function' || typeof x.setMarkdown === 'function')) {
                        inst = x; break;
                    }
                } catch(e) {}
            }
        }

        if (!inst && window.jQuery) {
            for (const c of candidates) {
                try {
                    const data = jQuery._data(c);
                    if (data) {
                        for (const k in data) {
                            const v = data[k];
                            if (!v) continue;
                            if (typeof v.setHTML === 'function' || typeof v.setMarkdown === 'function') {
                                inst = v; break;
                            }
                            if (v.editor && (typeof v.editor.setHTML === 'function' || typeof v.editor.setMarkdown === 'function')) {
                                inst = v.editor; break;
                            }
                            if (v.instance && (typeof v.instance.setHTML === 'function' || typeof v.instance.setMarkdown === 'function')) {
                                inst = v.instance; break;
                            }
                        }
                    }
                } catch(e) {}
                if (inst) break;
            }
        }

        if (!inst) {
            for (const c of candidates) {
                for (const prop of ['__toastuiEditor', 'toastuiEditor', 'editor', 'instance']) {
                    const v = c[prop];
                    if (v && (typeof v.setHTML === 'function' || typeof v.setMarkdown === 'function')) {
                        inst = v; break;
                    }
                    if (v && v.editor && (typeof v.editor.setHTML === 'function' || typeof v.editor.setMarkdown === 'function')) {
                        inst = v.editor; break;
                    }
                }
                if (inst) break;
            }
        }

        if (inst) {
            try {
                const safe = val.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
                const html = safe.split(/\n+/).map(p => '<p>' + p + '</p>').join('');
                if (typeof inst.setHTML === 'function') {
                    inst.setHTML(html);
                    ta.value = (typeof inst.getMarkdown === 'function') ? inst.getMarkdown() : val;
                    ta.dispatchEvent(new Event('input', {bubbles: true}));
                    ta.dispatchEvent(new Event('change', {bubbles: true}));
                    ta.dispatchEvent(new Event('blur', {bubbles: true}));
                    if (window.jQuery) { try { jQuery(ta).trigger('change'); } catch(e) {} }
                    return {method: 'toastui-api-setHTML'};
                } else if (typeof inst.setMarkdown === 'function') {
                    inst.setMarkdown(val);
                    ta.value = (typeof inst.getMarkdown === 'function') ? inst.getMarkdown() : val;
                    ta.dispatchEvent(new Event('input', {bubbles: true}));
                    ta.dispatchEvent(new Event('change', {bubbles: true}));
                    ta.dispatchEvent(new Event('blur', {bubbles: true}));
                    if (window.jQuery) { try { jQuery(ta).trigger('change'); } catch(e) {} }
                    return {method: 'toastui-api-setMarkdown'};
                }
            } catch(e) {}
        }

        const wwCe = ui ? ui.querySelector('.toastui-editor-ww-container .ProseMirror[contenteditable="true"]') : null;
        const mdCe = ui ? ui.querySelector('.toastui-editor-md-container .ProseMirror[contenteditable="true"]') : null;
        const ce = wwCe || mdCe;

        if (ce) {
            ce.focus();
            const sel = window.getSelection();
            const range = document.createRange();
            range.selectNodeContents(ce);
            sel.removeAllRanges();
            sel.addRange(range);

            let ok = false;
            try {
                document.execCommand('delete', false, null);
                if (val.indexOf('\n') !== -1) {
                    const safe = val.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
                    const html = safe.split(/\n+/).map(p => '<p>' + p + '</p>').join('');
                    ok = document.execCommand('insertHTML', false, html);
                }
                if (!ok) {
                    ok = document.execCommand('insertText', false, val);
                }
            } catch(e) {}

            if (!ok || !ce.innerText || ce.innerText.trim().length < 5) {
                try {
                    const dt = new DataTransfer();
                    dt.setData('text/plain', val);
                    const ev = new ClipboardEvent('paste', {
                        bubbles: true,
                        cancelable: true,
                        clipboardData: dt
                    });
                    ce.dispatchEvent(ev);
                } catch(e) {
                    try {
                        const ev2 = new Event('paste', {bubbles: true, cancelable: true});
                        const dt2 = new DataTransfer();
                        dt2.setData('text/plain', val);
                        Object.defineProperty(ev2, 'clipboardData', {value: dt2});
                        ce.dispatchEvent(ev2);
                    } catch(e2) {}
                }
            }

            ta.value = val;
            ta.dispatchEvent(new Event('input', {bubbles: true}));
            ta.dispatchEvent(new Event('change', {bubbles: true}));
            ta.dispatchEvent(new Event('blur', {bubbles: true}));
            if (window.jQuery) { try { jQuery(ta).trigger('change'); } catch(e) {} }
            return {method: wwCe ? 'prosemirror-ww-js' : 'prosemirror-md-js'};
        }

        ta.value = val;
        ta.dispatchEvent(new Event('input', {bubbles: true}));
        ta.dispatchEvent(new Event('change', {bubbles: true}));
        if (window.jQuery) { try { jQuery(ta).trigger('change'); } catch(e) {} }
        return {method: 'textarea-fallback'};
    })(arguments[0], arguments[1])
    """, textarea_id, value)

    method = res.get("method", "unknown") if isinstance(res, dict) else str(res)

    check = driver.execute_script(r"""
    return (function(taId) {
        const ta = document.getElementById(taId);
        const wys = document.getElementById(taId + '-wysiwyg');
        const ww = wys ? wys.querySelector('.toastui-editor-ww-container .ProseMirror') : null;
        const wwText = ww ? (ww.innerText || '').trim() : '';
        return {
            wwLen: wwText.length,
            wwVisible: ww ? !!(ww.offsetWidth || ww.offsetHeight || ww.getClientRects().length) : false
        };
    })(arguments[0])
    """, textarea_id)

    need_fallback = isinstance(check, dict) and check.get("wwVisible") and check.get("wwLen", 0) < 5

    if need_fallback:
        try:
            ww_el = driver.find_element(
                By.CSS_SELECTOR,
                f"#{textarea_id}-wysiwyg .toastui-editor-ww-container .ProseMirror"
            )
            driver.execute_script("arguments[0].scrollIntoView({block:'center'});", ww_el)
            time.sleep(0.2)
            ww_el.click()
            time.sleep(0.2)
            ww_el.send_keys(Keys.CONTROL, "a")
            ww_el.send_keys(Keys.DELETE)
            lines = value.splitlines()
            for i, line in enumerate(lines):
                ww_el.send_keys(line)
                if i < len(lines) - 1:
                    ww_el.send_keys(Keys.ENTER)
            time.sleep(0.4)
            js_set_value(driver, f"#{textarea_id}", value)
            method = "toastui-ww-selenium"
        except Exception as e:
            method = f"{method} + selenium-fallback-failed ({e})"

    return method


def set_input_selenium(driver, element_id: str, value: str):
    el = driver.find_element(By.ID, element_id)
    driver.execute_script("arguments[0].scrollIntoView({block:'center'});", el)
    time.sleep(0.2)
    el.click()
    try:
        el.clear()
    except Exception:
        el.send_keys(Keys.CONTROL, "a")
        el.send_keys(Keys.DELETE)
    el.send_keys(value)


def find_visible_field(driver, container_id: str):
    try:
        container = driver.find_element(By.ID, container_id)
    except Exception:
        return None
    candidates = []
    for tag in ("textarea", "input"):
        candidates.extend(container.find_elements(By.TAG_NAME, tag))
    candidates.extend(container.find_elements(By.CSS_SELECTOR, "[contenteditable='true']"))
    candidates.extend(container.find_elements(
        By.CSS_SELECTOR,
        ".b-fieldautocomplete__input, .selectize-input, .selectize-input input, .b-tags-field input",
    ))
    for el in candidates:
        try:
            if el.is_displayed() and el.is_enabled():
                return el
        except Exception:
            continue
    return None


def try_select_suggestion(driver, text: str) -> bool:
    selectors = [
        "#element-edit-udk .selectize-dropdown-content .option",
        ".selectize-dropdown-content .option",
        ".selectize-dropdown .option",
        ".b-fieldautocomplete__dropdown .b-fieldautocomplete__item",
        ".b-fieldautocomplete__item",
        ".b-fieldtag__dropdown .b-tag-suggestion",
        ".b-tag-suggestion",
        ".ui-autocomplete .ui-menu-item",
        "[role='option']",
    ]
    for sel in selectors:
        try:
            for opt in driver.find_elements(By.CSS_SELECTOR, sel):
                if opt.is_displayed() and text in (opt.text or ""):
                    driver.execute_script("""
                        const el = arguments[0];
                        el.dispatchEvent(new MouseEvent('mousedown', {bubbles: true, cancelable: true, view: window}));
                        el.dispatchEvent(new MouseEvent('mouseup', {bubbles: true, cancelable: true, view: window}));
                        el.click();
                    """, opt)
                    return True
        except Exception:
            continue
    js = r"""
    return (function(txt) {
        const nodes = Array.from(document.querySelectorAll('div,li,span,a,button'));
        for (const n of nodes) {
            if (!n.offsetParent) continue;
            const t = (n.textContent || '').trim();
            if (!t.includes(txt) || t.length > 200) continue;
            const cls = (n.className || '').toString().toLowerCase();
            const role = (n.getAttribute('role') || '').toLowerCase();
            if (cls.includes('option') || cls.includes('suggest') || role === 'option') {
                n.dispatchEvent(new MouseEvent('mousedown', {bubbles: true, cancelable: true, view: window}));
                n.click();
                return true;
            }
        }
        return false;
    })(arguments[0])
    """
    try:
        return bool(driver.execute_script(js, text))
    except Exception:
        return False


def get_udk_dom_items(driver) -> list:
    items = driver.execute_script(r"""
    return (function() {
        const group = document.getElementById('element-edit-udk');
        if (!group) return [];
        const nodes = group.querySelectorAll('.selectize-input .item');
        return Array.from(nodes).map(n => (n.getAttribute('data-value') || n.textContent || '').trim());
    })()
    """)
    return items or []


def fill_udk(driver, udk_list, log_cb):
    current = get_udk_dom_items(driver)
    if current and all(any(c in v for v in current) for c in udk_list):
        log_cb(f"  • УДК уже заполнены в форме: {', '.join(current)}")
        return {"ok": True, "method": "already-filled"}

    res = driver.execute_script(r"""
    return (function(taId, codes) {
        const ta = document.getElementById(taId);
        if (!ta) return {ok: false, method: 'textarea-not-found'};

        function findInst() {
            if (ta.selectize && (typeof ta.selectize.setValue === 'function' || typeof ta.selectize.addItem === 'function')) {
                return ta.selectize;
            }
            if (ta.xselectize && (typeof ta.xselectize.setValue === 'function' || typeof ta.xselectize.addItem === 'function')) {
                return ta.xselectize;
            }
            if (window.jQuery) {
                const $ta = jQuery(ta);
                const keys = ['selectize', 'xselectize', 'XSelectize', 'instance'];
                for (const k of keys) {
                    const d = $ta.data(k);
                    if (!d) continue;
                    if (typeof d.setValue === 'function' || typeof d.addItem === 'function') return d;
                    if (d.selectize && (typeof d.selectize.setValue === 'function' || typeof d.selectize.addItem === 'function')) return d.selectize;
                    if (d.instance && (typeof d.instance.setValue === 'function' || typeof d.instance.addItem === 'function')) return d.instance;
                }
                const $wrap = $ta.closest('.b-xselectize-element');
                if ($wrap.length) {
                    const wd = $wrap.data();
                    if (wd) {
                        for (const k in wd) {
                            const v = wd[k];
                            if (!v || typeof v !== 'object') continue;
                            if (typeof v.setValue === 'function' || typeof v.addItem === 'function') return v;
                            if (v.selectize && (typeof v.selectize.setValue === 'function' || typeof v.selectize.addItem === 'function')) return v.selectize;
                        }
                    }
                }
            }
            return null;
        }

        const inst = findInst();
        if (!inst) return {ok: false, method: 'instance-not-found'};

        const vf = (inst.settings && inst.settings.valueField) ? inst.settings.valueField : 'value';
        const lf = (inst.settings && inst.settings.labelField) ? inst.settings.labelField : 'text';

        try {
            if (!inst.options) inst.options = {};
            try { if (typeof inst.clear === 'function') inst.clear(true); } catch(e) {}
            codes.forEach(c => {
                if (!inst.options[c]) {
                    const opt = {};
                    opt[vf] = c;
                    opt[lf] = c;
                    if (typeof inst.addOption === 'function') {
                        inst.addOption(opt, true);
                    } else {
                        inst.options[c] = opt;
                    }
                }
            });
            if (typeof inst.setValue === 'function') {
                inst.setValue(codes, false);
            } else if (typeof inst.addItem === 'function') {
                codes.forEach(c => { try { inst.addItem(c, false); } catch(e) {} });
            }
            if (typeof inst.refreshItems === 'function') inst.refreshItems();
            if (typeof inst.refreshState === 'function') inst.refreshState();
            if (typeof inst.updateOriginalInput === 'function') inst.updateOriginalInput();

            const group = ta.closest('.form-item') || ta.parentElement;
            const domItems = group ? Array.from(group.querySelectorAll('.selectize-input .item')) : [];
            const domValues = domItems.map(n => (n.getAttribute('data-value') || n.textContent || '').trim());
            const allRendered = codes.every(c => domValues.some(v => v.includes(c)));
            return {
                ok: allRendered,
                method: allRendered ? 'selectize-api' : 'selectize-api-no-dom',
                domValues: domValues
            };
        } catch(e) {
            return {ok: false, method: 'selectize-api-error', error: String(e)};
        }
    })(arguments[0], arguments[1])
    """, "edit-udk", udk_list)

    if isinstance(res, dict) and res.get("ok"):
        for code in udk_list:
            log_cb(f"  • УДК {code} — добавлен через Selectize API (DOM подтверждён)")
        return res

    if isinstance(res, dict) and res.get("method") == "selectize-api-no-dom":
        log_cb("  • Selectize API не отрисовал теги в DOM, перехожу к вводу через автодополнение…")
        driver.execute_script(r"""
        (function(taId) {
            const ta = document.getElementById(taId);
            if (!ta) return;
            try { if (ta.selectize && ta.selectize.clear) ta.selectize.clear(true); } catch(e) {}
            ta.value = '';
        })(arguments[0])
        """, "edit-udk")
    else:
        log_cb(f"  • Selectize API недоступен ({res.get('method') if isinstance(res, dict) else res}), пробую UI-ввод…")

    for code in udk_list:
        if any(code in v for v in get_udk_dom_items(driver)):
            log_cb(f"  • УДК {code} — уже выбран")
            continue

        chosen = False
        queries = [code]
        if "." in code:
            queries.append(code.split(".")[0])
        if len(code) > 3 and code[:3] not in queries:
            queries.append(code[:3])

        for q in queries:
            try:
                try:
                    el = driver.find_element(By.ID, "edit-udk-selectized")
                except Exception:
                    el = find_visible_field(driver, "element-edit-udk")
                if el is None:
                    break
                driver.execute_script("arguments[0].scrollIntoView({block:'center'});", el)
                time.sleep(0.2)
                el.click()
                time.sleep(0.15)
                el.send_keys(Keys.CONTROL, "a")
                el.send_keys(Keys.DELETE)
                time.sleep(0.1)
                for ch in q:
                    el.send_keys(ch)
                    time.sleep(0.08)
            except StaleElementReferenceException:
                time.sleep(0.3)
                continue
            except Exception:
                continue

            deadline = time.time() + 4.0
            while time.time() < deadline:
                try:
                    opts = driver.find_elements(
                        By.CSS_SELECTOR,
                        "#element-edit-udk .selectize-dropdown-content .option, "
                        ".selectize-dropdown .option"
                    )
                except Exception:
                    opts = []
                for opt in opts:
                    try:
                        if not opt.is_displayed():
                            continue
                        text = (opt.text or "").strip()
                        if code in text:
                            driver.execute_script("""
                                const el = arguments[0];
                                el.dispatchEvent(new MouseEvent('mousedown', {bubbles: true, cancelable: true, view: window}));
                                el.dispatchEvent(new MouseEvent('mouseup', {bubbles: true, cancelable: true, view: window}));
                                el.click();
                            """, opt)
                            time.sleep(0.4)
                            if any(code in v for v in get_udk_dom_items(driver)):
                                chosen = True
                                break
                    except StaleElementReferenceException:
                        continue
                    except Exception:
                        continue
                if chosen:
                    break
                time.sleep(0.2)
            if chosen:
                break

        if chosen:
            log_cb(f"  • УДК {code} — выбран из подсказок")
        else:
            log_cb(f"  • УДК {code} — не удалось выбрать из подсказок")

    dom_items = get_udk_dom_items(driver)
    if all(any(c in v for v in dom_items) for c in udk_list):
        log_cb(f"✅ Рубрики УДК отображаются в форме: {', '.join(dom_items)}")
        return {"ok": True, "method": "ui-autocomplete"}

    log_cb("  • Принудительно вставляю теги УДК в DOM и textarea…")
    driver.execute_script(r"""
    (function(taId, codes) {
        const ta = document.getElementById(taId);
        if (!ta) return;
        const group = ta.closest('.form-item') || ta.parentElement;
        const wrap = group ? group.querySelector('.selectize-input') : null;
        if (wrap) {
            wrap.querySelectorAll('.item').forEach(n => n.remove());
            codes.forEach(c => {
                const item = document.createElement('div');
                item.className = 'item';
                item.setAttribute('data-value', c);
                item.innerHTML = c + '<a href="javascript:void(0)" class="remove" tabindex="-1" title="Убрать">×</a>';
                wrap.insertBefore(item, wrap.firstChild);
            });
            wrap.classList.add('items');
        }
        ta.value = codes.join(', ');
        ta.dispatchEvent(new Event('input', {bubbles: true}));
        ta.dispatchEvent(new Event('change', {bubbles: true}));
        ta.dispatchEvent(new Event('blur', {bubbles: true}));
        if (window.jQuery) { try { jQuery(ta).trigger('change'); } catch(e) {} }
    })(arguments[0], arguments[1])
    """, "edit-udk", udk_list)

    dom_items = get_udk_dom_items(driver)
    log_cb(f"  • После fallback в DOM: {', '.join(dom_items) or 'пусто'}")
    return {"ok": True, "method": "dom-fallback"}


# ============================================================
# ЗАПОЛНЕНИЕ ФОРМЫ
# ============================================================
def fill_site(url: str, data: dict, log_cb, done_cb):
    options = ChromeOptions()
    options.add_argument(f"--user-data-dir={PROFILE_DIR}")
    options.add_argument("--start-maximized")

    driver = None
    try:
        log_cb("Скачиваю драйвер Chrome…")
        service = Service(ChromeDriverManager().install())
        log_cb("Запускаю Chrome…")
        driver = ChromeWebDriver(service=service, options=options)

        log_cb(f"Открываю {url}")
        driver.get(url)

        messagebox.showinfo(
            "Готово?",
            "Открыт браузер.\n\n"
            "Если нужно — войдите в аккаунт и дождитесь формы "
            "«Загрузка статьи: шаг 2».\n\n"
            "Затем нажмите ОК — скрипт примет правила (если они есть) "
            "и заполнит поля.",
        )

        wait = WebDriverWait(driver, 15)
        try:
            rules_btn = driver.find_element(
                By.CSS_SELECTOR, ".b-form-article-edit-rules .btn-primary"
            )
            if rules_btn.is_displayed():
                log_cb("Принимаю правила публикации (кнопка «Продолжить!»)…")
                rules_btn.click()
                time.sleep(1.5)
        except NoSuchElementException:
            pass

        try:
            wait.until(EC.presence_of_element_located((By.ID, "form-article-edit")))
        except Exception:
            log_cb("⚠ Не нашёл форму #form-article-edit, продолжаю…")

        filled = 0
        total = 12

        # Год
        try:
            if data.get("year"):
                set_input_selenium(driver, "edit-publish-year", data["year"])
                filled += 1
                log_cb(f"✅ Год публикации: {data['year']}")
            else:
                log_cb("⚠ Год публикации пустой")
        except Exception as e:
            log_cb(f"⚠ Год публикации: {e}")

        # Аннотация
        try:
            abs_val = (data.get("abstract") or "").strip()
            if abs_val:
                method = fill_toastui(driver, "edit-description", abs_val)
                filled += 1
                log_cb(f"✅ Аннотация заполнена ({method})")
            else:
                log_cb("⚠ Аннотация пустая")
        except Exception as e:
            log_cb(f"⚠ Аннотация: {e}")

        # Название
        try:
            title_val = (data.get("title") or "").strip()
            if title_val:
                set_input_selenium(driver, "edit-title", title_val)
                js_set_value(driver, "#edit-title", title_val)
                filled += 1
                log_cb(f"✅ Название: {title_val[:80]}…")
            else:
                log_cb("⚠ Название пустое")
        except Exception as e:
            log_cb(f"⚠ Название: {e}")

        # Соавтор
        coauthor = data.get("author_full") or data.get("author_short") or ""
        if coauthor:
            try:
                el = find_visible_field(driver, "element-edit-subAuthors")
                if el is None:
                    raise RuntimeError("видимое поле не найдено")
                el.click()
                try:
                    el.clear()
                except Exception:
                    el.send_keys(Keys.CONTROL, "a")
                    el.send_keys(Keys.DELETE)
                el.send_keys(coauthor)
                time.sleep(1.5)
                if try_select_suggestion(driver, coauthor):
                    log_cb(f"✅ Соавтор выбран из подсказок: {coauthor}")
                else:
                    el.send_keys(Keys.ENTER)
                    log_cb(f"✅ Соавтор введён (без подсказки): {coauthor}")
                filled += 1
            except Exception as e:
                log_cb(f"⚠ Соавтор (UI): {e}")
                try:
                    js_set_value(driver, "#edit-subAuthors", coauthor)
                    filled += 1
                    log_cb(f"✅ Соавтор введён через JS: {coauthor}")
                except Exception as e2:
                    log_cb(f"⚠ Соавтор (JS): {e2}")
        else:
            log_cb("⚠ Соавтор не извлечён")

        # Журнал
        journal = data.get("journal", "")
        if journal:
            journal_done = False
            try:
                el = find_visible_field(driver, "element-edit-periodical-id")
                if el is None:
                    raise RuntimeError("видимое поле не найдено")
                el.click()
                try:
                    el.clear()
                except Exception:
                    el.send_keys(Keys.CONTROL, "a")
                    el.send_keys(Keys.DELETE)
                el.send_keys(journal)
                time.sleep(2.0)
                if try_select_suggestion(driver, journal):
                    log_cb(f"✅ Журнал выбран из справочника: {journal}")
                    journal_done = True
                else:
                    el.send_keys(Keys.ENTER)
                    log_cb("ℹ Журнал не найден в подсказках — пробую свободную форму")
            except Exception as e:
                log_cb(f"⚠ Журнал (автодополнение): {e}")
            if not journal_done:
                try:
                    toggle = driver.find_element(By.CSS_SELECTOR, ".b-periodical-info-toggle")
                    if toggle.is_displayed():
                        toggle.click()
                        time.sleep(0.7)
                    js_set_value(driver, "#edit-periodicalInfo", journal)
                    filled += 1
                    log_cb(f"✅ Журнал (свободная форма): {journal}")
                except Exception as e:
                    log_cb(f"⚠ Журнал (свободная форма): {e}")
            else:
                filled += 1

        # Рубрика SCI
        try:
            sel_el = driver.find_element(By.ID, "edit-sci")
            Select(sel_el).select_by_value(data.get("sci_value", "35"))
            filled += 1
            log_cb(f"✅ Рубрика SCI: {data.get('sci_name') or 'Психология'} ({data.get('sci_value', '35')})")
        except Exception as e:
            log_cb(f"⚠ Рубрика SCI: {e}")

        # Ключевые фразы
        try:
            keywords = data.get("keywords", [])
            if keywords:
                val = ", ".join(keywords)
                el = find_visible_field(driver, "element-edit-tags")
                if el is not None:
                    el.click()
                    try:
                        el.clear()
                    except Exception:
                        el.send_keys(Keys.CONTROL, "a")
                        el.send_keys(Keys.DELETE)
                    el.send_keys(val)
                    time.sleep(0.5)
                else:
                    js_set_value(driver, "#edit-tags", val)
                filled += 1
                log_cb(f"✅ Ключевые фразы: {len(keywords)} шт.")
            else:
                log_cb("⚠ Ключевые фразы пустые")
        except Exception as e:
            log_cb(f"⚠ Ключевые фразы: {e}")

        # Рубрики УДК
        try:
            udk_list = [u for u in (data.get("udk_list") or data.get("udc") or []) if u]
            if udk_list:
                res_udk = fill_udk(driver, udk_list, log_cb)
                if isinstance(res_udk, dict) and res_udk.get("ok"):
                    filled += 1
                    log_cb(f"✅ Рубрики УДК: {', '.join(udk_list)}")
                else:
                    log_cb(f"⚠ Рубрики УДК не подтверждены: {res_udk}")
            else:
                log_cb("⚠ УДК не извлечён из PDF")
        except Exception as e:
            log_cb(f"⚠ УДК: {e}")

        # Префикс DOI
        try:
            if data.get("doi_prefix"):
                set_input_selenium(driver, "edit-uri", data["doi_prefix"])
                filled += 1
                log_cb(f"✅ Префикс DOI: {data['doi_prefix']}")
        except Exception as e:
            log_cb(f"⚠ Префикс DOI: {e}")

        # Библиогр. запись
        try:
            if data.get("biblio"):
                ok = js_set_value(driver, "#edit-biblio", data["biblio"])
                if ok:
                    filled += 1
                    log_cb(f"✅ Библиогр. запись (JS): {data['biblio'][:100]}…")
                else:
                    log_cb("⚠ Поле «Библиогр. запись» не найдено")
        except Exception as e:
            log_cb(f"⚠ Библиогр. запись: {e}")

        # Список литературы
        try:
            lit_val = (data.get("lit") or "").strip()
            if lit_val:
                method = fill_toastui(driver, "edit-lit", lit_val)
                filled += 1
                log_cb(f"✅ Список литературы заполнен ({method})")
            else:
                log_cb("⚠ Список литературы пустой")
        except Exception as e:
            log_cb(f"⚠ Список литературы: {e}")

        # Текстовый фрагмент статьи
        try:
            content_val = (data.get("content") or "").strip()
            if content_val:
                method = fill_toastui(driver, "edit-content", content_val)
                filled += 1
                log_cb(f"✅ Текстовый фрагмент заполнен ({method})")
            else:
                log_cb("⚠ Текстовый фрагмент пустой")
        except Exception as e:
            log_cb(f"⚠ Текстовый фрагмент: {e}")

        log_cb("")
        log_cb(f"Итого заполнено: {filled} / {total}")
        if filled > 0:
            log_cb("✅ Готово. Проверьте поля и нажмите «Сохранить» вручную.")
        else:
            log_cb("⚠ Ни одно поле не заполнено. Проверьте URL/форму.")

        messagebox.showinfo(
            "Готово",
            f"Заполнено полей: {filled} / {total}.\n\n"
            "Проверьте всё в браузере и сохраните форму вручную.\n\n"
            "Нажмите ОК, чтобы закрыть браузер.",
        )
    except Exception as e:
        log_cb(f"❌ Ошибка: {e}")
        messagebox.showerror("Ошибка", str(e))
    finally:
        if driver is not None:
            try:
                driver.quit()
            except Exception:
                pass
        done_cb()


# ============================================================
# GUI
# ============================================================
class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(f"SCI Bot — загрузка статьи (v{APP_VERSION})")
        self.geometry("820x700")
        self.minsize(640, 480)
        self.settings = load_settings()
        self.llm_settings = load_llm_settings()

        threading.Thread(target=cleanup_old_exe, daemon=True).start()

        tk.Label(self, text="PDF статьи:").pack(anchor="w", padx=10, pady=(10, 0))
        frm = tk.Frame(self)
        frm.pack(fill="x", padx=10)
        self.pdf_var = tk.StringVar()
        tk.Entry(frm, textvariable=self.pdf_var).pack(side="left", fill="x", expand=True)
        tk.Button(frm, text="Выбрать…", command=self.pick_pdf).pack(side="left", padx=5)

        tk.Label(self, text="URL формы «Загрузка статьи: шаг 2»:").pack(anchor="w", padx=10, pady=(10, 0))
        self.url_var = tk.StringVar(value=self.settings.get("form_url", ""))
        tk.Entry(self, textvariable=self.url_var).pack(fill="x", padx=10)

        row = tk.Frame(self)
        row.pack(fill="x", padx=10, pady=(8, 0))
        tk.Button(row, text="⚙ Настройки ИИ", command=self.open_llm_settings).pack(side="left")
        tk.Button(row, text="🔄 Проверить обновления", command=self.check_updates_manual).pack(side="left", padx=(8, 0))
        self.llm_label = tk.Label(row, text="", fg="#555")
        self.llm_label.pack(side="left", padx=10)
        self._update_llm_label()

        self.btn = tk.Button(
            self, text="▶  Заполнить форму",
            command=self.run, bg="#2e7d32", fg="white",
            activebackground="#1b5e20", activeforeground="white",
            height=2, font=("Arial", 11, "bold"),
        )
        self.btn.pack(fill="x", padx=10, pady=10)

        tk.Label(self, text="Лог:").pack(anchor="w", padx=10)
        self.log = scrolledtext.ScrolledText(
            self, height=22, state="disabled", font=("Consolas", 10), wrap="word"
        )
        self.log.pack(fill="both", expand=True, padx=10, pady=(0, 10))

        self.after(1500, self._auto_check_updates)

    # -------- автообновление --------
    def _auto_check_updates(self):
        if not getattr(sys, "frozen", False):
            return
        threading.Thread(target=self._check_updates_bg, args=(False,), daemon=True).start()

    def check_updates_manual(self):
        if not getattr(sys, "frozen", False):
            messagebox.showinfo("Обновление", "Запущено из исходников — автообновление доступно только для .exe.")
            return
        threading.Thread(target=self._check_updates_bg, args=(True,), daemon=True).start()

    def _check_updates_bg(self, manual: bool):
        try:
            tag, url, body = fetch_latest_release()
        except Exception as e:
            if manual:
                self.after(0, lambda: messagebox.showerror("Обновление", f"Не удалось проверить обновления:\n{e}"))
            return
        if not tag or not url:
            if manual:
                self.after(0, lambda: messagebox.showinfo("Обновление", "Релизы с файлом не найдены."))
            return
        if _version_tuple(tag) > _version_tuple(APP_VERSION):
            self.after(0, lambda: self._prompt_update(tag, url, body))
        elif manual:
            self.after(0, lambda: messagebox.showinfo("Обновление", f"У вас последняя версия ({APP_VERSION})."))

    def _prompt_update(self, latest_tag, url, body):
        text = f"Доступна новая версия: {latest_tag}\nУ вас: {APP_VERSION}\n\n"
        if body:
            text += body[:800] + "\n\n"
        text += "Скачать и установить сейчас? Программа перезапустится."
        if not messagebox.askyesno("Обновление", text):
            return
        self.btn.config(state="disabled")
        threading.Thread(target=self._download_and_apply, args=(url,), daemon=True).start()

    def _download_and_apply(self, url):
        current = get_current_exe_path()
        if current is None:
            self.after(0, lambda: messagebox.showerror("Обновление", "Текущий exe не найден."))
            self.after(0, lambda: self.btn.config(state="normal"))
            return
        new_exe = current.with_name(current.stem + "_new" + current.suffix)
        try:
            self.log_write("⬇ Скачиваю обновление…")
            download_file(url, new_exe)
            self.log_write(f"Скачано: {new_exe.name} ({new_exe.stat().st_size // 1024} КБ)")
            ok = perform_self_update(new_exe, current, self.log_write)
            if ok:
                self.log_write("✅ Перезапускаю новую версию…")
                self.after(500, self._exit_for_update)
            else:
                self.log_write("⚠ Автообновление не удалось — скачайте exe вручную с GitHub Releases.")
                self.after(0, lambda: self.btn.config(state="normal"))
        except Exception as e:
            self.log_write(f"⚠ Ошибка обновления: {e}")
            self.after(0, lambda: self.btn.config(state="normal"))

    def _exit_for_update(self):
        try:
            self.destroy()
        except Exception:
            pass
        os._exit(0)

    # -------- остальное --------
    def _update_llm_label(self):
        if self.llm_settings.get("llm_enabled") and self.llm_settings.get("llm_api_key"):
            self.llm_label.config(
                text=f"LLM: включена ({self.llm_settings['llm_model']})",
                fg="#2e7d32",
            )
        else:
            self.llm_label.config(text="LLM: выключена (regex-парсер)", fg="#a00")

    def open_llm_settings(self):
        win = tk.Toplevel(self)
        win.title("Настройки ИИ")
        win.geometry("620x360")
        win.transient(self)

        tk.Label(win, text="Base URL:").grid(row=0, column=0, sticky="w", padx=8, pady=6)
        url_var = tk.StringVar(value=self.llm_settings.get("llm_base_url", ""))
        tk.Entry(win, textvariable=url_var, width=55).grid(row=0, column=1, padx=8)

        tk.Label(win, text="Модель:").grid(row=1, column=0, sticky="w", padx=8, pady=6)
        model_var = tk.StringVar(value=self.llm_settings.get("llm_model", ""))
        tk.Entry(win, textvariable=model_var, width=55).grid(row=1, column=1, padx=8)

        tk.Label(win, text="API-ключ:").grid(row=2, column=0, sticky="w", padx=8, pady=6)
        key_var = tk.StringVar(value=self.llm_settings.get("llm_api_key", ""))

        key_frame = tk.Frame(win)
        key_frame.grid(row=2, column=1, padx=8, sticky="w")

        key_entry = tk.Entry(key_frame, textvariable=key_var, width=42, show="*")
        key_entry.pack(side="left")

        def toggle_key_visibility():
            if key_entry.cget("show") == "*":
                key_entry.config(show="")
                btn_show.config(text="Скрыть")
            else:
                key_entry.config(show="*")
                btn_show.config(text="Показать")

        def copy_key():
            val = key_var.get().strip()
            if val:
                self.clipboard_clear()
                self.clipboard_append(val)
                self.update()
                win.after(0, lambda: messagebox.showinfo(
                    "Скопировано", "API-ключ скопирован в буфер обмена.", parent=win
                ))

        btn_show = tk.Button(key_frame, text="Показать", width=9, command=toggle_key_visibility)
        btn_show.pack(side="left", padx=(4, 0))

        btn_copy = tk.Button(key_frame, text="Копировать", width=10, command=copy_key)
        btn_copy.pack(side="left", padx=(4, 0))

        en_var = tk.BooleanVar(value=self.llm_settings.get("llm_enabled", False))
        tk.Checkbutton(win, text="Использовать LLM для извлечения", variable=en_var).grid(
            row=3, column=1, sticky="w", padx=8, pady=6
        )
        cache_var = tk.BooleanVar(value=self.llm_settings.get("llm_use_cache", True))
        tk.Checkbutton(win, text="Кэшировать результат (<pdf>.llm.json)", variable=cache_var).grid(
            row=4, column=1, sticky="w", padx=8
        )

        hint = (
            "GigaChat AI Studio (экономная):\n"
            "  Base URL: https://api.aistudio.giga.chat/v1\n"
            "  Модель:   GigaChat-4-37B-A4B\n\n"
            "OpenAI: https://api.openai.com/v1, модель gpt-4o-mini\n"
            "Ollama: http://localhost:11434/v1, модель qwen2.5:7b"
        )
        tk.Label(win, text=hint, justify="left", fg="#555").grid(
            row=5, column=0, columnspan=2, sticky="w", padx=8, pady=8
        )

        def save_and_close():
            self.llm_settings = {
                "llm_enabled": en_var.get(),
                "llm_model": model_var.get().strip(),
                "llm_base_url": url_var.get().strip(),
                "llm_api_key": key_var.get().strip(),
                "llm_use_cache": cache_var.get(),
            }
            save_llm_settings(self.llm_settings)
            self._update_llm_label()
            win.destroy()

        tk.Button(win, text="Сохранить", command=save_and_close, bg="#2e7d32", fg="white").grid(
            row=6, column=1, sticky="e", padx=8, pady=8
        )

    def pick_pdf(self):
        p = filedialog.askopenfilename(
            title="Выберите PDF статьи",
            filetypes=[("PDF files", "*.pdf"), ("All files", "*.*")],
        )
        if p:
            self.pdf_var.set(p)

    def log_write(self, msg: str):
        self.after(0, self._log_write_ui, msg)

    def _log_write_ui(self, msg: str):
        self.log.config(state="normal")
        self.log.insert("end", msg + "\n")
        self.log.see("end")
        self.log.config(state="disabled")

    def run(self):
        pdf = self.pdf_var.get().strip()
        url = self.url_var.get().strip()
        if not pdf or not Path(pdf).exists():
            messagebox.showerror("Ошибка", "Выберите PDF-файл")
            return
        if not url:
            messagebox.showerror("Ошибка", "Укажите URL формы")
            return
        save_settings({"form_url": url})
        self.btn.config(state="disabled")
        threading.Thread(target=self._worker, args=(pdf, url), daemon=True).start()

    def _worker(self, pdf: str, url: str):
        try:
            data = self._extract_data(pdf)
            if data is None:
                self.after(0, lambda: self.btn.config(state="normal"))
                return
            self.log_write("=== Извлечённые поля ===")
            for k, v in data.items():
                v_str = ", ".join(v) if isinstance(v, list) else str(v)
                preview = v_str[:200] + ("…" if len(v_str) > 200 else "")
                self.log_write(f"{k}: {preview}")
            self.log_write("")
            self.log_write("=== Заполнение формы ===")
            fill_site(
                url,
                data,
                self.log_write,
                lambda: self.after(0, lambda: self.btn.config(state="normal")),
            )
        except Exception as e:
            self.log_write(f"❌ Ошибка: {e}")
            self.after(0, lambda: self.btn.config(state="normal"))

    def _extract_data(self, pdf: str):
        if self.llm_settings.get("llm_enabled"):
            try:
                api_key = self.llm_settings.get("llm_api_key") or ""
                model = self.llm_settings.get("llm_model") or "GigaChat-4-37B-A4B"
                base_url = self.llm_settings.get("llm_base_url") or None
                if not api_key and base_url and "localhost" not in base_url:
                    self.log_write("⚠ LLM включена, но не задан API-ключ — перехожу на regex")
                else:
                    self.log_write("🤖 Извлекаю данные через LLM…")
                    llm_raw, err = llm_extract.extract_llm_cached(
                        pdf_path=pdf,
                        model=model,
                        base_url=base_url,
                        api_key=api_key,
                        max_pages=2,
                        use_cache=self.llm_settings.get("llm_use_cache", True),
                    )
                    if llm_raw:
                        data = llm_extract.to_legacy_fields(llm_raw)
                        data["_source"] = "LLM"
                        self.log_write("✅ LLM вернула данные")
                        return data
                    self.log_write(f"⚠ LLM не сработала: {err}")
            except Exception as e:
                self.log_write(f"⚠ Ошибка LLM: {e}")
        try:
            data = parse_pdf(pdf)
            data["_source"] = "regex"
            self.log_write("ℹ Использован regex-парсер")
            return data
        except Exception as e:
            messagebox.showerror("Ошибка PDF", str(e))
            return None


if __name__ == "__main__":
    App().mainloop()
