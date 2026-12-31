"""
תיקון שיעור ההפרשה לאובדן כושר עבודה (א.כ.ע) בביטוח מנהלים
לפי השיעור שהיצרן החזיר בדוח המענים (היזון חוזר).

החשבות לא מעדכנות את השיעור כשהוא משתנה (בדרך כלל פעם בשנה),
ולכן ההפקדה חוזרת עם "נמצא חוסר בא.כ.ע". הפורטל מעביר לכאן את השיעורים
מהדוח האחרון, והקובץ מתוקן לפני השידור.

רשומת שיעור (rate) – dict:
    employee_id   מספר מזהה עובד
    fund_code     מספר קידוד אחיד קופה (KOD-MEZAHE-KUPA-H-P)
    policy        מספר פוליסה/חשבון (לא חובה)
    current_rate  שיעור הפרשה נוכחי לא.כ.ע
    future_rate   שיעור הפרשה עתידי לא.כ.ע (לא חובה)
    future_date   תאריך עדכון צפוי של התעריף, YYYY-MM-DD (לא חובה)
    reason        סיבת עדכון תעריף (לא חובה)
    report        שם/חודש הדוח שממנו נלקח השיעור (לא חובה)
    fix           False = רק התראה, בלי לשנות את הקובץ (ברירת מחדל: True)
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from lxml import etree

AKA_CODE = "6"  # SUG-HAFRASHA – אובדן כושר עבודה (מעביד)
CENT = Decimal("0.01")
PLACEHOLDER_REFERENCES = {"", "0", "1", "00", "000", "0000"}


def _ln(node) -> str:
    return etree.QName(node.tag).localname if isinstance(node.tag, str) else ""


def _child(parent, name):
    return next((c for c in parent if _ln(c) == name), None)


def _text(node) -> str:
    return "" if node is None or node.text is None else node.text.strip()


def _ctext(parent, name) -> str:
    return _text(_child(parent, name))


def _dec(value) -> Decimal | None:
    try:
        return Decimal(str(value).strip()) if str(value or "").strip() else None
    except InvalidOperation:
        return None


def _digits(value) -> str:
    return "".join(ch for ch in str(value or "") if ch.isdigit())


def _person_key(value) -> str:
    return _digits(value).lstrip("0")


def _add(parent, name, delta: Decimal) -> None:
    """מוסיף delta לשדה סכום – רק אם השדה כבר מלא (לא 0/ריק)."""
    node = _child(parent, name)
    value = _dec(_text(node)) if node is not None else None
    if node is None or not value:
        return
    node.text = str((value + delta).quantize(CENT))


def target_rate(rate: dict, salary_month: str) -> Decimal | None:
    """השיעור הנכון לחודש השכר: העתידי אם החודש אחרי תאריך העדכון, אחרת הנוכחי."""
    current = _dec(rate.get("current_rate"))
    future = _dec(rate.get("future_rate"))
    future_date = str(rate.get("future_date") or "")[:10]
    if future and future > 0 and future_date and not future_date.startswith("1900") and salary_month >= future_date[:7]:
        return future
    if current and current > 0:
        return current
    return None


def _index(rates: list[dict]) -> dict:
    index: dict[tuple[str, str], list[dict]] = {}
    for rate in rates or []:
        key = (_person_key(rate.get("employee_id")), _digits(rate.get("fund_code")))
        if key[0] and key[1]:
            index.setdefault(key, []).append(rate)
    return index


def _pick(candidates: list[dict], policy: str) -> dict | None:
    if not candidates:
        return None
    if policy:
        same = [r for r in candidates if _digits(r.get("policy")) == _digits(policy)]
        if same:
            return same[0]
    # בלי מספר פוליסה – רק אם יש שיעור אחד ברור לעובד בקופה
    distinct = {(str(r.get("current_rate")), str(r.get("future_rate")), str(r.get("future_date"))) for r in candidates}
    return candidates[0] if len(distinct) == 1 else None


def apply_aka_rates(tree, rates: list[dict]) -> list[dict]:
    """
    מתקן את הפרשת אובדן הכושר בביטוח מנהלים (SUG-KUPA 1) לפי rates.
    מעדכן SCHUM-HAFRASHA ו-SHIUR-HAFRASHA, את סכום ההעברה לקופה ואת רשומת הסגירה.
    אם להעברה כבר יש אסמכתא אמיתית (הכסף הועבר) – לא משנה, רק מחזיר התראה.
    מחזיר שורה לכל מבוטח שנמצא אצלו פער.
    """
    index = _index(rates)
    if not index:
        return []

    root = tree.getroot()
    results: list[dict] = []
    contributions_delta = Decimal("0")
    deposits_delta = Decimal("0")

    for block in root.xpath(".//*[local-name()='PirteiHaavaratKsafim']"):
        fund_code = _digits(_ctext(block, "KOD-MEZAHE-KUPA-H-P"))
        reference = _ctext(block, "MISPAR-ASMACHTA-LEAHAVARAT-KSAFIM")
        paid = not (reference.strip("0") in ("", "1") or reference in PLACEHOLDER_REFERENCES)
        block_delta = Decimal("0")

        for kupa in block:
            if _ln(kupa) != "PirteiKupa" or _ctext(kupa, "SUG-KUPA") != "1":
                continue
            fund_name = _ctext(kupa, "SHEM-KUPA-ETZEL-MAASIK")
            kupa_delta = Decimal("0")

            for person in kupa:
                if _ln(person) != "PirteiOved":
                    continue
                candidates = index.get((_person_key(_ctext(person, "MISPAR-MEZAHE")), fund_code))
                if not candidates:
                    continue
                name = f"{_ctext(person, 'SHEM-PRATI')} {_ctext(person, 'SHEM-MISHPACHA')}".strip()
                person_delta = Decimal("0")

                for record in person:
                    if _ln(record) != "ChodeshMaskoretVestatusOved":
                        continue
                    rate = _pick(candidates, _ctext(record, "MISPAR-POLISA-O-HESHBON"))
                    month = _ctext(record, "CHODESH-MASKORET")[:7]
                    if rate is None:
                        # כמה פוליסות עם שיעורים שונים ובקובץ אין מספר פוליסה – רק התראה
                        options = sorted({target_rate(r, month) for r in candidates} - {None})
                        for pizul in record:
                            if _ln(pizul) != "PizulHafrashotOvedBeKupa" or _ctext(pizul, "SUG-HAFRASHA") != AKA_CODE:
                                continue
                            reported = _dec(_ctext(pizul, "SHIUR-HAFRASHA"))
                            if options and (reported is None or all(abs(reported - o) >= Decimal("0.005") for o in options)):
                                amount = _dec(_ctext(pizul, "SCHUM-HAFRASHA")) or Decimal("0")
                                results.append({
                                    "עובד": name, "ת.ז": _ctext(person, "MISPAR-MEZAHE"),
                                    "חודש שכר": f"{month[5:7]}/{month[:4]}", "קופה": fund_name, "קוד קופה": fund_code,
                                    "שיעור בקובץ": f"{reported}%" if reported is not None else "ריק",
                                    "שיעור נכון": " / ".join(f"{o}%" for o in options),
                                    "סכום לפני": float(amount), "סכום אחרי": float(amount), "הפרש": 0.0,
                                    "מקור": candidates[0].get("report") or "דוח מענים", "סיבה": candidates[0].get("reason") or "",
                                    "סטטוס": "לא תוקן – לעובד כמה פוליסות ובקובץ אין מספר פוליסה",
                                })
                        continue
                    correct = target_rate(rate, month)
                    salary = _dec(_ctext(record, "SACHAR-MEDUVACH"))
                    if correct is None or not salary or salary <= 0:
                        continue

                    for pizul in record:
                        if _ln(pizul) != "PizulHafrashotOvedBeKupa" or _ctext(pizul, "SUG-HAFRASHA") != AKA_CODE:
                            continue
                        amount_node = _child(pizul, "SCHUM-HAFRASHA")
                        rate_node = _child(pizul, "SHIUR-HAFRASHA")
                        old_amount = _dec(_text(amount_node)) or Decimal("0")
                        old_rate = _dec(_text(rate_node))
                        if old_rate is None:
                            old_rate = (old_amount / salary * 100).quantize(CENT, rounding=ROUND_HALF_UP)
                        new_amount = (salary * correct / 100).quantize(CENT, rounding=ROUND_HALF_UP)
                        if abs(old_rate - correct) < Decimal("0.005") and abs(old_amount - new_amount) <= CENT:
                            continue

                        row = {
                            "עובד": name,
                            "ת.ז": _ctext(person, "MISPAR-MEZAHE"),
                            "חודש שכר": f"{month[5:7]}/{month[:4]}",
                            "קופה": fund_name,
                            "קוד קופה": fund_code,
                            "שיעור בקובץ": f"{old_rate}%",
                            "שיעור נכון": f"{correct}%",
                            "סכום לפני": float(old_amount),
                            "סכום אחרי": float(new_amount),
                            "הפרש": float((new_amount - old_amount).quantize(CENT)),
                            "מקור": rate.get("report") or "דוח מענים",
                            "סיבה": rate.get("reason") or "",
                        }
                        if paid:
                            row["סטטוס"] = "לא תוקן – הכסף כבר הועבר (יש אסמכתא)"
                        elif rate.get("fix") is False:
                            row["סטטוס"] = f"לא תוקן – לבדיקה ({rate.get('reason') or 'שיעור חריג'})"
                        else:
                            amount_node.text = str(new_amount)
                            if rate_node is not None:
                                rate_node.text = str(correct.quantize(CENT))
                            person_delta += new_amount - old_amount
                            row["סטטוס"] = "תוקן"
                        results.append(row)

                if person_delta:
                    sach = _child(person, "SachHafrashaLeOvedBekupa")
                    if sach is not None:
                        _add(sach, "SACH-HAFRASHA-LEOVED-BEKUPA", person_delta)
                    kupa_delta += person_delta

            if kupa_delta:
                sach = _child(kupa, "SachHafrashaLeKupaMaasik")
                if sach is not None:
                    _add(sach, "SACH-HAFRASHA-LEKUPA-BERAMAT-MAASIK", kupa_delta)
                block_delta += kupa_delta

        if block_delta:
            contributions_delta += block_delta
            # סכום ההעברה מתעדכן רק אם כבר היה מלא (בלי אסמכתא הוא יתמלא מהאסמכתא)
            if _dec(_ctext(block, "SCHUM-HAFKADA-KOLEL")):
                deposits_delta += block_delta
            for tag in ("SCHUM-HAFKADA-KOLEL", "SACH-HAFKADA-KUPA-H-P"):
                _add(block, tag, block_delta)

    closing = root.xpath(".//*[local-name()='ReshumatSgira']")
    if closing and (contributions_delta or deposits_delta):
        _add(closing[0], "SACH-HAFRASHOT-BAKOVETZ", contributions_delta)
        _add(closing[0], "SACH-HAFKADOT-BAKOVETZ", deposits_delta)

    return results
