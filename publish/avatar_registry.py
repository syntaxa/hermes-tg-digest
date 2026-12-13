"""Versioned cache of verified Telegram custom emoji, keyed by source peer ID."""
import hashlib
import io
import sqlite3
from contextlib import closing

from PIL import Image, ImageDraw, ImageOps
from telethon import errors, functions, types, utils

ALT = '🔹'


class AvatarRegistry:
    def __init__(self, path):
        self.path = path
        with closing(sqlite3.connect(path)) as db:
            with db:
                db.execute('CREATE TABLE IF NOT EXISTS avatars (channel INTEGER, photo INTEGER, emoji INTEGER, PRIMARY KEY(channel,photo))')
                db.execute('CREATE TABLE IF NOT EXISTS current_avatar (channel INTEGER PRIMARY KEY, photo INTEGER)')

    def ready(self, channel_id, photo_id):
        if photo_id is None:
            return None
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute('SELECT emoji FROM avatars WHERE channel=? AND photo=?', (channel_id, photo_id)).fetchone()
            if row is None:
                row = db.execute('SELECT emoji FROM current_avatar JOIN avatars USING(channel,photo) WHERE channel=?', (channel_id,)).fetchone()
        return (row[0], ALT) if row else None

    def exact(self, channel_id, photo_id):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute('SELECT emoji FROM avatars WHERE channel=? AND photo=?', (channel_id, photo_id)).fetchone()
        return row[0] if row else None

    def record(self, channel, photo, emoji=None):
        with closing(sqlite3.connect(self.path)) as db, db:
            if emoji is not None:
                db.execute('INSERT OR REPLACE INTO avatars VALUES (?,?,?)', (channel, photo, emoji))
            db.execute('INSERT OR REPLACE INTO current_avatar VALUES (?,?)', (channel, photo))


def avatar_png(raw):
    with Image.open(io.BytesIO(raw)) as im:
        icon = ImageOps.fit(im.convert('RGBA'), (100, 100))
    mask = Image.new('L', icon.size)
    ImageDraw.Draw(mask).ellipse((0, 0, 99, 99), fill=255)
    icon.putalpha(mask)
    result = io.BytesIO()
    icon.save(result, format='PNG')
    return result.getvalue()


async def sync_sources(client, registry, sources):
    failures = []
    owner = await client.get_me()
    for source in sources:
        cid, photo = source['channel_id'], source['photo_id']
        try:
            # Resolve by stable peer ID first; URLs are only a discovery fallback.
            try:
                peer = await client.get_entity(types.PeerChannel(cid))
            except ValueError:
                peer = await client.get_entity(source['channel_url'])
            if not isinstance(peer, types.Channel) or peer.id != cid or getattr(peer.photo, 'photo_id', None) != photo:
                raise ValueError('source snapshot no longer matches Telegram')
            if photo is None or registry.exact(cid, photo):
                registry.record(cid, photo)
                continue
            digest = hashlib.sha256(f'{owner.id}:{cid}:{photo}'.encode()).hexdigest()[:32]
            name = 'digest_avatar_' + digest
            key = types.InputStickerSetShortName(name)
            try:
                pack = await client(functions.messages.GetStickerSetRequest(key, 0))
            except errors.StickersetInvalidError:
                raw = await client.download_profile_photo(peer, file=bytes)
                if not raw:
                    raise ValueError('profile image unavailable')
                current = await client.get_entity(peer)
                if getattr(current.photo, 'photo_id', None) != photo:
                    raise ValueError('profile image changed during download')
                uploaded = await client.upload_file(avatar_png(raw), file_name='avatar.png')
                attrs = [types.DocumentAttributeFilename('avatar.png'), types.DocumentAttributeImageSize(100, 100)]
                media = await client(functions.messages.UploadMediaRequest(types.InputPeerSelf(), types.InputMediaUploadedDocument(uploaded, 'image/png', attrs, force_file=True)))
                item = types.InputStickerSetItem(utils.get_input_document(media.document), ALT)
                # Creation returns the authoritative pack; a lookup immediately
                # afterward can still return Telegram's cached negative result.
                pack = await client(functions.stickers.CreateStickerSetRequest(types.InputUserSelf(), 'Digest avatar', name, [item], emojis=True))
            if not (pack.set.creator and pack.set.emojis and pack.set.short_name == name and len(pack.documents) == 1):
                raise ValueError('unexpected emoji pack')
            doc = pack.documents[0]
            if not any(isinstance(a, types.DocumentAttributeCustomEmoji) and a.alt == ALT for a in doc.attributes):
                raise ValueError('custom emoji not verified')
            registry.record(cid, photo, doc.id)
        except errors.FloodWaitError as exc:
            failures.append((cid, type(exc).__name__))
            break
        except Exception as exc:
            failures.append((cid, type(exc).__name__))
    return failures
