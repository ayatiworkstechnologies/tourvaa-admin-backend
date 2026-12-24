from typing import Annotated

import phonenumbers
from pydantic import AfterValidator


def normalize_landline(value: str) -> str | None:
    value = value.strip()
    if not value:
        return None
    message = "Enter a valid landline number with its international calling code."
    if len(value) > 60 or not value.startswith("+"):
        raise ValueError(message)
    try:
        number = phonenumbers.parse(value, None)
    except phonenumbers.NumberParseException as exc:
        raise ValueError(message) from exc
    if number.extension or not phonenumbers.is_valid_number(number) or phonenumbers.number_type(number) not in {
        phonenumbers.PhoneNumberType.FIXED_LINE,
        phonenumbers.PhoneNumberType.FIXED_LINE_OR_MOBILE,
    }:
        raise ValueError(message)
    return phonenumbers.format_number(number, phonenumbers.PhoneNumberFormat.E164)


LandlineNumber = Annotated[str, AfterValidator(normalize_landline)]
