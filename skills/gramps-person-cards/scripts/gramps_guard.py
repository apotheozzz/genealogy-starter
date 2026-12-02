"""Checked Gramps 6.0.8 JSON/SQLite adapter; every write needs an explicit bundle.

No genealogy inference is performed here. A plan contains fully reviewed native
objects, fact decisions and semantic assertions. All reports fail closed.
"""
import argparse
import contextlib
import copy
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys

sys.dont_write_bytecode = True
from gramps_native import digest, load

CLASSES = dict(person='Person', family='Family', event='Event', place='Place',
               source='Source', citation='Citation', note='Note', media='Media',
               repository='Repository', tag='Tag')
COUNTERS = dict(person='pmap_index', family='fmap_index', event='emap_index',
                place='lmap_index', source='smap_index', citation='cmap_index',
                note='nmap_index', media='omap_index', repository='rmap_index')
EXPECTED = {
    'person': 'handle given_name surname json_data gramps_id gender death_ref_index birth_ref_index change private',
    'family': 'handle json_data gramps_id father_handle mother_handle change private',
    'event': 'handle json_data gramps_id description place change private',
    'place': 'handle enclosed_by json_data gramps_id title long lat code change private',
    'source': 'handle json_data gramps_id title author pubinfo abbrev change private',
    'citation': 'handle json_data gramps_id page confidence source_handle change private',
    'note': 'handle json_data gramps_id format change private',
    'media': 'handle json_data gramps_id path mime desc checksum change private',
    'repository': 'handle json_data gramps_id name change private',
    'tag': 'handle json_data name color priority change',
    'reference': 'obj_handle obj_class ref_handle ref_class',
    'gender_stats': 'given_name female male unknown',
    'metadata': 'setting json_data value', 'name_group': 'name grouping'}


class GuardError(ValueError):
    pass


def require(condition, message):
    if not condition:
        raise GuardError(message)


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def hashed(value):
    return hashlib.sha256(encoded(value).encode('utf-8')).hexdigest()


def write_json(path, value):
    Path(path).write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


def read_json(path):
    return json.loads(Path(path).read_text(encoding='utf-8-sig'))


def adapter_fingerprint():
    folder = Path(__file__).resolve().parent
    return {name: digest(folder / name) for name in ['gramps_guard.py','gramps_native.py']}


@contextlib.contextmanager
def connect(path, write=False):
    path = Path(path).resolve(strict=True)
    c = sqlite3.connect(path.as_uri() + ('?mode=rw' if write else '?mode=ro'), uri=True, timeout=0)
    c.row_factory = sqlite3.Row
    if not write:
        c.execute('PRAGMA query_only=ON')
    try:
        yield c
    finally:
        c.close()


def schema(c):
    tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    require(tables == set(EXPECTED), 'Unknown table set; inspect/adapt this schema first')
    for table, names in EXPECTED.items():
        info = list(c.execute('PRAGMA table_info(' + table + ')'))
        require([r[1] for r in info] == names.split(),
                'Unsupported columns: ' + table)
        for field in info:
            name = field[1]
            typ = 'TEXT'
            if name in ['handle','obj_handle','ref_handle','father_handle','mother_handle','source_handle','place','enclosed_by','setting'] or (table == 'name_group' and name == 'name'):
                typ = 'VARCHAR(50)'
            elif name in ['gender','death_ref_index','birth_ref_index','change','private','confidence','format','priority','female','male','unknown']:
                typ = 'INTEGER'
            elif name == 'color':
                typ = 'VARCHAR(13)'
            elif name == 'value':
                typ = 'BLOB'
            pk = name == 'handle' or (table == 'metadata' and name == 'setting') or (table == 'name_group' and name == 'name')
            require(field[2].upper() == typ and field[3] == int(pk) and field[4] is None and field[5] == int(pk),
                    'Unsupported column type/constraints: ' + table + '/' + name)
    require(not list(c.execute("SELECT name FROM sqlite_master WHERE type='trigger'")),
            'Unverified SQLite triggers; inspect/adapt the schema first')
    version = c.execute("SELECT json_data FROM metadata WHERE setting='version'").fetchone()
    require(version and json.loads(version[0]) == {'type': 'str', 'value': '21'},
            'Unsupported database metadata version or non-JSON database')
    return hashed([tuple(r) for r in c.execute(
        "SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name")])


def logical(c):
    """Fingerprint every row, including untouched tables and legacy BLOB metadata."""
    def cell(v):
        return {'blob': v.hex()} if isinstance(v, bytes) else v
    rows = {t: sorted((encoded([cell(v) for v in row]) for row in c.execute('SELECT * FROM ' + t)))
            for t in EXPECTED}
    return hashed({'schema': schema(c), 'rows': rows})


def objects(c):
    return {t: {r['handle']: dict(r) for r in c.execute('SELECT * FROM ' + t)} for t in CLASSES}


def document_rows(rows):
    return {t: {h: json.loads(r['json_data']) for h, r in values.items()} for t, values in rows.items()}


def auxiliary(c):
    return {'schema': schema(c),
            'metadata': {r['setting']: dict(r) for r in c.execute('SELECT * FROM metadata')},
            'name_group': sorted(tuple(r) for r in c.execute('SELECT * FROM name_group')),
            'gender_stats': {r[0]: tuple(r)[1:] for r in c.execute('SELECT * FROM gender_stats')}}


def secondary(obj, doc):
    result = {name: getattr(obj, name) for name, *_ in obj.get_secondary_fields()}
    if doc['_class'] == 'Person':
        name = obj.get_primary_name()
        surnames = name.get_surname_list()
        result.update(given_name=name.get_first_name(), surname=surnames[0].get_surname() if surnames else '')
    elif doc['_class'] == 'Place':
        refs = obj.get_placeref_list()
        result['enclosed_by'] = refs[0].ref if refs else ''
    return {k: int(v) if isinstance(v, bool) else v for k, v in result.items()}


def native_object(doc, serializer, expected_class):
    require(doc.get('_class') == expected_class, 'Native class mismatch')
    obj = serializer.string_to_object(None, encoded(doc))
    require(json.loads(serializer.object_to_string(obj)) == doc, 'Lossy native JSON roundtrip')
    return obj


def media_state(docs, media_root=None):
    result = {}
    for h, doc in docs['media'].items():
        p = Path(doc['path'])
        if not p.is_absolute():
            require(media_root is not None, 'Relative media requires --media-root')
            p = Path(media_root) / p
        p = p.resolve(strict=True)
        require(p.is_file(), 'Missing media file')
        actual = hashlib.md5(p.read_bytes()).hexdigest()
        require(not doc['checksum'] or actual == doc['checksum'], 'Media checksum mismatch: ' + h)
        result[h] = {'path': str(p), 'sha256': digest(p)}
    return result


def verify(c, serializer, media_root=None, before=None, changed=(), before_aux=None):
    schema(c)
    require([r[0] for r in c.execute('PRAGMA integrity_check')] == ['ok'], 'SQLite integrity failure')
    require(not list(c.execute('PRAGMA foreign_key_check')), 'SQLite foreign-key failure')
    rows = objects(c)
    docs = document_rows(rows)
    handles, refs = {}, set()
    from gramps.gen.lib.genderstats import GenderStats
    stats = GenderStats()
    for table, records in docs.items():
        ids = set()
        for h, doc in records.items():
            require(h and h == doc['handle'] and h not in handles, 'Duplicate/invalid handle')
            handles[h] = CLASSES[table]
            if table != 'tag':
                require(doc['gramps_id'] and doc['gramps_id'] not in ids, 'Duplicate/empty Gramps ID')
                ids.add(doc['gramps_id'])
            obj = native_object(doc, serializer, CLASSES[table])
            fields = secondary(obj, doc)
            if before and table == 'person' and h in before['person']:
                old = before['person'][h]
                if json.loads(old['json_data'])['primary_name'] == doc['primary_name']:
                    fields.update(given_name=old['given_name'], surname=old['surname'])
            for key, value in fields.items():
                require(rows[table][h][key] == value, 'Secondary field mismatch: ' + table + '/' + key)
            if table == 'person':
                stats.count_person(obj)
            refs.update((h, CLASSES[table], rh, cls) for cls, rh in obj.get_referenced_handles_recursively())
    for _, _, rh, cls in refs:
        require(handles.get(rh) == cls, 'Dangling or wrong-class reference')
    actual_refs = [tuple(r) for r in c.execute('SELECT * FROM reference')]
    require(len(actual_refs) == len(set(actual_refs)) and set(actual_refs) == refs, 'reference index mismatch')
    actual_stats = {r[0]: tuple(r)[1:] for r in c.execute('SELECT given_name,female,male,unknown FROM gender_stats')}
    # Zero historical keys can survive native uncount_person. They are not removed.
    expected_stats = stats.save_stats()
    require(all(actual_stats.get(k) == tuple(v) for k, v in expected_stats.items())
            and all(k in expected_stats or v == (0, 0, 0) for k, v in actual_stats.items())
            and len(actual_stats) == c.execute('SELECT count(*) FROM gender_stats').fetchone()[0],
            'Native GenderStats mismatch')
    for table, counter in COUNTERS.items():
        setting = c.execute('SELECT json_data FROM metadata WHERE setting=?', (counter,)).fetchone()
        require(setting is not None, 'Missing ID counter')
        value = json.loads(setting[0])
        require(value['type'] == 'int' and isinstance(value['value'], int), 'Invalid ID counter')
        numbers = [int(m.group(1)) for d in docs[table].values()
                   if (m := re.fullmatch(r'[^0-9]+([0-9]+)', d['gramps_id']))]
        require(value['value'] >= max(numbers, default=0), 'ID counter behind records')
    for h, p in docs['person'].items():
        for field, member in [('family_list', 'spouse'), ('parent_family_list', 'child')]:
            require(len(p[field]) == len(set(p[field])), 'Duplicate family link')
            for f in p[field]:
                family = docs['family'][f]
                require(h in ([family['father_handle'], family['mother_handle']] if member == 'spouse'
                              else [r['ref'] for r in family['child_ref_list']]), 'Person/family backlink mismatch')
        require(len([(r['ref'], encoded(r['role'])) for r in p['event_ref_list']]) ==
                len({(r['ref'], encoded(r['role'])) for r in p['event_ref_list']}), 'Duplicate event role')
        for index_field in ['birth_ref_index', 'death_ref_index']:
            idx = p[index_field]
            require(isinstance(idx, int) and -1 <= idx < len(p['event_ref_list']), 'Invalid primary event index')
    for h, f in docs['family'].items():
        for role in ['father_handle', 'mother_handle']:
            if f[role]:
                require(h in docs['person'][f[role]]['family_list'], 'Missing spouse backlink')
        children = [r['ref'] for r in f['child_ref_list']]
        require(len(children) == len(set(children)), 'Duplicate child link')
        for child in children:
            require(h in docs['person'][child]['parent_family_list'], 'Missing child backlink')
    if before:
        changed = set(map(tuple, changed))
        for table in CLASSES:
            for h in set(before[table]) | set(rows[table]):
                if (table, h) not in changed:
                    require(before[table].get(h) == rows[table].get(h), 'Unplanned record change')
    if before_aux is not None:
        current_aux = auxiliary(c)
        require(current_aux['schema'] == before_aux['schema']
                and current_aux['name_group'] == before_aux['name_group'], 'Unplanned schema or name-group change')
        expected_meta = copy.deepcopy(before_aux['metadata'])
        for table, counter in COUNTERS.items():
            raw = expected_meta[counter]
            data = json.loads(raw['json_data'])
            maximum = max([data['value'], *[int(m.group(1)) for d in docs[table].values()
                          if (m := re.fullmatch(r'[^0-9]+([0-9]+)', d['gramps_id']))]])
            if maximum != data['value']:
                raw['json_data'] = encoded({'type':'int','value':maximum})
        require(current_aux['metadata'] == expected_meta, 'Unplanned metadata change')
        expected_gstats = GenderStats(copy.deepcopy(before_aux['gender_stats']))
        for h in set(before['person']) | set(docs['person']):
            previous = json.loads(before['person'][h]['json_data']) if h in before['person'] else None
            current = docs['person'].get(h)
            if current != previous:
                if previous:
                    expected_gstats.uncount_person(native_object(previous,serializer,'Person'))
                if current:
                    expected_gstats.count_person(native_object(current,serializer,'Person'))
        require(current_aux['gender_stats'] == expected_gstats.save_stats(), 'Unplanned GenderStats change')
    return {'counts': {t: len(v) for t, v in docs.items()}, 'logical_sha256': logical(c),
            'media': media_state(docs, media_root),
            'checks': ['sqlite_integrity', 'native_json_roundtrip', 'all_references_and_targets',
                       'secondary_fields', 'family_backlinks', 'event_roles', 'id_counters',
                       'native_gender_stats', 'media_files'] + (['unchanged_records'] if before else [])
                       + (['unchanged_schema_metadata_and_name_groups'] if before_aux is not None else [])}


def assert_invariants(c, checks):
    docs = document_rows(objects(c))
    for check in checks:
        value = docs[check['table']].get(check['handle'])
        for key in check.get('path', []):
            require(value is not None, 'Missing assertion object')
            value = value[key]
        require(value == check['equals'], 'Semantic assertion failed: ' + check['label'])


def apply_records(c, changes, serializer):
    """Only called inside an owned transaction, on a copy first."""
    old = objects(c)
    old_aux = auxiliary(c)
    olddocs = document_rows(old)
    from gramps.gen.lib.genderstats import GenderStats
    gstats = GenderStats({r[0]: tuple(r)[1:] for r in c.execute('SELECT * FROM gender_stats')})
    for change in changes:
        table, h, doc = change['table'], change['handle'], change['after']
        require(table in CLASSES, 'Unsupported change table')
        require(doc is None or doc['handle'] == h, 'Change handle mismatch')
        if table == 'person' and h in olddocs[table]:
            gstats.uncount_person(native_object(olddocs[table][h], serializer, 'Person'))
        c.execute('DELETE FROM reference WHERE obj_handle=?', (h,))
        if doc is None:
            require(h in old[table], 'Cannot delete missing object')
            c.execute('DELETE FROM ' + table + ' WHERE handle=?', (h,))
            continue
        obj = native_object(doc, serializer, CLASSES[table])
        fields = secondary(obj, doc)
        if table == 'person':
            if h in old[table] and olddocs[table][h]['primary_name'] == doc['primary_name']:
                fields.update(given_name=old[table][h]['given_name'], surname=old[table][h]['surname'])
            gstats.count_person(obj)
        fields.update(handle=h, json_data=encoded(doc))
        columns = EXPECTED[table].split()
        require(set(fields) == set(columns), 'Native secondary fields do not match schema: ' + table)
        if h in old[table]:
            selected = [k for k in columns if k != 'handle']
            c.execute('UPDATE ' + table + ' SET ' + ','.join(k + '=?' for k in selected) + ' WHERE handle=?',
                      [fields[k] for k in selected] + [h])
        else:
            c.execute('INSERT INTO ' + table + '(' + ','.join(columns) + ') VALUES (' + ','.join('?' for _ in columns) + ')',
                      [fields[k] for k in columns])
        c.executemany('INSERT INTO reference VALUES (?,?,?,?)',
                      [(h, CLASSES[table], rh, cls) for cls, rh in sorted(set(obj.get_referenced_handles_recursively()))])
    c.execute('DELETE FROM gender_stats')
    c.executemany('INSERT INTO gender_stats VALUES (?,?,?,?)',
                  [(name, *counts) for name, counts in sorted(gstats.save_stats().items())])
    docs = document_rows(objects(c))
    for table, counter in COUNTERS.items():
        data = json.loads(c.execute('SELECT json_data FROM metadata WHERE setting=?', (counter,)).fetchone()[0])
        numbers = [int(m.group(1)) for d in docs[table].values()
                   if (m := re.fullmatch(r'[^0-9]+([0-9]+)', d['gramps_id']))]
        value = max([data['value'], *numbers])
        if value != data['value']:
            c.execute('UPDATE metadata SET json_data=? WHERE setting=?',
                      (encoded({'type': 'int', 'value': value}), counter))
    return old, old_aux


def guard_closed(path):
    path = Path(path).resolve(strict=True)
    require(not (path.parent / 'lock').exists(), 'Close Gramps normally; a database lock exists')
    for suffix in ['-wal', '-shm', '-journal']:
        require(not Path(str(path) + suffix).exists(), 'Active SQLite sidecar: ' + suffix)
    require(os.name == 'nt', 'Direct apply process guard is verified only on Windows')
    shell = shutil.which('powershell') or shutil.which('pwsh')
    require(shell, 'PowerShell process check unavailable')
    result = subprocess.run([shell, '-NoProfile', '-NonInteractive', '-Command',
        "$ErrorActionPreference='Stop'; Get-Process | Where-Object { $_.ProcessName -in @('gramps','grampsw','grampsd') } | Select-Object -ExpandProperty ProcessName"],
        capture_output=True, text=True, check=True)
    require(not result.stdout.strip(), 'Close Gramps normally with user edits saved')


def sidecars(path):
    return {str(p.name): digest(p) for p in [Path(str(path) + s) for s in ['-wal', '-shm', '-journal']]
            if p.is_file()}


def snapshot(db, bundle):
    db, bundle = Path(db).resolve(strict=True), Path(bundle).resolve()
    require(not db.is_relative_to(bundle) and not bundle.is_relative_to(db.parent),
            'Bundle must be outside the source database directory')
    bundle.mkdir(parents=True, exist_ok=False)
    baseline = digest(db)
    journals = sidecars(db)
    with connect(db) as src, sqlite3.connect(bundle / 'sqlite.db') as dst:
        src.execute('BEGIN')
        source_logical = logical(src)
        src.backup(dst)
    require(digest(db) == baseline and sidecars(db) == journals, 'Source changed while copying; reprepare')
    identity = {}
    for name in ['name.txt', 'database.txt']:
        p = db.parent / name
        require(p.is_file(), 'Database identity file missing: ' + name)
        identity[name] = digest(p)
        shutil.copy2(p, bundle / name)
    manifest = {'source': str(db), 'source_sha256': baseline, 'source_sidecars': journals,
                'database_directory_id': db.parent.name, 'identity_sha256': identity,
                'backup_sha256': digest(bundle / 'sqlite.db'), 'source_logical_sha256': source_logical,
                'prepared_at_utc': dt.datetime.now(dt.timezone.utc).isoformat()}
    write_json(bundle / 'manifest.json', manifest)
    return manifest


def stage(db, bundle, proposal, serializer, runtime, media_root=None):
    require(proposal.get('format') == 'gramps-person-cards-1', 'Unsupported proposal format')
    require(proposal.get('baseline_sha256') == digest(db), 'Proposal is based on a different database')
    changes = proposal['changes']
    require(changes, 'Empty change plan')
    keys = [(r['table'], r['handle']) for r in changes]
    require(len(set(keys)) == len(keys), 'Multiple writes to one object')
    decisions = {d['id']: d for d in proposal['decisions']}
    require(len(decisions) == len(proposal['decisions']), 'Duplicate decision ID')
    for change in changes:
        require(change.get('reason') and change.get('evidence') and change.get('decision_ids'),
                'Change needs reason, evidence and fact-level decisions')
        require(set(change['decision_ids']) <= decisions.keys(), 'Unknown decision ID')
    require(proposal.get('assertions'), 'Plan needs semantic assertions, including preserved data')
    manifest = snapshot(db, bundle)
    bundle = Path(bundle)
    require(manifest['source_sha256'] == proposal['baseline_sha256'], 'Source changed before snapshot')
    with connect(bundle / 'sqlite.db') as c:
        before_result = verify(c, serializer, media_root)
    staged = bundle / 'staged.db'
    shutil.copy2(bundle / 'sqlite.db', staged)
    plan = copy.deepcopy(proposal)
    plan.update(runtime=runtime, adapter_sha256=adapter_fingerprint(),
                media_root=str(Path(media_root).resolve()) if media_root else None)
    with connect(staged, True) as c:
        c.execute('BEGIN EXCLUSIVE')
        try:
            before, before_aux = apply_records(c, changes, serializer)
            result = verify(c, serializer, media_root, before, keys, before_aux)
            assert_invariants(c, plan['assertions'])
            require(all(result['media'].get(h) == v for h, v in before_result['media'].items()),
                    'Existing media was moved, changed or removed; requires a separate media plan')
            c.commit()
        except BaseException:
            c.rollback()
            raise
    plan['expected_logical_sha256'] = result['logical_sha256']
    write_json(bundle / 'plan.json', plan)
    proof = {'status': 'staged_and_verified', 'plan_sha256': digest(bundle / 'plan.json'),
             'staged_sha256': digest(staged), 'backup_sha256': digest(bundle / 'sqlite.db'),
             'result': result}
    write_json(bundle / 'staged-verified.json', proof)
    return {'status': proof['status'], 'counts': result['counts'], 'changes': len(changes)}


def apply(db, bundle, serializer, runtime, authorization_ref):
    db, bundle = Path(db).resolve(strict=True), Path(bundle).resolve(strict=True)
    manifest, plan, proof = [read_json(bundle / n) for n in ['manifest.json', 'plan.json', 'staged-verified.json']]
    require(str(db) == manifest['source'], 'Apply target differs from the prepared database')
    require(plan.get('adapter_sha256') == adapter_fingerprint(), 'Adapter changed after copy verification; reprepare')
    require(runtime['source_sha256'] == plan['runtime']['source_sha256'], 'Installed Gramps changed; reprepare')
    require(authorization_ref and authorization_ref == plan.get('authorization_ref'), 'Authorization reference differs')
    decisions = {d['id']: d for d in plan['decisions']}
    for change in plan['changes']:
        for ident in change['decision_ids']:
            d = decisions[ident]
            require(d['status'] == 'accepted' and d.get('authorization_ref'), 'Unresolved or unaccepted fact')
            require(not d.get('condition') or d.get('condition_satisfied') is True,
                    'Conditional authorization is not fulfilled')
    require(proof['status'] == 'staged_and_verified' and proof['plan_sha256'] == digest(bundle / 'plan.json')
            and proof['backup_sha256'] == manifest['backup_sha256'] == digest(bundle / 'sqlite.db')
            and proof['staged_sha256'] == digest(bundle / 'staged.db'), 'Bundle proof mismatch')
    for name, checksum in manifest['identity_sha256'].items():
        require(digest(db.parent / name) == checksum and digest(bundle / name) == checksum, 'Database identity changed')
    guard_closed(db)
    with connect(bundle / 'sqlite.db') as b:
        before = objects(b)
        before_aux = auxiliary(b)
        require(logical(b) == manifest['source_logical_sha256'], 'Backup logical fingerprint mismatch')
    keys = [(r['table'], r['handle']) for r in plan['changes']]
    with connect(db) as c:
        current = logical(c)
        if current == plan['expected_logical_sha256']:
            require(verify(c, serializer, plan['media_root'], before, keys, before_aux) == proof['result'],
                    'Already-applied result differs from the tested copy')
            assert_invariants(c, plan['assertions'])
            return {'status': 'already_applied_and_verified'}
    require(digest(db) == manifest['source_sha256'], 'Database changed after preparation; reprepare')
    require(not manifest['source_sidecars'], 'Prepared with active SQLite sidecars; reprepare after normal closure')
    # Acquire the SQLite writer lock, then recheck. Never overwrite the live file.
    with connect(db, True) as c:
        c.execute('BEGIN EXCLUSIVE')
        try:
            guard_closed(db)
            require(digest(db) == manifest['source_sha256'] and logical(c) == manifest['source_logical_sha256'],
                    'Database changed while acquiring the writer lock')
            apply_records(c, plan['changes'], serializer)
            result = verify(c, serializer, plan['media_root'], before, keys, before_aux)
            assert_invariants(c, plan['assertions'])
            require(result == proof['result'], 'Live result differs from the tested copy')
            c.commit()
        except BaseException:
            c.rollback()
            raise
    with connect(db) as c:
        after = verify(c, serializer, plan['media_root'], before, keys, before_aux)
        assert_invariants(c, plan['assertions'])
        require(after == proof['result'], 'Post-commit verification failed; preserve files, investigate before recovery')
    write_json(bundle / 'after.json', {'status': 'applied_and_verified', 'sha256': digest(db), 'result': after})
    return {'status': 'applied_and_verified', 'counts': after['counts']}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('command', choices=['inspect', 'stage', 'apply', 'verify'])
    p.add_argument('--db', type=Path, required=True)
    p.add_argument('--gramps-root', type=Path, required=True)
    p.add_argument('--work-dir', type=Path, required=True, help='Isolated runtime directory, outside live DB')
    p.add_argument('--media-root', type=Path)
    p.add_argument('--bundle', type=Path)
    p.add_argument('--proposal', type=Path)
    p.add_argument('--authorization-ref')
    p.add_argument('--apply', action='store_true', help='Explicitly enable writing the target database')
    args = p.parse_args()
    require(not args.work_dir.resolve().is_relative_to(args.db.resolve().parent), 'Runtime directory is inside live DB')
    _, serializer, runtime = load(args.gramps_root, args.work_dir)
    if args.command in ['inspect', 'verify']:
        with connect(args.db) as c:
            c.execute('BEGIN')
            result = verify(c, serializer, args.media_root)
            result = {'status': 'verified', 'sha256': digest(args.db), 'runtime': runtime, **result}
        # Do not print private paths or object data by default.
        print(encoded({k: v for k, v in result.items() if k not in ['media', 'runtime']}))
    elif args.command == 'stage':
        require(args.bundle and args.proposal, 'stage requires --bundle and --proposal')
        print(encoded(stage(args.db, args.bundle, read_json(args.proposal), serializer, runtime, args.media_root)))
    else:
        require(args.apply and args.bundle, 'apply requires --apply and --bundle')
        print(encoded(apply(args.db, args.bundle, serializer, runtime, args.authorization_ref)))


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        print(encoded({'status': 'failed', 'error': str(exc), 'error_type': type(exc).__name__}), file=sys.stderr)
        sys.exit(1)
