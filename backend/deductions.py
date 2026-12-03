"""Deductions from a bill ("deduct 500 for bad quality, 1000 for advance"): spoken-amount parsing and labels.

The chat model may say which amount goes with which reason, but an amount is accepted only when this module finds
it in the operator's own words. Anything ambiguous raises DeductionUnclear, and the operator is asked again.
"""
from __future__ import annotations

import re
import unicodedata
from collections import Counter
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from .errors import NiptaError
from .rules import normalize as N

Kind = Literal["QUALITY", "ADVANCE", "DAMAGE", "SHORTAGE", "RETURN", "DISCOUNT", "OTHER"]
MIN_PAYABLE_PAISE = 100

LABELS = {
    "QUALITY": {"en": "bad quality", "kn": "ಕಳಪೆ ಗುಣಮಟ್ಟ", "hi": "खराब गुणवत्ता"},
    "ADVANCE": {"en": "advance already paid", "kn": "ಈಗಾಗಲೇ ಕೊಟ್ಟ ಮುಂಗಡ", "hi": "पहले दिया गया एडवांस"},
    "DAMAGE": {"en": "damaged goods", "kn": "ಹಾನಿಯಾದ ಸರಕು", "hi": "क्षतिग्रस्त माल"},
    "SHORTAGE": {"en": "short supply", "kn": "ಕಡಿಮೆ ಸರಬರಾಜು", "hi": "कम माल"},
    "RETURN": {"en": "returned goods", "kn": "ಹಿಂತಿರುಗಿಸಿದ ಸರಕು", "hi": "लौटाया गया माल"},
    "DISCOUNT": {"en": "discount", "kn": "ರಿಯಾಯಿತಿ", "hi": "छूट"},
    "OTHER": {"en": "other deduction", "kn": "ಇತರ ಕಡಿತ", "hi": "अन्य कटौती"},
}
KIND_WORDS = {
    "QUALITY": ("quality", "defect", "ಗುಣಮಟ್ಟ", "ಕ್ವಾಲಿಟಿ", "ಕಳಪೆ", "गुणवत्ता", "क्वालिटी", "क्वॉलिटी", "खराब", "घटिया"),
    "ADVANCE": ("advance", "already paid", "ಮುಂಗಡ", "ಅಡ್ವಾನ್ಸ್", "ಅಡ್ವಾನ್ಸ", "एडवांस", "एडवान्स", "अग्रिम", "पेशगी", "बयाना"),
    "DAMAGE": ("damage", "broken", "ಹಾನಿ", "ಡ್ಯಾಮೇಜ್", "ಒಡೆದ", "डैमेज", "टूटा", "टूटे", "टूट", "क्षति", "नुकसान"),
    "SHORTAGE": ("shortage", "short supply", "missing", "ಕೊರತೆ", "ಶಾರ್ಟೇಜ್", "शॉर्टेज", "कम माल"),
    "RETURN": ("return", "ವಾಪಸ್", "ಹಿಂತಿರುಗಿಸಿ", "ರಿಟರ್ನ್", "वापस", "लौटा", "रिटर्न"),
    "DISCOUNT": ("discount", "ರಿಯಾಯಿತಿ", "ಡಿಸ್ಕೌಂಟ್", "छूट", "डिस्काउंट"),
}
_DEDUCT = re.compile(
    r"\b(deduct\w*|subtract|minus|reduce|less|cut|hold back|withhold|knock off|take off)\b"
    r"|काट|कटौती|घटा|कम कर|माइनस|डिडक्ट|ಕಡಿತ|ಕಳೆದು|ಕಳೆಯಿರಿ|ಕಳೆಯಿ|ಕಡಿಮೆ ಮಾಡಿ|ಕಟ್ ಮಾಡಿ|ಕಟ್ಮಾಡಿ|ಮೈನಸ್|ಡಿಡಕ್ಟ್|ಮುರಿದು|ಹಿಡಿದು")
_NEGATED = re.compile(r"\b(don'?t|do not|never|without|no)\b[^,.;]{0,20}\b(deduct|subtract|reduce|cut)"
                      r"|मत\s*काट|बिना\s*(काट|कटौती)|काटना?\s*(मत|नहीं)|(ಕಡಿತ|ಕಳೆಯ)\S*(\s+ಮಾಡ\S*)?\s+ಬೇಡ|ಕಡಿತ ಮಾಡಬೇಡ|ಕಳೆಯಬೇಡ")
# Values this module cannot turn into exact rupees: never guess, ask for figures.
_INEXACT = re.compile(r"%|\bper\s?cent\b|\bhalf\b|\bquarter\b|प्रतिशत|फीसदी|परसेंट|सवा|पौने|पौन|आधा|आधे"
                      r"|ಶೇಕಡಾ|ಶೇಕಡ|ಪರ್ಸೆಂಟ್|ಪ್ರತಿಶತ|ಅರ್ಧ|ಕಾಲು ಭಾಗ|ಮುಕ್ಕಾಲು")


class Deduction(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    kind: Kind
    amount_paise: int = Field(gt=0)


class DeductionUnclear(Exception):
    """The spoken deduction can't be applied exactly. `code` picks the question put to the operator."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


ASK = {
    "AMOUNT_UNCLEAR": {
        "en": "I did not get an exact deduction amount. Say each amount in rupees with its reason. Nothing was changed.",
        "kn": "ಕಡಿತದ ಮೊತ್ತ ಸ್ಪಷ್ಟವಾಗಲಿಲ್ಲ. ಪ್ರತಿ ಮೊತ್ತವನ್ನು ರೂಪಾಯಿಯಲ್ಲಿ, ಕಾರಣದೊಂದಿಗೆ ಹೇಳಿ. ಏನನ್ನೂ ಬದಲಾಯಿಸಿಲ್ಲ.",
        "hi": "कटौती की रकम साफ नहीं हुई। हर रकम रुपये में, कारण के साथ बोलें। कुछ नहीं बदला गया।"},
    "BILL_UNCLEAR": {
        "en": "Which bill is this for? Open the bill or say its number, one bill at a time. Nothing was changed.",
        "kn": "ಇದು ಯಾವ ಬಿಲ್‌ಗೆ? ಬಿಲ್ ತೆರೆಯಿರಿ ಅಥವಾ ಅದರ ಸಂಖ್ಯೆ ಹೇಳಿ, ಒಮ್ಮೆಗೆ ಒಂದು ಬಿಲ್. ಏನನ್ನೂ ಬದಲಾಯಿಸಿಲ್ಲ.",
        "hi": "यह किस बिल के लिए है? बिल खोलें या उसका नंबर बोलें, एक बार में एक बिल। कुछ नहीं बदला गया।"},
}
TOO_LARGE = {"en": "Those deductions leave nothing to pay on this bill. Nothing was changed.",
             "kn": "ಆ ಕಡಿತಗಳ ನಂತರ ಈ ಬಿಲ್‌ನಲ್ಲಿ ಪಾವತಿಸಲು ಏನೂ ಉಳಿಯುವುದಿಲ್ಲ. ಏನನ್ನೂ ಬದಲಾಯಿಸಿಲ್ಲ.",
             "hi": "इन कटौतियों के बाद इस बिल पर देने को कुछ नहीं बचता। कुछ नहीं बदला गया।"}
ALSO_HEARD = {"en": "I also heard {amounts}, which was not deducted.",
              "kn": "{amounts} ಕೂಡ ಕೇಳಿಸಿತು, ಅದನ್ನು ಕಡಿತ ಮಾಡಿಲ್ಲ.",
              "hi": "{amounts} भी सुनाई दिया, उसकी कटौती नहीं की गई।"}


def _fold(s: str) -> str:
    # The nukta is dropped so हज़ार/हजार and पाँच typed either way compare equal.
    return N.strip_zero_width(N.to_ascii_digits(unicodedata.normalize("NFC", s))).casefold().replace("़", "")


def _number_words() -> tuple[dict[str, Decimal], dict[str, int]]:
    units = {_fold(k): Decimal(v) for k, v in N._UNITS.items()}
    units |= {_fold(k): Decimal(v) for k, v in
              {"डेढ़": "1.5", "ढाई": "2.5", "ಒಂದೂವರೆ": "1.5", "ಎರಡೂವರೆ": "2.5", "ಮೂರೂವರೆ": "3.5",
               "ನಾಲ್ಕೂವರೆ": "4.5", "ಐದೂವರೆ": "5.5"}.items()}
    scales = {_fold(k): v for k, v in N._BIG_SCALES.items()}
    scales |= {_fold(k): 100 for k in N._HUNDREDS} | {"k": 1000}
    # Kannada object case: ಐನೂರನ್ನು, ಸಾವಿರವನ್ನು.
    units |= {k[:-1] + "ನ್ನು": v for k, v in units.items() if k.endswith("ು")}
    units |= {k[:-1]: v for k, v in units.items() if k.endswith("ನೂರು")}  # ಐನೂರ ಐವತ್ತು
    scales |= {k[:-1] + "ನ್ನು": v for k, v in scales.items() if k.endswith("ು")}
    scales |= {_fold("ಸಾವಿರ") + "ವನ್ನು": 1000, _fold("ಲಕ್ಷ") + "ವನ್ನು": 100_000}
    return units, scales


_UNITS, _SCALES = _number_words()
_HALF_MORE = _fold("साढ़े")
_TWO_OR_GIVE = _fold("दो")  # Hindi "two", but also "give/do": "पाँच सौ दो"
_CURRENCY = {_fold(w) for w in ("₹", "rs", "inr", "rupee", "rupees", "रुपये", "रुपए", "रुपया", "रुपयों", "रु", "ರೂ", "ರೂಪಾಯಿ",
                                "ರೂಪಾಯಿಗಳು", "ರೂಪಾಯಿಗಳನ್ನು", "ರೂಪಾಯಿಯನ್ನು")}
_TOKEN = re.compile(r"\d[\d,]*(?:\.\d+)?|₹|[^\s\d,.;:!?()\"'“”‘’।₹/\-]+|[,.;:!?।]")


def _without_bill_numbers(t: str, invoices: list[dict]) -> str:
    for inv in invoices:
        for ref in (inv["invoice_id"], inv["invoice_number_raw"] or ""):
            parts = re.findall(r"[^\W_]+", _fold(ref))
            if not parts:
                continue
            # KF-182 / "kf 182" / "kf182"; letters and digits may be split by the transcriber.
            pieces = [p for part in parts for p in re.findall(r"\d+|\D+", part)]
            body = r"[\s\-/.]*".join(map(re.escape, pieces))
            if all(p.isdigit() for p in pieces):  # a bare number is a bill number only when called one
                body = r"(?:bill|invoice|number|no|ಬಿಲ್|ಸಂಖ್ಯೆ|ನಂಬರ್|बिल|इनवॉइस|नंबर)\.?\s*" + body
            t = re.sub(rf"(?<!\w){body}(?![\w])", " ; ", t)
    return t


def spoken_amounts(text: str, invoices: list[dict]) -> list[tuple[int, int]]:
    """[(position, paise)] of rupee amounts in the text, in order. Small bare numbers ("2 boxes") are not amounts."""
    t = _without_bill_numbers(_fold(text), invoices)
    toks = [(m.group(), m.start()) for m in _TOKEN.finditer(t)]
    out: list[tuple[int, int]] = []
    i = 0
    while i < len(toks):
        j, total, current, half = i, Decimal(0), Decimal(0), False
        last = None  # kind of the previous token in this number
        while j < len(toks):
            w = toks[j][0]
            if w[0].isdigit():
                # "1000 500" is two numbers; "2 thousand 500" is one.
                if last in ("digit", "unit"):
                    break
                number = w.replace(",", "")
                current += Decimal(number)
                last = "digit"
            elif w in _UNITS:
                if last == "digit":
                    break
                if last == "unit" and not (current % 100 >= 20 and _UNITS[w] < 10 or current % 100 == 0 and _UNITS[w] < 100):
                    break
                current += _UNITS[w]
                last = "unit"
            elif w == _HALF_MORE and last is None:
                half, last = True, "half"
            elif w in _SCALES:
                scale = _SCALES[w]
                if half:
                    current, half = current + Decimal("0.5"), False
                if scale == 100:
                    current = (current or Decimal(1)) * 100
                else:
                    total += (current or Decimal(1)) * scale
                    current = Decimal(0)
                last = "scale"
            else:
                break
            j += 1
        if last is None or last == "half":
            i += 1
            continue
        nxt = toks[j][0] if j < len(toks) else ""
        prev = toks[i - 1][0] if i else ""
        if nxt not in _CURRENCY and j - i > 1 and toks[j - 1][0] == _TWO_OR_GIVE:
            current -= 2
        value = (total + current) * 100
        money = nxt in _CURRENCY or prev in _CURRENCY
        if value > 0 and value == value.to_integral_value() and (money or value >= 10_000):
            out.append((toks[i][1], int(value)))
        i = j
    return out


def _kind_hits(t: str) -> list[tuple[int, str]]:
    hits = sorted((m.start(), kind) for kind, words in KIND_WORDS.items() for w in words
                  for m in re.finditer(re.escape(_fold(w)), t))
    return [h for n, h in enumerate(hits) if n == 0 or h[1] != hits[n - 1][1]]  # "खराब क्वालिटी" is one reason


def wants_deduction(text: str) -> bool:
    t = _fold(text)
    return bool(_DEDUCT.search(t))


def check_exact(text: str) -> None:
    t = _fold(text)
    if _INEXACT.search(t) or _NEGATED.search(t):
        raise DeductionUnclear("AMOUNT_UNCLEAR")


def parse(text: str, invoices: list[dict]) -> list[Deduction]:
    """Deterministic parse, used when the chat model is off. Reasons pair with amounts in spoken order."""
    check_exact(text)
    amounts = spoken_amounts(text, invoices)
    kinds = [k for _, k in _kind_hits(_fold(text))]
    if not amounts:
        raise DeductionUnclear("AMOUNT_UNCLEAR")
    if len(amounts) == 1 and len(kinds) >= 1:
        kinds = kinds[:1]
    elif len(kinds) != len(amounts):
        kinds = ["OTHER"] * len(amounts)
    return [Deduction(kind=k, amount_paise=a) for k, (_, a) in zip(kinds, amounts)]


def ground(proposed: list[tuple[str, int | None]], text: str, invoices: list[dict],
           ) -> tuple[list[Deduction], list[int]]:
    """Accept the model's (kind, paise) pairs only if the operator said each amount. Returns also the unused amounts."""
    check_exact(text)
    heard = Counter(a for _, a in spoken_amounts(text, invoices))
    out = []
    for kind, paise in proposed:
        if not paise or heard[paise] < 1:
            raise DeductionUnclear("AMOUNT_UNCLEAR")
        heard[paise] -= 1
        out.append(Deduction(kind=kind, amount_paise=paise))
    if not out:
        raise DeductionUnclear("AMOUNT_UNCLEAR")
    return out, sorted(heard.elements())


def total(items: list[dict]) -> int:
    return sum(d["amount_paise"] for d in items)


def check_payable(gross_paise: int, items: list[dict]) -> None:
    if items and gross_paise - total(items) < MIN_PAYABLE_PAISE:
        raise NiptaError("DEDUCTIONS_TOO_LARGE",
                         f"Deductions of {N.format_inr(total(items))} leave nothing to pay on "
                         f"{N.format_inr(gross_paise)}", 409)


def describe(gross_paise: int, items: list[dict], lang: str) -> str:
    parts = ", ".join(f"{N.format_inr(d['amount_paise'])} ({LABELS[d['kind']][lang]})" for d in items)
    return {"en": f"Bill {N.format_inr(gross_paise)}, less {parts}. To pay: ",
            "kn": f"ಬಿಲ್ {N.format_inr(gross_paise)}, ಕಡಿತ {parts}. ಪಾವತಿಸಬೇಕಾದ ಮೊತ್ತ: ",
            "hi": f"बिल {N.format_inr(gross_paise)}, कटौती {parts}। देय राशि: "}[lang]
