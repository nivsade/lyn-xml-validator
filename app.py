from __future__ import annotations

from io import BytesIO
from pathlib import Path

import pandas as pd
import streamlit as st
from openpyxl import load_workbook

from account_lookup import load_accounts
from excel_service import build_excel
from xml_service import (
    build_employee_summary,
    check_contribution_rules,
    check_payment_readiness,
    extract_contributions,
    extract_fund_deposits,
    load_xsd,
    to_bytes,
    validate_and_repair,
    validate_xsd,
)

import re

from merge_service import describe_file, merge_files
import portal_hook


def is_valid_dat_filename(filename: str) -> bool:
    """
    בודק אם שם הקובץ כבר בפורמט התקין של ממשק המעסיקים.
    דוגמה:
    006000058893207EMPONG000006202608130927000001.DAT
    """

    pattern = (
        r"^006000"
        r"\d{9}"
        r"EMPONG"
        r"000006"
        r"\d{14}"
        r"\d{4}"
        r"\.DAT$"
    )

    return re.fullmatch(pattern, filename.upper()) is not None


def build_correct_dat_filename(tree) -> str:
    """
    יוצר שם קובץ DAT תקין לפי הנתונים שבתוך ה-XML.
    """

    root = tree.getroot()

    def get_text(tag: str) -> str:
        nodes = root.xpath(
            f".//*[local-name()='{tag}']"
        )

        if not nodes:
            return ""

        return (nodes[0].text or "").strip()

    sender_id = "".join(
        ch
        for ch in get_text("MISPAR-ZIHUI-SHOLECH")
        if ch.isdigit()
    )

    version = get_text("MISPAR-GIRSAT-XML") or "006"
    file_number = get_text("MISPAR-HAKOVETZ")

    if not sender_id:
        sender_id = "058893207"

    sender_id = sender_id.zfill(9)

    if len(file_number) < 14:
        raise ValueError(
            "לא ניתן ליצור שם קובץ תקין: MISPAR-HAKOVETZ אינו תקין."
        )

    timestamp = file_number[:14]
    serial = file_number[-4:] if len(file_number) >= 4 else "0001"

    return (
        f"006000"
        f"{sender_id}"
        f"EMPONG"
        f"000{version}"
        f"{timestamp}"
        f"{serial}"
        f".DAT"
    )

# ============================================================
# פונקציה ליצירת Excel עם גיליון אחד בלבד
# ============================================================

def extract_single_sheet_excel(
    excel_bytes: bytes,
    sheet_name: str,
) -> bytes | None:
    """
    יוצר קובץ Excel חדש שמכיל רק גיליון אחד
    מתוך קובץ Excel קיים.

    אם אין התאמה מדויקת בשם,
    מנסה לזהות אוטומטית גיליון סיכום קופות/הפקדות.
    """

    source = BytesIO(excel_bytes)
    workbook = load_workbook(source)

    target_sheet = None

    # 1. התאמה מדויקת
    if sheet_name in workbook.sheetnames:
        target_sheet = sheet_name

    # 2. שמות אפשריים נוספים
    if target_sheet is None:
        possible_names = [
            "סיכום קופות והפקדות",
            "סיכום קופות",
            "קופות והפקדות",
            "סיכום הפקדות",
            "סיכום פקודות והפקדות",
        ]

        for possible_name in possible_names:
            if possible_name in workbook.sheetnames:
                target_sheet = possible_name
                break

    # 3. חיפוש לפי מילות מפתח
    if target_sheet is None:
        for current_sheet in workbook.sheetnames:
            if (
                "קופות" in current_sheet
                or "הפקדות" in current_sheet
            ):
                target_sheet = current_sheet
                break

    # אם עדיין לא נמצא גיליון
    if target_sheet is None:
        return None

    # מוחקים את כל הגיליונות האחרים
    for current_sheet in workbook.sheetnames.copy():
        if current_sheet != target_sheet:
            del workbook[current_sheet]

    output = BytesIO()
    workbook.save(output)

    return output.getvalue()


# ============================================================
# הגדרות
# ============================================================

BASE_DIR = Path(__file__).resolve().parent

XSD_PATH = (
    BASE_DIR
    / "mimshak_maasikim_shotef_xsd_schema_006.xsd.xml"
)

ACCOUNTS_PATH = BASE_DIR / "accounts.xlsx"


# ============================================================
# הגדרות Streamlit
# ============================================================

if not portal_hook.embedded():
    st.set_page_config(
        page_title="LYN XML Fix",
        page_icon="✅",
        layout="wide",
    )

st.markdown(
    """
    <style>
    html, body, [class*='css'] {
        direction: rtl;
    }

    [data-testid='stDataFrame'] {
        direction: rtl;
    }

    .block-container {
        padding-top: 2rem;
        max-width: 1250px;
    }
    </style>
    """,
    unsafe_allow_html=True,
)


# ============================================================
# כותרת
# ============================================================

st.title("תיקון קובץ XML והפקת טבלת עובדים")

st.caption(
    "מעלים קובץ XML/DAT ומקבלים "
    "קובץ מתוקן ו-Excel עם העובדים וההפרשות."
)


# ============================================================
# Sidebar
# ============================================================

MODES = ["תיקון קובץ", "איחוד קבצים של אותו מעסיק"]
EMPLOYER_OPTIONS = ["ללא שינוי", "ח.פ – קוד 1", "עוסק מורשה – קוד 5"]

if portal_hook.embedded():
    # בתוך הפורטל הסרגל הצדדי שייך לתפריט הפורטל, ולכן הבחירות מופיעות בראש העמוד
    work_mode = st.radio("מצב עבודה", MODES, horizontal=True)
    col_type, col_bank = st.columns(2)
    with col_type:
        employer_option = st.selectbox("סוג מעסיק", EMPLOYER_OPTIONS)
    with col_bank:
        st.write("")
        repair_banks = st.checkbox("לתקן שדות בנק שערכם 0", value=True)
else:
    with st.sidebar:
        st.header("מצב עבודה")
        work_mode = st.radio("בחר מצב", MODES, label_visibility="collapsed")
        st.header("הגדרות")
        employer_option = st.selectbox("סוג מעסיק", EMPLOYER_OPTIONS)
        repair_banks = st.checkbox("לתקן שדות בנק שערכם 0", value=True)

employer_type = {
    "ח.פ – קוד 1": "1",
    "עוסק מורשה – קוד 5": "5",
}.get(employer_option)


# ============================================================
# העלאת קובץ
# ============================================================

is_merged = work_mode == "איחוד קבצים של אותו מעסיק"


@st.cache_data(show_spinner="מאחד קבצים...")
def cached_merge(files: tuple[tuple[str, bytes], ...]):
    # שמירה במטמון: הקובץ המאוחד (ומספר הקובץ שלו) לא משתנה בכל רענון מסך
    return merge_files(list(files))


if not is_merged:

    uploaded = st.file_uploader(
        "בחר קובץ XML או DAT",
        type=[
            "xml",
            "dat",
            "DAT",
        ],
    )

    if not uploaded:

        st.info(
            "יש להעלות קובץ כדי להתחיל."
        )

        st.stop()

    source_bytes = uploaded.getvalue()
    source_name = uploaded.name

else:

    # ========================================================
    # איחוד כמה קבצים של אותו מעסיק לקובץ אחד
    # ========================================================

    st.subheader("איחוד קבצים של אותו מעסיק")

    st.caption(
        "בחר שני קבצים או יותר של אותו מעסיק "
        "(למשל חודש 10/2026 וחודש 11/2026). "
        "הקבצים יאוחדו לקובץ אחד, הסכומים יחוברו, "
        "והקובץ המאוחד יעבור את אותם תיקונים ובדיקות XSD."
    )

    uploaded_files = st.file_uploader(
        "בחר קבצי XML או DAT לאיחוד",
        type=[
            "xml",
            "dat",
            "DAT",
        ],
        accept_multiple_files=True,
    )

    if not uploaded_files:

        st.info(
            "יש להעלות לפחות שני קבצים של אותו מעסיק."
        )

        st.stop()

    file_infos = []

    for item in uploaded_files:

        try:

            file_infos.append(
                describe_file(item.name, item.getvalue())
            )

        except Exception as exc:

            st.error(
                f"לא ניתן לקרוא את הקובץ {item.name}: {exc}"
            )

            st.stop()

    st.dataframe(
        pd.DataFrame(
            [
                {
                    "קובץ": info.name,
                    "מעסיק": " | ".join(info.employer_names),
                    "ח.פ / מזהה מעסיק": " | ".join(info.employer_ids),
                    "חודשי שכר": info.months_display,
                    "סה״כ הפרשות": float(info.total),
                }
                for info in file_infos
            ]
        ),
        use_container_width=True,
        hide_index=True,
        column_config={
            "סה״כ הפרשות": st.column_config.NumberColumn(
                "סה״כ הפרשות",
                format="₪ %.2f",
            )
        },
    )

    selected_names = st.multiselect(
        "קבצים לאיחוד",
        [item.name for item in uploaded_files],
        default=[item.name for item in uploaded_files],
    )

    selected_files = [
        (item.name, item.getvalue())
        for item in uploaded_files
        if item.name in selected_names
    ]

    if len(selected_files) < 2:

        st.info(
            "יש לבחור לפחות שני קבצים לאיחוד."
        )

        st.stop()

    try:

        merge_result = cached_merge(
            tuple(selected_files)
        )

    except Exception as exc:

        st.error(
            f"לא ניתן לאחד את הקבצים: {exc}"
        )

        st.stop()

    for warning in merge_result.warnings:

        st.warning(warning)

    st.success(
        f"אוחדו {len(selected_files)} קבצים לקובץ אחד."
    )

    st.divider()

    source_bytes = merge_result.data
    source_name = "MERGED.DAT"


# ============================================================
# טעינת XSD
# ============================================================

try:

    schema = load_xsd(
        XSD_PATH
    )

except Exception as exc:

    st.error(
        f"לא ניתן לטעון את קובץ ה-XSD: {exc}"
    )

    st.stop()


# ============================================================
# טעינת accounts.xlsx
# ============================================================

try:

    accounts = load_accounts(
        ACCOUNTS_PATH
    )

except Exception as exc:

    st.error(
        f"לא ניתן לטעון את קובץ חשבונות הקופות: {exc}"
    )

    st.stop()


# ============================================================
# קריאת הקובץ + תיקון
# ============================================================

try:

    original_tree = __import__(
        "xml_service"
    ).parse_xml(
        source_bytes
    )

    original_errors = validate_xsd(
        original_tree,
        schema,
    )

    fixed_tree, changes = validate_and_repair(
        source_bytes,
        employer_id_type=employer_type,
        repair_bank_zeroes=repair_banks,
        accounts=accounts,
    )

    final_errors = validate_xsd(
        fixed_tree,
        schema,
    )

except Exception as exc:

    st.error(
        f"לא ניתן לקרוא או לעבד את הקובץ: {exc}"
    )

    st.stop()


# ============================================================
# אובדן כושר עבודה לפי דוח המענים (בפורטל בלבד)
# ============================================================

from aka_service import apply_aka_rates

aka_rate_rows = portal_hook.aka_rates(
    [
        node.text.strip()
        for node in fixed_tree.xpath("//*[local-name()='MISPAR-ZIHUY-MAASIK']")
        if node.text and node.text.strip()
    ]
)

aka_corrections = apply_aka_rates(
    fixed_tree,
    aka_rate_rows,
)

if portal_hook.embedded() and not aka_corrections:
    # תמיד אומרים מה בדיקת אובדן הכושר עשתה, כדי שיהיה ברור למה אין התראה
    has_aka = bool(fixed_tree.xpath(
        "//*[local-name()='PirteiKupa'][*[local-name()='SUG-KUPA']='1']"
        "//*[local-name()='SUG-HAFRASHA'][.='6']"
    ))
    if not has_aka:
        st.caption("אובדן כושר עבודה: אין בקובץ הפרשה לאובדן כושר בביטוח מנהלים – אין מה לבדוק.")
    elif not aka_rate_rows:
        st.info(
            "אובדן כושר עבודה: לא נמצאו שיעורים בדוחות המענים למעסיק הזה, ולכן לא נבדק. "
            "אם כבר נקלט דוח מענים, מנהל המערכת צריך לקלוט אותו שוב (לקוחות ← היזונים מהמסלקה) "
            "כדי שעמודות אובדן הכושר יישמרו."
        )
    else:
        st.caption(
            f"אובדן כושר עבודה: נבדק מול {len(aka_rate_rows)} שיעורים מדוחות המענים – "
            "השיעורים בקובץ תואמים, או שהמבוטחים בקובץ לא מופיעים בדוח."
        )

if aka_corrections:
    for row in aka_corrections:
        changes.append(
            __import__("xml_service").Change(
                "fixed" if row["סטטוס"] == "תוקן" else "warning",
                "aka_rate",
                f"{row['עובד']} | {row['חודש שכר']} | {row['קופה']}",
                f"{row['שיעור בקובץ']} / {row['סכום לפני']:.2f} ₪",
                f"{row['שיעור נכון']} / {row['סכום אחרי']:.2f} ₪",
                f"אובדן כושר לפי {row['מקור']} – {row['סטטוס']}",
            )
        )
    final_errors = validate_xsd(fixed_tree, schema)


# ============================================================
# אסמכתאות העברה -> פרטי תשלום בקובץ
# ============================================================

import receipt_service as rs


@st.cache_data(show_spinner="קורא אסמכתא...")
def cached_receipt(content: bytes) -> dict:
    return rs.parse_receipt(content)


def _month_label(value: str) -> str:
    return f"{value[5:7]}/{value[:4]}"


st.markdown("#### אסמכתאות העברה (לא חובה)")
st.caption(
    "מעלים את האסמכתא מהבנק (PDF, גם סרוקה, או תמונה) והפרטים נכנסים לקובץ: אסמכתא, "
    "תאריך ערך וחשבון הבנק של המעסיק. הקופה והחודשים מזוהים לפי הסכום. "
    "העברה אחרי 18:30 נרשמת ליום העסקים הבא. "
    "אם האסמכתא משלמת רק חלק מהחודשים, הם עוברים להעברה נפרדת בקובץ."
)
receipt_files = st.file_uploader(
    "אסמכתאות העברה בנקאית (PDF או תמונה)",
    type=["pdf", "png", "jpg", "jpeg"],
    accept_multiple_files=True,
    key="receipt_files",
)
receipt_rows = []
receipt_uploads = []
parsed_all = [cached_receipt(f.getvalue()) for f in receipt_files or []]
for r_index, r_file in enumerate(receipt_files or []):
    content = r_file.getvalue()
    parsed = dict(parsed_all[r_index])
    if not parsed.get("bank") and parsed.get("account"):
        # same paying account on another receipt -> same bank
        parsed["bank"] = next((p.get("bank") for p in parsed_all if p.get("bank")
                               and p.get("account") == parsed["account"] and p.get("branch") == parsed.get("branch")), "")
    if not parsed.get("error"):
        parsed["amount"] = rs.pick_amount(fixed_tree, parsed)
    key = f"rcpt_{r_index}_{hash(content)}"
    with st.expander(f"אסמכתא: {r_file.name}", expanded=True):
        if parsed.get("error"):
            st.warning("לא הצלחתי לקרוא את הקובץ. אפשר למלא את הפרטים ידנית.")
        elif not parsed.get("reference") or not parsed.get("amount"):
            st.info("חלק מהפרטים לא זוהו באסמכתא. יש להשלים ידנית.")
        if parsed.get("ocr") and not parsed.get("error"):
            st.caption("האסמכתא סרוקה והפרטים נקראו מהתמונה. כדאי לעבור עליהם לפני ההורדה.")
        if parsed.get("date_note"):
            st.info(parsed["date_note"])
        c1, c2, c3 = st.columns(3)
        details = {
            "reference": c1.text_input("מספר אסמכתא", parsed.get("reference", ""), key=key + "ref"),
            "date": c2.text_input("תאריך ערך (YYYY-MM-DD)", parsed.get("date", ""), key=key + "date"),
            "amount": c3.text_input("סכום", parsed.get("amount", ""), key=key + "amount"),
        }
        c4, c5, c6 = st.columns(3)
        details["bank"] = c4.text_input("בנק מעסיק (קוד)", parsed.get("bank", ""), key=key + "bank")
        details["branch"] = c5.text_input("סניף מעסיק", parsed.get("branch", ""), key=key + "branch")
        details["account"] = c6.text_input("חשבון מעסיק", parsed.get("account", ""), key=key + "account")

        transfer_list = rs.transfers(fixed_tree)
        if not transfer_list:
            st.error("לא נמצאו בקובץ פרטי העברת כספים.")
            continue
        infos = [rs.describe(t) for t in transfer_list]
        suggested = rs.suggest_transfer(fixed_tree, {**parsed, "amount": details["amount"]})
        t_index = st.selectbox(
            "העברה בקובץ",
            list(range(len(infos))),
            index=min(suggested, len(infos) - 1),
            format_func=lambda i: (
                f"קופה {infos[i]['fund'][:9]} · חשבון קולט {infos[i]['payee']} · "
                + ", ".join(_month_label(m) for m in infos[i]["months"])
            ),
            key=key + "transfer",
        )
        amounts = infos[t_index]["months"]
        try:
            default_months = rs.suggest_months(amounts, rs._amount(details["amount"]) if details["amount"] else "")
        except Exception:
            default_months = []
        chosen = st.multiselect(
            "חודשי שכר שהאסמכתא משלמת",
            list(amounts),
            default=default_months,
            format_func=lambda m: f"{_month_label(m)} ({amounts[m]:,.2f} ₪)",
            key=key + f"months{t_index}",
        )
        if not chosen:
            st.warning("לא נמצאו חודשים שסכומם שווה לסכום האסמכתא. יש לבחור חודשים ידנית.")
            continue
        chosen_total = sum(amounts[m] for m in chosen)
        if details["amount"] and rs._amount(details["amount"]) and abs(chosen_total - rs.Decimal(rs._amount(details["amount"]))) > rs.Decimal("0.01"):
            st.warning(f"סכום החודשים שנבחרו ({chosen_total:,.2f} ₪) שונה מסכום האסמכתא ({details['amount']} ₪).")
        rows = rs.apply_receipt(fixed_tree, t_index, chosen, details)
        receipt_rows.extend({"אסמכתא": r_file.name, **row} for row in rows)
        receipt_uploads.append({"name": r_file.name, "bytes": content, "months": sorted(chosen),
                                "reference": details["reference"], "amount": details["amount"]})

if receipt_rows:
    st.success("פרטי האסמכתא נכנסו לקובץ. הקובץ להורדה כבר כולל אותם.")
    st.dataframe(receipt_rows, hide_index=True, use_container_width=True)
    final_errors = validate_xsd(fixed_tree, schema)


# ============================================================
# נתוני עובדים והפרשות
# ============================================================

contribution_rows = extract_contributions(
    fixed_tree,
    accounts,
)

employee_rows = build_employee_summary(
    contribution_rows
)

change_rows = [
    change.to_dict()
    for change in changes
]

# התראות תקנה 19 / חוקת הפיצול / קרן השתלמות (בדיקה בלבד, על הקובץ המתוקן)
rule_alerts = check_contribution_rules(
    fixed_tree
)

# בדיקות תשלום לפני שידור (אחרי האסמכתאות)
payment_issues = check_payment_readiness(
    fixed_tree
)
payment_errors = [
    issue for issue in payment_issues
    if issue["רמה"] == "שגיאה"
]


# ============================================================
# סיכום קופות והפקדות
# ============================================================

fund_rows = extract_fund_deposits(
    fixed_tree,
    accounts,
)


# ============================================================
# מספר עובדים ייחודיים
# ============================================================

unique_employee_ids = {
    str(
        row.get(
            "ת.ז",
            "",
        )
    ).strip()
    for row in employee_rows
    if str(
        row.get(
            "ת.ז",
            "",
        )
    ).strip()
}

employee_count = len(
    unique_employee_ids
)


# ============================================================
# מספר שורות דיווח
# ============================================================

report_rows_count = len(
    fixed_tree.xpath(
        "//*[local-name()='ChodeshMaskoretVestatusOved']"
    )
)


# ============================================================
# פרטי מעסיק וחודשי שכר
# ============================================================

def xml_values(tree, tag):
    return list(dict.fromkeys(
        node.text.strip()
        for node in tree.xpath(f"//*[local-name()='{tag}']")
        if node.text and node.text.strip()
    ))


def display_values(values):
    return " | ".join(values) if values else "לא זוהה"


employer_names = xml_values(fixed_tree, "SHEM-MAASIK")
employer_ids = xml_values(fixed_tree, "MISPAR-ZIHUY-MAASIK")
withholding_ids = xml_values(fixed_tree, "MISPAR-TIK-NIKUIM-MAASIK")
raw_months = xml_values(fixed_tree, "CHODESH-MASKORET")
salary_months = list(dict.fromkeys(
    f"{value[5:7]}/{value[:4]}"
    if re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])(?:-\d{2})?", value)
    else value
    for value in sorted(raw_months)
))

employer_name = display_values(employer_names)
st.subheader(f"מעסיק: {employer_name}")
info1, info2, info3 = st.columns(3)
with info1:
    st.caption("ח.פ / מזהה מעסיק")
    st.write(display_values(employer_ids))
with info2:
    st.caption("מספר תיק ניכויים")
    st.write(display_values(withholding_ids))
with info3:
    st.caption("חודש שכר")
    st.write(display_values(salary_months))


# ============================================================
# מדדים
# ============================================================

c1, c2, c3 = st.columns(3)

c1.metric(
    "עובדים",
    employee_count,
)

c2.metric(
    "שורות דיווח",
    report_rows_count,
)

c3.metric(
    "תיקונים שבוצעו",
    len(changes),
)


# ============================================================
# סטטוס XSD
# ============================================================

if not final_errors:

    if changes:

        st.success(
            "הקובץ תוקן ועבר בהצלחה "
            "אימות מלא מול XSD גרסה 006."
        )

    else:

        st.success(
            "הקובץ כבר תקין ועבר בהצלחה "
            "אימות מלא מול XSD גרסה 006."
        )

else:

    st.warning(
        "בוצעו תיקונים אוטומטיים, "
        "אך נשארו שגיאות XSD שלא ניתן "
        "לתקן ללא מידע נוסף. "
        "ניתן לראות אותן בלשונית השגיאות."
    )

if aka_corrections:

    fixed_aka = [row for row in aka_corrections if row["סטטוס"] == "תוקן"]
    paid_aka = len(aka_corrections) - len(fixed_aka)
    st.warning(
        f"⚠️ אובדן כושר עבודה: {len(fixed_aka)} הפרשות תוקנו לפי השיעור בדוח המענים"
        + (f", ו-{paid_aka} לא תוקנו כי הכסף כבר הועבר" if paid_aka else "")
        + ". סכום ההעברה לקופה השתנה בהתאם. "
        + "בהורדת הקובץ נשלחת התראה לרפרנטית של המעסיק."
    )
    st.dataframe(
        pd.DataFrame(aka_corrections),
        use_container_width=True,
        hide_index=True,
    )

if payment_errors:

    st.error(
        f"נמצאו {len(payment_errors)} שגיאות תשלום שיחזרו כשגיאה מהיצרן "
        "(תאריך ערך חסר או ישן, לא דווח סכום, חשבון קולט חסר). "
        "מומלץ לצרף אסמכתא לפני השידור. הפירוט בלשונית 'בדיקות תשלום'."
    )

elif payment_issues:

    st.warning(
        f"נמצאו {len(payment_issues)} אזהרות תשלום. "
        "הפירוט בלשונית 'בדיקות תשלום'."
    )

if rule_alerts:

    st.warning(
        f"נמצאו {len(rule_alerts)} התראות הפרשה "
        "(תקנה 19 / חוקת הפיצול / קרן השתלמות). "
        "הפירוט בלשונית 'התראות הפרשות'."
    )


# ============================================================
# יצירת קבצי הורדה
# ============================================================

fixed_xml = to_bytes(
    fixed_tree
)

excel_bytes = build_excel(
    employee_rows,
    contribution_rows,
    change_rows,
    final_errors,
    fund_rows=fund_rows,
)


# Excel להורדה: בלי גיליונות תיקונים ושגיאות XSD
deposits_excel_bytes = build_excel(
    employee_rows,
    contribution_rows,
    change_rows,
    final_errors,
    fund_rows=fund_rows,
    include_audit_sheets=False,
)


def clean_filename(value: str) -> str:
    """מסיר תווים שאסור שיהיו בשם קובץ ב-Windows."""
    for char in ['\\', '/', ':', '*', '?', '"', '<', '>', '|']:
        value = value.replace(char, "")
    return " ".join(value.split())


employer_file_name = clean_filename(
    employer_names[0] if employer_names else "מעסיק"
) or "מעסיק"


# ============================================================
# יצירת Excel של סיכום קופות והפקדות בלבד
# ============================================================

summary_excel_bytes = extract_single_sheet_excel(
    excel_bytes,
    "סיכום קופות והפקדות",
)


# ============================================================
# שם בסיס לקבצים
# ============================================================

base = source_name.rsplit(
    ".",
    1,
)[0]


# ============================================================
# כפתורי הורדה
# ============================================================

b1, b2, b3 = st.columns(3)
if not is_merged and is_valid_dat_filename(source_name):
    correct_dat_filename = source_name
else:
    correct_dat_filename = build_correct_dat_filename(
        fixed_tree
    )

with b1:

    # עם שגיאות תשלום – ההורדה דורשת אישור מפורש
    allow_download = True
    if payment_errors:
        allow_download = st.checkbox(
            "לשדר למרות שגיאות התשלום",
            value=False,
            key="allow_payment_errors",
        )

    st.download_button(
        "הורדת XML/DAT מתוקן",
        disabled=not allow_download,
        data=fixed_xml,
        file_name=correct_dat_filename,
        mime="application/xml",
        use_container_width=True,
        type="primary",
        on_click=portal_hook.on_fixed_download,
        args=({
            "source_name": source_name,
            "source_bytes": source_bytes,
            "fixed_name": correct_dat_filename,
            "fixed_bytes": fixed_xml,
            "employer_ids": employer_ids,
            "employer_names": employer_names,
            "salary_months": raw_months,
            "merged": is_merged,
            "receipts": receipt_uploads,
            "aka_corrections": aka_corrections,
        },),
    )
    if portal_hook.embedded():
        st.caption("בלחיצה על ההורדה הקובץ נשמר גם בפורטל תחת המעסיק.")


with b2:

    st.download_button(
        "הורדת Excel עובדים והפרשות",
        data=deposits_excel_bytes,
        file_name=f"{employer_file_name} דוח הפקדות.xlsx",
        mime=(
            "application/vnd.openxmlformats-officedocument."
            "spreadsheetml.sheet"
        ),
        use_container_width=True,
    )


with b3:
    if summary_excel_bytes is not None:

        # שם מעסיק
        employer_nodes = fixed_tree.xpath(
            "//*[local-name()='SHEM-MAASIK']"
        )

        employer_name = (
            (employer_nodes[0].text or "").strip()
            if employer_nodes
            else "מעסיק"
        )

        # חודש דיווח
        month_nodes = fixed_tree.xpath(
            "//*[local-name()='CHODESH-MASKORET']"
        )

        # לדוגמה: 2026-07-01 -> 072026
        # בקובץ מאוחד: 102026-112026
        report_months = sorted({
            (node.text or "").strip()[:7]
            for node in month_nodes
            if len((node.text or "").strip()) >= 7
        })

        report_month = "-".join(
            f"{value[5:7]}{value[0:4]}"
            for value in (
                [report_months[0], report_months[-1]]
                if len(report_months) > 1
                else report_months
            )
        )

        # ניקוי תווים שאסור שיהיו בשם קובץ ב-Windows
        for char in ['\\', '/', ':', '*', '?', '"', '<', '>', '|']:
            employer_name = employer_name.replace(char, "")

        summary_filename = f"{employer_name} {report_month}.xlsx"

        st.download_button(
            "📊 סיכום קופות והפקדות",
            data=summary_excel_bytes,
            file_name=summary_filename,
            mime=(
                "application/vnd.openxmlformats-officedocument."
                "spreadsheetml.sheet"
            ),
            use_container_width=True,
        )

    else:
        st.info("לא נמצא גיליון 'סיכום פקודות והפקדות' בקובץ.")

        st.warning(
            "לא נמצא גיליון סיכום קופות והפקדות "
            "בקובץ ה-Excel."
        )


# ============================================================
# לשוניות
# ============================================================

tab1, tab2, tab3, tab4, tab5, tab6, tab7 = st.tabs(
    [
        "סיכום קופות והפקדות",
        "סיכום עובדים",
        "פירוט הפרשות",
        "תיקונים",
        "שגיאות XSD",
        f"התראות הפרשות ({len(rule_alerts)})",
        f"בדיקות תשלום ({len(payment_issues)})",
    ]
)


# ============================================================
# לשונית 1 - קופות והפקדות
# ============================================================

with tab1:

    if fund_rows:

        fund_df = pd.DataFrame(
            fund_rows
        )

        preferred_columns = [
            "שם קופה",
            "סכום להפקדה",
            "פרטי חשבון",
            "מספר קופה",
            "שם חברה מנהלת",
            "ח.פ חברה מנהלת",
            "סטטוס זיהוי",
        ]

        existing_columns = [
            column
            for column in preferred_columns
            if column in fund_df.columns
        ]

        st.dataframe(
            fund_df[
                existing_columns
            ],
            use_container_width=True,
            hide_index=True,
            column_config={
                "סכום להפקדה": (
                    st.column_config.NumberColumn(
                        "סכום להפקדה",
                        format="₪ %.2f",
                    )
                )
            },
        )

    else:

        st.info(
            "לא נמצאו קופות או סכומים להפקדה."
        )


# ============================================================
# לשונית 2 - עובדים
# ============================================================

with tab2:

    if employee_rows:

        st.dataframe(
            pd.DataFrame(
                employee_rows
            ),
            use_container_width=True,
            hide_index=True,
        )

    else:

        st.info(
            "לא נמצאו עובדים או הפרשות בקובץ."
        )


# ============================================================
# לשונית 3 - הפרשות
# ============================================================

with tab3:

    if contribution_rows:

        st.dataframe(
            pd.DataFrame(
                contribution_rows
            ),
            use_container_width=True,
            hide_index=True,
        )

    else:

        st.info(
            "לא נמצאו רשומות הפרשה."
        )


# ============================================================
# לשונית 4 - תיקונים
# ============================================================

with tab4:

    if change_rows:

        st.dataframe(
            pd.DataFrame(
                change_rows
            ),
            use_container_width=True,
            hide_index=True,
        )

    else:

        st.success(
            "לא נדרשו תיקונים אוטומטיים."
        )


# ============================================================
# לשונית 5 - שגיאות XSD
# ============================================================

with tab5:

    st.caption(
        f"לפני התיקון: "
        f"{len(original_errors)} שגיאות | "
        f"אחרי התיקון: "
        f"{len(final_errors)} שגיאות"
    )

    if final_errors:

        st.dataframe(
            pd.DataFrame(
                final_errors
            ),
            use_container_width=True,
            hide_index=True,
        )

    else:

        st.success(
            "אין שגיאות XSD בקובץ הסופי."
        )


# ============================================================
# לשונית 6 - התראות הפרשות
# ============================================================

with tab6:

    st.caption(
        "בדיקה לפי הסכום בפועל (סכום ÷ שכר), לא רק לפי האחוז המדווח. "
        "פנסיה וגמל: פיצויים 6%–8.33%, מעסיק 6.5%–7.5%, עובד 6%–7% "
        "(לא נבדק בביטוח מנהלים). קרן השתלמות: מעסיק עד 7.5% ויחס 1:3. "
        "שכר מתחת ל-4,000 ₪ עם חריגה אחת מתוקן אוטומטית (לשונית תיקונים)."
    )

    if rule_alerts:

        st.dataframe(
            pd.DataFrame(
                rule_alerts
            ),
            use_container_width=True,
            hide_index=True,
        )

    else:

        st.success(
            "כל ההפרשות תואמות לתקנה 19 / חוקת הפיצול."
        )


# ============================================================
# לשונית 7 - בדיקות תשלום
# ============================================================

with tab7:

    st.caption(
        "לכל העברת כספים: תאריך ערך אמיתי ועדכני (עד 14 יום), סכום הפקדה שווה לסכום ההפרשות, "
        "חשבון קולט ואסמכתא. תאריך ערך חסר או ישן הוא הסיבה העיקרית לשגיאה 43 – תשלום לא אותר אצל היצרן."
    )

    if payment_issues:

        st.dataframe(
            pd.DataFrame(
                payment_issues
            ),
            use_container_width=True,
            hide_index=True,
        )

    else:

        st.success(
            "פרטי התשלום מלאים ותואמים לסכומי ההפרשות."
        )
