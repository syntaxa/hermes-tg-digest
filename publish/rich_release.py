"""Render and send an opt-in Rich Message release; queue edits only for accepted IDs."""
import fcntl
import hashlib
from html import escape
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import secrets
import tempfile
from typing import Any

from telethon import errors, functions, types, utils


def atomic_json(path, data):
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=f'.{path.name}.')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(data, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        Path(temporary).unlink(missing_ok=True)


class Line(HTMLParser):
    def __init__(self, value):
        super().__init__(convert_charrefs=True)
        self.text = []
        self.links = []
        self.feed(value)
        self.close()

    def handle_starttag(self, tag, attrs):
        if tag == 'a':
            self.links.append(dict(attrs).get('href'))

    def handle_data(self, data):
        self.text.append(data)


def render_parts(text, rows, *, max_text=32768, max_images=50, max_blocks=500):
    by_link = {row['link']: row for row in rows}
    if not rows or len(by_link) != len(rows):
        raise ValueError('missing or duplicate source records')
    entries = []
    date = ''
    for raw in text.splitlines():
        line = Line(raw)
        plain = ''.join(line.text).strip()
        if not plain:
            continue
        if plain.startswith('📅') and not entries:
            date = plain.removeprefix('📅').strip()
            date = re.sub(r'^Дайджест\s*[·:–—-]?\s*', '', date)
        elif plain.startswith('📡') and not line.links:
            continue
        elif len(line.links) == 1 and line.links[0] in by_link and re.match(r'^\s*<a\b', raw):
            entries.append((by_link[line.links[0]], plain, []))
        elif entries:
            entries[-1][2].append(plain)
    links = [row['link'] for row, _, _ in entries]
    if len(links) != len(by_link) or set(links) != by_link.keys():
        raise ValueError('generated digest must include every source link exactly once')
    date = date or max(row['date'][:10] for row in rows)
    header = ['<h1>Дайджест каналов</h1>', f'<p>{escape(date)}</p>']
    parts = []
    blocks, images, sources = header.copy(), [], []
    for index, (row, title, summary) in enumerate(entries):
        cid, url = row['channel_id'], row['channel_url']
        if type(cid) is not int or cid <= 0 or not re.fullmatch(r'https://t\.me/(?:[A-Za-z0-9_]+|c/[0-9]+)', url) or not re.fullmatch(re.escape(url) + r'/[0-9]+', row['link']):
            raise ValueError('invalid channel source')
        source = dict(channel_id=cid, channel_url=url, photo_id=row['photo_id'])
        if not summary:
            raise ValueError(f'missing summary for {row["link"]}')
        image = row.get('image')
        # A channel can span several messages; close it only after its last post.
        closes_channel = index + 1 == len(entries) or entries[index + 1][0]['channel_id'] != cid
        for attempt in range(2):
            group = not sources or sources[-1] != source
            addon = []
            if group:
                addon.append(f'<h2><a href="{escape(url)}">{escape(row["channel_title"])}</a></h2>')
            addon.extend((f'<h3><a href="{escape(row["link"])}">{escape(title)}</a></h3>', f'<p>{escape(" ".join(summary))}</p>'))
            if image:
                addon.append(f'<img src="tg://photo?id=p{len(images) + 1}">')
            if closes_channel:
                addon.append('<hr>')
            combined = '\n'.join(blocks + addon)
            if (len(combined.encode('utf-16-le')) // 2 <= max_text and len(blocks) + len(addon) <= max_blocks and len(images) + bool(image) <= max_images):
                if group and source in sources:
                    raise ValueError('generated digest contains non-contiguous channel sections')
                blocks.extend(addon)
                if group:
                    sources.append(source)
                if image:
                    images.append(image)
                break
            if not sources or attempt:
                raise ValueError(f'entry exceeds Rich Message limits: {row["link"]}')
            parts.append(dict(html='\n'.join(blocks), images=images, sources=sources))
            blocks, images, sources = header.copy(), [], []
    parts.append(dict(html='\n'.join(blocks), images=images, sources=sources))
    return parts


def accepted_id(result, random_id, target):
    if isinstance(result, types.UpdateShortSentMessage):
        if result.id <= 0:
            raise RuntimeError('invalid Telegram message ID')
        return result.id
    updates = getattr(result, 'updates', ())
    ids = {u.id for u in updates if isinstance(u, types.UpdateMessageID) and u.random_id == random_id}
    if not ids:
        ids = {u.message.id for u in updates if isinstance(u, types.UpdateNewChannelMessage) and u.message.peer_id == types.PeerChannel(target)}
    if len(ids) != 1 or min(ids) <= 0:
        raise RuntimeError('Telegram response has no unambiguous message ID; inspect outbox before retrying')
    return ids.pop()


async def publish_release(client, entity, base, text, rows):
    folder = base / 'rich-outbox'
    folder.mkdir(parents=True, exist_ok=True)
    keys = sorted((row['channel_id'], int(row['link'].rsplit('/', 1)[-1])) for row in rows)
    key = hashlib.sha256(json.dumps([entity.id, keys]).encode()).hexdigest()
    path = folder / f'release-{key}.json'
    with (folder / 'publisher.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        journal: dict[str, Any]
        if path.exists():
            journal = json.loads(path.read_text())
            parts = journal['plan']
        else:
            for existing in folder.glob('release-*.json'):
                previous = json.loads(existing.read_text())
                if previous.get('target_id') == entity.id and not previous.get('complete') and any(part.get('sending') or part['message_id'] for part in previous['parts']):
                    raise RuntimeError(f'previous release is still incomplete: {existing.name}')
            parts = render_parts(text, rows)
            journal = dict(target_id=entity.id, plan=parts, parts=[dict(random_id=secrets.randbits(63) or 1, message_id=None) for _ in parts])
            atomic_json(path, journal)
        media_root = (base / 'rich-media').resolve()
        for part, state in zip(parts, journal['parts'], strict=True):
            if state['message_id'] is None:
                for ref in part['images']:
                    image = (base / ref).resolve()
                    if not image.is_relative_to(media_root) or not image.is_file():
                        raise ValueError(f'missing or unsafe release image: {ref}')
        peer = await client.get_input_entity(entity)
        for part, state in zip(parts, journal['parts'], strict=True):
            if state['message_id'] is None:
                if state.get('sending'):
                    raise RuntimeError(f'previous send result unknown; reconcile {path.name} (random_id={state["random_id"]}) before continuing')
                files = []
                for i, ref in enumerate(part['images'], 1):
                    upload = await client.upload_file(str(base / ref))
                    media = await client(functions.messages.UploadMediaRequest(peer, types.InputMediaUploadedPhoto(upload)))
                    files.append(types.InputRichFilePhoto(f'p{i}', utils.get_input_photo(media.photo)))
                request = functions.messages.SendMessageRequest(peer, '', random_id=state['random_id'], rich_message=types.InputRichMessageHTML(part['html'], noautolink=True, files=files or None))
                state['sending'] = True
                atomic_json(path, journal)
                try:
                    result = await client(request)
                except errors.FloodWaitError:
                    state['sending'] = False
                    atomic_json(path, journal)
                    raise
                state['message_id'] = accepted_id(result, state['random_id'], entity.id)
                atomic_json(path, journal)
            mid = state['message_id']
            job = folder / f'edit-{entity.id}-{mid}.json'
            if not job.with_suffix('.done').exists() and not job.exists():
                atomic_json(job, dict(target_id=entity.id, message_id=mid, sources=part['sources']))
        if not journal.get('complete'):
            journal['complete'] = True
            atomic_json(path, journal)
        return [state['message_id'] for state in journal['parts']]
