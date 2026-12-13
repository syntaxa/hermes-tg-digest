"""Collect Rich Message text and the first original image of a Telegram post."""
import json
import os
from pathlib import Path
import tempfile

from telethon import types


def source_snapshot(entity):
    if not isinstance(entity, types.Channel):
        raise ValueError('Rich Message source must be a Telegram channel')
    return dict(channel_id=entity.id,
                channel_url=f'https://t.me/{entity.username}' if entity.username else f'https://t.me/c/{entity.id}',
                photo_id=getattr(entity.photo, 'photo_id', None))


def write_snapshot(path, value):
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as out:
        temporary = Path(out.name)
        try:
            json.dump(value, out, ensure_ascii=False, indent=2)
            out.flush()
            os.fsync(out.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def _text(node):
    if isinstance(node, str):
        return node
    if isinstance(node, list):
        return '\n'.join(filter(None, map(_text, node)))
    if isinstance(node, types.TextConcat):
        return ''.join(map(_text, node.texts))
    for key in ('blocks', 'items', 'text', 'caption'):
        if hasattr(node, key):
            value = _text(getattr(node, key))
            if value:
                return value
    return ''


def _first_photo(node):
    if isinstance(node, list):
        return next((value for item in node if (value := _first_photo(item)) is not None), None)
    if isinstance(node, types.PageBlockPhoto):
        return node.photo_id
    for key in ('blocks', 'items'):
        if hasattr(node, key) and (value := _first_photo(getattr(node, key))) is not None:
            return value
    return None


async def collect_rich(client, entity, since, base, day):
    source = source_snapshot(entity)
    grouped = {}
    async for msg in client.iter_messages(entity, offset_date=since, reverse=True):
        if not isinstance(msg, types.Message) or msg.date is None:
            continue
        rich = msg.rich_message
        if rich and rich.part:
            from telethon import functions
            reply = await client(functions.messages.GetRichMessageRequest(await client.get_input_entity(entity), msg.id))
            rich = next(item.rich_message for item in reply.messages if item.id == msg.id)
        text = msg.text or (_text(rich.blocks) if rich else '')
        image = msg.photo if isinstance(msg.media, types.MessageMediaPhoto) else None
        if isinstance(msg.media, types.MessageMediaDocument) and msg.document and msg.document.mime_type in ('image/png', 'image/jpeg', 'image/webp') and not msg.sticker:
            image = msg.document
        if rich and not image:
            wanted = _first_photo(rich.blocks)
            image = next((p for p in rich.photos if p.id == wanted), None)
        key = (True, msg.grouped_id) if msg.grouped_id else (False, msg.id)
        row, first = grouped.get(key, (None, None))
        if row is None:
            row = {**source, 'id': msg.id, 'date': msg.date.isoformat(),
                   'channel_title': entity.title, 'text': '',
                   'link': f"{source['channel_url']}/{msg.id}", 'has_media': False}
        if text:
            row['text'] = (f"{row['text']}\n\n{text}".strip())[:65536]
        row['has_media'] |= bool(msg.media or rich)
        grouped[key] = row, first or ((msg.id, image) if image else None)
    result = []
    for row, first in grouped.values():
        if not row['text'].strip() and first is None:
            continue
        if first:
            mid, image = first
            folder = base / 'rich-media' / day
            folder.mkdir(parents=True, exist_ok=True)
            path = await client.download_media(image, file=str(folder / f'{entity.id}-{mid}'))
            if not path:
                raise IOError(f'original image unavailable for {entity.id}/{mid}')
            row['image'] = str(Path(path).relative_to(base))
        if not row['text'].strip():
            row['text'] = 'Публикация с иллюстрацией без текстового описания.'
        result.append(row)
    return result
