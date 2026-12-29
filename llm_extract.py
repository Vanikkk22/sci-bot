#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Извлечение метаданных научной статьи: LLM только для шапки, остальное локально."""

import json
import os
import re
from pathlib import Path
from typing import Optional, Tuple

import pdfplumber

try:
    from openai import OpenAI
except ImportError:
    OpenAI = None


SYSTEM_PROMPT = """Ты — эксперт по научным публикациям. Из текста шапки статьи извлеки метаданные и верни строго JSON.

Поля:
- language: "русский" или "английский"
- type: одно из "article", "abstract", "coursework", "diploma", "monograph"
- year: год публикации (4 цифры)
- title: название статьи БЕЗ имени автора
- abstract: ПОЛНАЯ аннотация одной строкой
- authors: список ФИО авторов полностью (["Фамилия Имя Отчество", ...])
- coauthors: список соавторов (все, кроме первого)
- journal: название журнала
- issue: номер выпуска
- pages: страницы (например "275-287")
- doi: полный DOI
- doi_prefix: префикс DOI (первые две части через /)
- udc: список кодов УДК (["316.6", "159.9"])
- bbk: список кодов ББК
- grnti: список кодов ГРНТИ
- sci: числовой код рубрики SCI (например "35")
- sci_name: название рубрики SCI (Психология, ...)
- keywords: список ключевых слов/фраз
- biblio: библиографическая запись (ГОСТ)
- elibraryid: eLIBRARY ID (если есть)

Не придумывай данных, которых нет в тексте. Если поле не найдено — пустая строка или пустой список.
Верни ТОЛЬКО JSON.
"""


SCI_MAP = {
    "психология": "35", "социология": "38", "экономика": "36",
    "образование": "37", "политология": "39", "право": "40",
    "история": "43", "литература": "44", "искусство": "45",
    "языкознание": "46", "филология": "47", "философия": "8",
    "математика": "11", "физика": "12", "химия": "13",
    "биология": "15", "науки о земле": "14", "астрономия": "49",
    "строительство": "16", "электротехника": "17", "электроника": "18",
    "машиностроение": "19", "материаловедение": "21",
    "медицинская техника": "22", "биотехнология": "23",
    "нанотехнология": "25", "фундаментальная медицина": "26",
    "клиническая медицина": "27", "здравоохранение": "28",
    "растениеводство": "29", "животноводство": "30",
    "ветеринария": "31", "лесоводство": "32", "почвоведение": "33",
    "рыбоводство": "34", "военная наука": "41", "коммуникации": "42",
    "теология": "48", "информатика": "10",
}

SCI_STEMS = {
    "психолог": ("35", "психология"), "социолог": ("38", "социология"),
    "эконом": ("36", "экономика"), "образован": ("37", "образование"),
    "политолог": ("39", "политология"), "прав": ("40", "право"),
    "истор": ("43", "история"), "литератур": ("44", "литература"),
    "искусств": ("45", "искусство"), "языкозн": ("46", "языкознание"),
    "филолог": ("47", "филология"), "философ": ("8", "философия"),
    "математ": ("11", "математика"), "физик": ("12", "физика"),
    "хими": ("13", "химия"), "биолог": ("15", "биология"),
    "наук": ("14", "науки о земле"), "астроном": ("49", "астрономия"),
    "строитель": ("16", "строительство"), "электротех": ("17", "электротехника"),
    "электрон": ("18", "электроника"), "машиностро": ("19", "машиностроение"),
    "материаловед": ("21", "материаловедение"), "медицин": ("26", "фундаментальная медицина"),
    "биотехнолог": ("23", "биотехнология"), "нанотехнолог": ("25", "нанотехнология"),
    "здравоохран": ("28", "здравоохранение"), "растениевод": ("29", "растениеводство"),
    "животновод": ("30", "животноводство"), "ветеринар": ("31", "ветеринария"),
    "лесовод": ("32", "лесоводство"), "почвовед": ("33", "почвоведение"),
    "рыбовод": ("34", "рыбоводство"), "военн": ("41", "военная наука"),
    "коммуникац": ("42", "коммуникации"), "теолог": ("48", "теология"),
    "информатик": ("10", "информатика"),
}


def _clean(s: str) -> str:
    return re.sub(r"\s+", " ", s or "").strip()


def extract_text_for_llm(pdf_path: str, max_pages: int = 2) -> str:
    """Для LLM берём только первые 2 страницы (шапка статьи) — экономит токены."""
    with pdfplumber.open(pdf_path) as pdf:
        n = min(len(pdf.pages), max_pages)
        text = "\n\n".join((pdf.pages[i].extract_text() or "") for i in range(n))
    return text[:12000]


def extract_local_tail_fields(pdf_path: str) -> Tuple[str, str]:
    """
    Локально (без LLM) извлекает:
    - lit: список литературы из конца статьи
    - content: текстовый фрагмент (первые абзацы основного текста со 2-й страницы)
    """
    with pdfplumber.open(pdf_path) as pdf:
        n = len(pdf.pages)
        if n == 0:
            return "", ""

        # Последние 3 страницы для списка литературы
        tail_pages = []
        for i in range(max(0, n - 3), n):
            tail_pages.append(pdf.pages[i].extract_text() or "")
        tail_text = "\n".join(tail_pages)
        tail_text = re.sub(r"-\s*\n\s*", "", tail_text)

        # Список литературы
        lit = ""
        m = re.search(
            r"(?:Список\s+литературы|Литература|References|Библиографический\s+список)\s*\n(.+)",
            tail_text,
            re.DOTALL | re.IGNORECASE,
        )
        if m:
            lit_raw = m.group(1)
            lit_raw = re.split(
                r"\n\s*(?:©|Статья доступна|CC\s*BY|Creative\s*Commons)",
                lit_raw,
                maxsplit=1,
                flags=re.IGNORECASE,
            )[0]
            # Убираем колонтитулы и номера страниц
            lines = []
            for line in lit_raw.splitlines():
                s = line.strip()
                if not s:
                    continue
                if re.fullmatch(r"\d{2,3}", s):
                    continue
                if re.search(r"Вестник\s+университета|^\d{4}$", s, re.IGNORECASE):
                    continue
                lines.append(s)
            lit = "\n".join(lines).strip()

        # Текстовый фрагмент: берём 2-ю страницу (или 3-ю), убираем колонтитулы
        content = ""
        for page_idx in (1, 2, 0):
            if page_idx >= n:
                continue
            t = pdf.pages[page_idx].extract_text() or ""
            t = re.sub(r"-\s*\n\s*", "", t)
            lines = []
            for line in t.splitlines():
                s = line.strip()
                if not s:
                    continue
                if re.fullmatch(r"\d{2,3}", s):
                    continue
                if re.search(r"Вестник\s+университета", s, re.IGNORECASE):
                    continue
                lines.append(s)
            joined = _clean(" ".join(lines))
            # Ищем начало введения/основного текста
            m2 = re.search(
                r"(?:ВВЕДЕНИЕ|INTRODUCTION|Актуальность\s+темы)(.+)$",
                joined,
                re.IGNORECASE,
            )
            if m2:
                content = (m2.group(0))[:1500].strip()
            else:
                content = joined[:1500].strip()
            if len(content) > 200:
                break

    return lit, content


def _get_client(base_url: Optional[str], api_key: Optional[str]):
    if OpenAI is None:
        raise RuntimeError("Установите пакет: pip install openai")
    if base_url:
        key = api_key or "ollama"
    else:
        key = api_key or os.getenv("OPENAI_API_KEY") or ""
    if not key:
        raise RuntimeError("Не задан API-ключ")
    return OpenAI(base_url=base_url, api_key=key)


def _extract_content_from_response(resp) -> Tuple[Optional[str], Optional[str]]:
    if isinstance(resp, str):
        s = resp.strip()
        if s.startswith("{") and s.endswith("}"):
            try:
                obj = json.loads(s)
            except Exception:
                return None, f"API вернул строку (не JSON): {s[:400]}"
            if isinstance(obj, dict) and "choices" in obj:
                try:
                    return (obj["choices"][0]["message"]["content"] or "").strip(), None
                except Exception as e:
                    return None, f"API вернул JSON без content: {e} — {s[:400]}"
            return s, None
        return None, f"API вернул строку вместо JSON: {s[:400]}"

    if isinstance(resp, dict):
        if "choices" in resp:
            try:
                return (resp["choices"][0]["message"]["content"] or "").strip(), None
            except Exception as e:
                return None, f"dict без content: {e} — {str(resp)[:400]}"
        if "error" in resp:
            return None, f"API вернул error: {resp['error']}"
        return None, f"API вернул dict без choices: {str(resp)[:400]}"

    try:
        return (resp.choices[0].message.content or "").strip(), None
    except Exception as e:
        return None, f"Неожиданный формат ответа ({type(resp).__name__}): {e}"


def extract_with_llm(
    pdf_path: str,
    model: str = "GigaChat-4-37B-A4B",
    base_url: Optional[str] = None,
    api_key: Optional[str] = None,
    max_pages: int = 2,
) -> Tuple[Optional[dict], Optional[str]]:
    text = extract_text_for_llm(pdf_path, max_pages)
    if len(text.strip()) < 100:
        return None, "PDF без текстового слоя (нужен OCR)"

    client = _get_client(base_url, api_key)
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": f"Текст шапки статьи:\n\n{text}\n\nВерни JSON."},
    ]

    resp = None
    last_err = None
    try:
        resp = client.chat.completions.create(
            model=model,
            messages=messages,
            temperature=0.1,
            response_format={"type": "json_object"},
        )
    except Exception as e:
        last_err = e

    if resp is None:
        try:
            resp = client.chat.completions.create(
                model=model,
                messages=messages,
                temperature=0.1,
            )
        except Exception as e:
            return None, f"Ошибка LLM: {e or last_err}"

    content, err = _extract_content_from_response(resp)
    if err:
        return None, err
    if not content:
        return None, "LLM вернула пустой ответ"

    content = re.sub(r"^```(?:json)?\s*", "", content)
    content = re.sub(r"\s*```$", "", content)

    try:
        raw = json.loads(content)
    except Exception as e:
        return None, f"LLM вернула не JSON: {e}\n---\n{content[:400]}"

    data = normalize_llm_data(raw)

    # Локально добавляем список литературы и текстовый фрагмент (0 токенов)
    lit, content_snippet = extract_local_tail_fields(pdf_path)
    data["lit"] = lit
    data["content"] = content_snippet
    return data, None


def _split_codes(v) -> list:
    if v is None:
        return []
    if isinstance(v, str):
        v = re.split(r"[,;\s+]+", v)
    if isinstance(v, list):
        out = []
        for x in v:
            if isinstance(x, str):
                out.extend(re.split(r"[,;\s+]+", x))
        return [x.strip() for x in out if x.strip()]
    return []


def _to_short_name(fio: str) -> str:
    parts = (fio or "").split()
    if len(parts) >= 3:
        return f"{parts[0]} {parts[1][0]}.{parts[2][0]}."
    if len(parts) == 2:
        return f"{parts[0]} {parts[1][0]}."
    return fio or ""


def normalize_llm_data(raw: dict) -> dict:
    if not isinstance(raw, dict):
        raw = {}
    out = {}
    lang = str(raw.get("language") or "русский").strip().lower()
    out["language"] = "английский" if "англ" in lang else "русский"

    t = str(raw.get("type") or "article").strip().lower()
    if "рефер" in t or t == "abstract":
        out["type"] = "abstract"
    elif "курс" in t or t == "coursework":
        out["type"] = "coursework"
    elif "диплом" in t or t == "diploma":
        out["type"] = "diploma"
    elif "монограф" in t or t == "monograph":
        out["type"] = "monograph"
    else:
        out["type"] = "article"

    out["year"] = re.sub(r"\D", "", str(raw.get("year") or ""))[:4]
    out["title"] = str(raw.get("title") or "").strip()
    out["abstract"] = re.sub(r"\s+", " ", str(raw.get("abstract") or "")).strip()

    authors = raw.get("authors") or []
    if isinstance(authors, str):
        authors = [authors]
    out["authors"] = [str(a).strip() for a in authors if str(a).strip()]

    co = raw.get("coauthors") or []
    if isinstance(co, str):
        co = [co]
    out["coauthors"] = [str(a).strip() for a in co if str(a).strip()]

    out["journal"] = str(raw.get("journal") or "").strip()
    out["issue"] = str(raw.get("issue") or "").strip()
    out["pages"] = str(raw.get("pages") or "").strip()

    doi = str(raw.get("doi") or "").strip()
    out["doi"] = doi
    dp = str(raw.get("doi_prefix") or "").strip()
    if not dp and doi:
        parts = doi.split("/")
        if len(parts) >= 2:
            dp = parts[0] + "/" + "-".join(parts[1].split("-")[:2])
    out["doi_prefix"] = dp

    out["udc"] = _split_codes(raw.get("udc"))
    out["bbk"] = _split_codes(raw.get("bbk"))
    out["grnti"] = _split_codes(raw.get("grnti"))

    sci = str(raw.get("sci") or "").strip()
    sci_name = str(raw.get("sci_name") or "").strip().lower()

    if not sci or not sci_name:
        kw_raw = raw.get("keywords") or []
        if isinstance(kw_raw, str):
            kw_raw = [kw_raw]
        haystack = (
            " ".join(str(x) for x in kw_raw)
            + " "
            + out.get("title", "")
            + " "
            + " ".join(out.get("udc") or [])
        ).lower()
        if not sci_name:
            for stem, (code, name) in SCI_STEMS.items():
                if stem in haystack:
                    sci = code
                    sci_name = name
                    break
        if not sci and sci_name:
            for k, v in SCI_MAP.items():
                if k in sci_name:
                    sci = v
                    break

    out["sci"] = sci
    out["sci_name"] = sci_name

    kw = raw.get("keywords") or []
    if isinstance(kw, str):
        kw = [x.strip() for x in re.split(r"[,;]", kw) if x.strip()]
    out["keywords"] = [str(k).strip() for k in kw if str(k).strip()]

    out["biblio"] = str(raw.get("biblio") or "").strip()
    out["elibraryid"] = str(raw.get("elibraryid") or "").strip()
    out["lit"] = str(raw.get("lit") or "").strip()
    out["content"] = str(raw.get("content") or "").strip()
    return out


def extract_llm_cached(
    pdf_path: str,
    model: str,
    base_url: Optional[str] = None,
    api_key: Optional[str] = None,
    max_pages: int = 2,
    use_cache: bool = True,
) -> Tuple[Optional[dict], Optional[str]]:
    cache = Path(pdf_path).with_suffix(".llm.json")
    if use_cache and cache.exists():
        try:
            raw = json.loads(cache.read_text(encoding="utf-8"))
            data = normalize_llm_data(raw)
            # Если в кэше нет локальных полей — пробуем добрать локально без LLM
            if not data.get("lit") or not data.get("content"):
                lit, content_snip = extract_local_tail_fields(pdf_path)
                if not data.get("lit"):
                    data["lit"] = lit
                if not data.get("content"):
                    data["content"] = content_snip
            return data, None
        except Exception:
            pass
    data, err = extract_with_llm(pdf_path, model, base_url, api_key, max_pages)
    if data:
        try:
            cache.write_text(
                json.dumps(data, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except Exception:
            pass
    return data, err


def to_legacy_fields(llm_data: dict) -> dict:
    authors = llm_data.get("authors") or []
    first = authors[0] if authors else ""
    coauthors = llm_data.get("coauthors") or authors[1:]

    udk = llm_data.get("udc") or []
    return {
        "udc_raw": "+".join(udk),
        "udk_list": udk,
        "doi": llm_data.get("doi", ""),
        "doi_prefix": llm_data.get("doi_prefix", ""),
        "journal": llm_data.get("journal", ""),
        "year": llm_data.get("year", ""),
        "issue": llm_data.get("issue", ""),
        "pages": llm_data.get("pages", ""),
        "biblio": llm_data.get("biblio", ""),
        "author_full": first,
        "author_short": _to_short_name(first),
        "coauthors_llm": coauthors,
        "title": llm_data.get("title", ""),
        "abstract": llm_data.get("abstract", ""),
        "keywords": llm_data.get("keywords", []),
        "language": llm_data.get("language", "русский"),
        "type": llm_data.get("type", "article"),
        "sci_value": llm_data.get("sci") or "35",
        "sci_name": llm_data.get("sci_name", ""),
        "bbk": llm_data.get("bbk", []),
        "grnti": llm_data.get("grnti", []),
        "elibraryid": llm_data.get("elibraryid", ""),
        "lit": llm_data.get("lit", ""),
        "content": llm_data.get("content", ""),
        "_source": "llm",
    }
