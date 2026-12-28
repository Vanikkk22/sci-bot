#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
SCI Bot — загрузка научной статьи на sci.ru (форма «Загрузка статьи: шаг 2»).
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
from selenium import webdriver
from selenium.common.exceptions import (
    NoSuchElementException,
    StaleElementReferenceException,
)
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support.ui import Select, WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from webdriver_manager.chrome import ChromeDriverManager


SETTINGS_FILE = Path.home() / ".sci_bot_settings.json"
PROFILE_DIR = Path.home() / ".sci_bot_chrome_profile"


def load_settings() -> dict:
    if SETTINGS_FILE.exists():
        try:
            return json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"form_url": ""}


def save_settings(data: dict):
    try:
        SETTINGS_FILE.write_text(
            json.dumps(data, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except Exception:
        pass


# ============================================================
# ПАРСИНГ PDF
# ============================================================
def _clean(s: str) -> str:
    return re.sub(r"\s+", " ", s or "").strip()


def _join_lines(lines) -> str:
    """Склеивает строки, убирая переносы слов через дефис."""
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


def split_columns(page):
    """
    Разделяет страницу на левую/правую колонки по x-координате слов.
    Возвращает (left_text, right_text).
    """
    try:
        words = page.extract_words()
    except Exception:
        return "", ""
    if not words:
        return "", ""

    mid = page.width / 2
    lines_map = defaultdict(list)
    for w in words:
        top_key = round(w["top"] / 3) * 3
        lines_map[top_key].append(w)

    left_lines = []
    right_lines = []
    for top in sorted(lines_map):
        line_words = sorted(lines_map[top], key=lambda w: w["x0"])
        left_part = [w for w in line_words if (w["x0"] + w["x1"]) / 2 < mid]
        right_part = [w for w in line_words if (w["x0"] + w["x1"]) / 2 >= mid]
        if left_part:
            left_lines.append(" ".join(w["text"] for w in left_part))
        if right_part:
            right_lines.append(" ".join(w["text"] for w in right_part))

    return "\n".join(left_lines), "\n".join(right_lines)


def _stop_at_markers(text: str) -> str:
    """Обрезает текст по маркерам конца секции (©, Для цитирования и т.п.)."""
    markers = [
        r"\s+©",
        r"\s+Для цитирования",
        r"\s+Статья доступна",
        r"\s+CC BY",
        r"\s+Creative Commons",
    ]
    for pat in markers:
        text = re.split(pat, text, maxsplit=1)[0]
    return text


def parse_pdf(pdf_path: str) -> dict:
    with pdfplumber.open(pdf_path) as pdf:
        page0 = pdf.pages[0]
        text = page0.extract_text() or ""
        left_col, right_col = split_columns(page0)

    data = {}

    # УДК
    m = re.search(r"УДК\s*([0-9][0-9\.\+]*)", text)
    udk_raw = m.group(1).strip() if m else ""
    data["udc_raw"] = udk_raw
    data["udk_list"] = [x.strip() for x in re.split(r"[+,;\s]+", udk_raw) if x.strip()]

    # DOI
    m = re.search(r"DOI\s*([^\s]+)", text)
    data["doi"] = m.group(1).strip() if m else ""
    if data["doi"]:
        parts = data["doi"].split("/")
        if len(parts) >= 2:
            suffix_head = "-".join(parts[1].split("-")[:2])
            data["doi_prefix"] = f"{parts[0]}/{suffix_head}"
        else:
            data["doi_prefix"] = data["doi"]
    else:
        data["doi_prefix"] = ""

    # Для цитирования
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
        m2 = re.match(
            r"^([А-ЯЁ][а-яё]+\s+[А-ЯЁ]\.\s*[А-ЯЁ]\.)\s*(.+)$",
            authors_title,
        )
        if m2:
            data["author_short"] = m2.group(1).strip()
            data["title"] = m2.group(2).strip()
        else:
            data["title"] = authors_title
    else:
        data["biblio"] = ""

    # Полное ФИО автора
    head = text.split("ORCID", 1)[0]
    matches = re.findall(
        r"\n([А-ЯЁ][а-яё]+\s+[А-ЯЁ][а-яё]+\s+[А-ЯЁ][а-яё]+)\s*\n",
        head,
    )
    if matches:
        data["author_full"] = matches[-1].strip()

    # --- Аннотация: из левой колонки ---
    abstract = ""
    m = re.search(r"Аннотация\s*\n(.+)", left_col, re.DOTALL)
    if m:
        candidate = _stop_at_markers(m.group(1))
        candidate = _join_lines(candidate.splitlines())
        if candidate and "Ключевые слова" not in candidate and len(candidate) > 50:
            abstract = candidate
    # Fallback: из полного текста (для одноколоночных PDF)
    if not abstract:
        m = re.search(
            r"Аннотация\s*\n(.+?)(?:\n\s*Ключевые слова|\Z)",
            text,
            re.DOTALL,
        )
        if m:
            candidate = _stop_at_markers(m.group(1))
            candidate = _join_lines(candidate.splitlines())
            if candidate and "Ключевые слова" not in candidate and len(candidate) > 50:
                abstract = candidate
    data["abstract"] = abstract

    # --- Ключевые слова: из правой колонки ---
    def _parse_keywords(raw: str):
        raw = _stop_at_markers(raw)
        raw = _join_lines(raw.splitlines())
        return [w.strip() for w in re.split(r"\s*,\s*", raw) if w.strip()]

    keywords = []
    m = re.search(r"Ключевые слова\s*\n(.+)", right_col, re.DOTALL)
    if m:
        kw_list = _parse_keywords(m.group(1))
        if kw_list and all(len(k) < 80 for k in kw_list):
            keywords = kw_list
    if not keywords:
        m = re.search(
            r"Ключевые слова\s*\n(.+?)(?:\n\s*Для цитирования|\Z)",
            text,
            re.DOTALL,
        )
        if m:
            kw_list = _parse_keywords(m.group(1))
            if kw_list and all(len(k) < 80 for k in kw_list):
                keywords = kw_list
    data["keywords"] = keywords

    data["language"] = "русский" if "Аннотация" in text else "английский"
    if not data.get("year"):
        m = re.search(r"\b(19|20)\d{2}\b", text)
        data["year"] = m.group(0) if m else ""

    data["sci_value"] = "35"  # Психология
    return data


# ============================================================
# JS-ПОМОЩНИКИ
# ============================================================
def js_set_value(driver, selector: str, value: str) -> bool:
    script = r"""
    return (function(sel, val) {
        const el = document.querySelector(sel);
        if (!el) return false;
        el.focus();
        try { el.value = val; } catch(e) {}
        el.dispatchEvent(new Event('input', {bubbles: true}));
        el.dispatchEvent(new Event('change', {bubbles: true}));
        el.dispatchEvent(new Event('blur', {bubbles: true}));
        if (window.jQuery) { try { jQuery(el).trigger('change'); } catch(e) {} }
        return true;
    })(arguments[0], arguments[1])
    """
    return bool(driver.execute_script(script, selector, value))


def js_fill_wysiwyg(driver, textarea_id: str, value: str) -> str:
    script = r"""
    return (function(taId, val) {
        const ta = document.getElementById(taId);
        if (!ta) return 'textarea-not-found';

        let root = ta.closest('.form-item__value-wrapper') || ta.parentElement;
        const ce = root ? root.querySelector('[contenteditable="true"]') : null;

        let method = 'textarea-fallback';

        if (ce) {
            ce.focus();
            try {
                document.execCommand('selectAll', false, null);
                document.execCommand('delete', false, null);
                document.execCommand('insertText', false, val);
                method = 'contenteditable-execCommand';
            } catch (e) {
                const safe = val
                    .replace(/&/g, '&amp;')
                    .replace(/</g, '&lt;')
                    .replace(/>/g, '&gt;');
                ce.innerHTML = safe.split(/\n+/).map(p => '<p>' + p + '</p>').join('');
                method = 'contenteditable-innerHTML';
            }
            ce.dispatchEvent(new InputEvent('input', {bubbles: true, inputType: 'insertText', data: val}));
            ce.dispatchEvent(new Event('change', {bubbles: true}));
            ce.dispatchEvent(new Event('blur', {bubbles: true}));
        }

        ta.value = val;
        ta.dispatchEvent(new Event('input', {bubbles: true}));
        ta.dispatchEvent(new Event('change', {bubbles: true}));
        ta.dispatchEvent(new Event('blur', {bubbles: true}));
        if (window.jQuery) { try { jQuery(ta).trigger('change'); } catch(e) {} }

        return method;
    })(arguments[0], arguments[1])
    """
    return driver.execute_script(script, textarea_id, value)


def set_input(el, value: str):
    el.click()
    try:
        el.clear()
    except Exception:
        el.send_keys(Keys.CONTROL, "a")
        el.send_keys(Keys.DELETE)
    el.send_keys(value)


def find_visible_field(driver, container_id: str):
    """Ищет видимое интерактивное поле внутри контейнера .form-item."""
    try:
        container = driver.find_element(By.ID, container_id)
    except Exception:
        return None

    candidates = []
    for tag in ("textarea", "input"):
        candidates.extend(container.find_elements(By.TAG_NAME, tag))
    candidates.extend(
        container.find_elements(By.CSS_SELECTOR, "[contenteditable='true']")
    )
    candidates.extend(
        container.find_elements(
            By.CSS_SELECTOR,
            ".b-fieldautocomplete__input, .selectize-input, .selectize-input input, .b-tags-field input",
        )
    )
    for el in candidates:
        try:
            if el.is_displayed() and el.is_enabled():
                return el
        except Exception:
            continue
    return None


def try_select_suggestion(driver, text: str) -> bool:
    """Пытается выбрать пункт автодополнения, содержащий text."""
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
# ОСНОВНАЯ ЛОГИКА
# ============================================================
def fill_site(url: str, data: dict, log_cb, done_cb):
    options = webdriver.ChromeOptions()
    options.add_argument(f"--user-data-dir={PROFILE_DIR}")
    options.add_argument("--start-maximized")

    driver = None
    try:
        log_cb("Скачиваю драйвер Chrome…")
        service = Service(ChromeDriverManager().install())
        log_cb("Запускаю Chrome…")
        driver = webdriver.Chrome(service=service, options=options)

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

        # Год публикации
        try:
            el = driver.find_element(By.ID, "edit-publish-year")
            if el.is_displayed() and data.get("year"):
                set_input(el, data["year"])
                filled += 1
                log_cb(f"✅ Год публикации: {data['year']}")
            else:
                log_cb("⚠ Поле «Год публикации» не найдено/не видно")
        except Exception as e:
            log_cb(f"⚠ Год публикации: {e}")

        # Название
        try:
            el = driver.find_element(By.ID, "edit-title")
            if data.get("title"):
                set_input(el, data["title"])
                filled += 1
                log_cb(f"✅ Название: {data['title'][:80]}…")
            else:
                log_cb("⚠ Название пустое в PDF")
        except Exception as e:
            log_cb(f"⚠ Название: {e}")

        # Аннотация (Toast UI)
        try:
            if data.get("abstract"):
                method = js_fill_wysiwyg(driver, "edit-description", data["abstract"])
                filled += 1
                log_cb(f"✅ Аннотация заполнена ({method})")
            else:
                log_cb("⚠ Аннотация пустая в PDF")
        except Exception as e:
            log_cb(f"⚠ Аннотация: {e}")

        # Соавтор(ы)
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
            log_cb("✅ Рубрика SCI: Психология (35)")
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
            udk_list = data.get("udk_list", [])
            if udk_list:
                for code in udk_list:
                    try:
                        el = find_visible_field(driver, "element-edit-udk")
                        if el is None:
                            break
                        el.click()
                        try:
                            el.clear()
                        except Exception:
                            el.send_keys(Keys.CONTROL, "a")
                            el.send_keys(Keys.DELETE)
                        el.send_keys(code)
                        time.sleep(1.5)
                        if try_select_suggestion(driver, code):
                            log_cb(f"  • УДК {code} — выбран из подсказок")
                        else:
                            try:
                                el = find_visible_field(driver, "element-edit-udk") or el
                                el.send_keys(Keys.ENTER)
                            except Exception:
                                pass
                            log_cb(f"  • УДК {code} — введён вручную")
                        time.sleep(0.5)
                    except StaleElementReferenceException:
                        log_cb(f"  • УДК {code} — DOM перерисован, повторяю…")
                        time.sleep(0.5)
                        try:
                            el = find_visible_field(driver, "element-edit-udk")
                            if el:
                                el.send_keys(code)
                                time.sleep(1.2)
                                if not try_select_suggestion(driver, code):
                                    el.send_keys(Keys.ENTER)
                                log_cb(f"  • УДК {code} — введён после повтора")
                        except Exception:
                            pass
                    except Exception as e:
                        log_cb(f"  • УДК {code}: {e}")

                try:
                    js_set_value(driver, "#edit-udk", ", ".join(udk_list))
                except Exception:
                    pass
                filled += 1
                log_cb(f"✅ Рубрики УДК: {', '.join(udk_list)}")
            else:
                log_cb("⚠ УДК не извлечён из PDF")
        except Exception as e:
            log_cb(f"⚠ УДК: {e}")

        # Префикс DOI
        try:
            if data.get("doi_prefix"):
                el = driver.find_element(By.ID, "edit-uri")
                if el.is_displayed():
                    set_input(el, data["doi_prefix"])
                    filled += 1
                    log_cb(f"✅ Префикс DOI: {data['doi_prefix']}")
        except Exception as e:
            log_cb(f"⚠ Префикс DOI: {e}")

        # Библиографическая запись (через JS)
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
        log_cb("ℹ Поля «Список литературы» и «Текстовый фрагмент статьи» не заполняются — проверьте вручную.")
        log_cb(f"Итого заполнено: {filled} / {total}")
        if filled == 0:
            log_cb("⚠ Ни одно поле не заполнено. Проверьте URL/форму.")
        else:
            log_cb("✅ Готово. Проверьте поля и нажмите «Сохранить» вручную.")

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
        self.geometry("820x640")
        self.minsize(640, 480)
        self.settings = load_settings()

        tk.Label(self, text="PDF статьи:").pack(anchor="w", padx=10, pady=(10, 0))
        frm = tk.Frame(self)
        frm.pack(fill="x", padx=10)
        self.pdf_var = tk.StringVar()
        tk.Entry(frm, textvariable=self.pdf_var).pack(side="left", fill="x", expand=True)
        tk.Button(frm, text="Выбрать…", command=self.pick_pdf).pack(side="left", padx=5)

        tk.Label(self, text="URL формы «Загрузка статьи: шаг 2»:").pack(anchor="w", padx=10, pady=(10, 0))
        self.url_var = tk.StringVar(value=self.settings.get("form_url", ""))
        tk.Entry(self, textvariable=self.url_var).pack(fill="x", padx=10)

        self.btn = tk.Button(
            self,
            text="▶  Заполнить форму",
            command=self.run,
            bg="#2e7d32",
            fg="white",
            activebackground="#1b5e20",
            activeforeground="white",
            height=2,
            font=("Arial", 11, "bold"),
        )
        self.btn.pack(fill="x", padx=10, pady=10)

        tk.Label(self, text="Лог:").pack(anchor="w", padx=10)
        self.log = scrolledtext.ScrolledText(
            self, height=22, state="disabled", font=("Consolas", 10), wrap="word"
        )
        self.log.pack(fill="both", expand=True, padx=10, pady=(0, 10))

    def pick_pdf(self):
        p = filedialog.askopenfilename(
            title="Выберите PDF статьи",
            filetypes=[("PDF files", "*.pdf"), ("All files", "*.*")],
        )
        if p:
            self.pdf_var.set(p)

    def log_write(self, msg: str):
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

        self.settings["form_url"] = url
        save_settings(self.settings)

        try:
            data = parse_pdf(pdf)
        except Exception as e:
            messagebox.showerror("Ошибка PDF", str(e))
            return

        self.log_write("=== Извлечённые поля ===")
        for k, v in data.items():
            v_str = ", ".join(v) if isinstance(v, list) else str(v)
            preview = v_str[:200] + ("…" if len(v_str) > 200 else "")
            self.log_write(f"{k}: {preview}")
        self.log_write("")
        self.log_write("=== Заполнение формы ===")

        self.btn.config(state="disabled")
        threading.Thread(
            target=fill_site,
            args=(url, data, self.log_write, lambda: self.btn.config(state="normal")),
            daemon=True,
        ).start()


if __name__ == "__main__":
    App().mainloop()
