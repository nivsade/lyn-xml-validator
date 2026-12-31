from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP
from io import BytesIO
from pathlib import Path

from lxml import etree


LYN_CONSTANTS = {
    "MISPAR-GIRSAT-XML": "006",
    "KOD-SHOLECH": "6",
    "SUG-MEZAHE-SHOLECH": "5",
    "MISPAR-ZIHUI-SHOLECH": "058893207",
    "KOD-NIMAAN": "2",
    "SUG-MEZAHE-NIMAAN": "1",
    "MISPAR-ZIHUI-NIMAAN": "514813450",
    "MISPAR-TELEPHONE-KAVI-PONE-LEMISLAKA": "048220228",

    "KOD-EMTZAI-TASHLUM": "1",
    "SUG-CHESHBON-KOLET-TASHLUM": "1",
}


BANK_ZERO_REPLACEMENTS = {
    "MISPAR-CHESHBON-KOLET": "00000000000000000000",
    "MISPAR-SNIF-KOLET": "000",
    "MISPAR-CHESHBON-MAASIK": "00000000000000000000",
    "MISPAR-SNIF-MAASIK": "000",
}


CONTRIBUTION_LABELS = {
    "1": "פיצויים",
    "2": "תגמולי עובד",
    "3": "תגמולי מעסיק",
    "4": "תגמולים אחרים",
    "5": "תגמולים אחרים",
    "6": "אובדן כושר עבודה",
    "7": "הפרשה נוספת",
    "8": "הפרשה נוספת",
}


@dataclass
class Change:
    severity: str
    rule: str
    location: str
    before: str
    after: str
    explanation: str

    def to_dict(self) -> dict:
        return asdict(self)


def _local_name(node_or_tag) -> str:
    tag = node_or_tag.tag if hasattr(node_or_tag, "tag") else node_or_tag
    return etree.QName(tag).localname


def _find_all(root, local_name: str):
    return root.xpath(f".//*[local-name()='{local_name}']")


def _find_first(root, local_name: str):
    items = _find_all(root, local_name)
    return items[0] if items else None


def _find_direct(parent, local_name: str):
    return next(
        (child for child in parent if _local_name(child) == local_name),
        None,
    )


def _text(node) -> str:
    return "" if node is None or node.text is None else node.text.strip()


def _money(value) -> str:
    try:
        return str(
            Decimal(str(value)).quantize(
                Decimal("0.01"),
                rounding=ROUND_HALF_UP,
            )
        )
    except (InvalidOperation, ValueError, TypeError):
        raise ValueError(f"סכום לא תקין: {value}")


def parse_xml(data: bytes):
    parser = etree.XMLParser(
        remove_blank_text=False,
        recover=False,
        huge_tree=True,
    )
    return etree.parse(BytesIO(data), parser)


def load_xsd(xsd_path: str | Path) -> etree.XMLSchema:
    xsd_doc = etree.parse(str(xsd_path))
    return etree.XMLSchema(xsd_doc)


def validate_xsd(tree, schema: etree.XMLSchema) -> list[dict]:
    is_valid = schema.validate(tree)

    if is_valid:
        return []

    errors = []

    for err in schema.error_log:
        errors.append(
            {
                "שורה": err.line,
                "עמודה": err.column,
                "סוג": err.type_name,
                "הודעה": err.message,
            }
        )

    return errors


def infer_employer_id_type(identifier: str) -> tuple[str | None, str]:
    """Conservative prefix-based classification, not registry verification."""
    digits = ''.join(c for c in str(identifier or '') if c.isdigit()).zfill(9)
    if len(digits) != 9:
        return None, 'מספר מזהה שאינו בן 9 ספרות'
    if digits.startswith(('51', '52', '56')):
        return '1', 'זוהתה קידומת של חברה (זיהוי לפי מבנה מספר בלבד)'
    if digits.startswith('58'):
        return None, 'זוהתה קידומת עמותה 58; יש לאמת את קוד סוג המזהה במפרט המסלקה'
    if digits.startswith(('53','54','55','57')):
        return None, 'קידומת תאגיד/שותפות; נדרש אימות סוג המזהה'
    # Israeli ID checksum is useful, but does not establish tax registration.
    if sum((int(c) * (1 if i % 2 == 0 else 2) - 9 if int(c) * (1 if i % 2 == 0 else 2) > 9 else int(c) * (1 if i % 2 == 0 else 2)) for i,c in enumerate(digits)) % 10 == 0:
        return '5', 'מספר במבנה תעודת זהות; לא מהווה אישור רישום כעוסק'
    return None, 'המספר אינו מזוהה בוודאות או ספרת הביקורת אינה תקינה'


def validate_and_repair(
    data: bytes,
    employer_id_type: str | None = None,
    last_deposit_default: str = "2",
    repair_bank_zeroes: bool = True,
    accounts: dict[str, list[dict]] | None = None,
):
    tree = parse_xml(data)
    root = tree.getroot()

    changes: list[Change] = []

    # Known invalid Phoenix comprehensive pension fund identifier (209).
    fund_id_corrections = {
        "511751513000000000002090000000": "513026484000000000002090000000",
    }
    for idx, node in enumerate(_find_all(root, "KOD-MEZAHE-KUPA-H-P"), start=1):
        before = _text(node)
        after = fund_id_corrections.get(before)
        if after is not None:
            node.text = after
            changes.append(Change(
                "fixed", "fund_id_correction", f"KOD-MEZAHE-KUPA-H-P #{idx}",
                before, after, "תיקון מזהה הפניקס פנסיה מקיפה (209)",
            ))

    # ערכים קבועים של לין והמסלקה.
    for tag, required in LYN_CONSTANTS.items():
        node = _find_first(root, tag)

        if node is None:
            changes.append(
                Change(
                    "error",
                    "constant_missing",
                    tag,
                    "חסר",
                    required,
                    "השדה הקבוע חסר ולא ניתן ליצור בבטחה את בלוק האב באופן אוטומטי.",
                )
            )
            continue

        before = _text(node)

        if before != required:
            node.text = required

            changes.append(
                Change(
                    "fixed",
                    "lyn_constant",
                    tag,
                    before,
                    required,
                    "הותאם לערך הקבוע של קובץ הנשלח דרך לין למסלקה.",
                )
            )

    # Identify each employer separately; never classify from the withholding file number.
    for idx, transfer in enumerate(_find_all(root, 'PirteiHaavaratKsafim'), start=1):
        number = _text(_find_direct(transfer, 'MISPAR-ZIHUY-MAASIK'))
        suggested, explanation = infer_employer_id_type(number)
        target = employer_id_type if employer_id_type in {'1','5'} else suggested
        node = _find_direct(transfer, 'SUG-MEZAHE-MAASIK')
        if node is None:
            changes.append(Change('error','employer_id_type_missing',f'מעסיק #{idx}',number,'לא שונה','שדה סוג מזהה מעסיק חסר'))
        elif target is None:
            changes.append(Change('warning','employer_id_type_review',f'מעסיק #{idx}',_text(node),'לא שונה',explanation))
        elif _text(node) != target:
            before = _text(node)
            node.text = target
            changes.append(Change('fixed','employer_id_type',f'מעסיק #{idx}: {number}',before,target,explanation if employer_id_type is None else 'בחירה ידנית של המשתמש'))

    # תיקון אוטומטי של ערכי 0 בפרטי התשלום
    for field_name in (
        "SUG-CHESHBON-KOLET-TASHLUM",
        "KOD-EMTZAI-TASHLUM",
    ):
        for idx, element in enumerate(root.iter(), start=1):
            tag_name = element.tag.split("}")[-1]

            if tag_name == field_name and (element.text or "").strip() == "0":
                before = element.text
                element.text = "1"

                changes.append(
                    Change(
                        "fixed",
                        "payment_field",
                        f"{field_name} #{idx}",
                        before,
                        "1",
                        "ערך 0 תוקן אוטומטית ל-1.",
                    )
                )


    # תיקון סטטוס עובד 0 כאשר השכר המדווח הוא 0
    from decimal import Decimal, InvalidOperation

    for record in root.iter():
        if record.tag.split("}")[-1] != "ChodeshMaskoretVestatusOved":
            continue

        status_el = next(
            (
                el for el in record
                if el.tag.split("}")[-1]
                == "STATUS-OVED-BECHODESH-MASKORET"
            ),
            None,
        )

        salary_el = next(
            (
                el for el in record
                if el.tag.split("}")[-1] == "SACHAR-MEDUVACH"
            ),
            None,
        )

        if status_el is None or salary_el is None:
            continue

        if (status_el.text or "").strip() != "0":
            continue

        try:
            salary = Decimal((salary_el.text or "").strip())
        except InvalidOperation:
            continue

        if salary == 0:
            status_el.text = "8"

            changes.append(
                Change(
                    "fixed",
                    "employee_status",
                    "STATUS-OVED-BECHODESH-MASKORET",
                    "0",
                    "8",
                    "סטטוס עובד עודכן להיעדר שכר "
                    "לאחר זיהוי שכר מדווח 0.",
                )
            )


    # בגרסה 006 השדה HAFKADA-ACHRONA נדרש
    # בתוך כל ChodeshMaskoretVestatusOved
    # ולפני פירוט ההפרשות.
        # =========================================================
    # HAFKADA-ACHRONA
    # אם השדה כבר קיים - לא משנים את הערך.
    # אם השדה חסר - מוסיפים 1 (לא).
    # =========================================================

    salary_blocks = _find_all(
        root,
        "ChodeshMaskoretVestatusOved",
    )

    for idx, block in enumerate(
        salary_blocks,
        start=1,
    ):
        children = list(block)

        deposit_nodes = [
            child
            for child in children
            if _local_name(child) == "HAFKADA-ACHRONA"
        ]

        first_contribution = next(
            (
                child
                for child in children
                if _local_name(child) in {
                    "PizulHafrashotOvedBeKupa",
                    "SachHafrashaLeKupaBechodeshMaskoretOved",
                }
            ),
            None,
        )

        # השדה לא קיים בכלל -> מוסיפים 1 = לא
        if not deposit_nodes:

            if first_contribution is None:
                changes.append(
                    Change(
                        "error",
                        "last_deposit_missing",
                        f"רשומת שכר #{idx}",
                        "חסר",
                        "לא נוסף",
                        "HAFKADA-ACHRONA חסר ולא נמצאה נקודת הכנסה בטוחה.",
                    )
                )

            else:
                new = etree.Element(
                    first_contribution.tag.replace(
                        _local_name(first_contribution),
                        "HAFKADA-ACHRONA",
                    )
                )

                # 1 = לא
                new.text = "1"

                block.insert(
                    block.index(first_contribution),
                    new,
                )

                changes.append(
                    Change(
                        "fixed",
                        "last_deposit_added",
                        f"רשומת שכר #{idx}",
                        "חסר",
                        "1",
                        "השדה היה חסר ולכן נוסף HAFKADA-ACHRONA=1 (לא).",
                    )
                )

        # השדה כבר קיים -> לא משנים את הערך
        else:
            keep = deposit_nodes[0]

            # אם בטעות קיימים כמה מופעים - משאירים רק אחד
            for duplicate in deposit_nodes[1:]:
                block.remove(duplicate)

                changes.append(
                    Change(
                        "fixed",
                        "last_deposit_duplicate",
                        f"רשומת שכר #{idx}",
                        _text(duplicate),
                        "הוסר",
                        "נשמר מופע יחיד של HAFKADA-ACHRONA.",
                    )
                )

            # מוודאים שהשדה נמצא לפני פירוט ההפרשות
            children = list(block)

            first_contribution = next(
                (
                    child
                    for child in children
                    if _local_name(child) in {
                        "PizulHafrashotOvedBeKupa",
                        "SachHafrashaLeKupaBechodeshMaskoretOved",
                    }
                ),
                None,
            )

            if (
                first_contribution is not None
                and block.index(keep) > block.index(first_contribution)
            ):
                block.remove(keep)

                block.insert(
                    block.index(first_contribution),
                    keep,
                )

                changes.append(
                    Change(
                        "fixed",
                        "last_deposit_order",
                        f"רשומת שכר #{idx}",
                        "אחרי ההפרשות",
                        "לפני ההפרשות",
                        "תוקן מיקום HAFKADA-ACHRONA ללא שינוי בערך.",
                    )
                )

    # תיקון שדות בנק שבהם מופיע רק 0.
    if repair_bank_zeroes:
        for tag, replacement in BANK_ZERO_REPLACEMENTS.items():
            for idx, node in enumerate(
                _find_all(root, tag),
                start=1,
            ):
                before = _text(node)

                if before == "0":
                    node.text = replacement

                    changes.append(
                        Change(
                            "fixed",
                            "bank_pattern",
                            f"{tag} #{idx}",
                            before,
                            replacement,
                            "הערך הושלם באפסים לאורך הנדרש ב-XSD.",
                        )
                    )

    # מילוי פרטי חשבון הקופה לפי accounts.xlsx.
    if accounts:
        from account_lookup import find_account

        transfer_blocks = _find_all(
            root,
            "PirteiHaavaratKsafim",
        )

        for idx, block in enumerate(
            transfer_blocks,
            start=1,
        ):
            identifier_node = _find_direct(
                block,
                "KOD-MEZAHE-KUPA-H-P",
            )

            identifier = _text(identifier_node)

            company_id, fund_number = parse_fund_identifier(
                identifier
            )

            if not company_id:
                changes.append(
                    Change(
                        "error",
                        "fund_identifier_missing",
                        f"PirteiHaavaratKsafim #{idx}",
                        identifier or "חסר",
                        "לא שונה",
                        "לא ניתן לזהות את ח.פ החברה המנהלת מתוך קוד הקופה.",
                    )
                )

                continue

            account = find_account(
                accounts,
                company_id=company_id,
                fund_number=fund_number,
            )

            if account is None:
                changes.append(
                    Change(
                        "error",
                        "fund_account_not_found",
                        f"PirteiHaavaratKsafim #{idx}",
                        f"ח.פ {company_id}, קופה {fund_number}",
                        "לא שונה",
                        "לא נמצאה התאמה מתאימה בקובץ accounts.xlsx.",
                    )
                )

                continue

            bank_code = str(
                account.get("קוד בנק", "") or ""
            ).strip()

            branch_code_raw = str(
                account.get("קוד סניף", "") or ""
            ).strip()

            branch_code_digits = "".join(
                char
                for char in branch_code_raw
                if char.isdigit()
            )

            branch_code = (
                branch_code_digits.zfill(3)
                if branch_code_digits
                else ""
            )

            account_number_digits = "".join(
                char
                for char in str(
                    account.get(
                        "מספר חשבון",
                        "",
                    )
                    or ""
                )
                if char.isdigit()
            )

            account_number = (
                account_number_digits.zfill(20)
                if account_number_digits
                else ""
            )

            fund_name = str(
                account.get(
                    "שם קופה",
                    "",
                )
                or ""
            ).strip()

            values_to_update = {
                "MISPAR-BANK-KOLET": bank_code,
                "MISPAR-SNIF-KOLET": branch_code,
                "MISPAR-CHESHBON-KOLET": account_number,
            }

            for tag, required_value in values_to_update.items():
                if not required_value:
                    changes.append(
                        Change(
                            "error",
                            "fund_bank_value_missing",
                            f"{tag} בקופה #{idx}",
                            "חסר באקסל",
                            "לא שונה",
                            f"לא נמצא ערך עבור {tag} בקובץ accounts.xlsx.",
                        )
                    )

                    continue

                node = _find_direct(
                    block,
                    tag,
                )

                if node is None:
                    changes.append(
                        Change(
                            "error",
                            "fund_bank_element_missing",
                            f"{tag} בקופה #{idx}",
                            "האלמנט חסר",
                            "לא שונה",
                            "האלמנט לא קיים בבלוק ולכן לא נוסף כדי לא לשבש את סדר ה-XSD.",
                        )
                    )

                    continue

                before = _text(node)

                if before != required_value:
                    node.text = required_value

                    changes.append(
                        Change(
                            "fixed",
                            "fund_bank_details",
                            f"{tag} בקופה #{idx}",
                            before,
                            required_value,
                            (
                                f"עודכן לפי הקופה "
                                f"{fund_name or fund_number}, "
                                f"ח.פ חברה מנהלת "
                                f"{company_id}."
                            ),
                        )
                    )

    # השלמת טלפון קווי של הפונה למסלקה.
    for idx, node in enumerate(
        _find_all(
            root,
            "MISPAR-TELEPHONE-KAVI-PONE-LEMISLAKA",
        ),
        start=1,
    ):
        before = _text(node)

        xsi_nil = (
            "{http://www.w3.org/2001/XMLSchema-instance}nil"
        )

        if node.get(xsi_nil) == "true":
            del node.attrib[xsi_nil]

        if before != "048220228":
            node.text = "048220228"

            changes.append(
                Change(
                    "fixed",
                    "phone_completion",
                    (
                        "MISPAR-TELEPHONE-KAVI-PONE-LEMISLAKA "
                        f"#{idx}"
                    ),
                    before or "ריק",
                    "048220228",
                    (
                        "הושלם מספר הטלפון הקבוע של לין "
                        "והוסר xsi:nil אם היה קיים."
                    ),
                )
            )

    # השלמת מספר חשבון מעסיק ל-20 ספרות.
    for idx, node in enumerate(
        _find_all(
            root,
            "MISPAR-CHESHBON-MAASIK",
        ),
        start=1,
    ):
        before = _text(node)

        account_digits = "".join(
            char
            for char in before
            if char.isdigit()
        )

        if not account_digits:
            continue

        if len(account_digits) > 20:
            changes.append(
                Change(
                    "error",
                    "employer_account_too_long",
                    f"MISPAR-CHESHBON-MAASIK #{idx}",
                    before,
                    "לא שונה",
                    (
                        "מספר החשבון ארוך מ-20 ספרות "
                        "ולכן לא ניתן לתקן אוטומטית."
                    ),
                )
            )

            continue

        required_value = account_digits.zfill(20)

        if before != required_value:
            node.text = required_value

            changes.append(
                Change(
                    "fixed",
                    "employer_account_padding",
                    f"MISPAR-CHESHBON-MAASIK #{idx}",
                    before,
                    required_value,
                    (
                        "מספר החשבון הושלם ל-20 ספרות "
                        "באמצעות אפסים מובילים."
                    ),
                )
            )

    # ==========================================================
    # תיקון מספרי סלולר
    # ==========================================================
    #
    # מספר סלולרי תקין:
    # - בדיוק 10 ספרות
    # - מתחיל ב-05
    #
    # לדוגמה:
    # 0528785450 = תקין
    # 0500000000 = תקין
    # 0482202281 = לא תקין
    # 048220228  = לא תקין
    #
    # השדה החשוב לשגיאה 2322:
    # MISPAR-CELLULARI-ISH-KESHER-SHOLECH
    #
    # הודעת המסלקה:
    # KoteretKovetz.NetuneiGoremSholech.
    # MISPARCELLULARIISHKESHERSHOLECH
    #
    DEFAULT_MOBILE = "0500000000"

    cellular_field_names = {
        "MISPAR-CELLULARI",
        "MISPAR-CELLULARI-ISH-KESHER-SHOLECH",
        "MISPARCELLULARIISHKESHERSHOLECH",
    }

    cellular_nodes = [
        node
        for node in root.iter()
        if (
            _local_name(node) in cellular_field_names
            or "CELLULARI" in _local_name(node).upper()
        )
    ]

    for idx, node in enumerate(
        cellular_nodes,
        start=1,
    ):
        before = _text(node)
        field_name = _local_name(node)

        mobile = "".join(
            char
            for char in before
            if char.isdigit()
        )

        is_valid_mobile = (
            len(mobile) == 10
            and mobile.startswith("05")
        )

        if not is_valid_mobile:
            xsi_nil = (
                "{http://www.w3.org/2001/"
                "XMLSchema-instance}nil"
            )

            if xsi_nil in node.attrib:
                del node.attrib[xsi_nil]

            node.text = DEFAULT_MOBILE

            changes.append(
                Change(
                    "fixed",
                    "mobile_number",
                    f"{field_name} #{idx}",
                    before or "ריק",
                    DEFAULT_MOBILE,
                    (
                        "מספר סלולרי חייב להיות בן "
                        "10 ספרות ולהתחיל ב-05. "
                        "הערך תוקן ל-0500000000."
                    ),
                )
            )




        # =========================================================
    # פרטי קשר קבועים / תיקון פרטי קשר בכל הקובץ
    # =========================================================

    DEFAULT_EMAIL = "niv@ssade.co.il"
    DEFAULT_MOBILE = "0500000000"
    DEFAULT_LANDLINE = "048220228"
    DEFAULT_CITY = "חיפה"

    XSI_NIL = "{http://www.w3.org/2001/XMLSchema-instance}nil"

    # ---------------------------------------------------------
    # 1. כל כתובות המייל בקובץ מוחלפות למייל הקבוע של לין
    # מטפל בכל תג שמכיל E-MAIL:
    # עובד, מעסיק, שולח, פונה למסלקה וכו'
    # ---------------------------------------------------------
    email_nodes = root.xpath(
        ".//*[contains(local-name(), 'E-MAIL')]"
    )

    for idx, node in enumerate(email_nodes, start=1):
        before = _text(node)

        # אם האלמנט מסומן כריק, חייבים להסיר xsi:nil לפני הכנסת ערך
        if node.get(XSI_NIL) == "true":
            del node.attrib[XSI_NIL]

        if before != DEFAULT_EMAIL:
            node.text = DEFAULT_EMAIL

            changes.append(
                Change(
                    "fixed",
                    "email_standardization",
                    f"{_local_name(node)} #{idx}",
                    before or "ריק",
                    DEFAULT_EMAIL,
                    "כתובת המייל הוחלפה למייל הקבוע של לין.",
                )
            )

    # ---------------------------------------------------------
    # 2. תיקון כל מספרי הסלולר בקובץ
    # תקין רק אם:
    # - 10 ספרות
    # - מתחיל ב-05
    # אחרת: 0500000000
    # ---------------------------------------------------------
    mobile_nodes = root.xpath(
        ".//*[contains(local-name(), 'CELLULARI')]"
    )

    for idx, node in enumerate(mobile_nodes, start=1):
        before = _text(node)

        mobile = "".join(
            ch for ch in before
            if ch.isdigit()
        )

        if node.get(XSI_NIL) == "true":
            del node.attrib[XSI_NIL]

        mobile_is_valid = (
            len(mobile) == 10
            and mobile.startswith("05")
        )

        if not mobile_is_valid:
            node.text = DEFAULT_MOBILE

            changes.append(
                Change(
                    "fixed",
                    "mobile_number",
                    f"{_local_name(node)} #{idx}",
                    before or "ריק",
                    DEFAULT_MOBILE,
                    "מספר סלולרי חייב להכיל 10 ספרות ולהתחיל ב-05.",
                )
            )

    # ---------------------------------------------------------
    # 3. תיקון כל הטלפונים הקוויים בקובץ
    # תקין רק אם:
    # - 9 ספרות
    # - מתחיל ב-04 / 03 / 09
    # אחרת: 048220228
    # ---------------------------------------------------------
    landline_nodes = root.xpath(
        ".//*[contains(local-name(), 'TELEPHONE-KAVI')]"
    )

    for idx, node in enumerate(landline_nodes, start=1):
        before = _text(node)

        phone = "".join(
            ch for ch in before
            if ch.isdigit()
        )

        if node.get(XSI_NIL) == "true":
            del node.attrib[XSI_NIL]

        landline_is_valid = (
            len(phone) == 9
            and phone.startswith(("04", "03", "09"))
        )

        if not landline_is_valid:
            node.text = DEFAULT_LANDLINE

            changes.append(
                Change(
                    "fixed",
                    "landline_number",
                    f"{_local_name(node)} #{idx}",
                    before or "ריק",
                    DEFAULT_LANDLINE,
                    "טלפון קווי חייב להכיל 9 ספרות ולהתחיל ב-04, 03 או 09.",
                )
            )

    # ---------------------------------------------------------
    # 4. השלמת פרטי עובדים
    # עיר ריקה -> חיפה
    # מייל -> niv@ssade.co.il
    # סלולרי לא תקין/ריק -> 0500000000
    # ---------------------------------------------------------
    for employee_idx, employee in enumerate(
        _find_all(root, "PirteiOved"),
        start=1,
    ):
        # עיר
        city_node = _find_direct(employee, "SHEM-YISHUV")

        if city_node is not None:
            before = _text(city_node)

            if city_node.get(XSI_NIL) == "true":
                del city_node.attrib[XSI_NIL]

            if not before:
                city_node.text = DEFAULT_CITY

                changes.append(
                    Change(
                        "fixed",
                        "employee_city",
                        f"עובד #{employee_idx} - SHEM-YISHUV",
                        "ריק",
                        DEFAULT_CITY,
                        "עיר העובד הייתה ריקה ולכן הושלמה לחיפה.",
                    )
                )

        # מייל עובד
        employee_email = _find_direct(employee, "E-MAIL")

        if employee_email is not None:
            before = _text(employee_email)

            if employee_email.get(XSI_NIL) == "true":
                del employee_email.attrib[XSI_NIL]

            if before != DEFAULT_EMAIL:
                employee_email.text = DEFAULT_EMAIL

                changes.append(
                    Change(
                        "fixed",
                        "employee_email",
                        f"עובד #{employee_idx} - E-MAIL",
                        before or "ריק",
                        DEFAULT_EMAIL,
                        "מייל העובד הוחלף למייל הקבוע.",
                    )
                )

        # סלולרי עובד
        employee_mobile = _find_direct(
            employee,
            "MISPAR-CELLULARI",
        )

        if employee_mobile is not None:
            before = _text(employee_mobile)

            mobile = "".join(
                ch for ch in before
                if ch.isdigit()
            )

            if employee_mobile.get(XSI_NIL) == "true":
                del employee_mobile.attrib[XSI_NIL]

            if len(mobile) != 10 or not mobile.startswith("05"):
                employee_mobile.text = DEFAULT_MOBILE

                changes.append(
                    Change(
                        "fixed",
                        "employee_mobile",
                        f"עובד #{employee_idx} - MISPAR-CELLULARI",
                        before or "ריק",
                        DEFAULT_MOBILE,
                        "מספר הסלולר של העובד לא היה תקין.",
                    )
                )
    # תיקון MISPAR-HAKOVETZ לאורך מקסימלי של 34 תווים
    file_number_nodes = _find_all(root, "MISPAR-HAKOVETZ")
    
    for idx, node in enumerate(file_number_nodes, start=1):
        before = _text(node)

        if len(before) > 34:
            # 14 תווים ראשונים = תאריך ושעה
            timestamp = before[:14]

            # 4 תווים אחרונים = מספר סידורי
            serial = before[-4:]

            # מזהה לין הקבוע
            sender_id = "058893207"

            # המבנה הסופי באורך 34 תווים
            required_value = (
                f"{timestamp}"
                f"0000000"
                f"{sender_id}"
                f"{serial}"
            )

            node.text = required_value

            changes.append(
                Change(
                    "fixed",
                    "mispar_hakovetz_length",
                    f"MISPAR-HAKOVETZ #{idx}",
                    before,
                    required_value,
                    "מספר הקובץ היה ארוך מ-34 תווים ולכן נבנה מחדש לפי פורמט גרסה 006.",
                )
            )

    # תקנה 19: שכר נמוך מ-4,000 ₪ שבו הפרשה אחת חורגת מהטווח
    changes.extend(fix_regulation_19(root))

    return tree, changes


# ============================================================
# תקנה 19 – איזון שיעורי הפרשה בשכר נמוך
# ============================================================

REG19_SALARY_LIMIT = Decimal("4000")

# קוד הפרשה -> (שיעור מינימלי, שיעור מקסימלי) באחוזים
REG19_RANGES = {
    "1": (Decimal("6"), Decimal("8.33")),   # פיצויים
    "3": (Decimal("6.5"), Decimal("7.5")),  # תגמולי מעסיק
    "2": (Decimal("6"), Decimal("7")),      # תגמולי עובד
}

# לאן מעבירים את העודף: קודם בין רכיבי המעסיק (פיצויים <-> מעסיק)
REG19_RECEIVERS = {
    "1": ["3", "2"],
    "3": ["1", "2"],
    "2": ["3", "1"],
}


def fix_regulation_19(root) -> list[Change]:
    """
    בשכר מדווח מתחת ל-4,000 ₪: אם הפרשה אחת (פיצויים / מעסיק / עובד)
    גבוהה מהטווח המותר, מעבירים את העודף להפרשה אחרת באותו חודש
    ובאותה קופה, כך שכולן יהיו בטווח והסכום הכולל לא ישתנה.

    דוגמה: שכר 1,000, פיצויים 84 (8.4%) ומעסיק 64 (6.4%)
    -> פיצויים 83 (8.3%) ומעסיק 65 (6.5%).
    """
    cent = Decimal("0.01")
    changes: list[Change] = []

    for record in _find_all(root, "ChodeshMaskoretVestatusOved"):
        try:
            salary = Decimal(_text(_find_direct(record, "SACHAR-MEDUVACH")))
        except InvalidOperation:
            continue
        if not (Decimal("0") < salary < REG19_SALARY_LIMIT):
            continue

        # חוקת הפיצול לא רלוונטית לביטוח מנהלים
        kupa = record.getparent().getparent() if record.getparent() is not None else None
        if kupa is not None and _text(_find_direct(kupa, "SUG-KUPA")) == "1":
            continue

        by_type: dict[str, list] = {}
        for pizul in record:
            if _local_name(pizul) != "PizulHafrashotOvedBeKupa":
                continue
            code = _text(_find_direct(pizul, "SUG-HAFRASHA"))
            if code in REG19_RANGES:
                by_type.setdefault(code, []).append(pizul)

        # רק כשכל רכיב מופיע פעם אחת – אחרת לא ברור מה להעביר
        if any(len(items) > 1 for items in by_type.values()):
            continue
        items = {code: nodes[0] for code, nodes in by_type.items()}

        amounts: dict[str, Decimal] = {}
        for code, pizul in items.items():
            try:
                amounts[code] = Decimal(_text(_find_direct(pizul, "SCHUM-HAFRASHA")))
            except InvalidOperation:
                break
        if len(amounts) != len(items) or len(amounts) < 2:
            continue

        def low(code):
            return (salary * REG19_RANGES[code][0] / 100).quantize(cent, rounding=ROUND_CEILING)

        def high(code):
            value = (salary * REG19_RANGES[code][1] / 100).quantize(cent, rounding=ROUND_FLOOR)
            if code == "1":  # פיצויים: 8⅓% (שכר ÷ 12) תקין
                value = max(value, (salary / 12).quantize(cent, rounding=ROUND_HALF_UP))
            return value

        original = dict(amounts)

        for donor in list(amounts):
            excess = amounts[donor] - high(donor)
            if excess <= 0:
                continue

            receivers = [r for r in REG19_RECEIVERS[donor] if r in amounts]
            # קודם רכיב שנמצא מתחת לטווח, אחר כך רכיב שיש בו מקום
            receivers.sort(key=lambda r: amounts[r] >= low(r))

            for receiver in receivers:
                deficit = max(low(receiver) - amounts[receiver], Decimal("0"))
                move = min(
                    max(excess, deficit),
                    amounts[donor] - low(donor),
                    high(receiver) - amounts[receiver],
                )
                if move >= excess:
                    amounts[donor] -= move
                    amounts[receiver] += move
                    break

        moved = [code for code in amounts if amounts[code] != original[code]]
        if not moved:
            continue

        person = record.getparent()
        name = f"{_text(_find_direct(person, 'SHEM-PRATI'))} {_text(_find_direct(person, 'SHEM-MISHPACHA'))}".strip()
        month = _text(_find_direct(record, "CHODESH-MASKORET"))[:7]

        for code in moved:
            pizul = items[code]
            rate = (amounts[code] / salary * 100).quantize(cent, rounding=ROUND_HALF_UP)
            _find_direct(pizul, "SCHUM-HAFRASHA").text = str(amounts[code].quantize(cent))
            rate_node = _find_direct(pizul, "SHIUR-HAFRASHA")
            if rate_node is not None:
                rate_node.text = str(rate)

            changes.append(
                Change(
                    "fixed",
                    "regulation_19",
                    f"{name} | {month} | {CONTRIBUTION_LABELS.get(code, code)}",
                    str(original[code].quantize(cent)),
                    f"{amounts[code].quantize(cent)} ({rate}%)",
                    "תקנה 19: שכר מתחת ל-4,000 ₪ והפרשה אחת חרגה מהטווח – "
                    "הסכום הועבר בין ההפרשות, הסכום הכולל לא השתנה.",
                )
            )

    return changes


# ============================================================
# התראות: תקנה 19 / חוקת הפיצול / קרן השתלמות
# ============================================================

# חברות שדוחות גם הפרש של שקלים בודדים בין הסכום לשיעור (פנסיה / השתלמות בלבד)
STRICT_AMOUNT_COMPANIES = {
    "512244146": "כלל פנסיה וגמל",
    "512245812": "מנורה מבטחים פנסיה וגמל",
    "520019688": "מבטחים (מנורה)",
    "520027715": "אומגה (מנורה)",
    "513173393": "אלטשולר שחם",
}
STRICT_FUND_TYPES = ("2", "4")

FUND_TYPE_LABELS = {
    "1": "ביטוח מנהלים",
    "2": "קרן פנסיה",
    "3": "קופת גמל",
    "4": "קרן השתלמות",
}


def check_contribution_rules(tree) -> list[dict]:
    """
    בדיקה בלבד (לא משנה את הקובץ). מעבר אחד על הקובץ – לא מאט את התיקון.

    1. הסכום תואם לשיעור המדווח (SCHUM מול SACHAR × SHIUR) – רק בפנסיה /
       השתלמות של כלל, מנורה ואלטשולר, שדוחות גם הפרש של שקלים בודדים.
       אצל השאר הפרש קטן לא מעניין – בפנסיה וגמל נבדק רק אם האחוז בפועל
       יצא מהטווח (סעיף 2).
    2. פנסיה / גמל, לפי האחוז בפועל (סכום ÷ שכר):
       פיצויים 6%–8.33%, מעסיק 6.5%–7.5%, עובד 6%–7%.
       לא נבדק בביטוח מנהלים.
    3. קרן השתלמות: מעסיק עד 7.5% ויחס עובד:מעסיק של 1:3 (2.5% / 7.5%).
    """
    cent = Decimal("0.01")
    tolerance = Decimal("0.05")
    alerts: list[dict] = []

    def pct(amount, salary):
        return f"{(amount / salary * 100).quantize(cent, rounding=ROUND_HALF_UP)}%"

    for kupa in _find_all(tree.getroot(), "PirteiKupa"):
        fund_type = _text(_find_direct(kupa, "SUG-KUPA"))
        transfer = kupa.getparent()
        company_id = _text(_find_direct(transfer, "KOD-MEZAHE-KUPA-H-P"))[:9] if transfer is not None else ""
        strict = fund_type in STRICT_FUND_TYPES and company_id in STRICT_AMOUNT_COMPANIES
        # הפרש של שקלים בודדים ביחס 1:3 בהשתלמות – רק אצל החברות המחמירות
        ratio_tolerance = tolerance if strict else Decimal("5")
        fund_name = _text(_find_direct(kupa, "SHEM-KUPA-ETZEL-MAASIK")) or FUND_TYPE_LABELS.get(fund_type, "")

        for person in kupa:
            if _local_name(person) != "PirteiOved":
                continue
            name = f"{_text(_find_direct(person, 'SHEM-PRATI'))} {_text(_find_direct(person, 'SHEM-MISHPACHA'))}".strip()
            person_id = _text(_find_direct(person, "MISPAR-MEZAHE"))

            for record in person:
                if _local_name(record) != "ChodeshMaskoretVestatusOved":
                    continue
                try:
                    salary = Decimal(_text(_find_direct(record, "SACHAR-MEDUVACH")))
                except InvalidOperation:
                    continue
                if salary <= 0:
                    continue
                month = _text(_find_direct(record, "CHODESH-MASKORET"))
                month = f"{month[5:7]}/{month[:4]}" if len(month) >= 7 else month

                def alert(check, detail):
                    alerts.append({
                        "עובד": name,
                        "ת.ז": person_id,
                        "חודש שכר": month,
                        "קופה": fund_name,
                        "סוג קופה": FUND_TYPE_LABELS.get(fund_type, fund_type),
                        "בדיקה": check,
                        "פירוט": detail,
                    })

                amounts: dict[str, Decimal] = {}
                for pizul in record:
                    if _local_name(pizul) != "PizulHafrashotOvedBeKupa":
                        continue
                    code = _text(_find_direct(pizul, "SUG-HAFRASHA"))
                    try:
                        amount = Decimal(_text(_find_direct(pizul, "SCHUM-HAFRASHA")))
                    except InvalidOperation:
                        continue
                    amounts[code] = amounts.get(code, Decimal("0")) + amount
                    label = CONTRIBUTION_LABELS.get(code, code)

                    # 1. סכום מול שיעור מדווח
                    try:
                        rate = Decimal(_text(_find_direct(pizul, "SHIUR-HAFRASHA")))
                    except InvalidOperation:
                        rate = None
                    if rate and strict:
                        expected = (salary * rate / 100).quantize(cent, rounding=ROUND_HALF_UP)
                        candidates = [expected]
                        if rate == Decimal("8.33"):
                            candidates.append((salary / 12).quantize(cent, rounding=ROUND_HALF_UP))  # 8⅓%
                        if all(abs(amount - c) > tolerance for c in candidates):
                            alert(
                                f"סכום לא תואם לשיעור ({STRICT_AMOUNT_COMPANIES[company_id]})",
                                f"{label}: שיעור מדווח {rate}% → צפוי {expected} ₪, "
                                f"בפועל {amount} ₪ ({pct(amount, salary)})",
                            )

                # 2. טווחים – פנסיה / גמל (לא רלוונטי לביטוח מנהלים)
                if fund_type in ("2", "3"):
                    checks = [
                        ("פיצויים", amounts.get("1"), REG19_RANGES["1"]),
                        ("מעסיק", amounts.get("3"), REG19_RANGES["3"]),
                        ("עובד", amounts.get("2"), REG19_RANGES["2"]),
                    ]
                    for label, amount, (low, high) in checks:
                        if amount is None:
                            continue
                        min_amount = (salary * low / 100).quantize(cent, rounding=ROUND_CEILING)
                        max_amount = (salary * high / 100).quantize(cent, rounding=ROUND_FLOOR)
                        if label == "פיצויים":  # 8⅓% (שכר ÷ 12) תקין
                            max_amount = max(max_amount, (salary / 12).quantize(cent, rounding=ROUND_HALF_UP))
                        if amount < min_amount - cent or amount > max_amount + cent:
                            alert(
                                "מחוץ לטווח תקנה 19 / חוקת הפיצול",
                                f"{label}: {amount} ₪ = {pct(amount, salary)} "
                                f"(מותר {low}%–{high}%, כלומר {min_amount}–{max_amount} ₪)",
                            )

                # 3. קרן השתלמות
                if fund_type == "4":
                    employee = amounts.get("2")
                    employer = amounts.get("3")
                    if employer is not None:
                        max_employer = (salary * Decimal("7.5") / 100).quantize(cent, rounding=ROUND_FLOOR)
                        if employer > max_employer + (cent if strict else ratio_tolerance):
                            alert(
                                "קרן השתלמות – מעל 7.5%",
                                f"מעסיק: {employer} ₪ = {pct(employer, salary)} (מקסימום {max_employer} ₪)",
                            )
                    if employer is not None and employee is not None and abs(employer - employee * 3) > ratio_tolerance:
                        alert(
                            "קרן השתלמות – יחס שונה מ-1:3",
                            f"עובד {employee} ₪ ({pct(employee, salary)}) | "
                            f"מעסיק {employer} ₪ ({pct(employer, salary)}) | "
                            f"צפוי מעסיק {(employee * 3).quantize(cent)} ₪",
                        )

    return alerts


# ============================================================
# בדיקות תשלום לפני שידור
# (השגיאות הנפוצות בדוח המענים: תשלום לא אותר, לא דווח סכום,
#  עודף/חוסר תשלום, אסמכתא חסרה, פרטי בנק קולט לא תואמים)
# ============================================================

PLACEHOLDER_REFERENCES = {"", "0", "1", "00", "000", "0000"}


def _block_contributions(block) -> Decimal:
    total = Decimal("0")
    for node in _find_all(block, "SCHUM-HAFRASHA"):
        try:
            total += Decimal(_text(node))
        except InvalidOperation:
            pass
    return total.quantize(Decimal("0.01"))


def check_payment_readiness(tree) -> list[dict]:
    """
    בדיקה בלבד. לכל העברת כספים (PirteiHaavaratKsafim) בקובץ:
    רמה "שגיאה" – כמעט בטוח יחזור כשגיאה מהיצרן; "אזהרה" – כדאי לבדוק.
    """
    cent = Decimal("0.01")
    issues: list[dict] = []

    for idx, block in enumerate(_find_all(tree.getroot(), "PirteiHaavaratKsafim"), start=1):
        fund_name = next(
            (_text(_find_direct(k, "SHEM-KUPA-ETZEL-MAASIK")) for k in block
             if _local_name(k) == "PirteiKupa" and _text(_find_direct(k, "SHEM-KUPA-ETZEL-MAASIK"))),
            "",
        ) or _text(_find_direct(block, "KOD-MEZAHE-KUPA-H-P"))
        months = sorted({_text(n)[:7] for n in _find_all(block, "CHODESH-MASKORET") if _text(n)})
        months_label = ", ".join(f"{m[5:7]}/{m[:4]}" for m in months)

        def issue(level, check, detail):
            issues.append({
                "רמה": level,
                "העברה": idx,
                "קופה": fund_name,
                "חודשי שכר": months_label,
                "בדיקה": check,
                "פירוט": detail,
            })

        contributions = _block_contributions(block)
        if contributions <= 0:
            continue  # דיווח סטטוס בלבד, בלי כסף

        def amount_of(tag):
            try:
                return Decimal(_text(_find_direct(block, tag)) or "0")
            except InvalidOperation:
                return Decimal("0")

        total = amount_of("SCHUM-HAFKADA-KOLEL")
        to_fund = amount_of("SACH-HAFKADA-KUPA-H-P")

        if total <= 0:
            issue("שגיאה", "לא דווח סכום התשלום",
                  f"SCHUM-HAFKADA-KOLEL הוא 0, וסכום ההפרשות {contributions} ₪. יש לצרף אסמכתא.")
        else:
            if abs(total - to_fund) > cent:
                issue("שגיאה", "סכום הפקדה לא עקבי",
                      f"SCHUM-HAFKADA-KOLEL {total} ₪ ≠ SACH-HAFKADA-KUPA-H-P {to_fund} ₪")
            diff = (total - contributions).quantize(cent)
            if abs(diff) > cent:
                issue("אזהרה", "עודף תשלום" if diff > 0 else "חוסר תשלום",
                      f"הועבר {total} ₪, סכום ההפרשות {contributions} ₪ (הפרש {diff} ₪)")

        # לפי דוח המענים 11/2026 (שגיאה 43 – "תשלום לא אותר בחשבון יצרן"):
        # תאריך ערך ישן מ-45 יום – 55% נכשלו, עד 14 יום – 2%.
        # אסמכתא "1"/"000" – 6.7% מול 2.8% עם אסמכתא אמיתית.
        # (תאריך ערך ריק בדוח המענים כנראה ממולא ע"י הקופה רק כשאיתרה את הכסף,
        #  ולכן אינו מעיד על הקובץ שנשלח; כאן בודקים את הקובץ עצמו.)
        reference = _text(_find_direct(block, "MISPAR-ASMACHTA-LEAHAVARAT-KSAFIM"))
        if reference.strip("0") in ("", "1") or reference in PLACEHOLDER_REFERENCES:
            issue("אזהרה", "אסמכתא חסרה",
                  f"מספר אסמכתא '{reference or 'ריק'}' – פי 2.4 יותר תשלומים לא מאותרים. מומלץ לצרף אסמכתא.")

        value_date_text = _text(_find_direct(block, "TAARICH-ERECH-HAFKADA-LEKUPA"))
        try:
            value_date = date.fromisoformat(value_date_text[:10])
        except ValueError:
            value_date = None
        if value_date is None or value_date.year < 2000:
            issue("שגיאה", "תאריך ערך חסר",
                  f"תאריך ערך '{value_date_text or 'ריק'}' – בלי תאריך ההעברה בפועל הקופה מתקשה לאתר את הכסף. "
                  "יש לצרף אסמכתא או למלא את תאריך ההעברה.")
        else:
            age = (date.today() - value_date).days
            if age > 45:
                issue("שגיאה", "תאריך ערך ישן",
                      f"הכסף הועבר ב-{value_date:%d/%m/%Y}, לפני {age} ימים. תשלום שמדווח יותר מ-45 יום "
                      "אחרי ההעברה לרוב לא מאותר (שגיאה 43). כדאי לשלוח לקופה גם את האסמכתא.")
            elif age > 14:
                issue("אזהרה", "תאריך ערך לא עדכני",
                      f"הכסף הועבר ב-{value_date:%d/%m/%Y}, לפני {age} ימים. כדאי לשדר בהקדם.")

        payee = _digits(_text(_find_direct(block, "MISPAR-CHESHBON-KOLET")))
        if not payee.strip("0"):
            issue("שגיאה", "חשבון קולט חסר",
                  "מספר החשבון של החברה המנהלת הוא 0 – הקופה לא נמצאה ב-accounts.xlsx.")

        payer = _digits(_text(_find_direct(block, "MISPAR-CHESHBON-MAASIK")))
        if not payer.strip("0"):
            issue("אזהרה", "חשבון מעסיק חסר",
                  "מספר חשבון המעסיק הוא 0 – קשה ליצרן לאתר את ההעברה. מתמלא מהאסמכתא.")

    return issues


def fund_display_name(transfer_block, kupa, accounts=None) -> str:
    """שם הקופה / בית ההשקעות לתצוגה, למשל "כלל פנסיה": קודם מ-accounts.xlsx, אחרת מהקובץ."""
    if accounts and transfer_block is not None:
        from account_lookup import find_account

        company_id, fund_number = parse_fund_identifier(
            _text(_find_direct(transfer_block, "KOD-MEZAHE-KUPA-H-P"))
        )
        account = find_account(accounts, company_id=company_id, fund_number=fund_number) if company_id else None
        name = str((account or {}).get("שם קופה") or "").strip()
        if name and name.lower() != "nan":
            return name
    return _text(_find_direct(kupa, "SHEM-KUPA-ETZEL-MAASIK")) if kupa is not None else ""


def extract_contributions(tree, accounts=None) -> list[dict]:
    root = tree.getroot()

    rows: list[dict] = []
    row_number = 0
    fund_names: dict[int, str] = {}

    for person in _find_all(
        root,
        "PirteiOved",
    ):
        first = _text(
            _find_direct(
                person,
                "SHEM-PRATI",
            )
        )

        last = _text(
            _find_direct(
                person,
                "SHEM-MISHPACHA",
            )
        )

        person_id = _text(
            _find_direct(
                person,
                "MISPAR-MEZAHE",
            )
        )

        kupa = person.getparent()
        if id(kupa) not in fund_names:
            fund_names[id(kupa)] = fund_display_name(
                kupa.getparent() if kupa is not None else None, kupa, accounts
            )
        fund_name = fund_names[id(kupa)]

        salary_blocks = person.xpath(
            "./*[local-name()='ChodeshMaskoretVestatusOved']"
        )

        for salary_block in salary_blocks:
            salary = _text(
                _find_direct(
                    salary_block,
                    "SACHAR-MEDUVACH",
                )
            )

            month = _text(
                _find_direct(
                    salary_block,
                    "CHODESH-MASKORET",
                )
            )

            last_dep = _text(
                _find_direct(
                    salary_block,
                    "HAFKADA-ACHRONA",
                )
            )

            contributions = salary_block.xpath(
                "./*[local-name()='PizulHafrashotOvedBeKupa']"
            )

            for contribution in contributions:
                row_number += 1

                kind = _text(
                    _find_direct(
                        contribution,
                        "SUG-HAFRASHA",
                    )
                )

                contribution_rate = _text(
                    _find_direct(
                        contribution,
                        "SHIUR-HAFRASHA",
                    )
                )

                contribution_amount = _text(
                    _find_direct(
                        contribution,
                        "SCHUM-HAFRASHA",
                    )
                )

                rows.append(
                    {
                        "מספר רשומה": row_number,
                        "שם עובד": f"{first} {last}".strip(),
                        "ת.ז": person_id,
                        "קופה": fund_name,
                        "חודש שכר": month,
                        "שכר מדווח": float(
                            salary or 0
                        ),
                        "הפקדה אחרונה": last_dep,
                        "קוד הפרשה": kind,
                        "סוג הפרשה": (
                            CONTRIBUTION_LABELS.get(
                                kind,
                                f"קוד {kind}",
                            )
                        ),
                        "שיעור הפרשה": float(
                            contribution_rate or 0
                        ),
                        "סכום הפרשה": float(
                            contribution_amount or 0
                        ),
                    }
                )

    return rows


def build_employee_summary(
    contribution_rows: list[dict],
) -> list[dict]:
    grouped: dict[tuple, dict] = {}

    for row in contribution_rows:
        key = (
            row["שם עובד"],
            row["ת.ז"],
            row.get("קופה", ""),
            row["חודש שכר"],
            row["שכר מדווח"],
            row["הפקדה אחרונה"],
        )

        if key not in grouped:
            grouped[key] = {
                "שם עובד": row["שם עובד"],
                "ת.ז": row["ת.ז"],
                "קופה": row.get("קופה", ""),
                "חודש שכר": row["חודש שכר"],
                "שכר מדווח": row["שכר מדווח"],
                "הפקדה אחרונה": row["הפקדה אחרונה"],
                "תגמולי עובד": 0.0,
                "תגמולי מעסיק": 0.0,
                "פיצויים": 0.0,
                "אובדן כושר עבודה": 0.0,
                "הפרשות אחרות": 0.0,
                "סה״כ הפרשות": 0.0,
            }

        amount = float(
            row["סכום הפרשה"] or 0
        )

        kind = str(
            row["קוד הפרשה"]
        )

        target = {
            "1": "פיצויים",
            "2": "תגמולי עובד",
            "3": "תגמולי מעסיק",
            "6": "אובדן כושר עבודה",
        }.get(
            kind,
            "הפרשות אחרות",
        )

        grouped[key][target] = round(grouped[key][target] + amount, 2)
        grouped[key]["סה״כ הפרשות"] = round(grouped[key]["סה״כ הפרשות"] + amount, 2)

    return list(
        grouped.values()
    )


def _digits(value: str) -> str:
    return "".join(
        char
        for char in str(value or "")
        if char.isdigit()
    )


def parse_fund_identifier(
    identifier: str,
) -> tuple[str, str]:
    """
    KOD-MEZAHE-KUPA-H-P בנוי מ-30 ספרות.

    9 הספרות הראשונות הן ח.פ החברה המנהלת.

    מספר הקופה מופיע בחלק שאחרי הח.פ
    כשהוא מוקף באפסים.

    לדוגמה:

    513026484000000000002090000000

    יהפוך ל:

    ח.פ 513026484
    מספר קופה 209
    """

    digits = _digits(
        identifier
    )

    if len(digits) < 9:
        return "", ""

    company_id = digits[:9]

    remaining = digits[9:]

    # לפי מבנה הקוד,
    # שבע הספרות האחרונות הן מילוי.
    if len(remaining) > 7:
        fund_part = remaining[:-7]
    else:
        fund_part = remaining

    fund_number = fund_part.lstrip("0")

    return company_id, fund_number


def extract_fund_deposits(
    tree,
    accounts: dict[str, list[dict]],
) -> list[dict]:
    """
    מפיק טבלה מרוכזת של הקופות
    והסכום להפקדה בכל קופה.
    """

    root = tree.getroot()

    grouped: dict[
        tuple[str, str],
        dict,
    ] = {}

    transfer_blocks = _find_all(
        root,
        "PirteiHaavaratKsafim",
    )

    for block_index, transfer_block in enumerate(
        transfer_blocks,
        start=1,
    ):
        identifier_node = _find_direct(
            transfer_block,
            "KOD-MEZAHE-KUPA-H-P",
        )

        identifier = _text(
            identifier_node
        )

        company_id, fund_number = parse_fund_identifier(
            identifier
        )

        # חישוב הסכום בפועל מתוך
        # כל רשומות ההפרשה בקופה.
        contribution_nodes = transfer_block.xpath(
            ".//*[local-name()='SCHUM-HAFRASHA']"
        )

        total_amount = Decimal("0")

        for contribution_node in contribution_nodes:
            value = _text(
                contribution_node
            )

            if not value:
                continue

            try:
                total_amount += Decimal(
                    value
                )

            except InvalidOperation:
                continue

        account = None

        if company_id:
            # הייבוא נמצא כאן כדי למנוע
            # תלות מעגלית בין הקבצים.
            from account_lookup import find_account

            account = find_account(
                accounts,
                company_id=company_id,
                fund_number=fund_number,
            )

        if account:
            fund_name = account.get(
                "שם קופה",
                "",
            )

            company_name = account.get(
                "שם חברה",
                "",
            )

            matched_fund_number = account.get(
                "מספר קופה",
                fund_number,
            )

            bank_code = account.get(
                "קוד בנק",
                "",
            )

            branch_code = account.get(
                "קוד סניף",
                "",
            )

            account_number_raw = str(
                account.get(
                    "מספר חשבון",
                    "",
                )
                or ""
            ).strip()

            account_number = "".join(
                char
                for char in account_number_raw
                if char.isdigit()
            ).zfill(20)

            bank_account = account.get(
                "פרטי חשבון",
                "",
            )

            match_status = "זוהה"

        else:
            fund_name_node = transfer_block.xpath(
                ".//*[local-name()='SHEM-KUPA-ETZEL-MAASIK']"
            )

            fund_name = (
                _text(fund_name_node[0])
                if fund_name_node
                else "לא זוהה"
            )

            company_name = ""
            matched_fund_number = fund_number
            bank_code = ""
            branch_code = ""
            account_number = ""
            bank_account = ""
            match_status = "לא זוהה באקסל"

        key = (
            company_id,
            matched_fund_number or fund_number,
        )

        if key not in grouped:
            grouped[key] = {
                "שם חברה מנהלת": company_name,
                "שם קופה": fund_name,
                "ח.פ חברה מנהלת": company_id,
                "מספר קופה": (
                    matched_fund_number
                    or fund_number
                ),
                "סכום להפקדה": 0.0,
                "קוד בנק": bank_code,
                "קוד סניף": branch_code,
                "מספר חשבון": account_number,
                "פרטי חשבון": bank_account,
                "סטטוס זיהוי": match_status,
                "קוד קופה מהקובץ": identifier,
            }

        grouped[key][
            "סכום להפקדה"
        ] += float(
            total_amount
        )

    rows = list(
        grouped.values()
    )

    for row in rows:
        row["סכום להפקדה"] = round(
            float(
                row["סכום להפקדה"]
            ),
            2,
        )

    return rows


def to_bytes(tree) -> bytes:
    return etree.tostring(
        tree,
        encoding="UTF-8",
        xml_declaration=True,
        pretty_print=True,
    )
