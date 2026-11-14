"""Read installed image-cache code; probe it with fake HTTP and temporary storage.

Run from the bot repo: .venv/bin/python docs/investigations/probe_image_cache.py
No bot startup, network calls, or writes to production configuration/cache.
"""

import ast
import asyncio
from collections import defaultdict, deque
from importlib import import_module
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from time import perf_counter
from types import ModuleType, SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = ROOT / '.venv/lib/python3.12/site-packages/nonebot_plugin_moellmchats'


class FakeResponse:
    status = 200
    content_type = 'image/png'

    def __init__(self, gate=None):
        self.gate = gate

    async def __aenter__(self):
        if self.gate is not None:
            await self.gate.wait()
        return self

    async def __aexit__(self, *args):
        return False

    async def read(self):
        return b'\x89PNG\r\n\x1a\nprobe-image'


class FakeSession:
    def __init__(self, gate=None, **kwargs):
        self.urls = []
        self.gate = gate

    def get(self, url, **kwargs):
        self.urls.append(url)
        return FakeResponse(self.gate)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


def extract_functions(names, namespace):
    tree = ast.parse((PACKAGE / '__init__.py').read_text())
    nodes = [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in names]
    assert {n.name for n in nodes} == set(names)
    for node in nodes:
        node.decorator_list = []
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(PACKAGE / '__init__.py'), 'exec'), namespace)


def load_cache(temp_root):
    # Avoid importing plugin __init__, which starts the full bot plugin graph.
    package = ModuleType('nonebot_plugin_moellmchats')
    package.__path__ = [str(PACKAGE)]
    sys.modules[package.__name__] = package
    store = ModuleType('nonebot_plugin_localstore')
    store.get_plugin_data_dir = lambda: temp_root
    store.get_plugin_data_file = lambda name: temp_root / name
    sys.modules[store.__name__] = store
    config = ModuleType('nonebot_plugin_moellmchats.Config')
    config.config_parser = SimpleNamespace(get_config=lambda key: None)
    sys.modules[config.__name__] = config
    return import_module('nonebot_plugin_moellmchats.ImageCache')


async def main(temp_root):
    module = load_cache(temp_root)
    from nonebot.adapters.onebot.v11 import Message, MessageSegment
    utils = import_module('nonebot_plugin_moellmchats.utils')

    def new_cache(label):
        cache = module.ImageCache.__new__(module.ImageCache)
        cache.cache_dir = temp_root / label
        cache.cache_dir.mkdir()
        cache.index_file = cache.cache_dir / 'index.json'
        cache.index = {'records': {}, 'groups': {}, 'source_urls': {}}
        cache.save_count = 0
        original_save = cache._save

        def counted_save():
            cache.save_count += 1
            original_save()

        cache._save = counted_save
        return cache

    async def put(cache, session, url, user=1, group=2):
        return await cache.cache_images(session, group_id=group, user_id=user, images=[{'source_url': url}])

    # Real formatting and extracted real context-handler bodies, no matcher rules
    # or external group-member API. The rule's membership behavior is source-audited.
    cache = new_cache('ordinary-context')
    session = FakeSession()
    class GroupEvent(SimpleNamespace):
        def get_message(self):
            return Message([MessageSegment('image', {'url': 'https://example.invalid/image.png', 'file': 'same.png'})])

    contexts = defaultdict(lambda: deque(maxlen=30))
    ns = {
        'GroupMessageEvent': GroupEvent, 'MessageEvent': object, 'Bot': object,
        'format_message': utils.format_message, 'image_cache': cache,
        'aiohttp': SimpleNamespace(ClientSession=lambda **kwargs: session, ClientTimeout=lambda **kwargs: None),
        'llm': SimpleNamespace(context_dict=contexts),
    }
    extract_functions({'_session_key', 'cache_message_images', 'context_dict_func'}, ns)
    event = GroupEvent(group_id=2, user_id=1, reply=None, sender=SimpleNamespace(card='', nickname='probe'))
    await ns['context_dict_func'](SimpleNamespace(), event)
    assert len(session.urls) == 1 and len(contexts['group:2']) == 1
    print('REPRODUCED: ordinary image-only message, no @, triggers HTTP download and context append')

    cache = new_cache('same-url')
    session = FakeSession()
    await put(cache, session, 'https://example.invalid/a?token=1')
    await put(cache, session, 'https://example.invalid/a?token=1')
    assert len(session.urls) == 1 and cache.save_count == 2
    print('REPRODUCED: same URL twice => 1 download, 2 full index saves (cache hit still writes)')

    cache = new_cache('different-urls')
    session = FakeSession()
    for n in range(40):
        await put(cache, session, f'https://example.invalid/a?token={n}')
    assert len(session.urls) == 40 and len(cache.index['records']) == 1 and len(cache.index['source_urls']) == 40
    print('REPRODUCED: identical image bytes at 40 URLs => 40 downloads, 1 file record, 40 URL aliases')
    record_id = next(iter(cache.index['records']))
    cache._delete_record(record_id)
    dangling = sum(r not in cache.index['records'] for r in cache.index['source_urls'].values())
    assert dangling == 39
    print('REPRODUCED: deleting that record leaves 39 dangling URL aliases')

    cache = new_cache('concurrent')
    gate = asyncio.Event()
    session = FakeSession(gate)
    tasks = [asyncio.create_task(put(cache, session, 'https://example.invalid/same')) for _ in range(20)]
    try:
        # Wait until every actual cache call has started fake HTTP, without wall-clock sleeps.
        for _ in range(100):
            await asyncio.sleep(0)
            if len(session.urls) == 20:
                break
        assert len(session.urls) == 20 and len(cache.index['records']) == 0
    finally:
        gate.set()
        await asyncio.gather(*tasks)
    assert cache.save_count == 20
    print('REPRODUCED: 20 concurrent identical URLs => 20 simultaneous downloads, 20 full index saves')

    cache = new_cache('stale-expiry')
    session = FakeSession()
    records = await put(cache, session, 'https://example.invalid/expire')
    record = records[0]
    record['created_at'] = 0
    result = await put(cache, session, 'https://example.invalid/expire')
    assert len(session.urls) == 1 and len(result) == 1 and not Path(result[0]['file_path']).exists()
    print('REPRODUCED: expired URL cache hit returns a record whose file is deleted during trimming')

    cache = new_cache('shared-groups')
    session = FakeSession()
    await put(cache, session, 'https://example.invalid/shared', group=2)
    await put(cache, session, 'https://example.invalid/shared', group=3)
    record_id = next(iter(cache.index['records']))
    cache.index['records'][record_id]['created_at'] = 0
    cache._trim_group_records('2:1')
    assert record_id in cache.index['groups']['3:1'] and record_id not in cache.index['records']
    print('REPRODUCED: trimming one group deletes a shared image record and leaves another group dangling')

    # Three writes of a read-only production snapshot to temporary storage.
    snapshot = module.json.loads((ROOT / 'data/nonebot_plugin_moellmchats/image_cache_index.json').read_text())
    cache = new_cache('snapshot-benchmark')
    cache.index = snapshot
    durations = []
    for _ in range(3):
        start = perf_counter()
        cache._save()
        durations.append(round((perf_counter() - start) * 1000, 1))
    print(f'MEASURED: current index {cache.index_file.stat().st_size} bytes; synchronous save ms: {durations}')
    records = snapshot['records']
    aliases = snapshot['source_urls']
    groups = snapshot['groups']
    print(f'MEASURED: {sum(value not in records for value in aliases.values())}/{len(aliases)} URL aliases are dangling')
    cache.index = {
        'records': records,
        'source_urls': {url: rid for url, rid in aliases.items() if rid in records},
        'groups': {group: kept for group, ids in groups.items() if (kept := [rid for rid in ids if rid in records])},
    }
    durations = []
    for _ in range(3):
        start = perf_counter()
        cache._save()
        durations.append(round((perf_counter() - start) * 1000, 1))
    print(f'MEASURED: temporary pruned copy {cache.index_file.stat().st_size} bytes; synchronous save ms: {durations}')
    print('All probes completed; production cache and configuration were read only.')


if __name__ == '__main__':
    with TemporaryDirectory(prefix='ttd-image-cache-probe-') as directory:
        asyncio.run(main(Path(directory)))
