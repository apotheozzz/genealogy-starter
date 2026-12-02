"""Exercise the adapter on a private copy plus synthetic people, never the source.

Run on Windows with installed Gramps 6.0.8 and an explicit NEW output directory.
This tests mechanical invariants; behavioral use of the skill is reviewed separately.
"""
import argparse
import copy
import json
from pathlib import Path
import shutil
import sqlite3
import sys

sys.dont_write_bytecode = True
import gramps_guard as g
from decision_journal import append as journal_append


def fail_expected(fn, text=None):
    try:
        fn()
    except (ValueError, sqlite3.DatabaseError, FileExistsError) as exc:
        if text:
            g.require(text in str(exc), 'Wrong failure: ' + str(exc))
        return
    raise AssertionError('Expected a rejected operation')


def run(source_db, root, install):
    source_db, root = Path(source_db).resolve(strict=True), Path(root).resolve()
    g.require(not source_db.is_relative_to(root) and not root.is_relative_to(source_db.parent), 'Unsafe test directory')
    root.mkdir(parents=True, exist_ok=False)
    lib, serializer, runtime = g.load(install, root / 'runtime')
    source_before = g.digest(source_db)
    target = root / 'sandbox/sqlite.db'
    target.parent.mkdir()
    with g.connect(source_db) as src, sqlite3.connect(target) as dst:
        src.backup(dst)
    (target.parent / 'name.txt').write_text('GPC acceptance sandbox', encoding='utf-8')
    (target.parent / 'database.txt').write_text('sqlite', encoding='utf-8')
    with g.connect(target) as c:
        source_result = g.verify(c, serializer)
        source_counts = source_result['counts']
    seq = {t: 900000 for t in g.CLASSES}

    def new(table, key):
        obj = getattr(lib, g.CLASSES[table])()
        obj.set_handle('gpc-test-' + table + '-' + key)
        seq[table] += 1
        if table != 'tag':
            obj.set_gramps_id('TEST_' + table.upper() + str(seq[table]))
        return obj

    def doc(obj):
        return json.loads(serializer.object_to_string(obj))

    def change(obj, reason='Synthetic acceptance fixture'):
        d = doc(obj) if not isinstance(obj, dict) else obj
        return {'table': d['_class'].lower(), 'handle': d['handle'], 'after': d,
                'reason': reason, 'evidence': ['synthetic test document'], 'decision_ids': ['TEST-FACT']}

    def check(obj, path=(), value=None, label='Synthetic semantic invariant'):
        d = doc(obj) if not isinstance(obj, dict) else obj
        if not path and value is None:
            value = d
        return {'label': label, 'table': d['_class'].lower(), 'handle': d['handle'],
                'path': list(path), 'equals': value}

    def proposal(changes, assertions):
        return {'format': 'gramps-person-cards-1', 'baseline_sha256': g.digest(target),
                'authorization_ref': 'synthetic-test-only',
                'decisions': [{'id': 'TEST-FACT', 'status': 'accepted',
                               'authorization_ref': 'synthetic-test-only', 'scope': 'Synthetic fixture'}],
                'changes': changes, 'assertions': assertions}

    def execute(name, changes, assertions):
        bundle = root / ('bundle-' + name)
        plan = proposal(changes, assertions)
        g.stage(target, bundle, plan, serializer, runtime)
        result = g.apply(target, bundle, serializer, runtime, 'synthetic-test-only')
        g.require(result['status'] == 'applied_and_verified', 'Apply was not verified')
        return bundle

    def person(key, first):
        p = new('person', key)
        p.set_gender(lib.Person.UNKNOWN)
        name = p.get_primary_name()
        name.set_first_name(first)
        patronymic = lib.Surname()
        patronymic.set_surname('Проверкович')
        patronymic.set_origintype(lib.NameOriginType.PATRONYMIC)
        patronymic.set_primary(False)
        # Blank actual surname; patronymic remains a separate component.
        surname = lib.Surname()
        surname.set_surname('')
        surname.set_primary(True)
        name.set_surname_list([surname, patronymic])
        return p

    def event(key, typ, citation, place=None, year=0, month=0, day=0, calendar=None):
        e = new('event', key)
        e.set_type(typ)
        if year:
            date = e.get_date_object()
            date.set_calendar(lib.Date.CAL_GREGORIAN if calendar is None else calendar)
            date.set_yr_mon_day(year, month, day)
        e.add_citation(citation.handle)
        if place:
            e.set_place_handle(place.handle)
        return e

    def event_ref(e, role=None, age=None):
        ref = lib.EventRef()
        ref.set_reference_handle(e.handle)
        ref.set_role(lib.EventRoleType.PRIMARY if role is None else role)
        if age:
            attribute = lib.Attribute()
            attribute.set_type(lib.AttributeType.AGE)
            attribute.set_value(age)
            ref.add_attribute(attribute)
        return ref

    def add_child(f, p):
        ref = lib.ChildRef()
        ref.set_reference_handle(p.handle)
        f.add_child_ref(ref)
        p.add_parent_family_handle(f.handle)

    src = new('source', 'document')
    src.set_title('Synthetic original and duplicate act')
    citations = [new('citation', str(n)) for n in range(3)]
    for n, cit in enumerate(citations):
        cit.set_reference_handle(src.handle)
        cit.set_page('Synthetic copy/row ' + str(n))
    town = new('place', 'adults')
    town.set_title('Synthetic parents settlement')
    town.set_type(lib.PlaceType.LOCALITY)
    a, b, father, mother, gp, gp2 = [person(k, n) for k, n in [
        ('child-a', 'РебёнокА'), ('child-b', 'РебёнокБ'), ('father', 'Отец'),
        ('mother', 'Мать'), ('godparent', 'Совпадение'), ('namesake', 'Совпадение')]]
    f1 = new('family', 'unknown-mother')
    f1.set_father_handle(father.handle)
    father.add_family_handle(f1.handle)
    add_child(f1, a)
    add_child(f1, b)
    birth = event('family-birth', lib.EventType.BIRTH, citations[0], year=1901, month=6, day=10)
    birth.get_date_object().set_text_value('1901-06-10, family testimony retained')
    a.set_birth_ref(event_ref(birth))
    census_events = []
    census_refs = []
    for key, typ, description in [('census', lib.EventType.CENSUS, 'Listed, age 15'),
                                  ('education', lib.EventType.EDUCATION, 'Reads; writing unknown'),
                                  ('occupation', lib.EventType.OCCUPATION, 'At father'),
                                  ('religion', lib.EventType.RELIGION, 'Orthodox'),
                                  ('residence', lib.EventType.RESIDENCE, 'Present at census')]:
        e = event(key, typ, citations[0], town, year=1916, month=1, day=1)
        e.set_description(description)
        ref = event_ref(e, age='15')
        census_events.append(e)
        census_refs.append(doc(ref))
        a.add_event_ref(ref)
    caste = lib.Attribute()
    caste.set_type(lib.AttributeType.CASTE)
    caste.set_value('Synthetic estate')
    caste.add_citation(citations[0].handle)
    a.add_attribute(caste)
    seed = [src, *citations, town, a, b, father, mother, gp, gp2, f1, birth, *census_events]
    unknown_mother_before = doc(f1)['mother_handle']
    execute('seed', [change(x) for x in seed], [check(a), check(b), check(f1)])

    primary_before = doc(birth)
    a_before = doc(a)
    alt = event('metric-birth', lib.EventType.BIRTH, citations[1], year=1901, month=9, day=12,
                calendar=lib.Date.CAL_JULIAN)
    alt.set_description('Alternative birth; synthetic metric')
    alt.add_citation(citations[2].handle)
    a.add_event_ref(event_ref(alt))
    f2 = new('family', 'documented-mother')
    f2.set_father_handle(father.handle)
    f2.set_mother_handle(mother.handle)
    father.add_family_handle(f2.handle)
    mother.add_family_handle(f2.handle)
    f1.set_child_ref_list([r for r in f1.get_child_ref_list() if r.ref != a.handle])
    a.set_parent_family_handle_list([])
    add_child(f2, a)
    baptisms = []
    for p, key in [(a, 'a'), (b, 'b')]:
        baptism = event('baptism-' + key, lib.EventType.BAPTISM, citations[1], town)
        baptism.set_description('Registration locality; ritual building unknown')
        p.add_event_ref(event_ref(baptism))
        gp.add_event_ref(event_ref(baptism, lib.EventRoleType.GODPARENT))
        baptisms.append(baptism)
    # Transfer the complete set, rather than duplicating the census events.
    a.set_event_ref_list([r for r in a.get_event_ref_list() if r.ref not in {e.handle for e in census_events}])
    for ref in census_refs:
        b.add_event_ref(serializer.string_to_object(None, g.encoded(ref)))
    a.set_attribute_list([])
    b.add_attribute(caste)
    history = new('note', 'transfer-history')
    history.set('Synthetic census attribution moved from child A to B by explicit test decision.')
    a.add_note(history.handle)
    b.add_note(history.handle)
    preserved = [check(primary_before), check(gp2), check(f1), check(f2), check(a), check(b), check(gp), check(alt)]
    # Setting a changed list preserves the original primary birth index and Date text.
    g.require(doc(a)['birth_ref_index'] == a_before['birth_ref_index'], 'Fixture lost primary birth')
    bundle = execute('scenarios-1-7', [change(x) for x in [a,b,father,mother,gp,f1,f2,alt,*baptisms,history]], preserved)
    final_digest = g.digest(target)
    g.require(g.apply(target,bundle,serializer,runtime,'synthetic-test-only')['status'] == 'already_applied_and_verified',
              'Repeat apply was not idempotent')
    g.require(g.digest(target) == final_digest, 'Idempotent application wrote the database')
    with g.connect(target) as c:
        docs = g.document_rows(g.objects(c))
        g.require(docs['event'][birth.handle] == primary_before, 'Primary Date changed')
        g.require(not docs['event'][alt.handle]['place'], 'Parent settlement leaked into child birth')
        g.require(len(docs['person']) == source_counts['person'] + 6, 'Namesakes were merged or duplicated')
        g.require(len(docs['event'][alt.handle]['citation_list']) == 2, 'Two copies lost their citations')
        g.require([r for r in docs['person'][b.handle]['event_ref_list'] if r['ref'] in {e.handle for e in census_events}]
                  == census_refs, 'Census refs/ages changed during transfer')
        g.require(not any(r['ref'] in {e.handle for e in census_events} for r in docs['person'][a.handle]['event_ref_list']),
                  'Old active census attribution survived')
        g.require(docs['person'][b.handle]['attribute_list'] == [doc(caste)]
                  and not docs['person'][a.handle]['attribute_list'], 'Estate attribute was lost or left active at old person')
        g.require(all(docs['event'][e.handle] == doc(e) for e in census_events), 'Shared census event changed during transfer')
        g.require(docs['family'][f1.handle]['mother_handle'] == unknown_mother_before
                  and [r['ref'] for r in docs['family'][f1.handle]['child_ref_list']] == [b.handle]
                  and [r['ref'] for r in docs['family'][f2.handle]['child_ref_list']] == [a.handle]
                  and docs['family'][f2.handle]['mother_handle'] == mother.handle,
                  'Confirmed maternity leaked to another child')
        refs = docs['person'][gp.handle]['event_ref_list']
        g.require({r['ref'] for r in refs} == {e.handle for e in baptisms} and len(refs) == 2
                  and all(r['role']['value'] == lib.EventRoleType.GODPARENT for r in refs), 'Godparent was not reused')
        g.require(not docs['person'][gp.handle]['family_list'] and not docs['person'][gp2.handle]['event_ref_list'],
                  'Namesake was merged or godparents made spouses')
        g.require(all(not docs['person'][p.handle]['primary_name']['surname_list'][0]['surname'] for p in [gp,gp2]),
                  'Unknown actual surname was filled from patronymic')
        g.require(all(docs['event'][e.handle]['place'] == town.handle for e in baptisms+census_events),
                  'Known places were duplicated or lost')
        g.require(serializer.string_to_object(None,g.encoded(docs['event'][alt.handle])).get_date_object().get_calendar()
                  == lib.Date.CAL_JULIAN, 'Original calendar was lost')
    results = {str(n): 'mechanical invariants passed on isolated SQLite copy' for n in range(1,8)}
    # A separate, explicitly accepted duplicate exercises deletion and cache deltas.
    # The unresolved namesake gp2 remains untouched in the original sandbox.
    original_target = target
    merge_folder = root/'merge-sandbox'
    merge_folder.mkdir()
    target = merge_folder/'sqlite.db'
    shutil.copy2(original_target,target)
    for filename in ['name.txt','database.txt']:
        shutil.copy2(original_target.parent/filename,merge_folder/filename)
    duplicate = person('accepted-duplicate','Дубль')
    duplicate.add_citation(citations[2].handle)
    duplicate.add_event_ref(event_ref(baptisms[0],lib.EventRoleType.GODPARENT))
    merge_note = new('note','accepted-duplicate-history')
    merge_note.set('Synthetic accepted duplicate; preserve this note and all citations.')
    duplicate.add_note(merge_note.handle)
    execute('merge-seed',[change(duplicate),change(merge_note)],[check(duplicate)])
    merged = doc(gp)
    merged['alternate_names'].append(doc(duplicate.get_primary_name()))
    merged['note_list'].append(merge_note.handle)
    merged['citation_list'].append(citations[2].handle)
    deletion = {'table':'person','handle':duplicate.handle,'after':None,
                'reason':'Explicit synthetic identity acceptance; links preserved',
                'evidence':['synthetic test decision'],'decision_ids':['TEST-FACT']}
    execute('accepted-merge',[change(merged),deletion],
            [check(merged), {'label':'Accepted duplicate removed','table':'person',
                             'handle':duplicate.handle,'path':[],'equals':None}, check(gp2)])
    with g.connect(target) as c:
        data = g.document_rows(g.objects(c))
        g.require(data['person'][gp.handle]['event_ref_list']==doc(gp)['event_ref_list']
                  and merge_note.handle in data['person'][gp.handle]['note_list']
                  and citations[2].handle in data['person'][gp.handle]['citation_list']
                  and duplicate.handle not in data['person'], 'Accepted merge lost data or duplicated roles')
    target = original_target
    results['4'] += '; explicitly accepted merge separately preserves names, citations, notes and roles'
    # Additional failure and journal scenarios follow below.
    results.update(safety_checks(target, root, proposal, serializer, runtime, a, change, check))
    results.update(journal_checks(root))
    g.require(g.digest(source_db) == source_before, 'Read-only input source changed')
    report = {'status': 'passed', 'scenarios': results, 'source_unchanged': True,
              'model_version': runtime['model_version'], 'source_counts': source_counts,
              'ui_tested': False, 'gtk_dbapi_tested': False,
              'behavioral_review_required': 'Questions, decisions and applying prior scope need a separate forward test'}
    g.write_json(root / 'acceptance-results.json', report)
    return report


def safety_checks(target, root, proposal, serializer, runtime, person, change, check):
    changed = json.loads(serializer.object_to_string(person))
    changed['private'] = not changed['private']
    base_plan = proposal([change(changed)], [check(changed)])
    outcomes = []

    def sandbox(key, plan=None):
        folder = root / ('safety-' + key)
        folder.mkdir()
        db = folder / 'sqlite.db'
        shutil.copy2(target, db)
        for name in ['name.txt','database.txt']:
            shutil.copy2(target.parent / name, folder / name)
        bundle = root / ('safety-bundle-' + key)
        plan = copy.deepcopy(base_plan if plan is None else plan)
        plan['baseline_sha256'] = g.digest(db)
        g.stage(db,bundle,plan,serializer,runtime)
        return db,bundle,g.digest(db)

    db,bundle,before = sandbox('lock')
    lock = db.parent / 'lock'
    lock.write_text('own synthetic lock',encoding='utf-8')
    fail_expected(lambda:g.apply(db,bundle,serializer,runtime,'synthetic-test-only'),'lock')
    g.require(lock.read_text(encoding='utf-8') == 'own synthetic lock' and g.digest(db) == before,'Lock was removed or target written')
    lock.unlink()
    outcomes.append('locked_database_refused_without_removing_lock')
    for suffix in ['-wal','-shm','-journal']:
        p = Path(str(db)+suffix)
        p.write_bytes(b'synthetic-sidecar')
        fail_expected(lambda:g.apply(db,bundle,serializer,runtime,'synthetic-test-only'),'sidecar')
        g.require(p.exists() and g.digest(db)==before,'Sidecar was removed or target written')
        p.unlink()
    outcomes.append('all_active_sqlite_sidecars_refused')

    db,bundle,before = sandbox('changed-source')
    with g.connect(db,True) as c:
        c.execute("INSERT INTO name_group VALUES ('synthetic-user-edit','preserve')")
        c.commit()
    changed_hash = g.digest(db)
    fail_expected(lambda:g.apply(db,bundle,serializer,runtime,'synthetic-test-only'),'changed after preparation')
    g.require(g.digest(db)==changed_hash,'User edit was overwritten')
    outcomes.append('changed_source_preserved')

    pending = copy.deepcopy(base_plan)
    pending['decisions'][0]['status'] = 'open'
    db,bundle,before = sandbox('pending',pending)
    fail_expected(lambda:g.apply(db,bundle,serializer,runtime,'synthetic-test-only'),'Unresolved')
    g.require(g.digest(db)==before,'Pending fact was written')
    conditional = copy.deepcopy(base_plan)
    conditional['decisions'][0].update(condition='Complete specified verification',condition_satisfied=False)
    db,bundle,before = sandbox('condition',conditional)
    fail_expected(lambda:g.apply(db,bundle,serializer,runtime,'synthetic-test-only'),'Conditional')
    g.require(g.digest(db)==before,'Unfulfilled condition was written')
    outcomes.append('open_facts_and_unfulfilled_conditions_refused')

    db,bundle,before = sandbox('tampering')
    fail_expected(lambda:g.apply(db,bundle,serializer,runtime,'different-permission'),'Authorization')
    plan = g.read_json(bundle / 'plan.json')
    plan['changes'][0]['reason'] = 'Tampered after verification'
    g.write_json(bundle / 'plan.json',plan)
    fail_expected(lambda:g.apply(db,bundle,serializer,runtime,'synthetic-test-only'),'proof mismatch')
    g.require(g.digest(db)==before,'Unverified plan was written')
    outcomes.append('authorization_mismatch_and_changed_plan_refused')

    db,bundle,before = sandbox('rollback')
    original = g.assert_invariants
    def reject_check(c, checks):
        raise g.GuardError('Synthetic in-transaction verification failure')
    g.assert_invariants = reject_check
    try:
        fail_expected(lambda:g.apply(db,bundle,serializer,runtime,'synthetic-test-only'),'in-transaction')
    finally:
        g.assert_invariants = original
    g.require(g.digest(db)==before and not (bundle/'after.json').exists(),'Failed transaction was reported or committed')
    outcomes.append('failed_precommit_verification_rolled_back')

    # Inject an implementation regression on the COPY to test auxiliary tables.
    db,bundle,before = sandbox('auxiliary-baseline')
    original_writer = g.apply_records
    for key,sql in [('metadata',"UPDATE metadata SET json_data='{}' WHERE setting='researcher'"),
                    ('name-group',"INSERT INTO name_group VALUES ('unplanned','unplanned')")]:
        bad_bundle = root/('safety-unplanned-'+key)
        injected_plan = copy.deepcopy(base_plan)
        injected_plan['baseline_sha256']=g.digest(db)
        def inject(c, changes, codec):
            result = original_writer(c,changes,codec)
            c.execute(sql)
            return result
        g.apply_records = inject
        try:
            fail_expected(lambda:g.stage(db,bad_bundle,injected_plan,serializer,runtime),'Unplanned')
        finally:
            g.apply_records = original_writer
        g.require(g.digest(db)==before and not (bad_bundle/'staged-verified.json').exists(),
                  'Unplanned auxiliary mutation gained success proof')
    outcomes.append('unplanned_metadata_and_name_group_changes_refused')

    invalid = copy.deepcopy(base_plan)
    invalid['changes'][0]['after']['note_list'].append('nonexistent-test-handle')
    folder = root/'safety-invalid-reference'
    folder.mkdir()
    db=folder/'sqlite.db'
    shutil.copy2(target,db)
    for name in ['name.txt','database.txt']:
        shutil.copy2(target.parent/name,folder/name)
    invalid['baseline_sha256']=g.digest(db)
    bundle=root/'safety-invalid-reference-bundle'
    before=g.digest(db)
    fail_expected(lambda:g.stage(db,bundle,invalid,serializer,runtime),'Dangling')
    g.require(g.digest(db)==before and not (bundle/'staged-verified.json').exists(),'Bad copy gained success proof')
    outcomes.append('invalid_reference_blocks_stage_and_success_report')
    with g.connect(db,True) as c:
        c.execute('ALTER TABLE note ADD COLUMN unexpected TEXT')
        c.commit()
    with g.connect(db) as c:
        fail_expected(lambda:g.verify(c,serializer),'Unsupported columns')
    outcomes.append('unverified_schema_refused')
    return {'8': outcomes, '9': 'Open decision refuses apply; semantic question handling reviewed separately'}


def journal_checks(root):
    journal=root/'project-decisions.jsonl'
    case={'record_id':'TEST-001-r1','case_id':'TEST-001','recorded_at':'2026-11-26T12:00:00+03:00',
          'supersedes':None,'person_ids':['TEST-child-a'],'object_refs':[],
          'fact':'Which birth remains primary','sources':[{'reference':'synthetic family and metric'}],
          'ambiguity':'Dates disagree','options':[{'id':'A','meaning':'Preserve primary; add alternative'}],
          'question':'Preserve primary and add metric alternative?', 'answer':None,
          'scope':{'includes':['child A birth'],'excludes':['other children and parents'],'conditions':[]},
          'action':{'status':'waiting','description':'Dependent update waiting','report':None},
          'open_questions':['Primary birth','Unrelated surname reading'],'skill_proposals':[]}
    journal_append(journal,case)
    fail_expected(lambda:journal_append(journal,case),'Duplicate')
    g.require(not journal.with_suffix('.jsonl.write-lock').exists(),'Journal lock leaked after rejection')
    answered=copy.deepcopy(case)
    answered.update(record_id='TEST-001-r2',supersedes='TEST-001-r1',
                    answer={'text':'Keep primary for child A, add alternative','reference':'synthetic message'},
                    open_questions=['Unrelated surname reading'])
    answered['action']={'status':'prepared','description':'Accepted date plan prepared','report':None}
    answered['skill_proposals']=[{'id':'TEST-RULE','wording':'Preserve all native Date fields when adding an alternative',
                                 'section':'Dates','rationale':'Avoid losing original Date.text',
                                 'limits':['Only unrelated primary-date updates'],'status':'proposed','implementation_ref':None}]
    journal_append(journal,answered)
    rows=[json.loads(x) for x in journal.read_text(encoding='utf-8').splitlines()]
    g.require(len(rows)==2 and rows[0]['answer'] is None and rows[1]['scope']==case['scope']
              and rows[1]['open_questions']==['Unrelated surname reading']
              and rows[1]['skill_proposals'][0]['status']=='proposed','Journal lost history or scope')
    bad=copy.deepcopy(answered)
    bad.update(record_id='TEST-001-r3',supersedes='TEST-001-r1')
    fail_expected(lambda:journal_append(journal,bad),'latest case revision')
    bad['supersedes']='TEST-001-r2'
    bad['skill_proposals'][0]['status']='implemented'
    fail_expected(lambda:journal_append(journal,bad),'update reference')
    return {'10':'Journal retains sources, options, question, answer, scope, open question and pending rule; rejects invalid revisions'}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--source-db', type=Path, required=True)
    p.add_argument('--gramps-root', type=Path, required=True)
    p.add_argument('--out', type=Path, required=True)
    args = p.parse_args()
    print(g.encoded(run(args.source_db,args.out,args.gramps_root)))


if __name__ == '__main__':
    main()
