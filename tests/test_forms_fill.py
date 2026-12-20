"""forms.fill keeps going past unanswered questions and records all of them (headless Brave)."""
import pytest
from playwright.sync_api import sync_playwright

from jobbot import forms
from jobbot.answers import AnswerBook
from jobbot.browser import find_brave
from jobbot.config import load_profile

pytestmark = pytest.mark.skipif(find_brave() is None, reason="needs Brave")

FORM = """<form>
  <label for=a>First name *</label><input id=a required>
  <label for=b>What is your favourite design pattern? *</label><input id=b required>
  <label for=c>Email *</label><input id=c type=email required>
  <label for=d>Describe your hardest bug *</label><textarea id=d required></textarea>
</form>"""


def test_fill_collects_every_unknown(tmp_path):
    book = AnswerBook(load_profile(), tmp_path / "answers.yaml")
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=str(find_brave()), headless=True)
        page = browser.new_page()
        page.set_content(f"<html><body>{FORM}</body></html>")
        result = forms.fill(page, page.locator("form"), book)
        values = page.evaluate("() => ['a','c'].map(id => document.getElementById(id).value)")
        browser.close()
    assert not result.ok
    assert [f.question for f in result.unknowns] == ["What is your favourite design pattern? *",
                                                       "Describe your hardest bug *"]
    assert values[0] and values[1]   # the known fields after the first unknown were still filled
    first = result.record_unknowns(book, "test")
    assert first == "What is your favourite design pattern?"
    assert {e["question"] for e in book.unanswered()} == {"What is your favourite design pattern?",
                                                         "Describe your hardest bug"}


# Shapes seen on company sites (Lever, Zoho Recruit, custom forms) whose questions were misread.
LEVER_LIKE = """<form>
  <ul>
    <li class="application-question">
      <div class="application-label"><div class="text">Are you available for a 6-month internship?<span>*</span></div></div>
      <div class="application-field"><ul>
        <li><label><input type=radio name="cards[54f317af-4ff8][field0]" value="Yes" required>Yes</label></li>
        <li><label><input type=radio name="cards[54f317af-4ff8][field0]" value="No">No</label></li>
      </ul></div>
    </li>
    <li class="application-question">
      <div class="application-label"><div class="text">How would you rate your SQL skills?</div></div>
      <div class="application-field"><ul>
        <li><label><input type=radio name="cards[54f317af-4ff8][field1]" value="Beginner" required>Beginner</label></li>
        <li><label><input type=radio name="cards[54f317af-4ff8][field1]" value="Intermediate">Intermediate</label></li>
        <li><label><input type=radio name="cards[54f317af-4ff8][field1]" value="Advanced">Advanced</label></li>
      </ul></div>
    </li>
    <li class="application-question">
      <div class="application-label"><div class="text">Which industries interest you?</div></div>
      <div class="application-field"><ul>
        <li><label><input type=checkbox name="cards[54f317af-4ff8][field2]" value="Ecommerce" required>Ecommerce</label></li>
        <li><label><input type=checkbox name="cards[54f317af-4ff8][field2]" value="SaaS B2B">SaaS B2B</label></li>
        <li><label><input type=checkbox name="cards[54f317af-4ff8][field2]" value="Fintech B2C">Fintech B2C</label></li>
      </ul></div>
    </li>
  </ul>
</form>"""

GARBLED = """<form>
  <div><p>What is your current notice period?</p><div><input name="hDODgqaYUri" required></div></div>
  <div><input name="j0KFQ5kpur8" required></div>
  <div><p>Why do you want to join us?</p><div><textarea placeholder="Type your response" required></textarea></div></div>
  <div><input name="first_name" required></div>
  <div><input name="middleName"></div>
</form>"""

CAPTCHA_FORM = """<form>
  <label for=a>First name *</label><input id=a required>
  <img src="data:," alt=""><label for=c>Enter the CAPTCHA *</label><input id=c required>
</form>"""


def _read(html):
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=str(find_brave()), headless=True)
        page = browser.new_page()
        page.set_content(f"<html><body>{html}</body></html>")
        fields = forms.read_fields(page.locator("form"))
        browser.close()
    return fields


def test_group_questions_are_not_their_options():
    radio1, radio2, group = _read(LEVER_LIKE)
    assert radio1.kind == "radio" and radio1.question.startswith("Are you available for a 6-month internship?")
    assert radio1.required and radio1.options == ["Yes", "No"]
    assert radio2.question == "How would you rate your SQL skills?"
    assert group.kind == "checkgroup" and group.question == "Which industries interest you?"
    assert group.options == ["Ecommerce", "SaaS B2B", "Fintech B2C"]


def test_garbled_names_and_prompts_are_not_questions():
    questions = [f.question for f in _read(GARBLED)]
    assert questions == ["What is your current notice period?", "", "Why do you want to join us?",
                         "first name", "middle Name"]


def test_captcha_box_is_not_recorded_as_a_question(tmp_path):
    book = AnswerBook(load_profile(), tmp_path / "answers.yaml")
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=str(find_brave()), headless=True)
        page = browser.new_page()
        page.set_content(f"<html><body>{CAPTCHA_FORM}</body></html>")
        result = forms.fill(page, page.locator("form"), book)
        browser.close()
    assert result.captcha and not result.unknowns
    assert book.unanswered() == []
