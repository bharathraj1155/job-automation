"""Reads and fills web forms by their accessible labels, using the AnswerBook.

Works on any container (a modal, a form, a page section). Fields are found by
role and label rather than CSS classes, because sites like LinkedIn scramble
their class names on every release.

Policy for each field:
  1. If the AnswerBook has an answer, use it (your profile is the source of truth,
     even over a value the site pre-filled from an old application).
  2. Otherwise keep a value the site already filled in.
  3. Otherwise, if the field is required, stop: the caller records the question
     and skips the job rather than guessing.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field

from playwright.sync_api import Error as PlaywrightError, Locator, Page

from .answers import Answer, AnswerBook

NUMERIC_HINT = re.compile(r"\b(how many|years?|months?|days|number of|ctc|salary|lakhs?|lacs?|lpa|notice period)\b", re.I)
PLACEHOLDER_OPTION = re.compile(r"^(select( an)? option|select|choose|please select|--+)$", re.I)
# A box for the characters in a CAPTCHA image: a human check, never a question to answer.
CAPTCHA_FIELD = re.compile(r"captcha|security code|verification (code|text)|"
                           r"(type|enter) the (characters|text|code|word)s? (shown|you see|in the (image|picture))", re.I)

# Marks every field in the container with data-jobbot="<n>" and describes it.
_READ_JS = r"""
(root) => {
  const clean = s => (s || '').replace(/\s+/g, ' ').trim();
  const visible = el => !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length);
  let n = 0;
  const mark = el => { const id = String(n++); el.setAttribute('data-jobbot', id); return id; };
  // A label must contain words; "textbox", "input field 0" or an icon are not questions.
  const useful = s => /[a-z]{2}/i.test(s || '') && !/^(textbox|text box|input( field)?( \d+)?|field \d+|edit|search)$/i.test(clean(s));
  // Section titles, buttons and placeholder prompts are not the question either.
  const SECTION = /^(personal|contact|basic|additional|other|professional|educational?|work|candidate) (information|details|info)$/i;
  const PROMPT = /^(apply( now)?|submit|next|continue|type (your|a) (response|answer)|your (answer|response)|enter (your )?(answer|response)|e\.\s?g\.?\b.*)$/i;
  // "j0KFQ5kpur8", "cards-54f317af-...-field8": ids, not words
  const idLike = s => /^[\w\-]{6,}$/.test(clean(s)) && /\d/.test(s) && /[a-z]/i.test(s);
  const question = s => useful(s) && !SECTION.test(clean(s)) && !PROMPT.test(clean(s)) && !idLike(s);
  // A field name is only a label when it is made of words: first_name, middleName, LinkedIn_URL.
  // Random ids like "hDODgqaYUri" or "dosSNhbGP4" are not.
  const TOKEN = '(?:[A-Z]{2,4}(?=$|[_\\-. ])|[A-Z]?[a-z]+)';
  const wordyName = raw => new RegExp(`^${TOKEN}(?:[_\\-. ]?${TOKEN})*$`).test(raw || '');
  const TEXTLIKE = 'input:not([type=hidden]):not([type=radio]):not([type=checkbox]):not([type=file]):not([type=submit]):not([type=button]), textarea';
  const containerLabel = el => {
    // Walk up while the box holds no other text field; the first label found there is this field's.
    let node = el.parentElement;
    let fromAttribute = '';
    for (let i = 0; i < 7 && node && node !== root; i++, node = node.parentElement) {
      // Other visible text fields mean the box is a group of fields (hidden dropdown search boxes don't count).
      const others = [...node.querySelectorAll(TEXTLIKE)]
        .filter(f => f !== el && visible(f) && !/search/i.test(f.getAttribute('placeholder') || ''));
      if (others.length) break;
      const lab = node.querySelector('label, legend');
      // textContent, not innerText: keeps a "*" the site hides from screen readers
      if (lab && question(lab.textContent) && clean(lab.textContent).length <= 200) return clean(lab.textContent);
      // A label attribute on a wrapper is a fallback: the real <label> further up carries the "*".
      const attr = node.getAttribute('cx-prop-label') || node.getAttribute('data-label');
      if (question(attr) && !fromAttribute) fromAttribute = clean(attr);
    }
    return fromAttribute;
  };
  const labelledBy = el => {
    const by = el.getAttribute('aria-labelledby');
    return by ? clean(by.split(' ').map(id => (document.getElementById(id) || {}).innerText).join(' ')) : '';
  };
  // Text just before the element, e.g. <p>Question?</p><div><input></div>. Stops at the first
  // block with text: one that holds other fields belongs to another question.
  const textBefore = (el, skip = () => false) => {
    let node = el;
    for (let i = 0; i < 4 && node && node !== root; i++, node = node.parentElement) {
      let prev = node.previousElementSibling;
      while (prev && !clean(prev.innerText)) prev = prev.previousElementSibling;
      if (prev) {
        const text = clean(prev.innerText);
        if (prev.querySelector('input, select, textarea') || skip(text)) return '';
        // a question, not a section header or a paragraph of instructions
        return question(text) && text.length <= 300 ? text : '';
      }
    }
    return '';
  };
  const labelOf = el => {
    if (question(el.getAttribute('aria-label'))) return clean(el.getAttribute('aria-label'));
    if (el.labels && el.labels[0] && question(el.labels[0].innerText)) return clean(el.labels[0].innerText);
    if (question(labelledBy(el))) return labelledBy(el);
    // A label in the same field box, not linked by for= (Zoho Recruit and many custom forms).
    const boxed = containerLabel(el);
    if (boxed) return boxed;
    // Company sites often only have a placeholder or a field name ("first_name").
    if (question(el.getAttribute('placeholder'))) return clean(el.getAttribute('placeholder'));
    const raw = el.getAttribute('name') || el.id || '';
    const name = raw.replace(/[_\-\[\]]+/g, ' ').replace(/([a-z])([A-Z])/g, '$1 $2');
    // "rec-form_448395000000063554", "inputId" or "hDODgqaYUri" are not questions
    if (wordyName(raw) && question(name) && !/^input ?id$/i.test(clean(name))) return clean(name);
    return textBefore(el);
  };
  // The question of a radio/checkbox group. Plain forms (Lever, Greenhouse...) often have no
  // <fieldset>, and the nearest <label> is an option's own ("Yes", "Beginner"): skip those.
  const groupQuestion = (inputs, optionTexts) => {
    const isOption = t => optionTexts.some(o => o && clean(t).replace(/\*\s*$/, '').toLowerCase() === o.toLowerCase());
    let common = inputs[0].parentElement;
    while (common && common !== root && !inputs.every(i => common.contains(i))) common = common.parentElement;
    const fieldset = inputs[0].closest('fieldset');
    const legend = fieldset && fieldset.querySelector('legend');
    const group = inputs[0].closest('[role=radiogroup], [role=group]');
    for (const t of [clean(legend && legend.innerText), clean(group && group.getAttribute('aria-label')),
                     group ? labelledBy(group) : '']) {
      if (question(t) && !isOption(t)) return t;
    }
    // A label/heading near the group that is not an option's own label.
    let node = common;
    for (let i = 0; i < 4 && node && node !== root; i++, node = node.parentElement) {
      const strangers = [...node.querySelectorAll(TEXTLIKE + ', select, input[type=radio], input[type=checkbox]')]
        .filter(f => !inputs.includes(f) && visible(f));
      if (strangers.length) break;   // the box now holds another question's fields
      const lab = [...node.querySelectorAll('legend, label, [role=heading], h1, h2, h3, h4, h5, h6')]
        .find(l => !inputs.some(i => l.contains(i) || (i.labels && [...i.labels].includes(l)))
                   && question(l.textContent) && !isOption(l.textContent) && clean(l.textContent).length <= 300);
      if (lab) return clean(lab.textContent);
    }
    return textBefore(common, isOption);
  };
  const fields = [];
  const seen = new Set();

  // Radio groups: LinkedIn uses role=radio divs; plain forms use <input type=radio> by name.
  const groups = new Map();
  root.querySelectorAll('[role=radio], input[type=radio]').forEach(r => {
    if (r.matches('input') && r.closest('[role=radio]')) return;   // handled via its role=radio wrapper
    if (!visible(r) && !(r.matches('input') && r.labels && r.labels[0] && visible(r.labels[0]))) return;
    const group = r.closest('[role=radiogroup], fieldset') || r.parentElement;
    const key = r.matches('input') && r.name ? 'name:' + r.name : group;
    if (!groups.has(key)) groups.set(key, {group, radios: []});
    groups.get(key).radios.push(r);
  });
  const optionText = r => r.matches('input') ? clean((r.labels && r.labels[0] && r.labels[0].innerText) || r.value)
                                             : clean(r.innerText);
  for (const {group, radios} of groups.values()) {
    const texts = radios.map(optionText);
    const legend = group.querySelector('legend');
    let question = clean(legend && legend.innerText) || clean(group.getAttribute('aria-label'))
                   || clean(radios[0].getAttribute('aria-label'));
    if (!question || texts.some(t => t && t.toLowerCase() === question.toLowerCase())) {
      question = groupQuestion(radios, texts);
    }
    const options = radios.map((r, i) => ({ref: mark(r), text: texts[i],
              checked: r.matches('input') ? r.checked : r.getAttribute('aria-checked') === 'true'}));
    radios.forEach(r => { seen.add(r); r.querySelectorAll('input').forEach(i => seen.add(i)); });
    const required = /\*\s*$/.test(question)
                     || radios.some(r => r.required || r.getAttribute('aria-required') === 'true');
    fields.push({kind: 'radio', question, required, options,
                 value: (options.find(o => o.checked) || {}).text || ''});
  }

  // Checkbox lists sharing a name ("Which industries interest you?") are one multi-choice
  // question; each box's own label is only an option ("Ecommerce", "SaaS B2B").
  const boxes = new Map();
  root.querySelectorAll('input[type=checkbox][name]').forEach(c => {
    if (!visible(c) && !(c.labels && c.labels[0] && visible(c.labels[0]))) return;
    if (!boxes.has(c.name)) boxes.set(c.name, []);
    boxes.get(c.name).push(c);
  });
  for (const list of boxes.values()) {
    if (list.length < 2) continue;
    const texts = list.map(optionText);
    const question = groupQuestion(list, texts);
    const options = list.map((c, i) => ({ref: mark(c), text: texts[i], checked: c.checked}));
    list.forEach(c => seen.add(c));
    fields.push({kind: 'checkgroup', question, options,
                 required: /\*\s*$/.test(question) || list.some(c => c.required || c.getAttribute('aria-required') === 'true'),
                 value: options.filter(o => o.checked).map(o => o.text).join(', ')});
  }

  root.querySelectorAll('input, select, textarea').forEach(el => {
    if (seen.has(el)) return;
    const type = (el.type || '').toLowerCase();
    if (['hidden', 'submit', 'button', 'radio', 'image', 'reset'].includes(type)) return;
    if (type !== 'file' && !visible(el)) return;
    const question = labelOf(el);
    const required = el.required || el.getAttribute('aria-required') === 'true' || /\*\s*$/.test(question);
    const base = {ref: mark(el), question, required};
    if (el.tagName === 'SELECT') {
      const options = [...el.options].map(o => clean(o.text));
      fields.push({...base, kind: 'select', options, value: clean(el.options[el.selectedIndex]?.text)});
    } else if (type === 'checkbox') {
      fields.push({...base, kind: 'checkbox', value: el.checked ? 'Yes' : ''});
    } else if (type === 'file') {
      fields.push({...base, kind: 'file', value: ''});
    } else {
      const combo = el.getAttribute('role') === 'combobox' || el.getAttribute('aria-autocomplete') === 'list';
      fields.push({...base, kind: combo ? 'combobox' : (el.tagName === 'TEXTAREA' ? 'textarea' : 'text'),
                   numeric: type === 'number', value: el.value || ''});
    }
  });
  return fields;
}
"""


@dataclass
class Field:
    kind: str                      # text | textarea | number | select | radio | checkbox | checkgroup | combobox | file
    question: str
    required: bool
    value: str = ""
    options: list[str] = field(default_factory=list)
    ref: str = ""                  # data-jobbot id (radio/checkgroup: one per option, in option_refs)
    option_refs: list[str] = field(default_factory=list)
    numeric: bool = False

    @property
    def is_empty(self) -> bool:
        return not self.value or bool(PLACEHOLDER_OPTION.match(self.value))

    @property
    def choices(self) -> list[str]:
        return [o for o in self.options if o and not PLACEHOLDER_OPTION.match(o)]

    @property
    def is_captcha(self) -> bool:
        return bool(CAPTCHA_FIELD.search(self.question))


@dataclass
class FillResult:
    ok: bool
    unknown: Field | None = None         # first required question without an answer
    filled: list[tuple[str, str, str]] = field(default_factory=list)   # (question, answer, source)
    unknowns: list[Field] = field(default_factory=list)   # every required question without an answer
    captcha: bool = False                # the form has a CAPTCHA box: a person must finish it

    def record_unknowns(self, book: AnswerBook, seen_at: str) -> str:
        """Logs every unanswered question at once (one retry can then finish the form); returns the first."""
        for f in self.unknowns:
            if f.question.rstrip("* "):
                book.record_unknown(f.question.rstrip("* "), f.choices or None, seen_at)
        return self.unknown.question.rstrip("* ") if self.unknown else ""


def read_fields(container: Locator) -> list[Field]:
    out = []
    for raw in container.evaluate(_READ_JS):
        if raw["kind"] in ("radio", "checkgroup"):
            out.append(Field(raw["kind"], raw["question"], raw["required"], raw["value"],
                             [o["text"] for o in raw["options"]], option_refs=[o["ref"] for o in raw["options"]]))
        else:
            out.append(Field(raw["kind"], raw["question"], raw["required"], raw.get("value") or "",
                             raw.get("options") or [], raw["ref"], numeric=raw.get("numeric", False)))
    return out


def _el(container: Locator, ref: str) -> Locator:
    return container.locator(f'[data-jobbot="{ref}"]')


def whole_number(value: str) -> str:
    """'0.5' -> '1' for fields that only take whole numbers (rounds half up)."""
    try:
        return str(math.floor(float(value) + 0.5))
    except ValueError:
        return value


def answer_for(book: AnswerBook, f: Field, numbers_only: bool = False) -> Answer | None:
    if f.kind in ("select", "radio", "checkgroup"):
        return book.answer(f.question, f.choices)
    if f.kind == "checkbox":
        return book.answer(f.question, ["Yes", "No"])
    numeric = f.numeric or (f.kind == "text" and (numbers_only or bool(NUMERIC_HINT.search(f.question))))
    return book.answer(f.question, numeric=numeric)


def set_field(page: Page, container: Locator, f: Field, value: str) -> None:
    if f.kind == "select":
        _el(container, f.ref).select_option(label=value)
    elif f.kind == "radio":
        option = _el(container, f.option_refs[f.options.index(value)])
        try:
            option.click(timeout=10_000)
        except PlaywrightError:   # a busy page can stall the mouse event; a DOM click still works
            option.evaluate("el => el.click()")
    elif f.kind == "checkgroup":
        # Tick the chosen box (the others are left as they are); styled boxes hide the input.
        box = _el(container, f.option_refs[f.options.index(value)])
        try:
            box.set_checked(True, timeout=10_000)
        except PlaywrightError:
            box.evaluate("el => { if (!el.checked) el.click(); }")
    elif f.kind == "checkbox":
        _el(container, f.ref).set_checked(value.lower() == "yes")
    elif f.kind == "combobox":
        # Type, then pick from the suggestion list that belongs to THIS box. A page-wide
        # "first option" would hit the hidden <option>s of other dropdowns (e.g. country code).
        box = _el(container, f.ref)
        box.fill(value)
        page.wait_for_timeout(1_500)
        listbox_id = box.get_attribute("aria-controls") or box.get_attribute("aria-owns")
        option = page.locator(f'[id="{listbox_id}"] [role=option]').first if listbox_id else None
        try:
            if option is None:
                raise PlaywrightError("no listbox")
            option.wait_for(state="visible", timeout=4_000)
            option.click()
        except PlaywrightError:
            box.press("ArrowDown")
            box.press("Enter")
        page.wait_for_timeout(800)
    else:
        _el(container, f.ref).fill(value, timeout=10_000)


def fill(page: Page, container: Locator, book: AnswerBook, skip: tuple[str, ...] = (),
         whole_numbers: bool = False, numbers_only: bool = False) -> FillResult:
    """Fills every visible field in `container` (see the module docstring for the policy).

    `skip` lists field kinds the caller handles itself (e.g. "file" for resume uploads).
    `whole_numbers` rounds numeric answers, for forms that reject "0.5".
    `numbers_only` asks for the numeric answer in text boxes ("300000", not "3 LPA") and
    turns Yes/No into 1/0, for forms whose "Do you have experience with X?" box only
    accepts a number.
    """
    result = FillResult(ok=True)
    for f in read_fields(container):
        if f.kind in skip or f.kind == "file":
            continue
        if f.is_captcha:
            # Not a question: the caller leaves the job for you instead of asking for an answer.
            result.ok = False
            result.captcha = True
            continue
        answer = answer_for(book, f, numbers_only)
        if answer is not None:
            value = answer.value
            if numbers_only and f.kind == "text" and value.lower() in ("yes", "no"):
                value = "1" if value.lower() == "yes" else "0"
            if whole_numbers and f.kind == "text" and answer.number is not None:
                value = whole_number(value)
            if f.value != value:
                try:
                    set_field(page, container, f, value)
                except PlaywrightError:
                    # a hidden or read-only box; if it was required, the empty-field check catches it
                    continue
            result.filled.append((f.question, value, answer.source))
        elif not f.is_empty:
            result.filled.append((f.question, f.value, "kept the site's saved answer"))
        elif f.required:
            # Keep going: collect every unanswered required question, not just the first.
            result.ok = False
            result.unknown = result.unknown or f
            result.unknowns.append(f)
    return result
