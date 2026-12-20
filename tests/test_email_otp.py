import pytest

from jobbot.email_otp import CODE


@pytest.mark.parametrize("text, code", [
    ("Your Naukri OTP is 482913. Do not share it with anyone.", "482913"),
    ("847362 is your LinkedIn verification code", "847362"),
    ("Use verification code 5531 to sign in to Foundit", "5531"),
    ("Your one-time PIN: 902114", "902114"),
    ("Order #20261025 has shipped", None),
    ("Thanks for applying to 3 jobs today", None),
])
def test_code_from_email_text(text, code):
    match = CODE.search(text)
    assert (match.group(1) or match.group(2) if match else None) == code
