"""Append a validated case revision to a project-owned JSONL journal."""
import argparse
import datetime as dt
import json
import os
from pathlib import Path

FIELDS = {'record_id', 'case_id', 'recorded_at', 'supersedes', 'person_ids',
          'object_refs', 'fact', 'sources', 'ambiguity', 'options', 'question',
          'answer', 'scope', 'action', 'open_questions', 'skill_proposals'}


def validate(record):
    if set(record) != FIELDS:
        raise ValueError('Journal fields differ from the documented format')
    for key in ['record_id', 'case_id', 'fact', 'ambiguity', 'question']:
        if not isinstance(record[key], str) or not record[key].strip():
            raise ValueError('Missing case field: ' + key)
    timestamp = dt.datetime.fromisoformat(record['recorded_at'])
    if timestamp.tzinfo is None:
        raise ValueError('recorded_at needs a timezone')
    for key in ['person_ids', 'object_refs', 'sources', 'options', 'open_questions', 'skill_proposals']:
        if not isinstance(record[key], list):
            raise ValueError(key + ' must be an array')
    if not record['sources'] or not record['options']:
        raise ValueError('A case needs sources and considered options')
    if any(not isinstance(s,dict) or not s.get('reference') for s in record['sources']):
        raise ValueError('Every source needs an addressable reference')
    if any(not isinstance(o,dict) or not o.get('id') or not o.get('meaning') for o in record['options']):
        raise ValueError('Every option needs an ID and meaning')
    if set(record['scope']) != {'includes', 'excludes', 'conditions'}:
        raise ValueError('Scope needs includes, excludes and conditions')
    if any(not isinstance(record['scope'][k],list) for k in record['scope']):
        raise ValueError('Scope fields must be arrays')
    if record['answer'] is not None:
        if not record['answer'].get('text') or not record['answer'].get('reference'):
            raise ValueError('Answer needs text and reference')
    if record['action']['status'] not in ['waiting', 'prepared', 'applied', 'verified', 'excluded']:
        raise ValueError('Unknown action status')
    if not record['action'].get('description'):
        raise ValueError('Action needs a description, including when it is waiting')
    if record['action']['status'] in ['applied', 'verified']:
        if not record['answer'] or not record['action'].get('report'):
            raise ValueError('Applied case needs a resolved answer and action report')
    for proposal in record['skill_proposals']:
        if not all(proposal.get(k) for k in ['id', 'wording', 'section', 'rationale', 'limits', 'status']):
            raise ValueError('Incomplete skill rule proposal')
        if proposal['status'] not in ['proposed', 'accepted', 'implemented', 'rejected']:
            raise ValueError('Unknown proposal status')
        if proposal['status'] == 'implemented' and not proposal.get('implementation_ref'):
            raise ValueError('Implemented rule needs an update reference')


def append(journal, record):
    validate(record)
    journal = Path(journal).resolve()
    journal.parent.mkdir(parents=True, exist_ok=True)
    lock = journal.with_suffix(journal.suffix + '.write-lock')
    # This is our own short-lived journal lock, never the Gramps database lock.
    with lock.open('x', encoding='utf-8'):
        pass
    try:
        existing = journal.read_text(encoding='utf-8') if journal.exists() else ''
        history = [json.loads(line) for line in existing.splitlines()]
        for row in history:
            validate(row)
        if any(row['record_id'] == record['record_id'] for row in history):
            raise ValueError('Duplicate record_id')
        revisions = [row for row in history if row['case_id'] == record['case_id']]
        expected = revisions[-1]['record_id'] if revisions else None
        if record['supersedes'] != expected:
            raise ValueError('supersedes must point to the latest case revision')
        with journal.open('ab') as stream:
            prefix = '\n' if existing and not existing.endswith('\n') else ''
            stream.write((prefix + json.dumps(record, ensure_ascii=False, separators=(',', ':')) + '\n').encode('utf-8'))
            stream.flush()
            os.fsync(stream.fileno())
    finally:
        lock.unlink()
    return {'status': 'recorded', 'case_id': record['case_id'], 'record_id': record['record_id']}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--journal', type=Path, required=True)
    parser.add_argument('--record', type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(append(args.journal, json.loads(args.record.read_text(encoding='utf-8-sig'))), ensure_ascii=False))


if __name__ == '__main__':
    main()
