"""Personal daily-bank presentation; content uses the existing typed documents.

This module does not publish, send, choose recipients or run automations. The
delivery integration supplies already-authorized sections and an opaque URL.
"""
from __future__ import annotations

from datetime import date
from html import escape
from typing import Literal
from urllib.parse import urlencode

from pydantic import Field, model_validator

from .detail_documents import DetailDocument, DetailHeading, DetailMarkdown, render_document, render_page
from .models import StrictModel


Topic = Literal['tasks', 'follow_up', 'reports', 'other']
TOPICS = {
    'tasks': ('Tasks', '#f4eefb', '#7650ad'),
    'follow_up': ('Follow-up', '#eaf7f0', '#187552'),
    'reports': ('Reports', '#edf4ff', '#155aba'),
    'other': ('Team Consolidations', '#f2f4f7', '#455b73'),
}


class BankEntry(StrictModel):
    key: str = Field(pattern=r'^[a-zA-Z0-9_-]{1,80}$')
    record_ids: list[str] = Field(default_factory=list)
    document: DetailDocument


class BankCase(BankEntry):
    record_ids: list[str] = Field(min_length=1)


class BankContent(StrictModel):
    topic: Topic
    title: str = Field(min_length=1, max_length=160)
    cases: list[BankCase] = Field(min_length=1, max_length=100)

    @model_validator(mode='after')
    def distinct_cases(self):
        if len({case.key for case in self.cases}) != len(self.cases):
            raise ValueError('Case keys must be unique within a bank section.')
        return self


class BankSection(BankContent):
    # Assigned by trusted delivery from the originating package, not by the model.
    key: str = Field(pattern=r'^[a-zA-Z0-9_-]{1,100}$')
    cases: list[BankEntry] = Field(min_length=1, max_length=100)
    files: list['BankFile'] = Field(default_factory=list)
    report_type: Literal['tasks', 'follow_up', 'reports', 'qa', 'other'] = 'other'


class BankFile(StrictModel):
    name: str = Field(min_length=1, max_length=255)
    url: str = Field(pattern=r'^https://alidocs\.dingtalk\.com/i/nodes/[A-Za-z0-9_-]+$')


class TeamBank(StrictModel):
    """Route an unchanged employee management summary into their daily Bank."""
    business_date: date
    title: str = Field(min_length=1, max_length=160)
    report_type: Literal['tasks', 'follow_up', 'reports', 'qa', 'other'] = 'other'
    preview: bool = False


class PersonalBank(BankContent):
    business_date: date
    preview: bool = False

    @model_validator(mode='after')
    def bounded_content(self):
        if any(not c.record_ids for c in self.cases):
            raise ValueError('Personal bank cases require customer IDs.')
        if len(self.model_dump_json().encode()) > 512 * 1024:
            raise ValueError('Personal bank content exceeds the 512 KiB panel-package limit.')
        return self


class BankDocument(StrictModel):
    business_date: date
    preview: bool = False
    sections: list[BankSection] = Field(default_factory=list)

    @model_validator(mode='after')
    def distinct_sections(self):
        if len({section.key for section in self.sections}) != len(self.sections):
            raise ValueError('Bank section keys must be unique.')
        return self

    def ordered_sections(self) -> list[BankSection]:
        order = {key: index for index, key in enumerate(TOPICS)}
        reports = {key: index for index, key in enumerate(('tasks', 'follow_up', 'reports', 'qa', 'other'))}
        return sorted(self.sections, key=lambda section: (
            order[section.topic], reports[section.report_type], section.title.casefold(), section.key))


def topic_summaries(bank: BankDocument) -> list[dict]:
    """Same ordering for the outer native card and the inner topic index."""
    return [
        {'key': topic, 'title': title, 'count': sum(len(s.cases) for s in bank.sections if s.topic == topic)}
        for topic, (title, _, _) in TOPICS.items()
        if any(s.topic == topic for s in bank.sections)
    ]


def _link(**selection: str) -> str:
    # Query-only navigation stays inside this recipient/day capability URL.
    return '?' + urlencode(selection) if selection else '?'


def _navigation(label: str, **selection: str) -> str:
    return ('<nav aria-label="Report navigation"><a class="bank-back" href="' +
            escape(_link(**selection), quote=True) + '">' + escape(label) + '</a></nav>')


STYLE = '''
.bank-back{display:inline-block;padding:9px 0;margin-bottom:12px;font-weight:600}
.bank-topics,.bank-cases{list-style:none;padding:0;margin:0}
.bank-topics li,.bank-cases li{margin:10px 0}
.bank-topics a,.bank-cases a{display:block;text-decoration:none;padding:15px;border-radius:9px}
.bank-topics a{background:var(--topic-bg);color:var(--topic-fg)}
.bank-cases a{background:#f8fafc;border:1px solid #e4ebf3;color:#1f3046}
.bank-name{font-weight:650;font-size:18px}.bank-count{display:block;font-size:14px;margin-top:4px}
.bank-case-id{display:block;font-size:14px;color:#455b73;margin-top:4px}
@media(prefers-color-scheme:dark){
 .bank-topics a{background:#203048;color:#e4ecfb}
}
'''


def _shell(bank: BankDocument, title: str, body: str, navigation: str = '') -> str:
    # Reuse the existing typography, logo and escaping contract. Structural bank
    # markup is application-owned, never model-provided HTML.
    heading = DetailHeading(title=title, subtitle=bank.business_date.strftime('%d %b %Y'),
                            badge='PREVIEW' if bank.preview else '')
    return render_page(heading, body, navigation=navigation, extra_styles=STYLE)


def render_bank(bank: BankDocument, *, topic: str | None = None,
                section: str | None = None, case: str | None = None) -> str:
    """Render an index, topic list or case with deterministic parent navigation.

    A malformed or unknown selector is rejected; callers should serve the same
    unavailable response as for other missing reports. No browser-history or
    client JavaScript is needed to return to the parent.
    """
    if (section is None) != (case is None):
        raise ValueError('A case needs both its section and case key.')
    if topic is None:
        if section is not None:
            raise ValueError('A case needs its topic.')
        rows = []
        for summary in topic_summaries(bank):
            key = summary['key']
            _, background, foreground = TOPICS[key]
            rows.append('<li><a style="--topic-bg:' + background + ';--topic-fg:' + foreground +
                        '" href="' + escape(_link(topic=key), quote=True) + '">' +
                        '<span class="bank-name">' + escape(summary['title']) + '</span>' +
                        '<span class="bank-count">' + str(summary['count']) +
                        (' reports' if key == 'other' else ' cases') + '</span></a></li>')
        body = '<ul class="bank-topics">' + ''.join(rows) + '</ul>' if rows else '<p>No reports yet.</p>'
        return _shell(bank, 'Your daily tasks', body)

    sections = [s for s in bank.ordered_sections() if s.topic == topic]
    if not sections:
        raise ValueError('Topic is unavailable.')
    if section is not None:
        selected = next((s for s in sections if s.key == section), None)
        selected_case = next((c for c in selected.cases if c.key == case), None) if selected else None
        if selected_case is None:
            raise ValueError('Case is unavailable.')
        label = 'الرجوع إلى قائمة الحالات' if selected_case.document.language == 'ar' else 'Back to cases'
        if topic == 'other':
            label = 'Back to Team Consolidations'
        navigation = _navigation(label, topic=topic)
        if bank.preview:
            navigation += '<p class="label">PREVIEW · Not a new employee assignment</p>'
        document = selected_case.document
        if topic == 'other' and selected.files:
            document = document.model_copy(update={'components': [
                DetailMarkdown(type='markdown', text='\n\n'.join('[📊 Open report workbook](' + f.url + ')' for f in selected.files)), *document.components]})
        return render_document(document, navigation=navigation, extra_styles=STYLE)

    if topic == 'reports' and any(s.files for s in sections):
        # Show files before the item list.
        english = all(c.document.language == 'en' for s in sections for c in s.cases)
        document = DetailDocument.model_validate({
            'language': 'en' if english else 'ar', 'direction': 'ltr' if english else 'rtl', 'heading': {'title': '🎯 Reports',
                'subtitle': bank.business_date.strftime('%d %b %Y'), 'badge': 'PREVIEW' if bank.preview else ''},
            'components': [
                {'type': 'markdown', 'text': '\n\n'.join(('[' + ('📊 Open daily report workbook' if english else '📊 فتح ملف report اليومي') + '](' + f.url + ')')
                    for s in sections for f in s.files)},
                {'type': 'markdown', 'title': 'Record list' if english else 'قائمة السجلات', 'text': '\n\n'.join(
                    '[' + _markdown_label(c.document.heading.title + ' · ' + c.document.heading.identifier) + ']('
                    + _link(topic=topic, section=s.key, case=c.key) + ')' for s in sections for c in s.cases)}]})
        return render_document(document, navigation=_navigation('Back to daily tasks'), extra_styles=STYLE)

    if topic == 'other':
        # Match the approved preview: one heading/link per management report,
        # without repeating a report title as both a section and a case tile.
        document = DetailDocument.model_validate({
            'language': 'en', 'heading': {'title': 'Team Consolidations',
                'subtitle': bank.business_date.strftime('%d %b %Y'), 'badge': 'PREVIEW' if bank.preview else ''},
            'components': [{'type': 'markdown', 'title': item.title,
                'text': '[Open report](' + _link(topic=topic, section=item.key, case=entry.key) + ')'}
                for item in sections for entry in item.cases]})
        return render_document(document, navigation=_navigation('Back to daily tasks'), extra_styles=STYLE)
    rows = []
    for item in sections:
        if len(sections) > 1 or topic == 'other':
            rows.append('<h2>' + escape(item.title) + '</h2>')
        for file in item.files:
            rows.append('<p><a class="bank-file" href="' + escape(file.url, quote=True) +
                        '">📎 ' + escape(file.name) + '</a></p>')
        rows.append('<ul class="bank-cases">')
        for item_case in item.cases:
            heading = item_case.document.heading
            rows.append('<li><a href="' + escape(_link(topic=topic, section=item.key, case=item_case.key), quote=True) +
                        '"><bdi class="bank-name">' + escape(heading.title) + '</bdi>' +
                        ('<bdi class="bank-case-id">' + escape(heading.identifier) + '</bdi>' if heading.identifier else '') +
                        '</a></li>')
        rows.append('</ul>')
    return _shell(bank, TOPICS[topic][0], ''.join(rows), _navigation('Back to daily tasks'))


def _markdown_label(value: str) -> str:
    """Treat customer-controlled labels as text inside a generated Markdown link."""
    return value.replace('\\', '\\\\').replace('[', '\\[').replace(']', '\\]').replace('\n', ' ')
