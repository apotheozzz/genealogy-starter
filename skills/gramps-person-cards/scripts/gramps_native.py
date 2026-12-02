"""Load installed Gramps models in an isolated, explicitly limited headless runtime."""
import gettext
import hashlib
import json
import os
from pathlib import Path
import sys
import types


def digest(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


def load(root, home):
    """Return native lib, serializer and a fingerprint; never launch GTK/a database."""
    root, home = Path(root).resolve(strict=True), Path(home).resolve()
    sys.dont_write_bytecode = True
    version_file = root / 'gramps/version.py'
    if not version_file.is_file():
        raise ValueError('Not an installed Gramps source root')
    if 'gramps' in sys.modules:
        loaded = Path(sys.modules['gramps'].__file__).resolve()
        if not loaded.is_relative_to(root):
            raise ValueError('Another Gramps installation is already imported')
    home.mkdir(parents=True, exist_ok=True)
    # Only directory lookups are stubbed. This does not exercise GTK or DBAPI.
    gi, repository = types.ModuleType('gi'), types.ModuleType('gi.repository')
    repository.GLib = types.SimpleNamespace(
        get_user_data_dir=lambda: str(home),
        get_user_config_dir=lambda: str(home),
        get_user_cache_dir=lambda: str(home),
        get_user_special_dir=lambda key: str(home),
        UserDirectory=types.SimpleNamespace(DIRECTORY_PICTURES=0))
    gi.repository = repository
    sys.modules.update({'gi': gi, 'gi.repository': repository})
    os.environ['GRAMPS_RESOURCES'] = str(root / 'share')
    sys.path.insert(0, str(root))
    gettext.install('gramps')
    try:
        import orjson  # noqa: F401
        codec = 'orjson'
    except ImportError:
        stub = types.ModuleType('orjson')
        stub.loads = json.loads
        stub.dumps = lambda obj, **kw: json.dumps(obj, ensure_ascii=False, **kw).encode('utf-8')
        sys.modules['orjson'] = stub
        codec = 'stdlib json shim'
    from gramps.version import VERSION, VERSION_TUPLE
    if tuple(VERSION_TUPLE) != (6, 0, 8):
        raise ValueError(f'Unsupported model version: {VERSION}')
    from gramps.gen import lib
    from gramps.gen.lib.serialize import JSONSerializer
    files = ['gramps/version.py', 'gramps/gen/lib/serialize.py',
             'gramps/gen/lib/json_utils.py', 'gramps/gen/lib/genderstats.py',
             'gramps/gen/db/generic.py', 'gramps/plugins/db/dbapi/dbapi.py']
    # Fingerprint every model, including nested Date, Name and reference objects.
    files += [p.relative_to(root).as_posix() for p in sorted((root / 'gramps/gen/lib').glob('*.py'))]
    fingerprint = {name: digest(root / name) for name in sorted(set(files))}
    runtime = {'version': VERSION, 'model_version': list(VERSION_TUPLE),
               'root': str(root), 'source_sha256': fingerprint,
               'json_codec': codec, 'glib_directory_stubs': True,
               'gtk_tested': False, 'dbapi_tested': False}
    return lib, JSONSerializer, runtime
