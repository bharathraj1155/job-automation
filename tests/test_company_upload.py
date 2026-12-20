"""Resume uploads on company forms (runs in headless Brave; skipped if Brave is not installed)."""
import pytest
from playwright.sync_api import sync_playwright

from jobbot.browser import find_brave
from jobbot.config import load_profile
from jobbot.sites import company

pytestmark = pytest.mark.skipif(find_brave() is None, reason="needs Brave")

CASES = [
    # (html, files expected per box, required upload still empty)
    ("""<form><div><span>Upload your CV *</span><input type=file required></div>
        <div><span>Cover letter (optional)</span><input type=file></div><input type=email></form>""", [1, 0], None),
    ("""<form><input type=file name=upload_1 required><input type=email></form>""", [1], None),
    ("""<div><p>Drop your CV here</p><input type=file style="display:none"></div>
        <form><input type=email><textarea></textarea></form>""", [1], None),
    ("""<div><span>Resume</span><button onclick="const i=document.createElement('input');
        i.type='file';document.body.appendChild(i);i.click()">Upload CV</button></div>""", [1], None),
    ("""<form><div><span>Resume</span><input type=file></div>
        <div><span>Degree certificate *</span><input type=file required></div></form>""", [1, 0],
     "Degree certificate *"),
]


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as pw:
        b = pw.chromium.launch(executable_path=str(find_brave()), headless=True)
        yield b
        b.close()


@pytest.mark.parametrize("html, files, missing", CASES)
def test_resume_goes_into_resume_boxes_only(browser, html, files, missing):
    page = browser.new_page()
    page.set_content(f"<html><body>{html}</body></html>")
    company._attach_resume(page, load_profile())
    assert page.evaluate("() => [...document.querySelectorAll('input[type=file]')].map(i => i.files.length)") == files
    assert company._empty_required_upload(page) == missing
    page.close()
