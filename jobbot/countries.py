"""ISO 3166-1 alpha-2 country codes → names, so 2-letter codes from ATS APIs
("IN", "VN") aren't misread as US state abbreviations or unknown places."""

from __future__ import annotations

_CODES = """
AD Andorra|AE United Arab Emirates|AF Afghanistan|AL Albania|AM Armenia|AO Angola|AR Argentina|AT Austria|AU Australia|
AZ Azerbaijan|BA Bosnia and Herzegovina|BD Bangladesh|BE Belgium|BG Bulgaria|BH Bahrain|BO Bolivia|BR Brazil|BY Belarus|
CA Canada|CH Switzerland|CL Chile|CN China|CO Colombia|CR Costa Rica|CY Cyprus|CZ Czechia|DE Germany|DK Denmark|
DO Dominican Republic|DZ Algeria|EC Ecuador|EE Estonia|EG Egypt|ES Spain|FI Finland|FR France|GB United Kingdom|
GE Georgia (country)|GH Ghana|GR Greece|GT Guatemala|HK Hong Kong|HN Honduras|HR Croatia|HU Hungary|ID Indonesia|
IE Ireland|IL Israel|IN India|IQ Iraq|IS Iceland|IT Italy|JM Jamaica|JO Jordan|JP Japan|KE Kenya|KH Cambodia|
KR South Korea|KW Kuwait|KZ Kazakhstan|LB Lebanon|LI Liechtenstein|LK Sri Lanka|LT Lithuania|LU Luxembourg|LV Latvia|
MA Morocco|MC Monaco|MD Moldova|ME Montenegro|MK North Macedonia|MT Malta|MU Mauritius|MX Mexico|MY Malaysia|NG Nigeria|
NL Netherlands|NO Norway|NP Nepal|NZ New Zealand|OM Oman|PA Panama|PE Peru|PH Philippines|PK Pakistan|PL Poland|
PR Puerto Rico, United States|PT Portugal|PY Paraguay|QA Qatar|RO Romania|RS Serbia|RU Russia|RW Rwanda|SA Saudi Arabia|
SE Sweden|SG Singapore|SI Slovenia|SK Slovakia|SN Senegal|SV El Salvador|TH Thailand|TN Tunisia|TR Turkey|TW Taiwan|
TZ Tanzania|UA Ukraine|UG Uganda|UK United Kingdom|US United States|UY Uruguay|UZ Uzbekistan|VE Venezuela|VN Vietnam|
ZA South Africa|ZM Zambia|ZW Zimbabwe
"""

COUNTRY_NAMES: dict[str, str] = {}
for item in _CODES.replace("\n", "").split("|"):
    item = item.strip()
    if item:
        code, name = item.split(" ", 1)
        COUNTRY_NAMES[code] = name


def country_name(code_or_name: str) -> str:
    """"in" → "India"; names and unknown codes are returned unchanged."""
    s = (code_or_name or "").strip()
    return COUNTRY_NAMES.get(s.upper(), s) if len(s) == 2 else s
