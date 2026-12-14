"""Reusable, read-only report components for the optional DingTalk detail panel."""
from __future__ import annotations

from html import escape
from typing import Annotated, Literal

from markdown_it import MarkdownIt
from pydantic import Field

from .models import StrictModel


class DetailHeading(StrictModel):
    label: str = Field(default="", max_length=200)
    title: str = Field(min_length=1, max_length=300)
    identifier: str = Field(default="", max_length=100)
    badge: str = Field(default="", max_length=100)
    subtitle: str = Field(default="", max_length=500)


class DetailFact(StrictModel):
    label: str = Field(min_length=1, max_length=200)
    value: str = Field(max_length=4000)
    wide: bool = False


class DetailFacts(StrictModel):
    type: Literal["facts"]
    title: str = Field(default="", max_length=200)
    items: list[DetailFact] = Field(min_length=1, max_length=100)


class DetailMarkdown(StrictModel):
    type: Literal["markdown"]
    title: str = Field(default="", max_length=200)
    text: str = Field(min_length=1, max_length=60000)
    collapsible: bool = False
    expanded: bool = True


class DetailStep(StrictModel):
    label: str = Field(default="", max_length=200)
    text: str = Field(min_length=1, max_length=10000)


class DetailSteps(StrictModel):
    type: Literal["steps"]
    title: str = Field(default="", max_length=200)
    items: list[DetailStep] = Field(min_length=1, max_length=100)


DetailComponent = Annotated[DetailFacts | DetailMarkdown | DetailSteps, Field(discriminator="type")]


class DetailDocument(StrictModel):
    language: Literal["en", "ar"] = "en"
    direction: Literal["ltr", "rtl"] = "ltr"
    heading: DetailHeading
    components: list[DetailComponent] = Field(min_length=1, max_length=100)


def _markdown() -> MarkdownIt:
    # Content is text/Markdown, never executable page code. Images are represented
    # by their labels rather than fetching arbitrary third-party resources.
    parser = MarkdownIt("commonmark", {"html": False, "breaks": True})
    parser.add_render_rule("image", lambda self, tokens, idx, options, env:
                           escape(tokens[idx].content))
    return parser


def _inline(text: str) -> str:
    return _markdown().renderInline(text)


STYLE = """
:root{font-family:Segoe UI,Tahoma,Arial,sans-serif;color:#1f3046;background:#fff;font-size:16px;line-height:1.75}
*{box-sizing:border-box}body{margin:0}main{max-width:740px;margin:auto;padding:25px 24px 36px}
.brand{display:flex;align-items:center;gap:9px;direction:ltr;unicode-bidi:isolate;margin-bottom:18px;color:#4d6076;font-size:14px;font-weight:650}
.brand img{width:36px;height:36px;object-fit:contain;flex:none;display:block}
.label{font-size:14px;font-weight:650;color:#1768cb;margin-bottom:6px}
.identity{display:flex;align-items:baseline;gap:9px;flex-wrap:wrap}h1{font-size:27px;line-height:1.3;margin:0;font-weight:650;overflow-wrap:anywhere}
.identifier{font-size:20px;font-weight:600;color:#455b73;user-select:all;overflow-wrap:anywhere}.badge{font-size:12px;align-self:center;background:#edf3fa;color:#3b6289;border-radius:5px;padding:1px 7px}
.subtitle{font-size:14px;color:#4a5d75;margin:8px 0 22px;overflow-wrap:anywhere}header{margin-bottom:22px}
.facts{display:grid;grid-template-columns:1fr 1fr;gap:16px 22px;padding:17px;background:#f8fafc;border:1px solid #e4ebf3;border-radius:9px;margin:0}
.fact{min-width:0}.fact.wide{grid-column:1/-1}dt{font-size:14px;color:#4a5d75;margin-bottom:5px}dd{margin:0;font-size:16px;line-height:1.75;font-weight:550;overflow-wrap:anywhere}
section{margin-bottom:23px}section+section{border-top:1px solid #e4e9ef;padding-top:18px}.facts-section+section{border-top:0;padding-top:0}h2,h3,summary{font-size:18px;line-height:1.6;color:#182b43;font-weight:650;margin:0 0 9px}summary{cursor:pointer}p{font-size:16px;margin:0 0 10px;line-height:1.8}p:last-child{margin-bottom:0}strong{font-weight:700}
.content{overflow-wrap:anywhere}.content pre{overflow:auto;background:#f8fafc;padding:12px;border-radius:6px}.content blockquote{margin:10px 0;background:#f6f9fd;padding:10px 14px;border-inline-start:3px solid #d9e3ef;border-radius:5px;color:#293e58}.content img{max-width:100%}
ol.steps{list-style:none;counter-reset:step;padding:0;margin:0}.steps>li{counter-increment:step;display:grid;grid-template-columns:25px 1fr;gap:9px;margin-bottom:13px;overflow-wrap:anywhere}.steps>li:before{content:counter(step);border-radius:50%;background:#edf3fa;color:#4b6b8e;font-size:11px;font-weight:650;width:23px;height:23px;display:grid;place-items:center;margin-top:2px}a{color:#1768cb}summary:focus-visible,a:focus-visible{outline:2px solid #1768cb;outline-offset:3px}
@media(max-width:420px){main{padding:21px 18px 28px}h1{font-size:22px}.facts{gap:12px 14px;padding:14px}}
"""


def render_document(document: DetailDocument, *, navigation: str = '', extra_styles: str = '') -> str:
    """Render typed content; optional navigation/styles are trusted application markup."""
    parts = []
    for component in document.components:
        title = "<h2>" + escape(component.title) + "</h2>" if component.title else ""
        if isinstance(component, DetailFacts):
            body = '<dl class="facts">' + ''.join(
                '<div class="fact' + (' wide' if item.wide else '') + '"><dt>' +
                escape(item.label) + '</dt><dd>' + _inline(item.value) + '</dd></div>'
                for item in component.items) + '</dl>'
        elif isinstance(component, DetailSteps):
            body = '<ol class="steps">' + ''.join(
                '<li><div>' + ('<strong>' + escape(item.label) + ':</strong> ' if item.label else '') +
                _inline(item.text) + '</div></li>' for item in component.items) + '</ol>'
        else:
            body = '<div class="content">' + _markdown().render(component.text) + '</div>'
            if component.collapsible:
                title = '<details' + (' open' if component.expanded else '') + '><summary>' + escape(component.title or ('التفاصيل' if document.language == 'ar' else 'Details')) + '</summary>'
                body += '</details>'
        parts.append(('<section class="facts-section">' if isinstance(component, DetailFacts) else '<section>') + title + body + '</section>')
    return render_page(document.heading, ''.join(parts), language=document.language,
                       direction=document.direction, navigation=navigation, extra_styles=extra_styles)


def render_page(heading: DetailHeading, body: str, *, language: str = 'en',
                direction: str = 'ltr', navigation: str = '', extra_styles: str = '') -> str:
    """Shared page shell. Body/navigation/styles must be application-rendered HTML."""
    if language not in ('en', 'ar') or direction not in ('ltr', 'rtl'):
        raise ValueError('Unsupported page language or direction.')
    return ('<!doctype html><html lang="' + language + '" dir="' + direction + '">'
            '<head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            '<meta name="referrer" content="no-referrer"><title>' + escape(heading.title) +
            ' · Customer360</title><link rel="icon" href="data:,"><style>' + STYLE + extra_styles + '</style></head><body><main>' + navigation +
            '<header><div class="brand"><span>Customer360</span></div>' +
            ('<div class="label">' + escape(heading.label) + '</div>' if heading.label else '') +
            '<div class="identity"><h1><bdi>' + escape(heading.title) + '</bdi></h1>' +
            ('<bdi dir="ltr" class="identifier">' + escape(heading.identifier) + '</bdi>' if heading.identifier else '') +
            ('<bdi dir="auto" class="badge">' + escape(heading.badge) + '</bdi>' if heading.badge else '') + '</div>' +
            ('<div class="subtitle"><bdi>' + _inline(heading.subtitle) + '</bdi></div>' if heading.subtitle else '') +
            '</header>' + body + '</main></body></html>')
