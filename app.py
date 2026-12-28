#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
SCI Bot — загрузка научной статьи на sci.ru (форма «Загрузка статьи: шаг 2»).
Поддерживает LLM (OpenAI-совместимые API) и regex-парсер как fallback.
"""

import json
import re
import threading
import time
import tkinter as tk
from collections import defaultdict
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


SETTINGS_FILE = Path.home() / ".sci_bot_settings.json"
PROFILE_DIR = Path.home() / ".sci_bot_chrome_profile"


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


def _join_lines(lines) -> str:
    out = []
    for line in lines:
        s = line.strip()
        if not s:
            continue
        if out and out[-1].endswith("-") and s and (s[0].islower() or s[0].isdigit()):
            out[-1] = out[-1][:-1] + s
        else:
            out.append(s)
    return _clean(" ".join(out))


def parse_pdf(pdf_path: str) -> dict:
    with pdfplumber.open(pdf_path) as pdf:
        text = "\n".join((p.extract_text() or "") for p in pdf.pages[:2])

    text = re.sub(r"-\s*\n\s*", "", text)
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
        text, re.DOTALL,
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
        text, re.DOTALL | re.IGNORECASE,
    )
    if m:
        abstract = _clean(m.group(1))
    data["abstract"] = abstract

    keywords = []
    m = re.search(
        r"Ключевые слова\s*\n(.+?)(?:\n\s*Для цитирования|\n\s*©|\Z)",
        text, re.DOTALL | re.IGNORECASE,
    )
    if m:
        kw_raw = _clean(m.group(1))
        keywords = [w.strip() for w in re.split(r"\s*,\s*", kw_raw) if w.strip()]
    data["keywords"] = keywords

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


def fill_toastui_js(driver, textarea_id: str, value: str) -> str:
    """
    Заполняет редактор Toast UI (ProseMirror) через JS:
    1) ищет экземпляр Toast UI и вызывает setMarkdown/setHTML;
    2) иначе фокусирует .ProseMirror и вставляет текст через execCommand / paste;
    3) синхронизирует скрытую textarea.
    """
    script = r"""
    return (function(taId, val) {
        const ta = document.getElementById(taId);
        if (!ta) return 'textarea-not-found';

        const group = ta.closest('.form-item') || ta.parentElement;
        let ui = group ? group.querySelector('.toastui-editor-defaultUI') : null;
        if (!ui) {
            const all = document.querySelectorAll('.toastui-editor-defaultUI');
            for (const u of all) {
                if (u.offsetParent !== null) {
                    // выбираем ближайший к нашей textarea
                    const r1 = ta.getBoundingClientRect();
                    const r2 = u.getBoundingClientRect();
                    if (Math.abs(r2.top - r1.top) < 400) { ui = u; break; }
                }
            }
        }

        // 1) Попытка через API экземпляра Toast UI
        let inst = null;
        const nodes = [ta, ui, group].filter(Boolean);
        for (const n of nodes) {
            for (const prop of ['toastuiEditor', '__toastuiEditor', 'editor']) {
                if (n[prop] && (typeof n[prop].setMarkdown === 'function' || typeof n[prop].setHTML === 'function')) {
                    inst = n[prop];
                    break;
                }
            }
            if (inst) break;
            if (window.jQuery && jQuery._data) {
                try {
                    const d = jQuery._data(n);
                    if (d) {
                        for (const k in d) {
                            const v = d[k];
                            if (v && (typeof v.setMarkdown === 'function' || typeof v.setHTML === 'function')) {
                                inst = v; break;
                            }
                            if (v && v.editor && (typeof v.editor.setMarkdown === 'function' || typeof v.editor.setHTML === 'function')) {
                                inst = v.editor; break;
                            }
                        }
                    }
                } catch(e) {}
            }
            if (inst) break;
        }

        let method = '';
        if (inst) {
            try {
                if (typeof inst.setMarkdown === 'function') {
                    inst.setMarkdown(val);
                    method = 'toastui-instance-setMarkdown';
                } else if (typeof inst.setHTML === 'function') {
                    inst.setHTML(val);
                    method = 'toastui-instance-setHTML';
                }
            } catch(e) {}
        }

        // 2) ProseMirror через focus + execCommand / paste
        if (!method) {
            let ce = null;
            if (ui) {
                ce = ui.querySelector('.toastui-editor-ww-container .ProseMirror[contenteditable="true"], .ProseMirror[contenteditable="true"], .toastui-editor-contents [contenteditable="true"]');
            }
            if (!ce && group) {
                ce = group.querySelector('.toastui-editor-ww-container .ProseMirror[contenteditable="true"], .ProseMirror[contenteditable="true"], [contenteditable="true"]');
            }
            if (ce) {
                ce.focus();
                const sel = window.getSelection();
                const range = document.createRange();
                range.selectNodeContents(ce);
                sel.removeAllRanges();
                sel.addRange(range);

                let inserted = false;
                try {
                    document.execCommand('delete', false, null);
                    inserted = document.execCommand('insertText', false, val);
                } catch(e) {}

                if (!inserted || !ce.innerText.trim()) {
                    try {
                        const dt = new DataTransfer();
                        dt.setData('text/plain', val);
                        const ev = new Event('paste', {bubbles: true, cancelable: true});
                        Object.defineProperty(ev, 'clipboardData', {value: dt});
                        ce.dispatchEvent(ev);
                        inserted = true;
                    } catch(e) {}
                }

                if (inserted) {
                    method = 'prosemirror-js';
                }
            }
        }

        // 3) Синхронизация textarea
        try { ta.value = val; } catch(e) {}

        if (!method) {
            method = 'textarea-fallback';
        }

        ta.dispatchEvent(new Event('input', {bubbles: true}));
        ta.dispatchEvent(new Event('change', {bubbles: true}));
        ta.dispatchEvent(new Event('blur', {bubbles: true}));
        if (window.jQuery) { try { jQuery(ta).trigger('change'); } catch(e) {} }

        return method;
    })(arguments[0], arguments[1])
    """
    return driver.execute_script(script, textarea_id, value)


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
                    opt.click()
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
            if (cls.includes('option') || cls.includes('item') ||
                cls.includes('suggest') || role === 'option') {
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
        total = 10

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

        # Аннотация (Toast UI)
        try:
            abs_val = (data.get("abstract") or "").strip()
            if abs_val:
                method = fill_toastui_js(driver, "edit-description", abs_val)
                filled += 1
                log_cb(f"✅ Аннотация заполнена ({method})")
            else:
                log_cb("⚠ Аннотация пустая в PDF")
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
                log_cb("⚠ Название пустое в PDF")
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

        # УДК
        try:
            udk_list = [u for u in (data.get("udk_list") or data.get("udc") or []) if u]
            if udk_list:
                for code in udk_list:
                    try:
                        el = find_visible_field(driver, "element-edit-udk")
                        if el is None:
                            break
                        driver.execute_script("arguments[0].scrollIntoView({block:'center'});", el)
                        time.sleep(0.2)
                        el.click()
                        try:
                            el.clear()
                        except Exception:
                            pass
                        el.send_keys(code)
                        time.sleep(1.2)
                        if try_select_suggestion(driver, code):
                            log_cb(f"  • УДК {code} — выбран из подсказок")
                        else:
                            el.send_keys(Keys.ENTER)
                            log_cb(f"  • УДК {code} — введён вручную (Enter)")
                        time.sleep(0.4)
                    except Exception as e:
                        log_cb(f"  • УДК {code}: {e}")
                cur = driver.execute_script(
                    "return document.getElementById('edit-udk') ? document.getElementById('edit-udk').value : '';"
                )
                if cur and not all(c in cur for c in udk_list):
                    js_set_value(driver, "#edit-udk", ", ".join(udk_list))
                filled += 1
                log_cb(f"✅ Рубрики УДК: {', '.join(udk_list)}")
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
        self.title("SCI Bot — загрузка статьи")
        self.geometry("820x700")
        self.minsize(640, 480)
        self.settings = load_settings()
        self.llm_settings = load_llm_settings()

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
        win.geometry("580x340")
        win.transient(self)

        tk.Label(win, text="Base URL:").grid(row=0, column=0, sticky="w", padx=8, pady=6)
        url_var = tk.StringVar(value=self.llm_settings.get("llm_base_url", ""))
        tk.Entry(win, textvariable=url_var, width=55).grid(row=0, column=1, padx=8)

        tk.Label(win, text="Модель:").grid(row=1, column=0, sticky="w", padx=8, pady=6)
        model_var = tk.StringVar(value=self.llm_settings.get("llm_model", ""))
        tk.Entry(win, textvariable=model_var, width=55).grid(row=1, column=1, padx=8)

        tk.Label(win, text="API-ключ:").grid(row=2, column=0, sticky="w", padx=8, pady=6)
        key_var = tk.StringVar(value=self.llm_settings.get("llm_api_key", ""))
        tk.Entry(win, textvariable=key_var, width=55, show="*").grid(row=2, column=1, padx=8)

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
                        max_pages=6,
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
