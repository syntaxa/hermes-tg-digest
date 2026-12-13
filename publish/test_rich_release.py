import io
import json
from pathlib import Path
import runpy
import tempfile
from types import SimpleNamespace
import unittest


from PIL import Image
from telethon import errors, functions, types as t

from avatar_registry import AvatarRegistry, sync_sources
from rich_release import publish_release, render_parts


URL = 'https://t.me/fixture'
TEXT = f'📅 Дайджест · 13 декабря\n📡 <b>Источник</b>\n<a href="{URL}/1"><b>A &amp; B</b></a>\nСаммари.'
ROW = dict(channel_id=10, channel_url=URL, channel_title='Источник', photo_id=20, date='2026-12-13', link=f'{URL}/1')
WORKER = runpy.run_path(str(Path(__file__).with_name('rich-avatar-worker.py')))
PAGE = WORKER['render']


class Sender:
    def __init__(self, fail=False):
        self.fail = fail
        self.sends = []

    async def get_input_entity(self, _):
        return t.InputPeerChannel(70, 1)

    async def __call__(self, request):
        assert isinstance(request, functions.messages.SendMessageRequest)
        bytes(request)
        self.sends.append(request)
        if self.fail:
            raise TimeoutError('simulated response lost')
        return t.UpdateShortSentMessage(81, 1, 1, None)


class EmojiServer:
    def __init__(self, lost=False):
        self.photo = 20
        self.lost = lost
        self.packs = {}
        self.uploads = 0

    async def get_me(self):
        return SimpleNamespace(id=1)

    async def get_entity(self, _):
        return t.Channel(10, 'Source', t.ChatPhoto(self.photo, 2), None)

    async def download_profile_photo(self, peer, file):
        buf = io.BytesIO()
        Image.new('RGB', (160, 100), 'blue').save(buf, format='PNG')
        return buf.getvalue()

    async def upload_file(self, raw, file_name):
        with Image.open(io.BytesIO(raw)) as image:
            assert image.size == (100, 100) and image.getpixel((0, 0))[3] == 0
        self.uploads += 1
        return t.InputFile(1, 1, file_name, '')

    async def __call__(self, request):
        bytes(request)
        if isinstance(request, functions.messages.GetStickerSetRequest):
            name = request.stickerset.short_name
            if name not in self.packs:
                raise errors.StickersetInvalidError(request)
            return self.packs[name]
        if isinstance(request, functions.messages.UploadMediaRequest):
            return SimpleNamespace(document=t.InputDocument(1, 2, b''))
        if isinstance(request, functions.stickers.CreateStickerSetRequest):
            name = request.short_name
            entry = SimpleNamespace(id=100 + self.uploads, attributes=[t.DocumentAttributeCustomEmoji(request.stickers[0].emoji, t.InputStickerSetShortName(name))])
            pack = SimpleNamespace(set=SimpleNamespace(creator=True, emojis=True, short_name=name), documents=[entry])
            self.packs[name] = pack
            if self.lost:
                raise TimeoutError('simulated response lost after create')
            return pack
        raise AssertionError(request)


class Tests(unittest.IsolatedAsyncioTestCase):
    async def test_publish_rerun_reuses_id_and_no_avatar_dependency(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            sender = Sender()
            self.assertEqual(await publish_release(sender, SimpleNamespace(id=70), root, TEXT, [ROW]), [81])
            queue = root / 'rich-outbox' / 'edit-70-81.json'
            self.assertEqual(json.loads(queue.read_text())['sources'], [{key: ROW[key] for key in ('channel_id', 'channel_url', 'photo_id')}])
            self.assertNotIn('tg-emoji', sender.sends[0].rich_message.html)
            queue.rename(queue.with_suffix('.done'))
            self.assertEqual(await publish_release(sender, SimpleNamespace(id=70), root, 'Regenerated', [ROW]), [81])
            self.assertEqual(len(sender.sends), 1)
            self.assertFalse(queue.exists())

    async def test_uncertain_send_does_not_send_twice(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            sender = Sender(fail=True)
            with self.assertRaises(TimeoutError):
                await publish_release(sender, SimpleNamespace(id=70), root, TEXT, [ROW])
            with self.assertRaisesRegex(RuntimeError, 'previous send result unknown'):
                await publish_release(sender, SimpleNamespace(id=70), root, TEXT, [ROW])
            with self.assertRaisesRegex(RuntimeError, 'previous release is still incomplete'):
                await publish_release(sender, SimpleNamespace(id=70), root, TEXT, [dict(ROW, link=f'{URL}/2')])
            self.assertEqual(len(sender.sends), 1)
            self.assertEqual(list(root.glob('rich-outbox/edit-*.json')), [])

    async def test_resume_after_accepted_part_and_flood_wait(self):
        class LimitedSender(Sender):
            async def __call__(self, request):
                self.sends.append(request)
                if len(self.sends) == 2:
                    raise errors.FloodWaitError(request, capture=1)
                return t.UpdateShortSentMessage(80 + len(self.sends), 1, 1, None)

        # Both entries are valid alone, but their text exceeds a part together.
        body = 'а' * 17000
        text = f'{TEXT}\n{body}\n<a href="{URL}/2"><b>Второй</b></a>\n{body}'
        rows = [ROW, dict(ROW, link=f'{URL}/2')]
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            sender = LimitedSender()
            with self.assertRaises(errors.FloodWaitError):
                await publish_release(sender, SimpleNamespace(id=70), root, text, rows)
            self.assertTrue((root / 'rich-outbox/edit-70-81.json').exists())
            self.assertEqual(await publish_release(sender, SimpleNamespace(id=70), root, text, rows), [81, 83])
            self.assertEqual(len(sender.sends), 3)
            self.assertEqual(sender.sends[1].random_id, sender.sends[2].random_id)

    def test_limit_repeats_heading_and_missing_link_is_rejected(self):
        other = dict(ROW, link=f'{URL}/2', image='rich-media/two.jpg')
        rows = [dict(ROW, image='rich-media/one.jpg'), other]
        text = TEXT + f'\n<a href="{URL}/2"><b>Второй</b></a>\nОписание.'
        parts = render_parts(text, rows, max_images=1)
        self.assertEqual([p['images'] for p in parts], [['rich-media/one.jpg'], ['rich-media/two.jpg']])
        self.assertTrue(all(f'<h2><a href="{URL}">Источник</a></h2>' in p['html'] for p in parts))
        self.assertNotIn('<hr>', parts[0]['html'])
        self.assertTrue(parts[1]['html'].endswith('<img src="tg://photo?id=p1">\n<hr>'))
        with self.assertRaisesRegex(ValueError, 'every source link'):
            render_parts(TEXT, rows)

    def test_divider_follows_each_completed_channel_and_counts_as_block(self):
        second = 'https://t.me/second'
        rows = [ROW, dict(ROW, link=f'{URL}/2'), dict(ROW, channel_id=11, channel_url=second, link=f'{second}/1')]
        text = TEXT + f'\n<a href="{URL}/2">Второй</a>\nКонец первого.\n<a href="{second}/1">Третий</a>\nКонец второго.'
        [part] = render_parts(text, rows)
        self.assertEqual(part['html'].count('<hr>'), 2)
        self.assertIn(f'<p>Конец первого.</p>\n<hr>\n<h2><a href="{second}">', part['html'])
        self.assertTrue(part['html'].endswith('<p>Конец второго.</p>\n<hr>'))
        split = render_parts(text, rows, max_blocks=8)
        self.assertEqual(len(split), 2)
        self.assertTrue(all(p['html'].endswith('\n<hr>') for p in split))

    async def test_avatar_create_recovery_change_and_no_reupload(self):
        with tempfile.TemporaryDirectory() as temporary:
            registry = AvatarRegistry(Path(temporary) / 'avatars.sqlite3')
            server = EmojiServer(lost=True)
            self.assertIsNone(registry.ready(10, 20))
            self.assertEqual(await sync_sources(server, registry, [ROW]), [(10, 'TimeoutError')])
            self.assertIsNone(registry.ready(10, 20))
            self.assertEqual(await sync_sources(server, registry, [ROW]), [])
            self.assertEqual(registry.ready(10, 20)[0], 101)
            self.assertEqual(registry.ready(10, 21)[0], 101)
            self.assertEqual(await sync_sources(server, registry, [dict(ROW, channel_url='https://t.me/renamed')]), [])
            self.assertEqual(server.uploads, 1)
            server.photo, server.lost = 21, False
            self.assertEqual(await sync_sources(server, registry, [dict(ROW, photo_id=21)]), [])
            self.assertEqual(registry.ready(10, 21)[0], 102)
            self.assertEqual(registry.ready(10, 20)[0], 101)
            self.assertIsNone(registry.ready(10, None))

    async def test_edit_readback_is_idempotent(self):
        header = t.TextUrl(t.TextPlain('Источник'), URL, 0)
        original = t.RichMessage(blocks=[t.PageBlockHeading2(header)], photos=[], documents=[])
        for_start = t.TextCustomEmoji(101, '🔹')
        legacy = t.RichMessage(blocks=[t.PageBlockHeading2(t.TextConcat([header, t.TextPlain(' '), for_start]))], photos=[], documents=[])
        decorated = t.RichMessage(blocks=[t.PageBlockHeading2(t.TextConcat([for_start, t.TextPlain(' '), header]))], photos=[], documents=[])

        class Editor:
            edits = 0

            def __init__(self, initial):
                self.initial = initial

            async def get_messages(self, peer, ids):
                assert ids == 81
                return SimpleNamespace(rich_message=decorated if self.edits else self.initial)

            async def __call__(self, request):
                assert isinstance(request, functions.messages.EditMessageRequest)
                bytes(request)
                assert isinstance(request.rich_message, t.InputRichMessageHTML)
                assert request.rich_message.html == f'<h2><tg-emoji emoji-id="101">🔹</tg-emoji> <a href="{URL}">Источник</a></h2>'
                self.edits += 1

        with tempfile.TemporaryDirectory() as temporary:
            registry = AvatarRegistry(Path(temporary) / 'avatars.sqlite3')
            registry.record(10, 20, 101)
            peer = t.InputPeerChannel(70, 1)
            job = dict(message_id=81, sources=[ROW])
            for initial in (original, legacy):
                client = Editor(initial)
                self.assertEqual(await WORKER['enrich'](client, peer, job, registry), 'edited')
                self.assertEqual(await WORKER['enrich'](client, peer, job, registry), 'unchanged')
                self.assertEqual(client.edits, 1)


if __name__ == '__main__':
    unittest.main()
