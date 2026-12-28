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


def split_columns(page):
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
    left_lines, right_lines = [], []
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
    for pat in [
        r"\s+©",
        r"\s+Для цитирования",
        r"\s+Статья доступна",
        r"\s+CC BY",
        r"\s+Creative Commons",
    ]:
        text = re.split(pat, text, maxsplit=1)[0]
    return text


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
                const safe = val.replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');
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
            el = driver.find_element(By.ID, "edit-publish-year")
            if el.is_displayed() and data.get("year"):
                set_input(el, data["year"])
                filled += 1
                log_cb(f"✅ Год публикации: {data['year']}")
            else:
                log_cb("⚠ Поле «Год публикации» не найдено/не видно")
        except Exception as e:
            log_cb(f"⚠ Год публикации: {e}")

        # Название (отдельно от аннотации!)
        try:
            title_val = (data.get("title") or "").strip()
            if title_val:
                js_set_value(driver, "#edit-title", title_val)
                try:
                    el = driver.find_element(By.ID, "edit-title")
                    el.click()
                    el.send_keys(Keys.CONTROL, "a")
                    el.send_keys(Keys.DELETE)
                    el.send_keys(title_val)
                except Exception:
                    pass
                filled += 1
                log_cb(f"✅ Название: {title_val[:80]}…")
            else:
                log_cb("⚠ Название пустое в PDF")
        except Exception as e:
            log_cb(f"⚠ Название: {e}")

        # Аннотация (Toast UI)
        try:
            abs_val = (data.get("abstract") or "").strip()
            if abs_val:
                method = js_fill_wysiwyg(driver, "edit-description", abs_val)
                filled += 1
                log_cb(f"✅ Аннотация заполнена ({method})")
            else:
                log_cb("⚠ Аннотация пустая в PDF")
        except Exception as e:
            log_cb(f"⚠ Аннотация: {e}")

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
                    log_cb(f"⚠ Соавтор (
