"""Atomic personal daily-bank additions. Transport uses existing delivery jobs."""
from __future__ import annotations

from datetime import date
import json
import secrets
import uuid

from pydantic import Field, model_validator

from .card_bank import BankDocument, BankSection
from .models import StrictModel


class BankAppend(StrictModel):
    corp_id: str = Field(min_length=1, max_length=255)
    recipient_id: str = Field(min_length=1, max_length=255)
    business_date: date
    preview: bool = False
    section: BankSection

    @model_validator(mode='after')
    def package_size(self):
        if len(self.section.model_dump_json().encode()) > 512 * 1024:
            raise ValueError('Bank section exceeds the existing 512 KiB panel-package limit.')
        return self


def _decode(value):
    return json.loads(value) if isinstance(value, str) else value


class CardBankStore:
    def __init__(self, database):
        self.database = database

    def append(self, value: BankAppend):
        """One row lock covers same-recipient/day arrivals from different runs.

        The trusted caller must have completed ordinary package authorization.
        Section keys derive from frozen delivery identity, never a model-chosen
        retry key. Exact retries return the same revision; changed frozen content
        is a conflict, not an implicit correction/replacement.
        """
        section = value.section.model_dump(mode='json')
        with self.database.connection() as c:
            c.execute('INSERT INTO card_banks '
                      '(bank_id,corp_id,recipient_id,business_date,preview,capability_token,sections_json,revision) '
                      'VALUES (%s,%s,%s,%s,%s,%s,%s,0) '
                      'ON DUPLICATE KEY UPDATE bank_id=bank_id',
                      (uuid.uuid4().hex, value.corp_id, value.recipient_id,
                       value.business_date.isoformat(), value.preview, secrets.token_hex(32), '{}'))
            row = c.execute('SELECT bank_id,capability_token,sections_json,revision,revoked_at '
                            'FROM card_banks WHERE corp_id=%s AND recipient_id=%s '
                            'AND business_date=%s AND preview=%s FOR UPDATE',
                            (value.corp_id, value.recipient_id, value.business_date.isoformat(), value.preview)).fetchone()
            if row['revoked_at']:
                raise ValueError('This bank was revoked; retry cannot recreate it.')
            sections = _decode(row['sections_json'])
            previous = sections.get(value.section.key)
            if previous is not None:
                # Older frozen sections predate optional attachment links.
                previous = BankSection.model_validate(previous).model_dump(mode='json')
            if previous is not None and previous != section:
                raise ValueError('This bank section already contains different frozen content; inspect the original delivery.')
            changed = previous is None
            revision = row['revision']
            if changed:
                sections[value.section.key] = section
                revision += 1
                c.execute('UPDATE card_banks SET sections_json=%s,revision=%s WHERE bank_id=%s',
                          (json.dumps(sections, ensure_ascii=False), revision, row['bank_id']))
            return {'bank_id': row['bank_id'], 'capability_token': row['capability_token'],
                    'revision': revision, 'changed': changed}

    def document(self, token: str):
        with self.database.connection() as c:
            row = c.execute('SELECT business_date,preview,sections_json FROM card_banks '
                            'WHERE capability_token=%s AND revoked_at IS NULL', (token,)).fetchone()
        if row is None:
            return None
        return BankDocument.model_validate({'business_date': row['business_date'], 'preview': row['preview'],
                                           'sections': list(_decode(row['sections_json']).values())})

    def revoke(self, bank_id: str) -> bool:
        with self.database.connection() as c:
            row = c.execute('SELECT bank_id FROM card_banks WHERE bank_id=%s', (bank_id,)).fetchone()
            if row is None:
                return False
            c.execute('UPDATE card_banks SET revoked_at=COALESCE(revoked_at,CURRENT_TIMESTAMP(6)) '
                      'WHERE bank_id=%s', (bank_id,))
        return True
