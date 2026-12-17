from __future__ import annotations

"""
איחוד כמה קבצי ממשק מעסיקים (XML/DAT) של אותו מעסיק לקובץ אחד.

דוגמה: קובץ של "אלמנט" לחודש 10/2026 וקובץ לחודש 11/2026
מאוחדים לקובץ אחד שבו כל עובד מופיע פעם אחת בכל קופה,
עם רשומת ChodeshMaskoretVestatusOved לכל חודש,
וכל הסכומים (הפקדה לקופה + רשומת סגירה) מחושבים מחדש.
"""

import copy
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, InvalidOperation

from lxml import etree

from xml_service import parse_xml, to_bytes


# ============================================================
# עזרים
# ============================================================

def _ln(node) -> str:
    return etree.QName(node.tag).localname


def _children(parent, name: str) -> list:
    return [c for c in parent if isinstance(c.tag, str) and _ln(c) == name]


def _child(parent, name: str):
    found = _children(parent, name)
    return found[0] if found else None


def _all(root, name: str) -> list:
    return root.xpath(f".//*[local-name()='{name}']")


def _text(node) -> str:
    return "" if node is None or node.text is None else node.text.strip()


def _child_text(parent, name: str) -> str:
    return _text(_child(parent, name))


def _dec(value: str) -> Decimal | None:
    try:
        return Decimal(value.strip()) if value and value.strip() else None
    except InvalidOperation:
        return None


def _fmt(value: Decimal) -> str:
    return f"{value.quantize(Decimal('0.01'))}"


def _digits(value: str) -> str:
    return "".join(ch for ch in value if ch.isdigit())


def _employer_key(value: str) -> str:
    return _digits(value).lstrip("0")


def _insert_after_last(parent, new_node, sibling_name: str) -> None:
    """מכניס צומת אחרי האח האחרון באותו שם (שומר על סדר ה-XSD)."""
    siblings = _children(parent, sibling_name)
    if siblings:
        siblings[-1].addnext(new_node)
    else:
        parent.append(new_node)


# ============================================================
# מידע על קובץ (לתצוגה ולבדיקה לפני איחוד)
# ============================================================

@dataclass
class FileInfo:
    name: str
    employer_names: list[str]
    employer_ids: list[str]
    months: list[str]
    file_number: str
    total: Decimal

    @property
    def employer_key(self) -> str:
        return "|".join(sorted({_employer_key(v) for v in self.employer_ids}))

    @property
    def months_display(self) -> str:
        return ", ".join(f"{m[5:7]}/{m[:4]}" if len(m) >= 7 else m for m in self.months)


def describe_file(name: str, data: bytes) -> FileInfo:
    root = parse_xml(data).getroot()

    def uniq(tag):
        return list(dict.fromkeys(_text(n) for n in _all(root, tag) if _text(n)))

    total = sum(
        (_dec(_text(n)) or Decimal("0") for n in _all(root, "SCHUM-HAFRASHA")),
        Decimal("0"),
    )

    return FileInfo(
        name=name,
        employer_names=uniq("SHEM-MAASIK"),
        employer_ids=uniq("MISPAR-ZIHUY-MAASIK"),
        months=sorted(uniq("CHODESH-MASKORET")),
        file_number=_child_text(_all(root, "KoteretKovetz")[0], "MISPAR-HAKOVETZ")
        if _all(root, "KoteretKovetz")
        else "",
        total=total,
    )


# ============================================================
# האיחוד עצמו
# ============================================================

@dataclass
class MergeResult:
    data: bytes
    base_name: str
    warnings: list[str] = field(default_factory=list)
    summary: list[dict] = field(default_factory=list)


def _transfer_key(block) -> tuple[str, str, str]:
    return (
        _child_text(block, "KOD-MEZAHE-KUPA-H-P"),
        _employer_key(_child_text(block, "MISPAR-ZIHUY-MAASIK")),
        _child_text(block, "MISPAR-TIK-NIKUIM-MAASIK"),
    )


def _kupa_key(kupa) -> tuple[str, str]:
    return (
        _child_text(kupa, "SUG-KUPA"),
        _child_text(kupa, "MISPAR-KUPA-ETZEL-MAASIK"),
    )


def _employee_key(oved) -> tuple[str, str]:
    return (
        _child_text(oved, "SUG-MEZAHE-OVED"),
        _digits(_child_text(oved, "MISPAR-MEZAHE")).lstrip("0"),
    )


def _month_key(chodesh) -> tuple[str, str]:
    return (
        _child_text(chodesh, "CHODESH-MASKORET"),
        _child_text(chodesh, "SUG-TAKBUL"),
    )


def _add_amount(target, source, tag: str) -> None:
    """מחבר את ערך השדה tag מ-source לתוך target (אם שניהם מספרים)."""
    t_node = _child(target, tag)
    s_val = _dec(_child_text(source, tag))
    if t_node is None or s_val is None:
        return
    t_val = _dec(_text(t_node)) or Decimal("0")
    t_node.text = _fmt(t_val + s_val)


def _merge_oved(base_oved, other_oved, warnings: list[str], label: str) -> None:
    existing = {_month_key(c) for c in _children(base_oved, "ChodeshMaskoretVestatusOved")}
    for chodesh in _children(other_oved, "ChodeshMaskoretVestatusOved"):
        if _month_key(chodesh) in existing:
            warnings.append(
                f"חודש {_month_key(chodesh)[0]} מופיע אצל אותם עובדים ביותר מקובץ אחד – "
                "כל הרשומות נשמרו. כדאי לבדוק שלא הועלה אותו קובץ פעמיים."
            )
        _insert_after_last(base_oved, copy.deepcopy(chodesh), "ChodeshMaskoretVestatusOved")

    # מיון החודשים בתוך העובד
    months = _children(base_oved, "ChodeshMaskoretVestatusOved")
    if len(months) > 1:
        anchor = months[0].getprevious()
        ordered = sorted(months, key=lambda c: _child_text(c, "CHODESH-MASKORET"))
        for node in months:
            base_oved.remove(node)
        for node in reversed(ordered):
            if anchor is None:
                base_oved.insert(0, node)
            else:
                anchor.addnext(node)


def _merge_kupa(base_kupa, other_kupa, warnings: list[str], label: str) -> None:
    by_emp = {_employee_key(o): o for o in _children(base_kupa, "PirteiOved")}
    for oved in _children(other_kupa, "PirteiOved"):
        key = _employee_key(oved)
        name = f"{_child_text(oved, 'SHEM-PRATI')} {_child_text(oved, 'SHEM-MISHPACHA')}".strip()
        if key in by_emp:
            _merge_oved(by_emp[key], oved, warnings, f"{label} / {name or key[1]}")
        else:
            new_oved = copy.deepcopy(oved)
            _insert_after_last(base_kupa, new_oved, "PirteiOved")
            by_emp[key] = new_oved
    base_sum = _child(base_kupa, "SachHafrashaLeKupaMaasik")
    other_sum = _child(other_kupa, "SachHafrashaLeKupaMaasik")
    if base_sum is not None and other_sum is not None:
        _add_amount(base_sum, other_sum, "SACH-HAFKADA-LEKUPA-BERAMAT-MAASIK")


def _merge_transfer(base_block, other_block, warnings: list[str]) -> None:
    label = _child_text(base_block, "KOD-MEZAHE-KUPA-H-P")
    for tag in ("SCHUM-HAFKADA-KOLEL", "SACH-HAFKADA-KUPA-H-P"):
        _add_amount(base_block, other_block, tag)

    base_kupot = _children(base_block, "PirteiKupa")
    by_key = {_kupa_key(k): k for k in base_kupot}
    for kupa in _children(other_block, "PirteiKupa"):
        key = _kupa_key(kupa)
        target = by_key.get(key)
        if target is None:
            # אותה קופה עם מספר פנימי שונה אצל המעסיק – מתאימים לפי סוג קופה
            same_type = [k for k in _children(base_block, "PirteiKupa") if _kupa_key(k)[0] == key[0]]
            target = same_type[0] if len(same_type) == 1 else None
        if target is None:
            new_kupa = copy.deepcopy(kupa)
            _insert_after_last(base_block, new_kupa, "PirteiKupa")
            by_key[key] = new_kupa
        else:
            _merge_kupa(target, kupa, warnings, label)


def _recalculate_sub_totals(root) -> None:
    """מחשב מחדש סיכומי ביניים – רק אם הם כבר היו מלאים בקובץ."""
    for oved in _all(root, "PirteiOved"):
        sach = _child(oved, "SachHafrashaLeOvedBekupa")
        node = _child(sach, "SACH-HAFRASHA-LEOVED-BEKUPA") if sach is not None else None
        if node is not None and _text(node):
            node.text = _fmt(sum((_dec(_text(n)) or Decimal("0") for n in _all(oved, "SCHUM-HAFRASHA")), Decimal("0")))

    for kupa in _all(root, "PirteiKupa"):
        sach = _child(kupa, "SachHafrashaLeKupaMaasik")
        if sach is None:
            continue
        node = _child(sach, "SACH-HAFRASHA-LEKUPA-BERAMAT-MAASIK")
        if node is not None and _text(node):
            node.text = _fmt(sum((_dec(_text(n)) or Decimal("0") for n in _all(kupa, "SCHUM-HAFRASHA")), Decimal("0")))
        node = _child(sach, "MISPAR-AMITIM-BERAMAT-MAASIK")
        if node is not None and _text(node):
            node.text = str(len(_children(kupa, "PirteiOved")))


def _recalculate_closing(root) -> None:
    """מחשב מחדש את רשומת הסגירה (ReshumatSgira) לפי תוכן הקובץ המאוחד."""
    sgira = _all(root, "ReshumatSgira")
    if not sgira:
        return
    sgira = sgira[0]

    transfers = _all(root, "PirteiHaavaratKsafim")
    values = {
        "MISPAR-KUPOT-YATZRANIM-BAKOVETZ": str(len(transfers)),
        "MISPAR-MAASIKIM": str(len(transfers)),
        "MISPAR-RESHUMOT": str(len(_all(root, "PizulHafrashotOvedBeKupa"))),
        "MISPAR-AMITIM": str(len(_all(root, "PirteiOved"))),
        "SACH-HAFRASHOT-BAKOVETZ": _fmt(
            sum((_dec(_text(n)) or Decimal("0") for n in _all(root, "SCHUM-HAFRASHA")), Decimal("0"))
        ),
        "SACH-HAFKADOT-BAKOVETZ": _fmt(
            sum((_dec(_text(n)) or Decimal("0") for n in _all(root, "SCHUM-HAFKADA-KOLEL")), Decimal("0"))
        ),
    }
    for tag, value in values.items():
        node = _child(sgira, tag)
        if node is not None:
            node.text = value


def _dedupe_guids(root, warnings: list[str]) -> None:
    """מזהי רשומה (GUID) חייבים להיות ייחודיים – כפילות מקבלת מזהה חדש."""
    seen: set[str] = set()
    replaced = 0
    for tag in ("MISPAR-MEZAHE-RESHUMA", "MISPAR-ZIHUI"):
        for node in _all(root, tag):
            value = _text(node)
            if not value:
                continue
            if value.upper() in seen:
                node.text = str(uuid.uuid4()).upper()
                replaced += 1
            seen.add(_text(node).upper())
    if replaced:
        warnings.append(f"נמצאו {replaced} מזהי רשומה כפולים בין הקבצים – הוקצו להם מזהים חדשים.")


def _refresh_header(root) -> None:
    """קובץ מאוחד הוא קובץ חדש: מעדכנים תאריך ביצוע ומספר קובץ."""
    header = _all(root, "KoteretKovetz")
    if not header:
        return
    header = header[0]
    now = datetime.now().strftime("%Y%m%d%H%M%S")
    node = _child(header, "TAARICH-BITZUA")
    if node is not None:
        node.text = now
    node = _child(header, "MISPAR-HAKOVETZ")
    if node is not None and len(_text(node)) >= 14:
        node.text = now + _text(node)[14:]


def merge_files(files: list[tuple[str, bytes]]) -> MergeResult:
    """
    files: רשימת (שם קובץ, תוכן).
    כל הקבצים חייבים להיות של אותו מעסיק.
    הקובץ עם חודש השכר המאוחר ביותר משמש בסיס (כותרת, תאריך ערך וכו').
    """
    if len(files) < 2:
        raise ValueError("יש לבחור לפחות שני קבצים לאיחוד.")

    infos = [describe_file(name, data) for name, data in files]

    employer_keys = {info.employer_key for info in infos}
    if len(employer_keys) != 1 or not next(iter(employer_keys)):
        details = "; ".join(
            f"{i.name}: {', '.join(i.employer_names) or '?'} ({', '.join(i.employer_ids) or '?'})"
            for i in infos
        )
        raise ValueError(f"ניתן לאחד רק קבצים של אותו מעסיק. נמצאו מעסיקים שונים: {details}")

    numbers = [i.file_number for i in infos if i.file_number]
    warnings: list[str] = []
    if len(numbers) != len(set(numbers)):
        warnings.append("שני קבצים או יותר בעלי אותו MISPAR-HAKOVETZ – ייתכן שאותו קובץ הועלה פעמיים.")

    order = sorted(range(len(files)), key=lambda i: (infos[i].months[-1] if infos[i].months else ""), reverse=True)
    base_idx = order[0]
    base_tree = parse_xml(files[base_idx][1])
    base_root = base_tree.getroot()

    for idx in order[1:]:
        other_root = parse_xml(files[idx][1]).getroot()

        base_transfers = {_transfer_key(b): b for b in _all(base_root, "PirteiHaavaratKsafim")}
        for block in _all(other_root, "PirteiHaavaratKsafim"):
            key = _transfer_key(block)
            if key in base_transfers:
                _merge_transfer(base_transfers[key], block, warnings)
            else:
                # קופה שלא הופיעה בקובץ הבסיס – מוסיפים את כל הבלוק
                yeshut = _all(base_root, "YeshutGoremPoneLemislaka")[0]
                new_block = copy.deepcopy(block)
                _insert_after_last(yeshut, new_block, "PirteiHaavaratKsafim")
                base_transfers[key] = new_block

    _dedupe_guids(base_root, warnings)
    _recalculate_sub_totals(base_root)
    _recalculate_closing(base_root)
    _refresh_header(base_root)

    summary = [
        {
            "קובץ": i.name,
            "מעסיק": ", ".join(i.employer_names),
            "חודשי שכר": i.months_display,
            "סה״כ הפרשות": float(i.total),
        }
        for i in infos
    ]

    return MergeResult(
        data=to_bytes(base_tree),
        base_name=files[base_idx][0],
        warnings=list(dict.fromkeys(warnings)),
        summary=summary,
    )
